"""Distribute the entire PR test diff across the native Hermes test runner's slices."""
from __future__ import annotations

import argparse
import json
import math
import os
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


def plan(groups: dict[str, list[str]]) -> list[dict[str, str]]:
    jobs = []
    for lane, paths in groups.items():
        _, size, cap = LANES[lane]
        total = min(cap, math.ceil(len(paths) / size))
        jobs.extend({"lane": lane, "slice": f"{i}/{total}"} for i in range(1, total + 1))
    return jobs or [{"lane": "empty", "slice": "1/1"}]


def run(groups: dict[str, list[str]], lane: str, part: str) -> None:
    if {"lane": lane, "slice": part} not in plan(groups):
        raise ValueError("Changed test plan no longer matches the checkout")
    if not groups:
        return
    # Pass the whole list as individual argv elements once: xargs could split it
    # before the runner computes its weighted partition. Never shell-expand names.
    subprocess.run([
        "scripts/run_tests.sh", "--require-paths", "--file-retries", "0", "--slice", part,
        "-q", "-p", "no:cacheprovider", *groups[lane],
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
