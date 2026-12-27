#!/bin/sh
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"true" '''\'
# sh runs this block; Python sees a string. It always exits 0, so a uv that
# can't start or resolve (exit 2 = "block" to a PreToolUse hook) never stops a
# session. See README "Hook launcher" for the rest.
{
    command exec 3<&0 2>/dev/null || exec 3</dev/null
    pid= sig= out=
    trap 'rm -f "$out"' EXIT
    trap 'sig=1; [ -n "$pid" ] && kill -TERM "$pid" 2>/dev/null' HUP INT TERM
    # A pinned uv that has since moved (e.g. a Homebrew uv replaced by Nix) falls
    # back to uv on PATH instead of failing every call.
    uv=${TELEGRAM_BRIDGE_UV:-uv}; command -v "$uv" >/dev/null 2>&1 || uv=uv
    out=$(mktemp "${TMPDIR:-/tmp}/telegram-hook.XXXXXX" 2>/dev/null) || out=
    if [ -n "$out" ]; then
        "$uv" run --script --quiet "$0" "$@" <&3 3<&- >"$out" &
    else
        "$uv" run --script --quiet "$0" "$@" <&3 3<&- &
    fi
    pid=$!
    [ -n "$sig" ] && kill -TERM "$pid" 2>/dev/null
    wait "$pid"; rc=$?
    while [ -n "$sig" ] && [ "$rc" -gt 128 ]; do sig=; wait "$pid"; rc=$?; done
    pid=
    said=
    if [ -n "$out" ]; then
        [ -s "$out" ] && said=1
        cat "$out"
    fi
    # A spawn or worker runs with no one at the prompt to fall back to: fail closed.
    if [ "$rc" -ne 0 ] && [ -z "$said" ] && [ -n "${TELEGRAM_BRIDGE_SPAWNED:-}${CLAUDE_WORKER_KEY:-}" ]; then
        case "${0##*/}" in
            telegram-permission-hook.py)
                printf '%s\n' '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "The bridge permission hook failed, and an unattended session has no prompt to fall back to."}}' ;;
            telegram-permission-request-hook.py)
                printf '%s\n' '{"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": "deny", "message": "The bridge permission hook failed, and an unattended session has no prompt to fall back to.", "interrupt": false}}}' ;;
        esac
    fi
    exit 0
}
'''
"""SessionStart hook: register this session's transcript for the Telegram bridge.

The bridge's context-% / auto-compaction feature needs a live session to find its
*own* transcript JSONL. The robust source is the SessionStart payload, which carries
`session_id` and `transcript_path`. This hook persists that to
`~/.local/state/telegram-bridge/self/<session_id>.json` so the `/telegram` skill can
later bind the right transcript to its topic.

At `/telegram` attach the skill picks the newest-mtime transcript among same-cwd
records (the attaching session's transcript is being written *right now*, so it wins)
and records that path into `registry/<thread>.json`. The router then reads context
occupancy from that path each interval.

Fires for EVERY session (cheap, stdlib-only) since we can't know at startup which one
will attach. Records pointing at vanished transcripts are pruned. Never fails session
startup: any error is swallowed and the hook exits 0 silently.
"""

import json
import os
import re
import sys
import time
from pathlib import Path

STATE_DIR = Path(os.environ.get(
    "TELEGRAM_BRIDGE_STATE_DIR",
    Path.home() / ".local" / "state" / "telegram-bridge"))
SELF_DIR = STATE_DIR / "self"


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return

    session_id = str(payload.get("session_id") or "").strip()
    transcript = str(payload.get("transcript_path") or "").strip()
    cwd = str(payload.get("cwd") or os.getcwd())
    if not session_id or not transcript:
        return

    try:
        SELF_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return

    # Prune records whose transcript no longer exists (Claude Code cleaned up an
    # ended session). Best-effort; pruning failure must not block startup.
    try:
        for f in SELF_DIR.glob("*.json"):
            try:
                rec = json.loads(f.read_text())
            except Exception:
                f.unlink(missing_ok=True)
                continue
            tp = rec.get("transcript_path")
            if not tp or not Path(tp).exists():
                f.unlink(missing_ok=True)
    except Exception:
        pass

    safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_id)[:128] or "session"
    record = {
        "session_id": session_id,
        "transcript_path": transcript,
        "cwd": cwd,
        # This session's tmux pane (inherited from the pane env). It's the EXACT
        # join key the router's gauge backfill uses to bind a registry entry's
        # transcript — unambiguous even when sessions share a cwd. None outside tmux.
        "pane_id": os.environ.get("TMUX_PANE") or None,
        # The Rex block's id, for a session in a Rex block outside tmux: the same
        # join key as pane_id. Not recorded inside tmux, where every pane of a tmux
        # server started in a Rex block inherits the same $REX_BLOCK.
        "rex_block": (None if os.environ.get("TMUX_PANE")
                      else os.environ.get("REX_BLOCK") or None),
        # getppid() is the launcher (uv/env), not the claude process, so it is NOT
        # a reliable liveness signal — kept only for diagnostics.
        "pid": os.getppid(),
        "source": payload.get("source"),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    tmp = SELF_DIR / (safe + ".json.tmp")
    dest = SELF_DIR / (safe + ".json")
    try:
        tmp.write_text(json.dumps(record, indent=2))
        tmp.replace(dest)
    except OSError:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Absolute backstop: a hook bug must never fail session startup.
        pass
