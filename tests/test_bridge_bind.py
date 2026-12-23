# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# Tests for bridge_bind — the shared programmatic bind (create topic + stamp pane +
# write registry) used by the router's /attach and the keyboard /telegram self-bind.
# bridge_bind is stdlib + importable by name (pythonpath=["runtime"]); urlopen,
# subprocess, and sleep are stubbed so nothing hits the network or tmux.

import json

import bridge_bind


class _Resp:
    """Minimal file-like for json.load (the code does json.load(urlopen(...)))."""
    def __init__(self, payload):
        self._p = json.dumps(payload)

    def read(self, *a):
        return self._p


# --- create_forum_topic ----------------------------------------------------

def test_create_forum_topic_returns_thread_id(monkeypatch):
    monkeypatch.setattr(bridge_bind.urllib.request, "urlopen",
                        lambda req, timeout=None: _Resp({"ok": True, "result": {"message_thread_id": 777}}))
    assert bridge_bind.create_forum_topic("tok", 123, "repo@main") == 777


def test_create_forum_topic_retries_then_none(monkeypatch):
    calls = []

    def boom(req, timeout=None):
        calls.append(1)
        raise OSError("network down")

    monkeypatch.setattr(bridge_bind.urllib.request, "urlopen", boom)
    assert bridge_bind.create_forum_topic("tok", 1, "x", retries=3, sleep=lambda *_: None) is None
    assert len(calls) == 3                       # exhausted all retries


def test_create_forum_topic_not_ok_returns_none(monkeypatch):
    monkeypatch.setattr(bridge_bind.urllib.request, "urlopen",
                        lambda req, timeout=None: _Resp({"ok": False, "description": "boom"}))
    assert bridge_bind.create_forum_topic("tok", 1, "x", retries=2, sleep=lambda *_: None) is None


# --- write_registry_entry --------------------------------------------------

def test_write_registry_entry_shape_and_roundtrip(tmp_path):
    reg = tmp_path / "registry"
    entry = bridge_bind.write_registry_entry(
        555, pane_id="%3", claude_pid="999", cwd="/x", spawned=True, registry_dir=str(reg))
    assert entry["thread_id"] == 555
    assert entry["pane_id"] == "%3"
    assert entry["claude_pid"] == 999            # coerced to int
    assert entry["cwd"] == "/x"
    assert entry["spawned"] is True
    assert entry["transcript_path"] == ""        # router backfills it
    assert entry["inbox_path"].endswith("/sessions/555/inbox.jsonl")
    on_disk = json.loads((reg / "555.json").read_text())
    assert on_disk == entry


def test_write_registry_entry_defaults(tmp_path):
    reg = tmp_path / "registry"
    entry = bridge_bind.write_registry_entry(42, pane_id="%9", cwd="/c", registry_dir=str(reg))
    assert entry["spawned"] is False             # default = adopt
    assert entry["claude_pid"] is None           # none given


# --- stamp_pane ------------------------------------------------------------

def test_stamp_pane_issues_set_option(monkeypatch):
    calls = []
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,1,0")
    monkeypatch.setattr(bridge_bind.subprocess, "run",
                        lambda argv, **kw: calls.append(argv))
    assert bridge_bind.stamp_pane("%5", 2103, tmux_bin="tmux") is True
    assert calls == [["tmux", "set-option", "-p", "-t", "%5", "@telegram_thread_id", "2103"]]


def test_tmux_argv_inside_pane_follows_tmux_env(monkeypatch):
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/codeman,1,0")
    assert bridge_bind.tmux_argv("tmux", socket="other") == ["tmux"]


def test_tmux_argv_outside_tmux_names_socket(monkeypatch):
    monkeypatch.delenv("TMUX", raising=False)
    assert bridge_bind.tmux_argv("tmux", socket="codeman") == ["tmux", "-L", "codeman"]
    assert bridge_bind.tmux_argv("tmux") == ["tmux", "-L", bridge_bind.TMUX_SOCKET]


def test_stamp_pane_empty_pane_is_noop(monkeypatch):
    calls = []
    monkeypatch.setattr(bridge_bind.subprocess, "run", lambda argv, **kw: calls.append(argv))
    assert bridge_bind.stamp_pane("", 2103) is False
    assert calls == []                           # nothing to stamp


# --- bind_pane (orchestration) ---------------------------------------------

def test_bind_pane_happy_path(monkeypatch, tmp_path):
    reg = tmp_path / "registry"
    stamped = []
    monkeypatch.setattr(bridge_bind, "create_forum_topic", lambda *a, **k: 2164)
    monkeypatch.setattr(bridge_bind, "stamp_pane", lambda p, t, **k: stamped.append((p, t)))
    tid = bridge_bind.bind_pane("tok", -100, "%7", "/repo", claude_pid="55",
                                name="repo@main", spawned=False, registry_dir=str(reg))
    assert tid == 2164
    assert stamped == [("%7", 2164)]             # pane stamped with the new tid
    entry = json.loads((reg / "2164.json").read_text())
    assert entry["pane_id"] == "%7" and entry["claude_pid"] == 55 and entry["spawned"] is False


def test_bind_pane_no_topic_no_halfbind(monkeypatch, tmp_path):
    reg = tmp_path / "registry"
    wrote = []
    monkeypatch.setattr(bridge_bind, "create_forum_topic", lambda *a, **k: None)
    monkeypatch.setattr(bridge_bind, "stamp_pane", lambda *a, **k: wrote.append("stamp"))
    monkeypatch.setattr(bridge_bind, "write_registry_entry", lambda *a, **k: wrote.append("reg"))
    tid = bridge_bind.bind_pane("tok", -100, "%7", "/repo", registry_dir=str(reg))
    assert tid is None
    assert wrote == []                           # topic failed -> nothing stamped or written


