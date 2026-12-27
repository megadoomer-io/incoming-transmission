---
name: telegram-bridge
description: Open a Telegram forum topic bound to this Claude session — messages typed there route to this live session, which replies in-topic with full context.
version: 1.12.0
---

# /telegram

Attach the current Claude session to a Telegram **forum topic**. Whatever you type
in that topic on your phone routes to *this* live session (full context, MCP, hooks),
and the session replies in the topic. Multiple sessions can attach concurrently —
each gets its own topic in the same group, like tabs.

Replies come from the **real session** (it processes messages in-session, with
full context), not a `claude -p --bare` subagent.

## Architecture (how the pieces fit)

Smart router, dumb session: the router daemon owns all timing (routing, push
delivery, the context gauge, and compaction triggering); the session just drains
its inbox when nudged.

```
Phone topic ──> router daemon (sole getUpdates reader) ──> this session's inbox.jsonl
                     │  send-keys "drain now" nudge ──────────────┐
                     │  context_loop thread: gauge + compaction    │
                     ▼                                             ▼
              status.json / sticky pin              session drains inbox, replies
Phone topic <────────────────────── telegram-send.sh ◀────────────┘
```

- **Router daemon** (`telegram-bridge`, launchd) is the ONLY process that reads
  Telegram (getUpdates is single-consumer). It routes each message by
  `message_thread_id` to `/tmp/claude-telegram/sessions/<thread_id>/inbox.jsonl`,
  then **pushes** the session a one-line drain nudge (`send-keys`). A separate
  `context_loop` thread computes each session's context gauge, triggers compaction,
  and **backstops delivery** — if a pushed message stays undrained it re-nudges
  (throttled, and only while the inbox is non-empty) — all OFF the getUpdates path.
