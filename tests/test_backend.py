# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# Tests for bridge_backend: the tmux implementation's argv for each interface
# method, its output parsing, and which backend a registry entry belongs to. A
# recording `run` stands in for tmux.

import bridge_backend


class _Rec:
    """A fake tmux runner: records argv, replies from a {first-arg: stdout} map."""
    def __init__(self, replies=None):
        self.calls = []
        self.replies = replies or {}

    def __call__(self, *args):
        self.calls.append(args)
        return self.replies.get(args[0], "")


def _tmux(replies=None, **kw):
    rec = _Rec(replies)
    return bridge_backend.TmuxBackend(run=rec, session="claude", **kw), rec


def test_backend_name_defaults():
    assert bridge_backend.backend_name({}) == "tmux"
    assert bridge_backend.backend_name({"pane_id": "%1"}) == "tmux"
    assert bridge_backend.backend_name({"rex_block": "block:a"}) == "rex"
    assert bridge_backend.backend_name({"backend": "tmux", "rex_block": "block:a"}) == "tmux"
    assert bridge_backend.backend_name(None) == "tmux"


def test_send_text_types_literally_then_enter():
    b, rec = _tmux()
    b.send_text("%3", "hello world")
    assert rec.calls == [("send-keys", "-t", "%3", "-l", "hello world"),
                         ("send-keys", "-t", "%3", "Enter")]


def test_send_key_maps_neutral_names():
    b, rec = _tmux()
    b.send_key("%3", bridge_backend.KEY_ESCAPE)
    assert rec.calls == [("send-keys", "-t", "%3", "Escape")]


def test_capture_and_describe():
    def run(*args):
        return {"capture-pane": "screen\n",
                "#{pane_current_path}": "/src/proj\n",
                "#{pane_pid}": " 42\n"}.get(args[0] if args[0] == "capture-pane" else args[-1], "")
    b = bridge_backend.TmuxBackend(run=run)
    assert b.capture("%3") == "screen\n"
    assert b.describe("%3") == ("/src/proj", "42")
    assert b.describe_pid("%3") == "42"


def test_own_server_runs_bare_binary_and_checks_exit(monkeypatch):
    calls = []

    class P:
        def __init__(self, rc, out):
            self.returncode, self.stdout = rc, out

    replies = [P(0, "2103\n"), P(1, "stale\n")]
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(bridge_backend.subprocess, "run",
                        lambda argv, **kw: calls.append(argv) or replies.pop(0))
    b = bridge_backend.TmuxBackend(tmux_bin="tmux", socket="other", own_server=True)
    assert b.get_binding("%3") == "2103"
    assert b.get_binding("%3") == ""              # non-zero exit -> unbound
    assert calls[0][:2] == ["tmux", "display-message"]   # no -L other


def test_binding_roundtrip_argv():
    b, rec = _tmux({"display-message": "2103\n"})
    assert b.get_binding("%3") == "2103"
    assert b.get_binding("") == ""
    assert b.set_binding("%3", 2103) is True
    assert b.set_binding("", 2103) is False
    b.clear_binding("%3")
    assert rec.calls == [
        ("display-message", "-p", "-t", "%3", "#{@telegram_thread_id}"),
        ("set-option", "-p", "-t", "%3", "@telegram_thread_id", "2103"),
        ("set-option", "-pu", "-t", "%3", "@telegram_thread_id"),
    ]


def test_list_bindings_parses_all_sessions():
    b, rec = _tmux({"list-panes": "%1\t2103\n%2\t\nbad line\n"})
    assert b.list_bindings() == {"%1": "2103", "%2": ""}
    assert rec.calls[0][:2] == ("list-panes", "-a")


def test_list_candidates_keeps_claude_panes():
    out = ("%1\t0\tzsh\tzsh\t/a\n"
           "%2\t1\tproj\tclaude\t/src/proj\n"
           "%3\t2\ttg-x\tClaude\t/src/x\n"
           "short\tline\n")
    b, rec = _tmux({"list-panes": out})
    assert b.list_candidates() == [("%2", "1", "proj", "/src/proj"),
                                   ("%3", "2", "tg-x", "/src/x")]
    assert rec.calls[0][:4] == ("list-panes", "-s", "-t", "=claude")


def test_find_session_uses_injected_finder():
    b, _ = _tmux(pane_for_pid=lambda pid: "%9" if pid == 55 else None)
    assert b.find_session({"claude_pid": 55}) == "%9"
    assert b.find_session({"claude_pid": 56}) is None
    assert b.find_session({"claude_pid": None}) is None


def test_locate_pid_walks_up(monkeypatch):
    b, _ = _tmux({"list-panes": "%4\t100\n%5\t200\n"})
    monkeypatch.setattr(bridge_backend, "ppid_map", lambda: {300: 250, 250: 200, 200: 1})
    assert b.locate_pid(300) == "%5"
    assert b.locate_pid(999) is None


def test_kill_targets_window():
    b, rec = _tmux()
    b.kill("@7")
    assert rec.calls == [("kill-window", "-t", "@7")]


def test_unrunnable_tmux_reports_false(monkeypatch):
    def boom(*a, **k):
        raise OSError("no tmux")
    monkeypatch.setattr(bridge_backend.subprocess, "run", boom)
    b = bridge_backend.TmuxBackend(tmux_bin="/nonexistent/tmux")
    assert b.run("list-panes") is None
    assert b.set_binding("%1", 1) is False
    assert b.capture("%1") == ""
