# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# Tests for the phone-answer wait policy:
#   bridge_resolve.unattended / wait_timeout  which sessions wait how long
#   permission hook wait loop                 finite deny vs. attended backstop,
#                                             req-matched answers, session gone
#   router taps                               a tap on a request that is no
#                                             longer pending writes nothing
#   AUQ MCP                                   finite message only when finite,
#                                             a newer question supersedes

import asyncio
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

import bridge_resolve  # noqa: E402

KIND_ENV = ("TELEGRAM_BRIDGE_SPAWNED", "CLAUDE_WORKER_KEY",
            "TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "TELEGRAM_BRIDGE_UNATTENDED_WAIT_S",
            "CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in KIND_ENV:
        monkeypatch.delenv(k, raising=False)


def _load(modname, filename):
    spec = importlib.util.spec_from_file_location(modname, RUNTIME / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _leftovers(session_dir):
    """Waiter files left behind; the call markers are meant to outlive the hook."""
    return sorted(f.name for f in session_dir.iterdir()
                  if not f.name.startswith(("perm-fallback-", "perm-approved-")))


# --- policy -----------------------------------------------------------------

def test_attended_defaults_to_backstop_under_seven_days():
    assert not bridge_resolve.unattended({})
    assert bridge_resolve.wait_timeout(1700, env={}) == 7 * 24 * 3600 - 300


def test_attended_zero_means_no_deadline():
    env = {"TELEGRAM_BRIDGE_ATTENDED_WAIT_S": "0"}
    assert bridge_resolve.wait_timeout(1700, env=env) is None


def test_attended_backstop_configurable():
    env = {"TELEGRAM_BRIDGE_ATTENDED_WAIT_S": "3600"}
    assert bridge_resolve.wait_timeout(1700, env=env) == 3600


@pytest.mark.parametrize("marker", ["TELEGRAM_BRIDGE_SPAWNED", "CLAUDE_WORKER_KEY"])
def test_unattended_keeps_default(marker):
    env = {marker: "1", "TELEGRAM_BRIDGE_ATTENDED_WAIT_S": "0"}
    assert bridge_resolve.unattended(env)
    assert bridge_resolve.wait_timeout(1700, env=env) == 1700


@pytest.mark.parametrize("value", ["0", "-5", "junk", ""])
def test_unattended_never_unbounded(value):
    env = {"TELEGRAM_BRIDGE_SPAWNED": "1", "TELEGRAM_BRIDGE_UNATTENDED_WAIT_S": value}
    assert bridge_resolve.wait_timeout(600, env=env) == 600


def test_unattended_override():
    env = {"CLAUDE_WORKER_KEY": "w", "TELEGRAM_BRIDGE_UNATTENDED_WAIT_S": "90"}
    assert bridge_resolve.wait_timeout(1700, env=env) == 90


def test_launcher_pids_are_live_ancestors():
    pids = bridge_resolve.launcher_pids()
    assert pids and pids[0] == os.getppid()
    assert all(bridge_resolve.pid_alive(p) for p in pids)


# --- permission hook --------------------------------------------------------

@pytest.fixture
def hook(tmp_path, monkeypatch):
    """The permission hook wired to a tmp session with Telegram stubbed out.
    Returns (mod, session_dir, reg_file, sent, run)."""
    mod = _load("perm_hook_ut", "telegram-permission-hook.py")
    session_dir = tmp_path / "sessions" / "77"
    session_dir.mkdir(parents=True)
    reg_dir = tmp_path / "registry"
    reg_dir.mkdir()
    reg_file = reg_dir / "77.json"
    reg_file.write_text(json.dumps({"thread_id": "77",
                                    "inbox_path": str(session_dir / "inbox.jsonl")}))
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"chat_id": -100}))
    monkeypatch.setattr(mod, "REGISTRY_DIR", reg_dir)
    monkeypatch.setattr(mod, "STATE_FILE", state)
    monkeypatch.setattr(mod, "PERMISSIONS_FILE", tmp_path / "permissions.json")
    monkeypatch.setattr(mod, "SETTINGS_FILES", (tmp_path / "settings.json",))
    (tmp_path / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"hooks": [{"command": "x/telegram-permission-hook.py", "timeout": 604800}]}]}}))
    monkeypatch.setattr(mod, "POLL_INTERVAL_S", 0.05)
    monkeypatch.setattr(mod.bridge_resolve, "resolve", lambda: "77")
    monkeypatch.setattr(mod.signal, "signal", lambda *a: None)
    sent = []

    def fake_send(tok, chat, thread, text, reply_markup=None):
        sent.append((text, reply_markup))
        return True
    monkeypatch.setattr(mod, "send", fake_send)
    monkeypatch.setenv("TELEGRAM_BRIDGE_BOT_TOKEN", "t")

    def run(capsys, tool_input=None, tool_name="Write"):
        payload = {"tool_name": tool_name,
                   "tool_input": tool_input or {"file_path": "/x", "content": "y"}}
        monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(
            read=lambda *a: json.dumps(payload)))
        monkeypatch.setattr(mod.json, "load", lambda fh: payload)
        with pytest.raises(SystemExit):
            mod.main()
        out = capsys.readouterr().out.strip()
        return json.loads(out)["hookSpecificOutput"] if out else None

    return mod, session_dir, reg_file, sent, run


