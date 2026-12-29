# Devtonic fork docs

Design notes, test baseline, and the API spec for devtonic-agent live here.

- [session.md](./session.md): in-process Python chat for Devtonic Suite, GUI threading, cancellation and privacy boundaries.
- [test-baseline.md](./test-baseline.md): local test baseline (`scripts/devtonic/baseline.py`), per-host results, known failures and flakes.

## Runtime sync

The upstream snapshot is [NousResearch/hermes-agent at 4b66d2ba9b](https://github.com/NousResearch/hermes-agent/commit/4b66d2ba9b8616f311559d8d4765fe1398a7e6cf). To check a checkout for this import, run `git merge-base --is-ancestor 4b66d2ba9b8616f311559d8d4765fe1398a7e6cf HEAD`. The Suite installer pins a reviewed fork commit separately; syncing this repository does not replace an installed runtime.
