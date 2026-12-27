"""The embedded API is a final-text/status boundary, not a transcript stream."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from agent.runtime_cwd import scoped_session_cwd
from devtonic.session import Session, SessionBusy, SessionCancelled, SessionError
from hermes_constants import get_hermes_home
from tests.fakes.fake_llm_provider import FakeLLMServer, Hang, Text


@pytest.fixture
def local_provider(monkeypatch):
    # The autouse fixture isolates the profile. No credentials, even in the fixture.
    monkeypatch.setattr("hermes_logging.setup_logging", lambda **kwargs: None)
    replies = {}

    def respond(record):
        # Match the entire conversation, not just the latest prompt or call index.
        turns = tuple(
            row["content"]
            for row in record["body"]["messages"]
            if row["role"] != "system"
        )
        return replies.get(turns, Text("Unexpected history"))

    # This fixture labels every tool-free HTTP request "aux", including a chat.
    with FakeLLMServer(aux=respond) as server:
        (get_hermes_home() / "config.yaml").write_text(
            "model:\n  provider: custom\n  default: fake-model\n"
            f"  base_url: {server.base_url}\n  context_length: 128000\n"
            "agent:\n  api_max_retries: 1\n",
            encoding="utf-8",
        )
        yield server, replies


def test_chat_in_worker_reuses_history_and_scopes_workspace(tmp_path, local_provider):
    """Exercise real config resolution, AIAgent and HTTP against a loopback adapter."""
    root = tmp_path / "chosen project"
    root.mkdir()
    (root / "AGENTS.md").write_text("PRIVATE_PROJECT_CONTENT", encoding="utf-8")
    launch = Path.cwd()
    statuses = []
    server, replies = local_provider
    replies[("First question",)] = Text("First answer", reasoning="private")
    replies[("First question", "First answer", "Follow up")] = Text("Second answer")
    with Session(
        project_root=root,
        provider="custom",
        model="chosen-model",
        on_status=statuses.append,
    ) as session:
        with ThreadPoolExecutor(max_workers=1) as worker:
            initial = worker.submit(scoped_session_cwd).result()
            assert (
                worker.submit(session.ask, "First question").result(timeout=30)
                == "First answer"
            )
            assert (
                worker.submit(session.ask, "Follow up").result(timeout=30)
                == "Second answer"
            )
            assert worker.submit(scoped_session_cwd).result() == initial
    assert Path.cwd() == launch
    assert statuses == ["running", "completed", "running", "completed"]
    assert not server.main_requests()
    first, second = server.aux_requests()
    assert first["model"] == second["model"] == "chosen-model"
    assert not first.get("tools") and not second.get("tools")
    assert str(root.resolve()) in str(first["messages"][0]["content"])
    assert "PRIVATE_PROJECT_CONTENT" not in str(first["messages"])
    assert first["messages"][0] == second["messages"][0]
    assert [row["role"] for row in second["messages"]] == [
        "system",
        "user",
        "assistant",
        "user",
    ]


def test_profile_defaults_and_separate_conversations(
    tmp_path, local_provider, monkeypatch
):
    monkeypatch.setenv("HERMES_SESSION_ID", "host-session")
    server, replies = local_provider
    replies[("private question",)] = Text("One")
    replies[("unrelated",)] = Text("Two")
    with (
        patch("os.putenv", wraps=os.putenv) as putenv,
        Session(project_root=tmp_path) as first,
        Session(project_root=tmp_path) as second,
    ):
        assert first.ask("private question") == "One"
        assert second.ask("unrelated") == "Two"
    assert os.environ["HERMES_SESSION_ID"] == "host-session"
    # Even a write followed by a restore would expose the id to other threads.
    assert not any(
        os.fsdecode(call.args[0]) == "HERMES_SESSION_ID"
        for call in putenv.call_args_list
    )
    request = server.aux_requests()[-1]
    assert request["model"] == "fake-model"
    assert "private question" not in str(request["messages"])


def test_stop_interrupts_a_real_waiting_request_and_next_turn_works(
    tmp_path, local_provider, monkeypatch
):
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    server, replies = local_provider
    replies[("remember",)] = Text("Before")
    replies[("remember", "Before", "discard")] = Hang(seconds=20)
    replies[("remember", "Before", "resume")] = Text("After")
    with Session(tmp_path) as session, ThreadPoolExecutor(max_workers=1) as worker:
        assert worker.submit(session.ask, "remember").result(timeout=30) == "Before"
        waiting = worker.submit(session.ask, "discard")
        server.wait_for_requests(2, kind="aux")
        in_flight_id = os.environ.get("HERMES_SESSION_ID")
        assert session.cancel()
        with pytest.raises(SessionCancelled):
            waiting.result(timeout=10)
        assert worker.submit(session.ask, "resume").result(timeout=30) == "After"
    assert in_flight_id is None and "HERMES_SESSION_ID" not in os.environ
    last = server.aux_requests()[-1]["messages"]
    assert [row["content"] for row in last if row["role"] == "user"] == [
        "remember",
        "resume",
    ]


@pytest.mark.parametrize(
    "runtime",
    [
        {"provider": "custom", "api_mode": "codex_app_server"},
        {"provider": "custom", "command": "external"},
        {"provider": "custom", "base_url": "acp://local"},
        {"provider": "moa"},
        {
            "provider": "custom",
            "request_overrides": {"extra_body": {"tools": [{"type": "function"}]}},
        },
        {
            "provider": "custom",
            "request_overrides": {"extra_body": {"plugins": [{"id": "web"}]}},
        },
        {
            "provider": "openrouter",
            "request_overrides": {"model": "vendor/model:ONLINE"},
        },
        {
            "provider": "custom",
            "request_overrides": {"extra_body": {"model": "vendor/model:online:floor"}},
        },
    ],
)
def test_unsafe_routes_are_refused_before_agent_construction(
    tmp_path, monkeypatch, runtime
):
    built = []
    monkeypatch.setattr(
        "hermes_cli.runtime_provider.resolve_runtime_provider", lambda **kwargs: runtime
    )
    monkeypatch.setattr("run_agent.AIAgent", lambda **kwargs: built.append(True))
    with (
        Session(tmp_path, model="chosen") as session,
        pytest.raises(SessionError, match="external|tools"),
    ):
        session.ask("never sent")
    assert not built


@pytest.mark.parametrize("source", ["explicit", "profile", "runtime", "provider"])
def test_online_search_is_rejected_after_model_resolution(
    tmp_path, monkeypatch, source
):
    online = "vendor/model:online"
    config = {
        "provider": "openrouter",
        "default": online if source == "profile" else "",
    }
    runtime = {"provider": "openrouter", "model": online if source == "runtime" else ""}
    monkeypatch.setattr("hermes_cli.runtime_provider._get_model_config", lambda: config)
    monkeypatch.setattr(
        "hermes_cli.runtime_provider.resolve_runtime_provider", lambda **kwargs: runtime
    )
    monkeypatch.setattr(
        "hermes_cli.models.get_default_model_for_provider",
        lambda provider: online if source == "provider" else "ordinary-model",
    )
    monkeypatch.setattr(
        "run_agent.AIAgent", lambda **kwargs: pytest.fail("unsafe model reached agent")
    )
    with (
        Session(tmp_path, model=online if source == "explicit" else None) as session,
        pytest.raises(SessionError, match="tools|search"),
    ):
        session.ask("never sent")


class FakeAgent:
    """Can block deterministically and can return a late successful response after Stop."""

    def __init__(self):
        self.started = Event()
        self.interrupted = Event()
        self.closed = 0
        self.history = []

    def run_conversation(self, *, user_message, conversation_history):
        self.history.append([row["content"] for row in conversation_history])
        if user_message == "block":
            self.started.set()
            assert self.interrupted.wait(10)
        if user_message == "exception":
            conversation_history[0]["content"] = "corrupt"
            raise RuntimeError("PRIVATE_DIAGNOSTIC")
        if user_message in ("failed", "interrupted", "partial"):
            return {
                user_message: True,
                "final_response": "PRIVATE_DIAGNOSTIC",
                "messages": [],
            }
        answer = "<think>PRIVATE_THOUGHT</think>Reply"
        if user_message == "redact":
            answer = "See https://example.invalid/?access_token=private-query-value"
        if user_message == "markup":
            answer = "<TOOLCALL>PRIVATE_INPUT</TOOLCALL>Visible\n<TOOLCALL>PRIVATE_TAIL"
        return {
            "completed": True,
            "final_response": answer,
            "messages": [
                *conversation_history,
                {"role": "user", "content": user_message},
                {"role": "assistant", "content": "Reply"},
            ],
            "last_reasoning": "PRIVATE_REASONING",
        }

    def hard_interrupt(self):
        self.interrupted.set()

    def clear_interrupt(self, *, hard_cancel):
        self.interrupted.clear()

    def close(self):
        self.closed += 1


@pytest.fixture
def fake(monkeypatch):
    agent = FakeAgent()
    monkeypatch.setattr("devtonic.session._create_agent", lambda *args: agent)
    return agent


def test_only_visible_text_crosses_the_boundary(tmp_path, fake):
    with Session(tmp_path) as session:
        assert session.ask("markup").strip() == "Visible"


def test_terminal_callback_keeps_turn_busy_but_cannot_cancel_it(tmp_path, fake):
    entered, release = Event(), Event()
    observations = []

    def on_status(status):
        if status != "completed" or observations:
            return
        observations.append(session.cancel())
        try:
            session.ask("reentrant")
        except SessionBusy:
            observations.append("busy")
        entered.set()
        release.wait(10)

    with (
        Session(tmp_path, on_status=on_status) as session,
        ThreadPoolExecutor(1) as worker,
    ):
        pending = worker.submit(session.ask, "first")
        try:
            assert entered.wait(10)
            assert observations == [False, "busy"]
            assert not session.cancel()
            with pytest.raises(SessionBusy):
                session.ask("overlap")
            with pytest.raises(SessionBusy):
                session.close()
        finally:
            release.set()
        assert pending.result(timeout=10) == "Reply"
        assert session.ask("after") == "Reply"


def test_stop_from_gui_rejects_overlap_and_drops_late_reply(tmp_path, fake):
    statuses = []
    with Session(project_root=tmp_path, on_status=statuses.append) as session:
        assert not session.cancel()
        assert session.ask("prior") == "Reply"
        with ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(session.ask, "block")
            assert fake.started.wait(10)
            with pytest.raises(SessionBusy):
                session.ask("overlap")
            with pytest.raises(SessionBusy):
                session.close()
            assert session.cancel()
            with pytest.raises(SessionCancelled):
                pending.result(timeout=10)
        assert not session.cancel()
        assert session.ask("again") == "Reply"
        assert fake.history[-1] == ["prior", "Reply"]
    assert statuses == [
        "running",
        "completed",
        "running",
        "cancelled",
        "running",
        "completed",
    ]
    session.close()
    assert fake.closed == 1
    with pytest.raises(SessionError):
        session.ask("closed")


def test_stop_during_lazy_start_does_not_submit(tmp_path, monkeypatch):
    started, release = Event(), Event()
    agent = FakeAgent()

    def create(*args):
        started.set()
        assert release.wait(10)
        return agent

    monkeypatch.setattr("devtonic.session._create_agent", create)
    with (
        Session(project_root=tmp_path) as session,
        ThreadPoolExecutor(max_workers=1) as worker,
    ):
        pending = worker.submit(session.ask, "never submit")
        assert started.wait(10)
        assert session.cancel()
        release.set()
        with pytest.raises(SessionCancelled):
            pending.result(timeout=10)
        assert not agent.history


@pytest.mark.parametrize("failure", [SessionError, SystemExit])
def test_initialization_errors_do_not_forward_adapter_details(
    tmp_path, monkeypatch, failure
):
    def create(*args):
        raise failure("PRIVATE_DIAGNOSTIC")

    statuses = []
    monkeypatch.setattr("devtonic.session._create_agent", create)
    with (
        Session(tmp_path, on_status=statuses.append) as session,
        pytest.raises(SessionError) as error,
    ):
        session.ask("PRIVATE_PROMPT")
    assert "PRIVATE" not in str(error.value)
    assert error.value.__context__ is None
    assert statuses == ["running", "error"]


@pytest.mark.parametrize("message", ["exception", "failed", "partial", "interrupted"])
def test_unsuccessful_turns_are_private_and_do_not_replace_history(
    tmp_path, fake, message
):
    statuses = []
    with Session(project_root=tmp_path, on_status=statuses.append) as session:
        assert session.ask("prior") == "Reply"
        with pytest.raises(
            SessionCancelled if message == "interrupted" else SessionError
        ) as error:
            session.ask(message)
        assert "PRIVATE" not in str(error.value)
        assert statuses == [
            "running",
            "completed",
            "running",
            "cancelled" if message == "interrupted" else "error",
        ]
        assert "private-query-value" not in session.ask("redact")
        assert fake.history[-1] == ["prior", "Reply"]


def test_invalid_inputs_do_not_start_agent(tmp_path, fake):
    with pytest.raises(ValueError):
        Session(project_root=tmp_path / "missing")
    with Session(project_root=tmp_path) as session, pytest.raises(ValueError):
        session.ask("  ")
    assert not fake.history and not fake.closed