def _answer_when_pending(session_dir, rec_for_req, delay=0.2):
    """Write perm-answer.json once the hook has posted its pending record."""
    def go():
        pending = session_dir / "perm-pending.json"
        for _ in range(200):
            if pending.exists():
                break
            time.sleep(0.02)
        time.sleep(delay)
        req = json.loads(pending.read_text())["req"]
        for rec in rec_for_req(req):
            (session_dir / "perm-answer.json").write_text(json.dumps(rec))
            time.sleep(0.2)
    t = threading.Thread(target=go, daemon=True)
    t.start()
    return t


def _texts(sent):
    return [t for t, _ in sent]


def test_attended_waits_and_takes_answer(hook, capsys, monkeypatch):
    mod, session_dir, _, sent, run = hook
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0")
    _answer_when_pending(session_dir, lambda req: [{"decision": "allow", "req": req}])
    out = run(capsys)
    assert out["permissionDecision"] == "allow"
    assert "wait for your answer (up to 168h)" in _texts(sent)[0]
    assert not any("timed out" in t for t in _texts(sent))
    assert not (session_dir / "perm-pending.json").exists()


def test_pending_record_and_buttons_carry_req(hook, capsys, monkeypatch):
    mod, session_dir, _, sent, run = hook
    seen = {}

    def answer(req):
        seen["pending"] = json.loads((session_dir / "perm-pending.json").read_text())
        return [{"decision": "deny", "req": req}]
    _answer_when_pending(session_dir, answer)
    assert run(capsys)["permissionDecision"] == "deny"
    pend = seen["pending"]
    assert pend["pid"] == os.getpid()
    buttons = [b["callback_data"] for row in sent[0][1]["inline_keyboard"] for b in row]
    assert all(cb.endswith(":77:" + pend["req"]) for cb in buttons)


def test_foreign_req_answer_ignored(hook, capsys, monkeypatch):
    mod, session_dir, _, sent, run = hook
    _answer_when_pending(session_dir, lambda req: [
        {"decision": "allow", "req": "someone-else"},
        {"decision": "deny", "req": req}])
    assert run(capsys)["permissionDecision"] == "deny"


def test_unattended_times_out_with_deny_and_message(hook, capsys, monkeypatch):
    mod, session_dir, _, sent, run = hook
    monkeypatch.setenv("TELEGRAM_BRIDGE_SPAWNED", "1")
    monkeypatch.setenv("TELEGRAM_BRIDGE_UNATTENDED_WAIT_S", "0.3")
    out = run(capsys)
    assert out["permissionDecision"] == "deny"
    assert "Auto-deny in" in _texts(sent)[0]
    assert _texts(sent)[-1] == "⏱ Approval timed out, denied."
    assert not (session_dir / "perm-pending.json").exists()


