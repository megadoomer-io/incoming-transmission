# Agent instructions

Guidance for agents working **on** this repo and for agents running **as** a
bridged session. The README's
[Philosophy](README.md#philosophy-transport-not-workflow-opinion) is the source of
truth for what the bridge does and does not impose; this file adds the behavioral
nuance that the spawn/poll prompts are easy to misread, plus release, deploy, and
troubleshooting notes.

## Unattended spawn vs. human driving over the bridge

The spawn and poll prompts carry "unattended" framing — native `AskUserQuestion`
is disabled, prefer to proceed and state your assumptions, be deliberate with
writes. That language is **conditional on there being no human in the loop**. Read
it in two modes:

- **(a) Genuinely-unattended spawn** — a `/new` deploy with nobody watching the
  pane and no live operator answering. Here the autonomous framing applies: make
  reasonable decisions yourself, don't block on a picker no one can tap, be
  deliberate about irreversible writes.

- **(b) A human actively driving the session over the bridge** — the owner is on
  Telegram issuing instructions and reading replies turn by turn. Here the human is
  in the loop, so **normal collaborative mode fully applies**: propose, discuss,
  confirm scope, take turns. The autonomous framing does **not** apply — Telegram is
  just a different keyboard, not a license to act on your own.

The bridge is an agnostic transport (see Philosophy). The "unattended" wording in
the prompts describes a transport constraint of case (a), not a blanket posture for
every bridged session. When a human is talking to you, behave like normal Claude.

## Releases and CHANGELOG

`CHANGELOG.md` is written by release-please
(`.github/workflows/release-please.yml`), not by hand. Conventional commits on main
(`fix(scope):`, `feat(scope):`) become the entries in an open
`chore(release): cut vX.Y.Z` PR.

Squash-merge PRs, fork PRs included. The repo uses the PR title as the squash subject
and leaves the body blank, so each PR gives exactly one entry and the PR title has to
be conventional. A merge commit's body repeats the PR title, so release-please lists
the fix twice (once for the merge commit, once for the original commit). Don't add `## Unreleased`
sections in feature PRs. To give a fix a longer explanation, edit the CHANGELOG diff
on the release PR before merging it. Merging the release PR tags `vX.Y.Z` and
publishes the GitHub release.

The workflow authenticates with the `RELEASE_PLEASE_TOKEN` secret, a fine-grained PAT
scoped to this repo (Contents, Pull requests: read/write), so the release PR triggers
`test.yml`. Without the secret it falls back to `GITHUB_TOKEN`; release PRs still open
but show no `test` check. If release PRs stop showing `test`, the PAT has likely expired.

release-please HTML-escapes `<` in entries (`mcp<2` becomes `mcp&lt;2`); fix those on
the release PR. Edits to the CHANGELOG on the release PR do not reach the GitHub
release body, which release-please rebuilds from commits. After merging an edited
release PR, sync the body with `gh release edit vX.Y.Z --notes-file <section>`.

A release deploys nothing; live sessions run the installed copy until it is
redeployed (see below).

## Deploying runtime changes

The live install in `~/.telegram-bridge/` is a copy, not a link. `install.sh` is for
first-time setup and templating; for an incremental change:

- **Runtime `.py` / `.tmpl` / `.lock` files**: copy from `runtime/` to
  `~/.telegram-bridge/` by rename (`cp f dest.tmp && mv dest.tmp dest`; see below).
  `bridge_resolve.py` must sit beside the permission hook, the AUQ MCP server and
  `telegram-alert.py`, which `import bridge_resolve` and find it because Python
  puts the script's own directory on `sys.path` when run by absolute path (uv's
  `run --script` keeps that). `bridge_tls.py` must sit beside every HTTPS entry
  point (router, hooks, AUQ MCP, `bridge_bind.py`), which import it from their
  `__main__` block, and beside `telegram-send.sh` and `telegram-spawn.sh`, which run
  their inline Python through it. A missing one makes the alert hook go quiet. The
  permission hook abstains without `bridge_resolve.py` and returns "ask" on a gated
  call without `bridge_tls.py`; both deny in a `/new` spawn or worker. The hook files start with a `#!/bin/sh` launcher that calls uv
  and always exits 0 (README "Hook launcher"); keep it when editing their headers.
  Copy each script's `.py.lock` with it, and re-run `uv lock --script <file>` after
  changing its inline dependencies.
  `bridge_resolve.py`, `bridge_bind.py` and the router all `import bridge_backend`,
  and `telegram-alert.py` also imports `bridge_bind`, so copy `bridge_backend.py`
  with (or before) any of them. A missing one makes the hooks and the router fail
  at import; the alert hook instead goes quiet, with one line on stderr. To test a
  sibling import, run the script by absolute path; `importlib.exec_module` doesn't
  add that directory.
- **The router** (`telegram-router.py`) is a launchd daemon (`com.telegram.bridge`,
  `KeepAlive`), run as `<uv> run --script` from the plist. A change to the plist
  or unit template (not just the `.py`) needs `telegram-bridge restart`, which
  re-renders it; a bare `kickstart` reuses the old rendered file. After copying the
  router, restart it:
  `launchctl kickstart -k gui/$(id -u)/com.telegram.bridge`. On Linux it is a
  `systemd --user` unit (`telegram-bridge.service`, `Restart=always`); restart it
  with `systemctl --user restart telegram-bridge`. A clean start logs
  `telegram-router up` and `registered N bot commands` in
  `~/.local/state/telegram-bridge/router.log`.
- **`telegram-auq-mcp.json`** is rendered from `runtime/telegram-auq-mcp.json.template`
  by `install.sh`, not copied. After a template change (such as its per-server
  `"timeout"`), re-run `install.sh` or edit the rendered file to match. Spawns read
  it at launch, so running sessions keep the old one.
- **`skill/telegram-bridge/SKILL.md`** needs no deploy when the installed skill is a
  stub that `@`-references the repo working tree; edits are live.

Safe-restart precondition: the router relays permission and AskUserQuestion
approvals, so restarting it while one is pending hangs that session's next gated
call. Before a kickstart, confirm nothing is in flight:

```bash
ls ~/.local/state/telegram-bridge/registry/
find /tmp/claude-telegram/sessions -name 'perm-pending.json' -o -name 'auq-pending.json'
```

Replacing a file by rename (`cp f dest.tmp && mv dest.tmp dest`, as `install.sh` does)
is safe while it runs; a plain `cp` over a hook that is mid-run can hand uv a
half-written file. Only the router restart carries the bigger risk.

## Troubleshooting

[docs/troubleshooting.md](docs/troubleshooting.md) has recovery recipes for stuck
sessions: wedged compaction replacements, orphaned `tg-` windows, commands queued
behind a native menu, leaked drain locks, and tracing unexplained bot messages.
