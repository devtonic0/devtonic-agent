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
    assert "-p" not in args  # Also a Hermes profile flag; the relaunch tests inspect argv.
    assert args[args.index("--slice") + 1] == jobs[-1]["slice"]
    assert args[-len(files):] == files
    with patch.object(ci.subprocess, "run") as run:
        ci.run({}, "empty", "1/1")
        run.assert_not_called()
        with pytest.raises(ValueError):
            ci.run({"unit": ["tests/example.py"]}, "empty", "1/1")
        with pytest.raises(ValueError):
            ci.run({"unit": ["tests/example.py"]}, "unit", "1/2")


def test_changed_support_programs_are_parsed_but_never_collected_as_tests(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    fixtures = tmp_path / "tests/gateway/fixtures"
    fixtures.mkdir(parents=True)
    helper = fixtures / "worker.py"
    helper.write_text('raise SystemExit("not a test module")\n', encoding="utf-8")
    name = helper.relative_to(tmp_path).as_posix()
    with patch.object(ci.subprocess, "run") as runner:
        ci.run(ci.group([name]), "unit", "1/1")
        runner.assert_not_called()
        repro = tmp_path / "tests/gateway/repro.py"
        repro.write_text('def test_regression():\n    assert True\n', encoding="utf-8")
        camel = repro.with_name("legacy.py")
        camel.write_text('def testRegression():\n    assert True\n', encoding="utf-8")
        case = repro.with_name("regression.py")
        case.write_text('import unittest\nclass RegressionCase(unittest.TestCase):\n'
                        '    def test_result(self):\n        self.assertTrue(True)\n', encoding="utf-8")
        conditional = repro.with_name("conditional.py")
        conditional.write_text('import sys\nif sys.platform == "linux":\n'
                               '    def testRegression():\n        assert True\n', encoding="utf-8")
        guarded_case = repro.with_name("guarded_case.py")
        guarded_case.write_text('import unittest\nif hasattr(unittest, "TestCase"):\n'
                                '    class RegressionCase(unittest.TestCase):\n'
                                '        def test_result(self):\n            self.assertTrue(True)\n', encoding="utf-8")
        tests = ["tests/gateway/test_worker.py", "tests/gateway/worker_test.py",
                 "tests/gateway/repro.py", "tests/gateway/legacy.py", "tests/gateway/regression.py",
                 "tests/gateway/conditional.py", "tests/gateway/guarded_case.py"]
        ci.run(ci.group([name, *tests]), "unit", "1/1")
        args = runner.call_args.args[0]
        assert name not in args
        assert args[-len(tests):] == tests
        assert ci.plan({"unit": [name] * 600 + tests}) == [{"lane": "unit", "slice": "1/1"}]
        helper.write_text('if :\n', encoding="utf-8")
        with pytest.raises(SyntaxError):
            ci.run(ci.group([name]), "unit", "1/1")


@pytest.mark.platforms("linux")
def test_upgrade_worker_refuses_unsandboxed_commands_even_in_ci(tmp_path, monkeypatch):
    from tests.e2e.core.upgrade import _helpers as upgrade

    # The job preflight could have passed on the same host before this worker started.
    monkeypatch.setattr(upgrade, "BWRAP_OK", False)
    monkeypatch.setenv("CI", "true")
    with patch.object(upgrade.subprocess, "Popen") as launch:
        launch.return_value.communicate.return_value = ("", "")
        launch.return_value.returncode = 0
        with pytest.raises(RuntimeError, match="bubblewrap"):
            upgrade.run(["true"], env={}, cwd=tmp_path, writable=[tmp_path])
        launch.assert_not_called()
    with pytest.raises(RuntimeError, match="bubblewrap"):
        upgrade.sandbox_argv(["true"], writable=[tmp_path])
    with pytest.raises(RuntimeError, match="bubblewrap"):
        upgrade.sandbox_required_reason()
    monkeypatch.delenv("CI")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert upgrade.sandbox_required_reason()


def test_failed_diff_and_failed_tests_are_not_successes():
    with patch.object(ci.subprocess, "check_output", side_effect=CalledProcessError(1, "git")):
        with pytest.raises(CalledProcessError):
            ci.changed()
    files = ["tests/test_a b.py", "tests/test_c.py"]
    with patch.object(ci.subprocess, "run", side_effect=CalledProcessError(1, "runner")) as runner:
        with pytest.raises(CalledProcessError):
            ci.run({"unit": files}, "unit", "1/1")
    args = runner.call_args.args[0]
    assert args[0] == "scripts/run_tests.sh"
    assert args[-2:] == files
    assert args[args.index("--file-retries") + 1] == "0"
    assert runner.call_args.kwargs["check"] is True
