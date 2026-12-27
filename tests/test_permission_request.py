# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# Tests for the PermissionRequest path of telegram-permission-hook.py: Claude
# Code's own dialog (another hook asked, or its own check did) answered from the
# phone, plus the markers that link it to the PreToolUse path.

import importlib.util
import json
import os
import sys
import threading
import time
import types
from pathlib import Path

import pytest

RUNTIME = Path(__file__).resolve().parent.parent / "runtime"
sys.path.insert(0, str(RUNTIME))

KIND_ENV = ("TELEGRAM_BRIDGE_SPAWNED", "CLAUDE_WORKER_KEY",
            "TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "TELEGRAM_BRIDGE_UNATTENDED_WAIT_S")


def _load(modname, filename):
    spec = importlib.util.spec_from_file_location(modname, RUNTIME / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def hook(tmp_path, monkeypatch):
    for k in KIND_ENV:
        monkeypatch.delenv(k, raising=False)
    mod = _load("perm_req_ut", "telegram-permission-hook.py")
    session_dir = tmp_path / "sessions" / "77"
    session_dir.mkdir(parents=True)
    reg_dir = tmp_path / "registry"
    reg_dir.mkdir()
    (reg_dir / "77.json").write_text(json.dumps(
        {"thread_id": "77", "inbox_path": str(session_dir / "inbox.jsonl")}))
    (tmp_path / "state.json").write_text(json.dumps({"chat_id": -100}))
    monkeypatch.setattr(mod, "REGISTRY_DIR", reg_dir)
    monkeypatch.setattr(mod, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(mod, "PERMISSIONS_FILE", tmp_path / "permissions.json")
    monkeypatch.setattr(mod, "PERSISTED_ALLOW_FILE", tmp_path / "spawned-allow.json")
    monkeypatch.setattr(mod, "SETTINGS_FILES", (tmp_path / "settings.json",))
    (tmp_path / "settings.json").write_text(json.dumps({"hooks": {
        "PreToolUse": [{"hooks": [{"command": "x/telegram-permission-hook.py", "timeout": 604800}]}],
        "PermissionRequest": [{"hooks": [{"command": "x/telegram-permission-request-hook.py",
                                          "timeout": 604800}]}]}}))
    monkeypatch.setattr(mod, "POLL_INTERVAL_S", 0.05)
    monkeypatch.setattr(mod.bridge_resolve, "resolve", lambda: "77")
    monkeypatch.setattr(mod.signal, "signal", lambda *a: None)
    sent, edits = [], []

    def fake_send(tok, chat, thread, text, reply_markup=None):
        sent.append((text, reply_markup))
        return 4242
    monkeypatch.setattr(mod, "send", fake_send)
    monkeypatch.setattr(mod, "edit", lambda tok, chat, mid, text: edits.append((mid, text)))
    monkeypatch.setenv("TELEGRAM_BRIDGE_BOT_TOKEN", "t")

    def run(capsys, event="PermissionRequest", tool_name="Bash",
            tool_input=None, transcript_path=None):
        payload = {"hook_event_name": event, "tool_name": tool_name,
                   "tool_input": tool_input if tool_input is not None else {"command": "rm x"}}
        if transcript_path:
            payload["transcript_path"] = str(transcript_path)
        monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(read=lambda *a: json.dumps(payload)))
        monkeypatch.setattr(mod.json, "load", lambda fh: payload)
        mod._CALL.update(event="PreToolUse", session_dir=None, key=None, decided=False)
        with pytest.raises(SystemExit):
            mod.main()
        out = capsys.readouterr().out.strip()
        return json.loads(out)["hookSpecificOutput"] if out else None

    return types.SimpleNamespace(mod=mod, session_dir=session_dir, sent=sent, edits=edits,
                                 run=run, tmp=tmp_path)


def _answer(session_dir, rec, delay=0.2):
    def go():
        pending = session_dir / "perm-pending.json"
        for _ in range(250):
            if pending.exists():
                break
            time.sleep(0.02)
        time.sleep(delay)
        try:
            req = json.loads(pending.read_text())["req"]
        except (OSError, ValueError, KeyError):
            return                                      # nothing was posted
        (session_dir / "perm-answer.json").write_text(json.dumps({**rec, "req": req}))
    threading.Thread(target=go, daemon=True).start()


# --- rendering ---------------------------------------------------------------

def test_render_permission_request_shapes():
    mod = _load("perm_req_render", "telegram-permission-hook.py")
    allow = mod.render("PermissionRequest", "allow", "ok")
    assert allow == {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                            "decision": {"behavior": "allow"}}}
    deny = mod.render("PermissionRequest", "deny", "no", "read your inbox")["hookSpecificOutput"]
    assert deny["decision"] == {"behavior": "deny", "message": "no read your inbox",
                                "interrupt": False}
    assert mod.render("PermissionRequest", "ask", "x") is None
    pre = mod.render("PreToolUse", "ask", "x")["hookSpecificOutput"]
    assert pre["hookEventName"] == "PreToolUse" and pre["permissionDecision"] == "ask"


# --- the PermissionRequest path ---------------------------------------------

def test_owner_approves(hook, capsys):
    _answer(hook.session_dir, {"decision": "allow"})
    out = hook.run(capsys)
    assert out == {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}
    text, keyboard = hook.sent[0]
    assert "Claude Code is asking for permission" in text
    kinds = [b["callback_data"].split(":")[1] for row in keyboard["inline_keyboard"] for b in row]
    assert "a" not in kinds                            # no "Always allow" button
    assert json.loads((hook.session_dir / "perm-pending.json").read_text()
                      if (hook.session_dir / "perm-pending.json").exists() else "{}") == {}


def test_pending_record_names_the_event(hook, capsys):
    seen = {}

    def go():
        pending = hook.session_dir / "perm-pending.json"
        for _ in range(250):
            if pending.exists():
                seen.update(json.loads(pending.read_text()))
                break
            time.sleep(0.02)
        (hook.session_dir / "perm-answer.json").write_text(
            json.dumps({"decision": "deny", "req": seen.get("req")}))
    threading.Thread(target=go, daemon=True).start()
    out = hook.run(capsys)
    assert seen["event"] == "PermissionRequest"
    assert out["decision"]["behavior"] == "deny" and out["decision"]["interrupt"] is False


def test_typed_always_is_allow_once(hook, capsys):
    _answer(hook.session_dir, {"decision": "always"})
    out = hook.run(capsys)
    assert out["decision"] == {"behavior": "allow"}
    assert not (hook.tmp / "spawned-allow.json").exists()  # nothing persisted


def test_deny_with_redirect_points_to_inbox(hook, capsys):
    _answer(hook.session_dir, {"decision": "deny", "note": "use --dry-run"})
    out = hook.run(capsys)
    assert "inbox" in out["decision"]["message"]


def test_unattended_timeout_denies(hook, capsys, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BRIDGE_SPAWNED", "1")
    monkeypatch.setenv("TELEGRAM_BRIDGE_UNATTENDED_WAIT_S", "0.3")
    out = hook.run(capsys)
    assert out["decision"]["behavior"] == "deny" and out["decision"]["interrupt"] is False


def test_attended_timeout_leaves_the_dialog(hook, capsys, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0.3")
    assert hook.run(capsys) is None                    # no output: the dialog stays
    assert hook.edits and "No longer pending" in hook.edits[-1][1]


@pytest.mark.parametrize("tool", ["ExitPlanMode", "AskUserQuestion", "mcp__telegram__AskUserQuestion"])
def test_skipped_tools_abstain(hook, capsys, tool):
    assert hook.run(capsys, tool_name=tool, tool_input={}) is None
    assert hook.sent == []


@pytest.mark.parametrize("unattended", [True, False])
def test_auto_allow_never_allows(hook, capsys, monkeypatch, unattended):
    (hook.tmp / "permissions.json").write_text(json.dumps({"spawned_mode": "auto-allow"}))
    if unattended:
        monkeypatch.setenv("TELEGRAM_BRIDGE_SPAWNED", "1")
    out = hook.run(capsys)
    if unattended:
        assert out["decision"]["behavior"] == "deny"
    else:
        assert out is None
    assert hook.sent == []


def test_no_token_never_answers_in_pretooluse_shape(hook, capsys, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BRIDGE_BOT_TOKEN")
    assert hook.run(capsys) is None
    monkeypatch.setenv("TELEGRAM_BRIDGE_SPAWNED", "1")
    out = hook.run(capsys)
    assert out["hookEventName"] == "PermissionRequest" and out["decision"]["behavior"] == "deny"


# --- markers linking the two events ------------------------------------------

def test_own_fallback_shows_the_dialog_without_reasking(hook, capsys, monkeypatch):
    # PreToolUse can't post (send fails) -> "ask" + fallback marker.
    risky = {"command": "rm -rf /tmp/x"}
    monkeypatch.setattr(hook.mod, "send", lambda *a, **k: False)
    pre = hook.run(capsys, event="PreToolUse", tool_input=risky)
    assert pre["permissionDecision"] == "ask"
    sent = []
    monkeypatch.setattr(hook.mod, "send", lambda *a, **k: sent.append(a) or 1)
    assert hook.run(capsys, tool_input=risky) is None  # marker consumed: abstain
    assert sent == []


def test_fallback_marker_is_used_once(hook, capsys, monkeypatch):
    hook.mod._CALL.update(session_dir=hook.session_dir,
                          key=hook.mod.call_key("Bash", {"command": "rm x"}))
    hook.mod.write_marker("fallback")
    assert hook.run(capsys) is None
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0.2")
    hook.run(capsys)
    assert len(hook.sent) == 1                         # second call asks the phone


def test_owner_approval_carries_over_once(hook, capsys):
    risky = {"command": "rm -rf /tmp/x"}
    _answer(hook.session_dir, {"decision": "allow"})
    assert hook.run(capsys, event="PreToolUse", tool_input=risky)["permissionDecision"] == "allow"
    n = len(hook.sent)
    out = hook.run(capsys, tool_input=risky)           # guard asked after we allowed
    assert out == {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}
    assert len(hook.sent) == n                         # no second phone prompt


def test_stale_approved_marker_is_ignored(hook, capsys, monkeypatch):
    key = hook.mod.call_key("Bash", {"command": "rm x"})
    marker = hook.session_dir / "perm-approved-{}".format(key)
    marker.write_text("x")
    old = time.time() - 60
    os.utime(marker, (old, old))
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0.2")
    hook.run(capsys)
    assert len(hook.sent) == 1


def test_markers_never_grant_on_pretooluse(hook, capsys, monkeypatch):
    hook.mod._CALL.update(session_dir=hook.session_dir,
                          key=hook.mod.call_key("Bash", {"command": "rm -rf /tmp/x"}))
    hook.mod.write_marker("approved")
    monkeypatch.setenv("TELEGRAM_BRIDGE_SPAWNED", "1")
    monkeypatch.setenv("TELEGRAM_BRIDGE_UNATTENDED_WAIT_S", "0.2")
    out = hook.run(capsys, event="PreToolUse", tool_input={"command": "rm -rf /tmp/x"})
    assert out["permissionDecision"] == "deny"         # still asked, then timed out


# --- answered at the terminal --------------------------------------------------

def _entry(block):
    return json.dumps({"type": "x", "message": {"content": [block]}}) + "\n"


def test_terminal_yes_releases_the_phone_request(hook, capsys):
    transcript = hook.tmp / "t.jsonl"
    transcript.write_text(_entry({"type": "tool_use", "id": "tu1", "name": "Bash",
                                  "input": {"command": "rm x"}}))

    def answer_at_terminal():
        time.sleep(0.4)
        with open(transcript, "a") as fh:
            fh.write(_entry({"type": "tool_result", "tool_use_id": "tu1", "content": "ok"}))
    threading.Thread(target=answer_at_terminal, daemon=True).start()
    assert hook.run(capsys, transcript_path=transcript) is None
    assert hook.edits[-1] == (4242, "\U0001F510 Bash:\n  rm x\n\nAnswered at the terminal.")
    assert not (hook.session_dir / "perm-pending.json").exists()


def test_other_calls_result_keeps_waiting(hook, capsys, monkeypatch):
    mod = hook.mod
    entries = [json.loads(_entry({"type": "tool_use", "id": "a", "name": "Bash",
                                  "input": {"command": "ls"}})),
               json.loads(_entry({"type": "tool_use", "id": "b", "name": "Bash",
                                  "input": {"command": "rm x"}})),
               json.loads(_entry({"type": "tool_result", "tool_use_id": "a"}))]
    assert mod.find_tool_use_id(entries, "Bash", {"command": "rm x"}) == "b"
    assert not mod.tool_result_seen(entries, "b")
    # updatedInput from another hook: fall back to the newest unanswered call.
    assert mod.find_tool_use_id(entries, "Bash", {"command": "rm y"}) == "b"


# --- helpers -----------------------------------------------------------------

def test_hook_timeout_is_read_per_event(tmp_path, monkeypatch):
    mod = _load("perm_req_timeout", "telegram-permission-hook.py")
    s = tmp_path / "settings.json"
    s.write_text(json.dumps({"hooks": {
        "PreToolUse": [{"hooks": [{"command": "x/telegram-permission-hook.py", "timeout": 604800}]}],
        "PermissionRequest": [{"hooks": [{"command": "x/telegram-permission-request-hook.py",
                                          "timeout": 1200}]}]}}))
    monkeypatch.setattr(mod, "SETTINGS_FILES", (s,))
    assert mod.hook_timeout_s() == 604800
    assert mod.hook_timeout_s(event="PermissionRequest") == 1200


def test_summary_shows_input_for_any_tool():
    mod = _load("perm_req_summary", "telegram-permission-hook.py")
    s = mod.summarize("WebFetch", {"url": "https://example.org/x", "prompt": "p"})
    assert "https://example.org/x" in s
    assert mod.summarize("Write", {"file_path": "/a", "content": "b"}).startswith("Write /a")


# --- router: typed "always" on a PermissionRequest ------------------------------

@pytest.mark.parametrize("event,expect_answer", [("PermissionRequest", False), (None, True)])
def test_router_typed_always(tmp_path, monkeypatch, event, expect_answer):
    mod = _load("router_perm_req_ut", "telegram-router.py")
    session_dir = tmp_path / "sessions" / "77"
    session_dir.mkdir(parents=True)
    reg = {"thread_id": 77, "inbox_path": str(session_dir / "inbox.jsonl"), "cwd": "/w"}
    monkeypatch.setattr(mod, "load_registry", lambda tkey: reg if tkey == "77" else None)
    replies = []
    monkeypatch.setattr(mod, "send_message", lambda *a, **k: replies.append(a[1]))
    for name in ("react_eyes", "record_msg_thread", "log", "wake_session", "save_state"):
        monkeypatch.setattr(mod, name, lambda *a, **k: None)
    rec = {"req": "r1", "pid": os.getpid()}
    if event:
        rec["event"] = event
    (session_dir / "perm-pending.json").write_text(json.dumps(rec))
    mod.handle_message({"chat": {"id": -100}, "from": {"id": 5, "username": "o"},
                        "text": "always", "message_id": 9, "message_thread_id": 77},
                       {"allowed_user_id": 5, "chat_id": -100})
    answer = session_dir / "perm-answer.json"
    assert answer.exists() is expect_answer
    if not expect_answer:
        assert replies and "isn't available" in replies[0]


# --- review fixes ---------------------------------------------------------------

def test_terminal_yes_before_posting_never_asks(hook, capsys):
    transcript = hook.tmp / "t.jsonl"
    transcript.write_text(
        _entry({"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "rm x"}})
        + _entry({"type": "tool_result", "tool_use_id": "tu1", "content": "ok"}))
    assert hook.run(capsys, transcript_path=transcript) is None
    assert hook.sent == []


def test_persisted_rule_never_writes_the_approved_marker(hook, capsys, monkeypatch):
    monkeypatch.setattr(hook.mod, "matches_persisted", lambda *a: True)
    out = hook.run(capsys, event="PreToolUse", tool_input={"command": "rm -rf /tmp/x"})
    assert out["permissionDecision"] == "allow"
    assert not list(hook.session_dir.glob("perm-approved-*"))


def test_subagent_calls_use_the_subagent_transcript(tmp_path):
    mod = _load("perm_req_sub", "telegram-permission-hook.py")
    main = tmp_path / "sess.jsonl"
    main.write_text("")
    assert mod.call_transcript({"transcript_path": str(main)}) == (str(main), False)
    # Subagent transcript not found: trust only an exact match in the main one.
    assert mod.call_transcript({"transcript_path": str(main), "agent_id": "a1"}) == (str(main), True)
    sub = tmp_path / "sess" / "subagents" / "agent-a1.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text("")
    assert mod.call_transcript({"transcript_path": str(main), "agent_id": "a1"}) == (str(sub), False)
    entries = [json.loads(_entry({"type": "tool_use", "id": "main1", "name": "Bash",
                                  "input": {"command": "ls"}}))]
    assert mod.find_tool_use_id(entries, "Bash", {"command": "rm x"}, exact_only=True) is None


def test_stale_markers_are_swept(tmp_path):
    mod = _load("perm_req_sweep", "telegram-permission-hook.py")
    old, fresh = tmp_path / "perm-approved-aaaa", tmp_path / "perm-fallback-bbbb"
    old.write_text("x")
    fresh.write_text("x")
    t = time.time() - 600
    os.utime(old, (t, t))
    mod.sweep_dead_waiters(tmp_path)
    assert not old.exists() and fresh.exists()


def test_transcript_watch_reads_only_complete_new_lines(tmp_path):
    mod = _load("perm_req_watch", "telegram-permission-hook.py")
    t = tmp_path / "t.jsonl"
    t.write_text(_entry({"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "rm x"}}))
    w = mod.TranscriptWatch(str(t), "Bash", {"command": "rm x"})
    assert w.answered() is False and w.tool_use_id == "tu1"
    line = _entry({"type": "tool_result", "tool_use_id": "tu1"})
    with open(t, "a") as fh:
        fh.write(line[:20])                            # a half-written line
    assert w.answered() is False
    with open(t, "a") as fh:
        fh.write(line[20:])
    assert w.answered() is True


def test_decide_answers_once(hook, capsys):
    mod = hook.mod
    mod._CALL.update(event="PermissionRequest", decided=False)
    with pytest.raises(SystemExit):
        mod.decide("deny", "first")
    with pytest.raises(SystemExit):
        mod.decide("deny", "second")
    assert capsys.readouterr().out.count("hookSpecificOutput") == 1


# --- defer posture -----------------------------------------------------------------

@pytest.mark.parametrize("who,relays", [("attended", True), ("worker", False), ("spawn", True)])
def test_defer_relays_except_for_workers(hook, capsys, monkeypatch, who, relays):
    (hook.tmp / "permissions.json").write_text(json.dumps({"spawned_mode": "defer"}))
    monkeypatch.delenv("CLAUDE_WORKER_KEY", raising=False)
    if who == "worker":
        monkeypatch.setenv("CLAUDE_WORKER_KEY", "w1")
    if who == "spawn":
        monkeypatch.setenv("TELEGRAM_BRIDGE_SPAWNED", "1")
    _answer(hook.session_dir, {"decision": "allow"})
    out = hook.run(capsys)
    if relays:
        assert out == {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}
        assert len(hook.sent) >= 1
    else:
        assert out is None and hook.sent == []