def test_worker_is_unattended(hook, capsys, monkeypatch):
    mod, session_dir, _, sent, run = hook
    monkeypatch.setenv("CLAUDE_WORKER_KEY", "w1")
    monkeypatch.setenv("TELEGRAM_BRIDGE_UNATTENDED_WAIT_S", "0.3")
    assert run(capsys)["permissionDecision"] == "deny"


def test_attended_backstop_asks_without_timeout_message(hook, capsys, monkeypatch):
    mod, session_dir, _, sent, run = hook
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0.3")
    assert run(capsys)["permissionDecision"] == "ask"   # Claude Code's own prompt
    assert not any("timed out" in t for t in _texts(sent))
    assert _leftovers(session_dir) == []


def test_risky_bash_backstop_asks(hook, capsys, monkeypatch):
    # Under a Bash(*) allow rule, abstaining would let this run with no prompt;
    # "ask" makes Claude Code prompt regardless (that part is Claude Code's).
    mod, session_dir, _, sent, run = hook
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0.3")
    out = run(capsys, {"command": "git push --force origin main"}, tool_name="Bash")
    assert out is not None and out["permissionDecision"] == "ask"


def test_safe_bash_still_abstains(hook, capsys, monkeypatch):
    mod, session_dir, _, sent, run = hook
    assert run(capsys, {"command": "ls -la"}, tool_name="Bash") is None
    assert sent == []


def test_attended_session_gone_asks(hook, capsys, monkeypatch):
    mod, session_dir, reg_file, sent, run = hook
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0")
    threading.Timer(0.2, reg_file.unlink).start()
    assert run(capsys)["permissionDecision"] == "ask"


@pytest.mark.parametrize("marker", [None, "CLAUDE_WORKER_KEY"])
def test_error_after_gating(hook, capsys, monkeypatch, marker):
    mod, session_dir, _, sent, run = hook
    if marker:
        monkeypatch.setenv(marker, "w")

    def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(mod, "wait_for_answer", boom)
    assert run(capsys)["permissionDecision"] == ("deny" if marker else "ask")


def test_deny_tap_still_denies_when_attended(hook, capsys, monkeypatch):
    mod, session_dir, _, sent, run = hook
    _answer_when_pending(session_dir, lambda req: [{"decision": "deny", "req": req}])
    assert run(capsys)["permissionDecision"] == "deny"


@pytest.mark.parametrize("marker", [None, "TELEGRAM_BRIDGE_SPAWNED", "CLAUDE_WORKER_KEY"])
def test_send_failure(hook, capsys, monkeypatch, marker):
    mod, session_dir, _, sent, run = hook
    if marker:
        monkeypatch.setenv(marker, "1")
    monkeypatch.setattr(mod, "send", lambda *a, **k: False)
    out = run(capsys)
    assert out["permissionDecision"] == ("deny" if marker else "ask")
    assert _leftovers(session_dir) == []


@pytest.mark.parametrize("marker", [None, "CLAUDE_WORKER_KEY"])
def test_missing_chat_id(hook, capsys, monkeypatch, tmp_path, marker):
    mod, session_dir, _, sent, run = hook
    if marker:
        monkeypatch.setenv(marker, "w")
    (tmp_path / "state.json").write_text("{}")
    assert run(capsys)["permissionDecision"] == ("deny" if marker else "ask")


def test_wait_clamped_under_registered_hook_timeout(hook, capsys, monkeypatch, tmp_path):
    mod, session_dir, _, sent, run = hook
    (tmp_path / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Write", "hooks": [{"type": "command", "timeout": 1,
         "command": "~/.telegram-bridge/telegram-permission-hook.py"}]}]}}))
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0")
    t0 = time.monotonic()
    assert run(capsys)["permissionDecision"] == "ask"   # attended clamp
    assert time.monotonic() - t0 < 5
    monkeypatch.setenv("TELEGRAM_BRIDGE_SPAWNED", "1")
    assert run(capsys)["permissionDecision"] == "deny"


