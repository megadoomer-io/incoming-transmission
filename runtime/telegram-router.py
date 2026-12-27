#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.10"
# dependencies = ["truststore>=0.10"]
# ///
# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# telegram-router: the sole reader of the bridge bot's update stream.
#
# Telegram's getUpdates is single-consumer (offset-based), so exactly ONE
# process may poll a bot. This daemon is that process. It long-polls getUpdates,
# locks to a single owner (Telegram username/user id), and routes each message
# by its forum-topic id (message_thread_id) into a per-session inbox file that a
# live Claude session drains via a session-scoped cron. Messages for topics with
# no attached session get a polite "no session" reply (Phase 1; headless dispatch
# is Phase 2).
#
# Runtime state (NOT in the dotfiles repo): ~/.local/state/telegram-bridge/
#   state.json              {offset, chat_id, allowed_user_id, allowed_username}
#   registry/<thread>.json  ownership records written by the /telegram skill
# Inboxes (ephemeral):      /tmp/claude-telegram/sessions/<thread>/inbox.jsonl
#
# Stdlib only, plus truststore (via bridge_tls) for HTTPS. launchd/systemd run it
# with an absolute uv path (see the plist/unit templates).

import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import bridge_backend  # the terminals sessions live in (SessionBackend)
import bridge_bind  # shared programmatic bind (create topic + stamp pane + register)

TOKEN = os.environ.get("TELEGRAM_BRIDGE_BOT_TOKEN", "")
API = "https://api.telegram.org/bot{}/{}".format(TOKEN, "{}")

STATE_DIR = Path(os.environ.get("TELEGRAM_BRIDGE_STATE_DIR",
                                Path.home() / ".local" / "state" / "telegram-bridge"))
STATE_FILE = STATE_DIR / "state.json"
REGISTRY_DIR = STATE_DIR / "registry"
# Per-topic pinned-status ("sticky") bookkeeping, owned exclusively by this
# daemon so it never races the /telegram skill's registry writes.
STICKY_DIR = STATE_DIR / "sticky"
# Topic lifecycle ledger: thread_id -> {name, state, created_at, closed_at}. Fed by
# forum_topic_* service messages (OQ1: they arrive as bot-authored `message`
# updates), it's the durable record of which topics exist and when each was closed,
# which the opt-in reaper uses to TTL-delete long-closed topics ("tidy forum").
TOPICS_LEDGER = STATE_DIR / "topics.json"
# message_id -> topic index. A message_reaction update carries no
# message_thread_id, so to route a reaction back to its session we look the
# reacted message_id up here. Append-only JSONL written by BOTH this router
# (incoming messages + its own sends) and telegram-send.sh (session replies),
# read on demand when a reaction arrives. Bounded by MSG_INDEX_MAX_LINES.
MSG_INDEX = STATE_DIR / "msg-index.jsonl"
MSG_INDEX_MAX_LINES = 5000
# Alerts the telegram-alert hook couldn't send (Telegram down, no token on the
# host). The context loop drains it on every sweep, the first one at startup.
ALERT_SPOOL = STATE_DIR / "alert-spool.jsonl"
ALERT_FRESH_SECONDS = 15 * 60
# Spooled alerts older than this are dropped unsent.
ALERT_MAX_AGE_SECONDS = 24 * 3600
INBOX_ROOT = Path("/tmp/claude-telegram/sessions")
BRIDGE_DIR = Path.home() / ".telegram-bridge"
SPAWN_SCRIPT = BRIDGE_DIR / "telegram-spawn.sh"
# Context gauge: in the smart-router / dumb-session model the router computes each
# attached session's context occupancy. It shells out to telegram-context.py on its
# own timer thread (OFF the getUpdates path so a big transcript scan can't stall
# message routing).
CONTEXT_SCRIPT = BRIDGE_DIR / "telegram-context.py"
# Tunables for the status sticky + auto-compaction, read live each loop so the
# user can edit thresholds without restarting the daemon. Defaults match the
# shipped compaction.json.
CONFIG_FILE = BRIDGE_DIR / "compaction.json"
CONFIG_DEFAULTS = {"trigger_pct": 0.85, "warn_pct": 0.75, "kill_old": False,
                   "context_interval_seconds": 90, "backstop_seconds": 300,
                   "wedge_dwell_seconds": 300,
                   # Stale-lock TTLs the context loop reads (issue #8). Listed here
                   # so load_compaction_cfg actually carries them through from the
                   # file — its key filter drops anything not in CONFIG_DEFAULTS, so
                   # without these the shipped compaction.json values were ignored
                   # and only the context_loop inline fallbacks (same numbers) ran.
                   "poll_lock_ttl_seconds": 1800, "handoff_lock_ttl_seconds": 600,
                   # Topic reaper ("tidy forum"): TTL-delete forum topics that have
                   # been CLOSED longer than topic_ttl_seconds, so ended/rolled-over
                   # sessions don't pile up closed topics forever. Opt-in because
                   # deleteForumTopic is irreversible; the lifecycle LEDGER that
                   # feeds it (topics.json, fed by forum_topic_* events — OQ1) is
                   # always on. reap_interval throttles the sweep well below the TTL.
                   "topic_reaper_enabled": False, "topic_ttl_seconds": 604800,
                   "topic_reap_interval_seconds": 3600,
                   # Session<->topic reconciliation (issue #7): close the forum
                   # topic of any session that has gone away (dead claude_pid, or a
                   # ledger-open topic with no live session) so a phone message
                   # never routes into a void, and drop the dead registry entry.
                   # Always-on (closeForumTopic is reversible, unlike the reaper's
                   # delete); throttled to ~20m. grace avoids racing a topic that is
                   # still mid-bind.
                   "reconcile_interval_seconds": 1200, "reconcile_grace_seconds": 600,
                   # Window reaper (issue #6): kill confirmed-dead bridge windows in
                   # the shared tmux session — retired 'DEAD -' handoff windows and
                   # abandoned 'tg-' spawns whose pane has died — after a grace.
                   # Opt-in because kill-window is irreversible (the topic
                   # delete-reaper is opt-in for the same reason). Only ever targets
                   # bridge-NAMED windows, so a user's own claude window is never
                   # touched; a live (claude still running) spawn is left for /end.
                   "window_reaper_enabled": False, "window_reap_grace_seconds": 3600,
                   "window_reap_interval_seconds": 1800,
                   # Hung-MCP-tool recovery (issue #18): a spawned bridge session
                   # can hang on an MCP tool call (e.g. a Gmail MCP needing headless
                   # OAuth) — it's BUSY (so the idle-only push/backstop can't reach
                   # it) and it's NOT a native-prompt wedge (detect_wedge can't see
                   # it), so nothing self-heals it. The signature requires ALL of:
                   # undrained inbox, the transcript's last tool_use has no matching
                   # tool_result, AND no transcript progress for a dwell. Recovery is
                   # the SAME safe action as the native-prompt wedge sweep: send Esc
                   # (only ever cancels a tool call, never approves), inject a trusted
                   # inbox note, nudge a drain, and alert the topic. OPT-IN (default
                   # off) because issue #18 is owner-DEFERRED — the human decides when
                   # to enable it. Detection is gated to MCP tool calls so a long
                   # Bash/native tool is never auto-cancelled. Dwell is a fixed 300s.
                   "mcp_hang_recovery_enabled": False,
                   "mcp_hang_dwell_seconds": 300,
                   # Diagnostic: when true, log the raw JSON of every getUpdates
                   # result before dispatch. Read live each batch so it can be
                   # toggled in compaction.json without a restart. Used to answer
                   # OQ1 (do forum_topic_closed/reopened service messages arrive?).
                   "debug_raw_updates": False}

LONG_POLL_SECONDS = 30
# socket timeout must exceed the long-poll window so the connection isn't torn
# down mid-wait; +15s of slack covers handshake/latency.
SOCKET_TIMEOUT = LONG_POLL_SECONDS + 15
# After laptop sleep the process can get stuck on "[Errno 9] Bad file descriptor"
# that fresh urlopen calls don't clear. Rather than churn forever, exit after this
# many consecutive failures and let launchd (KeepAlive=true) respawn a clean
# process with fresh sockets.
MAX_NET_FAILURES = 6

# Keep the Mac awake while the bridge is running. We spawn `caffeinate -w <our pid>`
# as a child: it holds the no-sleep assertion until THIS router process exits, then
# releases cleanly — on `telegram-bridge stop`, on crash, or on a KeepAlive restart
# (the replacement spawns its own). Tying the assertion to our pid via -w avoids the
# orphaned-assertion leak you get from wrapping the launchd ProgramArguments.
CAFFEINATE_BIN = "/usr/bin/caffeinate"

_running = True
_caffeinate = None  # Popen handle for the keep-awake child
# Backstop throttle: monotonic timestamp of the last drain nudge per topic key.
# Written by wake_session (on both the main thread's push and the context
# thread's backstop) and read by the context loop to avoid re-nudging an
# undrained inbox more often than backstop_seconds. Dict get/set is atomic under
# the GIL; this is best-effort throttling, so the rare cross-thread race (one
# extra or one skipped nudge) is harmless.
_backstop_nudged_at = {}
# Topic reaper throttle: monotonic timestamp of the last reap sweep, so the
# context loop runs it at most once per topic_reap_interval_seconds (the TTL is
# days; sweeping every ~90s would be wasteful). Module-global so a router restart
# re-arms a fresh interval.
_last_topic_reap = 0.0
# Reconciliation throttle (issue #7): monotonic timestamp of the last
# session<->topic reconcile sweep, so the context loop runs it at most once per
# reconcile_interval_seconds (~20m) rather than every ~90s. Module-global so a
# router restart re-arms a fresh interval.
_last_reconcile = 0.0
# Window reaper (issue #6): throttle timestamp + first-seen dwell map. The reaper
# kills confirmed-dead bridge windows in the shared tmux session (retired 'DEAD -'
# handoff windows, and abandoned 'tg-' spawns whose pane died) after a grace.
# kill-window is irreversible, so the reaper is opt-in (window_reaper_enabled).
# Both are module-global so a router restart re-arms a fresh interval + grace.
_last_window_reap = 0.0
_reap_seen = {}   # window_id -> first_seen monotonic (corpse dwell tracking)
# Wedge tracking: tkey -> {"sig": <prompt signature>, "first_seen": <monotonic>,
# "acted": <bool>}. A bridged session can wedge on a native blocking prompt the
# bridge can't answer remotely (a native AskUserQuestion menu, a trust-folder
# dialog, an ssh passphrase). The context loop watches ONLY bridged panes for
# these, and after wedge_dwell_seconds send-keys Escape to cancel (Esc only ever
# cancels, never approves — safe to do blind) and tells the owner. In-memory so a
# router restart re-arms a clean episode. Replaces the old standalone watchdog.
_wedge_state = {}
# Hung-MCP-tool tracking (issue #18): tkey -> {"tool_id": <outstanding tool_use id>,
# "first_seen": <monotonic>, "acted": <bool>}. A BUSY bridged session can hang on
# an MCP tool call that never returns a result (e.g. a Gmail MCP wanting headless
# OAuth). It isn't a native-prompt wedge (no Esc-to-cancel footer for detect_wedge
# to see) and the idle-only backstop can't reach a busy pane, so nothing self-heals
# it. The context loop watches ONLY bridged panes with an undrained inbox whose
# transcript shows an outstanding tool_use and no progress for a dwell, then (opt-in)
# sends Escape — exactly the native wedge's safe cancel. In-memory so a router
# restart re-arms a clean episode (matches _wedge_state / _reap_seen).
_hung_tool_state = {}


def start_caffeinate():
    """Best-effort: prevent idle/system sleep for this router's lifetime."""
    global _caffeinate
    if not os.path.exists(CAFFEINATE_BIN):
        log("caffeinate not found at {}; sleep not inhibited".format(CAFFEINATE_BIN))
        return
    try:
        _caffeinate = subprocess.Popen(
            [CAFFEINATE_BIN, "-i", "-s", "-w", str(os.getpid())])
        log("caffeinate started (pid {}) — Mac stays awake while the bridge runs"
            .format(_caffeinate.pid))
    except OSError as e:
        log("WARN could not start caffeinate: {}".format(e))


def log(msg):
    print("[{}] {}".format(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), msg),
          flush=True)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- state -----------------------------------------------------------------

def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except (ValueError, OSError) as e:
            log("WARN: could not read state ({}); starting fresh".format(e))
    return {"offset": 0, "chat_id": None, "allowed_user_id": None, "allowed_username": None}


def save_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


def thread_key(message_thread_id):
    return str(message_thread_id) if message_thread_id is not None else "general"


def normalize_command(text):
    """Strip the @botname suffix Telegram appends to slash-commands sent from the
    in-app command menu in a group (e.g. '/end@your_bot' -> '/end').

    Only the FIRST token is touched, and only when it starts with '/', so a real
    command never reaches a session (or the daemon dispatcher) carrying the bot
    handle. A non-command message, or a '@mention' that is its own token (e.g.
    '/track @someone'), is left untouched. This is the single point that lets
    BOTH session-level commands (/end, /compact, ...) and daemon-level commands
    (/new, /whoami, ...) match whether or not the menu appended the handle."""
    if not text or not text.startswith("/"):
        return text
    parts = text.split(maxsplit=1)
    head = parts[0].split("@", 1)[0]
    return head + (" " + parts[1] if len(parts) > 1 else "")


def load_registry(tkey):
    f = REGISTRY_DIR / "{}.json".format(tkey)
    if f.exists():
        try:
            return json.loads(f.read_text())
        except (ValueError, OSError):
            return None
    return None


def _persist_registry(tkey, reg):
    """Atomically write a (possibly mutated) registry entry dict back. Used by the
    context-loop backfill, which updates an already-loaded entry in place (so it
    preserves pane_id/claude_pid/spawned, unlike a full bridge_bind rebuild)."""
    try:
        path = REGISTRY_DIR / "{}.json".format(tkey)
        tmp = REGISTRY_DIR / "{}.json.tmp".format(tkey)
        tmp.write_text(json.dumps(reg, indent=2))
        os.replace(str(tmp), str(path))
        return True
    except OSError as e:
        log("ERROR persist registry {}: {}".format(tkey, e))
        return False


def _load_self_records():
    """All SessionStart self-records (self/*.json), written by the
    telegram-self-register hook. Each carries {transcript_path, cwd, ...}."""
    recs = []
    sd = STATE_DIR / "self"
    if not sd.is_dir():
        return recs
    for f in sd.glob("*.json"):
        try:
            recs.append(json.loads(f.read_text()))
        except (ValueError, OSError):
            continue
    return recs


def _select_transcript_by_pane(records, pane_id, mtime_of=None, key="pane_id"):
    """Pick the transcript_path of the self-record whose pane_id matches, or "".

    The EXACT join: the SessionStart hook records the session's TMUX_PANE, so this
    binds a registry entry's transcript to its actual session even when sessions
    share a cwd. tmux pane ids are unique per server lifetime, so a match is
    unambiguous; the newest-mtime tiebreak covers a pane that ran two sessions in
    sequence. Returns "" when pane_id is falsy or no record matches. key="rex_block"
    runs the same join on a Rex block id for a session outside tmux."""
    if not pane_id:
        return ""
    if mtime_of is None:
        mtime_of = os.path.getmtime
    best_m, best = -1.0, ""
    for rec in records:
        if rec.get(key) != pane_id:
            continue
        tp = rec.get("transcript_path")
        if not tp:
            continue
        try:
            m = mtime_of(tp)
        except OSError:
            continue
        if m > best_m:
            best_m, best = m, tp
    return best


