# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# Tests for the SessionStart self-register hook's session keys: pane_id inside
# tmux, rex_block in a Rex block outside tmux. Runs the hook as a subprocess with a
# scratch state dir, as Claude Code would.

import json
import os
import subprocess
import sys
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / "hooks" / "telegram-self-register.py"
BLOCK = "block:01a29add-266e-7806-9910-1b3dd90b6f44"


def _run(tmp_path, **env_extra):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("")
    env = {k: v for k, v in os.environ.items()
           if k not in ("TMUX", "TMUX_PANE", "REX_BLOCK")}
    env["TELEGRAM_BRIDGE_STATE_DIR"] = str(tmp_path / "state")
    env.update(env_extra)
    payload = {"session_id": "s1", "transcript_path": str(transcript), "cwd": "/repo"}
    subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), env=env,
                   text=True, timeout=10, check=True)
    return json.loads((tmp_path / "state" / "self" / "s1.json").read_text())


def test_rex_block_recorded_outside_tmux(tmp_path):
    rec = _run(tmp_path, REX_BLOCK=BLOCK)
    assert rec["rex_block"] == BLOCK and rec["pane_id"] is None


def test_rex_block_not_recorded_inside_tmux(tmp_path):
    rec = _run(tmp_path, TMUX_PANE="%7", REX_BLOCK=BLOCK)
    assert rec["pane_id"] == "%7" and rec["rex_block"] is None


def test_plain_terminal_records_neither(tmp_path):
    rec = _run(tmp_path)
    assert rec["pane_id"] is None and rec["rex_block"] is None