@pytest.mark.parametrize("wait,finite,limit,expect", [
    (3600, True, 1800, 1700),        # an override can't outlive the hook
    (1700, True, 604800, 1700),
    (None, False, 604800, 604500),   # no deadline still ends before the hook
    (None, False, None, None),
    (604500, False, 1800, 1500),     # an old 1800s install fails closed
])
def test_clamp_to_hook(wait, finite, limit, expect):
    mod = _load("perm_hook_ut3", "telegram-permission-hook.py")
    assert mod.clamp_to_hook(wait, finite, limit) == expect


def test_hook_timeout_defaults_when_unset(tmp_path, monkeypatch):
    mod = _load("perm_hook_ut4", "telegram-permission-hook.py")
    sf = tmp_path / "s.json"
    sf.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [
        {"command": "/x/telegram-permission-hook.py"}]}]}}))
    monkeypatch.setattr(mod, "SETTINGS_FILES", (sf,))
    assert mod.hook_timeout_s() == 600


def test_per_request_answer_file(hook, capsys, monkeypatch):
    mod, session_dir, _, sent, run = hook

    def go():
        pending = session_dir / "perm-pending.json"
        while not pending.exists():
            time.sleep(0.02)
        req = json.loads(pending.read_text())["req"]
        assert (session_dir / "perm-wait-{}.json".format(req)).exists()
        (session_dir / "perm-answer-{}.json".format(req)).write_text(
            json.dumps({"decision": "allow", "req": req}))
    threading.Thread(target=go, daemon=True).start()
    assert run(capsys)["permissionDecision"] == "allow"
    assert _leftovers(session_dir) == []


def test_unattended_session_gone_denies(hook, capsys, monkeypatch):
    mod, session_dir, reg_file, sent, run = hook
    monkeypatch.setenv("TELEGRAM_BRIDGE_SPAWNED", "1")
    threading.Timer(0.2, reg_file.unlink).start()
    assert run(capsys)["permissionDecision"] == "deny"
    assert not any("timed out" in t for t in _texts(sent))


def test_pending_reasserted_after_another_waiter_removes_it(hook, capsys, monkeypatch):
    mod, session_dir, _, sent, run = hook
    pending = session_dir / "perm-pending.json"

    def answer(req):
        pending.unlink()
        for _ in range(100):
            if pending.exists():
                break
            time.sleep(0.02)
        assert json.loads(pending.read_text())["req"] == req
        return [{"decision": "allow", "req": req}]
    _answer_when_pending(session_dir, answer)
    assert run(capsys)["permissionDecision"] == "allow"


def test_release_keeps_another_waiters_pending(tmp_path):
    mod = _load("perm_hook_ut2", "telegram-permission-hook.py")
    pending = tmp_path / "perm-pending.json"
    pending.write_text(json.dumps({"req": "theirs"}))
    mod.release_pending(pending, "mine")
    assert pending.exists()
    mod.release_pending(pending, "theirs")
    assert not pending.exists()


# --- router taps -------------------------------------------------------------

@pytest.fixture
def router(tmp_path, monkeypatch):
    """The router with Telegram stubbed. Returns (mod, session_dir, toasts, tap)."""
    mod = _load("router_wait_ut", "telegram-router.py")
    session_dir = tmp_path / "sessions" / "77"
    session_dir.mkdir(parents=True)
    reg = {"thread_id": 77, "inbox_path": str(session_dir / "inbox.jsonl"), "cwd": "/w"}
    monkeypatch.setattr(mod, "load_registry", lambda tkey: reg if tkey == "77" else None)
    toasts, cleared = [], []
    monkeypatch.setattr(mod, "answer_callback", lambda cq, text=None: toasts.append(text))
    monkeypatch.setattr(mod, "clear_buttons", lambda c, m: cleared.append(m))
    monkeypatch.setattr(mod, "set_buttons", lambda *a: None)
    monkeypatch.setattr(mod, "send_message", lambda *a, **k: None)
    monkeypatch.setattr(mod, "log", lambda *a: None)

    def tap(data):
        mod.handle_callback({"id": "cq", "from": {"id": 5}, "data": data,
                             "message": {"chat": {"id": -100}, "message_id": 9}},
                            {"allowed_user_id": 5})
    return mod, session_dir, toasts, tap