def _select_transcript_for_cwd(records, cwd, mtime_of=None):
    """Pick the newest-mtime transcript_path among self-records matching cwd, or "".

    The FALLBACK for records that predate pane_id (or a session outside tmux). cwd
    is not unique per session, but transcript_path only drives the context gauge —
    not routing/gating, which use the exact pane option — so the heuristic is an
    acceptable last resort. mtime_of is injectable for tests; a path that errors is
    skipped (a vanished transcript shouldn't win)."""
    if mtime_of is None:
        mtime_of = os.path.getmtime
    target = os.path.realpath(cwd) if cwd else ""
    best_m, best = -1.0, ""
    for rec in records:
        rc = rec.get("cwd")
        tp = rec.get("transcript_path")
        if not rc or not tp or os.path.realpath(rc) != target:
            continue
        try:
            m = mtime_of(tp)
        except OSError:
            continue
        if m > best_m:
            best_m, best = m, tp
    return best


# --- message_id -> topic index (for routing reactions) ---------------------

def record_msg_thread(message_id, tkey):
    """Remember which topic a message_id belongs to so a later reaction on it
    can be routed (reaction updates carry no message_thread_id). Best-effort:
    append a line, swallow errors, trim when the file grows past the cap."""
    if message_id is None or tkey is None:
        return
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with MSG_INDEX.open("a") as fh:
            fh.write(json.dumps({"message_id": int(message_id),
                                 "thread": str(tkey)}) + "\n")
        _maybe_trim_msg_index()
    except (OSError, ValueError) as e:
        log("WARN record_msg_thread: {}".format(e))


def _maybe_trim_msg_index():
    """Keep the index bounded: when it exceeds the cap, rewrite with the most
    recent MSG_INDEX_MAX_LINES lines (recent ids are the ones reactions hit)."""
    try:
        if not MSG_INDEX.is_file():
            return
        with MSG_INDEX.open() as fh:
            lines = fh.readlines()
        if len(lines) <= MSG_INDEX_MAX_LINES:
            return
        tmp = MSG_INDEX.with_suffix(".jsonl.tmp")
        tmp.write_text("".join(lines[-MSG_INDEX_MAX_LINES:]))
        tmp.replace(MSG_INDEX)
    except OSError as e:
        log("WARN trim msg-index: {}".format(e))


def lookup_msg_thread(message_id):
    """Resolve a reacted message_id back to its topic key. Last write wins.
    Returns the topic key string, or None if the id isn't in the index."""
    if message_id is None or not MSG_INDEX.is_file():
        return None
    found = None
    try:
        with MSG_INDEX.open() as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("message_id") == message_id:
                    found = rec.get("thread")
    except OSError as e:
        log("WARN lookup_msg_thread: {}".format(e))
    return found


def _emoji_set(reactions):
    """Flatten a Telegram ReactionType list to a set of display strings:
    standard emoji as their unicode char, custom emoji as 'custom:<id>'."""
    out = set()
    for r in reactions or []:
        rtype = r.get("type")
        if rtype == "emoji" and r.get("emoji"):
            out.add(r["emoji"])
        elif rtype == "custom_emoji" and r.get("custom_emoji_id"):
            out.add("custom:{}".format(r["custom_emoji_id"]))
    return out


# --- telegram api ----------------------------------------------------------

def api_call(method, params=None, timeout=SOCKET_TIMEOUT):
    data = urllib.parse.urlencode(params or {}).encode()
    req = urllib.request.Request(API.format(method), data=data)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def send_message(chat_id, text, thread_id=None, reply_to=None):
    # Telegram caps message text at 4096 chars; chunk on the boundary.
    chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)] or [""]
    last = None
    for i, chunk in enumerate(chunks):
        params = {"chat_id": chat_id, "text": chunk, "disable_web_page_preview": "true"}
        if thread_id is not None and thread_id != "general":
            params["message_thread_id"] = thread_id
        if reply_to is not None and i == 0:
            params["reply_to_message_id"] = reply_to
        try:
            last = api_call("sendMessage", params)
        except urllib.error.HTTPError as e:
            # A stale or cross-thread reply target makes Telegram 400 with
            # "message to be replied not found", which would otherwise drop the
            # whole message (status/replies). Retry once without the reply link.
            if e.code == 400 and "reply_to_message_id" in params:
                params.pop("reply_to_message_id", None)
                try:
                    last = api_call("sendMessage", params)
                except (urllib.error.URLError, OSError) as e2:
                    log("ERROR sendMessage (no-reply retry): {}".format(e2))
                    return None
            else:
                log("ERROR sendMessage: {}".format(e))
                return None
        except (urllib.error.URLError, OSError) as e:
            log("ERROR sendMessage: {}".format(e))
            return None
        # Index this sent message so a reaction on it routes back here.
        mid = (last or {}).get("result", {}).get("message_id")
        tk = "general" if thread_id in (None, "general") else str(thread_id)
        record_msg_thread(mid, tk)
    return last


def _plan_spool_replay(entries, now, fresh_seconds=ALERT_FRESH_SECONDS):
    """Pure: turn spooled alerts into messages. Each entry is
    {"ts", "thread_id", "text"}. Alerts newer than fresh_seconds are replayed as
    written; older ones collapse into one note per topic, since a "blocked on you"
    replayed hours later has usually been resolved. Returns
    [(thread_id, text, [source entries])], stale notes first, in time order."""
    stale, fresh = {}, []
    for e in sorted(entries, key=lambda x: x.get("ts", 0)):
        try:
            tid, ts = int(e["thread_id"]), int(e.get("ts", 0))
        except (KeyError, TypeError, ValueError):
            continue
        if now - ts > fresh_seconds:
            stale.setdefault(tid, []).append(e)
        else:
            fresh.append((tid, str(e.get("text") or ""), [e]))

    def hhmm(ts):
        return time.strftime("%H:%M", time.localtime(int(ts)))

    plan = []
    for tid, group in stale.items():
        first, last = group[0].get("ts", 0), group[-1].get("ts", 0)
        if len(group) == 1:
            text = "Missed alert from {}: {}".format(hhmm(first), group[0].get("text", ""))
        else:
            text = "{} alerts missed between {} and {} (Telegram was unreachable); " \
                   "latest: {}".format(len(group), hhmm(first), hhmm(last),
                                       group[-1].get("text", ""))
        plan.append((tid, text, group))
    return plan + fresh


def _send_alert(chat_id, text, thread_id):
    """Send one spooled alert: "ok", "retry" (network, 429, 5xx) or "drop" (any
    other 4xx, such as a deleted topic, which no retry will fix)."""
    params = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": "true",
              "message_thread_id": thread_id}
    try:
        api_call("sendMessage", params)
        return "ok"
    except urllib.error.HTTPError as e:
        if 400 <= e.code < 500 and e.code != 429:
            log("alert spool: dropping alert for topic {} (HTTP {})".format(thread_id, e.code))
            return "drop"
        return "retry"
    except (urllib.error.URLError, OSError, ValueError):
        return "retry"


