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

def test_elicitation_alerts_without_content(alert):
    out = alert.build_alert({"hook_event_name": "Notification", "cwd": "/src/repo",
                             "notification_type": "elicitation_dialog",
                             "message": "Pick a secret option"})
    assert out == "❓ Needs your input in repo"


def test_idle_prompt_never_alerts(alert, tmp_path):
    # It follows the Stop of the same turn by about 60s; Stop already alerted.
    assert alert.build_alert({"hook_event_name": "Notification", "session_id": "s",
                              "notification_type": "idle_prompt",
                              "message": "Claude is waiting for your input",
                              "transcript_path": _transcript(tmp_path, [])}) is None


def test_one_alert_per_turn_end(alert, tmp_path):
    tp = _transcript(tmp_path, [_user("go"), _assistant(_text("done"))])
    base = {"session_id": "s", "transcript_path": tp, "cwd": "/w/proj"}
    assert alert.build_alert(dict(base, hook_event_name="Stop"), now=1000) == "✅ Done in proj"
    assert alert.build_alert(dict(base, hook_event_name="Notification",
                                  notification_type="idle_prompt"), now=1060) is None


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
                             "cwd": "/Users/me/src/incoming-transmission/",
                             "transcript_path": tp}, now=1000)
    assert out == "✅ Done in incoming-transmission"   # no message content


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


def _done_entry(text, uuid):
    return dict(_assistant(_text(text)), uuid=uuid)


def test_stop_alerts_once_per_turn_end(alert, tmp_path):
    p = {"hook_event_name": "Stop", "session_id": "s4",
         "transcript_path": _transcript(tmp_path, [_user("go"), _done_entry("a", "a1")])}
    assert alert.build_alert(p, now=10_000) is not None
    assert alert.build_alert(p, now=10_500) is None                    # same turn end
    assert alert.build_alert(dict(p, session_id="other"), now=10_005) is not None
    # A later turn end alerts, even one with no new typed prompt (a background
    # task resuming the model).
    p["transcript_path"] = _transcript(tmp_path, [_user("go"), _done_entry("a", "a1"),
                                                  _done_entry("b", "a2")])
    assert alert.build_alert(p, now=10_600) is not None


def test_done_floor_limits_rapid_turns(alert, tmp_path):
    def at(uuid):
        return {"hook_event_name": "Stop", "session_id": "loop",
                "transcript_path": _transcript(tmp_path, [_user("tick"), _done_entry("t", uuid)])}
    assert alert.build_alert(at("t1"), now=1000) is not None
    assert alert.build_alert(at("t2"), now=1060) is None                # inside the floor
    assert alert.build_alert(at("t3"), now=1000 + alert.DONE_FLOOR_SECONDS) is not None


def test_plan_alert_writes_nothing(alert, tmp_path):
    tp = _transcript(tmp_path, [_user("go"), _done_entry("a", "a1")])
    p = {"hook_event_name": "Stop", "session_id": "pure", "transcript_path": tp}
    assert alert.plan_alert(p, now=1)[0].startswith("✅")
    assert alert.plan_alert(p, now=2)[0].startswith("✅")
    assert not os.path.exists(alert.DEBOUNCE_DIR)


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

def _run_main(alert, monkeypatch, payload, thread="2200", token="tok", sent=True,
              nested=False):
    monkeypatch.setattr(alert.bridge_resolve, "resolve", lambda env=None: thread)
    monkeypatch.setattr(alert, "owns_topic", lambda tid: not nested)
    monkeypatch.setattr(alert, "read_host_token", lambda: token)
    monkeypatch.setattr(alert, "read_chat_id", lambda: -100)
    calls = []
    monkeypatch.setattr(alert, "send",
                        lambda tok, chat, tid, text: calls.append((tok, chat, tid, text)) or sent)
    alert.main(stdin=io.StringIO(json.dumps(payload)), env={}, now=5000)
    return calls


ELICIT = {"hook_event_name": "Notification", "notification_type": "elicitation_dialog",
        "message": "waiting", "cwd": "/w/proj"}