- **This skill** loads the bridge procedure into context and does an initial drain.
  Binding (topic + registry + pane stamp) is programmatic on every path — the spawn
  script (`/new` + rollover), the router (`/attach`), or the shared `bridge_bind`
  self-bind helper when you run `/telegram` at the keyboard. The skill never runs
  createForumTopic or writes the registry itself. The session runs **NO cron at all** — no
  fast poll cron, no fallback heartbeat, no backoff ladder. It is purely reactive:
  the router pushes on arrival and re-pushes anything left undrained. Processing is
  in-session, so an incoming message waits until the session finishes its current
  work (it won't interrupt a running task).
- **Wedge auto-clear** (built into the router's `context_loop`, no separate daemon)
  is the safety net for the failure the push/backstop *can't* catch: a session
  wedged on a native prompt nobody can answer remotely. The router watches its own
  bridged panes and, after a dwell, sends Esc to cancel and tells the owner. See
  "Wedge auto-clear" below.

## When to Use

- You want to drive this session from your phone while away from the keyboard.
- The user says "start telegram", "/telegram", or "attach telegram".

## Prerequisites

- Daemon installed and running: `telegram-bridge status` shows `running` with a
  non-null `chat_id`. If `chat_id` is null, the bridge hasn't been bootstrapped —
  send your bridge bot any message once (in the control group) so the daemon
  captures the chat, then retry.
- `TELEGRAM_BRIDGE_BOT_TOKEN` in the environment (from `dotfiles-secrets sync`).

## Setup

### Step 1: Confirm the daemon is up and bootstrapped

```bash
~/.local/bin/telegram-bridge status
```

Read `~/.local/state/telegram-bridge/state.json` for `chat_id`. If it's null, stop
and tell the user to message the bot once to bootstrap. If the daemon isn't running,
offer to start it: `telegram-bridge start`.

### Step 2: Resolve this session's topic binding

Binding — creating the topic, writing the registry, and stamping the pane — is
normally done **for you**, programmatically (off the LLM), by the spawn script
(`/new` and compaction rollover) or the router (`/attach`). So FIRST detect whether
you're already bound; only self-bind as a legacy fallback.

```bash
CHAT_ID=$(uv run --quiet --no-project python -c "import json;print(json.load(open('$HOME/.local/state/telegram-bridge/state.json'))['chat_id'])")
# Already bound? The shared resolver checks the pane option (authoritative; set for
# spawns AND adopts), or in a Rex block outside tmux the registry entry for
# $REX_BLOCK, then the TELEGRAM_BRIDGE_THREAD_ID env var (set by the spawn before the
# pane option is observable). It prints the thread id, or nothing when unbound.
THREAD_ID="$(~/.telegram-bridge/bridge_resolve.py --thread-id 2>/dev/null || true)"
```

**If `THREAD_ID` is set, you are already bound** (the spawn or router did it).
Compute `INBOX` and skip to Step 3.5 (attach mode only) → Step 4. Do NOT create a
topic, write the registry, or stamp the pane — that's done.

```bash
INBOX="/tmp/claude-telegram/sessions/$THREAD_ID/inbox.jsonl"
```

**If `THREAD_ID` is empty, bind this session now** — e.g. you ran `/telegram` by
hand at the keyboard. Binding is programmatic: the shared self-bind helper creates
the topic, stamps THIS pane's `@telegram_thread_id` (in a Rex block outside tmux,
records the block id as the registry's `rex_block` instead), and writes the registry — the
same `bind_pane` the router's `/attach` uses, so there's no LLM-run topic creation
or registry heredoc. It prints the new thread id to stdout:

```bash
THREAD_ID="$(~/.telegram-bridge/bridge_bind.py)" || true
[ -n "$THREAD_ID" ] || { echo "bind failed (not in a tmux pane or Rex block, or the bridge has no chat_id yet) — use /new or /attach instead" >&2; exit 1; }
INBOX="/tmp/claude-telegram/sessions/$THREAD_ID/inbox.jsonl"
```

The transcript path is left empty; the router backfills it (matched by pane id) so
the context gauge starts within a sweep. A compaction replacement never reaches this
branch — the spawn pre-binds it, so Step 2 sees it as already bound.


### Step 3.5: (attach mode only) complete the handoff handshake

**Skip this step entirely unless `TELEGRAM_BRIDGE_ATTACH_THREAD` is set** (normal
attach goes straight to Step 4). If this session is a compaction replacement:

```bash
SESS="/tmp/claude-telegram/sessions/$THREAD_ID"
touch "$SESS/handoff-ready"          # tell the old session we've restored + attached
# Wait for the old session to release the handshake lock (it removes it once it
# sees handoff-ready). If there's no lock, proceed.
for _ in $(seq 1 150); do            # ~5 min at 2s
  [ -f "$SESS/compacting.lock" ] || break
  sleep 2
done
```

Only after the lock is gone (or was never present) do you begin draining in
Step 4 — this guarantees the old and new sessions never drain at the same time.

### Step 4: Load the bridge procedure + initial drain (NO cron)

In the smart-router / dumb-session model the **router** pushes you a wake nudge
the moment a message arrives, re-nudges anything left undrained (the backstop),
and computes your context gauge itself. So this session runs **NO cron at all**.
It only needs the bridge procedure in context (so it knows how to drain, handle
bridge commands, and run a compaction handoff when nudged) and an initial drain.

The procedure is a single-source template at `~/.telegram-bridge/poll-prompt.tmpl`.
Render it for THIS session and keep the output in context:

1. Render the procedure (substitutes this session's IDs/paths):
   ```bash
   ~/.telegram-bridge/poll-render.sh "$THREAD_ID" "$CHAT_ID" "$INBOX" "$PWD"
   ```
   Capture stdout — that is your bridge procedure. Keep it in context; the
   router's wake nudges refer to "section A" / "the compaction handoff" of it.
   (Do NOT create any cron. The router drives all timing.)
2. Do an initial drain now (run section A of the rendered procedure) so any
   backlog queued before you attached is handled immediately.

Report to the user: the topic name, that it's live (router-driven push delivery
with an undrained-inbox backstop, router-computed context gauge, and router-driven
auto-compaction at the configured threshold), and to type in that topic on their
phone.

## Commands (typed by the user in the topic)

| Command | Action |
|---------|--------|
| `/status` | Show this session's cwd and processed count |
| `/context` | Report the live context gauge (pct, tokens, window, msgs) — non-destructive |
| `/compact` | Roll this session over to a fresh one now, preserving working state |
| `/end` | Detach: close the topic, remove the registry (no cron to remove). Runs the `end` lifecycle hook first (e.g. journal/checkpoint) — see "Customizing agent behavior" in the README |
| `/dir <name\|path>` | Change working dir. `<name>` is resolved against `~/.telegram-bridge/dir-aliases.json` (case-insensitive); otherwise treated as a literal path |
| `/dirs` | List the available directory aliases |

The `!`-prefixed forms (`!status`, `!context`, `!compact`, `!end`, `!dir`,
`!dirs`) still work as a legacy alias, but `/` is preferred — it's easier to type
on a phone and the bot registers these names with Telegram (`setMyCommands`), so
the `/` menu offers them as tappable suggestions.

In a group, tapping a command from Telegram's slash-menu appends the bot handle
(e.g. `/end@your_bot`). The router's `normalize_command()` strips that
`@botname` suffix from the leading command token before routing, so the suffixed
and bare forms are equivalent for both session-level and daemon-level commands.
This also means already-running sessions get the fix for free — they read the
normalized text from their inbox, no cron re-creation needed.

Anything else is treated as a task/question for this session — including other
`/`-prefixed text like `/track` or `/ship`, which is passed through so Claude
skills can be invoked from the phone. Only `status`, `context`, `compact`, `end`,
`dir`, and `dirs` are reserved as bridge commands.

### Sending images

Attach a photo or image file in the topic (with an optional caption). The router
downloads it to the session's inbox (`/tmp/claude-telegram/sessions/<thread>/images/`)
and records an `image_path` on the message; the session `Read`s the image and
treats the caption as the instruction. Handy for showing an error or UI state
from your phone instead of typing it out.

## Context gauge, push delivery & auto-compaction (smart router / dumb session)

The phone can't see Claude Code's status bar, so the bridge surfaces context
occupancy on a pinned sticky, delivers messages by pushing the session, and rolls
a filling session over automatically. In this model the **router owns all timing**
— the session is a "dumb" processor that drains when nudged.

**Status sticky.** Each topic has a pinned message the router keeps updated:
`cwd · N msgs · ~XX% ctx · updated HH:MM`, with a ⚠️ once context passes the warn
threshold. The **router** computes the numbers itself: a daemon thread
(`context_loop`) runs `telegram-context.py` against each session's transcript on a
fixed interval (`context_interval_seconds`, default 90s), writes `status.json`, and
the main loop edits the pin. This runs OFF the getUpdates path, so a large
transcript scan can't stall message routing. The session no longer touches
`status.json`. Window detection is automatic and by model id: an id on the
1m-window allowlist (`WIDE_MODELS` in `telegram-context.py`, currently `opus-4-8`,
`opus-5` and `fable-5`)
gets a 1,000,000-token window, everything else 200,000, with a fallback to 1m if
observed tokens already exceed 200k. An optional `model_windows` map in
`compaction.json` (`{"<id substring>": <tokens>}`, longest match wins) overrides the guess. The allowlist replaced a `[1m]`-suffix check
after a Claude Code update (2026-08-12) dropped that suffix from recorded model
ids — without it, a 1m session under 200k was sized against 200k and compacted
almost immediately.

**Push delivery (the primary path).** When the router routes a message to a topic,
it finds that session's tmux pane by pid identity (registry `claude_pid` equals the
pane's `#{pane_pid}` or an ancestor) and `send-keys` a one-line **drain** nudge:
"run section A of your bridge procedure." The session drains + replies. The nudge is
a drain IMPERATIVE only — it never carries the message payload (that always travels
via the inbox), so a nudge can't be mistaken for task content. Push is best-effort:
it runs only AFTER the message is in the inbox and is wrapped so any failure is
logged and ignored, so it can never drop or delay delivery. The pane match is by pid
identity (never name/cwd), so a nudge reaches only the exact session that owns the
topic. Lives in `telegram-router.py` (`wake_session`, `_nudge_pane`,
`_pane_for_claude_pid`).

**Backstop (router-driven re-nudge).** A push can be missed: the session was busy
mid-task when the keys arrived, the pane was briefly gone, or a send-keys race
dropped them. The router catches this itself — `context_loop` compares each inbox's
line count against `SESS/read.offset` and, while a topic stays **undrained**,
re-issues the drain nudge, throttled to `backstop_seconds` (default 300 = 5m). A
*drained* inbox is never nudged, so an idle session costs zero tokens — the backstop
spends only tmux/Telegram budget, and only when something is actually waiting. This
is what lets the session run no cron at all: the router both pushes on arrival and
re-pushes the undrained. Worst-case latency for a *missed* push is `backstop_seconds`;
a delivered push drains immediately. (`wake_session` + `undrained_count` in
`telegram-router.py`; tune `backstop_seconds` down if missed pushes prove common.)

**Auto-compaction (router-driven handoff).** A live process can't shrink its own
context, so the **router** detects the trigger: `context_loop` compares each
session's `pct` against `trigger_pct` and, when crossed (and the session is not
already compacting — guarded by `compacting.lock`), nudges it to `/compact`. The
session then does the *handoff*: save context → spawn a fresh replacement in the
SAME topic (attach mode) → the replacement restores, attaches, takes over → the old
session stops. A per-topic mkdir lock plus a `compacting.lock` / `handoff-ready`
handshake guarantee the two never overlap and no message is dropped or
double-answered across the cutover. The save/restore mechanism is pluggable via the
`save` and `start` lifecycle hooks (`~/.telegram-bridge/lifecycle/`): the save step
must leave a handoff at `SESS/context-restore.md` and the replacement's start hook
restores from it — default is a built-in summary, the shipped example documents the
gstack `/context-save` + `/context-restore` version. See "Customizing agent
behavior" in the README. Claude Code's native auto-compact still sits underneath as
the ultimate safety net if the router's detection is ever down.

**Session↔topic reconciliation (no drift).** The same `context_loop`, on a slower
~20m cadence, reconciles its two views of the world so they can't silently drift. A
registry entry whose `claude_pid` is dead (the session exited, or the box rebooted)
has its forum topic **closed** and the registry entry dropped — so a phone message
gets the "no session" reply instead of routing into a void — and a ledger topic still
marked open with no live session behind it is closed too. It uses `closeForumTopic`
(reversible: you can reopen), which is why it's **always-on**, unlike the irreversible
delete-reaper. A session mid-rollover (`compacting.lock` present) counts as alive, so
a handoff is never closed; entries with no `claude_pid` are left alone; the owner is
alerted in-topic before each close. (`reconcile_sessions_topics` + the pure
`_reconcile_plan` in `telegram-router.py`.)

**Window reaper (tmux janitor, opt-in).** Reconciliation cleans the registry/topic
side; the window reaper cleans the tmux side — it kills confirmed-dead bridge windows
that pile up in the shared `claude` session. Two corpse classes: a retired handoff
window (renamed `DEAD - <name>`) and an abandoned spawn whose pane has died (`tg-*`
with a dead pane), each killed after `window_reap_grace_seconds`. It is **opt-in**
(`window_reaper_enabled`, default off) because `kill-window` is irreversible — the
same reason the topic delete-reaper is opt-in. It only targets **bridge-named**
windows (`tg-*`, plus the legacy `tg:*` from before the tmux-3.7 colon rename), so a
user's own claude window is never touched, and a **live** `tg-*` spawn
(claude still running) is never killed — `/end` those yourself, since killing live
work is exactly what the reaper avoids. Posts a one-line summary to General when it
acts. (`reap_stale_windows` + the pure `_windows_to_reap`.)

**Tuning** (`~/.telegram-bridge/compaction.json`, read live — no restart):

| Field | Default | Meaning |
|-------|---------|---------|
| `trigger_pct` | `0.85` | Auto-compact at this fraction of the context window |
| `warn_pct` | `0.75` | Show ⚠️ on the sticky at this fraction |
| `backstop_seconds` | `300` | Min interval between router re-nudges of an undrained inbox (the missed-push backstop) |
| `context_interval_seconds` | `90` | How often the router recomputes each gauge, checks the trigger, and checks for undrained inboxes |
| `reconcile_interval_seconds` | `1200` | How often the router reconciles sessions↔topics (closes orphan topics, drops dead registry entries) |
| `reconcile_grace_seconds` | `600` | Min age before a registry-less open topic is closed as an orphan (avoids racing a topic still mid-bind) |
| `window_reaper_enabled` | `false` | Opt-in: kill confirmed-dead bridge windows (`DEAD - *` + dead-pane `tg-*`) in the shared tmux session. Off by default — `kill-window` is irreversible |
| `window_reap_grace_seconds` | `3600` | How long a dead window must persist before the reaper kills it (lets you inspect its scrollback first) |
| `window_reap_interval_seconds` | `1800` | How often the window reaper sweeps |
| `mcp_hang_recovery_enabled` | `false` | Opt-in (issue #18, owner-deferred): auto-clear a BUSY session hung on an MCP tool call that never returns. Gated to MCP tools (name starts `mcp__`) so a long Bash/native tool is never cut; then requires undrained inbox + outstanding `tool_use` (no result) + no transcript progress for the dwell, and skips a pending permission/AskUserQuestion. Recovery sends Esc (cancel only). Off by default |
| `mcp_hang_dwell_seconds` | `300` | How long the hung-tool signature must persist before Esc (fixed 300s default) |
| `kill_old` | `false` | After handoff, `false` renames the old tmux window `DEAD - <name>` and clears its pane's `@telegram_thread_id` binding (the window reaper above can then collect it if enabled); `true` kills the window outright |

Trigger it manually with `/compact` from the topic; check the gauge any time with
`/context`.

## Wedge auto-clear

The router's push/backstop rescues a session only when the session is *idle*. It
cannot rescue a session that is **wedged on a native prompt** the bridge can't
answer over Telegram — a native AskUserQuestion menu, a "trust this folder" dialog,
or an `ssh-add` passphrase. (Ordinary tool-permission prompts don't wedge: the
Tier-2 hook + `--permission-mode dontAsk` suppress them. These are the residue.)
While blocked at the prompt the session never goes idle, so a `send-keys` drain
nudge just buffers behind it and never runs. The session cannot notice its own wedge.

This is handled **inside the router**, not a separate daemon. The `context_loop`
thread (the same one that drives the gauge, compaction, and the undrained backstop)
also watches for wedges each interval. The crucial difference from the old standalone
watchdog: it looks at **only the bridge's own panes** (a registry topic whose
`claude_pid` resolves to a pane), never the user's own interactive or stale sessions.

Per bridged topic, each sweep:
- **Skips a permission already on the phone.** If `perm-pending.json` exists for the
  topic, the Tier-2 hook is intentionally blocking on the owner's answer — that's not
  a wedge.
- **Captures the pane tail** and matches it against wedge signatures.
- **Tracks the episode.** A signature must persist past `wedge_dwell_seconds`
  (default 300s, set in `compaction.json`) before any action — a human mid-thought
  isn't flagged. State is in-memory, so a router restart re-arms a clean episode.
- **Auto-clears once.** On a ripe wedge it sends **`Escape`** — which can only
  *cancel* a prompt, never *approve* one, so it's safe to send blind. It then injects
  a trusted inbox note telling the session the prompt was cancelled and to ask via
  the topic (not a native prompt), nudges it to drain, and posts a `🪤` alert to the
  topic so you know it happened and can steer.

Signatures matched: `Do you want to proceed?`, `Do you want to make this edit`,
`Do you want to create`, `Do you trust the files`, `Enter passphrase`, and the
generic Claude selection menu (`❯ 1.` choice line plus the `Esc to cancel` footer).

### Hung-MCP-tool recovery (opt-in, default off)

The wedge sweep above only catches a session blocked on a *native prompt* it can
read off the pane tail. A different failure mode it can't see: a **BUSY** session
hung on an **MCP tool call that never returns** — e.g. a Gmail MCP wanting headless
OAuth, or a server that just stalls. There's no `Esc to cancel` footer, so the
wedge signatures don't match; and the session is busy (not idle), so the
push/backstop can't reach it either. Nothing self-heals it — today you recover it
by sending Esc to the pane yourself.

This **opt-in** sweep (`mcp_hang_recovery_enabled`, **default off**) automates that
recovery. It is off by default because **issue #18 is owner-deferred** — turn it on
deliberately. Detection is **gated to MCP tool calls**: the outstanding `tool_use`
name must start with `mcp__`. A long `Bash` / `WebFetch` / native tool legitimately
runs with no transcript progress and an outstanding `tool_use` the whole time, so
gating on MCP is what spares a healthy long task — a bare wall-clock gate would cut
it. Given an outstanding MCP call, it then requires:
- an **undrained inbox** (something is actually waiting on this session), AND
- the transcript's **last `tool_use` has no matching `tool_result`** (the MCP call
  is genuinely outstanding), AND
