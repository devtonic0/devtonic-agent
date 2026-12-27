# In-process chat for Devtonic Suite

Use the Python environment containing **this fork** and its dependencies. The
chat path does not launch a `hermes` command, start a gateway or read logs.
Choose a trusted application profile (`HERMES_HOME`) before starting the host
process; do not change environment variables between turns or use a project
directory as the profile. Configure the provider there, not in GUI events or
command arguments.

## Development install

Use Python **3.14** with Tk for Suite. The older Python versions accepted by the
package metadata are for updater compatibility, not for running chat. From this
fork's checkout, in a fresh development environment:

```sh
uv sync --frozen --python 3.14
uv pip install --python .venv -e ../devtonic-suite
```

Launch `devtonic-suite` from that environment (`.venv/bin` on Linux and macOS,
`.venv\Scripts` on Windows). Use a separate environment, not a managed Hermes
installation. Keep both editable checkouts in place.

If a host installer uses pip for the adapter, first install the locked runtime
with `uv sync --frozen --python 3.14 --no-install-project`, then use
`python -m pip --python .venv install --no-deps -e .` from a Python with pip.
Use the frozen environment rather than plain `pip install -e .` to honor the
fork's lock and dependency overrides. The repository's build guard rejects
ordinary wheels and sdists; an editable install is not a standalone distribution.

## Python API

```python
from devtonic.session import Session

with Session(project_root=".") as chat:
    print(chat.ask("Suggest two names for a calendar app."))
    print(chat.ask("Which of those two is shorter?"))
```

`Session(project_root, model=None, provider=None, *, on_status=None)` accepts an
existing directory and optional model and provider IDs. Omitting both uses the
profile's defaults. Use a new session for a new conversation, project or route.
The agent is created on the first `ask`, not at GUI startup. Successful turns
carry history in memory. Closing the session drops it; this is not CLI resume.

## Tk integration

Keep widget access on the Tk thread. Submit one turn at a time to a worker and
use `root.after` to drain a queue on the Tk thread. For example, given values
from the project, model and provider selectors:

```python
from concurrent.futures import ThreadPoolExecutor
from queue import SimpleQueue
from devtonic.session import Session, SessionCancelled, SessionError

updates = SimpleQueue()
worker = ThreadPoolExecutor(max_workers=1)
chat = Session(
    project_root=project_path, model=model_id, provider=provider_id,
    on_status=lambda status: updates.put(("status", status)),
)

def run_turn(text):
    try:
        answer = chat.ask(text)
    except SessionCancelled:
        pass  # The status callback already reported cancellation.
    except (SessionError, ValueError) as error:
        updates.put(("notice", str(error)))
    else:
        updates.put(("answer", answer))
    finally:
        updates.put(("idle", None))

# Send: disable Send, then worker.submit(run_turn, text).
# Stop: call chat.cancel() directly, not via the occupied worker.
# Re-enable Send on "idle". Once idle, call chat.close() and worker.shutdown().
```

- `ask(text) -> str` blocks and returns the final visible answer, not tokens.
  For an accepted turn `on_status` receives `"running"` and then `"completed"`,
  `"cancelled"` or `"error"` on the calling thread, before `ask` returns or
  raises. Callbacks should return promptly. Callback exceptions are ignored.
- `cancel() -> bool` returns `True` for a new stop request, `False` if idle or
  already stopping. Stops are cooperative: startup or a transport may take time
  to unwind. A stopped turn raises `SessionCancelled` and discards late replies.
  Failed and cancelled turns do not replace the last successful history.
- Blank messages and invalid roots raise `ValueError`. An overlapping `ask` or
  `close` raises `SessionBusy`. Both `SessionBusy` and `SessionCancelled` are
  `SessionError` subclasses. Other session failures have display-safe messages.
  `close()` is idempotent when idle; a closed session cannot be reused.

## Boundaries

The project is the session's logical working directory, not a sandbox or an
upload. Its path and host environment hints can appear in the model request.
The wrapper does not change the process working directory. It skips project
instruction files, memory and background review. It enables **no tools**, shell
approvals or tool refresh, and rejects ACP, Codex app-server, MoA and provider
overrides that enable tools. The model cannot inspect or edit project files
through this API. Paste only the context you intend to send.

Status events contain no messages, credentials, reasoning or diagnostics. The
answer goes through markup and credential filters; treat model text as
untrusted, not as commands or safe HTML. The wrapper disables trajectory and
session persistence, but does not override profile-wide logging, provider data
policies or trusted plugins. It does not provide process isolation.

## Offline verification

From the checkout, follow [the contributor setup](../../CONTRIBUTING.md#manual-development-and-test-environment)
with an isolated `HOME`, `HERMES_HOME` and `HERMES_RUNTIME_DIR`. For an existing
dedicated test environment, point `HERMES_PYTHON` at its interpreter and run
`scripts/run_tests.sh tests/devtonic/`. The session tests use a deterministic
adapter and a loopback fake provider. The second answer depends on the first
turn's history; a stopped HTTP request must not enter the next turn. The tests
need no provider account or production profile.
