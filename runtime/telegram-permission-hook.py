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
# telegram-permission-hook: Tier-2 permission routing for BRIDGE sessions -- ANY
# session attached to a Telegram topic, a /new spawn or a /telegram-attached
# session alike. The gate is bridge-MEMBERSHIP, not launch path: the experience is
# identical however the session started. A PreToolUse hook that asks the owner for
# approval over Telegram instead of the local terminal prompt.
#
# WHY THIS WORKS NOW (and didn't before): spawns used to launch with
# --dangerously-skip-permissions, under which this hook's decisions never fired,
# so "auto-allow" was the de-facto behavior by accident. Spawns now launch with
# --permission-mode dontAsk, under which:
#   - a tool the hook ABSTAINS on is decided by the engine: an allow-listed tool
#     (Read/Grep, safe Bash via Bash(*), allow-listed MCP) runs; anything else is
#     auto-DENIED (never a hanging prompt).
#   - a tool the hook returns "allow" on runs (verified: allow suppresses the
#     prompt in CC >= 2.1.178).
#   - a tool the hook returns "deny" on is blocked -- and a hook deny overrides
#     even a broad allow rule like Bash(*) (verified), which is how we gate risky
#     Bash even though the owner allow-lists Bash globally.
#
# SAFETY: this hook runs on EVERY PreToolUse in EVERY Claude session. It acts ONLY
# in a BRIDGE session -- one attached to a Telegram topic (detected via the topic
# registry, keyed by cwd). For any non-bridge session, and for any tool we don't
# gate, it abstains INSTANTLY (no output, exit 0) so normal sessions are completely
# unaffected. Any error also abstains. The gate is bridge-MEMBERSHIP, not how the
# session was started: a /new spawn and a /telegram-attached session gate
# identically -- the experience must not depend on the launch path.
#
# spawned_mode (read live from ~/.telegram-bridge/permissions.json, no restart):
#   "risk-tiered" (default) -- gate the dangerous set, ask the owner over Telegram,
#                              auto-allow everything else (the floor).
#   "ask"                   -- gate the SAME set, same round-trip (kept as an alias
#                              of risk-tiered for now; reserved for a future
#                              "ask about more").
#   "auto-allow"            -- never bother the owner: gated tools auto-run,
#                              AskUserQuestion-style MCP is denied so the model
#                              decides itself. (The old fully-autonomous posture.)
#   "defer"                 -- abstain on everything except the bridge's own
#                              AskUserQuestion, so Claude Code's permission mode
#                              decides; when it decides to ask, an attended session
#                              still gets that dialog on the phone (PermissionRequest). An explicit allow would skip auto mode's
#                              classifier. /new spawns (dontAsk) behave as
#                              risk-tiered; attended sessions and workers defer.
#
# Gated set (the "dangerous" tier):
#   - Write, Edit, NotebookEdit                 (file mutations; never allow-listed)
#   - Bash matching a RISKY pattern             (rm -rf, kubectl delete, force-push,
#                                                drop table, ...); safe Bash abstains
#                                                so the Bash(*) floor runs it
#   - any mcp__* tool NOT covered by the user's settings allowlist
# Allowlisted MCP and the bridge's own AskUserQuestion get an explicit allow (see
# mcp_allow_reason). Everything else abstains (the floor). WebFetch is intentionally NOT gated here:
# allow-listed domains run via the engine, others are auto-denied by dontAsk.
#
# RICH ANSWERS over a dedicated side channel (NOT the task inbox), mirroring the
# AUQ MCP's pending/answer files:
#   session_dir/perm-pending.json  : written here when we start waiting; tells the
#                                    router to intercept a typed reply as the
#                                    decision, and holds the "armed" sub-state for
#                                    the two +note buttons.
#   session_dir/perm-answer.json   : written by the router (button tap or typed
#                                    reply); we poll it here.
# The owner's free-text note/redirect is delivered to the MODEL via the trusted
# INBOX (the router injects it) -- NOT via this hook's additionalContext, because a
# spawned model (correctly) treats hook-injected text as untrusted. We add only a
# short additionalContext POINTER ("owner left you a message -- read your inbox").
#
# "Always allow" persists a NARROW native allow-rule (never a wildcard) into a
# bridge-scoped settings-shaped file (~/.telegram-bridge/spawned-allow.json). It is
# auditable and editable as plain JSON. This hook READS it live and enforces it
# itself (auto-allowing matching calls) -- we deliberately do NOT load it via
# `claude --settings`, because that flag REPLACES the user's settings and drops the
# PreToolUse hooks (disabling this very gate). So enforcement is hook-side.
#
# Stdlib only, plus truststore (via bridge_tls) for HTTPS. Runs under uv.

import fnmatch
import hashlib
import json
import os
import secrets
import shlex
import signal
import sys
import time
import urllib.request
from pathlib import Path

import bridge_resolve  # shared pane-keyed resolver (pane option -> spawn env)

GATED_FILE_TOOLS = {"Write", "Edit", "NotebookEdit"}
# Unattended sessions (a /new spawn, a worker) wait this long, then deny. Attended
# sessions wait without a deadline up to a backstop, then hand the call to Claude
# Code's own prompt (bridge_resolve.wait_timeout; README "Wait policy"). Either wait is clamped this
# far under the hook's own `timeout` in settings.json, so the hook decides before
# Claude Code gives up on it.
UNATTENDED_WAIT_DEFAULT_S = 1700
UNATTENDED_MARGIN_S = 100
ATTENDED_MARGIN_S = 300
HOOK_TIMEOUT_DEFAULT_S = 600        # Claude Code's default for a command hook
POLL_INTERVAL_S = 2
# Consecutive polls that must see the session gone before the hook gives up.
GONE_CHECKS = 2