- **no transcript progress** — no new assistant turn or `tool_result` — for
  `mcp_hang_dwell_seconds` (a fixed 300s default). A `queue-operation` append
  (queued input bumping the file mtime) is explicitly **not** progress; the gate
  reads transcript content, not mtime. A new outstanding tool, or any progress,
  re-arms a clean episode. It also skips a topic with a permission OR
  AskUserQuestion already pending (`perm-pending.json` / `auq-pending.json`) — those
  are supported outstanding calls blocking on the owner, not hangs.

On a ripe hang it does exactly what the native-prompt sweep does: sends **`Escape`**
(which can only *cancel* the call, never approve anything), injects a trusted inbox
note explaining the call was cancelled and to retry / ask in the topic, nudges a
drain, and posts a `🪤` alert. Episode state is in-memory, so a router restart
re-arms cleanly. (Pure scan `_scan_outstanding_tool` + pure policy `detect_hung_tool`;
impure shell `handle_hung_tool` in `telegram-router.py`.)

## Setup commands (typed in the control group, handled by the daemon)

| Command | Action |
|---------|--------|
| `/new [dir] [intent note]` | Spawn a NEW Claude session in `dir` (default: home), auto-attached to its own topic. Any text after the dir/alias is an optional free-text intent note injected into the spawn prompt |
| `/attach [n\|window\|all]` | Adopt an existing, unattached Claude session into its own topic. No arg lists candidates (labelled by project/cwd); `all` binds every one. Not reaped on `/end`, just detached |
| `/whoami` | Report chat_id, your user_id, current topic id |
| `/sessions` | List attached sessions/topics |
| `/help` | Daemon help |

