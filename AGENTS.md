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

## Permissions: what keeps a bridged session from getting stuck

Nobody can answer a native Claude Code prompt from the phone, so anything that opens
one strands the session. The README ("Claude Code wiring", "Wait policy", "Hook
launcher") has the user-facing detail; these are the facts to keep in mind when
changing the permission path.

- **A hook's `"ask"` opens a native dialog even under `--permission-mode dontAsk`.**
  Any PreToolUse hook can do it, not just ours (gstack's destructive-command check
  did, on a `/end` teardown and on a `telegram-send.sh` whose text quoted a delete).
  Spawns export `GSTACK_SESSION_KIND=spawned` so gstack warns instead. Don't make
  the session run commands a guard flags: `/end` is one command,
  `telegram-inbox.sh end <thread>`.
- **One hook file, two events.** `telegram-permission-hook.py` handles PreToolUse
  (the bridge's own gate) and, registered as `telegram-permission-request-hook.py`,
  `PermissionRequest` (Claude Code's dialog for prompts the bridge didn't raise). The
  filename picks the launcher's fail-closed output; the payload's `hook_event_name`
  picks everything else. Every exit goes through `decide()` -> `render()`, which
  emits the right shape per event (PermissionRequest has no "ask": no output leaves
  the dialog up).
- **Postures and the relay.** Under `defer` the PreToolUse path abstains, but an
  attended session still relays Claude Code's own dialogs; workers
  (`CLAUDE_WORKER_KEY`) keep theirs in their own block. `auto-allow` never approves a
  PermissionRequest (it would approve other hooks' asks and protected-path checks).
- **PermissionRequest facts (probed on Claude Code 2.1.352).** Under dontAsk it fires
  only for a hook's "ask", never for calls dontAsk denies on its own, so it can't widen
  a spawn. Under default/auto it fires for every native prompt. It doesn't fire in
  `claude -p`. The input has no asking-hook name or reason. A terminal Esc or No sends
  the hook SIGTERM; a terminal **Yes doesn't signal it at all**, so the hook watches
  the transcript (`TranscriptWatch`; subagent calls live in
  `<session>/subagents/agent-<id>.jsonl`).
- **Markers link the two events** (`SESS/perm-fallback-<key>`, `perm-approved-<key>`,
  key = hash of tool name + canonical input). Fallback (PreToolUse handed the call to
  the dialog) only ever makes PermissionRequest abstain. Approved (the owner just
  approved on the phone; 10s, used once) lets a second hook's ask through without a
  second prompt. Never write `approved` from a persisted always-allow rule: a bridge
  rule must not override another hook's ask.
- **The router never types into a pane showing a dialog or with an approval
  pending** (`typing_block_reason`). Every nudge ends with Enter, and Enter on a
  permission dialog picks "1. Yes". Route any new typing through `_nudge_pane`.
- **Spawns fail closed.** If the hook can't run, the launcher denies every gated call
  in a spawn or worker, including the Telegram helpers, so the session can't even say
  so. That happened when the pinned `TELEGRAM_BRIDGE_UV` (`/opt/homebrew/bin/uv`) was
  uninstalled; launchers now fall back to `uv` on PATH, but the router's plist still
  pins its path. To see a hook's real error, run its Python directly from the
  session's shell (the `!` prefix bypasses hooks):
  `echo '<payload json>' | uv run --script --quiet ~/.telegram-bridge/telegram-permission-hook.py`.
- **Rolling out a hook registration.** `~/.claude/settings.json` can be shared across
  hosts and `run-if-present` only checks the file exists, so register new behavior
  under a new filename and deploy it on every host before merging the settings change.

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
  changing its inline dependencies. `telegram-permission-request-hook.py` (and its
  `.py.lock`) is a symlink to the permission hook in the repo; deploy it as a copy
  beside the permission hook whenever that changes (`install.sh` follows the link).
  `bridge_resolve.py`, `bridge_bind.py` and the router all `import bridge_backend`,
  and `telegram-alert.py` also imports `bridge_bind`, so copy `bridge_backend.py`
  with (or before) any of them. A missing one makes the hooks and the router fail
  at import; the alert hook instead goes quiet, with one line on stderr. To test a
  sibling import, run the script by absolute path; `importlib.exec_module` doesn't
  add that directory.
- **The router** (`telegram-router.py`) is a launchd daemon (`io.megadoomer.telegram-bridge`,
  `KeepAlive`), run as `<uv> run --script` from the plist. A change to the plist
  or unit template (not just the `.py`) needs `telegram-bridge restart`, which
  re-renders it; a bare `kickstart` reuses the old rendered file. After copying the
  router, restart it:
  `launchctl kickstart -k gui/$(id -u)/io.megadoomer.telegram-bridge`. On Linux it is a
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
