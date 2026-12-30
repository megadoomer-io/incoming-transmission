#!/bin/sh
# /// script
# requires-python = ">=3.10"
# dependencies = ["truststore>=0.10"]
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
# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# telegram-alert: Claude Code Notification + Stop hook that posts "blocked on you"
# and "done" alerts to the session's Telegram topic. Works for any bridged session
# (tmux pane, Rex block, spawned or keyboard-bound); a session with no topic
# abstains. Register it for Notification (matcher elicitation_dialog) and Stop;
# see README "Claude Code wiring".
#
# One alert per event:
#   - Stop owns the end of a turn: "done", only when the turn sent nothing to the
#     topic (a Telegram-driven turn already replied there).
#   - idle_prompt never alerts. It fires about 60s after the same turn end, so it
#     would repeat the Stop alert.
#   - elicitation_dialog alerts "blocked on you": a dialog waiting mid-turn, which
#     no Stop covers. Permission prompts and AskUserQuestion are already forwarded
#     by the PreToolUse hooks.
# Done goes out once per turn end, at most once per DONE_FLOOR_SECONDS per session;
# a dialog alert at most once per DEBOUNCE_SECONDS per session. Alerts name the session (its project
# directory's basename) and never carry message or transcript content.
#
# A `claude -p` started by a bridged session inherits its TMUX_PANE and
# TELEGRAM_BRIDGE_THREAD_ID, so it resolves to the parent's topic. The hook skips
# when its nearest claude ancestor is not the topic's session: not the registry's
# claude_pid, and not reaching it without another claude in between. With no
# recorded pid it skips when a claude sits above its own. When no claude process is
# found (a node install, ps failing) the check is skipped and the alert goes out.
#
# Delivery: the bot token comes from this host's bridge config (the router's
# launchd plist, or an env file), never the session env, so every session on the
# host can alert and each host uses its own bot. The send gets SEND_TIMEOUT_SECONDS;
# on any failure the alert goes to a spool file the router drains, so a Telegram
# outage never stalls a turn.
#
# Stdlib only, plus truststore (via bridge_tls) for HTTPS. Never fails the hook
# (always exits 0).

import fcntl
import json
import os
import plistlib
import re
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import bridge_bind  # noqa: E402  (sibling modules, found via the line above)
    import bridge_resolve  # noqa: E402
except Exception as e:  # a broken install must not fail the hook
    sys.stderr.write("telegram-alert: alerts off, sibling import failed: %r\n" % (e,))
    bridge_bind = bridge_resolve = None

STATE_DIR = os.environ.get(
    "TELEGRAM_BRIDGE_STATE_DIR",
    os.path.join(os.path.expanduser("~"), ".local", "state", "telegram-bridge"))
SPOOL = os.path.join(STATE_DIR, "alert-spool.jsonl")
DEBOUNCE_DIR = os.path.join(STATE_DIR, "alerts")
PLIST = os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents",
                     "io.megadoomer.telegram-bridge.plist")
# The plist under the router's legacy label, read until `telegram-bridge restart` renames it.
LEGACY_PLIST = os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents",
                            "com.telegram.bridge.plist")
ENV_FILE = os.path.join(os.path.expanduser("~"), ".telegram-bridge", "bridge.env")
TOKEN_KEY = "TELEGRAM_BRIDGE_BOT_TOKEN"

SEND_TIMEOUT_SECONDS = 3
DEBOUNCE_SECONDS = 600
# Floor between Done alerts for one session, so a /loop or cron prompt every
# minute doesn't page every minute. Chosen by judgment, not measured.
DONE_FLOOR_SECONDS = 120
# Spool appends give up after this long, well inside the 10s hook timeout; the
# router holds a claim's lock for a whole drain.
SPOOL_LOCK_SECONDS = 2
PS_TIMEOUT_SECONDS = 2
# One O_APPEND write of at most PIPE_BUF bytes lands whole, even with concurrent
# writers; keep each spool line under it.
SPOOL_LINE_MAX = 512
TRANSCRIPT_TAIL_BYTES = 2 * 1024 * 1024


def read_host_token(plist_path=None, env_file=None):
    """The router's bot token: from its rendered launchd plist, else from an env
    file with a TELEGRAM_BRIDGE_BOT_TOKEN= line. "" when neither has one."""
    plist_paths = [PLIST, LEGACY_PLIST] if plist_path is None else [plist_path]
    env_file = ENV_FILE if env_file is None else env_file
    for path in plist_paths:
        try:
            with open(path, "rb") as fh:
                tok = plistlib.load(fh).get("EnvironmentVariables", {}).get(TOKEN_KEY, "")
            if tok and not tok.startswith("__"):
                return tok
        except (OSError, ValueError, plistlib.InvalidFileException, AttributeError):
            pass
    try:
        with open(env_file) as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("export "):
                    line = line[len("export "):]
                if line.startswith(TOKEN_KEY + "="):
                    return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


