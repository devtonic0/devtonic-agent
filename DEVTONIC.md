# devtonic-agent

**devtonic-agent** is an MIT fork of [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent). It's maintained as the agent runtime for [Devtonic](https://github.com/devtonic0/devtonic-web).

## Why a fork

The original integration spawned `hermes --cli -z …` per turn and tailed log files. Python hosts such as Devtonic Suite can now use the [in-process chat session](./docs/devtonic/session.md) instead. The goal of this fork is an agent that:

1. **Installs cleanly next to Devtonic.** It needs one predictable install location and a version handshake, so Devtonic can detect, install, and upgrade it.
2. **Exposes a structured, embeddable API.** Streaming turns, tool events, sessions, and cron over a local HTTP/WS server or stdio JSON-RPC, so a host app never has to scrape logs.
3. **Runs in the native [Devtonic Suite](https://github.com/devtonic0/devtonic-suite) preview.** The installers bundle Python, Tk, the locked runtime and this fork's `devtonic.session` adapter. Electron is still a separate product.

## Ground rules

- **Stay mergeable with upstream.** Prefer additive modules (`devtonic/` package, new CLI subcommands) over invasive edits to core files. Sync upstream weekly (`git fetch upstream && git merge upstream/main`).
- **Every change lands as a PR** with docs and passing `Devtonic CI`.
- Upstream credit and license stay intact (see `LICENSE`).

Use a merge commit for upstream imports, not a squash. Verify the recorded upstream tip with `git merge-base --is-ancestor <tip> origin/main` after merging. The fork-specific tests exercise `devtonic.session` against a loopback provider and maintain the local test harness across upstream package moves. Inherited catalog approval and CodeQL workflows that require NousResearch's Blacksmith runners stay scoped to their original repository.

## Plan

See [ROADMAP.devtonic.md](./ROADMAP.devtonic.md).
