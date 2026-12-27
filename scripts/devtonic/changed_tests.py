"""Distribute the entire PR test diff across the native Hermes test runner's slices."""
from __future__ import annotations

import argparse
import ast
import json
import math
import os
from pathlib import Path
import subprocess

# Bounded concurrency for public Linux runners. The ordinary one-file PR gets one job.
# Docker shares an image; updater tests need release tags; PTY tests need a built TUI.
LANES = {
    "upgrade": ("tests/e2e/core/upgrade/", 5, 3),
    "e2e": ("tests/e2e/", 25, 3),
    "docker": ("tests/docker/", 1, 1),
    "unit": ("tests/", 500, 12),
}


def changed() -> list[str]:
    raw = subprocess.check_output([
        "git", "diff", "--name-only", "-z", "--diff-filter=ACMR", "HEAD^1", "HEAD", "--", "tests/*.py",
    ])
    return [os.fsdecode(path) for path in raw.split(b"\0") if path]


def group(files: list[str]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for path in files:
        if "::" in path:
            raise ValueError("A changed filename cannot contain a pytest node selector")
        lane = next(name for name, (prefix, _, _) in LANES.items() if path.startswith(prefix))
        groups.setdefault(lane, []).append(path)
    return groups


def _named_test(path: str) -> bool:
    name = os.path.basename(path)
    return name.startswith("test_") or name.endswith("_test.py")


def _definitions(scope: ast.AST):
    # Control flow (platform guards, optional imports, etc.) does not create a
    # new Python namespace. Stop at functions and classes, which do.
    for node in ast.iter_child_nodes(scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node
        elif isinstance(node, (ast.stmt, ast.ExceptHandler, ast.match_case)):
            yield from _definitions(node)


def _collectible(path: str) -> bool:
    if _named_test(path):
        return True
    # Explicit paths override pytest discovery. Never import a daemon, stdin worker or
    # standalone parity script just to check its syntax. Keep nonstandard regression files.
    module = ast.parse(Path(path).read_bytes(), filename=path)
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    for node in _definitions(module):
        if isinstance(node, functions) and node.name.startswith("test"):
            return True
        if not isinstance(node, ast.ClassDef):
            continue
        # A unittest.TestCase subclass need not start with Test. Include derived
        # classes with test methods even when their base is imported under an alias.
        if node.bases and (node.name.startswith("Test") or any(
            isinstance(base, (ast.Name, ast.Attribute)) and ast.unparse(base).endswith("TestCase")
            for base in node.bases
        )):
            return True
        if (node.name.startswith("Test") or node.bases) and any(
            isinstance(item, functions) and (item.name.startswith("test") or item.name == "runTest")
            for item in _definitions(node)
        ):
            return True
    return False


def plan(groups: dict[str, list[str]]) -> list[dict[str, str]]:
    jobs = []
    for lane, paths in groups.items():
        _, size, cap = LANES[lane]
        # A helper-only change still needs one job to parse the files under locked Python.
        total = max(1, min(cap, math.ceil(sum(map(_named_test, paths)) / size)))
        jobs.extend({"lane": lane, "slice": f"{i}/{total}"} for i in range(1, total + 1))
    return jobs or [{"lane": "empty", "slice": "1/1"}]


def run(groups: dict[str, list[str]], lane: str, part: str) -> None:
    if {"lane": lane, "slice": part} not in plan(groups):
        raise ValueError("Changed test plan no longer matches the checkout")
    if not groups:
        return
    tests = [path for path in groups[lane] if _collectible(path)]
    if not tests:
        return
    # Pass the whole list as individual argv elements once: xargs could split it
    # before the runner computes its weighted partition. Never shell-expand names.
    subprocess.run([
        "scripts/run_tests.sh", "--require-paths", "--file-retries", "0", "--slice", part,
        "-q", *tests,
    ], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", nargs=2, metavar=("LANE", "SLICE"))
    args = parser.parse_args()
    groups = group(changed())
    if args.run:
        run(groups, *args.run)
    else:
        print(json.dumps({"include": plan(groups)}))
