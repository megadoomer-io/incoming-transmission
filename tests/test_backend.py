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


# --- RexBackend -------------------------------------------------------------

import json as _json

BLOCK = "block:01a29add-266e-7806-9910-1b3dd90b6f44"


class _P:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout = rc, out


def _rex(replies=None, ppid=None):
    calls = []

    def exec_(*args):
        calls.append(args)
        for key, reply in (replies or {}).items():
            if args[:len(key)] == key:
                return reply
        return _P()

    b = bridge_backend.RexBackend(exec_=exec_, ppid_of=lambda: ppid or {})
    return b, calls


def _process(child=500, last_exit=None):
    return _P(0, _json.dumps({"last_exit": last_exit, "child": {"pid": child},
                              "foreground": {"pid": 700, "name": "claude", "cwd": "/src/p"}}))


def test_rex_never_targets_an_empty_or_foreign_block():
    # rex falls back to the focused block when -b is empty; the backend must not
    # call rex at all then.
    b, calls = _rex()
    b.send_text("", "TELEGRAM WAKE")
    b.send_key(None, bridge_backend.KEY_ESCAPE)
    assert b.capture("") == ""
    assert b.find_session({"rex_block": "", "claude_pid": 1}) is None
    b.send_text("%3", "x")                       # a tmux handle is not a block
    b.kill("")
    assert calls == []


def test_rex_send_text_and_keys():
    b, calls = _rex()
    b.send_text(BLOCK, "-starts with a dash")
    b.send_key(BLOCK, bridge_backend.KEY_ESCAPE)
    assert calls == [("send", "-b", BLOCK, "--", "-starts with a dash"),
                     ("send-key", "-b", BLOCK, "enter"),
                     ("send-key", "-b", BLOCK, "esc")]


def test_rex_capture_reads_only_the_visible_tail():
    screen = "".join("line %d\n" % i for i in range(200))
    total = len(screen.encode())
    replies = {
        ("block", "call", "-b", BLOCK, "size"): _P(0, _json.dumps({"rows": 10, "columns": 20})),
        ("block", "call", "-b", BLOCK, "format"): _P(0, _json.dumps(
            {"content": "l", "id": 7, "total": total})),
    }
    b, calls = _rex(replies)

    def exec_(*args):
        calls.append(args)
        if args[:5] == ("block", "call", "-b", BLOCK, "blob_read"):
            req = _json.loads(args[5])
            return _P(0, _json.dumps({"id": 7, "data": screen.encode()[req["offset"]:].decode(),
                                      "total": total, "eof": True}))
        for key, reply in replies.items():
            if args[:len(key)] == key:
                return reply
        return _P(1, "")

    b._exec_override = exec_
    out = b.capture(BLOCK)
    assert out.splitlines() == ["line %d" % i for i in range(190, 200)]
    fmt = [c for c in calls if c[4] == "format"][0]
    assert _json.loads(fmt[5]) == {"format": "text", "trim": True, "max_bytes": 1}
    assert not [c for c in calls if c[0] == "capture"]      # never the full scrollback


def test_rex_capture_small_output_and_failures():
    small = {("block", "call", "-b", BLOCK, "size"): _P(0, _json.dumps({"rows": 3})),
             ("block", "call", "-b", BLOCK, "format"): _P(0, _json.dumps(
                 {"content": "a\nb\nc\nd\n", "total": 8}))}
    b, _ = _rex(small)
    assert b.capture(BLOCK) == "b\nc\nd\n"
    b, _ = _rex({("block", "call"): _P(1, "")})
    assert b.capture(BLOCK) == ""


def test_rex_send_text_skips_enter_when_send_fails():
    b, calls = _rex({("send",): _P(1, "")})
    b.send_text(BLOCK, "TELEGRAM WAKE")
    assert calls == [("send", "-b", BLOCK, "--", "TELEGRAM WAKE")]


def test_rex_find_session_requires_claude_inside_live_block():
    # claude 700 -> zsh 600 -> block child 500
    ppid = {700: 600, 600: 500, 500: 1}
    b, calls = _rex({("block", "call"): _process(child=500)}, ppid=ppid)
    reg = {"rex_block": BLOCK, "claude_pid": 700}
    assert b.find_session(reg) == BLOCK
    assert calls[0] == ("block", "call", "-b", BLOCK, "process")
    # claude exited, a shell remains: its pid no longer descends from the block
    assert b.find_session({"rex_block": BLOCK, "claude_pid": 999}) is None


def test_rex_find_session_dead_block_or_exited_command():
    b, _ = _rex({("block", "call"): _P(3, "")})          # block not found
    assert b.find_session({"rex_block": BLOCK, "claude_pid": 500}) is None
    b, _ = _rex({("block", "call"): _process(last_exit=0)}, ppid={})
    assert b.find_session({"rex_block": BLOCK, "claude_pid": 500}) is None
    b, _ = _rex({("block", "call"): _P(0, "not json")})
    assert b.find_session({"rex_block": BLOCK, "claude_pid": 500}) is None


def test_rex_describe_and_binding():
    b, _ = _rex({("block", "call"): _process(child=500)})
    assert b.describe(BLOCK) == ("/src/p", "500")
    assert b.set_binding(BLOCK, 1) is True and b.set_binding("", 1) is False
    assert b.list_bindings() == {} and b.list_candidates() == []


def test_rex_kill_closes_block():
    b, calls = _rex()
    b.kill(BLOCK)
    assert calls == [("block", "close", BLOCK)]


def test_rex_exec_disables_autostart(monkeypatch):
    seen = []
    monkeypatch.setattr(bridge_backend.subprocess, "run",
                        lambda argv, **kw: seen.append(argv) or _P())
    bridge_backend.RexBackend(rex_bin="rex").send_key(BLOCK, bridge_backend.KEY_ENTER)
    assert seen == [["rex", "--autostart=false", "send-key", "-b", BLOCK, "enter"]]


def test_default_tmux_prefers_path(monkeypatch):
    monkeypatch.setattr(bridge_backend.os, "access", lambda p, m: p == "/opt/homebrew/bin/tmux")
    monkeypatch.setattr(bridge_backend.shutil, "which", lambda n: "/usr/bin/tmux")
    assert bridge_backend._default_tmux_bin() == "/usr/bin/tmux"


def test_default_tmux_falls_back_to_install_dirs(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge_backend.shutil, "which", lambda n: None)
    monkeypatch.setattr(bridge_backend.os.path, "expanduser", lambda p: str(tmp_path))
    nix = str(tmp_path / ".nix-profile" / "bin" / "tmux")
    monkeypatch.setattr(bridge_backend.os, "access", lambda p, m: p in (nix, "/opt/homebrew/bin/tmux"))
    assert bridge_backend._default_tmux_bin() == nix
    monkeypatch.setattr(bridge_backend.os, "access", lambda p, m: p == "/opt/homebrew/bin/tmux")
    assert bridge_backend._default_tmux_bin() == "/opt/homebrew/bin/tmux"
    monkeypatch.setattr(bridge_backend.os, "access", lambda p, m: False)
    assert bridge_backend._default_tmux_bin() == "tmux"
