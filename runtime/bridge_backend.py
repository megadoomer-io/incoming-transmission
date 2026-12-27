# ----------------------------------------------------------------------------
# "THE BEER-WARE LICENSE" (Revision 42):
# Mike Dougherty owns this file. As long as you retain this notice you
# can do whatever you want with this stuff. If we meet some day, and you think
# this stuff is worth it, you can buy me a beer in return.
# ----------------------------------------------------------------------------
#
# bridge_backend: the terminal a bridged session lives in. Every terminal call the
# bridge makes (find a session, type into it, press a key, read its screen, read or
# write its topic binding, spawn, kill) goes through a SessionBackend, so the router,
# bind and resolve code doesn't care whether the session is a tmux pane or something
# else. TmuxBackend and RexBackend are the implementations.
#
# A registry entry names its backend in "backend" and carries that backend's
# handle: pane_id for tmux, rex_block for Rex. An entry without "backend" is tmux
# unless it has a rex_block (see backend_name).
#
# Stdlib only; imported by the uv-run entry points beside it.

import json
import os
import shutil
import subprocess


def _default_tmux_bin():
    """PATH first, then the usual install dirs: the launchd router's PATH is
    minimal, so a Nix or Homebrew tmux isn't on it."""
    found = shutil.which("tmux")
    if found:
        return found
    for d in (os.path.join(os.path.expanduser("~"), ".nix-profile", "bin"),
              "/opt/homebrew/bin", "/usr/local/bin"):
        cand = os.path.join(d, "tmux")
        if os.access(cand, os.X_OK):
            return cand
    return "tmux"


TMUX_BIN = os.environ.get("TELEGRAM_BRIDGE_TMUX") or _default_tmux_bin()
# tmux's default socket is named "default", so `-L default` matches a bare `tmux`.
TMUX_SOCKET = os.environ.get("TELEGRAM_BRIDGE_TMUX_SOCKET", "default")
TMUX_SESSION = os.environ.get("TELEGRAM_BRIDGE_TMUX_SESSION", "claude")
PANE_OPTION = "@telegram_thread_id"


def _default_rex_bin():
    # launchd's PATH has no rex; ~/.local/bin/rex is the conventional link to the
    # app bundle's CLI (Rex itself checks there over SSH, too).
    local = os.path.join(os.path.expanduser("~"), ".local", "bin", "rex")
    return local if os.access(local, os.X_OK) else "rex"


REX_BIN = os.environ.get("TELEGRAM_BRIDGE_REX") or _default_rex_bin()

# Backend-neutral key names for send_key; each backend maps them to its own syntax.
KEY_ESCAPE = "escape"
KEY_ENTER = "enter"


def tmux_argv(tmux_bin=TMUX_BIN, socket=TMUX_SOCKET):
    """argv prefix for a tmux call. Inside a pane, $TMUX already names the right
    server; the configured socket is for callers outside tmux (router, spawn)."""
    if os.environ.get("TMUX"):
        return [tmux_bin]
    return [tmux_bin, "-L", socket]


