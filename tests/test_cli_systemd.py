# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# Tests for bin/telegram-bridge's OS branch: on Linux it renders the systemd
# --user unit and drives systemctl; on macOS it still drives launchctl. Fake
# uname/systemctl/launchctl on PATH record their argv; no service is touched.

import importlib.util
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "bin" / "telegram-bridge"
UNIT = ROOT / "runtime" / "telegram-bridge.service"
TOKEN = "123456:ABC-def"


def _fake(bindir, name, body):
    p = bindir / name
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(0o755)


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    (home / ".telegram-bridge").mkdir(parents=True)
    (home / ".telegram-bridge" / "telegram-bridge.service").write_text(UNIT.read_text())
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls"
    # is-active reports whatever the "active" marker says; everything is logged.
    _fake(bindir, "systemctl",
          'echo "systemctl $*" >> "{c}"\n'
          'case "$*" in\n'
          '  *is-active*) [ -f "{m}" ] ;;\n'
          '  *"show -p MainPID"*) echo 4242 ;;\n'
          '  *"show -p ActiveState"*) echo activating ;;\n'
          '  *"show -p SubState"*) echo auto-restart ;;\n'
          '  *"enable --now"*) touch "{m}" ;;\n'
          '  *"disable --now"*) rm -f "{m}" ;;\n'
          'esac\n'.format(c=calls, m=tmp_path / "active"))
    _fake(bindir, "launchctl", 'echo "launchctl $*" >> "{}"\nexit 1\n'.format(calls))
    _fake(bindir, "tmux", "exit 0\n")
    _fake(bindir, "claude", "exit 0\n")
    # The CLI reads state.json through `uv run python`; forward to the real uv.
    real_uv = shutil.which("uv")
    _fake(bindir, "uv", 'exec "{}" "$@"\n'.format(real_uv) if real_uv else "exit 1\n")
    e = {k: v for k, v in os.environ.items()
         if not k.startswith(("TELEGRAM_BRIDGE_", "XDG_"))}
    e.update(HOME=str(home), PATH="{}:{}".format(bindir, e["PATH"]),
             TELEGRAM_BRIDGE_ALLOWED_USERNAME="owner")
    return {"home": home, "bin": bindir, "calls": calls, "env": e, "tmp": tmp_path}


def _os(env, name):
    _fake(env["bin"], "uname", "echo {}\n".format(name))


def _bare_path(env):
    """PATH with the fakes and the CLI's own tools, but no tmux or claude, even
    on a host that has them in /usr/bin."""
    import shutil
    for name in ("tmux", "claude"):
        (env["bin"] / name).unlink()
    tools = env["tmp"] / "tools"
    tools.mkdir(exist_ok=True)
    for name in ("bash", "sh", "sed", "grep", "chmod", "mkdir", "dirname", "rm", "cat", "awk",
                 "find", "wc", "tr", "id", "seq", "sleep", "env", "touch", "umask"):
        found = shutil.which(name)
        if found and not (tools / name).exists():
            (tools / name).symlink_to(found)
    return "{}:{}".format(env["bin"], tools)


def _exe(env, name):
    d = env["tmp"] / "opt"
    d.mkdir(exist_ok=True)
    _fake(d, name, "exit 0\n")
    return str(d / name)


def _run(env, *args, **extra):
    e = dict(env["env"], **extra)
    return subprocess.run([str(CLI), *args], env=e, text=True,
                          capture_output=True, timeout=30)


def _calls(env):
    return env["calls"].read_text().splitlines() if env["calls"].exists() else []


def _unit_dest(env):
    return env["home"] / ".config" / "systemd" / "user" / "telegram-bridge.service"