STATE_DIR = Path(os.environ.get(
    "TELEGRAM_BRIDGE_STATE_DIR",
    Path.home() / ".local" / "state" / "telegram-bridge"))
REGISTRY_DIR = STATE_DIR / "registry"
STATE_FILE = STATE_DIR / "state.json"

BRIDGE_CONF_DIR = Path(os.environ.get(
    "TELEGRAM_BRIDGE_CONF_DIR", Path.home() / ".telegram-bridge"))
PERMISSIONS_FILE = BRIDGE_CONF_DIR / "permissions.json"
# Bridge-scoped file holding persisted "always allow" rules in permissions.allow.
# It is settings-SHAPED (so it stays readable/auditable and could be hand-edited),
# but this hook reads it LIVE and enforces it itself. It is NOT passed to
# `claude --settings` (that flag replaces user settings and drops the hooks).
PERSISTED_ALLOW_FILE = Path(os.environ.get(
    "TELEGRAM_BRIDGE_SPAWN_SETTINGS", BRIDGE_CONF_DIR / "spawned-allow.json"))

# Bash commands we route to the owner. Safe Bash (anything not matching) abstains
# so the user's Bash(*) allow runs it unattended. Matched against the FIRST
# pipeline/&&/;-separated segment's program+subcommand, lower-cased. Deliberately
# conservative: catch the genuinely destructive/irreversible, not everyday work.
RISKY_BASH_SUBSTRINGS = (
    "rm -rf", "rm -fr", "rm -r", "rmdir",
    "git push --force", "git push -f", "git push --force-with-lease",
    "git reset --hard", "git clean -",
    "kubectl delete", "kubectl drain", "kubectl cordon", "kubectl apply",
    "kubectl replace", "kubectl patch", "kubectl scale",
    "helm uninstall", "helm delete", "helm upgrade",
    "terraform apply", "terraform destroy",
    "drop table", "drop database", "truncate ",
    "mkfs", "dd if=", "shutdown", "reboot", "killall",
    "chmod -r", "chown -r",
    "> /dev/", ":(){", "curl ", "wget ",  # exfil/pull-and-run surface
)

APPROVE = {"y", "yes", "ok", "okay", "approve", "approved", "allow", "go", "yep", "sure"}
DENY = {"n", "no", "deny", "denied", "reject", "stop", "nope"}

PRE_TOOL_USE = "PreToolUse"
PERMISSION_REQUEST = "PermissionRequest"
# PermissionRequest fires when Claude Code is about to show its own dialog: another
# hook's "ask", or (outside dontAsk) Claude Code's own checks. These two need
# updatedInput on allow, and aren't approvals the owner expects on the phone.
PERMISSION_REQUEST_SKIP = {"ExitPlanMode", "AskUserQuestion"}
# Markers keyed on the exact call, linking the two events: "fallback" (the bridge's
# own PreToolUse handed the call to Claude Code's dialog, so don't re-ask) and
# "approved" (the owner just approved it, so a second hook's ask doesn't re-prompt).
FALLBACK_MARKER_TTL_S = 60
APPROVED_MARKER_TTL_S = 10

# Per-invocation context for output rendering and markers, set once in main().
_CALL = {"event": PRE_TOOL_USE, "session_dir": None, "key": None, "decided": False}