def _pending(session_dir, name, **rec):
    (session_dir / name).write_text(json.dumps(rec))


def test_perm_tap_matching_req_writes_answer(router):
    mod, session_dir, toasts, tap = router
    _pending(session_dir, "perm-pending.json", req="abc", pid=os.getpid())
    tap("perm:y:77:abc")
    rec = json.loads((session_dir / "perm-answer-abc.json").read_text())
    assert rec["decision"] == "allow" and rec["req"] == "abc"


def test_perm_tap_on_replaced_request_is_refused(router):
    mod, session_dir, toasts, tap = router
    _pending(session_dir, "perm-pending.json", req="new", pid=os.getpid())
    tap("perm:y:77:old")
    assert not (session_dir / "perm-answer.json").exists()
    assert toasts == ["This request is no longer pending"]


def test_perm_tap_on_parallel_live_request_is_accepted(router):
    mod, session_dir, toasts, tap = router
    _pending(session_dir, "perm-pending.json", req="newer", pid=os.getpid())
    _pending(session_dir, "perm-wait-older.json", req="older", pid=os.getpid())
    tap("perm:n:77:older")
    rec = json.loads((session_dir / "perm-answer-older.json").read_text())
    assert rec == {**rec, "decision": "deny", "req": "older"}
    assert not (session_dir / "perm-answer.json").exists()
    toasts.clear()
    tap("perm:ym:77:older")
    assert toasts == ["Answer the newer request first, or tap Approve / Deny"]
    assert json.loads((session_dir / "perm-pending.json").read_text()).get("armed") is None


def test_malformed_qidx_does_not_raise(router):
    mod, session_dir, toasts, tap = router
    tap("auq:77:--1:0:r")
    assert toasts == ["This request is no longer pending"]


def test_perm_tap_after_resolution_is_refused(router):
    mod, session_dir, toasts, tap = router
    tap("perm:n:77:abc")
    tap("perm:ym:77:abc")
    assert not (session_dir / "perm-answer.json").exists()
    assert toasts == ["This request is no longer pending"] * 2


def test_perm_tap_with_dead_waiter_is_refused(router):
    mod, session_dir, toasts, tap = router
    _pending(session_dir, "perm-pending.json", req="abc", pid=2 ** 22 + 12345)
    tap("perm:y:77:abc")
    assert not (session_dir / "perm-answer.json").exists()


def test_legacy_perm_tap_without_req_still_works(router):
    mod, session_dir, toasts, tap = router
    _pending(session_dir, "perm-pending.json", armed=None)
    tap("perm:a:77")
    assert json.loads((session_dir / "perm-answer.json").read_text())["decision"] == "always"


def test_auq_tap_for_earlier_question_is_refused(router):
    mod, session_dir, toasts, tap = router
    _pending(session_dir, "auq-pending.json", req="r", qidx=1, pid=os.getpid(),
             options=["a", "b"], selected=[])
    tap("auq:77:0:1:r")
    assert not (session_dir / "auq-answer.json").exists()
    tap("auq:77:1:1:r")
    assert json.loads((session_dir / "auq-answer.json").read_text())["oidx"] == 1


def test_auq_multi_done_after_question_gone_is_refused(router):
    mod, session_dir, toasts, tap = router
    tap("auqd:77:0:r")
    tap("auqm:77:0:1:r")
    assert not (session_dir / "auq-answer.json").exists()
    assert toasts == ["This request is no longer pending"] * 2


def test_multi_markup_keeps_req(router):
    mod, *_ = router
    markup = mod.auq_multi_markup("77", {"options": ["a"], "qidx": 2, "req": "r"})
    cbs = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
    assert cbs == ["auqm:77:2:0:r", "auqd:77:2:r"]


def test_stale_pending_does_not_capture_typed_replies(router):
    mod, session_dir, *_ = router
    _pending(session_dir, "perm-pending.json", req="abc", pid=2 ** 22 + 12345)
    assert mod.live_pending(session_dir / "perm-pending.json") is None


# --- AUQ MCP ------------------------------------------------------------------

