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

import os
import re
import sys
import types
from pathlib import Path

import pytest

import bridge_tls

ROOT = Path(__file__).resolve().parent.parent
UV_SHEBANG = "#!/usr/bin/env -S uv run --script --quiet\n"
ENTRY_POINTS = sorted(
    p for p in [*(ROOT / "runtime").glob("*.py"), *(ROOT / "hooks").glob("*.py")]
    if 'if __name__ == "__main__":' in p.read_text())
SHELL = sorted([*(ROOT / "runtime").glob("*.sh"), ROOT / "bin" / "telegram-bridge"])


def _metadata(text):
    m = re.search(r"^# /// script\n((?:#.*\n)*?)# ///$", text, re.M)
    return m.group(1) if m else ""


@pytest.mark.parametrize("path", ENTRY_POINTS, ids=lambda p: p.name)
def test_entry_point_runs_through_uv(path):
    text = path.read_text()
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


def test_shell_https_heredocs_inject_truststore():
    for path in (ROOT / "runtime" / "telegram-send.sh", ROOT / "runtime" / "telegram-spawn.sh"):
        text = path.read_text()
        assert text.count("urlopen(") == text.count("truststore.inject_into_ssl()"), path.name


def test_use_os_trust_store_without_truststore(monkeypatch):
    monkeypatch.setitem(sys.modules, "truststore", None)  # import raises ImportError
    assert bridge_tls.use_os_trust_store() is False


def test_use_os_trust_store_injects(monkeypatch):
    calls = []
    fake = types.SimpleNamespace(inject_into_ssl=lambda: calls.append(1))
    monkeypatch.setitem(sys.modules, "truststore", fake)
    assert bridge_tls.use_os_trust_store() is True
    assert calls == [1]
