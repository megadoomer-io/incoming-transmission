# Troubleshooting

Recovery recipes for live bridge sessions. Paths below use the defaults:
`~/.telegram-bridge/` (install), `~/.local/state/telegram-bridge/` (router state,
`router.log` in UTC), and `SESS` = `/tmp/claude-telegram/sessions/<tid>`.

## Session looks stuck: triage

Start with `tmux capture-pane -p -t <pane>` on the session in question.

| Symptom | Pane shows | Likely cause | Go to |
|---------|-----------|--------------|-------|
| "compaction replacement didn't report ready" posted in the topic | Replacement pane sits on a native prompt (`❯ 1. Continue`, trust-folder, passphrase) | Replacement wedged at startup | [Compaction replacement wedged](#compaction-replacement-wedged-at-startup) |
| A live session you ended from the keyboard is missing from `/attach` | Claude running in a window still named `tg-*` | Keyboard `/end` deregistered but skipped the window reap | [Orphaned `tg-` window](#orphaned-tg--window-invisible-to-attach) |
| `/telegram-bridge` typed in a session never opened a topic | Native `❯ 1.` menu, with `❯ /telegram-bridge` queued below | Command queued behind a modal menu | [Command queued behind a native menu](#command-queued-behind-a-native-menu) |
| Drain prints `LOCKED`, or the router keeps re-nudging with nothing new | Session idle or mid-task | Drain lock leaked (drain without ack) | [Leaked drain lock](#leaked-drain-lock) |
| A bot message in a topic that nothing seems to have sent | n/a | Out-of-band send | [Tracing an unexplained bot message](#tracing-an-unexplained-bot-message) |

## Compaction replacement wedged at startup

During a compaction handoff the old session polls for `SESS/handoff-ready` for about
five minutes. The replacement writes that file only after Claude Code finishes
startup, its START hook runs, and it attaches. Any blocking prompt at startup stops
it short, and nobody is at the pane to answer it. Known triggers:

- An invalid permission rule in the spawn cwd's settings, such as a bare `"*"` in
  `permissions.allow` (allow rules need a named tool; wildcards go only after
  `mcp__<server>__`). Claude Code shows a blocking "Settings Warning" prompt.
- "Trust the files in this folder" for a new cwd.
- An `ssh-add` passphrase prompt.

Fingerprints:

- The replacement pane shows the native prompt.
- `SESS/handoff-ready` never appears; `SESS/compacting.lock` exists, then is removed
  when the old session aborts.
- Each failed attempt leaves both sessions alive. The replacement's bind overwrote
  the registry, so routing points at the wedged pane while the healthy old session
  gets nothing. The registry entry may also carry the wrong `transcript_path`.

Recovery:

1. Fix the cause (for example, remove the invalid rule from the settings file).
2. Kill the wedged replacement(s) and any superseded old sessions with
   `tmux kill-window -t <pane>`. Transcripts stay on disk.
3. Re-point `~/.local/state/telegram-bridge/registry/<tid>.json` at the surviving
   session: `pane_id`, `claude_pid`, and the correct `transcript_path` (the
   `self/*.json` files map session uuid to pid and pane). Write atomically (temp file,
   then rename).
4. Validate with a `/compact` in the topic, or send the router's nudge directly:
   `tmux send-keys -t <pane> -l "TELEGRAM WAKE <tid>: /compact. Run the COMPACTION HANDOFF from your bridge procedure now."`
   then `tmux send-keys -t <pane> Enter`. Expect `handoff-ready` to appear,
   `compacting.lock` to clear, and the old window to be renamed `DEAD - ...`.

## Orphaned `tg-` window invisible to /attach

`/end` is defined as a command typed in the topic. Typing it at the keyboard of a
spawned session (a `/new` spawn or a compaction replacement) can deregister the
session (registry entry removed, topic closed) without reaping its window. The live
Claude keeps running in a window still named `tg-*`.

`/attach` can't see it: `list_unattached_claude_panes` in `telegram-router.py` skips
`tg-*` and `DEAD` windows, treating them as stale-session cleanup rather than adopt
candidates.

To re-adopt it, rename the window off the `tg-` prefix (the filter keys on the name)
and clear the stale binding, then `/attach` from Telegram:

```bash
tmux rename-window -t <pane> <name>
tmux set-option -pu -t <pane> @telegram_thread_id
```

TODO: the reconcile sweep can't drop a dead non-spawned `/telegram` attach.
`bridge_bind.py` stores the pane's shell pid as `claude_pid` (so
`_pane_for_claude_pid` can walk up from it), and that shell outlives Claude, so
reconcile's "is `claude_pid` dead?" check never fires. Until that's fixed, clean up by
hand: `rm ~/.local/state/telegram-bridge/registry/<tid>.json` and clear the pane's
`@telegram_thread_id`.

## Command queued behind a native menu

A keyboard session parked on a native AskUserQuestion menu (`❯ 1.` picker, footer
`Enter to select · Esc to cancel`) can't run a typed `/telegram-bridge`: the menu is
modal. The input is not lost. Claude Code queues it (`❯ /telegram-bridge` with "Press
up to edit queued messages" at the bottom of the pane) and runs it as soon as the menu
is answered. The pane isn't bridged yet, so the router's wedge auto-clear doesn't
watch it, and `router.log` shows no bind event.

Answer the menu from any shell with tmux access:

```bash
tmux capture-pane -p -t <pane>      # confirm the menu and the queued command
tmux send-keys -t <pane> Down       # repeat until ❯ is on the intended option
tmux send-keys -t <pane> Enter      # or Escape to cancel the menu
```

The queued command then runs and binds a topic. `/attach` in General is the
alternative when you can't reach the pane.

## Leaked drain lock

`telegram-inbox.sh drain` takes the per-topic `poll.lock.d`; `ack` advances the
offset and releases it. A session that starts long work before acking holds the lock
for the whole task, so the router re-nudges and the next drain returns `LOCKED`. The
poll prompt says to ack before long work; if a lock leaks anyway, release it with:

```bash
~/.telegram-bridge/telegram-inbox.sh ack <tid>
```

No message is lost: the drained lines were already processed.

## Sends fail with `self-signed certificate in certificate chain`

A TLS-inspecting proxy re-signs `api.telegram.org` with a root CA that only the OS
trust store holds. The bridge handles that through truststore (see the README's
[TLS and the OS trust store](../README.md#tls-and-the-os-trust-store)), so this error
means a script ran without it:

- A deployed copy predates the uv shebangs, or `bridge_tls.py` is missing from
  `~/.telegram-bridge/`. Compare against `runtime/` and re-copy.
- Something ran a script as `python3 <script>`, which skips uv and truststore. Run it
  by path (`~/.telegram-bridge/bridge_bind.py`) or with `uv run --script`.
- The router plist or unit still names `/usr/bin/python3`: run
  `telegram-bridge restart` so `start` re-renders it.

Alerts that fail to send land in the spool (`alert-spool.jsonl` in the state dir)
which the router drains.

## Tracing an unexplained bot message

When a message appears in a topic as the bot and its source isn't obvious, check in
this order:

1. **`~/.local/state/telegram-bridge/router.log`**: routing, drops (including
   `drop: from <id> not owner`), reconciliation, spawns. It does not log the bot's own
   successful sends. If the text isn't a string the router generates
   (`grep` `telegram-router.py`), the router didn't author it.
2. **`~/.local/state/telegram-bridge/msg-index.jsonl`**: `{message_id, thread}` for
   every message the bridge tooling posts, from both the router's `send_message()`
   and sessions' `telegram-send.sh`. A bot message missing here wasn't sent by the
   bridge tooling.
3. **Session transcripts**: `grep -rl "<phrase>" ~/.claude/projects/*/*.jsonl` finds
   the session that produced it. This is the step that catches a raw
   `curl .../sendMessage` (for example, a debugging session testing connectivity),
   which posts as the bot but bypasses both trails above.

Owner-lock bounds the risk: the router drops anything not from the owner's user id,
including the bot's own messages, so a stray bot-posted line is display text only and
can't drive a session. The real exposure is a leaked bot token.
