"""Worker tasks as transient user services (B9.1, blue/green design Q1 options A and C).

A task's claude runs under worker/bin/wkrun in its own unit, wktask-<task id>, started with
`systemd-run --user`, so it is no longer a child of the dispatcher: the stream-json goes to a file
(runs/<id>.stream.jsonl, followed by tasklog.TaskLog.follow) and the exit status to
runs/<id>.exit.json, both written by wkrun. The unit has:

- CollectMode=inactive-or-failed: a finished or failed unit is unloaded at once, so failures never
  pile up in the user manager (a pile of ~34k failed units once froze `systemctl --user`);
- RuntimeMaxSec = the task timeout + BACKSTOP (D-BG10): with no dispatcher to stop it, systemd
  sends SIGTERM (wkrun forwards it and records it in exit.json), then SIGKILL after STOP_TIMEOUT;
- Type=exec, so systemd-run fails at once when wkrun cannot be executed;
- UMask = the dispatcher's own (a unit would otherwise get the manager's 0022, and files a worker
  creates in a shared tree must stay group-writable).

Everything goes through SW_SYSTEMD_RUN / SW_SYSTEMCTL (default systemd-run / systemctl), so the
tests use fakes (tests/fixtures/fake-systemd) and never touch a real manager. There is no direct-
child fallback: when the unit cannot be started, launch() raises LaunchError and the caller refuses
(docs/OPERATING.md, A-B9.1-1).

A Handle is the in-memory view of one running unit. to_record()/from_record() is the seam for B9.2:
the durable run.json will store that record (plus the log offset and wall-clock deadlines) so the
next dispatcher can rebuild a Handle and adopt the unit instead of starting a new one."""
import json, os, re, signal, subprocess, sys, time

import runrec



def unit_prefix():
    """SW_UNIT_PREFIX (default empty), put before wktask-/wkbuild-: a smoke run on the real user manager
    (tools/smoke_systemd.py) names its units so they never match a live unit's name or its `wktask-*` glob.
    Refuses (ValueError) rather than ignore a value systemd would not take as part of a unit name."""
    p = os.environ.get("SW_UNIT_PREFIX") or ""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{0,40}", p):
        raise ValueError(f"SW_UNIT_PREFIX {p!r}: only letters, digits, '_', '.' and '-' (at most 40)")
    return p


PREFIX = unit_prefix() + "wktask-"
BACKSTOP = 15 * 60                     # RuntimeMaxSec = timeout + this (D-BG10)
STOP_TIMEOUT = 30                      # TimeoutStopSec: SIGTERM -> SIGKILL when systemd stops the unit
CALL_TIMEOUT = 15.0                    # each systemd-run / systemctl call
POLL = 0.1                             # exit.json polling while waiting
LIVE_EVERY = 2.0                       # liveness checks while waiting, at most this often
WKRUN = os.path.join(os.path.dirname(os.path.realpath(__file__)), "bin", "wkrun")


class LaunchError(Exception):
    pass


def systemd_run():
    return os.environ.get("SW_SYSTEMD_RUN") or "systemd-run"


def systemctl():
    return os.environ.get("SW_SYSTEMCTL") or "systemctl"


def unit_name(tid):
    return PREFIX + tid


def paths(runs_dir, tid, kind="task"):
    """The files of one run, by role. B9.4: a wk-build unit (kind "build", key = the request number in its
    task's build dir) writes plain text, so its stdout is <n>.out rather than a stream-json file."""
    j = lambda x: os.path.join(runs_dir, tid + x)    # noqa: E731
    return {"stream": j(".out" if kind == "build" else ".stream.jsonl"), "err": j(".err"), "exit": j(".exit.json"),
            "prompt": j(".prompt"), "env": j(".env.json")}


def _ctl(*args, timeout=CALL_TIMEOUT):
    return subprocess.run([systemctl(), "--user", "--no-pager", *args], capture_output=True, text=True,
                          timeout=timeout, stdin=subprocess.DEVNULL)


def proc_start_time(pid):
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            rest = fh.read().rsplit(")", 1)[1].split()
        return None if rest[0] in ("Z", "X") else int(rest[19])
    except (OSError, IndexError, ValueError):
        return None


def current_umask():
    """This process's umask, read without changing it (os.umask() would race the other threads);
    0o002 when /proc does not say. A unit starts with the manager's umask, not ours, so it is passed
    on: the dispatcher's unit runs with UMask=0002 for a group-shared tree."""
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("Umask:"):
                    return int(line.split()[1], 8)
    except (OSError, ValueError, IndexError):
        pass
    return 0o002


def _write_private(path, data, mode):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as fh:
        fh.write(data)


def _rm(*ps):
    for p in ps:
        try:
            os.unlink(p)
        except OSError:
            pass


