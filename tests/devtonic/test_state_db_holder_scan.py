"""The test home-I/O guard lets the state.db holder scan inspect other processes' descriptors.

On macOS the scan walks ``psutil`` ``open_files()`` and ``realpath()``s every path a
process holds. On a developer host running a live Hermes gateway those paths include the
real ``~/.hermes/logs/gateway.log`` and ``state.db``; the guard refused the read-only
metadata calls, the scan reported "open-file scan failed", and every ``hermes sessions``
store-holder gate test refused even after its holder exited. The guard now treats the scan
as descriptor inspection (like its ``/proc/<pid>/fd`` exemption) without loosening anything
outside it.
"""

from types import SimpleNamespace

import pytest

from persistence.sqlite._state import holders
from tests import conftest


class _Proc:
    def __init__(self, pid, paths):
        self.info = {"pid": pid, "open_files": [SimpleNamespace(path=p) for p in paths]}


@pytest.fixture
def protected_home(tmp_path, monkeypatch):
    home = tmp_path / "protected"
    home.mkdir()
    (home / "state.db").touch()
    monkeypatch.setattr(
        conftest, "_REAL_HERMES_ROOT_CANDIDATES", [*conftest._REAL_HERMES_ROOT_CANDIDATES, home]
    )
    return home


@pytest.mark.platforms("macos")  # the psutil branch; Linux scans /proc
def test_scan_completes_when_a_live_process_holds_files_under_the_real_home(
    monkeypatch, tmp_path, protected_home
):
    db_path = tmp_path / "state.db"
    db_path.write_bytes(b"")
    held = str(db_path.resolve()) + "-wal"
    processes = [
        _Proc(1001, [f"{protected_home}/logs/gateway.log", f"{protected_home}/state.db"]),
        _Proc(1002, [held]),
    ]
    monkeypatch.setattr(holders.psutil, "process_iter", lambda attrs: iter(processes))

    assert holders.foreign_state_db_holders(db_path) == [(1002, held)]


@pytest.mark.platforms("any")  # exercise each host's native scanner
def test_guard_still_refuses_real_home_reads_after_a_scan(tmp_path, protected_home):
    db_path = tmp_path / "state.db"
    db_path.touch()
    assert holders.foreign_state_db_holders(db_path) == []

    with pytest.raises(AssertionError, match="REAL hermes home"):
        (protected_home / "state.db").stat()
    with pytest.raises(AssertionError, match="REAL hermes home"):
        open(protected_home / "state.db", "rb")