def test_main_sends_with_host_token(alert, monkeypatch):
    calls = _run_main(alert, monkeypatch, ELICIT)
    assert calls == [("tok", -100, 2200, "❓ Needs your input in proj")]
    assert not os.path.exists(alert.SPOOL)


def test_main_spools_on_send_failure(alert, monkeypatch):
    _run_main(alert, monkeypatch, ELICIT, sent=False)
    rec = json.loads(Path(alert.SPOOL).read_text())
    assert rec == {"ts": 5000, "thread_id": 2200, "text": "❓ Needs your input in proj"}


def test_main_spools_without_token(alert, monkeypatch):
    calls = _run_main(alert, monkeypatch, ELICIT, token="")
    assert calls == [] and Path(alert.SPOOL).exists()


def test_main_abstains_without_topic(alert, monkeypatch):
    calls = _run_main(alert, monkeypatch, ELICIT, thread=None)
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
    monkeypatch.setattr(router, "_send_alert",
                        lambda chat, text, tid: sent.append((tid, text)) or "ok")
    router.drain_alert_spool(-100, now=1010)
    assert sent == [(7, "hi")]
    assert not router.ALERT_SPOOL.exists()
    assert not list(tmp_path.glob("alert-spool.claim.*"))


def test_drain_requeues_failed_sends(router, monkeypatch, tmp_path):
    _spool(router.ALERT_SPOOL, {"ts": 1000, "thread_id": 7, "text": "a"},
           {"ts": 1001, "thread_id": 8, "text": "b"})
    monkeypatch.setattr(router, "_send_alert",
                        lambda chat, text, tid: "retry" if tid == 8 else "ok")
    router.drain_alert_spool(-100, now=1010)
    left = [json.loads(l) for l in router.ALERT_SPOOL.read_text().splitlines()]
    assert left == [{"ts": 1001, "thread_id": 8, "text": "b"}]   # original ts kept
    assert not list(tmp_path.glob("alert-spool.claim.*"))


def test_append_during_drain_survives(router, monkeypatch, tmp_path):
    # A hook appending while the drain sends lands in a NEW spool, not the claim.
    _spool(router.ALERT_SPOOL, {"ts": 1000, "thread_id": 7, "text": "first"})

    def send(chat, text, tid):
        _spool(router.ALERT_SPOOL, {"ts": 1005, "thread_id": 9, "text": "late"})
        return "ok"

    monkeypatch.setattr(router, "_send_alert", send)
    router.drain_alert_spool(-100, now=1010)
    left = [json.loads(l) for l in router.ALERT_SPOOL.read_text().splitlines()]
    assert left == [{"ts": 1005, "thread_id": 9, "text": "late"}]


def test_drain_picks_up_leftover_claims(router, monkeypatch, tmp_path):
    _spool(tmp_path / "alert-spool.claim.1.2", {"ts": 1000, "thread_id": 7, "text": "crashed"})
    sent = []
    monkeypatch.setattr(router, "_send_alert",
                        lambda chat, text, tid: sent.append(text) or "ok")
    router.drain_alert_spool(-100, now=1010)
    assert sent == ["crashed"] and not list(tmp_path.glob("alert-spool.claim.*"))


def test_drain_without_chat_id_leaves_spool(router, tmp_path):
    _spool(router.ALERT_SPOOL, {"ts": 1000, "thread_id": 7, "text": "x"})
    router.drain_alert_spool(None, now=1010)
    assert router.ALERT_SPOOL.exists()


# --- review follow-ups ----------------------------------------------------------

def test_notification_without_type_does_not_alert(alert):
    assert alert.build_alert({"hook_event_name": "Notification",
                              "message": "Claude needs your permission to use Bash"}) is None


def test_elicitation_alert_debounced(alert, tmp_path):
    p = dict(ELICIT, session_id="s9")
    assert alert.build_alert(p, now=50_000) is not None
    assert alert.build_alert(p, now=50_030) is None
    # Stop keeps its own window.
    stop = {"hook_event_name": "Stop", "session_id": "s9",
            "transcript_path": _transcript(tmp_path, [_user("go")])}
    assert alert.build_alert(stop, now=50_030) is not None


