# incoming-transmission

<img width="480" height="270" alt="Incoming transmission from... Earth?" src="https://github.com/user-attachments/assets/7975fc74-96e1-4134-b36f-543c1a874176" />


Drive your Claude Code sessions from your phone. `incoming-transmission` attaches
a live Claude Code session to a **Telegram forum topic** — whatever you type in
that topic routes to *that* running session (full context, MCP, hooks), and the
session replies in the topic. Multiple sessions attach concurrently, each its own
topic, like tabs.

Replies come from the **real session** (an in-session poll loop processes
messages), not a throwaway subagent. The session keeps all its working memory.

This is an [Invader Zim](https://en.wikipedia.org/wiki/Invader_Zim)-themed
extraction of a personal tool, published under the **megadoomer** brand (itself a
Zim reference — the Megadoomer is the giant mech the Tallest hand Zim). The core
runtime is Python stdlib + the Telegram Bot API, run through
[`uv`](https://docs.astral.sh/uv/). Its one shared third-party package is
[`truststore`](https://truststore.readthedocs.io/), so HTTPS verifies against the OS
trust store (see [TLS and the OS trust store](#tls-and-the-os-trust-store)). The
**optional** AskUserQuestion MCP server (`telegram-auq-mcp.py`) also needs the `mcp`
package; you only need it if you spawn unattended sessions with `/new` and want them
to ask you questions on the phone.

> ## ⚠️ Status: early release
>
> The runtime is proven code in daily use, and a live deploy is byte-identical to
> what's packaged here. What's newer is the **packaged installer (`install.sh`) and
> the Claude Code wiring steps** — extracted recently and only lightly tested from a
> clean clone, so expect the occasional rough edge on first setup. Known caveats are
> listed in [Caveats](#caveats) below.

## Philosophy: transport, not workflow opinion

`incoming-transmission` is an **agnostic transport**. Its job is to move messages
between your phone and a live Claude Code session — nothing more. It deliberately
does **not** bake in any opinion about how an agent should behave, decide, or work.

By default, a bridged session behaves like normal collaborative Claude (you're in
the topic, so there's a human to talk to), and a `/new` spawn behaves like normal
Claude plus the bare minimum of transport mechanics. The only behavioral text the
bridge injects on its own is **transport-necessary mechanism** — e.g. telling an
unattended spawn that native `AskUserQuestion` is disabled (a blocking prompt has
no one to answer it in a detached pane), so it uses the Telegram AUQ path instead.

Anything beyond that — autonomy posture, "make decisions yourself", journal/save on
`/end`, restore-on-startup — is **yours to add**, via a documented seam, and is off
by default. See [Customizing agent behavior](#customizing-agent-behavior).

## The vocabulary

The metaphor maps onto the architecture, so the docs and logs use it:

| Zim term | What it is |
|----------|------------|
| **The Massive** | the router daemon — the one ship every transmission routes through |
| **Invader** | a Claude Code session, deployed to a planet (a repo / working dir) |
| **The Tallest** | you, issuing orders from orbit (your phone) |
| **Transmission** | a message to/from a session |
| **Incoming transmission** | the wake nudge when a message arrives |
| **PAK** | a session's context/memory; a compaction handoff is a *PAK transfer* |

## How it fits together

Smart router, dumb session: the Massive owns all timing (routing, push delivery,
the context gauge, and compaction triggering); a session just drains its inbox when
nudged.

```
Phone topic ──> the Massive (router daemon, sole getUpdates reader) ──> session inbox
                     │  send-keys "drain now" nudge ───────────────┐
                     │  context thread: gauge + compaction trigger   │
                     ▼                                              ▼
              status.json / pinned sticky          session drains inbox, replies
Phone topic <───────────────────────── telegram-send.sh ◀──────────┘
```

- **The Massive** (`telegram-router.py`, launchd) is the ONLY process that reads
  Telegram (getUpdates is single-consumer). It routes each message by
  `message_thread_id` to that session's `inbox.jsonl`, then **pushes** the session a
  one-line drain nudge. A separate thread computes each session's context gauge and
  triggers compaction — off the getUpdates path.
- **`/telegram`** (a Claude Code skill — see `skill/`) creates the topic, registers
  ownership, loads the bridge procedure, and does an initial drain. The session runs
  NO cron — the router pushes on arrival and re-pushes anything left undrained.
  Processing is in-session, so a message never interrupts running work.
- **Wedge auto-clear** (built into the router) is the safety net for a session
  wedged on a native prompt nobody can answer remotely. The router's context thread
  watches its own bridged panes and, if one persists on a blocking prompt, sends
  Esc (cancel-only, never approve) and tells the owner. No separate daemon.

See [docs/architecture.md](docs/architecture.md) for the full picture — diagrams of
the system topology, the message lifecycle (push delivery + backstop), the
compaction handoff (PAK transfer), and the Tier-2 permission round-trip.

## Features

- **One reader, many sessions** — single-consumer routing by topic; no polling collisions.
- **Push delivery** — the router `send-keys` a drain nudge to the session's pane
  (matched by pid identity) the moment a message arrives. The session runs no cron;
  the router backstops a missed push by re-nudging any undrained inbox (default every
  5m, only while non-empty). The nudge is a drain imperative only — payload always
  travels via the inbox.
- **Context gauge** — the router computes each session's occupancy on its own thread
  and shows it on a pinned per-topic sticky: `cwd · N msgs · ~XX% ctx`.
- **Auto-compaction (PAK transfer)** — at a context threshold the session saves
  state, spawns a fresh replacement in the same topic, and hands off, with a lock
  + handshake so no message is dropped or double-answered. *(Requires a
  save/restore mechanism — see [Customizing agent behavior](#customizing-agent-behavior).)*
- **Spawn from your phone** — `/new <dir>` launches a fresh attached session as a
  tmux tab. Add a free-text intent note (`/new <dir> <why you started it>`) and the
  fresh session starts already knowing the goal.
- **Risk-tiered permissions (Tier 2)** — **every** bridge session (a `/new` spawn
  or a `/telegram`-attached session alike) routes dangerous tool calls (Write/Edit/
  NotebookEdit, risky Bash, non-allowlisted MCP) to the topic as tap-to-approve
  buttons; safe tools run untouched. Reply **✅ Approve**, **✅ Always allow**
  (persists a narrow rule so it won't ask again), **✍️ Approve + note** / **✍️ Deny
  + redirect** (your free-text reaches the session), or **⛔ Deny**. Default posture
  is `spawned_mode: "risk-tiered"`; `auto-allow` (no round-trip) is opt-in.
- **Images** — attach a photo in the topic; the session reads it.
- **Self-healing** — the router's `context_loop` (no extra daemons) reconciles
  sessions↔topics so the two can't drift (closes orphan topics, drops dead registry
  entries), and auto-clears a session wedged on a native prompt nobody can answer
  remotely (sends Esc after a dwell, then alerts). Two opt-in janitors go further: a
  window reaper that kills confirmed-dead tmux windows, and recovery for a session
  hung on an MCP tool call that never returns — both off by default since they take
  irreversible/Esc actions.

## Requirements

- macOS (launchd) or Linux (a `systemd --user` unit; see [Linux](#linux-systemd---user)).
- [`uv`](https://docs.astral.sh/uv/). Every bridge Python script (router, hooks,
  helpers) runs through it, and uv provides Python 3.10+ and `truststore`.
- [Claude Code](https://claude.com/claude-code).
- `tmux` (for `/new` spawns).
- Optional: Rex (the Ghostty team's multiplexer), as an alternative terminal. The
  bridge drives Rex blocks through the `rex` CLI: delivery, wedge auto-clear, `/new`
  with `TELEGRAM_BRIDGE_SPAWN_BACKEND=rex`, and `/telegram` inside a block.
- A Telegram bot token (from [@BotFather](https://t.me/BotFather)) and a Telegram
  group with **topics enabled**.

## Install

```bash
git clone https://github.com/megadoomer-io/incoming-transmission
cd incoming-transmission
./install.sh
```

`install.sh` lays the runtime into `~/.telegram-bridge`, the control CLI into
`~/.local/bin`, and renders the MCP config. It does **not** start the daemon or
edit your Claude Code settings — it prints the exact next steps. Then follow the
printed checklist (bot token, username, `telegram-bridge start`, bootstrap message,
Claude Code wiring).

On macOS the router's launchd label is `io.megadoomer.telegram-bridge`. An install
that still runs it as `com.telegram.bridge` keeps working; after re-running
`install.sh`, `telegram-bridge restart` stops the old label and starts the new one.

### Linux (systemd --user)

On Linux, `telegram-bridge start` renders a `systemd --user` unit into
`~/.config/systemd/user/telegram-bridge.service` and enables it;
`stop` disables and removes it. macOS is unchanged (launchd plist).

- **User unit, not a system unit.** A system unit has no `XDG_RUNTIME_DIR`, so the
  `rex` CLI can't find your personal Rex server. The unit also sets `REX_AUTOSTART=0`
  so the router never starts a stray Rex server.
- **Linger.** Without it, user services stop when your last login session ends. Turn
  it on once (it may need `sudo`), and check it:
  ```bash
  loginctl enable-linger "$USER"
  loginctl show-user "$USER" -p Linger   # Linger=yes
  ```
  `rex server install` turns linger on too, if you have run it.
- **Token.** The token lives in `~/.telegram-bridge/bridge.env` (mode 600), one
  `TELEGRAM_BRIDGE_BOT_TOKEN=<token>` line, which the unit loads with
  `EnvironmentFile=` and the alert hook reads. `start` seeds the file from
  `TELEGRAM_BRIDGE_BOT_TOKEN` only when it doesn't exist; after that the file wins,
  so a token exported for another host's bot can't leak into this host's unit.
- **One bot per host.** A bot has a single `getUpdates` reader, so a second bridge
  instance needs its own bot token and its own forum group.
- **Binaries.** The runtime looks for `tmux` and `claude` on `PATH` first, then
  under `~/.nix-profile/bin`, `/opt/homebrew/bin` and `/usr/local/bin`. A systemd unit's `PATH` is minimal, so `start` resolves both
  from your shell's `PATH` and bakes them into the unit (`TELEGRAM_BRIDGE_TMUX` /
  `TELEGRAM_BRIDGE_CLAUDE` override). It refuses to start without `claude`, and
  without `tmux` unless the spawn backend is `rex`.
- **uv.** The unit runs the router as `<uv> run --script`, with uv resolved the same
  way (`TELEGRAM_BRIDGE_UV` overrides; otherwise `PATH`, then `~/.local/bin`,
  `/opt/homebrew/bin`, `~/.nix-profile/bin` and `~/.cargo/bin`). `start` refuses to run without it.
- Logs go to the same `~/.local/state/telegram-bridge/router.log`
  (`telegram-bridge log`); `journalctl --user -u telegram-bridge` shows unit
  start/stop events.

### TLS and the OS trust store

Each Python entry point is a [PEP 723](https://peps.python.org/pep-0723/) script
run by `uv run --script` (directly from the shebang, or through the hook launcher
below) and calls `truststore.inject_into_ssl()` before
any HTTPS request (`runtime/bridge_tls.py`); the shell helpers run their Python
through `bridge_tls.py` run as a locked script (`uv run --script bridge_tls.py - ARGS`). Without that, whichever Python comes first on
`PATH` decides which CAs are trusted: python.org and uv-managed builds don't read the
macOS keychain, so behind a TLS-inspecting proxy they fail with `self-signed
certificate in certificate chain`. truststore uses the macOS Security framework,
the Windows cert store, or the distro CA bundle on Linux.

Hooks and helpers find uv on the `PATH` of the Claude Code session that runs them.
The router gets an absolute path baked into its launchd plist or systemd unit at
`telegram-bridge start`, and passes it to `telegram-spawn.sh` as
`TELEGRAM_BRIDGE_UV`; spawned sessions get uv's directory on their `PATH` and the
same variable. `start` resolves an asdf shim to the binary behind it and refuses a
uv that doesn't run with a minimal `PATH`. Re-run `telegram-bridge restart` after
moving or upgrading uv. Until then, hooks, helpers and new spawns fall back to `uv`
on `PATH` when the pinned path no longer exists, so running spawns aren't locked
out; the router itself still needs the restart (or a symlink at the old path).

Each script with dependencies has a lockfile beside it (`<script>.py.lock`, from
`uv lock --script`). Without one, uv revalidates PyPI's index whenever its HTTP
cache entry has gone stale, so a hook would stall for about 10s, then fail, any time
PyPI is unreachable. With the lock and a warm cache, uv runs without touching the
network. `install.sh` builds the environments up front; re-run it after clearing
uv's cache. A warm run adds about 0.1s of startup per hook call. After changing a
script's inline metadata, re-run `uv lock --script <script>` (the test suite checks
that every lock is current).

### Hook launcher

The Claude Code hooks (`telegram-permission-hook.py` and its
`telegram-permission-request-hook.py` alias, `telegram-alert.py`,
`telegram-self-register.py`, `telegram-askuserquestion-hook.py`) start with
`#!/bin/sh`. Their first lines are a shell launcher that Python reads as a string
literal: sh runs `uv run --script` on the same file and exits 0 whatever happens.
uv exits 2 when it can't resolve a script's packages (no network, a cleared cache),
and Claude Code reads exit 2 from a PreToolUse hook as "block" and from a Stop hook
as "keep going". Through the launcher the hook makes no decision instead, so Claude
falls back to its normal permission prompt. The launcher also covers uv missing from
`PATH`. One exception: a `/new` spawn or a worker has no one at the prompt to fall
back to, so there (`TELEGRAM_BRIDGE_SPAWNED` or `CLAUDE_WORKER_KEY` set) the permission hook denies the call
when it can't start or hits an error, rather than letting it through, in the shape of
the event its filename registers for. The launcher forwards SIGTERM, SIGINT and
SIGHUP to uv, so a hook Claude Code cancels doesn't linger, and it is a single brace
group that sh reads in full before starting uv. uv reads the file again itself, so
replace a hook by rename (`install.sh` does), not with an in-place `cp`. Register the hook files by path as before; nothing changes in
`settings.json`.

### Wait policy

How long a permission request or an AskUserQuestion waits for your phone answer
depends on who is at the session:

| Session | Wait | When nobody answers |
|---------|------|---------------------|
| Attended (you started it, or `/telegram`-attached it) | until answered, up to `TELEGRAM_BRIDGE_ATTENDED_WAIT_S` (default 604500s, 5 minutes under 7 days; `0` = no limit) | the hook returns `ask` with no Telegram message, so Claude Code shows its own prompt; the AUQ MCP returns `timed_out`, also silently |
| Unattended: a `/new` spawn (`TELEGRAM_BRIDGE_SPAWNED`) or a worker (`CLAUDE_WORKER_KEY`) | `TELEGRAM_BRIDGE_UNATTENDED_WAIT_S`, default 1700s (permission hook, AUQ MCP) or 600s (legacy AUQ hook) | explicit deny, and a "timed out" / "no answer" message in the topic |

Unattended waits stay finite because a hook that outlives its `timeout` in
`settings.json` falls through to the normal permission flow, and a spawn's
`dontAsk` mode with `Bash(*)` allowed would then run the call ungated. For the same
reason, in a spawn or worker every ending of the permission hook is a deny: a
timeout, an error, a failed send, or the session going away. In an attended session
every such ending returns `ask`, so Claude Code shows its on-screen prompt even for
a call an allow rule such as `Bash(*)` covers; only your Deny tap denies. The
launcher still abstains when uv can't start, since the hook never ran, and so do
errors before the hook knows the call is one it gates.

The hook reads its own `timeout` from `~/.claude/settings.json` (600s when unset)
and finishes before it: 100s early when unattended, 300s early when attended. An
install still on the old 1800s timeout therefore waits 1700s unattended and 1500s
attended.

A wait also ends when the session goes away: the hook launcher or its parent
exits, the topic's registry entry is removed, or the recorded `claude` process
dies. An AskUserQuestion call ends when Claude Code cancels it or a newer
AskUserQuestion call starts. Unless Claude Code sent a progress token or
`CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT` is `0`, it also ends just before that idle
limit (30 minutes by default), so a call Claude Code has dropped doesn't keep
capturing typed replies. Set the outer limits to match the backstop:

- the permission hook's `timeout` in `settings.json`: `604800` (7 days; Claude Code
  caps hook timers near 24.8 days);
- the AUQ MCP's per-server `"timeout": 604800000` (ms), which the rendered
  `telegram-auq-mcp.json` carries;
- `CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT=0`, so a quiet AskUserQuestion call isn't
  dropped after 30 minutes. The server also sends progress notifications every
  60s when Claude Code asks for them.

Each request has an id carried in its buttons. A tap on a request that is no
longer pending (answered, timed out, cancelled, or replaced) gets a "no longer
pending" toast and its buttons are removed; nothing reaches the session. Two
permission requests can wait at once: taps on either are accepted, and a typed reply
answers the newer one.

## Claude Code wiring

`incoming-transmission` plugs into Claude Code at these points (all optional except
the skill):

1. **The `/telegram` skill** — copy `skill/telegram-bridge/` into your Claude Code
   skills directory (`~/.claude/skills/`). This is what you invoke to attach a
   session.
2. **SessionStart hook** (recommended) — register `telegram-self-register.py` so
   each session records its transcript path (needed for the context gauge and
   auto-compaction). In `~/.claude/settings.json`:
   ```json
   { "hooks": { "SessionStart": [
       { "hooks": [ { "type": "command",
         "command": "~/.telegram-bridge/telegram-self-register.py" } ] } ] } }
   ```
3. **Tier-2 permission hook** (the tap-to-approve gate for bridge sessions) —
   register `telegram-permission-hook.py` as a PreToolUse hook **in
   `~/.claude/settings.json`**, and add the AskUserQuestion MCP from
   `~/.telegram-bridge/telegram-auq-mcp.json`:
   ```json
   { "hooks": { "PreToolUse": [
       { "matcher": "Write|Edit|NotebookEdit|Bash|mcp__.*",
         "hooks": [ { "type": "command", "timeout": 604800,
           "command": "~/.telegram-bridge/telegram-permission-hook.py" } ] } ] } }
   ```
   > The `timeout` (seconds) bounds an attended wait; see [Wait policy](#wait-policy).
   >
   > **Must be `settings.json`, not `settings.local.json`.** Claude Code does not
   > load PreToolUse hooks from `.local` in spawned/headless sessions, so a `.local`
   > registration silently never fires. The hook self-scopes to bridge sessions (it
   > abstains in every non-bridge session), so registering it globally is safe.

   Also register the same hook under its second name for `PermissionRequest`, so
   prompts the bridge didn't raise reach your phone too (another hook returning
   "ask", such as gstack's destructive-command check, or in an attended session
   Claude Code's own permission checks):
   ```json
   { "hooks": { "PermissionRequest": [
       { "hooks": [ { "type": "command", "timeout": 604800,
           "command": "~/.telegram-bridge/telegram-permission-request-hook.py" } ] } ] } }
   ```
   Claude Code's dialog stays open at the terminal while the phone request waits;
   whichever you answer first wins, and the phone message is edited once the
   terminal answers. The phone request has no "Always allow" (a bridge rule can't
   override another hook's ask), skips `ExitPlanMode` and AskUserQuestion, and
   follows the [Wait policy](#wait-policy): an unattended session denies when
   nobody answers, an attended one leaves the terminal dialog up. If the bridge's
   own PreToolUse request already handed the call to that dialog, the phone isn't
   asked twice; if you approved the call on the phone seconds earlier, the second
   check's dialog is approved for you. Under `dontAsk` this event only fires for a
   hook's "ask", never for calls `dontAsk` denies on its own. The separate filename
   lets a host that hasn't deployed the new hook skip the registration (via
   `run-if-present`); deploy it everywhere before adding the registration.
4. **Allowlist the bridge scripts** so the drain procedure runs prompt-free (the
   session drains via fixed scripts, not ad-hoc bash). Add to `permissions.allow` in
   `~/.claude/settings.json`:
   ```json
   { "permissions": { "allow": [
       "Bash(~/.telegram-bridge/telegram-inbox.sh:*)",
       "Bash(~/.telegram-bridge/telegram-send.sh:*)"
   ] } }
   ```
   Each drain is `telegram-inbox.sh drain|ack <thread>` + `telegram-send.sh` replies —
   a fixed, allowlistable command set instead of per-call bash whose `$(...)` /
   variable expansion would dodge the allowlist and prompt you on every housekeeping
   step (especially once the session is gated).

5. **Alert hooks** (phone alerts for "blocked on you" and "done"): register
   `telegram-alert.py` for Notification and Stop in `~/.claude/settings.json`:
   ```json
   { "hooks": {
       "Notification": [ { "matcher": "elicitation_dialog",
         "hooks": [ { "type": "command", "timeout": 10,
           "command": "~/.telegram-bridge/telegram-alert.py" } ] } ],
       "Stop": [ { "hooks": [ { "type": "command", "timeout": 10,
           "command": "~/.telegram-bridge/telegram-alert.py" } ] } ] } }
   ```
   It alerts only in bridged sessions, once per event. "Done" fires at Stop when a
   turn ends without replying in its topic: once per turn end, and at most once
   per 2 minutes per session so a `/loop` doesn't page every minute. Claude Code's
   idle prompt never alerts: it fires about a minute after the same turn end, so
   it would repeat "Done". "Blocked" fires for an elicitation dialog, which waits
   mid-turn, at most once per 10 minutes per session (permission prompts and
   AskUserQuestion are already forwarded). Alerts name the session by its project
   directory and never include message content ("✅ Done in incoming-transmission").
   A `claude -p` that a bridged session runs inherits the session's topic
   variables, so the hook skips any claude it can identify as started by the
   topic's session (by the pid recorded for the topic, else by a claude above
   it). If it finds no process named `claude` at all, it alerts anyway. The bot
   token comes from this host's router config, not the session env, so
   keyboard-started sessions alert too: the rendered launchd plist while the
   router is installed, else a `~/.telegram-bridge/bridge.env` file (mode 600)
   with a `TELEGRAM_BRIDGE_BOT_TOKEN=...` line, which you create. The send has a 3s
   timeout. On failure the alert is spooled to
   `~/.local/state/telegram-bridge/alert-spool.jsonl`, and the router sends it on its
   next sweep: alerts under 15 minutes old as written, older ones folded into one
   "N alerts missed" note per topic, and ones over a day old or rejected by Telegram
   (for example a deleted topic) dropped.

## Commands

Typed by you in a topic:

| Command | Action |
|---------|--------|
| `/status` | session cwd + processed count |
| `/context` | live context gauge (non-destructive) |
| `/compact` | roll this session over to a fresh one now (PAK transfer) |
| `/end` | detach: close the topic, remove the registry (the session runs no cron) |
| `/dir <name\|path>` | change working dir (alias from `dir-aliases.json` or literal) |
| `/dirs` | list directory aliases |

Anything else is a task/question for the session — including other `/` text like
`/review`, which is passed through so skills can be driven from the phone.

Typed in the control group (handled by the Massive):

| Command | Action |
|---------|--------|
| `/new [dir] [intent note]` | deploy a new Invader (spawn a session) attached to its own topic; trailing text is an optional intent note the session starts with |
| `/attach [n\|window\|all]` | adopt an existing, unattached session into its own topic; no arg lists candidates (by project name), `all` binds every one |
| `/whoami` | chat_id, your user_id, current topic |
| `/sessions` | list attached sessions |

> **ℹ️ `/new` spawns are unattended but gated.** A spawned session runs with broad
> tool access, but under the default `spawned_mode: "risk-tiered"` every dangerous
> tool call (Write/Edit, risky Bash, non-allowlisted MCP) is routed to your phone
> for tap-to-approve before it runs — the same gate every bridge session uses. Set
> `spawned_mode: "auto-allow"` in `~/.telegram-bridge/permissions.json` only if you
> want a fully autonomous spawn with no round-trip.

## Customizing agent behavior

The bridge ships agnostic: by default it injects only transport mechanics and lets
the session behave like normal Claude (see
[Philosophy](#philosophy-transport-not-workflow-opinion)). Everything else — reply
style, context restore, journaling, save-on-rollover — is a **lifecycle hook** you
configure. None impose a workflow; the defaults make a fresh install behave like
plain Claude over the transport.

### Lifecycle hooks

Four small text files in `~/.telegram-bridge/lifecycle/`, each run at one moment in
a session's life. The session reads the relevant one **live** at that moment, so
edits take effect on the next attach/rollover/`/end` with no restart. The installer
seeds them from `*.example.txt` (which double as docs); lines starting with `#` and
blank lines are ignored.

| Hook | Runs when | Default (shipped) |
|------|-----------|-------------------|
| `style.txt` | every session, on attach — formats its replies | empty → normal formatting |
| `start.txt` | a **spawned** session is born (`/new` or rollover replacement) — restore context | read the handoff file if present |
| `save.txt` | a session **rolls over** (compaction handoff) — persist context | summarize state into the handoff |
| `end.txt` | a session ends (`/end`) — before detaching | empty → just detach |

`style`/`end` ship empty (pure preference). `start`/`save` ship a functional
agnostic default, because rollover continuity needs *some* save/restore — but the
mechanism is yours to swap. The one hard rule: whatever `save.txt` does, it MUST
leave the handoff at `SESS/context-restore.md`, since that's what the replacement
restores from. An interactive `/telegram` attach runs only `style` (it's already
live; restoring would clobber it).

Each `*.example.txt` includes an optional [gstack](https://garryslist.org) pointer
in a comment (e.g. `/context-save` / `/context-restore`) — uncomment to use it, or
write your own. Claude Code's **native auto-compact** remains the ultimate backstop
if you leave the handoff machinery alone.

## Known issues

Early release. Beyond the [Caveats](#caveats), these specific items are known:

- **AskUserQuestion over Telegram.** A bridge session asks you through the
  **AskUserQuestion MCP server** (`telegram-auq-mcp.py`): single-select renders
  one-tap buttons (or type a number / free text); multi-select renders a toggle
  keyboard (tap to check, then **Done**) and returns a `list[str]`. A **typed** reply
  works for both — a number picks that option, free text is an "Other" answer, `1 3`
  picks several, and input it can't read (out-of-range numbers, numbers mixed with
  stray words) gets re-asked instead of silently partial. The MCP server is **pinned
  at session start** — edits to it need a session restart (`/compact` or a fresh
  `/new`) to take effect. The legacy `telegram-askuserquestion-hook.py` is unused:
  native AskUserQuestion is disabled in spawns and PreToolUse hooks don't fire for it.
- **Permission hook must live in `settings.json`.** Claude Code does not load
  PreToolUse hooks from `settings.local.json` in spawned/headless sessions, so the
  Tier-2 gate must be registered in `~/.claude/settings.json` (see
  [Claude Code wiring](#claude-code-wiring)). A `.local` registration silently never
  fires — the symptom is gated tools getting hard-denied instead of prompting.

## Configuration

| File (`~/.telegram-bridge/`) | Purpose |
|------------------------------|---------|
| `dir-aliases.json` | short names → paths for `/dir` and `/new` (yours; gitignored) |
| `compaction.json` | `trigger_pct`, `warn_pct`, `kill_old`, `backstop_seconds`, `context_interval_seconds`, `poll_lock_ttl_seconds`, `handoff_lock_ttl_seconds`; reconciliation: `reconcile_interval_seconds`, `reconcile_grace_seconds`; wedge auto-clear: `wedge_dwell_seconds`; topic reaper: `topic_reaper_enabled` (default off — `deleteForumTopic` is irreversible), `topic_ttl_seconds` (default 7d), `topic_reap_interval_seconds`; window reaper: `window_reaper_enabled` (default off — `kill-window` is irreversible), `window_reap_grace_seconds`, `window_reap_interval_seconds`; hung-MCP recovery: `mcp_hang_recovery_enabled` (default off), `mcp_hang_dwell_seconds`; context gauge: `model_windows` (`{"<model-id substring>": <tokens>}`, overrides the built-in window guess, longest match wins) |
| `permissions.json` | bridge-session permission posture: `risk-tiered` (default), `ask`, `auto-allow`, or `defer` (sessions keep Claude Code's own permission flow, and an attended session's dialogs still reach the phone; `/new` spawns stay risk-tiered) |
| `spawned-allow.json` | persisted "always allow" rules (grown by the hook on ✅ Always allow; auditable JSON) |
| `lifecycle/{style,start,save,end}.txt` | per-event behavior hooks (read live; gitignored). See [Customizing agent behavior](#customizing-agent-behavior) |

Identity (owner username, user id, chat id) is **not** in any file — it's captured
into `~/.local/state/telegram-bridge/state.json` on first contact with the bot.

| Env var | Purpose |
|---------|---------|
| `TELEGRAM_BRIDGE_BOT_TOKEN` | bot token (required; never passed on argv) |
| `TELEGRAM_BRIDGE_ALLOWED_USERNAME` | locks the bridge to your Telegram handle |
| `INCOMING_TRANSMISSION_PREFIX` | install dir (default `~/.telegram-bridge`) |
| `TELEGRAM_BRIDGE_TMUX` / `_CLAUDE` | override tmux / claude binary paths |
| `TELEGRAM_BRIDGE_TMUX_SOCKET` | tmux socket (`-L`) for spawned sessions and the router (default `default`); baked into the daemon at `telegram-bridge start` |
| `TELEGRAM_BRIDGE_TMUX_SESSION` | tmux session that spawns open windows in (default `claude`); baked in the same way |
| `TELEGRAM_BRIDGE_SPAWN_BACKEND` | where `/new` opens sessions: `tmux` (default) or `rex`; baked in the same way. A compaction rollover stays in the replaced session's terminal |
| `TELEGRAM_BRIDGE_REX` | path to the `rex` CLI (default `~/.local/bin/rex` if present, else `rex` on `PATH`); baked in the same way |
| `TELEGRAM_BRIDGE_REX_SESSION` | Rex session that Rex spawns open blocks in (default: Rex's own choice); baked in the same way |
| `TELEGRAM_BRIDGE_REX_WRAPPER` | command a Rex spawn runs claude through to load the `~/env` credential layer (default `~/bin/with-env-layer` if executable; set empty to skip); baked in the same way |

## Daemon control

```bash
telegram-bridge start|stop|restart|status|log
```

The same commands drive launchd on macOS and `systemctl --user` on Linux.

## Security notes

- **Owner-locked**: only the bootstrapped Telegram user is accepted; others are
  dropped. The daemon **refuses to start** unless an owner is configured — either
  `TELEGRAM_BRIDGE_ALLOWED_USERNAME` is set, or `state.json` already has an owner.
  This narrows the bootstrap-hijack window (where the first person to message the
  bot becomes the owner) to "you set your handle, then you message the bot".
- The bot token is read from the environment, never placed on a command line.
- **Token in the plist**: `telegram-bridge start` renders the bot token into the
  launchd plist under `~/Library/LaunchAgents/`. That file is
  `chmod 600` (owner-only) right after rendering so the token isn't group/world
  readable. A stronger option — keeping the token out of the plist entirely (e.g.
  sourcing it from the Keychain or a separate 600 env file the daemon reads at
  startup) — is a future improvement; `chmod 600` is the accepted minimum for now.
  On Linux the token stays out of the unit: it lives in
  `~/.telegram-bridge/bridge.env` (mode 600), loaded with `EnvironmentFile=`.
- Bridge sessions are **gated by default** (`spawned_mode: "risk-tiered"`): every
  dangerous tool call (Write/Edit, risky Bash, non-allowlisted MCP) is routed to
  your phone for tap-to-approve before it runs — the same model for `/new` spawns and
  `/telegram`-attached sessions. `auto-allow` (fully autonomous, no round-trip) is
  opt-in; set it only if you accept that a phone message can then drive a session
  that edits files and runs tools unattended.

## Caveats

- **Installer lightly tested.** The runtime is proven and in daily use; the
  packaged `install.sh` and wiring steps are newly extracted and not yet run from a
  clean clone by a third party. See the status banner up top.
- **Linux is newer.** The `systemd --user` layer is tested against stubbed
  `systemctl` only; the first real run is on a Linux host. `/new` borrows your
  PATH from a login, interactive run of `$SHELL`; if that PATH lacks claude's
  directory the spawn falls back to a fixed PATH without your version-managed
  tools (node, uv, asdf). Check a spawned session's PATH on first use.
- **Rex: partial parity.** `/attach` lists only tmux panes, and the window reaper
  is tmux-only. Bind a running Rex session with `/telegram` inside it instead.
- **Claude Code specific.** Sessions are driven by keystrokes into a Claude Code
  TUI and rely on Claude Code skills, hooks, and MCP. This is not a generic
  LLM/agent bridge.
- **gstack defaults (configurable).** The lifecycle hooks ship a functional default
  for the save/restore that rollover continuity needs; each example documents the
  gstack version (`/context-save` / `/context-restore` / `/track`). Style,
  restore-on-start, and journal-on-`/end` are all hooks, none baked into behavior.
  See [Customizing agent behavior](#customizing-agent-behavior).
- **Telegram setup gotchas.** The group MUST have **topics/forum mode enabled**,
  and the bot MUST be a group **admin** to create topics and read messages.
- **Elevated autonomy.** Bridge sessions run with broad tool access. By default
  (`spawned_mode: "risk-tiered"`) dangerous calls are gated to your phone for
  approval; set `auto-allow` only if you want no round-trip. See
  [Security notes](#security-notes).
- **Single owner.** Bootstraps to one Telegram user; not multi-user.

## License

Beerware (Revision 42). See [LICENSE](LICENSE).
