# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# Tests for the telegram-alert hook (which moments alert, token source, send or
# spool) and the router's spool drain (claim by rename, fresh replay, stale
# collapse, requeue on failure). No network: send/send_message are stubbed.

import importlib.util
import io
import json
import os
import plistlib
from pathlib import Path

import pytest

RUNTIME = Path(__file__).resolve().parent.parent / "runtime"


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, RUNTIME / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def alert(tmp_path, monkeypatch):
    mod = _load("telegram_alert_ut", "telegram-alert.py")
    monkeypatch.setattr(mod, "SPOOL", str(tmp_path / "alert-spool.jsonl"))
    monkeypatch.setattr(mod, "DEBOUNCE_DIR", str(tmp_path / "alerts"))
    return mod


def _transcript(tmp_path, entries):
    p = tmp_path / "t.jsonl"
    p.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return str(p)


def _user(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def _tool_result():
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "x", "content": "ok"}]}}


def _assistant(*blocks):
    return {"type": "assistant", "message": {"content": list(blocks)}}


def _bash(cmd):
    return {"type": "tool_use", "name": "Bash", "input": {"command": cmd}}


def _text(t):
    return {"type": "text", "text": t}


# --- which moments alert (D15) ----------------------------------------------

def test_notification_idle_and_elicitation_alert(alert):
    out = alert.build_alert({"hook_event_name": "Notification",
                             "notification_type": "idle_prompt",
                             "message": "Claude is waiting for your input"})
    assert out.startswith("⏳") and "waiting" in out
    out = alert.build_alert({"hook_event_name": "Notification",
                             "notification_type": "elicitation_dialog", "message": "Pick"})
    assert out.startswith("❓")


def test_notification_permission_prompt_does_not_alert(alert):
    # The PreToolUse permission hook already forwards these.
    assert alert.build_alert({"hook_event_name": "Notification",
                              "notification_type": "permission_prompt",
                              "message": "needs permission"}) is None


def test_stop_alerts_when_turn_sent_nothing(alert, tmp_path):
    tp = _transcript(tmp_path, [_user("do the thing"),
                                _assistant(_bash("make test")), _tool_result(),
                                _assistant(_text("All 12 tests pass."))])
    out = alert.build_alert({"hook_event_name": "Stop", "session_id": "s1",
                             "transcript_path": tp}, now=1000)
    assert out == "✅ Done: All 12 tests pass."


def test_stop_silent_when_turn_replied_in_topic(alert, tmp_path):
    tp = _transcript(tmp_path, [
        _user("TELEGRAM WAKE 2200: a message arrived"),
        _assistant(_bash("~/.telegram-bridge/telegram-inbox.sh drain 2200")), _tool_result(),
        _assistant(_bash("~/.telegram-bridge/telegram-send.sh -100 2200 'hi'")), _tool_result(),
        _assistant(_text("Replied."))])
    assert alert.build_alert({"hook_event_name": "Stop", "session_id": "s1",
                              "transcript_path": tp}) is None


def test_stop_counts_only_the_last_turn(alert, tmp_path):
    # A send in an EARLIER turn doesn't silence this turn's done alert.
    tp = _transcript(tmp_path, [
        _user("first"), _assistant(_bash("telegram-send.sh -100 2200 x")), _tool_result(),
        _user("second"), _assistant(_text("Finished the second."))])
    assert alert.build_alert({"hook_event_name": "Stop", "session_id": "s2",
                              "transcript_path": tp}, now=1000).startswith("✅")


def test_stop_telegram_mcp_counts_as_sent(alert, tmp_path):
    tp = _transcript(tmp_path, [_user("go"), _assistant(
        {"type": "tool_use", "name": "mcp__telegram-auq__ask", "input": {}})])
    assert alert.build_alert({"hook_event_name": "Stop", "session_id": "s3",
                              "transcript_path": tp}) is None


def test_stop_debounced_per_session(alert, tmp_path):
    tp = _transcript(tmp_path, [_user("go"), _assistant(_text("done"))])
    p = {"hook_event_name": "Stop", "session_id": "s4", "transcript_path": tp}
    assert alert.build_alert(p, now=10_000) is not None
    assert alert.build_alert(p, now=10_000 + 60) is None               # within 10 min
    assert alert.build_alert(dict(p, session_id="other"), now=10_060) is not None
    assert alert.build_alert(p, now=10_000 + 601) is not None          # window passed