def read_chat_id(state_dir=None):
    state_dir = STATE_DIR if state_dir is None else state_dir
    try:
        with open(os.path.join(state_dir, "state.json")) as fh:
            return json.load(fh).get("chat_id")
    except (OSError, ValueError):
        return None


def _transcript_tail(path, max_bytes=TRANSCRIPT_TAIL_BYTES):
    """Parsed JSONL entries from the end of the transcript (oldest first)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            data = fh.read()
    except OSError:
        return []
    lines = data.decode("utf-8", "replace").splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]          # first line is likely cut mid-record
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _is_prompt(entry):
    """A real user prompt (typed or a router nudge), not a tool result or meta."""
    if entry.get("type") != "user" or entry.get("isMeta"):
        return False
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return any(isinstance(b, dict) and b.get("type") == "text" for b in content) \
            and not any(isinstance(b, dict) and b.get("type") == "tool_result"
                        for b in content)
    return False


# telegram-send.sh run as a command with its chat and thread arguments, not just
# named (a grep or cat of the script doesn't count).
_SEND_CALL = re.compile(r"(?:^|[\s;&|(])(?:\S*/)?telegram-send\.sh\s+\S+\s+\S+")


def _sends_to_topic(block):
    if not isinstance(block, dict) or block.get("type") != "tool_use":
        return False
    name = block.get("name") or ""
    if name.startswith("mcp__") and "telegram" in name.lower():
        return True
    if name == "Bash":
        return bool(_SEND_CALL.search(str((block.get("input") or {}).get("command", ""))))
    return False


def last_turn(entries):
    """(turn_key, sent_to_topic). turn_key is the uuid of the last assistant entry,
    which marks this turn end even when the turn began without a typed prompt; ""
    when there is none. sent_to_topic covers the turn after the last prompt."""
    start = 0
    for i in range(len(entries) - 1, -1, -1):
        if _is_prompt(entries[i]):
            start = i + 1
            break
    key, sent = "", False
    for e in entries[start:]:
        if e.get("type") != "assistant":
            continue
        key = str(e.get("uuid") or e.get("timestamp") or key)
        if any(_sends_to_topic(b) for b in (e.get("message") or {}).get("content") or []):
            sent = True
    return key, sent


def _state_path(session_id, kind, state_dir=None):
    state_dir = DEBOUNCE_DIR if state_dir is None else state_dir
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in session_id)[:128]
    return os.path.join(state_dir, "%s.%s" % (safe or "session", kind))


def _last_sent(session_id, kind):
    """(key, ts) of the last `kind` alert for this session, ("", 0) if none."""
    try:
        with open(_state_path(session_id, kind)) as fh:
            rec = json.load(fh)
        return str(rec.get("key") or ""), float(rec.get("ts") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return "", 0.0


def record_sent(session_id, kind, key, now):
    path = _state_path(session_id, kind)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump({"key": key, "ts": now}, fh)
    except OSError:
        pass


def _session_label(payload, env):
    path = env.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or ""
    return os.path.basename(str(path).rstrip("/")) or "session"


def plan_alert(payload, now=None, env=None):
    """(text, session_id, kind, key) for this hook payload, or None when this
    moment doesn't alert. Reads the transcript and alert state; writes nothing."""
    now = time.time() if now is None else now
    event = payload.get("hook_event_name") or ""
    session = str(payload.get("session_id") or "")
    label = _session_label(payload, os.environ if env is None else env)
    if event == "Notification":
        if payload.get("notification_type") != "elicitation_dialog":
            return None
        last_ts = _last_sent(session, "elicitation_dialog")[1]
        if last_ts and now - last_ts < DEBOUNCE_SECONDS:
            return None
        return ("❓ Needs your input in " + label, session, "elicitation_dialog", "")
    if event == "Stop":
        if payload.get("stop_hook_active"):
            return None
        key, sent = last_turn(_transcript_tail(payload.get("transcript_path") or ""))
        if sent:
            return None
        last_key, last_ts = _last_sent(session, "done")
        if (key and key == last_key) or (last_ts and now - last_ts < DONE_FLOOR_SECONDS):
            return None
        return ("✅ Done in " + label, session, "done", key)
    return None


def build_alert(payload, now=None, env=None):
    """plan_alert, recording the alert as sent; returns its text or None."""
    now = time.time() if now is None else now
    plan = plan_alert(payload, now, env)
    if not plan:
        return None
    record_sent(plan[1], plan[2], plan[3], now)
    return plan[0]