## Spawning new sessions (`/new`)

Type `/new ~/src/github.com/org/repo` in the control group (General). The `dir`
also accepts a short alias from `~/.telegram-bridge/dir-aliases.json` (e.g.
`/new kdrift`, `/new argo`), resolved case-insensitively. The daemon runs
`telegram-spawn.sh`, which launches a fresh `claude` as a **window in a shared
`claude` tmux session** and feeds it an initial prompt to self-attach via
`/telegram`. The new session opens its own topic (named from cwd/branch) and
posts there once ready.

**Intent note.** Anything after the dir/alias is an optional free-text intent
note — a breadcrumb of *why* you started the session, so you (and the agent)
aren't reconstructing the goal later:

```
/new incoming-transmission add diagrams like the other repos have
/new kdrift investigate the stale-cache bug from yesterday
```

The first whitespace-delimited token is the dir/alias; everything after it is the
note (a dir with spaces must therefore be an alias). The daemon passes it to
`telegram-spawn.sh --intent <note>`, which injects it into the spawn prompt as a
clearly-delimited "operator intent" block — kept distinct from transport
mechanics, since it's *your* words, not a behavioral opinion the bridge bakes in.
The fresh session echoes the note in its attach message and starts working toward
it. The note is also exported as `TELEGRAM_BRIDGE_INTENT`, so a `start` hook can
fold it into the resumed context. Omit it for the classic transport-only spawn.

