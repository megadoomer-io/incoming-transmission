#!/usr/bin/env bash
# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# telegram-inbox: the mechanical half of a bridge session's drain, as ONE
# whitelistable command instead of ad-hoc bash.
#
# WHY: the drain procedure used per-call bash (mkdir lock, tail inbox, echo offset,
# rmdir) with $(...) / variable expansion. Each unique expansion looks novel to the
# Bash permission firewall (nah / allowlist), so it misses the allowlist and prompts
# the owner -- death by a thousand approvals, and worse now that bridge sessions
# gate. Routing the mechanics through this fixed script means a single allowlist
# entry covers the whole drain:  Bash(~/.telegram-bridge/telegram-inbox.sh:*)
#
# The SESSION still owns the per-message reasoning + replies (telegram-send.sh).
# This script only does lock / read / offset, in two phases so a crash mid-reply
# never loses messages:
#
#   telegram-inbox.sh drain <thread>
#       Acquire the per-topic lock (reclaiming a stale one past poll_lock_ttl_seconds),
#       print the new inbox lines (JSON, one per line) after read.offset, and record
#       the would-be new offset in SESS/.drain-pending. With backlog the lock stays
#       HELD (read.offset is NOT advanced yet) until `ack`. With NO backlog it prints
#       nothing, releases the lock immediately, and needs no ack — so an empty drain
#       (e.g. the bind-time section-A drain before any message arrives) can't leak the
#       lock. Exit 3 (LOCKED on stderr) if a live drain already holds the lock.
#
#   telegram-inbox.sh ack <thread>
#       Commit SESS/.drain-pending -> read.offset and release the lock. Run this
#       only AFTER you've processed + replied to every line `drain` printed. If the
#       session dies between drain and ack, the offset isn't advanced and the lock
#       goes stale -> the lines are re-drained next cycle (at-least-once, no loss).
#
#   telegram-inbox.sh end <thread>
#       The /end teardown: post "Session detached.", close the forum topic, drop
#       the registry entry, and retire this window if the bridge spawned it
#       (TELEGRAM_BRIDGE_SPAWNED=1; tmux pane or Rex block, per kill_old). Run it
#       from the session's own shell so $TMUX_PANE / $REX_BLOCK name THIS window.
#       One allowlisted command, so a remote /end never needs a native prompt
#       (a raw delete of the registry file trips destructive-command guards).
#
# Stdlib bash + coreutils + jq (already a bridge dependency). macOS/Linux.

set -euo pipefail

USAGE="usage: telegram-inbox.sh drain|ack|end <thread_id>"
CMD="${1:-}"
THREAD="${2:-}"
if [ -z "$CMD" ] || [ -z "$THREAD" ]; then
    echo "$USAGE" >&2
    exit 2
fi
case "$THREAD" in
    *[!0-9]*) echo "telegram-inbox: thread id must be numeric" >&2; exit 2 ;;
esac

SESS="/tmp/claude-telegram/sessions/$THREAD"
INBOX="$SESS/inbox.jsonl"
LOCK="$SESS/poll.lock.d"
OFFSET="$SESS/read.offset"
PENDING="$SESS/.drain-pending"
CONF="$HOME/.telegram-bridge/compaction.json"

mkdir -p "$SESS"