def test_linux_start_renders_unit_and_enables(env):
    _os(env, "Linux")
    r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN,
             TELEGRAM_BRIDGE_SPAWN_BACKEND="rex")
    assert r.returncode == 0, r.stderr
    unit = _unit_dest(env).read_text()
    home = str(env["home"])
    uv = env["bin"] / "uv"
    assert "ExecStart={} run --script --quiet {}/.telegram-bridge/telegram-router.py".format(
        uv, home) in unit
    assert 'Environment="TELEGRAM_BRIDGE_UV={}"'.format(uv) in unit
    assert "EnvironmentFile={}/.telegram-bridge/bridge.env".format(home) in unit
    assert 'Environment="REX_AUTOSTART=0"' in unit
    assert 'Environment="TELEGRAM_BRIDGE_SPAWN_BACKEND=rex"' in unit
    assert 'Environment="TELEGRAM_BRIDGE_TMUX={}"'.format(env["bin"] / "tmux") in unit
    assert "__" not in unit and TOKEN not in unit
    assert 'Environment="TELEGRAM_BRIDGE_CLAUDE={}"'.format(env["bin"] / "claude") in unit
    assert _calls(env)[-2:] == ["systemctl --user daemon-reload",
                                "systemctl --user enable --now telegram-bridge.service"]
    assert not any(c.startswith("launchctl") for c in _calls(env))


def test_linux_start_seeds_env_file_0600(env):
    _os(env, "Linux")
    assert _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN).returncode == 0
    ef = env["home"] / ".telegram-bridge" / "bridge.env"
    assert ef.read_text() == "TELEGRAM_BRIDGE_BOT_TOKEN={}\n".format(TOKEN)
    assert stat.S_IMODE(ef.stat().st_mode) == 0o600


def test_linux_env_file_wins_over_shell_token(env):
    _os(env, "Linux")
    ef = env["home"] / ".telegram-bridge" / "bridge.env"
    ef.write_text("TELEGRAM_BRIDGE_BOT_TOKEN=999:host\n")
    ef.chmod(0o644)
    r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN)
    assert r.returncode == 0, r.stderr
    assert "differs and is ignored" in r.stdout
    assert ef.read_text() == "TELEGRAM_BRIDGE_BOT_TOKEN=999:host\n"
    assert stat.S_IMODE(ef.stat().st_mode) == 0o600


def test_linux_start_without_token_fails(env):
    _os(env, "Linux")
    r = _run(env, "start")
    assert r.returncode != 0
    assert "no bot token" in r.stderr
    assert not _unit_dest(env).exists()
    assert _calls(env) == ["systemctl --user is-active --quiet telegram-bridge.service"]


def test_linux_stop_disables_and_removes_unit(env):
    _os(env, "Linux")
    assert _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN).returncode == 0
    r = _run(env, "stop")
    assert r.returncode == 0, r.stderr
    assert not _unit_dest(env).exists()
    assert _calls(env)[-2:] == ["systemctl --user disable --now telegram-bridge.service",
                                "systemctl --user daemon-reload"]


def test_linux_status_reports_pid(env):
    _os(env, "Linux")
    assert _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN).returncode == 0
    r = _run(env, "status")
    assert r.returncode == 0, r.stderr
    assert "Status: running (PID: 4242)" in r.stdout
    assert "owner:   @owner" in r.stdout


def test_alert_hook_reads_linux_env_file(env):
    spec = importlib.util.spec_from_file_location(
        "telegram_alert_cli_ut", ROOT / "runtime" / "telegram-alert.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _os(env, "Linux")
    assert _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN).returncode == 0
    no_plist = str(env["home"] / "Library" / "LaunchAgents" / "io.megadoomer.telegram-bridge.plist")
    ef = str(env["home"] / ".telegram-bridge" / "bridge.env")
    assert mod.read_host_token(no_plist, ef) == TOKEN


def test_darwin_still_uses_launchctl(env):
    _os(env, "Darwin")
    r = _run(env, "status")
    assert r.returncode == 0, r.stderr
    assert "Status: stopped" in r.stdout
    assert _calls(env) == ["launchctl list io.megadoomer.telegram-bridge", "launchctl list com.telegram.bridge"]


def test_linux_start_after_manual_stop_reenables(env):
    _os(env, "Linux")
    assert _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN).returncode == 0
    (env["tmp"] / "active").unlink()  # `systemctl --user stop` by hand
    r = _run(env, "start")
    assert r.returncode == 0, r.stderr
    assert "already running" not in r.stdout
    assert _calls(env)[-1] == "systemctl --user enable --now telegram-bridge.service"


