#!/usr/bin/env python3
"""B9.7: the shadow pass. A release's dispatcher runs one pass on a copy of the live state, with every side
effect stubbed or refused, so a deploy can see that the new release reads today's state and what it would do.

Two halves:
  prepare(dest, live)  copies the live state dir, the agent data dir and the config into `dest` and writes
                       recording stubs for systemd-run, systemctl, bun, ssh, gh, git and claude; child_env()
                       is the environment that points every path the dispatcher uses under `dest`.
  Guard(root)          installed in the shadow process (dispatch.py --shadow-pass) before anything runs: a
                       sys.addaudithook() hook (which cannot be removed) that refuses, and records,
                         - every write outside `root` (open for writing, rename/replace, remove, mkdir, chmod,
                           utime, symlink, link, truncate, rmtree),
                         - every signal (os.kill, os.killpg, signal.pthread_kill), whatever the pid,
                         - every process start whose program is not one of the stubs in <root>/stubs,
                         - every network connection.
                       A refusal is a PermissionError (an OSError), so the dispatcher's own `except OSError`
                       fallbacks treat it as a failed call and the pass goes on.

Nothing here reads or writes the live dirs except prepare()'s copy (reads only).
"""

import errno
import json
import os
import shutil
import sys

STUBS = ("systemd-run", "systemctl", "bun", "ssh", "gh", "git", "claude", "remote-check", "vartmp-tidy")
# the dispatcher's tool variables and the stub each one is pointed at
TOOL_ENV = {"SW_SYSTEMD_RUN": "systemd-run", "SW_SYSTEMCTL": "systemctl", "SW_BUN": "bun", "SW_SSH": "ssh",
            "SW_GH": "gh", "SW_CLAUDE": "claude", "SW_REMOTE_CHECK": "remote-check",
            "SW_VARTMP_TIDY": "vartmp-tidy"}
# the dirs under the copy, by the variable the dispatcher reads them from
DIR_ENV = {"SIGNAL_AGENT_HOME": "home", "SIGNAL_AGENT_DATA": "data", "SW_STATE_DIR": "state",
           "SW_CLAUDE_DIR": "claude", "SW_RO_DIR": "ro", "SW_CACHE_DIR": "cache", "SW_BUILD_DIR": "builds",
           "SAS_SCRATCH": "scratch", "SAS_BOT_DIR": "scratch/agent_notes", "SW_TMP_ROOT": "tmp", "TMPDIR": "tmp",
           "RES_STATE_DIR": "cache/wk-heavy", "HOME": "userhome", "SAS_SYSTEMD_USER_DIR": "userhome/units"}
MAX_COPY = 128 * 1024 * 1024        # a bigger single file is not copied; listed in `skipped`
SKIP_NAMES = {"dispatch.lock", "state-backups", "logs", "gh-token", "worker.log"}
SKIP_SUFFIXES = (".stream.jsonl", ".err", ".tmp", ".env.json", ".prompt")
# systemctl answers that keep the pass on its normal path (a healthy, empty user manager); anything else
# answers exit 1 with no output, like an unreachable tool
DEFAULT_ANSWERS = {"systemctl is-system-running": {"rc": 0, "out": "running\n"},
                   "systemctl list-units": {"rc": 0, "out": ""},
                   "vartmp-tidy check": {"rc": 0, "out": "ok: shadow stub\n"}}


class ShadowError(Exception):
    pass


def _real(p):
    return os.path.realpath(os.path.abspath(os.path.expanduser(os.fsdecode(p))))


