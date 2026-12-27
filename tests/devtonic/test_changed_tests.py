"""The required CI gate must account for every changed Python test, even in a large sync."""
from __future__ import annotations

from collections import Counter
from subprocess import CalledProcessError
from unittest.mock import patch

import pytest

from scripts.devtonic import changed_tests as ci


def test_every_path_reaches_one_lane_including_helpers_and_unusual_names():
    files = ["tests/a b.py", "tests/nested/conftest.py", "tests/other\n.py", "tests/docker/check.py",
             "tests/e2e/core/case.py", "tests/e2e/core/upgrade/file.py", "tests/e2e/core/upgrade/pm/test_x.py"]
    lanes = ci.group(files)
    assert Counter(f for lane in lanes.values() for f in lane) == Counter(files)
    assert lanes["unit"] == files[:3]
    assert lanes["docker"] == files[3:4]
    assert lanes["e2e"] == files[4:5]
    assert lanes["upgrade"] == files[5:]
    with pytest.raises(ValueError, match="selector"):
        ci.group(["tests/test_a.py::test_something.py"])


def test_slices_cover_entire_lane_and_empty_diff_never_runs_full_suite():
    assert ci.plan({}) == [{"lane": "empty", "slice": "1/1"}]
    assert ci.plan({"unit": ["tests/test_a.py"]}) == [{"lane": "unit", "slice": "1/1"}]
    jobs = ci.plan({"unit": [f"tests/test_{i}.py" for i in range(6000)]})
    assert 1 < len(jobs) <= 16
    assert [j["slice"] for j in jobs] == [f"{i}/{len(jobs)}" for i in range(1, len(jobs) + 1)]
    files = [f"tests/test_{i}.py" for i in range(6000)]
    with patch.object(ci.subprocess, "run") as runner:
        ci.run({"unit": files}, "unit", jobs[-1]["slice"])
    args = runner.call_args.args[0]
    assert "--require-paths" in args
    assert args[args.index("--slice") + 1] == jobs[-1]["slice"]
    assert args[-len(files):] == files
    with patch.object(ci.subprocess, "run") as run:
        ci.run({}, "empty", "1/1")
        run.assert_not_called()
        with pytest.raises(ValueError):
            ci.run({"unit": ["tests/example.py"]}, "empty", "1/1")
        with pytest.raises(ValueError):
            ci.run({"unit": ["tests/example.py"]}, "unit", "1/2")


def test_failed_diff_and_failed_tests_are_not_successes():
    with patch.object(ci.subprocess, "check_output", side_effect=CalledProcessError(1, "git")):
        with pytest.raises(CalledProcessError):
            ci.changed()
    files = ["tests/a b.py", "tests/c.py"]
    with patch.object(ci.subprocess, "run", side_effect=CalledProcessError(1, "runner")) as runner:
        with pytest.raises(CalledProcessError):
            ci.run({"unit": files}, "unit", "1/1")
    args = runner.call_args.args[0]
    assert args[0] == "scripts/run_tests.sh"
    assert args[-2:] == files
    assert args[args.index("--file-retries") + 1] == "0"
    assert runner.call_args.kwargs["check"] is True