def test_linux_refused_start_does_not_seed_env_file(env):
    _os(env, "Linux")
    e = dict(env["env"])
    del e["TELEGRAM_BRIDGE_ALLOWED_USERNAME"]
    r = subprocess.run([str(CLI), "start"], env=dict(e, TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN),
                       text=True, capture_output=True, timeout=30)
    assert r.returncode != 0 and "no owner lock" in r.stderr
    assert not (env["home"] / ".telegram-bridge" / "bridge.env").exists()


def test_linux_start_fails_without_claude(env):
    _os(env, "Linux")
    r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN, PATH=_bare_path(env))
    assert r.returncode != 0
    assert "claude not found" in r.stderr
    assert not _unit_dest(env).exists()


def test_linux_start_fails_without_tmux_on_tmux_backend(env):
    _os(env, "Linux")
    r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN, PATH=_bare_path(env),
             TELEGRAM_BRIDGE_CLAUDE=_exe(env, "claude"))
    assert r.returncode != 0
    assert "tmux not found" in r.stderr
    assert not _unit_dest(env).exists()


def test_linux_start_warns_without_tmux_on_rex_backend(env):
    _os(env, "Linux")
    claude = _exe(env, "claude")
    r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN, PATH=_bare_path(env),
             TELEGRAM_BRIDGE_CLAUDE=claude, TELEGRAM_BRIDGE_SPAWN_BACKEND="rex")
    assert r.returncode == 0, r.stderr
    assert "WARNING: tmux not found" in r.stderr
    unit = _unit_dest(env).read_text()
    assert 'Environment="TELEGRAM_BRIDGE_CLAUDE={}"'.format(claude) in unit
    assert 'Environment="TELEGRAM_BRIDGE_TMUX="' in unit   # empty, never a bare name


def test_linux_unit_dir_ignores_xdg_config_home(env):
    _os(env, "Linux")
    r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN,
             XDG_CONFIG_HOME=str(env["tmp"] / "xdg"))
    assert r.returncode == 0, r.stderr
    assert _unit_dest(env).exists()


def test_linux_status_shows_crash_loop_state(env):
    _os(env, "Linux")
    r = _run(env, "status")
    assert r.returncode == 0, r.stderr
    assert "Status: activating/auto-restart" in r.stdout


def test_linux_start_rejects_bad_override(env):
    _os(env, "Linux")
    for bad in ("claude", str(env["tmp"] / "missing" / "claude")):
        r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN, TELEGRAM_BRIDGE_CLAUDE=bad)
        assert r.returncode != 0 and "claude not found" in r.stderr
    assert not _unit_dest(env).exists()


def test_refused_start_seeds_no_state(env):
    # A later start with the username must not inherit a null owner.
    _os(env, "Linux")
    e = dict(env["env"])
    del e["TELEGRAM_BRIDGE_ALLOWED_USERNAME"]
    subprocess.run([str(CLI), "start"], env=dict(e, TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN),
                   text=True, capture_output=True, timeout=30)
    state = env["home"] / ".local" / "state" / "telegram-bridge" / "state.json"
    assert not state.exists()
    assert _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN).returncode == 0
    assert '"allowed_username": "owner"' in state.read_text()


def test_linux_status_reports_systemctl_failure(env):
    _os(env, "Linux")
    _fake(env["bin"], "systemctl", 'echo "Failed to connect to bus" >&2\nexit 1\n')
    r = _run(env, "status")
    assert "Status: unknown (systemctl --user failed: Failed to connect to bus)" in r.stdout


def test_linux_start_refuses_without_uv(env):
    _os(env, "Linux")
    for bad in ("uv", str(env["tmp"] / "missing" / "uv")):
        r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN, TELEGRAM_BRIDGE_UV=bad)
        assert r.returncode != 0 and "uv not found" in r.stderr
    assert not _unit_dest(env).exists()