# --- Rex block binding (outside tmux) ----------------------------------------

BLOCK = "block:01a29add-266e-7806-9910-1b3dd90b6f44"


def test_write_registry_entry_records_rex_block(tmp_path):
    reg = tmp_path / "registry"
    entry = bridge_bind.write_registry_entry(
        600, pane_id=None, claude_pid="321", rex_block=BLOCK, registry_dir=str(reg))
    assert entry["rex_block"] == BLOCK and entry["pane_id"] is None
    assert json.loads((reg / "600.json").read_text())["rex_block"] == BLOCK


def test_write_registry_entry_omits_rex_block_when_unset(tmp_path):
    entry = bridge_bind.write_registry_entry(601, pane_id="%3", registry_dir=str(tmp_path))
    assert "rex_block" not in entry


def test_bind_pane_rex_block_skips_stamp(monkeypatch, tmp_path):
    reg = tmp_path / "registry"
    stamp_calls = []
    monkeypatch.setattr(bridge_bind, "create_forum_topic", lambda *a, **k: 2200)
    monkeypatch.setattr(bridge_bind.subprocess, "run",
                        lambda argv, **kw: stamp_calls.append(argv))
    tid = bridge_bind.bind_pane("tok", -100, "", "/repo", claude_pid="321",
                                rex_block=BLOCK, registry_dir=str(reg))
    assert tid == 2200
    assert stamp_calls == []                     # no pane -> no tmux call
    entry = json.loads((reg / "2200.json").read_text())
    assert entry["rex_block"] == BLOCK and entry["claude_pid"] == 321


def test_find_claude_ancestor_walks_up():
    table = {
        900: (800, "python3"),       # bind-self
        800: (700, "zsh"),           # Bash tool shell
        700: (600, "claude"),        # the session
        600: (1, "zsh"),             # Rex block shell
    }
    assert bridge_bind.find_claude_ancestor(900, table) == 700


def test_find_claude_ancestor_none_when_absent():
    table = {900: (800, "python3"), 800: (1, "zsh")}
    assert bridge_bind.find_claude_ancestor(900, table) is None
    assert bridge_bind.find_claude_ancestor(42, {}) is None


def _self_bind_env(monkeypatch, tmp_path, **env):
    monkeypatch.setattr(bridge_bind, "STATE_DIR", str(tmp_path))
    (tmp_path / "state.json").write_text(json.dumps({"chat_id": -100}))
    for k in ("TMUX", "TMUX_PANE", "REX_BLOCK"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TELEGRAM_BRIDGE_BOT_TOKEN", "tok")
    monkeypatch.setenv("PWD", str(tmp_path))
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def test_self_bind_in_rex_block_records_block(monkeypatch, tmp_path, capsys):
    _self_bind_env(monkeypatch, tmp_path, REX_BLOCK=BLOCK)
    got = {}
    monkeypatch.setattr(bridge_bind, "find_claude_ancestor", lambda pid: 4321)
    monkeypatch.setattr(bridge_bind, "bind_pane",
                        lambda *a, **k: got.update(args=a, kw=k) or 2200)
    monkeypatch.setattr(bridge_bind.subprocess, "run",
                        lambda argv, **kw: type("R", (), {"stdout": "main\n"})())
    assert bridge_bind._self_bind_main() == 0
    assert capsys.readouterr().out == "2200\n"
    assert got["args"][2] == ""                  # no pane
    assert got["kw"]["rex_block"] == BLOCK
    assert got["kw"]["claude_pid"] == "4321"


def test_self_bind_in_tmux_inside_rex_uses_pane(monkeypatch, tmp_path):
    # tmux inside a Rex block: $REX_BLOCK is inherited by every pane, so it must
    # not be recorded; the pane is the session key.
    _self_bind_env(monkeypatch, tmp_path, TMUX_PANE="%7", REX_BLOCK=BLOCK)
    got = {}
    monkeypatch.setattr(bridge_bind, "bind_pane",
                        lambda *a, **k: got.update(args=a, kw=k) or 2201)
    monkeypatch.setattr(bridge_bind.subprocess, "run",
                        lambda argv, **kw: type("R", (), {"stdout": "55\n"})())
    assert bridge_bind._self_bind_main() == 0
    assert got["args"][2] == "%7"
    assert got["kw"]["rex_block"] is None


def test_self_bind_outside_tmux_and_rex_refuses(monkeypatch, tmp_path, capsys):
    _self_bind_env(monkeypatch, tmp_path)
    monkeypatch.setattr(bridge_bind, "bind_pane",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("bound")))
    assert bridge_bind._self_bind_main() == 1
    assert "Rex block" in capsys.readouterr().err


def test_self_bind_in_rex_block_without_claude_pid_refuses(monkeypatch, tmp_path, capsys):
    _self_bind_env(monkeypatch, tmp_path, REX_BLOCK=BLOCK)
    monkeypatch.setattr(bridge_bind, "find_claude_ancestor", lambda pid: None)
    monkeypatch.setattr(bridge_bind, "bind_pane",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("bound")))
    monkeypatch.setattr(bridge_bind.subprocess, "run",
                        lambda argv, **kw: type("R", (), {"stdout": "main\n"})())
    assert bridge_bind._self_bind_main() == 1
    assert "claude" in capsys.readouterr().err