def test_reading_the_send_script_is_not_a_reply(alert, tmp_path):
    tp = _transcript(tmp_path, [_user("look"), _assistant(
        _bash("grep -n foo ~/.telegram-bridge/telegram-send.sh"), _text("found it"))])
    assert alert.build_alert({"hook_event_name": "Stop", "session_id": "g",
                              "transcript_path": tp}, now=1).startswith("✅")


def test_non_numeric_thread_abstains(alert, monkeypatch):
    calls = _run_main(alert, monkeypatch, ELICIT, thread="general")
    assert calls == [] and not os.path.exists(alert.SPOOL)


def test_append_after_rename_goes_to_new_spool(alert, tmp_path, monkeypatch):
    # The router renamed the spool between our open() and write(): the inode check
    # sends the line to a fresh spool, never into the claim.
    spool = Path(alert.SPOOL)
    spool.write_text("")
    claim = tmp_path / "alert-spool.claim.1.1"
    real_flock = alert.fcntl.flock
    renamed = []

    def flock(fd, op):
        if not renamed:
            os.rename(str(spool), str(claim))
            renamed.append(1)
        return real_flock(fd, op)

    monkeypatch.setattr(alert.fcntl, "flock", flock)
    alert.append_spool('{"ts": 1, "thread_id": 7, "text": "x"}\n')
    assert claim.read_text() == ""
    assert json.loads(spool.read_text())["thread_id"] == 7


def test_drain_drops_rejected_and_ancient_alerts(router, monkeypatch, tmp_path):
    now = 200_000
    _spool(router.ALERT_SPOOL,
           {"ts": now - 10, "thread_id": 7, "text": "deleted topic"},
           {"ts": now - 2 * 86400, "thread_id": 8, "text": "ancient"})
    sent = []
    monkeypatch.setattr(router, "_send_alert",
                        lambda chat, text, tid: sent.append(tid) or "drop")
    router.drain_alert_spool(-100, now=now)
    assert sent == [7]                       # ancient one never sent
    assert not router.ALERT_SPOOL.exists()   # dropped, not requeued


def test_send_alert_classifies_errors(router, monkeypatch):
    import urllib.error

    def raise_(code):
        def f(method, params):
            raise urllib.error.HTTPError("u", code, "x", {}, None)
        return f

    monkeypatch.setattr(router, "api_call", raise_(400))
    assert router._send_alert(-100, "t", 7) == "drop"
    monkeypatch.setattr(router, "api_call", raise_(429))
    assert router._send_alert(-100, "t", 7) == "retry"
    monkeypatch.setattr(router, "api_call", raise_(502))
    assert router._send_alert(-100, "t", 7) == "retry"
    monkeypatch.setattr(router, "api_call", lambda m, p: {"ok": True})
    assert router._send_alert(-100, "t", 7) == "ok"


# --- nested claude guard ----------------------------------------------------------

def test_main_abstains_in_nested_claude(alert, monkeypatch):
    calls = _run_main(alert, monkeypatch, ELICIT, nested=True)
    assert calls == [] and not os.path.exists(alert.SPOOL)


def _table(*rows):
    # (pid, ppid, comm)
    return {pid: (ppid, comm) for pid, ppid, comm in rows}


def _reg(tmp_path, tid, claude_pid):
    d = tmp_path / "registry"
    d.mkdir(exist_ok=True)
    (d / ("%d.json" % tid)).write_text(json.dumps({"thread_id": tid, "claude_pid": claude_pid}))
    return str(d)


def test_owns_topic_spawned_claude_is_the_pane_process(alert, tmp_path):
    reg = _reg(tmp_path, 7, 30)
    tree = _table((10, 1, "tmux"), (30, 10, "claude"), (40, 30, "python3"))
    assert alert.owns_topic(7, 40, tree, reg) is True
    child = _table((10, 1, "tmux"), (30, 10, "claude"), (31, 30, "zsh"),
                   (32, 31, "claude"), (40, 32, "python3"))
    assert alert.owns_topic(7, 40, child, reg) is False