def test_darwin_start_renders_uv_into_plist(env):
    _os(env, "Darwin")
    (env["home"] / ".telegram-bridge" / "io.megadoomer.telegram-bridge.plist").write_text(
        (ROOT / "runtime" / "io.megadoomer.telegram-bridge.plist").read_text())
    (env["home"] / "Library" / "LaunchAgents").mkdir(parents=True)
    _fake(env["bin"], "launchctl", '[ "$1" = list ] && exit 1\nexit 0\n')
    uv = _exe(env, "uv")
    r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN, TELEGRAM_BRIDGE_UV=uv)
    assert r.returncode == 0, r.stderr
    plist = (env["home"] / "Library" / "LaunchAgents" / "io.megadoomer.telegram-bridge.plist").read_text()
    args = "<string>{}</string>\n\t\t<string>run</string>\n\t\t<string>--script</string>".format(uv)
    assert args in plist
    assert "<key>TELEGRAM_BRIDGE_UV</key>\n\t\t<string>{}</string>".format(uv) in plist
    assert "__UV__" not in plist and "/usr/bin/python3" not in plist


def test_start_refuses_uv_that_needs_a_login_path(env):
    # An asdf-style shim that only works with its manager on PATH.
    _os(env, "Linux")
    shim = env["tmp"] / "shims"
    shim.mkdir()
    _fake(shim, "uv", 'command -v asdf >/dev/null || exit 127\nexit 0\n')
    r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN, TELEGRAM_BRIDGE_UV=str(shim / "uv"))
    assert r.returncode != 0 and "minimal PATH" in r.stderr
    assert not _unit_dest(env).exists()


def test_start_resolves_asdf_shim_to_real_uv(env):
    _os(env, "Linux")
    shims = env["tmp"] / "asdf" / "shims"
    shims.mkdir(parents=True)
    _fake(shims, "uv", "exit 127\n")
    real = _exe(env, "uv")
    _fake(env["bin"], "asdf", '[ "$1 $2" = "which uv" ] && echo "{}"\n'.format(real))
    (env["bin"] / "uv").unlink()
    r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN,
             PATH="{}:{}".format(shims, env["env"]["PATH"]))
    assert r.returncode == 0, r.stderr
    assert "ExecStart={} run --script".format(real) in _unit_dest(env).read_text()


def _darwin_start_env(env, legacy_loaded, new_loaded=False, legacy_stuck=False):
    """Darwin with a fake launchctl. Flag files say which labels are loaded;
    bootout unloads a label unless legacy_stuck; bootstrap loads the new one."""
    _os(env, "Darwin")
    (env["home"] / ".telegram-bridge" / "io.megadoomer.telegram-bridge.plist").write_text(
        (ROOT / "runtime" / "io.megadoomer.telegram-bridge.plist").read_text())
    agents = env["home"] / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "com.telegram.bridge.plist").write_text("legacy")
    flag, new = env["tmp"] / "legacy-loaded", env["tmp"] / "new-loaded"
    if legacy_loaded:
        flag.write_text("")
    if new_loaded:
        new.write_text("")
    unload = ":" if legacy_stuck else 'rm -f "{}"'.format(flag)
    _fake(env["bin"], "launchctl",
          'echo "launchctl $*" >> "{c}"\n'
          'case "$*" in\n'
          '  "list com.telegram.bridge") [ -f "{f}" ] ;;\n'
          '  "list io.megadoomer.telegram-bridge") [ -f "{n}" ] ;;\n'
          '  "list "*) exit 1 ;;\n'
          '  "bootout "*/com.telegram.bridge) {u} ;;\n'
          '  "bootout "*/io.megadoomer.telegram-bridge) rm -f "{n}" ;;\n'
          '  "bootstrap "*) touch "{n}" ;;\n'
          'esac\n'.format(c=env["calls"], f=flag, n=new, u=unload))
    _fake(env["bin"], "sleep", "exit 0\n")
    return agents


