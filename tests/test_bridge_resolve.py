# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# Tests for the shared session->topic resolver. Pure: a stub pane_option_reader
# means no test ever shells out to tmux. Covers the full precedence table plus the
# resolver edge cases the eng review called out ($TMUX_PANE absent, empty option,
# env-vs-pane mismatch, wrong-server-as-empty).

import bridge_resolve


def _reader(mapping):
    """Build a pane_option_reader stub: pane id -> option value."""
    return lambda pane: mapping.get(pane, "")


def test_pane_only_resolves():
    # Adopted session: pane stamped, no env var.
    env = {"TMUX_PANE": "%7"}
    assert bridge_resolve.resolve_topic(env=env, pane_option_reader=_reader({"%7": "2103"})) == "2103"


def test_env_only_resolves_spawn_race_window():
    # Spawned session, first tool call before the router stamped the pane option.
    env = {"TMUX_PANE": "%7", "TELEGRAM_BRIDGE_THREAD_ID": "2103"}
    assert bridge_resolve.resolve_topic(env=env, pane_option_reader=_reader({})) == "2103"


def test_env_only_resolves_without_tmux_pane():
    # Defensive: env binding present even if TMUX_PANE somehow unset.
    env = {"TELEGRAM_BRIDGE_THREAD_ID": "2103"}
    assert bridge_resolve.resolve_topic(env=env, pane_option_reader=_reader({})) == "2103"


def test_both_agree():
    env = {"TMUX_PANE": "%7", "TELEGRAM_BRIDGE_THREAD_ID": "2103"}
    assert bridge_resolve.resolve_topic(env=env, pane_option_reader=_reader({"%7": "2103"})) == "2103"


def test_both_disagree_pane_wins_and_logs():
    env = {"TMUX_PANE": "%7", "TELEGRAM_BRIDGE_THREAD_ID": "999"}
    logged = []
    out = bridge_resolve.resolve_topic(
        env=env, pane_option_reader=_reader({"%7": "2103"}), log=logged.append)
    assert out == "2103"                      # pane is authoritative
    assert logged and "disagrees" in logged[0]


def test_not_a_bridge_session_no_pane_no_env():
    assert bridge_resolve.resolve_topic(env={}, pane_option_reader=_reader({})) is None


def test_not_a_bridge_session_pane_without_option():
    # In tmux but pane carries no option (a normal, non-bridge session).
    env = {"TMUX_PANE": "%9"}
    assert bridge_resolve.resolve_topic(env=env, pane_option_reader=_reader({})) is None


def test_wrong_tmux_server_reads_empty_abstains():
    # A pane in the owner's OWN tmux: $TMUX_PANE present but the query returns "".
    env = {"TMUX_PANE": "%3"}
    assert bridge_resolve.resolve_topic(env=env, pane_option_reader=lambda pane: "") is None


def test_whitespace_is_stripped():
    env = {"TMUX_PANE": "%7"}
    assert bridge_resolve.resolve_topic(env=env, pane_option_reader=_reader({"%7": " 2103 \n"})) == "2103"


def test_blank_env_var_is_not_a_binding():
    # Empty/whitespace env var must not be treated as a thread id.
    env = {"TMUX_PANE": "%7", "TELEGRAM_BRIDGE_THREAD_ID": "  "}
    assert bridge_resolve.resolve_topic(env=env, pane_option_reader=_reader({})) is None


# --- resolve() top-level entry (pane option, then spawn env; NO cwd fallback) ---
# Post-cutover, binding is programmatic on every path, so resolve() is pane-keyed
# only — the migration cwd fallback is gone. resolve() delegates to resolve_topic.

def test_resolve_returns_pane_tid():
    env = {"TMUX_PANE": "%7"}
    assert bridge_resolve.resolve(env=env, pane_option_reader=_reader({"%7": "2103"})) == "2103"


def test_resolve_returns_env_tid_in_spawn_race():
    # Pane option not yet stamped; the spawn env binding resolves it.
    env = {"TMUX_PANE": "%7", "TELEGRAM_BRIDGE_THREAD_ID": "2103"}
    assert bridge_resolve.resolve(env=env, pane_option_reader=_reader({})) == "2103"


def test_resolve_none_when_unbound():
    # No pane option and no env binding -> not a bridge session. Crucially, a cwd
    # is irrelevant now: there is no registry/cwd consultation to fall back to.
    assert bridge_resolve.resolve(env={"PWD": "/some/repo"}, pane_option_reader=_reader({})) is None


# --- Rex block outside tmux: $REX_BLOCK -> registry rex_block ---------------

BLOCK = "block:01a29add-266e-7806-9910-1b3dd90b6f44"


def _rex(mapping):
    """Build a rex_block_reader stub: block id -> thread id."""
    return lambda block: mapping.get(block, "")


def test_rex_block_resolves_outside_tmux():
    env = {"REX_BLOCK": BLOCK}
    assert bridge_resolve.resolve(env=env, pane_option_reader=_reader({}),
                                  rex_block_reader=_rex({BLOCK: "2200"})) == "2200"