def _install_fake_mcp():
    fastmcp = sys.modules.get("mcp.server.fastmcp")
    if fastmcp is None:
        class FastMCP:
            def __init__(self, *a, **k):
                pass

            def tool(self, *a, **k):
                return lambda fn: fn

            def run(self):
                pass
        mcp_mod = types.ModuleType("mcp")
        server_mod = types.ModuleType("mcp.server")
        fastmcp = types.ModuleType("mcp.server.fastmcp")
        fastmcp.FastMCP = FastMCP
        mcp_mod.server = server_mod
        server_mod.fastmcp = fastmcp
        sys.modules.update({"mcp": mcp_mod, "mcp.server": server_mod,
                            "mcp.server.fastmcp": fastmcp})
    if not hasattr(fastmcp, "Context"):
        fastmcp.Context = type("Context", (), {})


class FakeCtx:
    def __init__(self, progress_token=None):
        self.progress = []
        self.request_context = types.SimpleNamespace(
            meta=types.SimpleNamespace(progressToken=progress_token))

    async def report_progress(self, progress, total=None, message=None):
        self.progress.append(progress)


@pytest.fixture
def auq(tmp_path, monkeypatch):
    _install_fake_mcp()
    mod = _load("auq_mcp_wait_ut", "telegram-auq-mcp.py")
    session_dir = tmp_path / "sessions" / "77"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(mod, "_find_topic", lambda: ("77", str(session_dir)))
    monkeypatch.setattr(mod, "_chat_id", lambda: -100)
    monkeypatch.setattr(mod, "POLL_INTERVAL_S", 0.05)
    sent = []
    monkeypatch.setattr(mod, "_send", lambda tok, chat, thread, text, markup=None:
                        sent.append((text, markup)))
    monkeypatch.setenv("TELEGRAM_BRIDGE_BOT_TOKEN", "t")
    return mod, session_dir, sent


QUESTION = [{"question": "Pick?", "header": "h", "options": [{"label": "A"}, {"label": "B"}]}]


async def _answer_auq(session_dir, rec_fn, delay=0.15):
    pending = session_dir / "auq-pending.json"
    while not pending.exists():
        await asyncio.sleep(0.02)
    await asyncio.sleep(delay)
    p = json.loads(pending.read_text())
    (session_dir / "auq-answer.json").write_text(json.dumps(rec_fn(p)))


def test_auq_attended_answer(auq, monkeypatch):
    mod, session_dir, sent = auq
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0")

    async def go():
        t = asyncio.create_task(_answer_auq(
            session_dir, lambda p: {"oidx": 1, "qidx": 0, "req": p["req"]}))
        r = await mod.AskUserQuestion(QUESTION, FakeCtx())
        await t
        return r
    assert asyncio.run(go()) == {"answers": {"Pick?": "B"}}
    cbs = [b["callback_data"] for row in sent[0][1]["inline_keyboard"] for b in row]
    assert all(cb.count(":") == 4 for cb in cbs)
    assert not (session_dir / "auq-pending.json").exists()


def test_auq_unattended_timeout_messages(auq, monkeypatch):
    mod, session_dir, sent = auq
    monkeypatch.setenv("TELEGRAM_BRIDGE_SPAWNED", "1")
    monkeypatch.setenv("TELEGRAM_BRIDGE_UNATTENDED_WAIT_S", "0.2")
    r = asyncio.run(mod.AskUserQuestion(QUESTION, FakeCtx()))
    assert r["timed_out"] is True
    assert "No answer in" in sent[-1][0]


def test_auq_attended_backstop_is_silent(auq, monkeypatch):
    mod, session_dir, sent = auq
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0.2")
    r = asyncio.run(mod.AskUserQuestion(QUESTION, FakeCtx()))
    assert r["timed_out"] is True
    assert not any("No answer" in t for t, _ in sent)


def test_auq_newer_call_supersedes_older(auq, monkeypatch):
    mod, session_dir, sent = auq
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0")

    async def go():
        first = asyncio.create_task(mod.AskUserQuestion(QUESTION, FakeCtx()))
        await asyncio.sleep(0.15)
        second = asyncio.create_task(mod.AskUserQuestion(QUESTION, FakeCtx()))
        r1 = await first
        await _answer_auq(session_dir, lambda p: {"oidx": 0, "req": p["req"],
                                                  "qidx": p["qidx"]}, delay=0.05)
        r2 = await second
        return r1, r2
    r1, r2 = asyncio.run(go())
    assert r1.get("superseded") is True
    assert r2 == {"answers": {"Pick?": "A"}}


