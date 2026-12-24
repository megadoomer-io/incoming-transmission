#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# bridge_resolve: the ONE place that answers "which Telegram topic does THIS
# session belong to?" — shared by the permission hook, the AskUserQuestion MCP
# server, and the AskUserQuestion hook (which historically each carried their own
# near-identical copy that resolved by cwd). Keying on the tmux PANE instead of cwd
# kills the collision class: cwd is not unique per session (two Claudes in one repo
# share it); a pane is.
#
# Two binding signals, in precedence order:
#
#   1. TELEGRAM_BRIDGE_THREAD_ID env var — the RACE-FREE SPAWN BINDING. The spawn
#      sets it at process launch, which is BEFORE the pane exists and therefore
#      before anything can stamp the pane option. So a spawned session's very first
#      tool call resolves correctly even in the window before the router stamps the
#      pane. Absent on /attach-adopted sessions (you can't inject env into a running
#      process), which fall through to the pane option.
#
#   2. @telegram_thread_id tmux pane option — the AUTHORITATIVE, DURABLE binding.
#      Stamped programmatically at bind for spawned AND adopted sessions, survives
#      as long as the pane (and only as long as the pane → reboot-safe), and is
#      rebuildable/inspectable. Read against the caller's OWN inherited $TMUX (the
#      server its pane lives in), so resolution is self-correcting across tmux
#      servers: a non-bridge pane simply has no option → abstain. Option PRESENCE,
#      not server identity, is the discriminator.
#
#   3. registry entry whose rex_block equals $REX_BLOCK: the Rex counterpart of the
#      pane option, for a session in a Rex block with no tmux pane. Rex blocks carry
#      no user options, so bind-self records the block id in registry/<thread>.json
#      and this reads it back. Consulted ONLY when $TMUX_PANE is unset: tmux running
#      inside a Rex block inherits one $REX_BLOCK into every pane, so it can't tell
#      those panes apart.
#
# Precedence: when both are present they must agree; a mismatch is logged and the
# pane option (or, outside tmux, the registry's rex_block) wins. Otherwise the pane
# option (or rex_block) if set, else env var (the spawn-race window), else None:
# "not a bridge session", and the caller abstains. A None result is the cheap common
# case (every non-bridge tool call in every session), so the no-match path does at
# most one tmux subprocess, or in a Rex block a scan of the small registry dir.
#
# Stdlib only; imported by the uv-run entry points beside it.

import json
import os
import subprocess

import bridge_backend

TMUX_BIN = bridge_backend.TMUX_BIN
PANE_OPTION = bridge_backend.PANE_OPTION
ENV_THREAD = "TELEGRAM_BRIDGE_THREAD_ID"
STATE_DIR = os.environ.get(
    "TELEGRAM_BRIDGE_STATE_DIR",
    os.path.join(os.path.expanduser("~"), ".local", "state", "telegram-bridge"))
REGISTRY_DIR = os.path.join(STATE_DIR, "registry")


def read_pane_option(pane, tmux_bin=TMUX_BIN):
    """Return @telegram_thread_id for `pane` (str), or "" on unset / any failure.

    Queried via the caller's own tmux server (the pane id came from the inherited
    $TMUX_PANE, so the matching server is the one this process lives in). Any error
    (tmux missing, pane gone, option unset, wrong server) collapses to "" so the
    caller treats it as "not bound here" and abstains."""
    return bridge_backend.TmuxBackend(tmux_bin=tmux_bin, own_server=True).get_binding(pane)


def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def read_rex_block_binding(block, registry_dir=None):
    """Return the thread id (str) of the registry entry bound to Rex block `block`,
    or "" when none matches or on any failure. A few small JSON reads; no subprocess.

    Only entries whose claude_pid is alive count. A block outlives the sessions in
    it, so an entry left by an exited session would otherwise bind the next claude
    started in that block to a dead topic until the router reaps it. Ties go to the
    newest registered_at."""
    if not block:
        return ""
    registry_dir = REGISTRY_DIR if registry_dir is None else registry_dir
    try:
        names = os.listdir(registry_dir)
    except OSError:
        return ""
    best_at, best = "", ""
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(registry_dir, name)) as fh:
                entry = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(entry, dict) or entry.get("rex_block") != block:
            continue
        tid = entry.get("thread_id")
        if tid is None or not _pid_alive(entry.get("claude_pid")):
            continue
        at = str(entry.get("registered_at") or "")
        if not best or at > best_at:
            best_at, best = at, str(tid)
    return best


def resolve_topic(env=None, pane_option_reader=read_pane_option, log=None,
                  rex_block_reader=read_rex_block_binding):
    """Resolve THIS session's Telegram thread id.

    Returns the thread id as a str, or None if this is not a bridge session
    (the caller then abstains — leaves the session's normal flow untouched).

    Args:
        env: mapping to read TMUX_PANE / TELEGRAM_BRIDGE_THREAD_ID from. Defaults
            to os.environ; tests inject a dict.
        pane_option_reader: callable(pane) -> option str. Defaults to the live tmux
            reader; tests inject a stub so they never shell out.
        log: optional callable(str) for the rare env-vs-pane mismatch warning.
        rex_block_reader: callable(block) -> thread id str, used only when
            $TMUX_PANE is unset. Defaults to the registry scan; tests inject a stub.
    """
    env = os.environ if env is None else env
    env_tid = (env.get(ENV_THREAD) or "").strip()
    pane = (env.get("TMUX_PANE") or "").strip()
    if pane:
        pane_tid = pane_option_reader(pane).strip()
        source = "pane " + PANE_OPTION
    else:
        block = (env.get("REX_BLOCK") or "").strip()
        pane_tid = (rex_block_reader(block) or "").strip() if block else ""
        source = "registry rex_block"

    if env_tid and pane_tid and env_tid != pane_tid:
        # Should never happen (env is immutable per process; a rollover spawns a
        # fresh process). If it does, the durable binding is the truth.
        if log:
            log("bridge_resolve: {}={} disagrees with {}={}; using the durable "
                "binding".format(ENV_THREAD, env_tid, source, pane_tid))
        return pane_tid
    if pane_tid:
        return pane_tid          # authoritative, durable binding
    if env_tid:
        return env_tid           # spawn-race window: pane option not yet stamped
    return None                  # not a bridge session