def ppid_map():
    """pid -> ppid for every process, from one `ps` call (macOS-friendly)."""
    try:
        out = subprocess.run(["ps", "-o", "pid=,ppid=", "-ax"],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return {}
    m = {}
    for line in out.splitlines():
        toks = line.split()
        if len(toks) < 2:
            continue
        try:
            m[int(toks[0])] = int(toks[1])
        except ValueError:
            continue
    return m


def parse_pane_bindings(list_panes_output):
    """{pane_id: option} from `list-panes -F "#{pane_id}\\t#{@telegram_thread_id}"`.
    Neither field contains a tab; an unset option is an empty string."""
    bindings = {}
    for line in list_panes_output.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[0] not in bindings:
            bindings[parts[0]] = parts[1]
    return bindings


def backend_name(reg):
    """The backend a registry entry belongs to: its "backend" field, else "rex" for
    a Rex block binding (rex_block), else "tmux"."""
    name = (reg or {}).get("backend")
    if name:
        return name
    return "rex" if (reg or {}).get("rex_block") else "tmux"


def run_spawn_script(script, target, intent, backend):
    """Run telegram-spawn.sh for `target`, opening the session in `backend`."""
    argv = ["/bin/bash", str(script)]
    if intent:
        argv += ["--intent", intent]
    argv.append(target)
    env = dict(os.environ)
    env["TELEGRAM_BRIDGE_SPAWN_BACKEND"] = backend
    return subprocess.run(argv, capture_output=True, text=True, timeout=30, env=env)


class SessionBackend:
    """What the bridge needs from a terminal. A handle is the backend's own id for
    one session (a tmux pane id, for example); callers treat it as opaque and get it
    from find_session, list_candidates or a registry entry."""

    name = ""

    def find_session(self, reg):
        """The handle of the LIVE session that owns registry entry `reg`, or None
        when it can't be found (dead session, gone terminal)."""
        raise NotImplementedError

    def send_text(self, handle, text):
        """Type `text` literally into the session, then press Enter once."""
        raise NotImplementedError

    def send_key(self, handle, key):
        """Press one key, named by a KEY_* constant."""
        raise NotImplementedError

    def capture(self, handle):
        """The session's screen as text ("" on failure)."""
        raise NotImplementedError

    def describe(self, handle):
        """(cwd, pid) of the session's terminal, either "" when unknown. The pid is
        what a bind stores as claude_pid."""
        raise NotImplementedError

    def describe_pid(self, handle):
        """Just the pid half of describe()."""
        return self.describe(handle)[1]

    def get_binding(self, handle):
        """The thread id bound to this session in the terminal itself, or ""."""
        raise NotImplementedError

    def set_binding(self, handle, thread_id):
        """Record the thread id on the session. True unless the call failed to run."""
        raise NotImplementedError

    def clear_binding(self, handle):
        raise NotImplementedError

    def list_bindings(self):
        """{handle: thread id or ""} for every session the backend can see."""
        raise NotImplementedError

    def list_candidates(self):
        """Claude sessions a user could adopt with /attach, as
        [(handle, index, window_name, cwd)]. Filtering out already-bridged ones is
        the caller's job (it owns the registry)."""
        raise NotImplementedError

    def spawn(self, script, target, intent=""):
        """Start a new bridged session; returns the CompletedProcess of the spawn
        (the caller reports stdout/stderr). May raise on timeout or exec failure."""
        raise NotImplementedError

    def kill(self, handle):
        raise NotImplementedError


class TmuxBackend(SessionBackend):
    """Sessions are panes in a tmux server; the binding is the pane option
    @telegram_thread_id. `run` and `pane_for_pid` are injectable: the router passes
    its own module-level functions so tests that patch those keep working."""

    name = "tmux"
    _KEYS = {KEY_ESCAPE: "Escape", KEY_ENTER: "Enter"}

    def __init__(self, run=None, pane_for_pid=None, session=TMUX_SESSION,
                 tmux_bin=TMUX_BIN, socket=TMUX_SOCKET, own_server=False):
        """own_server=True always runs the bare binary, so the call reaches the
        server named by the caller's inherited $TMUX (hooks inside a pane), never
        the configured socket."""
        self.session = session
        self.tmux_bin = tmux_bin
        self.socket = socket
        self.own_server = own_server
        self._run = run
        self._pane_for_pid = pane_for_pid

    def _argv(self, args):
        prefix = [self.tmux_bin] if self.own_server else tmux_argv(self.tmux_bin, self.socket)
        return [*prefix, *args]

    def _proc(self, args, timeout):
        try:
            return subprocess.run(self._argv(args), capture_output=True, text=True,
                                  timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None

    def run(self, *args, timeout=10):
        """stdout of `tmux <args>`, or None when tmux couldn't be run at all."""
        if self._run is not None:
            return self._run(*args)
        proc = self._proc(args, timeout)
        return None if proc is None else proc.stdout

    def _call(self, *args, timeout=10):
        """Run `tmux <args>` for its effect; False only when tmux couldn't run."""
        if self._run is not None:
            return self._run(*args) is not None
        try:
            subprocess.run(self._argv(args), capture_output=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return False
        return True

    def locate_pid(self, target_pid):
        """The pane whose process IS, or is an ancestor of, target_pid.

        Spawned bridge sessions launch `claude` directly as the pane command, so the
        registry's claude_pid equals the pane's #{pane_pid}; a shell-wrapped session
        has claude as a descendant. Walking UP from target_pid to the first pid that
        is a pane_pid handles both, and matches by pid identity (never by name), so a
        nudge can only ever reach the exact session that owns the topic."""
        out = self.run("list-panes", "-s", "-t", "=" + self.session,
                       "-F", "#{pane_id}\t#{pane_pid}") or ""
        pane_by_pid = {}
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) != 2:
                continue
            try:
                pane_by_pid[int(parts[1])] = parts[0]
            except ValueError:
                continue
        if not pane_by_pid:
            return None
        ppid_of = ppid_map()
        pid = target_pid
        for _ in range(64):  # bounded walk up the process tree
            if pid in pane_by_pid:
                return pane_by_pid[pid]
            nxt = ppid_of.get(pid)
            if not nxt or nxt == pid or nxt <= 1:
                break
            pid = nxt
        return None

    def find_session(self, reg):
        cpid = reg.get("claude_pid")
        if not cpid:
            return None
        finder = self._pane_for_pid or self.locate_pid
        return finder(int(cpid))

    def send_text(self, handle, text):
        self._call("send-keys", "-t", handle, "-l", text)
        self._call("send-keys", "-t", handle, "Enter")

    def send_key(self, handle, key):
        self._call("send-keys", "-t", handle, self._KEYS.get(key, key))

    def capture(self, handle):
        return self.run("capture-pane", "-p", "-t", handle) or ""

    def describe(self, handle):
        cwd = (self.run("display-message", "-p", "-t", handle,
                        "#{pane_current_path}") or "").strip()
        return cwd, self.describe_pid(handle)

    def describe_pid(self, handle):
        """Just the pid half of describe(): one tmux call instead of two."""
        return (self.run("display-message", "-p", "-t", handle, "#{pane_pid}") or "").strip()

    def get_binding(self, handle):
        if not handle:
            return ""
        args = ("display-message", "-p", "-t", handle, "#{%s}" % PANE_OPTION)
        if self._run is not None:
            return (self._run(*args) or "").strip()
        proc = self._proc(args, timeout=5)
        if proc is None or proc.returncode != 0:
            return ""
        return (proc.stdout or "").strip()

    def set_binding(self, handle, thread_id):
        if not handle:
            return False
        return self._call("set-option", "-p", "-t", handle, PANE_OPTION, str(thread_id))

    def clear_binding(self, handle):
        self._call("set-option", "-pu", "-t", handle, PANE_OPTION)

    def list_bindings(self):
        # Cross-session ("-a"): a keyboard self-bind can bind a pane in any tmux
        # session, not just the shared one.
        return parse_pane_bindings(self.run("list-panes", "-a", "-F",
                                            "#{pane_id}\t#{%s}" % PANE_OPTION) or "")

    def list_candidates(self):
        out = self.run("list-panes", "-s", "-t", "=" + self.session,
                       "-F", "#{pane_id}\t#{window_index}\t#{window_name}\t"
                             "#{pane_current_command}\t#{pane_current_path}") or ""
        rows = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) != 5:
                continue
            pane_id, widx, wname, curcmd, cwd = parts
            if "claude" in curcmd.lower():
                rows.append((pane_id, widx, wname, cwd))
        return rows

    def list_session_panes(self, fmt):
        """tmux-only: `list-panes` over the shared session with format `fmt`."""
        return self.run("list-panes", "-s", "-t", "=" + self.session, "-F", fmt) or ""

    def list_windows(self, fmt):
        """tmux-only: `list-windows` over the shared session with format `fmt`."""
        return self.run("list-windows", "-t", "=" + self.session, "-F", fmt) or ""

    def kill(self, handle):
        """Kill the window `handle` (a window id) names."""
        self._call("kill-window", "-t", handle)

    def spawn(self, script, target, intent=""):
        return run_spawn_script(script, target, intent, self.name)


class RexBackend(SessionBackend):
    """Sessions are Rex blocks on the local Rex server, driven through the `rex`
    CLI. Rex blocks carry no user options, so the topic binding lives only in the
    registry (rex_block). Every call passes --autostart=false: the router must never
    start a second, empty server when the real one is down."""

    name = "rex"
    _KEYS = {KEY_ESCAPE: "esc", KEY_ENTER: "enter"}
    # Fallback screen height when the block's size can't be read.
    DEFAULT_ROWS = 50
    # Most bytes one screen row can take (wide glyphs, box drawing).
    ROW_BYTES = 4

    def __init__(self, exec_=None, rex_bin=REX_BIN, ppid_of=None):
        self.rex_bin = rex_bin
        self._exec_override = exec_
        self._ppid_of = ppid_of or ppid_map

    def _exec(self, *args, timeout=10):
        """CompletedProcess of `rex <args>`, or None when rex couldn't be run."""
        if self._exec_override is not None:
            return self._exec_override(*args)
        try:
            return subprocess.run([self.rex_bin, "--autostart=false", *args],
                                  capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None

    @staticmethod
    def _ok(handle):
        # An empty -b makes rex fall back to $REX_BLOCK or the focused block, which
        # would type into whatever the owner is looking at. Never call rex without
        # an explicit block.
        return bool(handle) and str(handle).startswith("block:")

    def block_process(self, handle):
        """The block's `process` method result (dict), or None when the block is
        gone, unreachable, or the reply isn't JSON."""
        if not self._ok(handle):
            return None
        return self._call_json(handle, "process")

    def find_session(self, reg):
        """The entry's block, only while claude_pid still runs inside it. A block
        outlives its claude (the shell stays), and typing a nudge into a bare shell
        would run it as a command; so, like the tmux walk, match by pid identity:
        claude_pid must descend from the block's child process."""
        block = reg.get("rex_block")
        cpid = reg.get("claude_pid")
        if not self._ok(block) or not cpid:
            return None
        info = self.block_process(block)
        if not info or info.get("last_exit") is not None:
            return None
        root = (info.get("child") or {}).get("pid")
        if not root:
            return None
        try:
            pid = int(cpid)
        except (TypeError, ValueError):
            return None
        ppid_of = self._ppid_of()
        for _ in range(64):
            if pid == root:
                return block
            nxt = ppid_of.get(pid)
            if not nxt or nxt == pid or nxt <= 1:
                return None
            pid = nxt
        return None

    def send_text(self, handle, text):
        if not self._ok(handle):
            return
        proc = self._exec("send", "-b", handle, "--", text)
        # Enter after a failed send would submit whatever the owner had typed.
        if proc is None or proc.returncode != 0:
            return
        self._exec("send-key", "-b", handle, self._KEYS[KEY_ENTER])

    def send_key(self, handle, key):
        if not self._ok(handle):
            return
        self._exec("send-key", "-b", handle, self._KEYS.get(key, key))

    def _call_json(self, handle, method, args=None):
        argv = ["block", "call", "-b", handle, method]
        if args is not None:
            argv.append(json.dumps(args))
        proc = self._exec(*argv)
        if proc is None or proc.returncode != 0:
            return None
        try:
            out = json.loads(proc.stdout or "")
        except ValueError:
            return None
        return out if isinstance(out, dict) else None

    def capture(self, handle):
        """The visible screen: the last `rows` lines, like tmux capture-pane -p.
        rex capture returns the whole scrollback (up to ~64 MiB), so read only the
        tail: format with max_bytes=1 gives the result id and length, and blob_read
        fetches the end of it. "" on any failure."""
        if not self._ok(handle):
            return ""
        size = self._call_json(handle, "size") or {}
        rows = int(size.get("rows") or self.DEFAULT_ROWS)
        cols = int(size.get("columns") or 200)
        head = self._call_json(handle, "format",
                               {"format": "text", "trim": True, "max_bytes": 1})
        if head is None:
            return ""
        if head.get("id") is None:
            text, offset = head.get("content") or "", 0
        else:
            want = min(rows * (cols + 1) * self.ROW_BYTES, 960 * 1024)
            offset = max(0, int(head.get("total") or 0) - want)
            # blob_read may return less than asked before the end; keep reading.
            parts, pos = [], offset
            for _ in range(16):
                tail = self._call_json(handle, "blob_read",
                                       {"id": head["id"], "offset": pos, "max_bytes": want})
                if tail is None:
                    return ""
                data = tail.get("data") or ""
                parts.append(data)
                pos += len(data.encode())
                if tail.get("eof") or not data:
                    break
            text = "".join(parts)
        lines = text.rstrip("\n").splitlines()
        if offset > 0 and lines:
            lines = lines[1:]                  # the read began mid-line
        lines = lines[-rows:]
        return "\n".join(lines) + ("\n" if lines else "")

    def describe(self, handle):
        info = self.block_process(handle) or {}
        fg = info.get("foreground") or {}
        pid = (info.get("child") or {}).get("pid")
        return fg.get("cwd") or "", str(pid) if pid else ""

    def get_binding(self, handle):
        return ""

    def set_binding(self, handle, thread_id):
        # The registry's rex_block is the binding; there is nothing to stamp.
        return self._ok(handle)

    def clear_binding(self, handle):
        pass

    def list_bindings(self):
        return {}

    def list_candidates(self):
        return []

    def spawn(self, script, target, intent=""):
        return run_spawn_script(script, target, intent, self.name)

    def kill(self, handle):
        if self._ok(handle):
            self._exec("block", "close", handle)
