"""A synchronous, single-conversation API for GUI workers. No CLI or log reader."""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import suppress
from contextvars import copy_context
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from run_agent import AIAgent

Status = Literal["running", "completed", "cancelled", "error"]


class SessionError(RuntimeError):
    """A display-safe session failure, never a raw provider error."""


class SessionBusy(SessionError):
    """A turn is already running. Stop it and wait for ask() before retrying."""


class SessionCancelled(SessionError):
    """The turn stopped without committing a new message pair."""


class _SetupError(Exception):
    """Only fixed messages from our own route checks may cross the UI boundary."""


@dataclass(frozen=True)
class _Route:
    root: Path
    model: str
    provider: str


@dataclass(frozen=True)
class _Outcome:
    status: Literal["completed", "cancelled", "error"]
    text: str = ""
    messages: list[dict[str, Any]] | None = None


def _create_agent(route: _Route) -> AIAgent:
    # Importing run_agent loads the profile environment. Defer that work to the
    # first ask(), under this conversation's context, not the GUI import path.
    from run_agent import AIAgent
    from agent.side_question_request import has_server_side_tools
    from hermes_cli.models import get_default_model_for_provider
    from hermes_cli.runtime_provider import _get_model_config, resolve_runtime_provider
    from hermes_cli.runtime_provider_backends import _is_external_process_provider

    config = _get_model_config()
    model = route.model
    if not model and (not route.provider or route.provider == config.get("provider")):
        model = config.get("default") or ""
    runtime = resolve_runtime_provider(
        requested=route.provider or None, target_model=model or None
    )
    provider = runtime["provider"]
    base_url = runtime.get("base_url") or ""
    # Process-backed providers own their own tool/approval runtime. An empty
    # Hermes tool allowlist cannot constrain them or MoA's advisor routes.
    if (
        runtime.get("command")
        or runtime.get("api_mode") == "codex_app_server"
        or base_url.lower().startswith(("acp://", "acp+tcp://"))
        or provider == "moa"
        or _is_external_process_provider(provider)
    ):
        raise _SetupError("This provider requires an external agent.")
    overrides = runtime.get("request_overrides") or {}
    if (
        overrides.get("tools")
        or (overrides.get("extra_body") or {}).get("tools")
        or has_server_side_tools(overrides)
    ):
        raise _SetupError("Choose a provider without tools enabled.")
    model = model or runtime.get("model") or get_default_model_for_provider(provider)
    if not model:
        raise _SetupError("Select a model for this provider.")
    # OpenRouter's :online variant enables search even without a tools array.
    # A compatible endpoint can also replace the wire model via request overrides.
    extra_body = overrides.get("extra_body") or {}
    for candidate in (model, overrides.get("model"), extra_body.get("model")):
        if candidate and "online" in candidate.strip().lower().split(":")[1:]:
            raise _SetupError("Choose a model without search tools enabled.")
    # init_agent attaches the session flags and tool set dynamically.
    agent: Any = AIAgent(
        model=model,
        provider=provider,
        requested_provider=runtime.get("requested_provider"),
        api_mode=runtime.get("api_mode"),
        base_url=base_url,
        api_key=runtime.get("api_key"),
        credential_pool=runtime.get("credential_pool"),
        request_overrides=overrides,
        capabilities=runtime.get("capabilities"),
        cwd=str(route.root),
        platform="devtonic",
        quiet_mode=True,
        enabled_toolsets=[],
        skip_memory=True,
        skip_context_files=True,
        skip_background_review=True,
        save_trajectories=False,
        verbose_logging=False,
    )
    agent._persist_disabled = True
    agent._skip_mcp_refresh = True
    agent.suppress_status_output = True
    if agent.valid_tool_names:
        agent.close()
        raise _SetupError("Could not start a chat without tools.")
    return agent


def _outcome(agent: AIAgent, result: dict[str, Any]) -> _Outcome:
    from agent.agent_runtime_helpers import strip_think_blocks
    from agent.redact import redact_sensitive_text

    if result.get("interrupted"):
        return _Outcome("cancelled")
    if (
        not result.get("completed")
        or result.get("failed")
        or result.get("partial")
        or result.get("error")
    ):
        return _Outcome("error")
    text, history = result.get("final_response"), result.get("messages")
    if not isinstance(text, str) or not isinstance(history, list) or not history:
        return _Outcome("error")
    # Hermes filters <tool_call> but not the compact <TOOLCALL> protocol tag.
    text = re.sub(
        r"<TOOLCALL>.*?(?:</TOOLCALL>|\Z)", "", text, flags=re.IGNORECASE | re.DOTALL
    )
    visible = strip_think_blocks(agent, text)
    if not visible.strip():
        return _Outcome("error")
    return _Outcome(
        "completed",
        redact_sensitive_text(visible, force=True, redact_url_credentials=True),
        history,
    )


