# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# Tests for `telegram-inbox.sh end`: the /end teardown as one allowlistable
# command. Network steps are skipped (no bot token); tmux and rex are fake
# binaries that log their arguments.

import json
import os
import shutil
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "runtime" / "telegram-inbox.sh"


def _fake_bin(path, log):
    path.write_text("#!/bin/sh\necho \"$(basename \"$0\") $*\" >> '{}'\necho fakewin\n".format(log))
    path.chmod(0o755)
    return path


def _setup(tmp_path, thread, kill_old=False):
    home = tmp_path / "home"
    state = home / ".local" / "state" / "telegram-bridge"
    (state / "registry").mkdir(parents=True)
    (state / "registry" / "{}.json".format(thread)).write_text(json.dumps({"thread_id": thread}))
    (state / "state.json").write_text(json.dumps({"chat_id": -100}))
    (home / ".telegram-bridge").mkdir()
    (home / ".telegram-bridge" / "compaction.json").write_text(json.dumps({"kill_old": kill_old}))
    log = tmp_path / "calls.log"
    log.write_text("")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "TELEGRAM_BRIDGE_TMUX": str(_fake_bin(tmp_path / "tmux", log)),
        "TELEGRAM_BRIDGE_REX": str(_fake_bin(tmp_path / "rex", log)),
    }
    return state / "registry" / "{}.json".format(thread), log, env


def _run(thread, env, cwd):
    r = subprocess.run(["bash", str(SCRIPT), "end", str(thread)],
                       capture_output=True, text=True, env=env, cwd=cwd)
    shutil.rmtree(Path("/tmp/claude-telegram/sessions") / str(thread), ignore_errors=True)
    return r


def _thread(suffix):
    return int("98{}{}".format(os.getpid(), suffix))


def test_attached_session_deregisters_without_reaping(tmp_path):
    t = _thread("01")
    reg, log, env = _setup(tmp_path, t)
    env["TMUX_PANE"] = "%5"
    r = _run(t, env, tmp_path)
    assert r.returncode == 0, r.stderr
    assert not reg.exists()
    assert log.read_text() == ""                       # not SPAWNED: terminal left alone
    assert "skipping detach message" in r.stderr       # no token in the test env


def test_spawned_tmux_pane_renamed_and_unbound(tmp_path):
    t = _thread("02")
    reg, log, env = _setup(tmp_path, t)
    env.update(TELEGRAM_BRIDGE_SPAWNED="1", TMUX_PANE="%7")
    r = _run(t, env, tmp_path)
    assert r.returncode == 0, r.stderr
    assert not reg.exists()
    calls = log.read_text()
    assert "tmux set-option -pu -t %7 @telegram_thread_id" in calls
    assert "tmux rename-window -t %7 DEAD - fakewin" in calls
    assert "kill-window" not in calls


def test_spawned_tmux_kill_old(tmp_path):
    t = _thread("03")
    _, log, env = _setup(tmp_path, t, kill_old=True)
    env.update(TELEGRAM_BRIDGE_SPAWNED="1", TMUX_PANE="%7")
    assert _run(t, env, tmp_path).returncode == 0
    assert log.read_text().strip() == "tmux kill-window -t %7"


def test_spawned_rex_block_renamed(tmp_path):
    t = _thread("04")
    reg, log, env = _setup(tmp_path, t)
    env.update(TELEGRAM_BRIDGE_SPAWNED="1", REX_BLOCK="block:abc")
    work = tmp_path / "myrepo"
    work.mkdir()
    r = _run(t, env, work)
    assert r.returncode == 0, r.stderr
    assert not reg.exists()
    assert log.read_text().strip() == "rex block rename block:abc DEAD - myrepo"


def test_spawned_without_window_ids_touches_nothing(tmp_path):
    t = _thread("05")
    reg, log, env = _setup(tmp_path, t)
    env.update(TELEGRAM_BRIDGE_SPAWNED="1", REX_BLOCK="")
    assert _run(t, env, tmp_path).returncode == 0
    assert not reg.exists()
    assert log.read_text() == ""                       # empty block id never reaches rex


def test_non_numeric_thread_rejected(tmp_path):
    r = subprocess.run(["bash", str(SCRIPT), "end", "../x"], capture_output=True, text=True)
    assert r.returncode == 2