case "$CMD" in
    drain)
        if ! mkdir "$LOCK" 2>/dev/null; then
            # Lock held. Reclaim it only if it's stale (acquire-time = dir mtime,
            # older than poll_lock_ttl_seconds; default 1800). Otherwise a live
            # drain owns it -> bail so we don't double-reply.
            ttl="$(jq -r '.poll_lock_ttl_seconds // 1800' "$CONF" 2>/dev/null || echo 1800)"
            # Reclaim ONLY if the lock dir is actually stale. Test find's OUTPUT, not
            # its exit code: `find -mmin +N` exits 0 even when nothing matches, so
            # `if find ...` would always reclaim (incl. a live lock -> double-drain).
            if [ -n "$(find "$LOCK" -maxdepth 0 -mmin "+$((ttl / 60))" 2>/dev/null)" ]; then
                rmdir "$LOCK" 2>/dev/null || true
                mkdir "$LOCK" 2>/dev/null || { echo "LOCKED" >&2; exit 3; }
            else
                echo "LOCKED" >&2
                exit 3
            fi
        fi
        off="$(cat "$OFFSET" 2>/dev/null || echo 0)"
        total="$(wc -l 2>/dev/null < "$INBOX" | tr -d ' ' || echo 0)"
        off="${off:-0}"; total="${total:-0}"
        if [ "$off" -gt "$total" ]; then
            # The inbox was recreated smaller than the offset (e.g. /tmp cleanup), so
            # tail would read past EOF forever. Reset to 0, not min(off,total): ack
            # never truncates, so every line in a recreated inbox is unprocessed.
            echo "telegram-inbox: read.offset desync ($off > $total lines); reset to 0" >&2
            echo 0 > "$OFFSET"
            off=0
        fi
        if [ "$total" -le "$off" ]; then
            # Nothing new to hand off: release the lock we just took and require
            # NO ack. drain/ack is a lock handshake (drain acquires, ack releases),
            # so an empty drain that kept the lock leaks it when the session
            # reasonably concludes "nothing to drain, no ack needed" — exactly what
            # the bind-time section-A drain does before any message has arrived. The
            # first real message then can't acquire the lock until the 30m stale-TTL
            # (or a self-heal) clears it. Self-releasing here makes the empty path
            # safe regardless of whether the session acks.
            rm -f "$PENDING" 2>/dev/null || true
            rmdir "$LOCK" 2>/dev/null || true
            exit 0
        fi
        echo "$total" > "$PENDING"
        tail -n "+$((off + 1))" "$INBOX"
        ;;
    ack)
        pend="$(cat "$PENDING" 2>/dev/null || echo "")"
        if [ -n "$pend" ]; then
            echo "$pend" > "$OFFSET"
            rm -f "$PENDING"
        fi
        rmdir "$LOCK" 2>/dev/null || true
        ;;
    end)
        BRIDGE_DIR="$(cd "$(dirname "$0")" && pwd)"
        STATE_DIR="${TELEGRAM_BRIDGE_STATE_DIR:-$HOME/.local/state/telegram-bridge}"
        REG="$STATE_DIR/registry/$THREAD.json"
        rc=0
        UV="${TELEGRAM_BRIDGE_UV:-uv}"
        command -v "$UV" >/dev/null 2>&1 || UV=uv   # pinned uv moved: use PATH
        chat="$(jq -r '.chat_id // empty' "$STATE_DIR/state.json" 2>/dev/null || true)"
        if [ -n "$chat" ] && [ -n "${TELEGRAM_BRIDGE_BOT_TOKEN:-}" ]; then
            "$BRIDGE_DIR/telegram-send.sh" "$chat" "$THREAD" "Session detached." \
                || echo "telegram-inbox: detach message failed" >&2
            TG_API="${TELEGRAM_BRIDGE_API:-https://api.telegram.org}/bot${TELEGRAM_BRIDGE_BOT_TOKEN}/closeForumTopic" \
            TG_CHAT="$chat" TG_THREAD="$THREAD" \
            "$UV" run --script --quiet "$BRIDGE_DIR/bridge_tls.py" - <<'PY' \
                || echo "telegram-inbox: closeForumTopic failed (the router's reconcile sweep closes it later)" >&2
import json, os, sys, urllib.request
data = json.dumps({"chat_id": os.environ["TG_CHAT"],
                   "message_thread_id": int(os.environ["TG_THREAD"])}).encode()
req = urllib.request.Request(os.environ["TG_API"], data=data,
                             headers={"Content-Type": "application/json"})
with urllib.request.urlopen(req, timeout=30) as r:
    if not json.load(r).get("ok"):
        sys.exit(1)
PY
        else
            echo "telegram-inbox: no chat_id or bot token; skipping detach message and topic close" >&2
        fi
        if ! rm -f "$REG"; then
            echo "telegram-inbox: could not remove $REG" >&2
            rc=1
        fi
        if [ "${TELEGRAM_BRIDGE_SPAWNED:-}" = 1 ]; then
            kill_old="$(jq -r '.kill_old // false' "$CONF" 2>/dev/null || echo false)"
            TMUX_BIN="${TELEGRAM_BRIDGE_TMUX:-tmux}"
            REX_BIN="${TELEGRAM_BRIDGE_REX:-rex}"
            if [ -n "${TMUX_PANE:-}" ]; then
                # Target the pane explicitly; a bare rename hits the active window.
                if [ "$kill_old" = true ]; then
                    "$TMUX_BIN" kill-window -t "$TMUX_PANE" || rc=1
                else
                    # Clear the binding so a later session in this pane can't inherit it.
                    "$TMUX_BIN" set-option -pu -t "$TMUX_PANE" @telegram_thread_id || true
                    name="$("$TMUX_BIN" display-message -t "$TMUX_PANE" -p '#W' || true)"
                    "$TMUX_BIN" rename-window -t "$TMUX_PANE" "DEAD - ${name:-$(basename "$PWD")}" || rc=1
                fi
            elif [ -n "${REX_BLOCK:-}" ]; then
                # Never call these with an empty block id: it targets the focused block.
                if [ "$kill_old" = true ]; then
                    "$REX_BIN" block close "$REX_BLOCK" || rc=1
                else
                    "$REX_BIN" block rename "$REX_BLOCK" "DEAD - $(basename "$PWD")" || rc=1
                fi
            fi
        fi
        exit "$rc"
        ;;
    *)
        echo "$USAGE" >&2
        exit 2
        ;;
esac