def resolve(env=None, pane_option_reader=read_pane_option, log=None,
            rex_block_reader=read_rex_block_binding):
    """Top-level resolver used by the hook / MCP / AUQ-hook. Session-keyed only: the
    `@telegram_thread_id` pane option (authoritative), the registry's rex_block for a
    Rex block outside tmux, or the TELEGRAM_BRIDGE_THREAD_ID spawn env (the
    spawn-race window). Returns a thread id (str), or None when this
    is not a bridge session (the caller then abstains). Binding is now programmatic
    for every path — spawn script for /new + rollover, router for /attach — so the
    pre-pane cwd fallback is gone (the clean cutover); a pane with no option is, by
    definition, not bridged. The caller loads the registry entry by thread id for
    its inbox / session_dir."""
    return resolve_topic(env=env, pane_option_reader=pane_option_reader, log=log,
                         rex_block_reader=rex_block_reader)


# --- how long a phone-answered prompt waits -----------------------------------
#
# An attended session (someone at the terminal or on the phone) waits for the
# answer with no deadline, or up to a large configurable backstop. An unattended
# session (a /new spawn, or a rex-spawn-worker worker) keeps a finite wait that
# ends in an explicit deny: there, a hook that outlives its settings.json timeout
# falls through to the normal permission flow, and dontAsk with Bash(*) allowed
# would then run the call ungated. See README "Wait policy".
ENV_ATTENDED_WAIT = "TELEGRAM_BRIDGE_ATTENDED_WAIT_S"
ENV_UNATTENDED_WAIT = "TELEGRAM_BRIDGE_UNATTENDED_WAIT_S"
# Five minutes under the 7-day limits Claude Code is configured with (the
# permission hook's `timeout`, the AUQ MCP's per-server `timeout`), so the waiter
# returns on its own instead of being killed.
ATTENDED_WAIT_DEFAULT_S = 7 * 24 * 3600 - 300


def unattended(env=None):
    """True for a /new spawn (TELEGRAM_BRIDGE_SPAWNED, the same marker the hook
    launcher's fail-closed branch reads) or a worker (CLAUDE_WORKER_KEY)."""
    env = os.environ if env is None else env
    return bool(env.get("TELEGRAM_BRIDGE_SPAWNED") or env.get("CLAUDE_WORKER_KEY"))


def env_seconds(env, name):
    """A numeric env var, or None when unset or not a number."""
    try:
        return float((env.get(name) or "").strip())
    except ValueError:
        return None


def wait_timeout(unattended_default_s, env=None):
    """Seconds to wait for a phone answer, or None for no deadline.

    Unattended: TELEGRAM_BRIDGE_UNATTENDED_WAIT_S if it is a positive number, else
    the caller's default. Always finite. Attended: TELEGRAM_BRIDGE_ATTENDED_WAIT_S
    (default ATTENDED_WAIT_DEFAULT_S); 0 or less means no deadline."""
    env = os.environ if env is None else env
    if unattended(env):
        v = env_seconds(env, ENV_UNATTENDED_WAIT)
        return v if v is not None and v > 0 else float(unattended_default_s)
    v = env_seconds(env, ENV_ATTENDED_WAIT)
    if v is None:
        return float(ATTENDED_WAIT_DEFAULT_S)
    return v if v > 0 else None


def pid_alive(pid):
    """True if pid names a live process (pid 1 and junk count as dead)."""
    return _pid_alive(pid)


def _parent_of(pid):
    try:
        out = subprocess.run(["ps", "-o", "ppid=", "-p", str(int(pid))],
                             capture_output=True, text=True, timeout=5).stdout
        return int(out.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def launcher_pids(depth=3):
    """This process's nearest ancestors (uv, the sh hook launcher, and whatever
    started it), stopping at pid 1. A waiter polls them: if one dies, whoever asked
    has gone away."""
    pids, pid = [], os.getpid()
    for _ in range(depth):
        pid = os.getppid() if pid == os.getpid() else _parent_of(pid)
        if not pid or pid <= 1:
            break
        pids.append(pid)
    return pids


def _which_path():
    """Diagnostic: report how THIS pane/session resolves (pane / rex / env / none).
    Run from a pane or Rex block to see which binding signal wins."""
    env_tid = (os.environ.get(ENV_THREAD) or "").strip()
    pane = (os.environ.get("TMUX_PANE") or "").strip()
    if pane:
        pane_tid = read_pane_option(pane).strip()
        if pane_tid:
            return "pane", pane_tid
    else:
        block_tid = read_rex_block_binding((os.environ.get("REX_BLOCK") or "").strip())
        if block_tid:
            return "rex", block_tid
    if env_tid:
        return "env", env_tid
    return "none", None


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--thread-id"]:
        # Bare thread id (or nothing) for shell callers such as the /telegram skill.
        tid = resolve()
        if tid:
            print(tid)
        sys.exit(0)
    path, tid = _which_path()
    print("resolved via {}: thread_id={}".format(path, tid))