def launch(tid, cmd, cwd, env, prompt, runs_dir, timeout_s, python=None, description=None, unit=None,
           kind="task", runtime_max=None):
    """Start wktask-<tid> running `cmd` under wkrun. Returns a Handle; raises LaunchError (nothing
    left running, the prompt and env files removed) when systemd-run fails. B9.4: a wk-build runs the
    same way as `unit` (wkbuild-<task>-<n>), kind "build", key `tid` = the request number, no prompt
    (stdin is /dev/null) and its own `runtime_max`."""
    os.makedirs(runs_dir, mode=0o750, exist_ok=True)
    p = paths(runs_dir, tid, kind)
    _rm(p["stream"], p["exit"], p["err"])
    if prompt is not None:
        _write_private(p["prompt"], prompt.encode("utf-8"), 0o600)
    _write_private(p["env"], json.dumps(env).encode("utf-8"), 0o600)
    unit = unit or unit_name(tid)
    runtime_max = int(runtime_max if runtime_max is not None else timeout_s + BACKSTOP)
    argv = [systemd_run(), "--user", "--quiet", f"--unit={unit}", "--service-type=exec",
            f"--description={description or 'the agent worker task ' + tid}",
            "--property=CollectMode=inactive-or-failed", f"--property=RuntimeMaxSec={runtime_max}",
            f"--property=TimeoutStopSec={STOP_TIMEOUT}", "--property=KillMode=control-group",
            f"--property=UMask={current_umask():04o}",
            "--", python or sys.executable, "-I", WKRUN, "--out", p["stream"], "--err", p["err"],
            "--exit", p["exit"], *(("--prompt", p["prompt"]) if prompt is not None else ()),
            "--env-file", p["env"], "--cwd", cwd, "--", *cmd]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=CALL_TIMEOUT, stdin=subprocess.DEVNULL)
        err = None if r.returncode == 0 else f"systemd-run exited {r.returncode}: {(r.stderr or r.stdout).strip()[:300]}"
    except subprocess.TimeoutExpired:
        err = f"systemd-run did not return within {CALL_TIMEOUT:g} s"
    except OSError as e:
        err = f"systemd-run could not run: {e}"
    if err:
        _rm(p["prompt"], p["env"])
        if "did not return" in err:          # it may still have started: never leave it behind
            stop(unit)
        raise LaunchError(err)
    h = Handle(tid, unit, runs_dir, runtime_max=runtime_max, kind=kind)
    h.pid = main_pid(unit)
    h.start = proc_start_time(h.pid) if h.pid else None
    return h


def main_pid(unit):
    try:
        r = _ctl("show", "-p", "MainPID", "--value", unit)
        pid = int((r.stdout or "0").strip() or 0)
        return pid if pid > 1 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def is_active(unit):
    """True (active/activating/deactivating), False, or None when systemctl could not say."""
    try:
        r = _ctl("is-active", unit)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (r.stdout or "").strip() in ("active", "activating", "deactivating", "reloading")


def kill(unit, sig):
    try:
        r = _ctl("kill", f"--signal={signal.Signals(sig).name}", unit)
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def stop(unit):
    """Best effort, without waiting for the stop job."""
    try:
        return _ctl("stop", "--no-block", unit).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


class Handle:
    """One task unit. poll() is the exit record once wkrun wrote it; alive() asks the kernel first
    (the main pid and its start time) and systemd only when the pid is unknown."""

    def __init__(self, tid, unit, runs_dir, pid=None, start=None, runtime_max=None, kind="task"):
        self.tid, self.unit, self.runs_dir, self.kind = tid, unit, runs_dir, kind
        self.pid, self.start, self.runtime_max = pid, start, runtime_max
        self.files = paths(runs_dir, tid, kind)
        self._live_at, self._live = 0.0, True

    def to_record(self):
        rec = {"tid": self.tid, "unit": self.unit, "pid": self.pid, "start": self.start,
               "runtime_max": self.runtime_max, "stream": self.files["stream"], "exit": self.files["exit"]}
        if self.kind != "task":
            rec["kind"] = self.kind
        return rec

    @classmethod
    def from_record(cls, rec, runs_dir):
        return cls(rec["tid"], rec["unit"], runs_dir, rec.get("pid"), rec.get("start"), rec.get("runtime_max"),
                   "build" if rec.get("kind") == "build" else "task")

    def poll(self):
        return runrec.load_exit(self.files["exit"])   # B9.2: through statefmt.accept (wkrun writes version 0)

    def alive(self):
        if self.pid:
            return proc_start_time(self.pid) == self.start if self.start is not None else proc_start_time(self.pid) is not None
        a = is_active(self.unit)
        return True if a is None else a          # systemd could not say: assume it still runs

    def wait(self, timeout):
        """The exit record, a {"code": None, "error": ...} record when the unit ended without one, or
        None when it still runs after `timeout` s."""
        end = time.monotonic() + max(0.0, timeout)
        while True:
            rec = self.poll()
            if rec is not None:
                return rec
            now = time.monotonic()
            if now - self._live_at >= LIVE_EVERY or now >= end:
                self._live_at = now
                self._live = self.alive()
                if not self._live:
                    rec = self.poll()            # wkrun writes exit.json just before it exits
                    return rec if rec is not None else {"code": None, "error": "the unit ended without an exit record"}
            if now >= end:
                return None
            time.sleep(min(POLL, max(0.0, end - now)))

    def terminate(self, sig):
        """Signal every process in the unit; falls back to the process group when systemctl fails."""
        if kill(self.unit, sig):
            return True
        if self.pid and self.start is not None and proc_start_time(self.pid) == self.start:
            try:
                os.killpg(self.pid, sig)
                return True
            except OSError:
                return False
        return False

    def cleanup(self, keep_stream=False):
        """Remove the run's private files once its result is taken: the prompt, the env file (wkrun
        normally deleted it already) and the raw stream unless asked to keep it. exit.json stays."""
        _rm(self.files["prompt"], self.files["env"], *(() if keep_stream else (self.files["stream"],)))