class Session:
    """One project and route per conversation. Call ask() on a worker, cancel() from another thread."""

    def __init__(
        self,
        project_root: str | Path,
        model: str | None = None,
        provider: str | None = None,
        *,
        on_status: Callable[[Status], None] | None = None,
    ) -> None:
        from agent.delegation_context import delegated_child_context

        root = Path(project_root).expanduser().resolve()
        if not str(project_root).strip() or not root.is_dir():
            raise ValueError("Choose an existing project directory.")
        self._route = _Route(root, (model or "").strip(), (provider or "").strip())
        self._on_status = on_status
        # Capture the runtime's context-only session-id policy. Construction and
        # later ID rebinds must never publish into the host's os.environ.
        with delegated_child_context(session_id=""):
            self._context = copy_context()
        self._agent: AIAgent | None = None
        self._history: list[dict[str, Any]] = []
        self._lock = Lock()
        self._closed = False
        self._turn_status: Status | None = None
        self._interrupt: Callable[[], None] | None = None

    def _notify(self, status: Status) -> None:
        if self._on_status is not None:
            # A disconnected view must not turn a successful request into a retry.
            with suppress(Exception):
                self._on_status(status)

    def _run(self, text: str) -> _Outcome:
        from agent.runtime_cwd import set_session_cwd

        # The private Context persists between turns; the worker's Context (and
        # the process cwd) stay untouched when Context.run returns or raises.
        if not self._route.root.is_dir():
            return _Outcome("error")
        set_session_cwd(str(self._route.root))
        if self._agent is None:
            self._agent = _create_agent(self._route)
        else:
            self._agent.clear_interrupt(hard_cancel=True)
        history = deepcopy(self._history)
        with self._lock:
            if self._turn_status == "cancelled":
                return _Outcome("cancelled")
            self._interrupt = self._agent.hard_interrupt
        result = self._agent.run_conversation(
            user_message=text, conversation_history=history
        )
        return _outcome(self._agent, result)

    def ask(self, text: str) -> str:
        """Return only the visible final answer. Failed/stopped turns leave history unchanged."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Enter a non-empty message.")
        with self._lock:
            if self._closed:
                raise SessionError("This session is closed.")
            if self._turn_status is not None:
                raise SessionBusy("A turn is already running.")
            self._turn_status = "running"
        try:
            return self._run_and_report(text)
        finally:
            with self._lock:
                self._interrupt = None
                self._turn_status = None

    def _run_and_report(self, text: str) -> str:
        outcome = _Outcome("error")
        failure = "Chat failed. Check the provider, model and connection."
        try:
            self._notify("running")
            outcome = self._context.run(self._run, text)
        except _SetupError as exc:
            failure = str(exc)
        except (Exception, SystemExit):  # health: allow BLE001 -- UI privacy boundary
            # ConfigBackendUnavailable is a SystemExit. Report it to the host
            # without terminating the worker or chaining sensitive data.
            if self._agent is None:
                failure = (
                    "Could not start chat. Check the provider, model and credentials."
                )
        with self._lock:
            if self._turn_status == "cancelled":
                outcome = _Outcome("cancelled")
            elif outcome.messages is not None:
                self._history = outcome.messages
            # The outcome is final, but ask/close must wait for callback delivery.
            self._turn_status = outcome.status
        self._notify(outcome.status)
        if outcome.status == "cancelled":
            raise SessionCancelled("Turn cancelled.")
        if outcome.status == "error":
            raise SessionError(failure)
        return outcome.text

    def cancel(self) -> bool:
        """Request a cooperative stop only while a turn is still running."""
        with self._lock:
            if self._turn_status != "running":
                return False
            self._turn_status = "cancelled"
            if self._interrupt is not None:
                # Serialize Stop with the history commit so it cannot hit the next turn.
                # Even if the transport cannot interrupt, discard its eventual answer.
                with suppress(Exception):
                    self._context.copy().run(self._interrupt)
            return True

    def close(self) -> None:
        """Release the agent once idle. May be called repeatedly."""
        with self._lock:
            if self._turn_status is not None:
                raise SessionBusy("Wait for the turn to finish before closing.")
            self._closed = True
            self._history = []
            agent, self._agent = self._agent, None
        if agent is not None:
            try:
                self._context.run(agent.close)
            except Exception:  # health: allow BLE001 -- transport cleanup errors can contain credentials
                raise SessionError("Could not close the chat session.") from None

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