def test_darwin_start_boots_out_legacy_label_first(env):
    agents = _darwin_start_env(env, legacy_loaded=True)
    r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN, TELEGRAM_BRIDGE_UV=_exe(env, "uv"))
    assert r.returncode == 0, r.stderr
    calls = _calls(env)
    bootout = next(i for i, c in enumerate(calls) if c.startswith("launchctl bootout") and c.endswith("/com.telegram.bridge"))
    bootstrap = next(i for i, c in enumerate(calls) if c.startswith("launchctl bootstrap"))
    assert bootout < bootstrap
    assert not (agents / "com.telegram.bridge.plist").exists()
    assert (agents / "io.megadoomer.telegram-bridge.plist").exists()


def test_darwin_start_without_legacy_label(env):
    agents = _darwin_start_env(env, legacy_loaded=False)
    r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN, TELEGRAM_BRIDGE_UV=_exe(env, "uv"))
    assert r.returncode == 0, r.stderr
    assert not any(c.startswith("launchctl bootout") for c in _calls(env))
    assert not (agents / "com.telegram.bridge.plist").exists()


def test_alert_hook_reads_token_from_legacy_plist(env, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "telegram_alert_legacy_ut", ROOT / "runtime" / "telegram-alert.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    import plistlib
    legacy = tmp_path / "legacy.plist"
    legacy.write_bytes(plistlib.dumps({"EnvironmentVariables": {mod.TOKEN_KEY: TOKEN}}))
    mod.PLIST, mod.LEGACY_PLIST = str(tmp_path / "missing.plist"), str(legacy)
    assert mod.read_host_token(env_file=str(tmp_path / "none.env")) == TOKEN


def test_darwin_start_fails_closed_when_legacy_wont_unload(env):
    agents = _darwin_start_env(env, legacy_loaded=True, legacy_stuck=True)
    r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN, TELEGRAM_BRIDGE_UV=_exe(env, "uv"))
    assert r.returncode != 0
    assert "still loaded" in r.stderr
    assert not any(c.startswith("launchctl bootstrap") for c in _calls(env))
    assert not (agents / "io.megadoomer.telegram-bridge.plist").exists()
    assert (agents / "com.telegram.bridge.plist").exists()


def test_darwin_start_with_both_loaded_stops_legacy(env):
    agents = _darwin_start_env(env, legacy_loaded=True, new_loaded=True)
    r = _run(env, "start", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN)
    assert r.returncode == 0, r.stderr
    assert "already running" in r.stdout
    assert any(c.endswith("bootout gui/{}/com.telegram.bridge".format(os.getuid())) for c in _calls(env))
    assert not (agents / "com.telegram.bridge.plist").exists()


def test_darwin_stop_legacy_only(env):
    agents = _darwin_start_env(env, legacy_loaded=True)
    r = _run(env, "stop")
    assert r.returncode == 0, r.stderr
    assert "telegram-bridge stopped" in r.stdout
    assert not (agents / "com.telegram.bridge.plist").exists()


def test_darwin_restart_legacy_only_moves_label(env):
    agents = _darwin_start_env(env, legacy_loaded=True)
    r = _run(env, "restart", TELEGRAM_BRIDGE_BOT_TOKEN=TOKEN, TELEGRAM_BRIDGE_UV=_exe(env, "uv"))
    assert r.returncode == 0, r.stderr
    assert (agents / "io.megadoomer.telegram-bridge.plist").exists()
    assert not (agents / "com.telegram.bridge.plist").exists()


def test_darwin_failed_restart_keeps_only_legacy_plist(env):
    agents = _darwin_start_env(env, legacy_loaded=True)
    r = _run(env, "restart", TELEGRAM_BRIDGE_UV=_exe(env, "uv"))  # no token: start refuses
    assert r.returncode != 0
    assert (agents / "com.telegram.bridge.plist").exists()
    assert not (agents / "io.megadoomer.telegram-bridge.plist").exists()


def test_darwin_status_reports_legacy_label(env):
    _darwin_start_env(env, legacy_loaded=True)
    r = _run(env, "status")
    assert r.returncode == 0, r.stderr
    assert "Status: running" in r.stdout
    assert "Label: com.telegram.bridge (legacy" in r.stdout