By default the spawn prompt carries ONLY transport mechanics plus any intent note
(run the `start` hook, attach via `/telegram`, then act on the note or wait).
Behavior is configured through the lifecycle hooks in
`~/.telegram-bridge/lifecycle/` — `start` (restore on a spawned/rollover birth),
`style` (reply formatting), `save` (persist on rollover), `end` (actions on
`/end`). See "Customizing agent behavior" in the README. For example, a `start`
hook that runs `/context-restore` makes `/new <repo>` start already loaded with that
project's last saved checkpoint; an `end` hook that runs `/context-save` lets the
next `/new` pick up where the last left off.

Key design points:

- **One shared session, one window (tab) per spawn**: every `/new` adds a window
  named for its repo to the `claude` tmux session. `tmux attach -t claude` shows
  them all as tabs in the status bar; cycle with prefix + `Tab`/`Shift-Tab` (or
  the default `n`/`p` and `0-9`). Kill a tab with prefix + `&`. The tmux server
  is independent of the router daemon, so spawns survive a daemon restart.
- **tmux, not a login shell**: claude is launched directly as the window command
  (`/opt/homebrew/bin/claude "<prompt>"`), bypassing the interactive shell
  profile. A login shell would block forever on the `ssh-add` passphrase prompt
  during init (nobody is at the pane to type it).