def _recorded_owner(thread_id, registry_dir=None):
    """The topic's registry claude_pid (int), or None when unrecorded."""
    registry_dir = bridge_resolve.REGISTRY_DIR if registry_dir is None else registry_dir
    try:
        with open(os.path.join(registry_dir, "%d.json" % int(thread_id))) as fh:
            pid = json.load(fh).get("claude_pid")
        return int(pid) if pid else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def owns_topic(thread_id, start_pid=None, table=None, registry_dir=None):
    """False only when a claude other than the topic's session is positively
    identified as running this hook (a claude that session started). Lets the alert
    through when the process table is empty or holds no claude ancestor."""
    start_pid = os.getppid() if start_pid is None else start_pid
    if table is None:
        table = bridge_bind._process_table(timeout=PS_TIMEOUT_SECONDS)
    owner = bridge_bind.find_claude_ancestor(start_pid, table)
    if owner is None:
        sys.stderr.write("telegram-alert: no claude process above the hook; "
                         "skipping the nested-session check\n")
        return True
    recorded = _recorded_owner(thread_id, registry_dir)
    parent = (table.get(owner) or (0, ""))[0]
    if recorded is None:
        return not (parent > 1 and bridge_bind.find_claude_ancestor(parent, table))
    if owner == recorded:
        return True
    # The owner's ancestors must reach the recorded pid (a pane's process or a
    # wrapper) with no other claude in between.
    pid = parent
    for _ in range(64):
        rec = table.get(pid)
        if rec is None or rec[1] == "claude":
            return False
        if pid == recorded:
            return True
        if rec[0] <= 1 or rec[0] == pid:
            return False
        pid = rec[0]
    return False


def send(token, chat_id, thread_id, text, timeout=SEND_TIMEOUT_SECONDS):
    """POST one message; True on an ok reply."""
    data = json.dumps({"chat_id": chat_id, "message_thread_id": int(thread_id),
                       "text": text, "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/sendMessage" % token, data=data,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return bool(json.load(r).get("ok"))
    except (urllib.error.URLError, OSError, ValueError):
        return False


def spool_line(thread_id, text, now):
    """One JSON line under SPOOL_LINE_MAX bytes, shortening the text to fit."""
    rec = {"ts": int(now), "thread_id": int(thread_id), "text": text}
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    while len(line.encode()) > SPOOL_LINE_MAX and rec["text"]:
        rec["text"] = rec["text"][:max(0, len(rec["text"]) - 32)]
        line = json.dumps(rec, ensure_ascii=False) + "\n"
    return line


def append_spool(line, spool=None, wait=SPOOL_LOCK_SECONDS):
    """Append under an exclusive flock, and only once the open file is still the
    spool: the router renames the spool to a claim and holds that claim's lock
    until it's sent and unlinked, so a line never lands in a claim already read.
    The lock is taken without blocking; a file that was renamed away is reopened
    at once, a lock held by another writer is retried until `wait` runs out."""
    spool = SPOOL if spool is None else spool
    try:
        os.makedirs(os.path.dirname(spool), exist_ok=True)
    except OSError:
        return
    deadline = time.monotonic() + wait
    while True:
        try:
            fd = os.open(spool, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        except OSError:
            return
        renamed = False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except BlockingIOError:
                locked = False
            try:
                renamed = os.stat(spool).st_ino != os.fstat(fd).st_ino
            except OSError:
                renamed = True
            if locked and not renamed:
                os.write(fd, line.encode())
                return
        except OSError:
            return
        finally:
            os.close(fd)
        if time.monotonic() >= deadline:
            return
        if not renamed:
            time.sleep(0.02)


def main(stdin=sys.stdin, env=None, now=None):
    now = time.time() if now is None else now
    try:
        payload = json.load(stdin)
    except ValueError:
        return
    if not isinstance(payload, dict):
        return
    if bridge_resolve is None or bridge_bind is None:
        return
    try:
        thread_id = int(bridge_resolve.resolve(env=env) or "")
    except ValueError:
        return                                 # unbound, or not a forum topic id
    plan = plan_alert(payload, now, env)
    if not plan or not owns_topic(thread_id):
        return
    text, session, kind, key = plan
    record_sent(session, kind, key, now)
    token, chat_id = read_host_token(), read_chat_id()
    if token and chat_id is not None and send(token, chat_id, thread_id, text):
        return
    append_spool(spool_line(thread_id, text, now))


if __name__ == "__main__":
    try:
        import bridge_tls
        bridge_tls.use_os_trust_store()
        main()
    except Exception:
        pass
    sys.exit(0)