def drain_alert_spool(chat_id, now=None):
    """Send whatever telegram-alert spooled. The spool is renamed to a claim file
    and each claim is read under an exclusive flock held until it's unlinked. The
    hook writes under the same lock and only after checking that its file is still
    the spool, so a line is either in a claim we read or in the new spool. Claims
    left by a crash are picked up on the next drain. Alerts that fail with a
    retryable error go back on the spool."""
    import fcntl
    if chat_id is None:
        return
    now = time.time() if now is None else now
    claim = STATE_DIR / "alert-spool.claim.{}.{}".format(os.getpid(), int(now * 1000))
    try:
        os.rename(str(ALERT_SPOOL), str(claim))
    except OSError:
        pass                                   # no spool right now
    held, entries = [], []
    try:
        for c in sorted(STATE_DIR.glob("alert-spool.claim.*")):
            try:
                fh = open(str(c), "r+")
            except OSError:
                continue
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            held.append((c, fh))
            for line in fh.read().splitlines():
                try:
                    entries.append(json.loads(line))
                except ValueError:
                    continue
        if not held:
            return
        live = [e for e in entries
                if isinstance(e, dict) and now - int(e.get("ts", 0) or 0) <= ALERT_MAX_AGE_SECONDS]
        requeue, sent = [], 0
        for tid, text, sources in _plan_spool_replay(live, now):
            result = _send_alert(chat_id, text, tid)
            if result == "retry":
                requeue.extend(sources)
            elif result == "ok":
                sent += len(sources)
        if requeue:
            try:
                fd = os.open(str(ALERT_SPOOL), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    for e in requeue:
                        os.write(fd, (json.dumps(e, ensure_ascii=False) + "\n").encode())
                finally:
                    os.close(fd)
            except OSError as e:
                log("ERROR requeue alert spool: {}".format(e))
                return                         # keep the claims for the next drain
        for c, _ in held:
            try:
                c.unlink()
            except OSError:
                pass
        log("alert spool: sent {}, requeued {}, dropped {}".format(
            sent, len(requeue), len(entries) - sent - len(requeue)))
    finally:
        for _, fh in held:
            fh.close()


def react_eyes(chat_id, message_id):
    try:
        api_call("setMessageReaction", {
            "chat_id": chat_id,
            "message_id": message_id,
            "reaction": json.dumps([{"type": "emoji", "emoji": "\U0001F440"}]),
        })
    except (urllib.error.URLError, OSError) as e:
        log("WARN setMessageReaction: {}".format(e))


def answer_callback(cq_id, text=None):
    """Acknowledge a tapped inline button so the client stops its spinner."""
    params = {"callback_query_id": cq_id}
    if text:
        params["text"] = text
    try:
        api_call("answerCallbackQuery", params)
    except (urllib.error.URLError, OSError) as e:
        log("WARN answerCallbackQuery: {}".format(e))


def clear_buttons(chat_id, message_id):
    """Remove the inline keyboard from a decided approval message."""
    if chat_id is None or message_id is None:
        return
    try:
        api_call("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id})
    except (urllib.error.URLError, OSError) as e:
        log("WARN editMessageReplyMarkup: {}".format(e))


def set_buttons(chat_id, message_id, markup):
    """Replace a message's inline keyboard in place (multi-select toggle)."""
    if chat_id is None or message_id is None or markup is None:
        return
    try:
        api_call("editMessageReplyMarkup", {
            "chat_id": chat_id, "message_id": message_id,
            "reply_markup": json.dumps(markup)})
    except (urllib.error.URLError, OSError) as e:
        log("WARN editMessageReplyMarkup(set): {}".format(e))


def auq_multi_markup(tkey, pending):
    """Build the multi-select toggle keyboard from a pending-question record.

    The MCP server writes the option labels + current selection into
    auq-pending.json; we render one toggle button per option (✅ when selected,
    ▫️ when not) plus a Done button. callback_data mirrors the MCP's scheme so the
    initial keyboard and our re-renders are interchangeable.
    """
    opts = pending.get("options") or []
    selected = set(pending.get("selected") or [])
    qidx = pending.get("qidx", 0)
    tail = ":{}".format(pending["req"]) if pending.get("req") else ""
    rows = []
    for i, label in enumerate(opts):
        mark = "✅" if i in selected else "▫️"
        rows.append([{"text": "{} {}. {}".format(mark, i + 1, str(label)[:48]),
                      "callback_data": "auqm:{}:{}:{}{}".format(tkey, qidx, i, tail)}])
    rows.append([{"text": "✅ Done",
                  "callback_data": "auqd:{}:{}{}".format(tkey, qidx, tail)}])
    return {"inline_keyboard": rows}


# --- status sticky (pinned per-topic context gauge) ------------------------
#
# Each attached topic shows a phone-can't-see-the-statusbar gauge as a pinned
# message: "cwd · N msgs · ~XX% ctx · updated HH:MM", with ⚠️ past the warn
# threshold. The numbers come from each topic's status.json (written by the
# router's context_loop). We own a per-thread sidecar in STICKY_DIR so we never
# race the /telegram skill's registry writes, and we only call editMessageText
# when the rendered text actually changed (avoids 429s and "not modified" 400s).

def load_compaction_cfg():
    try:
        cfg = json.loads(CONFIG_FILE.read_text())
    except (ValueError, OSError):
        return dict(CONFIG_DEFAULTS)
    out = dict(CONFIG_DEFAULTS)
    if isinstance(cfg, dict):
        out.update({k: cfg[k] for k in CONFIG_DEFAULTS if k in cfg})
    return out


def read_status(tkey):
    f = INBOX_ROOT / tkey / "status.json"
    try:
        return json.loads(f.read_text())
    except (ValueError, OSError):
        return None


def undrained_count(reg):
    """How many inbox lines the session has not yet consumed: total inbox lines
    minus SESS/read.offset (the count the session writes back after a drain). >0
    means messages are waiting for the session to read them. Best-effort — any
    read error returns 0 (assume drained) so the backstop never spins on a
    transient fs hiccup."""
    try:
        inbox = Path(reg.get("inbox_path", ""))
        if not inbox.is_file():
            return 0
        with inbox.open() as fh:
            total = sum(1 for _ in fh)
        off_f = inbox.parent / "read.offset"
        try:
            offset = int((off_f.read_text().strip() or "0"))
        except (ValueError, OSError):
            offset = 0
        if offset > total:
            # Desync (inbox recreated smaller); drain resets to 0, so all lines wait.
            offset = 0
        return max(0, total - offset)
    except OSError:
        return 0


def load_sticky(tkey):
    f = STICKY_DIR / "{}.json".format(tkey)
    try:
        return json.loads(f.read_text())
    except (ValueError, OSError):
        return None


def save_sticky(tkey, data):
    try:
        STICKY_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STICKY_DIR / "{}.json.tmp".format(tkey)
        tmp.write_text(json.dumps(data))
        tmp.replace(STICKY_DIR / "{}.json".format(tkey))
    except OSError as e:
        log("WARN save_sticky {}: {}".format(tkey, e))


def edit_message_text(chat_id, message_id, text):
    try:
        api_call("editMessageText", {
            "chat_id": chat_id, "message_id": message_id,
            "text": text, "disable_web_page_preview": "true",
        })
        return True
    except (urllib.error.URLError, OSError) as e:
        # 400 "message is not modified" can't happen (we diff first); other
        # errors (deleted message, etc.) just drop the sticky so it's re-created.
        log("WARN editMessageText {}: {}".format(message_id, e))
        return False


def pin_message(chat_id, message_id, thread_id):
    """Pin a status message. For a forum topic, message_thread_id scopes the pin
    to that topic rather than the chat-level pin bar."""
    params = {"chat_id": chat_id, "message_id": message_id,
              "disable_notification": "true"}
    if thread_id not in (None, "general", ""):
        params["message_thread_id"] = thread_id
    try:
        api_call("pinChatMessage", params)
    except (urllib.error.URLError, OSError) as e:
        log("WARN pinChatMessage {}: {}".format(message_id, e))


def render_sticky(reg, status, warn_pct):
    base = os.path.basename(str(reg.get("cwd") or "")) or "session"
    if not status:
        return "\U0001F4CD {} · waiting for status…".format(base)
    pct = status.get("pct")
    msgs = status.get("msgs", 0)
    updated = str(status.get("updated") or "")
    # status.updated is UTC ISO; show local HH:MM for a phone glance.
    hhmm = "?"
    if updated:
        try:
            dt = datetime.strptime(updated, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            hhmm = dt.astimezone().strftime("%H:%M")
        except ValueError:
            hhmm = updated[11:16] or "?"
    pct_txt = "~{}% ctx".format(int(round((pct or 0) * 100)))
    marker = "⚠️" if (pct is not None and pct >= warn_pct) else "\U0001F4CD"
    return "{} {} · {} msgs · {} · {}".format(marker, base, msgs, pct_txt, hhmm)


def update_stickies(state):
    """Refresh the pinned status message for every attached topic. Called once
    per main-loop iteration (≈ every long-poll window). Cheap: only edits when
    the rendered text changed; creates+pins on first sight; prunes sidecars whose
    registry is gone."""
    chat_id = state.get("chat_id")
    if chat_id is None or not REGISTRY_DIR.is_dir():
        return
    cfg = load_compaction_cfg()
    warn_pct = cfg.get("warn_pct", 0.75)

    live_keys = set()
    for f in REGISTRY_DIR.glob("*.json"):
        tkey = f.stem
        live_keys.add(tkey)
        try:
            reg = json.loads(f.read_text())
        except (ValueError, OSError):
            continue
        thread_id = reg.get("thread_id")
        if thread_id is None:
            continue
        status = read_status(tkey)
        text = render_sticky(reg, status, warn_pct)
        sticky = load_sticky(tkey) or {}
        if sticky.get("text") == text:
            continue  # nothing changed; skip the API call
        mid = sticky.get("message_id")
        if mid:
            if edit_message_text(chat_id, mid, text):
                save_sticky(tkey, {"message_id": mid, "text": text})
            else:
                # Edit failed (message gone) — drop so we re-create next loop.
                try:
                    (STICKY_DIR / "{}.json".format(tkey)).unlink(missing_ok=True)
                except OSError:
                    pass
        else:
            sent = send_message(chat_id, text, thread_id=thread_id)
            new_id = (sent or {}).get("result", {}).get("message_id") if sent else None
            if new_id:
                pin_message(chat_id, new_id, thread_id)
                save_sticky(tkey, {"message_id": new_id, "text": text})

    # Prune sticky sidecars for topics that no longer have a registry (ended).
    if STICKY_DIR.is_dir():
        for sf in STICKY_DIR.glob("*.json"):
            if sf.stem not in live_keys:
                try:
                    sf.unlink(missing_ok=True)
                except OSError:
                    pass


# Command list registered with Telegram so the "/" menu offers tappable
# suggestions (easier than typing on a phone). Two groups share the menu:
#   daemon-handled  : new, sessions, whoami, help        (handled here, any topic)
#   session-handled : status, context, compact, dir,     (routed to the attached
#                     dirs, end                           session's inbox; the
#                                                         session drains + acts)
# context/compact have NO handler below, so they fall through to the routing path
# like status/dir — the session executes them. Names must be 1-32 chars, lowercase
# a-z/0-9/_. Order = menu order.
BRIDGE_COMMANDS = [
    ("new", "Spawn a new Claude session (dir/alias + optional intent note)"),
    ("attach", "Adopt an unattached Claude session into a topic (n | all)"),
    ("sessions", "List attached Claude sessions"),
    ("status", "This session: cwd + messages processed"),
    ("context", "This session: live context % gauge"),
    ("compact", "Roll this session over to a fresh one now"),
    ("dir", "Change reply working dir (alias or path)"),
    ("dirs", "List directory aliases"),
    ("end", "Detach this session, close its topic"),
    ("whoami", "Show chat id, your user id, topic id"),
    ("help", "Bridge help"),
]


def register_commands(chat_id):
    """Publish BRIDGE_COMMANDS via setMyCommands, scoped to the control chat.

    BotCommandScopeChat makes the suggestions show in this group and its forum
    topics. Idempotent — safe on every startup and right after bootstrap. A
    failure is non-fatal (the commands still work when typed manually).
    """
    if chat_id is None:
        return
    cmds = [{"command": c, "description": d} for c, d in BRIDGE_COMMANDS]
    try:
        api_call("setMyCommands", {
            "commands": json.dumps(cmds),
            "scope": json.dumps({"type": "chat", "chat_id": chat_id}),
        })
        log("registered {} bot commands for chat {}".format(len(cmds), chat_id))
    except (urllib.error.URLError, OSError, ValueError) as e:
        log("WARN setMyCommands: {}".format(e))


def download_file(file_id, dest_dir, basename):
    """Download a Telegram file (photo/document) to dest_dir/<basename><ext>.

    Two hops: getFile resolves a temporary file_path, then we GET it from the
    file endpoint. Returns the saved path (str) or None on any failure — a
    missing image must never crash routing.
    """
    if not file_id:
        return None
    try:
        info = api_call("getFile", {"file_id": file_id})
    except (urllib.error.URLError, OSError, ValueError) as e:
        log("WARN getFile: {}".format(e))
        return None
    if not info.get("ok"):
        log("WARN getFile not ok: {}".format(info))
        return None
    file_path = info.get("result", {}).get("file_path")
    if not file_path:
        return None
    ext = os.path.splitext(file_path)[1] or ".jpg"
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        log("WARN image dir: {}".format(e))
        return None
    dest = dest_dir / "{}{}".format(basename, ext)
    url = "https://api.telegram.org/file/bot{}/{}".format(TOKEN, file_path)
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            data = r.read()
        dest.write_bytes(data)
    except (urllib.error.URLError, OSError) as e:
        log("WARN file download: {}".format(e))
        return None
    return str(dest)


# --- message handling ------------------------------------------------------

WELCOME = (
    "✅ Telegram bridge is live.\n\n"
    "I'm this Claude Code bridge bot. This chat is now the control group, locked "
    "to @{username}.\n\n"
    "How it works: in an active Claude session, run /telegram and I open a topic "
    "here for that session. Whatever you type in a topic goes straight to that "
    "live session, which replies here with full context, tools, and memory.\n\n"
    "Commands: /whoami, /sessions, /help\n\n"
    "Reply to this message to confirm the round-trip works. \U0001F355"
)

HELP = (
    "Telegram bridge — commands:\n"
    "/new [dir] [intent note] — spawn a NEW Claude session in dir (default: home) "
    "and auto-attach it to its own topic; any trailing text is an optional intent "
    "note the fresh session starts with\n"
    "/attach [n|window|all] — adopt an existing, unattached Claude session in the "
    "tmux session into its own topic (no arg lists candidates; `all` binds every "
    "one). Unlike /new, it's not reaped on /end — just detached.\n"
    "/whoami  — show this chat id, your user id, and the current topic id\n"
    "/sessions — list Claude sessions attached to topics\n"
    "/help — this message\n\n"
    "Inside a session's topic: /status, /context, /compact, /dir <alias|path>, "
    "/dirs, /end. Anything else (including /track, /ship, etc.) goes to that "
    "session as a task.\n\n"
    "To attach an EXISTING session: run /telegram inside it. It creates a topic "
    "here; type in that topic to talk to that session."
)


# --- wake: nudge a session's tmux pane to DRAIN its inbox NOW ------------------
# Best-effort and ADDITIVE: wake runs only AFTER a message is already in the
# inbox, so any failure here never affects delivery (the router's backstop still
# bounds the fallback latency). Pane matching is STRICT — a pane is only nudged when its
# live `claude` pid equals the topic's registry claude_pid — so keystrokes can
# never land in the wrong pane (an interactive session, another topic).
TMUX_BIN = bridge_backend.TMUX_BIN
TMUX_SESSION = bridge_backend.TMUX_SESSION


def _tmux(*args):
    try:
        return subprocess.run([*bridge_backend.tmux_argv(TMUX_BIN, bridge_backend.TMUX_SOCKET), *args],
                              capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return ""


def _pane_for_claude_pid(target_pid):
    """The tmux pane whose process IS, or is an ancestor of, target_pid (see
    TmuxBackend.locate_pid)."""
    return TMUX.locate_pid(target_pid)


# The backend calls back through _tmux and _pane_for_claude_pid, the module-level
# seams the tests patch.
TMUX = bridge_backend.TmuxBackend(run=lambda *a, **k: _tmux(*a),
                                  pane_for_pid=lambda pid: _pane_for_claude_pid(pid),
                                  session=TMUX_SESSION, tmux_bin=TMUX_BIN,
                                  socket=bridge_backend.TMUX_SOCKET)
REX = bridge_backend.RexBackend()
BACKENDS = {TMUX.name: TMUX, REX.name: REX}
# Where /new opens a session: "tmux" or "rex". A session's own compaction rollover
# stays in the terminal it runs in (telegram-spawn.sh decides that from its env).
SPAWN_BACKEND = os.environ.get("TELEGRAM_BRIDGE_SPAWN_BACKEND", "tmux").strip() or "tmux"


def backend_for(reg):
    """The SessionBackend that owns registry entry `reg`, or None when this router
    has no implementation for it."""
    return BACKENDS.get(bridge_backend.backend_name(reg))


def _pane_label(cwd, window_name):
    """Friendly /attach label: the cwd basename ('incoming-transmission', 'joey').

    With automatic-rename the window name tracks the foreground process ('zsh'), and
    Claude Code sets the pane title to a volatile, spinner-prefixed activity line
    ('⠂ Claude Code', '⠐ Deploy to infra-prod…') — so neither is a stable
    identifier. The cwd basename names the project, which is what you actually pick a
    session by (issue #17). Falls back to the window name only when the cwd is empty,
    then a generic 'session'."""
    base = os.path.basename((cwd or "").rstrip("/"))
    return base or window_name or "session"


def list_unattached_claude_panes():
    """Claude panes in the shared tmux session that are NOT already bridged — the
    candidates for /attach. A pane is a claude session if its `pane_current_command`
    is claude (an idle TUI; a session mid-tool may briefly read as `bash` and be
    missed — fine, /attach is for an idle session you're choosing to bind). "Already
    bridged" = some registry entry's claude_pid resolves (via _pane_for_claude_pid)
    to that pane. Returns [(pane_id, window_index, label), ...], where label is the
    cwd basename (see _pane_label) — the readable project name you pick a session
    by, not the (process-tracked) window name."""
    claude_panes = []
    for pane_id, widx, wname, cwd in TMUX.list_candidates():
        # Adopt only LIVE, user claude sessions in normally-named windows. Skip
        # bridge-managed windows (tg-* — the bridge's domain; an unregistered one is
        # a STALE bridge session, a #6 reap concern, not an adopt candidate) and
        # retired windows (DEAD ...). The legacy "tg:" prefix is still matched for
        # windows spawned before the tmux-3.7 colon rename (see telegram-spawn.sh).
        if (not wname.startswith(("tg-", "tg:"))
                and not wname.startswith("DEAD")):
            claude_panes.append((pane_id, widx, _pane_label(cwd, wname)))
    bridged = set()
    if REGISTRY_DIR.is_dir():
        for f in REGISTRY_DIR.glob("*.json"):
            try:
                reg = json.loads(f.read_text())
            except (ValueError, OSError):
                continue
            if backend_for(reg) is TMUX:
                pane = TMUX.find_session(reg)
                if pane:
                    bridged.add(pane)
    return [p for p in claude_panes if p[0] not in bridged]


def _attach_one(chat_id, target):
    """Bind one unattached pane (an /attach candidate tuple) to a fresh topic, off
    the LLM: resolve the pane's cwd + pid, create topic + stamp pane + write registry
    via the shared bridge_bind.bind_pane, then send-keys /telegram-bridge so the
    adopted session detects the already-set pane option and loads only the drain
    procedure (no create/register/stamp). Returns the new thread_id, or None if the
    topic couldn't be created (nothing stamped/written — no half-bind). Shared by
    /attach <n> and /attach all so both run identical bind logic."""
    pane_id = target[0]
    # claude is the pane command (or a descendant), so storing the pane pid lets
    # _pane_for_claude_pid match by walking UP from it.
    cwd, pane_pid = TMUX.describe(pane_id)
    try:
        branch = subprocess.run(["git", "-C", cwd, "branch", "--show-current"],
                                capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        branch = ""
    name = "{}@{}".format(os.path.basename(cwd) or "session", branch or "nogit")
    new_tid = bridge_bind.bind_pane(TOKEN, chat_id, pane_id, cwd,
                                    claude_pid=pane_pid or None, name=name,
                                    spawned=False, log=log)
    if new_tid is None:
        return None
    reason = typing_block_reason(False, TMUX.capture(pane_id) or None)
    if reason:
        log("attach: bound pane {} to topic {} but didn't type /telegram-bridge: {}".format(
            pane_id, new_tid, reason))
        return new_tid
    TMUX.send_text(pane_id, "/telegram-bridge")
    log("attach: bound pane {} ({}) to topic {}".format(pane_id, target[2], new_tid))
    return new_tid


def _stale_pane_ids(list_panes_output):
    """Pure: given `list-panes -F "#{pane_id}\\t#{window_name}\\t#{@telegram_thread_id}"`
    output, return the pane ids whose window is DEAD-renamed but still carry the
    @telegram_thread_id binding. Split out from the tmux call so it's unit-testable
    without a live server. The window name is bridge-controlled (`DEAD - <name>`),
    the option value is a numeric thread id — neither contains a tab — so a 3-field
    tab split is safe; an unset option yields an empty third field and is skipped."""
    stale = []
    for line in list_panes_output.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        pane_id, wname, opt = parts
        if wname.startswith("DEAD") and opt:
            stale.append(pane_id)
    return stale


def clear_stale_pane_options():
    """Backstop the pane-keyed resolver's invariant: a pane carries
    @telegram_thread_id ONLY while its bridge session is live. The default reap
    path (kill_old=false) RENAMES a retired window to "DEAD - ..." but leaves the
    pane — and its stamped option — alive, and the in-session clear on /end /
    compaction is best-effort (a skipped step, or a session that died mid-reap,
    leaves the option set). A lingering option would mis-bind a fresh process later
    started in that pane. Here the router unsets it programmatically on any pane in
    a DEAD-renamed window. Idempotent, cheap (one list-panes per sweep), never
    raises. (kill_old=true destroys the pane, so its option is already gone.)"""
    out = TMUX.list_session_panes("#{pane_id}\t#{window_name}\t#{@telegram_thread_id}")
    for pane_id in _stale_pane_ids(out):
        TMUX.clear_binding(pane_id)
        log("backstop: cleared stale @telegram_thread_id on DEAD pane {}".format(pane_id))


def _pane_bound_to_thread(list_panes_output, pane_id, tkey):
    """Pure: given `list-panes -F "#{pane_id}\\t#{@telegram_thread_id}"` output,
    is `pane_id` still present AND still bound to thread `tkey`? Used to infer the
    liveness of a registry entry whose claude_pid is None (mid-bind / rollover /
    pre-pid format) from the AUTHORITATIVE, DURABLE pane option rather than treating
    it as immortally alive. Returns False if the pane is gone (its session died) or
    carries a different/absent binding (it was re-bound or its option was cleared).
    The option value is a numeric thread id and pane_id has no tab, so a 2-field
    tab split is safe; an unset option yields an empty second field (-> unbound)."""
    return _bound_in(bridge_backend.parse_pane_bindings(list_panes_output), pane_id, tkey)


def _bound_in(bindings, pane_id, tkey):
    """Is `pane_id` present in a TmuxBackend.list_bindings() map AND bound to `tkey`?"""
    if not pane_id:
        return False
    return bindings.get(pane_id) == str(tkey)


def _windows_to_reap(windows, seen, now_mono, grace_seconds):
    """Pure window-reaper policy (issue #6). Decide which shared-session tmux windows
    are confirmed-dead bridge corpses ripe for killing.

    Inputs:
      windows: iterable of (window_id, window_name, pane_dead:bool) — every window in
        the shared claude session.
      seen: {window_id: first_seen_monotonic} accumulated across prior sweeps.
      now_mono, grace_seconds: a corpse must persist this long before it's reaped.

    Returns (reap, seen_next):
      reap: window_ids that have been a corpse for >= grace_seconds.
      seen_next: the pruned/updated first-seen map — a corpse keeps (or gets) its
        first_seen; a NON-corpse is dropped so a window that stops qualifying re-arms
        the grace from scratch.

    A window is a corpse when it is bridge-NAMED and confirmed dead:
      - a retired handoff window (name starts 'DEAD - ' — exact retire prefix, so a
        user window like 'DEADLINE' is never matched), OR
      - an abandoned spawn whose pane has died (name starts 'tg-' AND pane_dead).
        The legacy 'tg:' prefix is still matched for pre-tmux-3.7 spawns.
    A LIVE 'tg-' spawn (claude still running, pane not dead) is never a corpse — it's
    left for the owner to /end, since killing it could discard live work."""
    reap, seen_next = [], {}
    for wid, wname, pane_dead in windows:
        corpse = wname.startswith("DEAD - ") or (wname.startswith(("tg-", "tg:")) and pane_dead)
        if not corpse:
            continue
        first = seen.get(wid, now_mono)
        seen_next[wid] = first
        if (now_mono - first) >= grace_seconds:
            reap.append(wid)
    return reap, seen_next


def reap_stale_windows(chat_id):
    """Kill confirmed-dead bridge windows in the shared claude tmux session (issue
    #6): retired 'DEAD - ' handoff windows and abandoned 'tg:' spawns whose pane has
    died, each after window_reap_grace_seconds. Opt-in (caller gates on
    window_reaper_enabled) because kill-window is irreversible. Only ever targets
    bridge-NAMED windows, so a user's own claude window is never touched; a live spawn
    is never killed. Posts a one-line summary to the General topic when it acts.
    Pairs with the #7 reconciliation sweep, which cleans the registry/topic side."""
    global _reap_seen
    cfg = load_compaction_cfg()
    grace = max(60, int(cfg.get("window_reap_grace_seconds", 3600) or 3600))
    out = TMUX.list_windows("#{window_id}\t#{window_name}\t#{pane_dead}")
    windows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        windows.append((parts[0], parts[1], parts[2] == "1"))
    reap, _reap_seen = _windows_to_reap(windows, _reap_seen, time.monotonic(), grace)
    if not reap:
        return
    name_of = {w[0]: w[1] for w in windows}
    killed = []
    for wid in reap:
        TMUX.kill(wid)
        killed.append(name_of.get(wid, wid))
        log("window-reaper: killed stale window {} ({})".format(wid, name_of.get(wid, "?")))
    if killed and chat_id is not None:
        try:
            send_message(chat_id, "🧹 Reaped {} stale tmux window(s): {}".format(
                len(killed), ", ".join(killed)), thread_id=None)
        except (urllib.error.URLError, OSError):
            pass


def typing_block_reason(pending_live, tail):
    """Why typing into this pane is unsafe right now, or None.

    send_text ends with Enter, and Enter on a native dialog picks the highlighted
    option, which for a permission prompt is "1. Yes". So never type while a
    permission/AskUserQuestion is pending (a PermissionRequest dialog stays on
    screen during the phone wait) or any prompt is on screen. tail None means the
    capture failed: fail closed."""
    if pending_live:
        return "permission or question pending"
    if tail is None:
        return "pane capture failed"
    sig = detect_wedge(tail)
    if sig is not None:
        return "prompt on screen ({})".format(sig)
    return None


def _pending_live(reg):
    sess = Path(reg.get("inbox_path") or "").parent
    if not reg.get("inbox_path"):
        return False
    paths = [sess / "perm-pending.json", sess / "auq-pending.json"]
    paths += sorted(sess.glob("perm-wait-*.json"))
    return any(live_pending(p) is not None for p in paths)


def _safe_to_type(reg, backend, pane, kind):
    try:
        tail = backend.capture(pane) or None   # backends return "" on failure
    except Exception:
        tail = None
    reason = typing_block_reason(_pending_live(reg), tail)
    if reason:
        log("{}: skipped topic {} (pane {}): {}".format(kind, reg.get("thread_id"), pane, reason))
        return False
    return True


def _nudge_pane(reg, text, kind):
    """Best-effort: send-keys a one-line instruction into the topic's pane (the
    pid-matched session). One line (no embedded newline) so Enter submits exactly
    once. Never raises. Returns True if a pane was found and nudged.

    INVARIANT: a nudge is a drain/compact IMPERATIVE only — it never carries the
    message payload. The payload always travels via the inbox; the nudge just
    tells the session to go read it. Keeping payload out of the nudge means a
    nudge can never be mistaken for task content."""
    try:
        cpid = reg.get("claude_pid")
        thread_id = reg.get("thread_id")
        if not cpid or thread_id is None:
            return False
        backend = backend_for(reg)
        pane = backend.find_session(reg) if backend else None
        if not pane:
            log("{}: no matching pane for topic {} (claude_pid {})".format(kind, thread_id, cpid))
            return False
        if not _safe_to_type(reg, backend, pane, kind):
            return False
        backend.send_text(pane, text)
        log("{}: nudged topic {} (pane {})".format(kind, thread_id, pane))
        return True
    except Exception as e:
        log("{}: error (ignored): {}".format(kind, e))
        return False


def wake_session(reg):
    """Push delivery (PRIMARY path): nudge the topic's pane to DRAIN its inbox now.

    In the smart-router / dumb-session model the session runs NO cron at all — it
    is purely reactive. A message waits on this push nudge (issued the instant the
    router routes it) or, if the nudge was missed (session busy, pane briefly
    gone), on the router's backstop re-nudge from context_loop. Either way the
    router owns all timing; the session just drains when told.

    The nudge is self-contained for the common case (it lists the drain steps
    inline) so a session whose attach-time bridge procedure has since compacted
    away can still drain from the nudge alone."""
    thread_id = reg.get("thread_id")
    nudge = ("TELEGRAM WAKE {tid}: a message arrived. DRAIN INBOX now (section A of your "
             "bridge procedure): run `~/.telegram-bridge/telegram-inbox.sh drain {tid}`, "
             "reply to each printed line via telegram-send.sh, then "
             "`~/.telegram-bridge/telegram-inbox.sh ack {tid}`. "
             "The router owns timing and your context gauge — you have no cron.").format(tid=thread_id)
    _nudge_pane(reg, nudge, "wake")
    # Throttle the backstop: record this attempt regardless of whether a pane was
    # found, so context_loop waits backstop_seconds before re-nudging (a missing
    # pane means a dead session; re-nudging it every tick would spin).
    tkey = Path(reg.get("inbox_path", "")).parent.name
    if tkey:
        _backstop_nudged_at[tkey] = time.monotonic()


def nudge_compact(reg):
    """Router-driven compaction: when the context thread sees a session cross
    trigger_pct (and it is not already compacting), nudge it to run its COMPACTION
    HANDOFF. Only the live process can /context-save + spawn its replacement, so
    the router can only ask; the session runs the handoff when nudged."""
    thread_id = reg.get("thread_id")
    nudge = ("TELEGRAM WAKE {tid}: /compact — your context gauge crossed the trigger. "
             "Run the COMPACTION HANDOFF from your bridge procedure now (save context, "
             "spawn a fresh replacement in this same topic, hand off).").format(tid=thread_id)
    _nudge_pane(reg, nudge, "compact")


def compute_status(reg, tkey):
    """Run telegram-context.py for one topic so it (re)writes SESS/status.json.
    The router owns the gauge. Best-effort with a timeout so a huge transcript scan
    can't wedge the context thread; runs under the router's own interpreter
    (context.py is pure stdlib python3)."""
    tp = reg.get("transcript_path")
    if not tp or not CONTEXT_SCRIPT.exists():
        return
    try:
        subprocess.run(
            [sys.executable, str(CONTEXT_SCRIPT), "--transcript", tp, "--thread", tkey],
            capture_output=True, text=True, timeout=30)
    except Exception as e:
        log("context: compute failed for topic {}: {}".format(tkey, e))


def _pid_alive(pid):
    """True if the process is alive. os.kill(pid, 0) signals nothing but raises
    ProcessLookupError if the pid is gone."""
    try:
        os.kill(int(pid), 0)
        return True
    except (ProcessLookupError, ValueError, TypeError):
        return False
    except PermissionError:
        return True  # exists, owned by another user (same-user here; defensive)


def live_pending(path):
    """The perm-/auq-pending record (or perm-wait-<req> file) at path while its
    waiter (the hook or the AUQ MCP server, whose pid it records) is running, else
    None. A record without a pid counts as live."""
    try:
        rec = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict):
        return None
    pid = rec.get("pid")
    if pid is not None and not _pid_alive(pid):
        return None
    return rec


def tap_is_current(pending, req, qidx=None):
    """Does a tap carrying req (and qidx, for AUQ) still match the pending record?
    A tap without a req is matched on the pending record alone."""
    if pending is None:
        return False
    if req is not None and pending.get("req") not in (None, req):
        return False
    if qidx is not None and pending.get("qidx") not in (None, qidx):
        return False
    return True


def prune_orphaned_registry():
    """Delete registry entries whose claude_pid is dead — orphaned by a reboot or
    a crash that killed the session without deregistering. A lingering dead-pid
    entry would otherwise let the permission hook mistake a FRESH session sharing
    that cwd for the (dead) bridged one and gate its tool calls to a Telegram
    topic no one is watching, hanging the session until the approval times out.
    Runs once at startup (the reboot case, where every bridged pid is gone); the
    permission hook's own _pid_alive check is the real-time backstop for entries
    that go stale between restarts. Entries with no claude_pid are left alone —
    we can't assess them, and they predate the pid-stamped format."""
    if not REGISTRY_DIR.is_dir():
        return
    for f in REGISTRY_DIR.glob("*.json"):
        try:
            cp = json.loads(f.read_text()).get("claude_pid")
        except (ValueError, OSError):
            continue
        if cp is not None and not _pid_alive(cp):
            try:
                f.unlink()
                log("pruned orphaned registry entry {} (dead claude_pid {})".format(f.name, cp))
            except OSError:
                pass


def _reclaim_stale_locks(reg, tkey, poll_ttl, handoff_ttl):
    """Clear a stale poll.lock.d / compacting.lock so a dead or abandoned drain or
    handoff can't wedge the topic (issue #8, FM1/FM2/FM5). A lock is stale when the
    session's claude_pid is dead, OR the lock's own mtime (its acquire time) is older
    than its TTL. pid-death is the fast, unambiguous signal; the TTL is the backstop
    for a session that is alive but abandoned its lock. The session also self-heals
    its own poll.lock.d in the drain procedure, but the router is the ONLY rescuer
    once the session process is gone."""
    cpid = reg.get("claude_pid")
    pid_dead = cpid is not None and not _pid_alive(cpid)
    now = time.time()
    sess = INBOX_ROOT / tkey
    poll = sess / "poll.lock.d"
    try:
        if poll.is_dir():
            age = now - poll.stat().st_mtime
            if pid_dead or age > poll_ttl:
                poll.rmdir()
                log("reclaimed stale poll.lock.d for topic {} (pid_dead={}, age={:.0f}s)".format(
                    tkey, pid_dead, age))
    except OSError:
        pass
    comp = sess / "compacting.lock"
    try:
        if comp.is_file():
            age = now - comp.stat().st_mtime
            if pid_dead or age > handoff_ttl:
                comp.unlink()
                log("reclaimed stale compacting.lock for topic {} (pid_dead={}, age={:.0f}s)".format(
                    tkey, pid_dead, age))
    except OSError:
        pass


# --- wedge detection (folded in from the retired standalone watchdog) -------
#
# A bridged session can block on a native prompt the bridge can't answer over
# Telegram: a native AskUserQuestion menu (renders as a "❯ 1." selection with an
# "Esc to cancel" footer), a trust-folder dialog, or an ssh passphrase. The
# permission hook + `--permission-mode dontAsk` suppress ordinary tool-permission
# prompts, so these are the residue. When one persists, the drain nudge just
# buffers behind it — only an outside actor can break the block. The router IS
# that actor (it already drives panes via send-keys), so it watches ONLY its own
# bridged panes and, after a dwell, sends Escape (which can only CANCEL, never
# approve — safe to do blind) and tells the owner. This replaces the old separate
# polling watchdog, which scanned every pane (incl. the user's own non-bridge
# sessions), fired too eagerly, and only alerted instead of resolving.
def detect_wedge(text):
    """Short signature if the pane's LIVE prompt region looks like a blocking
    prompt the bridge can't answer remotely, else None.

    Only the BOTTOM of the pane (the active prompt area) is inspected, and a match
    requires the prompt's interactive footer at the very end — not the words merely
    appearing somewhere. A session that DISPLAYS these strings as content (editing
    this very file, showing a captured menu, a transcript that quotes "Esc to
    cancel") must not be flagged and Esc'd — that false positive bit the bridge's
    own dev session. Requiring the footer near the end is what separates a real
    live prompt from text sitting in scrollback."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None
    tail = lines[-12:]
    last3 = "\n".join(tail[-3:])
    # ssh/git passphrase: a raw readline prompt on the final line(s).
    if re.search(r"Enter passphrase|Bad passphrase", last3):
        return "ssh-passphrase"
    # Claude Code choice menu (permission / AskUserQuestion / /model / trust-folder):
    # the cursor ❯ on a numbered option (ANY number — Claude Code points it at the
    # CURRENTLY-SELECTED option, e.g. `❯ 7.` in /model, not always `❯ 1.`) AND an
    # "Esc to cancel" footer at the very end, where a live prompt renders it.
    #
    # The footer stays anchored to last3 — that is the anti-false-positive guard
    # (a session merely DISPLAYING "Esc to cancel" as scrollback content rarely
    # ends on exactly that line). But the ❯-cursor line is searched over a WIDER
    # window: a rich AskUserQuestion renders a tall side-preview box beside the
    # options (e.g. /plan-eng-review's multi-line rationale panel), pushing the
    # cursor well above the footer. With a 12-line window the cursor fell just
    # outside and the wedge went undetected — the exact miss that stranded a
    # phone-driven session on a native menu. 28 lines spans a tall preview while
    # the footer anchor keeps false positives out.
    cursor_scan = "\n".join(lines[-28:])
    if re.search(r"esc to cancel", last3, re.I) and re.search(r"❯\s*\d+\.", cursor_scan):
        return "selection-prompt"
    return None


def wedge_excerpt(text):
    """One-line human hint of what the stuck prompt is asking."""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line or line.startswith("❯") or line.startswith("Esc to cancel"):
            continue
        if re.match(r"\d+\.\s", line):
            continue
        return line[:120]
    return "(prompt)"


def handle_wedge(reg, tkey, chat_id, dwell_s):
    """Detect + auto-clear a wedged BRIDGED session. Called per topic from the
    context loop. Only ever sends Escape (cancel), never an approval keystroke.

    Skips a topic with a permission already in flight to the phone (the hook owns
    it by design, not a wedge) and a session whose pane can't be resolved (dead
    process — a reaping concern, not a wedge)."""
    cpid = reg.get("claude_pid")
    thread_id = reg.get("thread_id")
    if not cpid or thread_id is None:
        return
    if live_pending(INBOX_ROOT / tkey / "perm-pending.json") is not None:
        _wedge_state.pop(tkey, None)
        return
    backend = backend_for(reg)
    pane = backend.find_session(reg) if backend else None
    if not pane:
        _wedge_state.pop(tkey, None)
        return
    tail = backend.capture(pane)
    sig = detect_wedge(tail)
    if sig is None:
        _wedge_state.pop(tkey, None)   # recovered or never wedged
        return
    prev = _wedge_state.get(tkey)
    now = time.monotonic()
    if prev is None or prev.get("sig") != sig:
        _wedge_state[tkey] = {"sig": sig, "first_seen": now, "acted": False}
        return
    if prev.get("acted"):
        return
    if (now - prev.get("first_seen", now)) < dwell_s:
        return
    # Ripe wedge: cancel it (Esc), tell the session why, ping the owner.
    excerpt = wedge_excerpt(tail)
    mins = int((now - prev["first_seen"]) // 60)
    backend.send_key(pane, bridge_backend.KEY_ESCAPE)
    prev["acted"] = True
    _wedge_state[tkey] = prev
    log("wedge: cancelled topic {} pane {} sig={} dwell~{}m: {}".format(
        thread_id, pane, sig, mins, excerpt))
    inject_inbox_note(
        reg,
        "[bridge] A native '{}' prompt was auto-cancelled (Esc) — the bridge "
        "can't answer native prompts over Telegram. If you need owner input, ASK "
        "in this topic (telegram-send.sh), don't open a native prompt. Otherwise "
        "retry or take another approach.".format(sig),
        from_id=0, username="bridge")
    # Do NOT nudge here: send-keys racing the just-sent Esc can land the nudge text
    # unsent in the input box (the menu is still clearing). The note is non-urgent
    # context, so let the normal undrained-inbox backstop deliver it on a later
    # sweep, once the pane has settled.
    if chat_id is not None:
        send_message(
            chat_id,
            "🪤 Auto-cleared a stuck prompt in this session (~{}m, '{}'):\n  {}\n\n"
            "It was blocking and couldn't be answered remotely, so I sent Esc to "
            "cancel it. The session will retry or ask here — reply to steer it."
            .format(mins, sig, excerpt),
            thread_id=thread_id)


# --- hung-MCP-tool recovery (issue #18, owner-deferred -> opt-in) ----------
#
# Distinct failure mode from the native-prompt wedge above: a BUSY bridged
# session hangs on an MCP tool call that never returns (a Gmail MCP wanting
# headless OAuth, a server that stalls). There is no Esc-to-cancel footer for
# detect_wedge to match, and the idle-only push/backstop can't reach a busy pane,
# so nothing self-heals it — today the owner manually sends Esc.
#
# The detection signature deliberately requires ALL of three independent signals
# (NEVER bare wall-clock), so a genuinely-progressing long task is never cut:
#   (1) the bridged pane has an UNDRAINED inbox (something is waiting), AND
#   (2) the transcript's last tool_use has NO matching tool_result, AND
#   (3) no transcript PROGRESS (new assistant turn / tool_result) for a dwell.
# Recovery is the SAME safe action as handle_wedge: Esc (cancel only, never an
# approval), a trusted inbox note, a drain nudge, and a 🪤 alert. Opt-in/off by
# default because issue #18 is owner-deferred.


def _scan_outstanding_tool(transcript_path, json_loads=None):
    """Pure scan of a Claude Code transcript JSONL. Returns
    (outstanding_tool_id, outstanding_tool_name, last_progress_ts):

      outstanding_tool_id — id of the final assistant `tool_use` that has NO
        later matching `tool_result`, or None if the last tool_use was answered
        (or there were no tool_use blocks at all).
      outstanding_tool_name — the `name` of that outstanding tool_use (e.g.
        `mcp__gmail__send`, `Bash`), or None when there is no outstanding tool.
        The caller gates on this so only the MCP hang class is auto-cancelled.
      last_progress_ts    — the `timestamp` string of the newest record that
        counts as PROGRESS: an assistant turn or a user tool_result. Non-progress
        appends (a `queue-operation` / queued-input line, meta records, anything
        that bumps file mtime without advancing the turn) are ignored, so a busy
        wedge can't be masked by mtime alone. None if nothing progressed.

    Robust to malformed lines (skipped) and missing files (returns
    (None, None, None)). json_loads is injectable for tests."""
    if json_loads is None:
        json_loads = json.loads
    last_tool_use_id = None          # newest assistant tool_use id seen
    last_tool_use_name = None        # its tool name (for the MCP-only gate)
    answered = set()                 # tool_use ids that got a tool_result
    last_progress_ts = None
    try:
        with open(transcript_path) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json_loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(obj, dict):
                    continue
                rtype = obj.get("type")
                # Only assistant turns and user tool_results are progress. A
                # 'queue-operation' (or any other meta/system append) bumps mtime
                # but is explicitly NOT progress — that's the whole point of
                # gating on transcript content rather than file mtime.
                if rtype not in ("assistant", "user"):
                    continue
                msg = obj.get("message") or {}
                content = msg.get("content")
                blocks = content if isinstance(content, list) else []
                if rtype == "assistant":
                    # An assistant turn is progress regardless of its blocks.
                    ts = obj.get("timestamp")
                    if ts:
                        last_progress_ts = ts
                    for b in blocks:
                        if isinstance(b, dict) and b.get("type") == "tool_use":
                            tid = b.get("id")
                            if tid:
                                last_tool_use_id = tid
                                last_tool_use_name = b.get("name")
                elif rtype == "user":
                    # A user turn is progress ONLY if it carries a tool_result
                    # (a plain queued/owner message isn't the tool returning).
                    saw_result = False
                    for b in blocks:
                        if isinstance(b, dict) and b.get("type") == "tool_result":
                            saw_result = True
                            ru = b.get("tool_use_id")
                            if ru:
                                answered.add(ru)
                    if saw_result:
                        ts = obj.get("timestamp")
                        if ts:
                            last_progress_ts = ts
    except OSError:
        return (None, None, None)
    outstanding = last_tool_use_id if (last_tool_use_id and
                                       last_tool_use_id not in answered) else None
    outstanding_name = last_tool_use_name if outstanding else None
    return (outstanding, outstanding_name, last_progress_ts)


def detect_hung_tool(reg, seen, now_mono, dwell_s,
                     scan=None, undrained=None):
    """Pure-ish policy: is this bridged topic a HUNG-MCP-TOOL wedge ripe to clear?

    Returns (action, seen_next) where action is the outstanding tool_use id to
    cancel (truthy -> act) or None (do nothing), and seen_next is the updated
    first-seen map for the caller to store back (mirrors _windows_to_reap). The
    in-memory map keys on tkey+tool_id so a NEW outstanding tool re-arms a clean
    dwell, and a router restart (empty map) re-arms from scratch.

    Detection is GATED to MCP tool calls (the outstanding tool_use name starts
    with `mcp__`) — a long Bash/WebFetch/native tool is never a candidate — and
    then requires: undrained inbox  +  outstanding MCP tool_use (no result)  +  no
    transcript progress since it first went outstanding, for >= dwell. A non-MCP
    outstanding tool or any missing signal clears the episode. scan/undrained are
    injectable for tests."""
    if scan is None:
        scan = _scan_outstanding_tool
    if undrained is None:
        undrained = undrained_count
    tkey = Path(reg.get("inbox_path", "")).parent.name
    seen = dict(seen)
    # Signal 1: an undrained inbox. A drained inbox means nothing is waiting on
    # this session, so even a slow tool is not "hanging the bridge".
    if undrained(reg) <= 0:
        seen.pop(tkey, None)
        return (None, seen)
    tp = reg.get("transcript_path")
    if not tp:
        seen.pop(tkey, None)
        return (None, seen)
    # Signals 2+3: outstanding tool_use, and whether the transcript has advanced.
    outstanding, outstanding_name, last_progress_ts = scan(tp)
    if not outstanding:
        seen.pop(tkey, None)                 # last tool_use was answered -> healthy
        return (None, seen)
    # MCP-only gate: the #18 hang class is an MCP tool that never returns (e.g. a
    # Gmail MCP wanting headless OAuth). A long Bash / WebFetch / native tool
    # legitimately runs with no transcript progress and an outstanding tool_use the
    # whole time, so without this gate an undrained inbox would Esc-cancel a HEALTHY
    # long task — exactly the wall-clock timeout #18 set out to avoid. Only flag MCP.
    if not (outstanding_name or "").startswith("mcp__"):
        seen.pop(tkey, None)
        return (None, seen)
    prev = seen.get(tkey)
    # A different outstanding tool, or first sight, (re)arms a clean dwell and
    # remembers the progress watermark at arm time.
    if (prev is None or prev.get("tool_id") != outstanding
            or prev.get("last_progress_ts") != last_progress_ts):
        seen[tkey] = {"tool_id": outstanding, "first_seen": now_mono,
                      "last_progress_ts": last_progress_ts, "acted": False}
        return (None, seen)
    if prev.get("acted"):
        return (None, seen)                  # already cancelled this episode
    if (now_mono - prev.get("first_seen", now_mono)) < dwell_s:
        return (None, seen)                  # outstanding, but within the dwell
    # Ripe: undrained + outstanding tool_use + no progress for >= dwell.
    return (outstanding, seen)


def handle_hung_tool(reg, tkey, chat_id, dwell_s):
    """Detect + auto-clear a BUSY bridged session hung on an MCP tool call (issue
    #18). Opt-in caller (mcp_hang_recovery_enabled); only ever sends Escape, the
    same safe cancel as handle_wedge. Skips a topic with a permission OR an
    AskUserQuestion in flight (the hook / AUQ MCP own those) and a session whose
    pane can't be resolved."""
    global _hung_tool_state
    cpid = reg.get("claude_pid")
    thread_id = reg.get("thread_id")
    if not cpid or thread_id is None:
        return
    # A pending permission (perm-pending.json) or AskUserQuestion (auq-pending.json)
    # is a SUPPORTED outstanding tool call blocking on the owner — not a hang. The
    # AUQ MCP waits far longer than the hung-tool dwell (300s), so without this
    # skip an undrained inbox would Esc-cancel the owner's own question.
    sess_dir = INBOX_ROOT / tkey
    if (live_pending(sess_dir / "perm-pending.json") is not None
            or live_pending(sess_dir / "auq-pending.json") is not None):
        _hung_tool_state.pop(tkey, None)
        return
    backend = backend_for(reg)
    pane = backend.find_session(reg) if backend else None
    if not pane:
        _hung_tool_state.pop(tkey, None)
        return
    action, _hung_tool_state = detect_hung_tool(
        reg, _hung_tool_state, time.monotonic(), dwell_s)
    if not action:
        return
    prev = _hung_tool_state.get(tkey, {})
    mins = int((time.monotonic() - prev.get("first_seen", time.monotonic())) // 60)
    backend.send_key(pane, bridge_backend.KEY_ESCAPE)
    prev["acted"] = True
    _hung_tool_state[tkey] = prev
    log("hung-tool: cancelled topic {} pane {} tool={} dwell~{}m".format(
        thread_id, pane, action, mins))
    inject_inbox_note(
        reg,
        "[bridge] A stuck tool call (no result for ~{}m) was auto-cancelled "
        "(Esc) — it looked hung (an MCP tool waiting on input the bridge can't "
        "provide, e.g. headless OAuth). Esc only CANCELS the call. Retry, take "
        "another approach, or if you need owner input ASK in this topic "
        "(telegram-send.sh) — don't block on a native/headless prompt.".format(mins),
        from_id=0, username="bridge")
    # Nudge a drain so the cancellation note (and any waiting inbox) is read once
    # the pane settles. Unlike the native-wedge case there is no menu still
    # clearing under the Esc, so a nudge is safe here.
    wake_session(reg)
    if chat_id is not None:
        send_message(
            chat_id,
            "🪤 Auto-cleared a hung tool call in this session (~{}m with no "
            "result). It was blocking and the session is busy, so I sent Esc to "
            "cancel it. The session will retry or ask here — reply to steer it."
            .format(mins),
            thread_id=thread_id)


def context_loop():
    """Daemon thread: the router's timing engine, OFF the getUpdates path (a big
    transcript scan or a re-nudge must never stall the message pump). On each
    interval, for every attached topic it:

      1. refreshes the context gauge (writes status.json the main loop reads),
      2. nudges /compact if the session crossed trigger_pct (and isn't already
         handing off),
      3. backstops delivery: re-nudges a DRAIN if the inbox is still undrained
         (the push nudge in handle_message was missed), throttled to
         backstop_seconds and skipped entirely when the inbox is drained.

    This is what lets the session run NO cron: the router both pushes on arrival
    and re-pushes undrained inboxes. update_stickies() (on the main loop) still
    just READS the status.json this thread writes — fast, no scan."""
    while _running:
        cfg = load_compaction_cfg()
        interval = max(15, int(cfg.get("context_interval_seconds", 90) or 90))
        trigger = cfg.get("trigger_pct", 0.85)
        backstop = max(60, int(cfg.get("backstop_seconds", 300) or 300))
        poll_lock_ttl = max(60, int(cfg.get("poll_lock_ttl_seconds", 1800) or 1800))
        handoff_lock_ttl = max(60, int(cfg.get("handoff_lock_ttl_seconds", 600) or 600))
        wedge_dwell = max(60, int(cfg.get("wedge_dwell_seconds", 300) or 300))
        # Hung-MCP-tool recovery (issue #18) — opt-in/off (owner-deferred). The
        # dwell default is a fixed 300s (CONFIG_DEFAULTS always supplies it, so the
        # old `wedge_dwell_seconds` fallback was dead code); override in
        # compaction.json with mcp_hang_dwell_seconds.
        mcp_hang_on = bool(cfg.get("mcp_hang_recovery_enabled"))
        mcp_hang_dwell = max(60, int(cfg.get("mcp_hang_dwell_seconds", 300) or 300))
        # chat_id (for owner wedge alerts) read once per sweep — cheap small file.
        sweep_chat_id = load_state().get("chat_id")
        try:
            drain_alert_spool(sweep_chat_id)
        except Exception as e:
            log("alert spool: drain error (ignored): {}".format(e))
        # Backstop the pane-keyed binding once per sweep: unset @telegram_thread_id
        # on any DEAD-renamed pane whose in-session clear was missed, so a reused
        # pane can't mis-resolve to a retired topic. Pane-level, not per-topic.
        clear_stale_pane_options()
        if REGISTRY_DIR.is_dir():
            for f in REGISTRY_DIR.glob("*.json"):
                tkey = f.stem
                try:
                    reg = json.loads(f.read_text())
                except (ValueError, OSError):
                    continue
                if reg.get("thread_id") is None:
                    continue
                # Backfill transcript_path: the programmatic bind (spawn/attach)
                # writes the entry before the transcript file exists, so the gauge
                # would stay dormant. Prefer the EXACT pane_id match (re-checked each
                # sweep so a rollover — new pane, new transcript — re-points even if an
                # earlier sweep made a cwd guess); fall back to cwd-newest only until a
                # pane match exists. Persisted preserving pane_id/claude_pid/spawned.
                _recs = _load_self_records()
                _pane_tp = (_select_transcript_by_pane(_recs, reg.get("pane_id"))
                            or _select_transcript_by_pane(_recs, reg.get("rex_block"),
                                                          key="rex_block"))
                if _pane_tp:
                    if _pane_tp != reg.get("transcript_path"):
                        reg["transcript_path"] = _pane_tp
                        _persist_registry(tkey, reg)
                elif not reg.get("transcript_path"):
                    _cwd_tp = _select_transcript_for_cwd(_recs, reg.get("cwd", ""))
                    if _cwd_tp:
                        reg["transcript_path"] = _cwd_tp
                        _persist_registry(tkey, reg)
                compute_status(reg, tkey)
                # Clear a stale poll.lock.d / compacting.lock first, so a dead or
                # abandoned drain/handoff can't wedge the topic and block the
                # compaction + backstop checks below (issue #8, FM1/FM2/FM5).
                _reclaim_stale_locks(reg, tkey, poll_lock_ttl, handoff_lock_ttl)
                # Router-driven compaction trigger detection. Guard on
                # compacting.lock so we nudge once, not every interval while the
                # session is mid-handoff (the session creates the lock when it
                # starts the handoff and removes it at the cutover).
                status = read_status(tkey)
                pct = (status or {}).get("pct")
                lock = INBOX_ROOT / tkey / "compacting.lock"
                if pct is not None and pct >= trigger and not lock.exists():
                    nudge_compact(reg)
                # Backstop the push delivery. handle_message nudges the moment it
                # routes a message; if that nudge was missed (session mid-task, or
                # the pane was briefly gone) the inbox stays undrained — re-issue
                # the drain nudge, but ONLY while something is actually undrained
                # and no more than once per backstop_seconds. A drained inbox is
                # never nudged, so an idle session costs zero tokens. Skip while a
                # handoff is in flight (the session is busy compacting).
                elif undrained_count(reg) > 0 and not lock.exists():
                    if (time.monotonic() - _backstop_nudged_at.get(tkey, 0.0)) >= backstop:
                        wake_session(reg)
                # Wedge watch: auto-clear a native prompt the bridge can't answer
                # remotely. Skip mid-handoff (a compaction legitimately drives the
                # pane and may transiently look like a prompt).
                if not lock.exists():
                    handle_wedge(reg, tkey, sweep_chat_id, wedge_dwell)
                    # Hung-MCP-tool watch (issue #18): a BUSY session stuck on an
                    # MCP tool call detect_wedge can't see (no native footer).
                    # Opt-in/off (owner-deferred); same compacting.lock guard.
                    if mcp_hang_on:
                        handle_hung_tool(reg, tkey, sweep_chat_id, mcp_hang_dwell)
        # Topic reaper ("tidy forum"): TTL-delete forum topics closed longer than
        # the TTL so ended/rolled-over sessions don't pile up closed topics. Opt-in
        # (deleteForumTopic is irreversible) and throttled well below the TTL, so
        # most sweeps are a cheap timestamp check that does nothing.
        if cfg.get("topic_reaper_enabled"):
            global _last_topic_reap
            reap_every = max(300, int(cfg.get("topic_reap_interval_seconds", 3600) or 3600))
            if (time.monotonic() - _last_topic_reap) >= reap_every:
                ttl = max(3600, int(cfg.get("topic_ttl_seconds", 604800) or 604800))
                reap_topics(sweep_chat_id, ttl)
                _last_topic_reap = time.monotonic()
        # Session<->topic reconciliation ("no drift"): close topics whose session
        # is gone (so a phone message never routes into a void) and drop the dead
        # registry entry. Reversible (closeForumTopic, not delete), so always-on
        # unlike the reaper above. Throttled to ~20m — most sweeps skip it.
        global _last_reconcile
        recon_every = max(300, int(cfg.get("reconcile_interval_seconds", 1200) or 1200))
        if (time.monotonic() - _last_reconcile) >= recon_every:
            reconcile_sessions_topics(sweep_chat_id)
            _last_reconcile = time.monotonic()
        # Window reaper ("janitor"): kill confirmed-dead bridge windows in the shared
        # tmux session (retired 'DEAD -' + abandoned 'tg:' dead-pane spawns) after a
        # grace. Opt-in (kill-window is irreversible). Cleans the tmux side; the
        # reconcile sweep above cleans the registry/topic side (issue #6 + #7).
        if cfg.get("window_reaper_enabled"):
            global _last_window_reap
            wreap_every = max(300, int(cfg.get("window_reap_interval_seconds", 1800) or 1800))
            if (time.monotonic() - _last_window_reap) >= wreap_every:
                reap_stale_windows(sweep_chat_id)
                _last_window_reap = time.monotonic()
        # Sleep in 1s slices so SIGTERM/shutdown is responsive.
        slept = 0
        while _running and slept < interval:
            time.sleep(1)
            slept += 1


# --- rich permission round-trip --------------------------------------------
#
# The in-session permission hook writes perm-pending.json and polls
# perm-answer.json. We translate a button tap or a typed reply into that answer
# file. The owner's free-text note/redirect is delivered to the model via the
# TRUSTED inbox (a spawned model distrusts hook-injected text), while the
# allow/deny DECISION rides perm-answer.json to unblock the hook.
PERM_APPROVE = {"y", "yes", "ok", "okay", "approve", "approved", "allow", "go", "yep", "sure"}
PERM_DENY = {"n", "no", "deny", "denied", "reject", "stop", "nope"}
PERM_ALWAYS = {"always", "always-allow", "alwaysallow"}


def write_perm_answer(session_dir, decision, note=None, req=None, per_request=False):
    """Hand the hook its decision (and whether a note was sent). req names the
    request it answers, so a concurrent waiter leaves it alone. A tap answers into
    perm-answer-<req>.json (per_request), so taps on two live requests can't
    overwrite each other; typed replies use perm-answer.json."""
    try:
        rec = {"decision": decision, "ts": now_iso()}
        if note:
            rec["note"] = note
        if req:
            rec["req"] = req
        name = ("perm-answer-{}.json".format(req) if per_request and req
                else "perm-answer.json")
        (session_dir / name).write_text(json.dumps(rec))
        return True
    except OSError as e:
        log("ERROR perm-answer write: {}".format(e))
        return False


def inject_inbox_note(reg, text, from_id, username):
    """Deliver the owner's note/redirect as a TRUSTED inbox message the session
    drains once the gated tool resolves (the hook only carries the decision)."""
    try:
        inbox = Path(reg["inbox_path"])
        inbox.parent.mkdir(parents=True, exist_ok=True)
        with inbox.open("a") as fh:
            fh.write(json.dumps({"ts": now_iso(), "from": from_id,
                                 "username": username, "text": text}) + "\n")
        return True
    except OSError as e:
        log("ERROR inbox note inject: {}".format(e))
        return False


# --- topic lifecycle ledger + reaper ("tidy forum") ------------------------
#
# OQ1 confirmed forum_topic_created/closed/reopened arrive in getUpdates as
# bot-authored `message` service updates (the close message's `date` IS the
# closed_at a TTL needs). They're intercepted in handle_message AHEAD of the
# owner-filter (which would drop them as not-from-owner) and folded into a small
# ledger keyed by thread id. The opt-in reaper then deleteForumTopic's any topic
# closed longer than the TTL, so ended/rolled-over sessions don't leave the forum
# cluttered with closed topics. Topics created before the ledger shipped aren't
# tracked (no event was ever recorded for them) — tidy those once by hand; the
# reaper keeps it clean from here on.

FORUM_TOPIC_KEYS = ("forum_topic_created", "forum_topic_closed",
                    "forum_topic_reopened", "forum_topic_edited")


def load_ledger():
    """The topic ledger dict (thread_id str -> record), or {} if absent/corrupt."""
    try:
        data = json.loads(TOPICS_LEDGER.read_text())
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}


def save_ledger(ledger):
    """Atomically persist the ledger. Best-effort; never raises into a caller."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = TOPICS_LEDGER.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(ledger, indent=2))
        tmp.replace(TOPICS_LEDGER)
    except OSError as e:
        log("WARN save_ledger: {}".format(e))


def record_topic_event(msg, thread_id):
    """Fold one forum_topic_* service message into the ledger. Timestamps come from
    the message `date` (epoch) — for a close that IS closed_at, which the reaper
    ages against. Best-effort: a bad/partial event never breaks the update pump."""
    try:
        tkey = str(thread_id)
        when = int(msg.get("date") or 0) or int(time.time())
        ledger = load_ledger()
        rec = ledger.get(tkey) or {"thread_id": int(thread_id)}
        if "forum_topic_created" in msg:
            name = (msg.get("forum_topic_created") or {}).get("name")
            if name:
                rec["name"] = name
            rec["created_at"] = rec.get("created_at") or when
            rec["state"] = "open"
            rec["closed_at"] = None
        elif "forum_topic_closed" in msg:
            rec["state"] = "closed"
            rec["closed_at"] = when
        elif "forum_topic_reopened" in msg:
            rec["state"] = "open"
            rec["closed_at"] = None
        elif "forum_topic_edited" in msg:
            name = (msg.get("forum_topic_edited") or {}).get("name")
            if name:
                rec["name"] = name
        else:
            return  # not a lifecycle event we track
        ledger[tkey] = rec
        save_ledger(ledger)
        log("ledger: topic {} -> {}".format(tkey, rec.get("state")))
    except (ValueError, TypeError) as e:
        log("WARN record_topic_event: {}".format(e))


def _topics_to_reap(ledger, now_epoch, ttl_seconds):
    """Pure: thread-id keys whose topic has been CLOSED at least ttl_seconds ago.
    Open topics, and closed ones still within the TTL, are kept; a closed entry
    with no closed_at is skipped (it can't be aged). Split out so the reap policy
    is unit-testable without the Telegram API."""
    out = []
    for tkey, rec in (ledger or {}).items():
        if not isinstance(rec, dict) or rec.get("state") != "closed":
            continue
        closed_at = rec.get("closed_at")
        if not closed_at:
            continue
        try:
            if (now_epoch - int(closed_at)) >= ttl_seconds:
                out.append(tkey)
        except (ValueError, TypeError):
            continue
    return out


def delete_forum_topic(chat_id, thread_id):
    """deleteForumTopic — permanently remove a forum topic and its messages.
    Best-effort; returns True only on an ok response so the reaper can keep a
    failed entry for a later retry instead of dropping it from the ledger."""
    try:
        r = api_call("deleteForumTopic",
                     {"chat_id": chat_id, "message_thread_id": thread_id})
        return bool(r.get("ok"))
    except (urllib.error.URLError, OSError) as e:
        log("WARN deleteForumTopic {}: {}".format(thread_id, e))
        return False


def close_forum_topic(chat_id, thread_id):
    """closeForumTopic — CLOSE (not delete) a forum topic. Reversible (an owner can
    reopen it), which is why reconciliation closes orphans always-on while the
    delete-reaper stays opt-in. Best-effort; returns True only on an ok response so
    the caller marks the ledger closed only when the close actually landed.

    A 400 (topic deleted, already closed, bad id) won't succeed on retry, so it
    returns "gone", which callers treat as closed; otherwise every reconcile sweep
    re-alerts and re-closes the same dead topic forever."""
    try:
        r = api_call("closeForumTopic",
                     {"chat_id": chat_id, "message_thread_id": thread_id})
        return bool(r.get("ok"))
    except urllib.error.HTTPError as e:
        desc = _http_error_description(e)
        log("WARN closeForumTopic {}: {} {}".format(thread_id, e, desc))
        return "gone" if e.code == 400 else False
    except (urllib.error.URLError, OSError) as e:
        log("WARN closeForumTopic {}: {}".format(thread_id, e))
        return False


def _http_error_description(e):
    try:
        return json.loads(e.read().decode() or "{}").get("description") or ""
    except (ValueError, OSError, AttributeError):
        return ""


def _reconcile_plan(entries, ledger, now_epoch, grace_seconds):
    """Pure reconciliation policy (issue #7): given the current registry + ledger,
    decide which forum topics to close and which registry entries to drop, so the
    router's two views of the world can't silently drift.

    Inputs:
      entries: iterable of (tkey, thread_id:int, alive:bool) — one per registry
        file that has a thread_id. `alive` folds BOTH pid-liveness AND a mid-handoff
        guard: a session whose claude_pid is dead is NOT alive, but a session that
        is compacting (or whose pid can't be assessed) IS treated as alive so a
        rollover-in-flight is never closed.
      ledger: topics.json dict (tkey -> record).
      now_epoch, grace_seconds: the direction-B grace window.

    Returns (close, drop):
      close: list of (thread_id:int, tkey:str, reason:str), reason in
        {'session-ended', 'orphan-topic'}.
      drop:  list of tkey whose registry/<tkey>.json should be unlinked.

    Direction A (registry -> topic): a registry entry that is not alive is a dead
    session — drop the entry (so a phone message gets the 'no session' reply rather
    than routing into a void), and close its topic unless the ledger already marks
    it closed (avoids a redundant close/alert on a topic the owner already closed).

    Direction B (topic -> registry): a ledger topic still 'open' with NO registry
    entry and a created_at older than grace_seconds is an orphan (its session died
    and was pruned, e.g. across a reboot) — close it. The grace window avoids racing
    a topic that was just created and is still mid-bind."""
    have = {tkey for tkey, _tid, _alive in entries}
    close, drop = [], []
    for tkey, tid, alive in entries:
        if alive:
            continue
        drop.append(tkey)
        if (ledger.get(tkey) or {}).get("state") != "closed":
            close.append((tid, tkey, "session-ended"))
    for tkey, rec in (ledger or {}).items():
        if not isinstance(rec, dict) or rec.get("state") != "open":
            continue
        if tkey in have:                       # has a registry entry -> direction A's job
            continue
        try:
            tid = int(rec.get("thread_id") or int(tkey))
        except (ValueError, TypeError):
            continue
        if tid <= 1:                           # guard General / invalid ids
            continue
        created = rec.get("created_at")
        if created is None:                    # can't age -> leave alone
            continue
        try:
            if (now_epoch - int(created)) >= grace_seconds:
                close.append((tid, tkey, "orphan-topic"))
        except (ValueError, TypeError):
            continue
    return close, drop


def reconcile_sessions_topics(chat_id):
    """Reconcile registry <-> live session <-> forum topic (issue #7). Close the
    forum topic of any session that has gone away (so a phone message never routes
    into a void) and drop its registry entry; also close ledger topics with no
    backing session. closeForumTopic is reversible, so this is always-on (unlike
    the delete-reaper). No-op without a chat_id. Pure policy lives in
    _reconcile_plan; this is the impure shell (filesystem + Telegram API)."""
    if chat_id is None:
        return
    registry = {}
    if REGISTRY_DIR.is_dir():
        for f in REGISTRY_DIR.glob("*.json"):
            try:
                reg = json.loads(f.read_text())
            except (ValueError, OSError):
                continue
            if reg.get("thread_id") is not None:
                registry[f.stem] = reg
    cfg = load_compaction_cfg()
    grace = max(60, int(cfg.get("reconcile_grace_seconds", 600) or 600))
    now = int(time.time())
    # One list-panes per sweep, reused for every null-pid entry's pane inference.
    _panes_out = None
    entries = []
    for tkey, reg in registry.items():
        cpid = reg.get("claude_pid")
        # Mid-handoff (compacting.lock present) counts as alive: a rollover briefly
        # has a dead old pid before the replacement re-registers — don't close it.
        handoff = (INBOX_ROOT / tkey / "compacting.lock").exists()
        if cpid is not None:
            alive = _pid_alive(cpid) or handoff
        else:
            # claude_pid None: instead of treating it as immortally alive (which
            # would let a dead session's topic sink phone messages into a /tmp inbox
            # forever), infer liveness from the bound tmux pane — the AUTHORITATIVE
            # @telegram_thread_id binding. A pane that's still present AND still bound
            # to this thread is alive; a gone/re-bound pane past the grace window is a
            # dead session -> close + drop. Within grace, or with NO pane_id to assess
            # (truly unassessable / pre-pane format), leave it alone (backward compat).
            pane_id = reg.get("pane_id")
            if pane_id and not handoff:
                if _panes_out is None:
                    # Cross-session ("-a"), NOT scoped to TMUX_SESSION: a keyboard
                    # `/telegram` self-bind (bridge_bind._self_bind_main) binds
                    # $TMUX_PANE in WHATEVER tmux session the user is in, often not
                    # the shared "claude" one, and can store claude_pid=None when its
                    # pid capture fails. A session-scoped probe would miss that live
                    # foreign-session pane, fall through to the mtime grace, and wrongly
                    # close its topic. Matching is by exact pane_id + binding, so "-a"
                    # adds no false positives. (The session-scoped list-panes probes
                    # elsewhere are deliberate — they only operate on bridge-managed
                    # windows in the shared session.)
                    _panes_out = TMUX.list_bindings()
                bound = _bound_in(_panes_out, pane_id, tkey)
                if bound:
                    alive = True
                else:
                    try:
                        age = now - (REGISTRY_DIR / "{}.json".format(tkey)).stat().st_mtime
                    except OSError:
                        age = 0
                    alive = age < grace      # within grace (or unmeasurable) -> keep
            else:
                # No pane_id (unassessable / pre-pane) or mid-handoff -> treat as alive.
                alive = True
        entries.append((tkey, int(reg["thread_id"]), alive))
    ledger = load_ledger()
    close, drop = _reconcile_plan(entries, ledger, now, grace)
    if not close and not drop:
        return
    changed = False
    for tid, tkey, reason in close:
        try:
            if reason == "session-ended":
                send_message(chat_id, "⚰️ This session has ended — closing the topic. "
                             "Reopen it, or use /new to start a fresh session.",
                             thread_id=tid)
            else:
                send_message(chat_id, "⚰️ No live session maps to this topic — closing it. "
                             "Use /new to start a fresh session.", thread_id=tid)
        except (urllib.error.URLError, OSError):
            pass
        if close_forum_topic(chat_id, tid):
            rec = ledger.get(tkey) or {"thread_id": tid}
            rec["state"] = "closed"
            rec["closed_at"] = rec.get("closed_at") or int(time.time())
            ledger[tkey] = rec
            changed = True
            log("reconcile: closed orphan topic {} ({})".format(tkey, reason))
    if changed:
        save_ledger(ledger)
    for tkey in drop:
        try:
            (REGISTRY_DIR / "{}.json".format(tkey)).unlink()
            log("reconcile: dropped dead registry entry {}".format(tkey))
        except OSError:
            pass


def reap_topics(chat_id, ttl_seconds):
    """Delete every topic closed longer than ttl_seconds and drop it from the
    ledger. No-op without a chat_id. A topic whose delete fails stays in the ledger
    (retried next sweep). Caller gates this on topic_reaper_enabled."""
    if chat_id is None:
        return
    ledger = load_ledger()
    doomed = _topics_to_reap(ledger, int(time.time()), ttl_seconds)
    if not doomed:
        return
    changed = False
    for tkey in doomed:
        if delete_forum_topic(chat_id, int(tkey)):
            ledger.pop(tkey, None)
            changed = True
            log("reaper: deleted long-closed topic {} (ttl {}s)".format(tkey, ttl_seconds))
    if changed:
        save_ledger(ledger)


def handle_message(msg, state):
    chat = msg.get("chat", {})
    frm = msg.get("from", {})
    chat_id = chat.get("id")
    from_id = frm.get("id")
    username = frm.get("username")
    text = normalize_command((msg.get("text") or "").strip())
    caption = normalize_command((msg.get("caption") or "").strip())
    message_id = msg.get("message_id")
    thread_id = msg.get("message_thread_id")
    tkey = thread_key(thread_id)

    # Image attachments: a phone photo arrives as `photo` (size variants — last
    # is largest), an image file as a `document` with an image/* mime type. The
    # caption (if any) is the accompanying instruction. Commands (/...) never
    # carry images, so this only matters on the routing path below.
    photo = msg.get("photo") or []
    doc = msg.get("document") or {}
    image_file_id = None
    if photo:
        image_file_id = photo[-1].get("file_id")
    elif str(doc.get("mime_type", "")).startswith("image/"):
        image_file_id = doc.get("file_id")

    if from_id is None or chat_id is None:
        return

    # --- topic lifecycle ledger ---
    # forum_topic_* are bot-authored service messages (OQ1), so they MUST be folded
    # into the ledger here, ahead of the owner-filter below that would drop them as
    # not-from-owner. Scoped to the control chat (or pre-bootstrap, when chat_id is
    # still unset). Recording is the whole job — these are never tasks or commands.
    if thread_id is not None and any(k in msg for k in FORUM_TOPIC_KEYS):
        if state.get("chat_id") in (None, chat_id):
            record_topic_event(msg, thread_id)
        return

    # --- bootstrap: first message from the expected owner claims the bridge ---
    if state.get("allowed_user_id") is None:
        expected = state.get("allowed_username")
        if expected and username and username.lower() != expected.lower():
            log("bootstrap: ignoring message from @{} (expected @{})".format(username, expected))
            return
        state["allowed_user_id"] = from_id
        state["chat_id"] = chat_id
        if username and not state.get("allowed_username"):
            state["allowed_username"] = username
        save_state(state)
        log("BOOTSTRAP: owner=@{} ({}) chat_id={} is_forum={}".format(
            username, from_id, chat_id, chat.get("is_forum")))
        register_commands(chat_id)
        send_message(chat_id, WELCOME.format(username=username or "you"), thread_id=thread_id)
        return

    # --- enforce owner + chat lock ---
    if from_id != state["allowed_user_id"]:
        log("drop: from {} (@{}) not owner".format(from_id, username))
        return
    if state.get("chat_id") is not None and chat_id != state["chat_id"]:
        log("drop: chat {} not the bootstrapped control chat".format(chat_id))
        return

    # --- setup / meta commands ---
    # These daemon-level commands (whoami/help/sessions/new/attach) are handled
    # here from ANY topic, not just General — intentional. Every topic doubles as
    # a control channel, so you can spawn or adopt a sibling session from wherever
    # you happen to be; the reply lands in the topic you typed it in. Do NOT gate
    # these on "General only" — the any-topic reach is a deliberate feature.
    cmd = text.split()[0].lstrip("/").lower() if text else ""
    cmd = cmd.split("@")[0]  # strip /cmd@botname form
    if cmd == "whoami":
        send_message(chat_id,
                     "chat_id: {}\nyour user_id: {}\ntopic (message_thread_id): {}\nis_forum: {}".format(
                         chat_id, from_id, thread_id, chat.get("is_forum")),
                     thread_id=thread_id, reply_to=message_id)
        return
    if cmd == "help":
        send_message(chat_id, HELP, thread_id=thread_id, reply_to=message_id)
        return
    if cmd == "sessions":
        entries = []
        if REGISTRY_DIR.exists():
            for f in sorted(REGISTRY_DIR.glob("*.json")):
                try:
                    reg = json.loads(f.read_text())
                    entries.append("• topic {} — {} ({})".format(
                        reg.get("thread_id"), reg.get("context") or "?", reg.get("cwd") or "?"))
                except (ValueError, OSError):
                    continue
        send_message(chat_id,
                     "Attached sessions:\n" + ("\n".join(entries) if entries else "(none)"),
                     thread_id=thread_id, reply_to=message_id)
        return
    if cmd == "new":
        # /new <dir|alias> [intent note...] — the first whitespace-delimited token
        # after the command is the dir/alias; everything after it is an optional
        # free-text intent note injected into the spawn prompt so the fresh session
        # starts knowing why it was created (issue #11). No dir -> default home, no
        # note. A dir with spaces must be an alias: the note boundary is the first
        # space after the dir token.
        parts = text.split(maxsplit=2)
        target = parts[1].strip() if len(parts) > 1 else "~"
        intent = parts[2].strip() if len(parts) > 2 else ""
        if not SPAWN_SCRIPT.exists():
            send_message(chat_id, "spawn script missing: {}".format(SPAWN_SCRIPT),
                         thread_id=thread_id, reply_to=message_id)
            return
        spawner = BACKENDS.get(SPAWN_BACKEND)
        if spawner is None:
            send_message(chat_id, "spawn failed: unknown TELEGRAM_BRIDGE_SPAWN_BACKEND "
                         "{!r}".format(SPAWN_BACKEND), thread_id=thread_id,
                         reply_to=message_id)
            return
        try:
            proc = spawner.spawn(SPAWN_SCRIPT, target, intent)
        except Exception as e:
            send_message(chat_id, "spawn failed: {}".format(e),
                         thread_id=thread_id, reply_to=message_id)
            log("new: spawn {} raised {}".format(target, e))
            return
        if proc.returncode == 0:
            note = "\nIntent: {}".format(intent) if intent else ""
            send_message(chat_id,
                         "Spawning a session in {} ...{}\nIt will open its own topic "
                         "and post there once attached.".format(target, note),
                         thread_id=thread_id, reply_to=message_id)
        else:
            err = (proc.stderr or proc.stdout or "unknown error").strip()
            send_message(chat_id, "spawn failed: {}".format(err),
                         thread_id=thread_id, reply_to=message_id)
        log("new: spawn {} intent={!r} rc={}".format(target, intent, proc.returncode))
        return

    if cmd == "attach":
        # /attach [<n>|<window>|all] — adopt EXISTING, unattached Claude session(s)
        # in the shared tmux session into their own topic(s). With no arg, list
        # candidates; `all` binds every candidate. The router BINDS programmatically
        # (off the LLM): create topic, stamp the pane option, write the registry
        # (spawned:false → a user-owned window, only detached on /end, never reaped),
        # THEN send /telegram-bridge so the session loads only the drain procedure —
        # it detects the pane option is already set and skips create/register/stamp.
        # All bind paths go through the shared _attach_one.
        parts = text.split(maxsplit=1)
        selector = parts[1].strip() if len(parts) > 1 else ""
        cands = list_unattached_claude_panes()
        if not cands:
            send_message(chat_id, "No unattached Claude sessions found in the tmux session.",
                         thread_id=thread_id, reply_to=message_id)
            return
        if not selector:
            lines = ["Unattached Claude sessions — reply /attach <n> to bind one, "
                     "or /attach all for every one:"]
            for i, (pid, widx, label) in enumerate(cands, 1):
                lines.append("{}. {} (window {})".format(i, label, widx))
            send_message(chat_id, "\n".join(lines), thread_id=thread_id, reply_to=message_id)
            return
        if selector.lower() == "all":
            # Bulk-bind every candidate. Each is an independent topic create; a
            # failure on one (createForumTopic) is reported but doesn't abort the
            # rest. Report the roster so the owner knows which topics appeared.
            bound, failed = [], []
            for c in cands:
                if _attach_one(chat_id, c) is not None:
                    bound.append(c[2])
                else:
                    failed.append(c[2])
            msg = ("Attached {} session(s): {}".format(len(bound), ", ".join(bound))
                   if bound else "Couldn't attach any session.")
            if failed:
                msg += "\nFailed ({}): {}".format(len(failed), ", ".join(failed))
            if bound:
                msg += "\nEach opens its own topic and starts draining shortly."
            send_message(chat_id, msg, thread_id=thread_id, reply_to=message_id)
            return
        target = None
        if selector.isdigit():
            k = int(selector) - 1
            if 0 <= k < len(cands):
                target = cands[k]
        if target is None:
            for c in cands:
                if selector in (c[2], c[1]):   # label or window index
                    target = c
                    break
        if target is None:
            send_message(chat_id, "No match for {!r}. Send /attach with no argument to list."
                         .format(selector), thread_id=thread_id, reply_to=message_id)
            return
        new_tid = _attach_one(chat_id, target)
        if new_tid is None:
            send_message(chat_id, "Couldn't create a topic for {} — not attaching."
                         .format(target[2]), thread_id=thread_id, reply_to=message_id)
            return
        send_message(chat_id, "Attached {} to its topic — it'll start draining shortly."
                     .format(target[2]), thread_id=thread_id, reply_to=message_id)
        return

    # --- route to the session that owns this topic ---
    reg = load_registry(tkey)
    if reg is None:
        if tkey == "general":
            send_message(chat_id,
                         "This is the General topic — no session is attached here. "
                         "Run /telegram in a Claude session to open a dedicated topic, "
                         "or /sessions to see active ones.",
                         thread_id=thread_id, reply_to=message_id)
        else:
            send_message(chat_id,
                         "No Claude session is attached to this topic. The session may have "
                         "ended. Run /telegram in a session to claim a new topic.",
                         thread_id=thread_id, reply_to=message_id)
        return

    inbox = Path(reg["inbox_path"])
    inbox.parent.mkdir(parents=True, exist_ok=True)

    # AskUserQuestion in progress for this topic? A typed reply is the ANSWER, not
    # a new task: route it to the answer file the MCP server polls (instead of the
    # task inbox, which the blocked session can't drain anyway). The MCP maps a
    # bare number to that option, free text to an "Other" answer, and "1 3" to
    # multiple. Only plain text (no image) is treated as an answer; images and the
    # no-pending case fall through to normal routing.
    auq_pend = live_pending(inbox.parent / "auq-pending.json")
    if text and not image_file_id and auq_pend is not None:
        try:
            (inbox.parent / "auq-answer.json").write_text(json.dumps({
                "text": text, "req": auq_pend.get("req"),
                "qidx": auq_pend.get("qidx"), "ts": now_iso()}))
            react_eyes(chat_id, message_id)
            record_msg_thread(message_id, tkey)
            log("routed AUQ typed-reply -> topic {} ({})".format(tkey, reg.get("cwd")))
            return
        except OSError as e:
            log("ERROR auq typed-reply write: {}; falling back to inbox".format(e))

    # A permission round-trip in progress for this topic? A typed reply is the
    # DECISION (not a task): route it to perm-answer.json the hook polls. The
    # owner's free-text rides the trusted inbox; the bare verb rides the answer.
    pend = live_pending(inbox.parent / "perm-pending.json")
    if text and not image_file_id and pend is not None:
        session_dir = inbox.parent
        preq = pend.get("req")
        armed = pend.get("armed") or None
        if armed and armed.get("decision"):
            # Second step of an ✍️ button: this whole line is the note/redirect.
            inject_inbox_note(reg, text, from_id, username)
            write_perm_answer(session_dir, armed["decision"], note=text, req=preq)
            react_eyes(chat_id, message_id)
            record_msg_thread(message_id, tkey)
            # Nudge a drain so the session reads the note right after the tool
            # resolves (else it waits on the backstop). Best-effort, like a message.
            wake_session(reg)
            log("perm armed-note ({}) -> topic {} ({})".format(
                armed["decision"], tkey, reg.get("cwd")))
            return
        # Bare typed reply: first token is the verb, the rest (if any) is the note.
        bits = text.split(maxsplit=1)
        head = bits[0].strip().lower()
        rest = bits[1].strip() if len(bits) > 1 else ""
        if head in PERM_ALWAYS and pend.get("event") == "PermissionRequest":
            # Another hook or Claude Code's own check asked; a bridge rule can't
            # override it, so there's nothing to "always" allow. The hook would
            # treat it as allow-once; ask instead so the owner knows.
            send_message(chat_id,
                         "🤔 \"Always\" isn't available for this one: another hook or "
                         "Claude Code's own check asked, and a bridge rule can't override "
                         "it. Reply y or n.",
                         thread_id=thread_id, reply_to=message_id)
            return
        if head in PERM_ALWAYS:
            write_perm_answer(session_dir, "always", req=preq)
            react_eyes(chat_id, message_id)
            record_msg_thread(message_id, tkey)
            return
        if head in PERM_APPROVE or head in PERM_DENY:
            decision = "allow" if head in PERM_APPROVE else "deny"
            if rest:
                inject_inbox_note(reg, rest, from_id, username)
            write_perm_answer(session_dir, decision, note=rest or None, req=preq)
            react_eyes(chat_id, message_id)
            record_msg_thread(message_id, tkey)
            if rest:
                wake_session(reg)   # surface the note promptly (see armed branch)
            log("perm typed {} -> topic {} ({})".format(decision, tkey, reg.get("cwd")))
            return
        # Unreadable as a decision: re-prompt, keep waiting (pending stays set).
        send_message(chat_id,
                     "🤔 Reply y / n (optionally \"y also do X\" or \"n do this instead\"), "
                     "or tap a button above.",
                     thread_id=thread_id, reply_to=message_id)
        return

    image_path = None
    if image_file_id:
        image_path = download_file(image_file_id, inbox.parent / "images", str(message_id))

    record = {
        "ts": now_iso(),
        "message_id": message_id,
        "from": from_id,
        "username": username,
        "text": text or caption,   # caption rides with an image
    }
    if image_path:
        record["image_path"] = image_path
    with inbox.open("a") as fh:
        fh.write(json.dumps(record) + "\n")
    react_eyes(chat_id, message_id)
    # Remember this message_id's topic so a later reaction on it can be routed.
    record_msg_thread(message_id, tkey)
    log("routed msg {} -> topic {} ({}{})".format(
        message_id, tkey, reg.get("cwd"), " +image" if image_path else ""))
    # Best-effort: nudge a backed-off session to poll now. Delivery is already
    # done above, so this can only ever help, never drop or delay the message.
    wake_session(reg)


def handle_reaction(mr, state):
    """A message_reaction update: the owner added/removed an emoji reaction.

    Telegram doesn't include the topic in the update, so map the reacted
    message_id back to its topic via the msg index, then drop an informational
    `reaction` record into that session's inbox. A reaction is never a
    task/instruction — the session reads it as a signal only.
    """
    chat = mr.get("chat", {}) or {}
    frm = mr.get("user", {}) or {}
    chat_id = chat.get("id")
    from_id = frm.get("id")
    message_id = mr.get("message_id")

    # Owner + chat lock, same as handle_message. Per-user reactions carry `user`;
    # anonymous ones come as message_reaction_count (we don't subscribe) so a
    # missing user means we can't attribute it -> drop. The bot's own 👀
    # auto-reaction is attributed to the bot (not the owner) and is dropped here.
    if from_id is None or chat_id is None:
        return
    if state.get("allowed_user_id") is not None and from_id != state["allowed_user_id"]:
        return
    if state.get("chat_id") is not None and chat_id != state["chat_id"]:
        return

    added = _emoji_set(mr.get("new_reaction")) - _emoji_set(mr.get("old_reaction"))
    removed = _emoji_set(mr.get("old_reaction")) - _emoji_set(mr.get("new_reaction"))
    if not added and not removed:
        return

    tkey = lookup_msg_thread(message_id)
    if tkey is None:
        log("reaction on msg {} but no topic mapping; dropping".format(message_id))
        return
    reg = load_registry(tkey)
    if reg is None or not reg.get("inbox_path"):
        log("reaction on msg {} -> topic {} has no attached session".format(message_id, tkey))
        return

    inbox = Path(reg["inbox_path"])
    inbox.parent.mkdir(parents=True, exist_ok=True)
    with inbox.open("a") as fh:
        for emoji in sorted(added):
            fh.write(json.dumps({"ts": now_iso(), "type": "reaction",
                                 "message_id": message_id, "emoji": emoji,
                                 "action": "added", "from": from_id}) + "\n")
        for emoji in sorted(removed):
            fh.write(json.dumps({"ts": now_iso(), "type": "reaction",
                                 "message_id": message_id, "emoji": emoji,
                                 "action": "removed", "from": from_id}) + "\n")
    log("routed reaction (added={} removed={}) on msg {} -> topic {}".format(
        sorted(added), sorted(removed), message_id, tkey))
    # Surface it promptly: nudge the session to drain. Best-effort, like messages.
    wake_session(reg)


def handle_callback(cq, state):
    """An inline button was tapped. Several callback_data namespaces converge here:

      perm:<kind>:<thread>         permission decision the in-session hook polls via
                                   perm-answer.json. kind: y=approve, n=deny,
                                   a=always-allow, ym=approve+note, nm=deny+redirect
                                   (the two +note kinds ARM perm-pending so the next
                                   typed line becomes the note/redirect).
      auq:<thread>:<qidx>:<oidx>   single-select AUQ choice -> auq-answer.json the
                                   MCP server polls.
      auqm:<thread>:<qidx>:<oidx>  multi-select toggle -> flip the option in
                                   auq-pending.json and re-render the keyboard in
                                   place (no answer written yet).
      auqd:<thread>:<qidx>         multi-select Done -> write the selected list to
                                   auq-answer.json.

    Each may end in :<req>, the id of the request the keyboard was posted for. A
    tap on a request that is no longer pending (answered, timed out, cancelled, or
    replaced by a newer one) gets a "no longer pending" toast and its buttons
    removed; nothing is written.
    """
    cq_id = cq.get("id")
    frm = cq.get("from", {}) or {}
    from_id = frm.get("id")
    data = cq.get("data", "") or ""
    message = cq.get("message", {}) or {}
    chat = message.get("chat", {}) or {}
    chat_id = chat.get("id")
    message_id = message.get("message_id")

    # Owner lock: only the bootstrapped owner may tap.
    if state.get("allowed_user_id") is None or from_id != state.get("allowed_user_id"):
        answer_callback(cq_id, "Not authorized")
        return

    parts = data.split(":")
    kind = parts[0] if parts else ""

    def resolve(tkey):
        reg = load_registry(tkey)
        if reg is None or not reg.get("inbox_path"):
            return None, None
        return reg, Path(reg["inbox_path"]).parent

    def expired():
        answer_callback(cq_id, "This request is no longer pending")
        clear_buttons(chat_id, message_id)

    def int_or_none(v):
        try:
            return int(v)
        except ValueError:
            return None

    # --- permission decision -> perm-answer.json the in-session hook polls ---
    if kind == "perm" and len(parts) in (3, 4):
        pkind, tkey = parts[1], parts[2]
        req = parts[3] if len(parts) == 4 else None
        reg, session_dir = resolve(tkey)
        if reg is None:
            answer_callback(cq_id, "Session is gone")
            clear_buttons(chat_id, message_id)
            return
        pending_file = session_dir / "perm-pending.json"
        pend = live_pending(pending_file)
        current = tap_is_current(pend, req)
        # A parallel request may own perm-pending.json while this one still waits.
        waiting = req is not None and live_pending(
            session_dir / "perm-wait-{}.json".format(req)) is not None
        if not current and not waiting:
            expired()
            log("callback perm:{} for a request no longer pending -> topic {}".format(
                pkind, tkey))
            return
        if current:
            req = pend.get("req") or req
        if pkind in ("ym", "nm") and not current:
            # The note would be read against the other request's pending record.
            answer_callback(cq_id, "Answer the newer request first, or tap Approve / Deny")
            return
        if pkind in ("ym", "nm"):
            # Arm: the NEXT typed message becomes the note/redirect; don't decide yet.
            decision = "allow" if pkind == "ym" else "deny"
            pend["armed"] = {"decision": decision}
            try:
                pending_file.write_text(json.dumps(pend))
            except OSError as e:
                log("ERROR perm arm write: {}".format(e))
                answer_callback(cq_id, "Error")
                return
            answer_callback(cq_id, "Send your note as the next message")
            send_message(chat_id,
                         "✍️ Approve + note: send your note as the next message — "
                         "it runs, then the session reads your note."
                         if decision == "allow" else
                         "✍️ Deny + redirect: send what to do instead as the next message.",
                         thread_id=reg.get("thread_id"))
            clear_buttons(chat_id, message_id)
            log("callback perm:{} (arm) -> topic {} ({})".format(pkind, tkey, reg.get("cwd")))
            return
        decision = {"y": "allow", "a": "always", "n": "deny"}.get(pkind)
        if decision is None:
            answer_callback(cq_id)
            return
        if not write_perm_answer(session_dir, decision, req=req, per_request=True):
            answer_callback(cq_id, "Error")
            return
        answer_callback(cq_id, {"allow": "Approved ✅", "always": "Always allowed ✅",
                                "deny": "Denied ⛔"}[decision])
        clear_buttons(chat_id, message_id)
        log("callback perm:{} -> topic {} ({})".format(pkind, tkey, reg.get("cwd")))
        return

    # --- single-select AUQ tap -> answer file ---
    if kind == "auq" and len(parts) in (4, 5):
        tkey, qidx_s, oidx_s = parts[1], parts[2], parts[3]
        req = parts[4] if len(parts) == 5 else None
        try:
            oidx = int(oidx_s)
        except ValueError:
            answer_callback(cq_id)
            return
        reg, session_dir = resolve(tkey)
        if reg is None:
            answer_callback(cq_id, "Session is gone")
            clear_buttons(chat_id, message_id)
            return
        qidx = int_or_none(qidx_s)
        pend = live_pending(session_dir / "auq-pending.json")
        if not tap_is_current(pend, req, qidx):
            expired()
            log("callback auq for a question no longer pending -> topic {}".format(tkey))
            return
        try:
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "auq-answer.json").write_text(json.dumps({
                "oidx": oidx, "qidx": qidx, "req": pend.get("req") or req,
                "ts": now_iso()}))
        except OSError as e:
            log("ERROR callback write: {}".format(e))
            answer_callback(cq_id, "Error")
            return
        answer_callback(cq_id, "Selected option {}".format(oidx + 1))
        clear_buttons(chat_id, message_id)
        log("callback opt{} (auq) -> topic {} ({})".format(oidx, tkey, reg.get("cwd")))
        return

    # --- multi-select toggle -> flip in pending, re-render keyboard ---
    if kind == "auqm" and len(parts) in (4, 5):
        tkey, qidx_s, oidx_s = parts[1], parts[2], parts[3]
        req = parts[4] if len(parts) == 5 else None
        try:
            oidx = int(oidx_s)
        except ValueError:
            answer_callback(cq_id)
            return
        reg, session_dir = resolve(tkey)
        if reg is None:
            answer_callback(cq_id, "Session is gone")
            clear_buttons(chat_id, message_id)
            return
        pending_file = session_dir / "auq-pending.json"
        pending = live_pending(pending_file)
        if not tap_is_current(pending, req, int_or_none(qidx_s)):
            expired()
            return
        opts = pending.get("options") or []
        selected = [s for s in (pending.get("selected") or []) if isinstance(s, int)]
        name = opts[oidx] if 0 <= oidx < len(opts) else "option {}".format(oidx + 1)
        if oidx in selected:
            selected = [s for s in selected if s != oidx]
            toast = "✗ {}".format(name)
        else:
            selected.append(oidx)
            toast = "✓ {}".format(name)
        pending["selected"] = selected
        try:
            pending_file.write_text(json.dumps(pending))
        except OSError:
            pass
        set_buttons(chat_id, message_id, auq_multi_markup(tkey, pending))
        answer_callback(cq_id, toast)
        return

    # --- multi-select Done -> write the selected list ---
    if kind == "auqd" and len(parts) in (3, 4):
        tkey, qidx_s = parts[1], parts[2]
        req = parts[3] if len(parts) == 4 else None
        reg, session_dir = resolve(tkey)
        if reg is None:
            answer_callback(cq_id, "Session is gone")
            clear_buttons(chat_id, message_id)
            return
        pending = live_pending(session_dir / "auq-pending.json")
        if not tap_is_current(pending, req, int_or_none(qidx_s)):
            expired()
            return
        selected = [s for s in (pending.get("selected") or []) if isinstance(s, int)]
        try:
            (session_dir / "auq-answer.json").write_text(json.dumps({
                "selected": selected, "qidx": pending.get("qidx"),
                "req": pending.get("req") or req, "ts": now_iso()}))
        except OSError as e:
            log("ERROR callback write: {}".format(e))
            answer_callback(cq_id, "Error")
            return
        answer_callback(cq_id, "Recorded {} pick(s)".format(len(selected)))
        clear_buttons(chat_id, message_id)
        log("callback done (auqd {} sel) -> topic {} ({})".format(
            len(selected), tkey, reg.get("cwd")))
        return

    answer_callback(cq_id)


# --- main loop -------------------------------------------------------------

def _term(_signum, _frame):
    global _running
    _running = False
    log("received SIGTERM/SIGINT, shutting down")


def main():
    if not TOKEN:
        log("FATAL: TELEGRAM_BRIDGE_BOT_TOKEN not set")
        sys.exit(1)

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    socket.setdefaulttimeout(SOCKET_TIMEOUT)
    start_caffeinate()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    REGISTRY_DIR.mkdir(parents=True, exist_ok=True)
    STICKY_DIR.mkdir(parents=True, exist_ok=True)
    INBOX_ROOT.mkdir(parents=True, exist_ok=True)

    # Reap registry entries whose claude_pid died (reboot/crash) so a dead bridge
    # session never gates a fresh session that happens to share its cwd.
    prune_orphaned_registry()

    state = load_state()
    log("telegram-router up. state_dir={} owner=@{} chat_id={} offset={}".format(
        STATE_DIR, state.get("allowed_username"), state.get("chat_id"), state.get("offset")))

    # Refresh the tappable "/" command menu on every startup (idempotent).
    register_commands(state.get("chat_id"))

    # Smart-router context thread: computes each attached session's context gauge
    # and drives compaction, OFF the getUpdates path. daemon=True so it dies with
    # the process; the main loop owns shutdown via _running.
    threading.Thread(target=context_loop, name="context", daemon=True).start()

    net_failures = 0
    while _running:
        try:
            resp = api_call("getUpdates", {
                "offset": state["offset"],
                "timeout": LONG_POLL_SECONDS,
                "allowed_updates": json.dumps(
                    ["message", "callback_query", "message_reaction"]),
            })
            net_failures = 0
        except (urllib.error.URLError, OSError, ValueError) as e:
            net_failures += 1
            log("getUpdates failed (#{}) : {}".format(net_failures, e))
            if net_failures >= MAX_NET_FAILURES:
                log("{} consecutive failures; exiting for a clean launchd restart"
                    .format(net_failures))
                sys.exit(1)
            time.sleep(min(30, 2 * net_failures))
            continue

        if not resp.get("ok"):
            log("getUpdates not ok: {}".format(resp))
            time.sleep(5)
            continue

        updates = resp.get("result", [])
        # OQ1 diagnostic: dump raw update JSON when debug_raw_updates is set. Read
        # live (only when a batch arrives, so empty long-polls cost nothing) so the
        # flag can be flipped in compaction.json without restarting the router.
        if updates and load_compaction_cfg().get("debug_raw_updates"):
            for _u in updates:
                log("RAW UPDATE: " + json.dumps(_u))
        for upd in updates:
            state["offset"] = upd["update_id"] + 1
            msg = upd.get("message")
            cq = upd.get("callback_query")
            mr = upd.get("message_reaction")
            try:
                if msg:
                    handle_message(msg, state)
                elif cq:
                    handle_callback(cq, state)
                elif mr:
                    handle_reaction(mr, state)
            except Exception as e:  # never let one bad update kill the daemon
                log("ERROR handling update {}: {}".format(upd.get("update_id"), e))
        if updates:
            save_state(state)

        # Refresh per-topic status stickies once per loop (≈ every long-poll
        # window). Never let a sticky error break the router's update pump.
        try:
            update_stickies(state)
        except Exception as e:
            log("ERROR update_stickies: {}".format(e))

    log("telegram-router stopped")


if __name__ == "__main__":
    import bridge_tls
    bridge_tls.use_os_trust_store()
    main()