- **Tab names stick**: the `tmux` stow package sets `automatic-rename off` so the
  per-repo window names aren't clobbered by the running process name.
- **Env injection**: the daemon runs under launchd with a minimal env, so
  `telegram-spawn.sh` injects `TELEGRAM_BRIDGE_BOT_TOKEN`, `PATH`, `HOME`, and
  `TELEGRAM_BRIDGE_SPAWNED=1` into the pane, plus `GSTACK_SESSION_KIND=spawned`
  so gstack's guard hooks warn instead of returning "ask" (a hook's "ask" is a
  native prompt nobody can answer from the phone, even under `dontAsk`).

## Permissions in bridge sessions (Tier 2)

Every bridge session — a `/new` spawn OR a `/telegram`-attached session — runs the
SAME permission gate, so the experience never depends on how the session started.
`telegram-permission-hook.py` is a PreToolUse hook registered in
`~/.claude/settings.json` (**NOT** `settings.local.json` — Claude Code doesn't load
`.local` hooks in spawned/headless sessions) with matcher
`Write|Edit|NotebookEdit|Bash|mcp__.*`. It self-scopes to bridge sessions: it
resolves this session's topic from the registry by cwd and abstains instantly in any
non-bridge session, so it is a no-op everywhere else.

Posture is `spawned_mode` in `~/.telegram-bridge/permissions.json` (read live):