def test_auq_cancel_releases_pending(auq, monkeypatch):
    mod, session_dir, sent = auq
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0")

    async def go():
        t = asyncio.create_task(mod.AskUserQuestion(QUESTION, FakeCtx()))
        await asyncio.sleep(0.15)
        assert (session_dir / "auq-pending.json").exists()
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    asyncio.run(go())
    assert not (session_dir / "auq-pending.json").exists()


def test_auq_reports_progress(auq, monkeypatch):
    mod, session_dir, sent = auq
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0")
    monkeypatch.setattr(mod, "PROGRESS_INTERVAL_S", 0.05)
    ctx = FakeCtx()

    async def go():
        t = asyncio.create_task(_answer_auq(
            session_dir, lambda p: {"oidx": 0, "req": p["req"]}, delay=0.3))
        await mod.AskUserQuestion(QUESTION, ctx)
        await t
    asyncio.run(go())
    assert ctx.progress


def test_auq_idle_cap_without_progress(auq, monkeypatch):
    mod, session_dir, sent = auq
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0")
    monkeypatch.setenv("CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT", "300")   # ms
    r = asyncio.run(mod.AskUserQuestion(QUESTION, FakeCtx()))
    assert r["timed_out"] is True
    assert not (session_dir / "auq-pending.json").exists()


def test_auq_no_idle_cap(auq, monkeypatch):
    mod, *_ = auq
    assert mod._idle_cap_s(FakeCtx(progress_token="p")) is None
    monkeypatch.setenv("CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT", "0")
    assert mod._idle_cap_s(FakeCtx()) is None
    monkeypatch.delenv("CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT")
    assert mod._idle_cap_s(FakeCtx()) == 30 * 60 - 60


def test_auq_deadline_is_per_question(auq, monkeypatch):
    mod, session_dir, sent = auq
    monkeypatch.setenv("TELEGRAM_BRIDGE_SPAWNED", "1")
    monkeypatch.setenv("TELEGRAM_BRIDGE_UNATTENDED_WAIT_S", "0.6")
    two = QUESTION + [{"question": "Again?", "options": [{"label": "X"}]}]

    async def go():
        t = asyncio.create_task(_answer_auq(
            session_dir, lambda p: {"oidx": 0, "qidx": 0, "req": p["req"]}, delay=0.45))
        task = asyncio.create_task(mod.AskUserQuestion(two, FakeCtx()))
        await t
        while json.loads((session_dir / "auq-pending.json").read_text())["qidx"] != 1:
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.3)      # past a shared deadline, inside a fresh one
        p = json.loads((session_dir / "auq-pending.json").read_text())
        (session_dir / "auq-answer.json").write_text(
            json.dumps({"oidx": 0, "qidx": 1, "req": p["req"]}))
        return await task
    assert asyncio.run(go()) == {"answers": {"Pick?": "A", "Again?": "X"}}


def test_hook_timeout_found_in_project_or_default(tmp_path, monkeypatch):
    mod = _load("perm_hook_ut5", "telegram-permission-hook.py")
    monkeypatch.setattr(mod, "SETTINGS_FILES", (tmp_path / "missing.json",))
    assert mod.hook_timeout_s() == 600
    proj = tmp_path / "repo" / ".claude"
    proj.mkdir(parents=True)
    (proj / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [
        {"command": "x/telegram-permission-hook.py", "timeout": 90}]}]}}))
    assert mod.hook_timeout_s(str(tmp_path / "repo")) == 90


