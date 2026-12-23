# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# telegram-spawn.sh's Rex path: the session opens as a Rex block, the registry
# records rex_block and the block's child pid, and nothing calls tmux. Uses the
# --attach (rollover) path so no Telegram call is made; rex, claude and the env
# wrapper are stubs that log their argv.

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SPAWN = REPO / "runtime" / "telegram-spawn.sh"
BLOCK = "block:01a2a04e-50ad-7952-b5fb-ba4990b481f5"

pytestmark = pytest.mark.skipif(shutil.which("zsh") is None, reason="spawn.sh needs zsh")

_FAKE_REX = """#!/usr/bin/env bash
echo "$@" >> "$FAKE_REX_LOG"
[ "$1" = --autostart=false ] && shift
case "$1" in
  run)   echo '{"window_id": "window:w1", "block_ids": ["%s"], "revision": 1}' ;;
  block) echo '{"last_exit": null, "child": {"pid": 4343}}' ;;
esac
exit 0
""" % BLOCK

_FAKE_TMUX = """#!/usr/bin/env bash
echo "$@" >> "$FAKE_TMUX_LOG"
exit 0
"""


def _setup(tmp_path, prior_entry):
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    state = tmp_path / "state"
    (state / "registry").mkdir(parents=True)
    (state / "state.json").write_text(json.dumps({"chat_id": -100123}))
    if prior_entry is not None:
        (state / "registry" / "9001.json").write_text(json.dumps(prior_entry))
    for name, body in (("rex", _FAKE_REX), ("tmux", _FAKE_TMUX),
                       ("claude", "#!/usr/bin/env bash\n")):
        f = tmp_path / name
        f.write_text(body)
        f.chmod(0o755)
    wrapper = home / "bin" / "with-env-layer"
    wrapper.write_text("#!/usr/bin/env bash\nexec \"$@\"\n")
    wrapper.chmod(0o755)
    workdir = tmp_path / "work"
    workdir.mkdir()
    env = {k: v for k, v in os.environ.items()
           if k not in ("TELEGRAM_BRIDGE_SPAWN_BACKEND", "TELEGRAM_BRIDGE_REX_WRAPPER")}
    env.update(
        HOME=str(home),
        TELEGRAM_BRIDGE_STATE_DIR=str(state),
        TELEGRAM_BRIDGE_TMUX=str(tmp_path / "tmux"),
        TELEGRAM_BRIDGE_REX=str(tmp_path / "rex"),
        TELEGRAM_BRIDGE_CLAUDE=str(tmp_path / "claude"),
        TELEGRAM_BRIDGE_BOT_TOKEN="testtoken",
        FAKE_REX_LOG=str(tmp_path / "rex.log"),
        FAKE_TMUX_LOG=str(tmp_path / "tmux.log"),
    )
    return env, state, workdir


def _spawn(env, workdir):
    return subprocess.run(
        ["bash", str(SPAWN), "--attach", "9001", "--restore", "/dev/null", str(workdir)],
        capture_output=True, text=True, env=env, timeout=60)


def test_rollover_of_rex_session_spawns_rex_block(tmp_path):
    env, state, workdir = _setup(
        tmp_path, {"thread_id": 9001, "spawned": True, "backend": "rex",
                   "rex_block": "block:old"})
    r = _spawn(env, workdir)
    assert r.returncode == 0, r.stderr
    assert BLOCK in r.stdout

    reg = json.loads((state / "registry" / "9001.json").read_text())
    assert reg["backend"] == "rex"
    assert reg["rex_block"] == BLOCK
    assert reg["claude_pid"] == 4343
    assert reg["pane_id"] is None

    rexlog = (tmp_path / "rex.log").read_text()
    assert ("--autostart=false run --json --focus=false --shell=none --label tg-work -c "
            + str(workdir)) in rexlog
    assert str(Path(env["HOME"]) / "bin" / "with-env-layer") + " /bin/sh -c" in rexlog
    assert "TMUX|TMUX_PANE" in rexlog                    # child strips pane identity
    assert "telegram-spawn /usr/bin/env" in rexlog
    assert "TELEGRAM_BRIDGE_THREAD_ID=9001" in rexlog
    assert "--autostart=false block call -b " + BLOCK + " process" in rexlog
    assert not (tmp_path / "tmux.log").exists()       # no tmux call at all


def test_backend_env_applies_without_a_registry_entry(tmp_path):
    # The /new case (no prior entry): TELEGRAM_BRIDGE_SPAWN_BACKEND decides.
    env, state, workdir = _setup(tmp_path, None)
    env.update(TELEGRAM_BRIDGE_SPAWN_BACKEND="rex", TELEGRAM_BRIDGE_REX_SESSION="work",
               TELEGRAM_BRIDGE_REX_WRAPPER="")
    r = _spawn(env, workdir)
    assert r.returncode == 0, r.stderr
    rexlog = (tmp_path / "rex.log").read_text()
    assert " -s work -- /bin/sh -c" in rexlog            # session flag, no wrapper
    reg = json.loads((state / "registry" / "9001.json").read_text())
    assert reg["rex_block"] == BLOCK


def test_rollover_of_tmux_session_stays_tmux(tmp_path):
    env, state, workdir = _setup(tmp_path, {"thread_id": 9001, "pane_id": "%1"})
    _spawn(env, workdir)
    assert not (tmp_path / "rex.log").exists()
    assert (tmp_path / "tmux.log").exists()


def test_unknown_backend_is_refused(tmp_path):
    env, _, workdir = _setup(tmp_path, None)
    env["TELEGRAM_BRIDGE_SPAWN_BACKEND"] = "screen"
    r = _spawn(env, workdir)
    assert r.returncode == 1 and "unknown backend" in r.stderr


def test_rex_run_without_block_id_fails_cleanly(tmp_path):
    env, state, workdir = _setup(
        tmp_path, {"thread_id": 9001, "backend": "rex", "rex_block": "block:old"})
    (tmp_path / "rex").write_text("#!/usr/bin/env bash\necho '{}'\n")
    r = _spawn(env, workdir)
    assert r.returncode == 1 and "no block id" in r.stderr
    reg = json.loads((state / "registry" / "9001.json").read_text())
    assert reg["rex_block"] == "block:old"               # registry untouched


def test_rollover_ignores_inherited_backend_env(tmp_path):
    # A tmux session's rollover stays tmux even if the shell exported rex.
    env, _, workdir = _setup(tmp_path, {"thread_id": 9001, "backend": "tmux", "pane_id": "%1"})
    env["TELEGRAM_BRIDGE_SPAWN_BACKEND"] = "rex"
    _spawn(env, workdir)
    assert not (tmp_path / "rex.log").exists()


def test_missing_child_pid_warns(tmp_path):
    env, state, workdir = _setup(
        tmp_path, {"thread_id": 9001, "backend": "rex", "rex_block": "block:old"})
    (tmp_path / "rex").write_text(_FAKE_REX.replace('"child": {"pid": 4343}', '"child": null'))
    r = _spawn(env, workdir)
    assert r.returncode == 0 and "no process in Rex block" in r.stderr
    assert json.loads((state / "registry" / "9001.json").read_text())["claude_pid"] is None