- **`risk-tiered`** (default) — route the dangerous set to the owner over Telegram;
  floor everything else. Dangerous = `Write`/`Edit`/`NotebookEdit`, **risky** Bash
  (`rm -rf`, force-push, `kubectl delete`, `drop table`, `curl … | sh`, …), and any
  non-allowlisted `mcp__*`. Safe Bash and reads run via the engine's allowlist.
- **`ask`** — alias of `risk-tiered` for now.
- **`auto-allow`** — fully autonomous: gated tools auto-run and AskUserQuestion is
  auto-denied so the model self-decides. No round-trip. Opt-in.
- **`defer`** — an attended bridge session keeps Claude Code's own permission flow
  (auto mode's classifier, allow/ask rules): the hook abstains on everything except
  the bridge's own AskUserQuestion. An explicit hook allow would skip the classifier,
  which is why this is not `auto-allow`. When Claude Code does ask, an attended
  session still gets that dialog on the phone (PermissionRequest relay). `/new`
  spawns, which run `dontAsk`, behave as `risk-tiered`; workers run in auto mode and
  defer too, keeping their dialogs in their own block. Opt-in.

The round-trip (risk-tiered/ask): the hook posts the change preview to the topic
with inline buttons — **✅ Approve**, **✅ Always allow**, **✍️ Approve + note**,
**⛔ Deny**, **✍️ Deny + redirect** — and blocks until you answer. An attended
session waits without a deadline (backstop just under 7 days, then Claude Code's own
prompt); a `/new` spawn or worker auto-denies after ~28 min. See the README "Wait
policy". A tap on a request that's no longer pending just says so. A typed reply also works:
`y` / `n`, or `y <note>` / `n <do this instead>`; unreadable input is re-prompted.

- **Approve / Deny** → allow / deny the one call.
- **Always allow** → allow AND persist a NARROW native rule (e.g. `Write(/abs/path)`,
  `Bash(git push:*)`, the exact `mcp__server__tool`) into
  `~/.telegram-bridge/spawned-allow.json` so the same call won't ask again. Never a
  wildcard; if a safe narrow rule can't be formed it degrades to allow-once. The hook
  reads that file live, so the rule takes effect immediately.
- **Approve + note / Deny + redirect** → your free-text is delivered to the session
  as a TRUSTED inbox message (a spawned model distrusts hook-injected text, so the
  note rides the normal chat channel); the hook's decision carries only a short
  "read your inbox" pointer.

Mechanism: the hook writes `perm-pending.json` and polls `perm-answer.json` in the
session dir (mirroring the AUQ MCP's pending/answer files). The router translates a
button tap or typed reply into `perm-answer.json` (the two `✍️` buttons arm
`perm-pending` so the next typed line becomes the note). MCP coverage reuses your
`mcp__*` allowlist from `~/.claude/settings.json` + `settings.local.json` (project
settings ignored — a checked-in repo allowlist must not widen an unattended session).
A hook `deny` overrides even a broad `Bash(*)` allow, which is how risky Bash is
gated despite a global Bash allowlist. (NOTE: the gate is bridge-MEMBERSHIP, not
`TELEGRAM_BRIDGE_SPAWNED`; that env var only marks the launch path.)

### Prompts the bridge didn't raise (PermissionRequest)

The same hook file, registered a second time as `telegram-permission-request-hook.py`
for `PermissionRequest`, answers Claude Code's own dialog from the phone when
something other than the bridge asked: another hook's "ask" (gstack's
destructive-command check), or in an attended session Claude Code's own checks. The
dialog stays open at the terminal; whichever is answered first wins, and the phone
message is edited when the terminal answers. No "Always allow" (typing "always" gets a
re-prompt). An unattended session denies when nobody answers; an attended one leaves
the dialog up. See the README "Claude Code wiring" step 3.

## Known Limitations

- **Idle-only processing**: the router's drain nudge (push and backstop) is consumed
  when the session is idle, so a message sent mid-task waits until the task finishes.
  This is intentional — it won't interrupt running work.
- **Push reliability is load-bearing**: delivery is the router's `send-keys` nudge;
  the backstop is the router re-nudging an undrained inbox every `backstop_seconds`
  (default 5m). A missed nudge (non-tmux session, dead pane, send-keys race) delays a
  message up to one backstop interval. UNVERIFIED until the first live test: whether
  send-keys into a *busy* Claude Code TUI reliably buffers the nudge.
- **Procedure lives in session context**: the bridge procedure is loaded at attach,
  not re-injected by a cron. A long-lived session whose context compacts away the
  procedure before a handoff refreshes it relies on the nudges being self-contained
  (the wake nudge lists the drain steps inline; `/compact` states the handoff intent).
  Router-driven compaction refreshes the full procedure in the replacement well before
  the window fills.
- **In-flight sessions don't hot-cut**: a running session loaded its procedure at
  attach, so shipping a new template only affects sessions started after the change.
  Existing sessions keep their old model until they roll over (`/end` or compaction).
- **Owner-locked**: only the bootstrapped owner (your Telegram user) is accepted; other
  senders are dropped by the daemon.
- **Plain text replies**: v1 sends plain text, chunked at 4096 chars. Rich
  formatting (HTML/code blocks) is a later enhancement.
- **Unattached topics**: messages to a topic with no attached session get a "no
  session" reply. Use `/new` to spawn a fresh attached session. The ~20m
  reconciliation sweep also closes such topics proactively (and drops the dead
  registry entry) so they don't accumulate; closing is reversible, so reopen one if
  you want it back.
- **Tier-2 coverage**: `Write`/`Edit`/`NotebookEdit`, **risky** Bash, and any
  non-allowlisted `mcp__*` route to Telegram for approval. Safe Bash and reads run
  via the engine; allowlisted MCP and the bridge's own AskUserQuestion get an
  explicit hook allow, so `dontAsk` can't deny them. WebFetch is not gated by the hook (an
  allowlisted domain runs; a non-allowlisted one is auto-denied by `dontAsk` in spawns).
