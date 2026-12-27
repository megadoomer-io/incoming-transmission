# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# Every bridge Python entry point runs through uv, and every one that talks
# HTTPS verifies against the OS trust store via truststore. A bare python3 picks
# up whatever interpreter is first on PATH, and a python.org or uv-managed one
# rejects a TLS-inspecting proxy's certificate.

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

import bridge_tls

ROOT = Path(__file__).resolve().parent.parent
UV_SHEBANG = "#!/usr/bin/env -S uv run --script --quiet\n"
# Claude Code hooks start under sh so a uv failure exits 0 instead of blocking.
HOOKS = {"telegram-permission-hook.py", "telegram-permission-request-hook.py",
         "telegram-askuserquestion-hook.py", "telegram-alert.py", "telegram-self-register.py"}
LAUNCHER_OPEN = '"true" ' + "'" * 3 + "\\'\n"
LAUNCHER_CLOSE = "    exit 0\n}\n" + "'" * 3 + "\n"
ENTRY_POINTS = sorted(
    p for p in [*(ROOT / "runtime").glob("*.py"), *(ROOT / "hooks").glob("*.py")]
    if 'if __name__ == "__main__":' in p.read_text())
SHELL = sorted([*(ROOT / "runtime").glob("*.sh"), ROOT / "bin" / "telegram-bridge"])


def _launcher(path):
    """The sh launcher block of a hook, from its opening string to the close."""
    text = path.read_text()
    start = text.find(LAUNCHER_OPEN)
    end = text.find(LAUNCHER_CLOSE, start)
    return text[start:end + len(LAUNCHER_CLOSE)] if start >= 0 and end >= 0 else ""


def _metadata(text):
    m = re.search(r"^# /// script\n((?:#.*\n)*?)# ///$", text, re.M)
    return m.group(1) if m else ""


@pytest.mark.parametrize("path", ENTRY_POINTS, ids=lambda p: p.name)
def test_entry_point_runs_through_uv(path):
    text = path.read_text()
    if path.name in HOOKS:
        assert text.startswith("#!/bin/sh\n# /// script\n")
        launcher = _launcher(path)
        # One brace group ending in exit 0: sh parses it whole before uv runs.
        assert "\n{\n" in launcher and launcher.endswith(LAUNCHER_CLOSE)
    else:
        assert text.startswith(UV_SHEBANG)
    assert os.access(path, os.X_OK), "run by path; needs the exec bit"
    # truststore needs 3.10+.
    assert re.search(r'requires-python = ">=3\.1\d"', _metadata(text))


@pytest.mark.parametrize(
    "path", [p for p in ENTRY_POINTS if "urlopen" in p.read_text()], ids=lambda p: p.name)
def test_https_entry_point_uses_os_trust_store(path):
    text = path.read_text()
    assert '"truststore>=0.10"' in _metadata(text)
    main = text.split('if __name__ == "__main__":', 1)[1]
    assert "bridge_tls.use_os_trust_store()" in main


@pytest.mark.parametrize("path", SHELL, ids=lambda p: p.name)
def test_shell_helpers_never_call_python_directly(path):
    for n, line in enumerate(path.read_text().splitlines(), 1):
        code = line.split("#", 1)[0]
        assert not re.search(r"/usr/bin/python|(^|[\s(|;&])python3\s", code), "{}:{}".format(path.name, n)


def test_shell_https_heredocs_run_through_bridge_tls():
    # Through the locked bridge_tls.py script, not `uv run --with`, which has no
    # lock and revalidates the index (stalling when PyPI is unreachable).
    send = (ROOT / "runtime" / "telegram-send.sh").read_text()
    assert '"$UV" run --script --quiet "$BRIDGE_DIR/bridge_tls.py" - "$text"' in send
    spawn = (ROOT / "runtime" / "telegram-spawn.sh").read_text()
    assert spawn.count("urlopen(") == spawn.count("py_tls - ")
    for path in SHELL + [ROOT / "install.sh"]:
        assert "--with" not in path.read_text(), path.name


