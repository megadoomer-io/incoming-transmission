# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# Tests for mcp_allow_reason: ungated MCP calls get an explicit allow so dontAsk
# can't deny a tool the owner allowlisted only in ~/.claude/settings.local.json.

import importlib.util
from pathlib import Path

RUNTIME = Path(__file__).resolve().parent.parent / "runtime"


def _hook():
    spec = importlib.util.spec_from_file_location("perm_hook_mcp", RUNTIME / "telegram-permission-hook.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_bridge_auq_always_allowed():
    assert _hook().mcp_allow_reason("mcp__telegram__AskUserQuestion", []) is not None


def test_allowlisted_mcp_allowed():
    hook = _hook()
    assert hook.mcp_allow_reason("mcp__github__get_me", ["mcp__github__*"]) is not None
    assert hook.mcp_allow_reason("mcp__fetch__fetch", ["mcp__fetch__fetch"]) is not None


def test_unlisted_mcp_not_allowed():
    hook = _hook()
    assert hook.mcp_allow_reason("mcp__slack__send", ["mcp__github__*"]) is None
    assert hook.mcp_allow_reason("mcp__other__AskUserQuestion", []) is None


def test_non_mcp_never_allowed_here():
    assert _hook().mcp_allow_reason("Bash", ["mcp__*"]) is None