def test_sweep_removes_dead_waiters_only(tmp_path):
    mod = _load("perm_hook_ut6", "telegram-permission-hook.py")
    dead = 2 ** 22 + 12345
    (tmp_path / "perm-wait-dead.json").write_text(json.dumps({"req": "dead", "pid": dead}))
    (tmp_path / "perm-answer-dead.json").write_text("{}")
    (tmp_path / "perm-answer-orphan.json").write_text("{}")
    (tmp_path / "perm-wait-live.json").write_text(json.dumps({"req": "live", "pid": os.getpid()}))
    (tmp_path / "perm-answer-live.json").write_text("{}")
    mod.sweep_dead_waiters(tmp_path)
    assert sorted(f.name for f in tmp_path.iterdir()) == [
        "perm-answer-live.json", "perm-wait-live.json"]


def test_stale_pending_from_dead_waiter_is_replaced(hook, capsys, monkeypatch):
    mod, session_dir, _, sent, run = hook
    pending = session_dir / "perm-pending.json"

    def answer(req):
        pending.write_text(json.dumps({"req": "gone", "pid": 2 ** 22 + 12345}))
        for _ in range(100):
            if json.loads(pending.read_text()).get("req") == req:
                break
            time.sleep(0.02)
        assert json.loads(pending.read_text())["req"] == req
        return [{"decision": "allow", "req": req}]
    _answer_when_pending(session_dir, answer)
    assert run(capsys)["permissionDecision"] == "allow"


@pytest.mark.parametrize("marker", [None, "TELEGRAM_BRIDGE_SPAWNED"])
def test_signal_while_waiting_decides(hook, capsys, monkeypatch, marker):
    mod, session_dir, _, sent, run = hook
    if marker:
        monkeypatch.setenv(marker, "1")
    monkeypatch.setenv("TELEGRAM_BRIDGE_ATTENDED_WAIT_S", "0")
    monkeypatch.setattr(mod.time, "sleep", lambda s: mod._exit_on_signal(15, None))
    assert run(capsys)["permissionDecision"] == ("deny" if marker else "ask")
    assert _leftovers(session_dir) == []


def test_always_allow_persist_failure_allows_once(hook, capsys, monkeypatch):
    mod, session_dir, _, sent, run = hook

    def boom(*a):
        raise PermissionError("read-only")
    monkeypatch.setattr(mod, "persist_always_allow", boom)
    _answer_when_pending(session_dir, lambda req: [{"decision": "always", "req": req}])
    assert run(capsys)["permissionDecision"] == "allow"
    assert any("allowed once" in t for t in _texts(sent))


# --- defer posture -----------------------------------------------------------

def _defer(hook):
    mod = hook[0]
    mod.PERMISSIONS_FILE.write_text(json.dumps({"spawned_mode": "defer"}))


@pytest.mark.parametrize("tool_name,tool_input", [
    ("Write", None),
    ("Bash", {"command": "git push --force origin main"}),
    ("mcp__plugin_github_github__merge_pull_request", {"pullNumber": 1}),
])
def test_defer_attended_abstains(hook, capsys, tool_name, tool_input):
    _defer(hook)
    _, _, _, sent, run = hook
    assert run(capsys, tool_input, tool_name=tool_name) is None
    assert sent == []


def test_defer_attended_allows_bridge_auq(hook, capsys):
    _defer(hook)
    mod, _, _, sent, run = hook
    out = run(capsys, {"questions": []}, tool_name=mod.BRIDGE_AUQ_TOOL)
    assert out["permissionDecision"] == "allow"


def test_defer_spawn_still_gates(hook, capsys, monkeypatch):
    _defer(hook)
    _, _, _, sent, run = hook
    monkeypatch.setenv("TELEGRAM_BRIDGE_SPAWNED", "1")
    monkeypatch.setenv("TELEGRAM_BRIDGE_UNATTENDED_WAIT_S", "0.2")
    out = run(capsys)
    assert out["permissionDecision"] == "deny"
    assert sent, "a /new spawn under defer should route the gated call to the phone"


def test_defer_worker_abstains(hook, capsys, monkeypatch):
    # Workers run in auto mode, so abstaining leaves the call to the classifier.
    _defer(hook)
    _, _, _, sent, run = hook
    monkeypatch.setenv("CLAUDE_WORKER_KEY", "w1")
    assert run(capsys) is None
    assert sent == []