def test_stop_hook_active_is_ignored(alert, tmp_path):
    assert alert.build_alert({"hook_event_name": "Stop", "stop_hook_active": True,
                              "transcript_path": _transcript(tmp_path, [])}) is None


# --- token source (D18) -------------------------------------------------------

def test_token_from_router_plist(alert, tmp_path):
    plist = tmp_path / "bridge.plist"
    with open(plist, "wb") as fh:
        plistlib.dump({"EnvironmentVariables": {"TELEGRAM_BRIDGE_BOT_TOKEN": "123:abc"}}, fh)
    assert alert.read_host_token(str(plist), str(tmp_path / "none.env")) == "123:abc"


def test_token_placeholder_plist_falls_back_to_env_file(alert, tmp_path):
    plist = tmp_path / "bridge.plist"
    with open(plist, "wb") as fh:
        plistlib.dump({"EnvironmentVariables": {"TELEGRAM_BRIDGE_BOT_TOKEN": "__TOKEN__"}}, fh)
    env = tmp_path / "bridge.env"
    env.write_text("# comment\nexport TELEGRAM_BRIDGE_BOT_TOKEN='456:def'\n")
    assert alert.read_host_token(str(plist), str(env)) == "456:def"


def test_token_ignores_session_env(alert, tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BRIDGE_BOT_TOKEN", "session-token")
    assert alert.read_host_token(str(tmp_path / "no.plist"), str(tmp_path / "no.env")) == ""


# --- send or spool (D6) ---------------------------------------------------------

def _run_main(alert, monkeypatch, payload, thread="2200", token="tok", sent=True):
    monkeypatch.setattr(alert.bridge_resolve, "resolve", lambda env=None: thread)
    monkeypatch.setattr(alert, "read_host_token", lambda: token)
    monkeypatch.setattr(alert, "read_chat_id", lambda: -100)
    calls = []
    monkeypatch.setattr(alert, "send",
                        lambda tok, chat, tid, text: calls.append((tok, chat, tid, text)) or sent)
    alert.main(stdin=io.StringIO(json.dumps(payload)), now=5000)
    return calls


IDLE = {"hook_event_name": "Notification", "notification_type": "idle_prompt",
        "message": "waiting"}


def test_main_sends_with_host_token(alert, monkeypatch):
    calls = _run_main(alert, monkeypatch, IDLE)
    assert calls == [("tok", -100, "2200", "⏳ Waiting on you: waiting")]
    assert not os.path.exists(alert.SPOOL)


def test_main_spools_on_send_failure(alert, monkeypatch):
    _run_main(alert, monkeypatch, IDLE, sent=False)
    rec = json.loads(Path(alert.SPOOL).read_text())
    assert rec == {"ts": 5000, "thread_id": 2200, "text": "⏳ Waiting on you: waiting"}


def test_main_spools_without_token(alert, monkeypatch):
    calls = _run_main(alert, monkeypatch, IDLE, token="")
    assert calls == [] and Path(alert.SPOOL).exists()


def test_main_abstains_without_topic(alert, monkeypatch):
    calls = _run_main(alert, monkeypatch, IDLE, thread=None)
    assert calls == [] and not os.path.exists(alert.SPOOL)


def test_spool_line_fits_pipe_buf(alert):
    line = alert.spool_line(2200, "✅ " + "x" * 2000, 1)
    assert len(line.encode()) <= alert.SPOOL_LINE_MAX and line.endswith("\n")
    assert json.loads(line)["thread_id"] == 2200


def test_hook_script_never_fails(tmp_path):
    import subprocess
    import sys
    r = subprocess.run([sys.executable, str(RUNTIME / "telegram-alert.py")],
                       input="not json", text=True, capture_output=True, timeout=10,
                       env=dict(os.environ, TELEGRAM_BRIDGE_STATE_DIR=str(tmp_path)))
    assert r.returncode == 0 and r.stderr == ""


# --- router spool drain (D6 + D16) ------------------------------------------------

@pytest.fixture
def router(tmp_path, monkeypatch):
    mod = _load("telegram_router_alert_ut", "telegram-router.py")
    monkeypatch.setattr(mod, "STATE_DIR", tmp_path)
    monkeypatch.setattr(mod, "ALERT_SPOOL", tmp_path / "alert-spool.jsonl")
    monkeypatch.setattr(mod, "log", lambda *a, **k: None)
    return mod


def _spool(path, *entries):
    with open(path, "a") as fh:
        for e in entries:
            fh.write(json.dumps(e) + "\n")


def test_plan_replays_fresh_and_collapses_stale(router):
    now = 100_000
    plan = router._plan_spool_replay([
        {"ts": now - 60, "thread_id": 1, "text": "fresh one"},
        {"ts": now - 4000, "thread_id": 2, "text": "old a"},
        {"ts": now - 3000, "thread_id": 2, "text": "old b"},
        {"ts": now - 2000, "thread_id": 3, "text": "old single"},
        {"bad": "entry"},
    ], now)
    texts = {tid: text for tid, text, _ in plan}
    assert texts[1] == "fresh one"
    assert texts[2].startswith("2 alerts missed between") and "old b" in texts[2]
    assert texts[3].startswith("Missed alert from") and "old single" in texts[3]
    assert len(plan) == 3


def test_drain_sends_and_clears(router, monkeypatch, tmp_path):
    _spool(router.ALERT_SPOOL, {"ts": 1000, "thread_id": 7, "text": "hi"})
    sent = []
    monkeypatch.setattr(router, "send_message",
                        lambda chat, text, thread_id=None: sent.append((thread_id, text)) or {"ok": True})
    router.drain_alert_spool(-100, now=1010)
    assert sent == [(7, "hi")]
    assert not router.ALERT_SPOOL.exists()
    assert not list(tmp_path.glob("alert-spool.claim.*"))


def test_drain_requeues_failed_sends(router, monkeypatch, tmp_path):
    _spool(router.ALERT_SPOOL, {"ts": 1000, "thread_id": 7, "text": "a"},
           {"ts": 1001, "thread_id": 8, "text": "b"})
    monkeypatch.setattr(router, "send_message",
                        lambda chat, text, thread_id=None: None if thread_id == 8 else {"ok": True})
    router.drain_alert_spool(-100, now=1010)
    left = [json.loads(l) for l in router.ALERT_SPOOL.read_text().splitlines()]
    assert left == [{"ts": 1001, "thread_id": 8, "text": "b"}]   # original ts kept
    assert not list(tmp_path.glob("alert-spool.claim.*"))


def test_append_during_drain_survives(router, monkeypatch, tmp_path):
    # A hook appending while the drain sends lands in a NEW spool, not the claim.
    _spool(router.ALERT_SPOOL, {"ts": 1000, "thread_id": 7, "text": "first"})

    def send(chat, text, thread_id=None):
        _spool(router.ALERT_SPOOL, {"ts": 1005, "thread_id": 9, "text": "late"})
        return {"ok": True}

    monkeypatch.setattr(router, "send_message", send)
    router.drain_alert_spool(-100, now=1010)
    left = [json.loads(l) for l in router.ALERT_SPOOL.read_text().splitlines()]
    assert left == [{"ts": 1005, "thread_id": 9, "text": "late"}]


def test_drain_picks_up_leftover_claims(router, monkeypatch, tmp_path):
    _spool(tmp_path / "alert-spool.claim.1.2", {"ts": 1000, "thread_id": 7, "text": "crashed"})
    sent = []
    monkeypatch.setattr(router, "send_message",
                        lambda chat, text, thread_id=None: sent.append(text) or {"ok": True})
    router.drain_alert_spool(-100, now=1010)
    assert sent == ["crashed"] and not list(tmp_path.glob("alert-spool.claim.*"))


def test_drain_without_chat_id_leaves_spool(router, tmp_path):
    _spool(router.ALERT_SPOOL, {"ts": 1000, "thread_id": 7, "text": "x"})
    router.drain_alert_spool(None, now=1010)
    assert router.ALERT_SPOOL.exists()