def under(path, root):
    p, r = _real(path), _real(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


# ------------------------------------------------------------------------------------------ the copy

def _ignore(skipped):
    def ign(d, names):
        out = []
        for n in names:
            p = os.path.join(d, n)
            if n in SKIP_NAMES or n.endswith(SKIP_SUFFIXES):
                out.append(n)
            elif os.path.isfile(p) and not os.path.islink(p):
                try:
                    if os.path.getsize(p) > MAX_COPY:
                        out.append(n)
                        skipped.append(p)
                except OSError:
                    out.append(n)
        return out
    return ign


def prepare(dest, live):
    """Copy the live state into `dest` (which must not exist, or be empty) and write the stubs.
    live: {"state", "data", "home", "conf"} (the live dirs): the state and data dirs are copied whole (less
    locks, raw streams, logs and backups), the agent home's top-level JSON/JSONL files only (config.json,
    messages.jsonl, sent.jsonl ...; never code, releases or keys). Returns {"root", "skipped"}."""
    root = _real(dest)
    for k in ("state", "data", "home"):
        if live.get(k) and (under(root, live[k]) or under(live[k], root)):
            raise ShadowError(f"the shadow dir {root} overlaps the live {k} dir {live[k]}")
    if os.path.exists(root) and os.listdir(root):
        raise ShadowError(f"the shadow dir {root} is not empty")
    os.makedirs(root, mode=0o750, exist_ok=True)
    skipped = []
    for k, sub in (("state", "state"), ("data", "data")):
        src, dst = live.get(k), os.path.join(root, sub)
        if src and os.path.isdir(src):
            shutil.copytree(src, dst, symlinks=True, ignore=_ignore(skipped), dirs_exist_ok=True)
        os.makedirs(dst, mode=0o750, exist_ok=True)
    home = os.path.join(root, "home")
    os.makedirs(home, mode=0o750, exist_ok=True)
    if live.get("home") and os.path.isdir(live["home"]):  # config, messages and sent logs: top-level files only
        for n in sorted(os.listdir(live["home"])):
            p = os.path.join(live["home"], n)
            if (n.endswith((".json", ".jsonl")) or n == "config.applied") and os.path.isfile(p) \
                    and not os.path.islink(p) and n not in SKIP_NAMES:
                if os.path.getsize(p) > MAX_COPY:
                    skipped.append(p)
                else:
                    shutil.copy2(p, os.path.join(home, n))
    for sub in set(DIR_ENV.values()) | {"stubs"}:
        os.makedirs(os.path.join(root, sub), mode=0o750, exist_ok=True)
    write_stubs(root)
    return {"root": root, "skipped": skipped}


STUB = """#!{python} -I
import json, os, sys
root, name = {root!r}, {name!r}
args = sys.argv[1:]
with open(os.path.join(root, "stub-calls.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": name, "argv": args[:40], "cwd": os.getcwd()}}) + "\\n")
try:
    with open(os.path.join(root, "stubs", "answers.json"), encoding="utf-8") as fh:
        answers = json.load(fh)
except (OSError, ValueError):
    answers = {{}}
verb = next((a for a in args if not a.startswith("-")), "")
a = answers.get(name + " " + verb) or answers.get(name) or {{"rc": 1, "out": ""}}
sys.stdout.write(a.get("out") or "")
sys.exit(int(a.get("rc") or 0))
"""


def write_stubs(root, answers=None):
    d = os.path.join(root, "stubs")
    for n in STUBS:
        p = os.path.join(d, n)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(STUB.format(python=sys.executable, root=root, name=n))
        os.chmod(p, 0o750)
    with open(os.path.join(d, "answers.json"), "w", encoding="utf-8") as fh:
        json.dump(answers or DEFAULT_ANSWERS, fh)


def child_env(root, conf_dir, base=None, release=None):
    """The shadow process's environment: every dir under `root`, every tool a stub, PATH led by the stubs,
    the live rendered settings (`conf_dir`, read only) and SW_SHADOW_ROOT."""
    base = dict(os.environ if base is None else base)
    # everything else is kept (read-only settings such as SAS_WORK_DIR); the audit hook refuses any write outside
    # the copy whatever a variable names. Tokens never reach the shadow.
    env = {k: v for k, v in base.items() if not k.startswith(("GH_", "GITHUB_")) and "TOKEN" not in k}
    for k, sub in DIR_ENV.items():
        env[k] = os.path.join(root, sub)
    for k, n in TOOL_ENV.items():
        env[k] = os.path.join(root, "stubs", n)
    env["PATH"] = os.path.join(root, "stubs") + os.pathsep + (base.get("PATH") or "/usr/bin:/bin")
    env["SW_CONF_DIR"] = conf_dir
    env["SW_GH_TOKEN_FILE"] = os.path.join(root, "claude", "gh-token")
    env["SW_SIGNING_KEY"] = os.path.join(root, "claude", "signing_key")
    env["SW_SHADOW_ROOT"] = root
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if release:
        env["SW_RELEASE"] = release
    return env


def check_env(root, dirs, tools):
    """Reasons the shadow process must not run: a dir it would write that is not under `root`, or a tool
    that is not one of root's stubs. dirs/tools: {label: path}. [] when it is safe."""
    bad = [f"{k} {v!r} is not under the shadow dir {root}" for k, v in dirs.items() if not v or not under(v, root)]
    stubs = os.path.join(root, "stubs")
    for k, v in tools.items():
        w = shutil.which(v) if v and os.sep not in v else v
        if not w or not under(w, stubs):
            bad.append(f"{k} {v!r} is not a shadow stub")
    return bad


# ------------------------------------------------------------------------------------------ the guard

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_PATH_EVENTS = {"os.remove": (0,), "os.rmdir": (0,), "os.mkdir": (0,), "os.chmod": (0,), "os.chown": (0,),
                "os.truncate": (0,), "os.utime": (0,), "os.rename": (0, 1), "os.symlink": (1,), "os.link": (1,),
                "shutil.rmtree": (0,), "shutil.copyfile": (1,), "shutil.copytree": (1,), "shutil.move": (0, 1),
                "os.mkfifo": (0,), "os.mknod": (0,), "os.setxattr": (0,), "os.removexattr": (0,)}
_SIGNAL_EVENTS = ("os.kill", "os.killpg", "signal.pthread_kill", "os.pidfd_open")
_EXEC_EVENTS = ("os.system", "os.exec", "os.spawn", "os.fork", "os.forkpty", "pty.spawn")
_SPAWN_EVENTS = ("os.posix_spawn", "os.posix_spawnp")   # subprocess uses these on newer Pythons
_NET_EVENTS = ("socket.connect", "socket.sendto", "socket.sendmsg", "socket.bind")


class Guard:
    """The shadow's audit hook. `refused` and `stubbed` list what the pass tried (in memory; the caller
    writes them out at the end)."""

    def __init__(self, root):
        self.root = _real(root)
        self.stubs = os.path.join(self.root, "stubs")
        self.refused, self.stubbed = [], []
        self.installed = False

    def _write_ok(self, p):
        if isinstance(p, int):                        # an fd: opened through a checked open()
            return True
        if p is None:
            return True
        s = os.fsdecode(p)
        return s == os.devnull or under(s, self.root)

    def _refuse(self, event, what):
        self.refused.append({"event": event, "what": str(what)[:300]})
        raise PermissionError(errno.EPERM, f"shadow pass: {event} refused", str(what)[:300])

    def _program(self, args):
        executable, argv = args[0], args[1]
        env = args[3] if len(args) > 3 else None
        prog = executable if executable is not None else (
            argv if isinstance(argv, (str, bytes)) else (argv[0] if argv else ""))
        prog = os.fsdecode(prog)
        if os.sep not in prog:
            path = (env or {}).get("PATH") if isinstance(env, dict) else None
            prog = shutil.which(prog, path=path or os.environ.get("PATH")) or prog
        return prog

    def hook(self, event, args):
        if event == "open":
            path, mode, flags = (list(args) + [None, None, None])[:3]
            writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or \
                      (mode is None and isinstance(flags, int) and flags & _WRITE_FLAGS)
            if writing and not self._write_ok(path):
                self._refuse("open-for-write", path)
        elif event in _PATH_EVENTS:
            if event == "os.mkdir" and args and not isinstance(args[0], int) and os.path.isdir(args[0]):
                return                                # makedirs(exist_ok=True) on a dir that exists: a no-op
            for i in _PATH_EVENTS[event]:
                if i < len(args) and not self._write_ok(args[i]):
                    self._refuse(event, args[i])
        elif event in _SIGNAL_EVENTS:
            self._refuse(event, args)
        elif event == "subprocess.Popen":
            prog = self._program(args)
            if not under(prog, self.stubs):
                argv = args[1]
                self._refuse("process", argv if isinstance(argv, (str, bytes)) else list(argv)[:8])
            self.stubbed.append(os.path.basename(prog))
        elif event in _SPAWN_EVENTS:
            prog = os.fsdecode(args[0]) if args else ""
            if os.sep not in prog:
                prog = shutil.which(prog) or prog
            if not under(prog, self.stubs):
                self._refuse(event, prog)
        elif event in _EXEC_EVENTS:
            self._refuse(event, args[0] if args else "")
        elif event in _NET_EVENTS:
            self._refuse(event, args[1] if len(args) > 1 else "")

    def install(self):
        if not self.installed:
            sys.addaudithook(self.hook)
            self.installed = True
        return self


LEADER_STEPS = ("become_leader", "adopt_runs", "recover_orphans", "kill_orphan_worker", "handover")


def neutralise(guard, g, taskunit, broker):
    """Belt and braces on top of the audit hook, in the dispatcher's own namespace `g`: the leader and unit
    steps raise ShadowError (a shadow is never the leader and never adopts, recovers or stops a run it read
    from the copy), and every unit control call (systemctl kill/stop, Handle.terminate with its killpg
    fallback, the broker's stop_units) returns False without doing anything. Each attempt is recorded."""
    def refused(name):
        def f(*a, **k):
            guard.refused.append({"event": "call", "what": name})
            raise ShadowError(f"shadow pass: {name} refused")
        return f

    def inert(name):
        def f(*a, **k):
            guard.refused.append({"event": "call", "what": name})
            return False
        return f
    for n in LEADER_STEPS:
        g[n] = refused(n)
    taskunit.kill, taskunit.stop = inert("taskunit.kill"), inert("taskunit.stop")
    taskunit.Handle.terminate = lambda self, sig: inert("Handle.terminate")()
    broker.stop_units = inert("broker.stop_units")


def summary(root, result=None):
    """The shadow pass's result (shadow-result.json), the stub calls and the worker.log events it wrote."""
    out = dict(result or {})
    if not out:
        try:
            with open(os.path.join(root, "shadow-result.json"), encoding="utf-8") as fh:
                out = json.load(fh)
        except (OSError, ValueError):
            out = {"ok": False, "error": "the shadow pass wrote no result"}
    calls = []
    try:
        with open(os.path.join(root, "stub-calls.jsonl"), encoding="utf-8") as fh:
            calls = [json.loads(ln) for ln in fh if ln.strip()]
    except (OSError, ValueError):
        pass
    out["stub_calls"] = calls
    events = []
    try:
        with open(os.path.join(root, "data", "worker.log"), encoding="utf-8") as fh:
            for ln in fh:
                try:
                    events.append(json.loads(ln).get("event"))
                except ValueError:
                    pass
    except OSError:
        pass
    out["events"] = events
    return out


def actions(summary_doc):
    """A comparable list of what a pass tried: stub calls (tool and verb), refusals (event) and log events."""
    acts = []
    for c in summary_doc.get("stub_calls") or []:
        verb = next((a for a in c.get("argv") or [] if not str(a).startswith("-")), "")
        acts.append(f"call {c.get('tool')} {verb}".rstrip())
    for r in summary_doc.get("refused") or []:
        acts.append(f"refused {r.get('event')}")
    for e in summary_doc.get("events") or []:
        acts.append(f"log {e}")
    return acts


if __name__ == "__main__":                            # nothing to run on its own
    sys.exit("worker/shadow.py is used by dispatch.py --shadow; it has no command of its own")