def call_key(tool_name, tool_input):
    canon = json.dumps(tool_input, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256("{}\0{}".format(tool_name, canon).encode()).hexdigest()[:16]


def write_marker(kind):
    sess, key = _CALL["session_dir"], _CALL["key"]
    if sess is None or key is None:
        return
    try:
        (sess / "perm-{}-{}".format(kind, key)).write_text(str(time.time()))
    except OSError:
        pass


def take_marker(session_dir, kind, key, ttl_s):
    """Consume the marker for this call; True if it existed and was fresh. The
    rename makes the take atomic, so one marker is honored once."""
    src = session_dir / "perm-{}-{}".format(kind, key)
    taken = session_dir / "perm-{}-{}.{}".format(kind, key, os.getpid())
    try:
        src.rename(taken)
    except OSError:
        return False
    try:
        return (time.time() - taken.stat().st_mtime) <= ttl_s
    except OSError:
        return False
    finally:
        try:
            taken.unlink()
        except OSError:
            pass


def abstain():
    """Emit nothing, exit 0. The engine's normal flow (allow rules / dontAsk) decides."""
    sys.exit(0)


def render(event, decision, reason, additional_context=None):
    """The hook's stdout for this event, or None for no output. PreToolUse takes
    allow/deny/ask. PermissionRequest has no "ask": no output leaves Claude Code's
    dialog up, and a deny carries any inbox pointer in its message."""
    if event == PERMISSION_REQUEST:
        if decision == "allow":
            return {"hookSpecificOutput": {"hookEventName": PERMISSION_REQUEST,
                                           "decision": {"behavior": "allow"}}}
        if decision == "deny":
            message = reason if not additional_context else "{} {}".format(reason, additional_context)
            return {"hookSpecificOutput": {"hookEventName": PERMISSION_REQUEST,
                                           "decision": {"behavior": "deny", "message": message,
                                                        "interrupt": False}}}
        return None
    out = {
        "hookSpecificOutput": {
            "hookEventName": PRE_TOOL_USE,
            "permissionDecision": decision,            # "allow" | "deny" | "ask"
            "permissionDecisionReason": reason,
        }
    }
    if additional_context:
        out["hookSpecificOutput"]["additionalContext"] = additional_context
    return out


def decide(decision, reason, additional_context=None):
    event = _CALL["event"]
    if _CALL.get("decided"):
        sys.exit(0)                             # a signal during cleanup: answer once
    _CALL["decided"] = True
    if event == PRE_TOOL_USE and decision == "ask":
        write_marker("fallback")
    out = render(event, decision, reason, additional_context)
    if out is not None:
        print(json.dumps(out))
    sys.exit(0)


def fail_safe(reason):
    """An error before the hook knows the call is one it gates (this also runs in
    non-bridge sessions). Abstain in an attended session; deny in a /new spawn or
    worker, which has no one at the prompt to fall back to."""
    if bridge_resolve.unattended():
        decide("deny", reason)
    abstain()


def unanswered(reason):
    """A gated call the owner didn't answer: the wait ended, the request couldn't
    be posted, the session went away, or the hook failed. Deny in a /new spawn or
    worker. In an attended session return "ask", which shows Claude Code's own
    prompt even when an allow rule such as Bash(*) matches; abstaining would let
    that rule run the call unapproved."""
    if bridge_resolve.unattended():
        decide("deny", reason)
    decide("ask", "Telegram bridge: {}; approve here instead.".format(reason))


def spawned_mode():
    try:
        return str(json.loads(PERMISSIONS_FILE.read_text())
                   .get("spawned_mode", "risk-tiered")).strip().lower()
    except Exception:
        return "risk-tiered"


# Claude Code merges allow rules from these in increasing precedence; for the
# spawned-session gate we only need the union of mcp__* patterns. Project-level
# .claude/settings*.json are intentionally NOT read: a spawned session must not
# let a checked-in repo allowlist silently widen what runs unattended.
SETTINGS_FILES = (
    Path.home() / ".claude" / "settings.json",
    Path.home() / ".claude" / "settings.local.json",
)


def send(token, chat_id, thread_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if thread_id not in (None, "general", ""):
        payload["message_thread_id"] = int(thread_id)
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    req = urllib.request.Request(
        "https://api.telegram.org/bot{}/sendMessage".format(token),
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = json.load(r)
        # The message id (truthy), so the request can be edited once it resolves.
        return (body.get("result") or {}).get("message_id") or True
    except Exception:
        return False  # a failed send must not crash the hook


def edit(token, chat_id, message_id, text):
    """Best-effort: replace a sent message's text and drop its buttons."""
    if not isinstance(message_id, int) or isinstance(message_id, bool):
        return
    req = urllib.request.Request(
        "https://api.telegram.org/bot{}/editMessageText".format(token),
        data=json.dumps({"chat_id": chat_id, "message_id": message_id, "text": text,
                         "disable_web_page_preview": True}).encode(),
        headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=20).read()
    except Exception:
        pass


def mcp_allow_patterns():
    """Union of `mcp__*` entries from the user's settings allow lists.

    Best-effort: a missing or malformed settings file contributes nothing. We
    deliberately read only the user-level files so a repo's checked-in allowlist
    can't widen an unattended session.
    """
    patterns = []
    for sf in SETTINGS_FILES:
        try:
            allow = json.loads(sf.read_text()).get("permissions", {}).get("allow", [])
        except Exception:
            continue
        for rule in allow:
            if isinstance(rule, str) and rule.startswith("mcp__"):
                patterns.append(rule)
    return patterns


def mcp_allowlisted(tool_name, patterns):
    """True if an allowlisted mcp pattern covers tool_name (exact or fnmatch '*')."""
    for p in patterns:
        if tool_name == p or fnmatch.fnmatch(tool_name, p):
            return True
    return False


BRIDGE_AUQ_TOOL = "mcp__telegram__AskUserQuestion"


def mcp_allow_reason(tool_name, patterns):
    """Reason to explicitly allow an ungated MCP call, or None.

    Abstaining isn't enough: ~/.claude/settings.local.json is one of
    SETTINGS_FILES, but Claude Code only reads it as a project file when cwd is
    $HOME, so under dontAsk an MCP allowed only there is denied everywhere else.
    The bridge's own AskUserQuestion is the phone channel, so it's always allowed.
    """
    if tool_name == BRIDGE_AUQ_TOOL:
        return "Bridge session: the bridge's own AskUserQuestion (answered on the phone)."
    if tool_name.startswith("mcp__") and mcp_allowlisted(tool_name, patterns):
        return "Bridge session: MCP tool is on the owner's user-level allowlist."
    return None


# --- persisted "always allow" rules (the bridge's own, auditable floor) -------

def read_persisted_rules():
    """The permissions.allow list from the bridge-scoped settings file. These are
    NARROW rules this hook wrote on a prior 'always allow'. Read live so a rule
    taught earlier in THIS session suppresses re-asking immediately (the engine
    also enforces them from --settings, but only as of the spawn's launch)."""
    try:
        data = json.loads(PERSISTED_ALLOW_FILE.read_text())
        rules = data.get("permissions", {}).get("allow", [])
        return [r for r in rules if isinstance(r, str)]
    except Exception:
        return []


def _bash_skeleton(command):
    """A conservative command skeleton for matching/persisting: program plus one
    subcommand for the common multi-verb CLIs, else just the program. Returns ""
    when we can't parse a sane skeleton (caller then refuses to persist)."""
    try:
        toks = shlex.split(command)
    except ValueError:
        toks = command.split()
    toks = [t for t in toks if t and not t.startswith("-")]
    if not toks:
        return ""
    prog = os.path.basename(toks[0])
    # A real program name starts with a letter. Reject numeric/junk first tokens
    # (e.g. a stray "1680") so a mis-parsed command never persists a bogus
    # "always allow" rule -- the caller degrades to allow-once instead.
    if not prog[:1].isalpha():
        return ""
    multi = {"git", "kubectl", "helm", "docker", "uv", "npm", "pnpm", "yarn",
             "cargo", "go", "terraform", "gh", "brew", "systemctl", "make"}
    if prog in multi and len(toks) > 1 and toks[1][:1].isalpha():
        return "{} {}".format(prog, toks[1])
    return prog


def signature_rule(tool, tool_input):
    """The narrow native allow-rule string an 'always allow' would persist, or
    None if we can't form one narrow enough (then 'always allow' degrades to
    allow-once). NEVER returns a wildcard like Bash(*) or a bare tool name."""
    if tool in GATED_FILE_TOOLS:
        fp = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        return "{}({})".format(tool, fp) if fp else None
    if tool == "Bash":
        skel = _bash_skeleton(str(tool_input.get("command", "")))
        return "Bash({}:*)".format(skel) if skel else None
    if tool.startswith("mcp__"):
        return tool        # exact MCP tool name; never a server wildcard
    return None


def matches_persisted(tool, tool_input, rules):
    """True if this exact call is covered by a persisted narrow rule we wrote.
    We only need to match OUR rule forms (Write(path)/Edit(path)/NotebookEdit(path),
    Bash(skel:*), exact mcp__...). Anything else in the list we ignore here (the
    engine still enforces it)."""
    rule = signature_rule(tool, tool_input)
    if rule and rule in rules:
        return True
    # Bash needs prefix matching for the trailing :* form.
    if tool == "Bash":
        skel = _bash_skeleton(str(tool_input.get("command", "")))
        if skel and "Bash({}:*)".format(skel) in rules:
            return True
    return False


def persist_always_allow(tool, tool_input):
    """Append the narrow signature rule to the bridge-scoped settings file
    (creating it as a valid CC settings doc). Idempotent; returns the rule string
    persisted, or None if it couldn't form a narrow rule."""
    rule = signature_rule(tool, tool_input)
    if not rule:
        return None
    try:
        try:
            data = json.loads(PERSISTED_ALLOW_FILE.read_text())
        except Exception:
            data = {}
        perms = data.setdefault("permissions", {})
        allow = perms.setdefault("allow", [])
        if rule not in allow:
            allow.append(rule)
        PERSISTED_ALLOW_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PERSISTED_ALLOW_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(PERSISTED_ALLOW_FILE)
        return rule
    except OSError:
        return None


# --- risk classification ------------------------------------------------------

def is_risky_bash(command):
    c = " ".join(str(command).lower().split())
    return any(sub in c for sub in RISKY_BASH_SUBSTRINGS)


def is_gated(tool_name, tool_input):
    """Should this call be routed to the owner (in risk-tiered/ask mode)?"""
    if tool_name in GATED_FILE_TOOLS:
        return True
    if tool_name == "Bash":
        return is_risky_bash(tool_input.get("command", ""))
    if tool_name.startswith("mcp__"):
        return not mcp_allowlisted(tool_name, mcp_allow_patterns())
    return False


def _clip(text, limit=500):
    text = str(text)
    if len(text) <= limit:
        return text
    head = text[: limit - 120]
    tail = text[-100:]
    return "{}\n... [{} chars omitted] ...\n{}".format(head, len(text) - limit + 20, tail)


def summarize(tool_name, tool_input):
    fp = tool_input.get("file_path") or tool_input.get("notebook_path") or "?"
    if tool_name == "Write":
        content = str(tool_input.get("content", ""))
        return "Write {} ({} bytes):\n\n{}".format(fp, len(content), _clip(content))
    if tool_name == "Edit":
        old = str(tool_input.get("old_string", ""))
        new = str(tool_input.get("new_string", ""))
        return "Edit {}:\n\n- OLD:\n{}\n\n+ NEW:\n{}".format(fp, _clip(old), _clip(new))
    if tool_name == "NotebookEdit":
        src = str(tool_input.get("new_source", ""))
        return "NotebookEdit {} (cell {}):\n\n{}".format(
            fp, tool_input.get("cell_id", "?"), _clip(src))
    if tool_name == "Bash":
        return "Bash:\n  {}".format(_clip(tool_input.get("command", "?"), 400))
    if tool_name.startswith("mcp__"):
        try:
            args = json.dumps(tool_input, ensure_ascii=False, sort_keys=True)
        except Exception:
            args = str(tool_input)
        return "MCP {}\nargs: {}".format(tool_name, _clip(args, 400))
    if fp != "?":
        return "{} {}".format(tool_name, fp)
    # Any other tool (WebFetch, Agent, Skill, ...): show its input, never just a name.
    try:
        args = json.dumps(tool_input, ensure_ascii=False, sort_keys=True)
    except Exception:
        args = str(tool_input)
    return "{}\nargs: {}".format(tool_name, _clip(args, 400))


def perm_keyboard(thread_id, req, always=True):
    """Decision keyboard. callback_data is perm:<kind>:<thread>:<req>: y=approve,
    n=deny, a=always-allow, ym=approve+note (arm), nm=deny+redirect (arm). The
    router translates a tap into perm-answer.json (or arms perm-pending for the two
    +note kinds), and refuses a tap whose req is no longer the pending one.
    always=False drops "Always allow": a persisted bridge rule can't override the
    other hook or check behind a PermissionRequest, so the button would lie."""
    def cb(kind):
        return "perm:{}:{}:{}".format(kind, thread_id, req)
    rows = [[{"text": "✅ Approve", "callback_data": cb("y")},
             {"text": "⛔ Deny", "callback_data": cb("n")}]]
    if always:
        rows.append([{"text": "✅ Always allow", "callback_data": cb("a")}])
    rows.append([{"text": "✍️ Approve + note", "callback_data": cb("ym")},
                 {"text": "✍️ Deny + redirect", "callback_data": cb("nm")}])
    return {"inline_keyboard": rows}


def wait_note(timeout_s, finite_deny):
    """The approval message's last line: what happens if nobody answers."""
    if finite_deny:
        return "Auto-deny in {}s.".format(int(timeout_s))
    if timeout_s is None:
        return "I'll wait for your answer (no time limit)."
    if timeout_s < 3600:
        return "I'll wait for your answer (up to {}m).".format(round(timeout_s / 60))
    return "I'll wait for your answer (up to {}h).".format(round(timeout_s / 3600))


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def live_pending(path):
    """The pending record at path if its waiter is still running, else None. A
    record without a pid counts as live."""
    rec = read_json(path)
    if not isinstance(rec, dict):
        return None
    pid = rec.get("pid")
    if pid is not None and not bridge_resolve.pid_alive(pid):
        return None
    return rec


def release_pending(path, req):
    """Remove the pending record if it is still ours (another waiter may have
    replaced it)."""
    rec = read_json(path)
    if isinstance(rec, dict) and rec.get("req") == req:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def session_gone(reg_file, watch_pids):
    """True once the asker has gone away: the hook launcher or uv exited, the
    session's registry entry was removed, or its recorded claude process died."""
    if any(not bridge_resolve.pid_alive(pid) for pid in watch_pids):
        return True
    reg = read_json(reg_file)
    if not isinstance(reg, dict):
        return True
    cpid = reg.get("claude_pid")
    return bool(cpid) and not bridge_resolve.pid_alive(cpid)


def _exit_on_signal(signum, frame):
    unanswered("the bridge permission hook was interrupted")


def hook_timeout_s(cwd=None, event=PRE_TOOL_USE):
    """The `timeout` this hook is registered with for event (the smallest, if
    registered more than once) in the user's settings or the project's at cwd.
    Claude Code's default when the registration isn't found, since a timeout is
    always in force."""
    found = []
    project = ()
    if cwd:
        project = tuple(Path(cwd) / ".claude" / n
                        for n in ("settings.json", "settings.local.json"))
    for sf in SETTINGS_FILES + project:
        try:
            entries = json.loads(sf.read_text()).get("hooks", {}).get(event, [])
        except Exception:
            continue
        for entry in entries if isinstance(entries, list) else []:
            for h in (entry or {}).get("hooks", []) or []:
                if "telegram-permission-" in str((h or {}).get("command", "")):
                    try:
                        found.append(float(h.get("timeout", HOOK_TIMEOUT_DEFAULT_S)))
                    except (TypeError, ValueError):
                        found.append(float(HOOK_TIMEOUT_DEFAULT_S))
    return min(found) if found else float(HOOK_TIMEOUT_DEFAULT_S)


def sweep_dead_waiters(session_dir):
    """Remove per-request files left by waiters that were killed before cleanup,
    and call markers past any TTL (most are never consumed)."""
    cutoff = time.time() - max(FALLBACK_MARKER_TTL_S, APPROVED_MARKER_TTL_S)
    for mf in list(session_dir.glob("perm-fallback-*")) + list(session_dir.glob("perm-approved-*")):
        try:
            if mf.stat().st_mtime < cutoff:
                mf.unlink()
        except OSError:
            pass
    for wf in session_dir.glob("perm-wait-*.json"):
        if live_pending(wf) is None:
            req = wf.name[len("perm-wait-"):-len(".json")]
            for f in (wf, session_dir / "perm-answer-{}.json".format(req)):
                try:
                    f.unlink()
                except FileNotFoundError:
                    pass
    for af in session_dir.glob("perm-answer-*.json"):
        req = af.name[len("perm-answer-"):-len(".json")]
        if not (session_dir / "perm-wait-{}.json".format(req)).exists():
            try:
                af.unlink()
            except FileNotFoundError:
                pass


def clamp_to_hook(timeout_s, finite_deny, limit):
    """Bound a wait (None = no deadline) to finish before the hook timeout."""
    if limit is None:
        return timeout_s
    margin = UNATTENDED_MARGIN_S if finite_deny else ATTENDED_MARGIN_S
    cap = max(limit - margin, limit / 2)
    return cap if timeout_s is None else min(timeout_s, cap)


def main():
    # Read the payload first so every exit, including the no-token one, answers in
    # the right event's shape. The entry-point name is the fallback when stdin is bad.
    _CALL.update(event=PRE_TOOL_USE, session_dir=None, key=None, decided=False)
    if os.path.basename(sys.argv[0]) == "telegram-permission-request-hook.py":
        _CALL["event"] = PERMISSION_REQUEST
    try:
        payload = json.load(sys.stdin)
    except Exception:
        fail_safe("bridge permission hook couldn't read the tool call")
    if not isinstance(payload, dict):
        fail_safe("bridge permission hook couldn't read the tool call")
    if payload.get("hook_event_name") in (PRE_TOOL_USE, PERMISSION_REQUEST):
        _CALL["event"] = payload["hook_event_name"]

    token = os.environ.get("TELEGRAM_BRIDGE_BOT_TOKEN")
    if not token:
        fail_safe("bridge permission hook has no bot token")

    tool_name = str(payload.get("tool_name", ""))
    tool_input = payload.get("tool_input", {}) or {}
    is_mcp = tool_name.startswith("mcp__")

    # THE GATE: this permission model applies to EVERY bridge session -- one
    # attached to a Telegram topic -- and to nothing else, regardless of HOW the
    # session started (/new spawn OR /attach adopt). The experience must not depend
    # on the launch path. We resolve this session's topic via the shared resolver:
    # the pane option (authoritative) or the spawn env. A non-bridge session (no
    # pane option) resolves to None and we abstain instantly, leaving its normal
    # permission flow untouched.
    thread_id = bridge_resolve.resolve()
    if thread_id is None:
        abstain()
    # Load this thread's registry entry for the inbox / session dir (where the
    # perm-pending / perm-answer side-channel files live).
    try:
        _reg = json.loads((REGISTRY_DIR / "{}.json".format(thread_id)).read_text())
        _inbox = _reg.get("inbox_path") or ""
    except (OSError, ValueError):
        abstain()
    if not _inbox:
        abstain()
    session_dir = Path(_inbox).parent
    _CALL["session_dir"] = session_dir
    _CALL["key"] = call_key(tool_name, tool_input)

    mode = spawned_mode()

    if _CALL["event"] == PERMISSION_REQUEST:
        permission_request(token, payload, tool_name, tool_input, thread_id, session_dir, mode)

    # --- defer posture: keep Claude Code's own permission flow (auto mode's
    # classifier, allow/ask rules). A /new spawn falls through to risk-tiered: it
    # runs dontAsk, where abstaining lets anything on the allowlist run unchecked.
    # Workers run in auto mode, so the classifier still reviews their calls.
    if mode == "defer" and not os.environ.get("TELEGRAM_BRIDGE_SPAWNED"):
        if tool_name == BRIDGE_AUQ_TOOL:
            decide("allow", mcp_allow_reason(tool_name, ()))
        abstain()

    # --- auto-allow posture: never bother the owner (fully-autonomous) ---
    if mode == "auto-allow":
        if is_mcp and tool_name.split("__")[-1] == "AskUserQuestion":
            decide("deny", "Unattended bridge session: AskUserQuestion can't be "
                           "answered without wedging the session. Decide "
                           "autonomously and state your assumption.")
        if tool_name in GATED_FILE_TOOLS or is_mcp or tool_name == "Bash":
            decide("allow", "Bridge session: auto-approved (auto-allow mode).")
        abstain()

    # --- risk-tiered / ask: gate the dangerous set, floor everything else ---
    if is_mcp:
        reason = mcp_allow_reason(tool_name, mcp_allow_patterns())
        if reason:
            decide("allow", reason)
    if not is_gated(tool_name, tool_input):
        abstain()

    try:
        # Already taught "always allow" for this exact call? Don't re-ask.
        if matches_persisted(tool_name, tool_input, read_persisted_rules()):
            decide("allow", "covered by a persisted bridge allow-rule (always-allow)")
        ask_owner(token, payload, tool_name, tool_input, thread_id, session_dir)
    except SystemExit:
        raise
    except Exception:
        unanswered("bridge permission hook error")


def permission_request(token, payload, tool_name, tool_input, thread_id, session_dir, mode):
    """Claude Code is about to show its own permission dialog (another hook asked, or
    one of its own checks did). Answer it from the phone; the dialog stays up at the
    terminal meanwhile, and whichever answers first wins. Probed on 2.1.352: this
    event never fires for calls dontAsk denies on its own, so it can't widen a spawn."""
    if tool_name in PERMISSION_REQUEST_SKIP or tool_name == BRIDGE_AUQ_TOOL:
        abstain()
    # defer leaves the decision to Claude Code, and this only relays the question it
    # chose to ask. A worker's dialog stays in its own block for the owner there.
    if (mode == "defer" and os.environ.get("CLAUDE_WORKER_KEY")
            and not os.environ.get("TELEGRAM_BRIDGE_SPAWNED")):
        abstain()
    if mode == "auto-allow":
        # Never auto-approve here: that would approve other hooks' asks and Claude
        # Code's own protected-path checks, e.g. edits to this hook's settings.
        if bridge_resolve.unattended():
            decide("deny", "Bridge session in auto-allow mode: prompts raised by another "
                           "hook or by Claude Code's own checks aren't auto-approved. "
                           "Take another approach.")
        abstain()
    key = _CALL["key"]
    if take_marker(session_dir, "fallback", key, FALLBACK_MARKER_TTL_S):
        abstain()
    if take_marker(session_dir, "approved", key, APPROVED_MARKER_TTL_S):
        decide("allow", "approved by owner via Telegram moments ago")
    try:
        ask_owner(token, payload, tool_name, tool_input, thread_id, session_dir)
    except SystemExit:
        raise
    except Exception:
        unanswered("bridge permission hook error")


TRANSCRIPT_TAIL_BYTES = 1 << 20
TRANSCRIPT_MAX_ENTRIES = 20000


def _parse_lines(data):
    out = []
    for line in data.split(b"\n"):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _blocks(entry):
    content = ((entry or {}).get("message") or {}).get("content")
    return content if isinstance(content, list) else []


def find_tool_use_id(entries, tool_name, tool_input, exact_only=False):
    """Id of this call's tool_use: the newest exact input match, answered or not (a
    fast terminal Yes may already have a result). Unless exact_only, fall back to
    the newest unanswered call of that tool, since another hook's updatedInput can
    change the input."""
    answered = {b.get("tool_use_id") for e in entries for b in _blocks(e)
                if isinstance(b, dict) and b.get("type") == "tool_result"}
    want = call_key(tool_name, tool_input)
    by_name = None
    for e in reversed(entries):
        for b in reversed(_blocks(e)):
            if not isinstance(b, dict) or b.get("type") != "tool_use" or b.get("name") != tool_name:
                continue
            if call_key(tool_name, b.get("input") or {}) == want:
                return b.get("id")
            if by_name is None and b.get("id") not in answered:
                by_name = b.get("id")
    return None if exact_only else by_name


def tool_result_seen(entries, tool_use_id):
    return any(isinstance(b, dict) and b.get("type") == "tool_result"
               and b.get("tool_use_id") == tool_use_id
               for e in entries for b in _blocks(e))


def call_transcript(payload):
    """(path, exact_only) for the transcript holding this call. A subagent's calls
    live in <session>/subagents/agent-<id>.jsonl, not the main transcript; if that
    file can't be found, only an exact match in the main one is trusted, so a
    parallel main-thread call is never mistaken for this one."""
    main = payload.get("transcript_path")
    agent_id = payload.get("agent_id")
    explicit = payload.get("agent_transcript_path")
    if explicit:
        return explicit, False
    if agent_id and main:
        sub = Path(main).with_suffix("") / "subagents" / "agent-{}.jsonl".format(agent_id)
        if sub.exists():
            return str(sub), False
        return main, True
    return main, False


class TranscriptWatch:
    """Notices when this call's tool_result is written, reading only new bytes
    after the first pass over the transcript's tail."""

    def __init__(self, path, tool_name, tool_input, exact_only=False):
        self.path, self.tool_name, self.tool_input = path, tool_name, tool_input
        self.exact_only = exact_only
        self.offset = None
        self.entries = []
        self.tool_use_id = None

    def _read_new(self):
        try:
            with open(self.path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                if self.offset is None or size < self.offset:
                    start = max(0, size - TRANSCRIPT_TAIL_BYTES)
                    fh.seek(start)
                    data = fh.read()
                    if start > 0:
                        data = data.split(b"\n", 1)[-1]    # drop the partial line
                else:
                    fh.seek(self.offset)
                    data = fh.read()
                    start = self.offset
        except (OSError, TypeError):
            return []
        cut = data.rfind(b"\n")
        if cut < 0:
            # No complete line yet; re-read from the same place next time.
            self.offset = start if self.offset is not None else size - len(data)
            return []
        self.offset = size - (len(data) - cut - 1)
        return _parse_lines(data[:cut])

    def answered(self):
        new = self._read_new()
        if self.tool_use_id is None:
            self.entries = (self.entries + new)[-TRANSCRIPT_MAX_ENTRIES:]
            self.tool_use_id = find_tool_use_id(self.entries, self.tool_name,
                                                self.tool_input, self.exact_only)
            if self.tool_use_id is None:
                return False
            found_in = self.entries
            self.entries = []
            return tool_result_seen(found_in, self.tool_use_id)
        return tool_result_seen(new, self.tool_use_id)


def ask_owner(token, payload, tool_name, tool_input, thread_id, session_dir):
    """Post the approval request for a gated call and wait for the decision."""
    try:
        chat_id = json.loads(STATE_FILE.read_text()).get("chat_id")
    except Exception:
        chat_id = None
    if chat_id is None:
        unanswered("the bridge has no Telegram chat to ask in")

    pending_file = session_dir / "perm-pending.json"
    answer_file = session_dir / "perm-answer.json"
    reg_file = REGISTRY_DIR / "{}.json".format(thread_id)
    finite_deny = bridge_resolve.unattended()
    timeout_s = clamp_to_hook(bridge_resolve.wait_timeout(UNATTENDED_WAIT_DEFAULT_S),
                              finite_deny, hook_timeout_s(payload.get("cwd"), _CALL["event"]))
    req = secrets.token_hex(4)
    # One file per waiter, so the router accepts taps on any live request even
    # when a parallel one owns perm-pending.json; taps answer into a per-request
    # file. perm-answer.json carries typed replies for the current request.
    waiter_file = session_dir / "perm-wait-{}.json".format(req)
    req_answer_file = session_dir / "perm-answer-{}.json".format(req)
    pending = {"thread_id": thread_id, "tool": tool_name,
               "summary": summarize(tool_name, tool_input)[:160], "armed": None,
               "req": req, "pid": os.getpid(), "event": _CALL["event"]}

    sweep_dead_waiters(session_dir)
    # A leftover answer belongs to nobody unless another waiter is live.
    if live_pending(pending_file) is None:
        try:
            answer_file.unlink()
        except FileNotFoundError:
            pass
    # Tell the router a permission answer is awaited for this topic, so it routes a
    # typed reply (and the +note arming) into perm-answer.json.
    try:
        session_dir.mkdir(parents=True, exist_ok=True)
        waiter_file.write_text(json.dumps({"req": req, "pid": os.getpid()}))
        pending_file.write_text(json.dumps(pending))
    except OSError:
        unanswered("couldn't record the pending approval")
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _exit_on_signal)

    try:
        wait_for_answer(token, chat_id, thread_id, tool_name, tool_input, pending,
                        pending_file, (req_answer_file, answer_file), reg_file,
                        timeout_s, finite_deny, call_transcript(payload))
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        release_pending(pending_file, req)
        for f in (waiter_file, req_answer_file):
            try:
                f.unlink()
            except FileNotFoundError:
                pass
        if pending.get("message_id") and not pending.get("answered"):
            edit(token, chat_id, pending["message_id"],
                 "\U0001F510 {}\n\n{}".format(pending["summary"], pending.get(
                     "closed_note", "No longer pending (answered at the terminal, "
                                    "cancelled, or timed out).")))


def take_answer(answer_files, req):
    """Consume and return the first answer for req (or with no req), else None.
    An answer naming another request is left for its waiter."""
    for f in answer_files:
        if not f.exists():
            continue
        rec = read_json(f)
        if not isinstance(rec, dict):
            rec = {}
        if rec.get("req") not in (None, req):
            continue
        try:
            f.unlink()
        except FileNotFoundError:
            pass
        return rec
    return None


def wait_for_answer(token, chat_id, thread_id, tool_name, tool_input, pending,
                    pending_file, answer_files, reg_file, timeout_s, finite_deny,
                    transcript=(None, False)):
    req = pending["req"]
    native = _CALL["event"] == PERMISSION_REQUEST
    # Claude Code doesn't signal this hook when its dialog is answered Yes at the
    # terminal (Esc/No send SIGTERM), so watch the transcript for the call's result.
    # Check once before posting: a quick Yes may already be done.
    tw = None
    if native and transcript[0]:
        tw = TranscriptWatch(transcript[0], tool_name, tool_input, transcript[1])
        if tw.answered():
            abstain()
    header = ("\U0001F510 Claude Code is asking for permission (a hook or its own check, "
              "not one of the bridge's rules). Its dialog is also open at the terminal:"
              if native else "\U0001F510 Approval needed:")
    sent = send(token, chat_id, thread_id,
                "{}\n{}\n\nTap a button, or reply (e.g. \"y also run tests\" / \"n use "
                "--dry-run first\"). {}".format(
                    header, summarize(tool_name, tool_input), wait_note(timeout_s, finite_deny)),
                reply_markup=perm_keyboard(thread_id, req, always=not native))
    if not sent:
        unanswered("couldn't post the approval request to Telegram")
    pending["message_id"] = sent

    def finish(decision, reason, note):
        ctx = None
        if note:
            if decision == "deny":
                ctx = ("The owner denied this and sent a redirect instruction to your "
                       "chat inbox. Read your inbox and follow it before your next step.")
            else:
                ctx = ("The owner approved this and left a follow-up note in your chat "
                       "inbox. Read your inbox for it.")
        decide(decision, reason, ctx)

    watch = bridge_resolve.launcher_pids()
    gone = 0
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    while deadline is None or time.monotonic() < deadline:
        time.sleep(POLL_INTERVAL_S)
        gone = gone + 1 if session_gone(reg_file, watch) else 0
        if gone >= GONE_CHECKS:
            unanswered("the session stopped waiting for this approval")
        if tw is not None and tw.answered():
            pending["closed_note"] = "Answered at the terminal."
            abstain()
        if live_pending(pending_file) is None:
            # A concurrent waiter finished (or died) and its record is gone or
            # stale; put ours back so typed replies and arming reach this request.
            try:
                pending_file.write_text(json.dumps(pending))
            except OSError:
                pass
        rec = take_answer(answer_files, req)
        if rec is None:
            continue
        decision = str(rec.get("decision", "")).strip().lower()
        note = rec.get("note") or ""
        if native and decision in ("always", "always-allow", "a"):
            decision = "allow"                  # never persist a rule from this path
        if decision in ("allow", "approve", "y", "yes", "deny", "n", "no", "reject"):
            pending["answered"] = True
        if decision in ("allow", "approve", "y", "yes"):
            if not native:
                write_marker("approved")        # another hook may still ask; don't re-prompt
            send(token, chat_id, thread_id, "✅ Approved, running.")
            finish("allow", "approved by owner via Telegram", note)
        if decision in ("always", "always-allow", "a"):
            pending["answered"] = True
            write_marker("approved")
            try:
                rule = persist_always_allow(tool_name, tool_input)
            except Exception:
                rule = None
            send(token, chat_id, thread_id,
                 "✅ Always allowing {}.".format(rule) if rule
                 else "✅ Approved (couldn't persist a narrow rule; allowed once).")
            finish("allow", "always-allowed by owner via Telegram (rule: {})".format(rule), note)
        if decision in ("deny", "n", "no", "reject"):
            send(token, chat_id, thread_id, "⛔ Denied.")
            finish("deny", "denied by owner via Telegram", note)
        # Unrecognized record: keep waiting.

    if finite_deny:
        send(token, chat_id, thread_id, "⏱ Approval timed out, denied.")
        decide("deny", "approval request timed out after {}s".format(int(timeout_s)))
    # Attended backstop (or the settings.json timeout clamp): no "timed out"
    # message; Claude Code's own prompt takes over.
    unanswered("no answer from Telegram after {}s".format(int(timeout_s)))


if __name__ == "__main__":
    try:
        try:
            import bridge_tls
            bridge_tls.use_os_trust_store()
        except Exception:
            pass  # a gated call's send then fails and ends in "ask" or deny
        main()
    except SystemExit:
        raise
    except Exception:
        # Backstop: a hook bug never blocks an attended session's tool call.
        fail_safe("bridge permission hook error")
