# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# The router dispatches per registry entry: a Rex-bound topic's wake nudge and
# wedge auto-clear go to RexBackend, never to tmux. The backends' terminal calls
# are replaced with recorders.

import importlib.util
from pathlib import Path

RUNTIME = Path(__file__).resolve().parent.parent / "runtime"
BLOCK = "block:01a29add-266e-7806-9910-1b3dd90b6f44"

WEDGE = """\
Do you want to proceed?
❯ 1. Yes
 2. No
Enter to select · Esc to cancel"""


def _load_router():
    spec = importlib.util.spec_from_file_location(
        "telegram_router_rex_ut", RUNTIME / "telegram-router.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stub(mod, monkeypatch, found=BLOCK, screen=""):
    calls = []
    monkeypatch.setattr(mod, "_tmux", lambda *a: calls.append(("tmux",) + a) or "")
    monkeypatch.setattr(mod.REX, "find_session", lambda reg: found)
    monkeypatch.setattr(mod.REX, "send_text", lambda h, t: calls.append(("text", h, t)))
    monkeypatch.setattr(mod.REX, "send_key", lambda h, k: calls.append(("key", h, k)))
    monkeypatch.setattr(mod.REX, "capture", lambda h: screen)
    monkeypatch.setattr(mod, "log", lambda *a, **k: None)
    return calls


def _reg(**extra):
    reg = {"thread_id": 2200, "claude_pid": 700, "pane_id": None,
           "backend": "rex", "rex_block": BLOCK,
           "inbox_path": "/tmp/claude-telegram/sessions/2200/inbox.jsonl"}
    reg.update(extra)
    return reg


def test_backend_for_dispatch():
    mod = _load_router()
    assert mod.backend_for(_reg()) is mod.REX
    assert mod.backend_for({"rex_block": BLOCK}) is mod.REX
    assert mod.backend_for({"pane_id": "%1"}) is mod.TMUX
    assert mod.backend_for({"backend": "screen"}) is None


def test_wake_nudges_rex_block(monkeypatch):
    mod = _load_router()
    calls = _stub(mod, monkeypatch)
    assert mod._nudge_pane(_reg(), "TELEGRAM WAKE 2200: drain", "wake") is True
    assert calls == [("text", BLOCK, "TELEGRAM WAKE 2200: drain")]


def test_wake_skips_when_session_gone(monkeypatch):
    mod = _load_router()
    calls = _stub(mod, monkeypatch, found=None)
    assert mod._nudge_pane(_reg(), "TELEGRAM WAKE", "wake") is False
    assert calls == []


def test_wedge_auto_clear_sends_esc_to_rex(monkeypatch, tmp_path):
    mod = _load_router()
    monkeypatch.setattr(mod, "INBOX_ROOT", tmp_path)
    (tmp_path / "2200").mkdir()
    calls = _stub(mod, monkeypatch, screen=WEDGE)
    monkeypatch.setattr(mod, "inject_inbox_note", lambda *a, **k: None)
    monkeypatch.setattr(mod, "wake_session", lambda r: None)
    monkeypatch.setattr(mod, "send_message", lambda *a, **k: None)
    mod.handle_wedge(_reg(), "2200", chat_id=42, dwell_s=0)   # arms
    mod.handle_wedge(_reg(), "2200", chat_id=42, dwell_s=0)   # acts
    assert ("key", BLOCK, mod.bridge_backend.KEY_ESCAPE) in calls
    assert not [c for c in calls if c[0] == "tmux"]