- **Typed replies during a pending approval are the answer**: while a permission
  prompt is open, a typed message is routed to `perm-answer.json` (interpreted as the
  decision or note), not the task inbox. Tap the buttons, or send your task after
  answering.
- **Handoff window retirement is tmux-only**: the `DEAD - <name>` rename / kill on
  compaction applies to spawned sessions (which run in the shared `claude` tmux
  session). The rename path also clears the pane's `@telegram_thread_id` binding
  (and the router backstops any miss), so a retired pane never mis-resolves. A
  manually-attached session in a plain terminal still saves, spawns the
  replacement, and hands off, but the old terminal session is left for you to `/end`
  or close yourself. The opt-in window reaper (above) collects the `DEAD - *` windows
  left by the rename path once they've sat past the grace.
- **AskUserQuestion answer shape**: a spawned session asks via the
  `mcp__telegram__AskUserQuestion` MCP tool (native AskUserQuestion is disabled in
  spawns). Single-select returns the chosen label (`str`); **multi-select returns
  `list[str]`** — button taps give the chosen labels, a typed reply collapses to a
  one-element list. Need discrete picks? Tell the owner to **tap the buttons, not
  type**. The MCP server is **pinned at session start**, so edits to
  `telegram-auq-mcp.py` aren't seen until the session restarts (`/compact` or a fresh
  `/new`). It only fires under `spawned_mode: "ask"` (or with the tool allowlisted);
  `auto-allow` denies it so the model self-decides.

## Daemon control

| Command | Action |
|---------|--------|
| `telegram-bridge start` | Start the router daemon |
| `telegram-bridge stop` | Stop it |
| `telegram-bridge status` | Status, owner, chat id, attached topics |
| `telegram-bridge log` | Tail the router log |