def test_owns_topic_shell_wrapped_pane(alert, tmp_path):
    reg = _reg(tmp_path, 7, 20)
    tree = _table((10, 1, "tmux"), (20, 10, "zsh"), (30, 20, "claude"), (40, 30, "python3"))
    assert alert.owns_topic(7, 40, tree, reg) is True
    child = _table((10, 1, "tmux"), (20, 10, "zsh"), (30, 20, "claude"), (31, 30, "zsh"),
                   (32, 31, "claude"), (40, 32, "python3"))
    assert alert.owns_topic(7, 40, child, reg) is False


def test_owns_topic_reparented_child(alert, tmp_path):
    # `nohup claude -p &` whose shell exited: the child hangs off pid 1.
    reg = _reg(tmp_path, 7, 30)
    tree = _table((10, 1, "tmux"), (30, 10, "claude"), (32, 1, "claude"), (40, 32, "python3"))
    assert alert.owns_topic(7, 40, tree, reg) is False
    # Same tree with no registry entry: the structural check can't tell, so it posts.
    assert alert.owns_topic(7, 40, tree, str(tmp_path / "none")) is True


def test_owns_topic_unrecorded_uses_structure(alert, tmp_path):
    none = str(tmp_path / "none")
    top = _table((10, 1, "tmux"), (20, 10, "zsh"), (30, 20, "claude"), (40, 30, "python3"))
    assert alert.owns_topic(7, 40, top, none) is True
    child = _table((10, 1, "tmux"), (30, 10, "claude"), (31, 30, "zsh"),
                   (32, 31, "claude"), (40, 32, "python3"))
    assert alert.owns_topic(7, 40, child, none) is False


def test_owns_topic_lets_alert_through_without_claude(alert, tmp_path):
    # A node install or a failed ps: nothing identifies another owner.
    assert alert.owns_topic(7, 40, _table((40, 1, "node")), str(tmp_path)) is True
    assert alert.owns_topic(7, 40, {}, str(tmp_path)) is True


def test_nested_claude_leaves_no_alert_state(alert, monkeypatch, tmp_path):
    tp = _transcript(tmp_path, [_user("go"), _assistant(_text("x"))])
    _run_main(alert, monkeypatch, {"hook_event_name": "Stop", "session_id": "kid",
                                   "transcript_path": tp}, nested=True)
    assert not os.path.exists(alert.DEBOUNCE_DIR)


def test_session_label_prefers_project_dir(alert, tmp_path):
    tp = _transcript(tmp_path, [_user("go")])
    p = {"hook_event_name": "Stop", "session_id": "lbl", "transcript_path": tp,
         "cwd": "/src/repo/tests"}
    assert alert.build_alert(p, env={"CLAUDE_PROJECT_DIR": "/src/repo"}) == "✅ Done in repo"


def test_missing_sibling_modules_abstain(alert, monkeypatch):
    monkeypatch.setattr(alert, "bridge_resolve", None)
    alert.main(stdin=io.StringIO(json.dumps(ELICIT)), now=1)
    assert not os.path.exists(alert.SPOOL)


# --- spool lock never blocks the hook ------------------------------------------

def test_append_gives_up_when_lock_held(alert, tmp_path):
    import fcntl
    import time
    spool = Path(alert.SPOOL)
    spool.write_text("")
    holder = open(str(spool), "a")
    fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
    try:
        t0 = time.monotonic()
        alert.append_spool("x\n", wait=0.2)
        assert time.monotonic() - t0 < 2
        assert spool.read_text() == ""
    finally:
        holder.close()


def test_append_skips_locked_claim(alert, tmp_path, monkeypatch):
    # The router renamed the spool and holds the claim's lock for its whole drain:
    # the hook reopens a fresh spool instead of waiting on the claim.
    import fcntl
    spool = Path(alert.SPOOL)
    spool.write_text("")
    claim = tmp_path / "alert-spool.claim.1.1"
    holder = []
    real_open = alert.os.open

    def open_then_claim(path, *a):
        fd = real_open(path, *a)
        if not holder:
            os.rename(str(spool), str(claim))
            fh = open(str(claim), "r+")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            holder.append(fh)
        return fd

    monkeypatch.setattr(alert.os, "open", open_then_claim)
    try:
        alert.append_spool("y\n", wait=0.5)
    finally:
        for fh in holder:
            fh.close()
    assert claim.read_text() == "" and spool.read_text() == "y\n"