def test_rex_block_ignored_inside_tmux():
    # tmux started inside a Rex block: every pane inherits the same $REX_BLOCK, so
    # the pane option is the only session key and the registry is never consulted.
    calls = []

    def reader(block):
        calls.append(block)
        return "2200"

    env = {"TMUX_PANE": "%7", "REX_BLOCK": BLOCK}
    assert bridge_resolve.resolve(env=env, pane_option_reader=_reader({}),
                                  rex_block_reader=reader) is None
    assert calls == []


def test_rex_block_unbound_falls_back_to_env():
    env = {"REX_BLOCK": BLOCK, "TELEGRAM_BRIDGE_THREAD_ID": "2103"}
    assert bridge_resolve.resolve(env=env, pane_option_reader=_reader({}),
                                  rex_block_reader=_rex({})) == "2103"


def test_rex_block_unbound_no_env_abstains():
    env = {"REX_BLOCK": BLOCK}
    assert bridge_resolve.resolve(env=env, pane_option_reader=_reader({}),
                                  rex_block_reader=_rex({})) is None


def test_rex_block_disagrees_with_env_registry_wins_and_logs():
    env = {"REX_BLOCK": BLOCK, "TELEGRAM_BRIDGE_THREAD_ID": "999"}
    logged = []
    out = bridge_resolve.resolve(env=env, pane_option_reader=_reader({}),
                                 rex_block_reader=_rex({BLOCK: "2200"}), log=logged.append)
    assert out == "2200"
    assert logged and "disagrees" in logged[0]


def _write_entry(reg, tid, **fields):
    import json
    import os
    entry = {"thread_id": tid, "registered_at": "2026-12-22T00:00:00Z",
             "claude_pid": os.getpid()}
    entry.update(fields)
    (reg / "{}.json".format(tid)).write_text(json.dumps(entry))


def test_read_rex_block_binding_scans_registry(tmp_path):
    _write_entry(tmp_path, 2103, pane_id="%7")
    _write_entry(tmp_path, 2200, pane_id=None, rex_block=BLOCK)
    (tmp_path / "junk.json").write_text("{not json")
    (tmp_path / "2300.json.tmp").write_text("{}")
    assert bridge_resolve.read_rex_block_binding(BLOCK, registry_dir=str(tmp_path)) == "2200"


def test_read_rex_block_binding_newest_wins(tmp_path):
    _write_entry(tmp_path, 2200, rex_block=BLOCK, registered_at="2026-12-21T00:00:00Z")
    _write_entry(tmp_path, 2201, rex_block=BLOCK, registered_at="2026-12-22T09:00:00Z")
    assert bridge_resolve.read_rex_block_binding(BLOCK, registry_dir=str(tmp_path)) == "2201"


def test_read_rex_block_binding_no_match_or_missing_dir(tmp_path):
    _write_entry(tmp_path, 2200, rex_block="block:other")
    assert bridge_resolve.read_rex_block_binding(BLOCK, registry_dir=str(tmp_path)) == ""
    assert bridge_resolve.read_rex_block_binding(
        BLOCK, registry_dir=str(tmp_path / "absent")) == ""
    assert bridge_resolve.read_rex_block_binding("", registry_dir=str(tmp_path)) == ""


def test_cli_thread_id_prints_bare_id(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path
    reg = tmp_path / "registry"
    reg.mkdir()
    _write_entry(reg, 2200, rex_block=BLOCK)
    env = {k: v for k, v in os.environ.items()
           if k not in ("TMUX", "TMUX_PANE", "TELEGRAM_BRIDGE_THREAD_ID")}
    env.update({"REX_BLOCK": BLOCK, "TELEGRAM_BRIDGE_STATE_DIR": str(tmp_path)})
    script = Path(__file__).resolve().parent.parent / "runtime" / "bridge_resolve.py"
    out = subprocess.run([sys.executable, str(script), "--thread-id"], env=env,
                         capture_output=True, text=True, timeout=10)
    assert out.returncode == 0 and out.stdout == "2200\n"
    env["REX_BLOCK"] = "block:unbound"
    out = subprocess.run([sys.executable, str(script), "--thread-id"], env=env,
                         capture_output=True, text=True, timeout=10)
    assert out.returncode == 0 and out.stdout == ""


def test_read_rex_block_binding_skips_dead_or_missing_pid(tmp_path):
    # An exited session's entry must not capture the next claude in the block.
    import subprocess
    import sys
    dead = subprocess.run([sys.executable, "-c", "import os;print(os.getpid())"],
                          capture_output=True, text=True).stdout.strip()
    _write_entry(tmp_path, 2200, rex_block=BLOCK, claude_pid=int(dead),
                 registered_at="2026-12-22T09:00:00Z")
    _write_entry(tmp_path, 2201, rex_block=BLOCK, claude_pid=None,
                 registered_at="2026-12-22T10:00:00Z")
    assert bridge_resolve.read_rex_block_binding(BLOCK, registry_dir=str(tmp_path)) == ""
    _write_entry(tmp_path, 2202, rex_block=BLOCK, registered_at="2026-12-21T00:00:00Z")
    assert bridge_resolve.read_rex_block_binding(BLOCK, registry_dir=str(tmp_path)) == "2202"