def test_bridge_tls_runs_stdin_code_with_args(tmp_path):
    uv = shutil.which("uv") or pytest.skip("uv not installed")
    r = subprocess.run([uv, "run", "--script", "--quiet", str(ROOT / "runtime" / "bridge_tls.py"),
                        "-", "a", "b"],
                       input="import sys, ssl\nprint(sys.argv, __name__)\nsys.exit(3)\n",
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 3
    assert r.stdout == "['-', 'a', 'b'] __main__\n"


def test_use_os_trust_store_without_truststore(monkeypatch):
    monkeypatch.setitem(sys.modules, "truststore", None)  # import raises ImportError
    assert bridge_tls.use_os_trust_store() is False


def test_use_os_trust_store_injects(monkeypatch):
    calls = []
    fake = types.SimpleNamespace(inject_into_ssl=lambda: calls.append(1))
    monkeypatch.setitem(sys.modules, "truststore", fake)
    assert bridge_tls.use_os_trust_store() is True
    assert calls == [1]


HOOK_PATHS = [p for p in ENTRY_POINTS if p.name in HOOKS]
PERMISSION_HOOK = ROOT / "runtime" / "telegram-permission-hook.py"
# The launcher runs under whatever /bin/sh is: bash on macOS, dash on Debian/Ubuntu.
SHELLS = [s for s in ("/bin/sh", "/bin/dash", "/bin/bash") if os.access(s, os.X_OK)]


def _env(**extra):
    """The caller's env minus bridge and worker variables (a test run inside a
    bridged spawn or a worker must not inherit them), plus extra."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("TELEGRAM_BRIDGE_") and k != "CLAUDE_WORKER_KEY"}
    env.update(extra)
    return env


def _fake_uv(tmp_path, body):
    uv = tmp_path / "uv"
    uv.write_text("#!/bin/sh\n" + body)
    uv.chmod(0o755)
    return str(uv)


def _run_hook(shell, path, uv, stdin="{}", args=(), **extra):
    return subprocess.run([shell, str(path), *args], input=stdin, capture_output=True,
                          text=True, timeout=30, env=_env(TELEGRAM_BRIDGE_UV=uv, **extra))


def test_every_hook_uses_the_launcher():
    assert {p.name for p in HOOK_PATHS} == HOOKS


def test_hooks_share_one_launcher():
    launchers = {_launcher(p) for p in HOOK_PATHS}
    assert len(launchers) == 1 and "" not in launchers


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("path", HOOK_PATHS, ids=lambda p: p.name)
@pytest.mark.parametrize("uv", ["missing", "exit2"])
def test_hook_exits_zero_when_uv_fails(shell, path, uv, tmp_path):
    bin_ = (str(tmp_path / "nope" / "uv") if uv == "missing"
            else _fake_uv(tmp_path, "echo 'error: resolve failed' >&2\nexit 2\n"))
    r = _run_hook(shell, path, bin_, '{"tool_name": "Bash", "tool_input": {}}')
    assert r.returncode == 0
    assert r.stdout == ""   # no decision: Claude Code falls back to its own prompt


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("path", HOOK_PATHS, ids=lambda p: p.name)
def test_hook_launcher_hands_stdin_and_args_to_python(shell, path, tmp_path):
    seen = tmp_path / "seen"
    uv = _fake_uv(tmp_path, 'printf "%s|" "$@" > "{0}"\ncat >> "{0}"\necho OUT\n'.format(seen))
    r = _run_hook(shell, path, uv, "STDIN", ("extra",))
    assert r.returncode == 0
    assert seen.read_text() == "run|--script|--quiet|{}|extra|STDIN".format(path)
    assert r.stdout == "OUT\n"


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("path", HOOK_PATHS, ids=lambda p: p.name)
@pytest.mark.parametrize("marker", ["TELEGRAM_BRIDGE_SPAWNED", "CLAUDE_WORKER_KEY"])
def test_spawned_permission_hook_fails_closed(shell, path, tmp_path, marker):
    # A /new spawn or worker has no one at the prompt: abstaining would let risky
    # Bash run under its allow rules.
    r = _run_hook(shell, path, _fake_uv(tmp_path, "exit 2\n"), **{marker: "1"})
    assert r.returncode == 0
    if path == PERMISSION_HOOK:
        out = json.loads(r.stdout)["hookSpecificOutput"]
        assert out["hookEventName"] == "PreToolUse" and out["permissionDecision"] == "deny"
    elif path.name == "telegram-permission-request-hook.py":
        out = json.loads(r.stdout)["hookSpecificOutput"]
        assert out["hookEventName"] == "PermissionRequest"
        assert out["decision"]["behavior"] == "deny" and out["decision"]["interrupt"] is False
    else:
        assert r.stdout == ""


@pytest.mark.parametrize("shell", SHELLS)
def test_spawned_deny_never_follows_a_decision(shell, tmp_path):
    allow = '{"hookSpecificOutput": {"permissionDecision": "allow"}}'
    uv = _fake_uv(tmp_path, "echo '{}'\nexit 1\n".format(allow))
    r = _run_hook(shell, PERMISSION_HOOK, uv, TELEGRAM_BRIDGE_SPAWNED="1")
    assert r.stdout == allow + "\n"


@pytest.mark.parametrize("shell", SHELLS)
def test_launcher_forwards_sigterm_to_uv(shell, tmp_path):
    marker, ready = tmp_path / "got-term", tmp_path / "ready"
    uv = _fake_uv(tmp_path, 'trap \'touch "{}"; exit 143\' TERM\ntouch "{}"\n'
                            'while :; do sleep 0.1; done\n'.format(marker, ready))
    hook = next(p for p in HOOK_PATHS if p.name == "telegram-alert.py")
    proc = subprocess.Popen([shell, str(hook)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            env=_env(TELEGRAM_BRIDGE_UV=uv))
    for _ in range(100):
        if ready.exists():
            break
        time.sleep(0.05)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=10) == 0
    for _ in range(40):
        if marker.exists():
            break
        time.sleep(0.05)
    assert marker.exists()


def _norm(req):
    """A requirement string with whitespace dropped and specifiers sorted."""
    req = re.sub(r"\s+", "", req)
    name = re.match(r"[A-Za-z0-9._-]+", req).group(0)
    return name + ",".join(sorted(filter(None, req[len(name):].split(","))))


def _requirements(text):
    """PEP 723 dependencies of a script, normalized and sorted."""
    m = re.search(r"dependencies = \[(.*?)\]", _metadata(text).replace("\n#", "\n"), re.S)
    deps = re.findall(r'"([^"]+)"', re.sub(r"#.*", "", m.group(1))) if m else []
    return sorted(_norm(d) for d in deps)


@pytest.mark.parametrize(
    "path", [p for p in ENTRY_POINTS if _requirements(p.read_text())], ids=lambda p: p.name)
def test_scripts_with_dependencies_are_locked(path):
    # Without a lock, uv revalidates the index on runs whose HTTP cache has gone
    # stale, so a hook stalls ~10s (then fails) whenever PyPI is unreachable.
    tomllib = pytest.importorskip("tomllib")
    lock = path.with_name(path.name + ".lock")
    assert lock.exists(), "run: uv lock --script {}".format(path.relative_to(ROOT))
    manifest = tomllib.loads(lock.read_text())["manifest"]["requirements"]
    locked = sorted(_norm("{}{}".format(r["name"], r.get("specifier", ""))) for r in manifest)
    assert locked == _requirements(path.read_text()), "stale lock: re-run uv lock --script"


@pytest.mark.parametrize("marker", [None, "TELEGRAM_BRIDGE_SPAWNED", "CLAUDE_WORKER_KEY"])
def test_permission_hook_error_fails_closed_only_in_spawns(marker):
    spawned = marker is not None
    extra = {marker: "1"} if spawned else {}
    r = subprocess.run([sys.executable, str(PERMISSION_HOOK)], input="not json",
                       capture_output=True, text=True, timeout=30,
                       env=_env(TELEGRAM_BRIDGE_BOT_TOKEN="0:test", **extra))
    assert r.returncode == 0
    if spawned:
        assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    else:
        assert r.stdout == ""


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("path", HOOK_PATHS, ids=lambda p: p.name)
def test_hook_exits_zero_with_stdin_closed(shell, path, tmp_path):
    uv = _fake_uv(tmp_path, "exit 0\n")
    r = subprocess.run("{} {} 0<&-".format(shell, path), shell=True, capture_output=True,
                       text=True, timeout=30, env=_env(TELEGRAM_BRIDGE_UV=uv))
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("shell", SHELLS)
def test_spawned_deny_without_a_temp_file(shell, tmp_path):
    # No temp file means no captured output; any failure still denies in a spawn.
    uv = _fake_uv(tmp_path, "echo Traceback >&2\nexit 1\n")
    r = _run_hook(shell, PERMISSION_HOOK, uv, TELEGRAM_BRIDGE_SPAWNED="1",
                  TMPDIR=str(tmp_path / "missing"))
    assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("shell", SHELLS)
def test_launcher_leaves_no_temp_file(shell, tmp_path):
    tmp = tmp_path / "t"
    tmp.mkdir()
    r = _run_hook(shell, PERMISSION_HOOK, _fake_uv(tmp_path, "echo hi\n"), TMPDIR=str(tmp))
    assert r.stdout == "hi\n" and list(tmp.iterdir()) == []


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("path", HOOK_PATHS, ids=lambda p: p.name)
def test_moved_pinned_uv_falls_back_to_path(shell, path, tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "uv").write_text("#!/bin/sh\necho '{\"from\": \"path-uv\"}'\n")
    (bindir / "uv").chmod(0o755)
    r = subprocess.run([shell, str(path)], input="{}", capture_output=True, text=True, timeout=30,
                       env=_env(TELEGRAM_BRIDGE_UV=str(tmp_path / "gone" / "uv"),
                                PATH="{}:/usr/bin:/bin".format(bindir)))
    assert r.returncode == 0
    assert "path-uv" in r.stdout
