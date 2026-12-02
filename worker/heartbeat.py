"""The dispatcher's heartbeat, its run and stop record, and the minimal stall check (2026-11-29,
proposal "worker status tracking and agent-initiated restart", items 1.1, 1.2 and 3).

Files (all written atomically: a temp file, then os.replace):
  - <agent data>/status.json   the heartbeat, every INTERVAL s while the dispatcher runs, and a last
                               write with state "stopped" and the stop reason when it exits. The
                               agent reads it (task.py health; task.py notify raises DISPATCHER DOWN
                               when it is older than DOWN_AFTER s). The agent can write its data dir,
                               so nothing host-side trusts this copy.
  - <state dir>/status.json    the same, host only: the copy the supervisor (worker/supervisor.py)
                               decides on. Neither sandbox can read or write the state dir.
  - <state dir>/dispatcher-run.json
                               this run: pid, start, state "running", then "stopped" with the reason.
                               A record still "running" at the next start means the last dispatcher
                               died without recording a stop (SIGKILL, OOM, a reboot): cause "crash".
  - <state dir>/stop-intent.json
                               written by the supervisor just before it stops the dispatcher (an
                               agent-requested restart, or the owner's owner stop); the dispatcher reads
                               it when the signal arrives, so the stop carries that reason instead of
                               a bare "signal". Only an intent for this pid and under INTENT_MAX_AGE s
                               old counts.

Stop reasons: "signal" (SIGTERM/SIGINT with no intent: systemctl stop, a deploy, Ctrl-C), "restart"
(the supervisor's drain-restart), "owner_stop" (the owner's explicit stop: supervisor.py stop --owner),
"config_stale" (the rendered settings no longer match config.json), "crash" (an exception, with a
traceback summary, or no stop record at all), "exit" (any other exit with a message). Every reason
but owner_stop is a harness interruption: a task it interrupts is requeued once on its own approval
(worker/interrupts.py).

Alarms (items 1.3 and 1.6): TASK STALLED and CONFIG DRIFT events, once per episode, after each write.

Pure where it can be: the clock, paths and snapshot callables are passed in, so tests drive them."""
import calendar, contextlib, hashlib, json, os, secrets, subprocess, threading, time, traceback

import statefmt  # the state-file registry (B9.6): _schema stamps and read ranges

INTERVAL = 30                              # seconds between heartbeat writes
DOWN_AFTER = 120                           # a heartbeat older than this: the dispatcher is down (or wedged)
STALL_MINUTES = 20                         # a running task with no output for this long is stalled
INTENT_MAX_AGE = 900
REASONS = ("signal", "restart", "owner_stop", "config_stale", "crash", "exit", "handover")   # B9.2: SIGUSR1
HARNESS_REASONS = ("signal", "restart", "config_stale", "crash", "exit")
SCAN_LIMIT = 3000                          # files looked at per worktree for its newest change
SKIP_DIRS = {".git", "node_modules", "target", "dist", "build", "out", ".next", ".nuxt", ".turbo", ".gradle",
             "__pycache__", ".venv", "venv", ".cache"}


def iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


def write_json(path, obj, mode=0o640):
    os.makedirs(os.path.dirname(path), mode=0o750, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w", encoding="utf-8") as fh:
        json.dump(statefmt.stamp(path, obj), fh, indent=1)
        fh.write("\n")
    os.replace(tmp, path)


def read_json(path):
    """A JSON object file, checked and accepted by statefmt (raises StateVersionError on a version this
    release cannot read); None when it is missing, not JSON or not an object."""
    try:
        with open(path, encoding="utf-8") as fh:
            o = json.load(fh)
    except (OSError, ValueError):
        return None
    o = statefmt.accept(path, o)
    return o if isinstance(o, dict) else None


def parse_applied(path):
    """config.applied (session/srvconfig.sh): {"commit", "sha256", "applied"}; {} when unreadable."""
    out = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                k, _, v = line.strip().partition(" ")
                if k in ("commit", "sha256", "applied") and v:
                    out[k] = v[:200]
    except OSError:
        pass
    return out


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def config_drift(config_path, applied_path):
    """Item 1.6: None while the installed config.json is the file the last `install.sh --apply-config`
    installed (its sha256 is the one config.applied records), else {"why", "installed_sha256",
    "recorded_sha256", "commit"}: a hand edit of the installed copy, which the next apply overwrites.
    None also when nothing was ever applied (no config.applied, or one without a sha256: no shared
    source on this machine), since there is then nothing to drift from.

    This reads only the agent home. The source repo (the shared config source, SAS_SRV_CONFIG) is never read at run
    time (a shared-machine convention); whether the source is ahead of the installed
    copy is install.sh --check's and worker/start.sh's warning at launch (srv_drift_warn)."""
    rec = parse_applied(applied_path)
    if not rec.get("sha256"):
        return None
    try:
        got = file_sha256(config_path)
    except OSError as e:
        return {"why": f"the installed config.json cannot be read ({e.strerror or e})", "installed_sha256": None,
                "recorded_sha256": rec["sha256"], "commit": rec.get("commit")}
    if got == rec["sha256"]:
        return None
    return {"why": (f"the installed config.json was changed after the last apply (commit "
                    f"{(rec.get('commit') or '?')[:12]}, {rec.get('applied') or '?'}): a hand edit the next "
                    "install.sh --apply-config overwrites. Put the change in the source and apply it"),
            "installed_sha256": got, "recorded_sha256": rec["sha256"], "commit": rec.get("commit")}


def harness_commit(repo_dir):
    try:
        r = subprocess.run(["git", "-C", repo_dir, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
        return r.stdout.strip()[:40] if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def proc_start(pid):
    """The start time (clock ticks since boot) of process `pid`, or None."""
    try:
        with open(f"/proc/{int(pid)}/stat", encoding="utf-8", errors="replace") as fh:
            return int(fh.read().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError, TypeError):
        return None


def pid_is_dispatcher(pid, start=None):
    """True when `pid` is alive, runs dispatch.py, and (when given) started at `start`."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            cmd = fh.read().split(b"\0")
    except OSError:
        return False
    if not any(c.endswith(b"dispatch.py") for c in cmd):
        return False
    return start is None or proc_start(pid) == start


def in_unit(unit, cgroup_file="/proc/self/cgroup"):
    """True when this process runs in systemd unit `unit` (its cgroup path names <unit>.service)."""
    try:
        with open(cgroup_file, encoding="utf-8", errors="replace") as fh:
            return any(line.rstrip("\n").split("/")[-1] == unit + ".service" for line in fh)
    except OSError:
        return False


def _gitdir_files(wt):
    """The worktree's own git dir files that change on add/commit/checkout (index, HEAD, logs/HEAD)."""
    try:
        with open(os.path.join(wt, ".git"), encoding="utf-8") as fh:
            line = fh.read(4096).strip()
    except OSError:
        return [os.path.join(wt, ".git", n) for n in ("index", "HEAD")]
    if not line.startswith("gitdir:"):
        return []
    g = line.split(":", 1)[1].strip()
    g = g if os.path.isabs(g) else os.path.join(wt, g)
    return [os.path.join(g, n) for n in ("index", "HEAD", "ORIG_HEAD", os.path.join("logs", "HEAD"))]


def newest_mtime(paths, worktree=None, limit=SCAN_LIMIT):
    """The newest mtime among `paths` (files or dirs, missing ones skipped) and, with `worktree`, its
    files (at most `limit`, skipping .git and build output) and its git dir's index/HEAD/logs. None
    when nothing is found. The fallback for "last worker output" when a run has no live task log
    (worker/tasklog.py, item 1.4): a run that started before it was deployed."""
    best = None

    def see(p):
        nonlocal best
        try:
            m = os.stat(p).st_mtime
        except OSError:
            return
        best = m if best is None or m > best else best
    for p in paths:
        if p:
            see(p)
    if worktree and os.path.isdir(worktree):
        for p in _gitdir_files(worktree):
            see(p)
        n, stack = 0, [worktree]
        while stack and n < limit:
            d = stack.pop()
            try:
                it = list(os.scandir(d))
            except OSError:
                continue
            for e in it:
                n += 1
                if n >= limit:
                    break
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.name not in SKIP_DIRS:
                            stack.append(e.path)
                        see(e.path)
                    elif e.is_file(follow_symlinks=False):
                        m = e.stat(follow_symlinks=False).st_mtime
                        best = m if best is None or m > best else best
                except OSError:
                    continue
    return best


def snapshot(active, held, backlogs, queue_dir, retry_entries, activity, now):
    """The variable part of status.json. `active`: the dispatcher's {tid: entry}; `held`: ids waiting
    for --after-pr; `backlogs`: {bid: backlog}; `retry_entries`: [(path, entry)] of the retry queue;
    `activity(tid, entry)`: the newest output time (epoch s) or None."""
    running = []
    for tid, a in sorted(list(active.items())):
        last = None
        try:
            last = activity(tid, a)
        except Exception:                     # never fail a heartbeat over one task
            pass
        running.append({"id": tid, "repo": a.get("repo"), "phase": a.get("phase"), "branch": a.get("branch"),
                        "pr": a.get("pr"), "worktree": a.get("worktree"),
                        "stopping": a.get("stop_deadline") is not None,
                        "last_output": iso(last) if last else None,
                        "last_output_age_s": round(now - last) if last else None})
    try:
        queue = sorted(n[:-5] for n in os.listdir(queue_dir) if n.endswith(".json") and not n.startswith("."))
    except OSError:
        queue = []
    retries = []
    for _p, e in retry_entries:
        if isinstance(e, dict):
            retries.append({"id": e.get("tid"), "of": e.get("of"), "kind": e.get("kind"),
                            "due": iso(e["due"]) if isinstance(e.get("due"), (int, float)) else None})
    trains, active_backlogs = [], []
    for bid, b in sorted(backlogs.items()):
        if not isinstance(b, dict) or b.get("state") != "active":
            continue
        parts = b.get("parts") or []
        active_backlogs.append({"id": bid, "parts": len(parts),
                                "states": {s: sum(1 for p in parts if p.get("state") == s)
                                           for s in sorted({str(p.get("state")) for p in parts})}})
        for i, p in enumerate(parts):
            if p.get("state") == "merging":
                trains.append({"backlog": bid, "part": i + 1, "repo": p.get("repo"), "pr": p.get("pr"),
                               "phase": p.get("phase"), "since": p.get("phase_since")})
    return {"running": running, "queue": queue, "held": sorted(held), "retry_queue": retries,
            "backlogs": active_backlogs, "merge_trains": trains}


def stall_minutes(status, minutes=None):
    """The stall threshold: `minutes` when given, else the status's "stall_minutes" (worker.stall_minutes,
    written by the dispatcher), else STALL_MINUTES."""
    for v in (minutes, (status or {}).get("stall_minutes")):
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return v
    return STALL_MINUTES


def stalled(status, now, minutes=None):
    """[(task id, minutes since its last output)] for running worker phases quiet for stall_minutes().
    The one definition of "stalled": the stall alarm (Alarms, TASK STALLED), the supervisor's restart
    condition and task.py health all use it."""
    minutes = stall_minutes(status, minutes)
    out = []
    for r in (status or {}).get("running") or []:
        if not isinstance(r, dict) or r.get("phase") != "worker" or r.get("stopping"):
            continue
        last = r.get("last_output")
        t = parse_iso(last)
        if t is not None and now - t >= minutes * 60:
            out.append((str(r.get("id")), int((now - t) // 60)))
    return out


def parse_iso(s):
    """Epoch seconds of a "%Y-%m-%dT%H:%M:%SZ" string, or None."""
    try:
        return float(calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%SZ"))) if isinstance(s, str) else None
    except ValueError:
        return None



def age(status, now):
    """Seconds since the heartbeat was written, or None."""
    t = parse_iso((status or {}).get("updated_at"))
    return None if t is None else max(0.0, now - t)


def down(status, now, after=DOWN_AFTER):
    """(True, why) when the heartbeat says the dispatcher is down, else (False, why)."""
    if not status:
        return True, "no heartbeat (status.json is missing)"
    if status.get("state") == "stopped":
        return True, f"stopped at {status.get('stopped_at')} ({status.get('stop_reason')})"
    a = age(status, now)
    if a is None:
        return True, "the heartbeat has no time"
    if a > after:
        return True, f"the heartbeat is {round(a)} s old (more than {after} s)"
    return False, f"the heartbeat is {round(a)} s old"


# ------------------------------------------------------------------ the run record and the stop intent

def begin_run(path, pid, now=None):
    """Record this run; return the previous record (or None)."""
    prev = read_json(path)
    write_json(path, {"pid": pid, "proc_start": proc_start(pid), "started_at": iso(now), "state": "running"})
    return prev


def end_run(path, pid, reason, detail, now=None):
    rec = read_json(path) or {}
    if rec.get("pid") not in (None, pid):
        return
    rec.update(pid=pid, state="stopped", stop_reason=reason, stop_detail=(detail or "")[:600], stopped_at=iso(now))
    write_json(path, rec)


def previous_cause(prev):
    """(reason, detail) of the last dispatcher's end, from its run record; (None, None) when unknown."""
    if not isinstance(prev, dict):
        return None, None
    if prev.get("state") == "running":
        return "crash", (f"the previous dispatcher (pid {prev.get('pid')}, started {prev.get('started_at')}) ended "
                         "without recording a stop: it was killed, crashed hard or the machine restarted")
    r = prev.get("stop_reason")
    return (r if r in REASONS else "exit"), str(prev.get("stop_detail") or "")[:600]


def write_intent(path, reason, pid, why="", request=None, now=None):
    write_json(path, {"reason": reason, "pid": pid, "why": (why or "")[:300], "request": request,
                      "at": time.time() if now is None else now})


def take_intent(path, pid, now=None):
    """The supervisor's intent for this pid (and removes it), or None. Stale or foreign ones are removed."""
    o = read_json(path)
    if o is None:
        return None
    try:
        os.unlink(path)
    except OSError:
        pass
    now = time.time() if now is None else now
    at = o.get("at")
    if o.get("pid") != pid or not isinstance(at, (int, float)) or now - at > INTENT_MAX_AGE \
            or o.get("reason") not in ("restart", "owner_stop"):
        return None
    return o


def signal_cause(intent, signame):
    """(reason, detail) for a stop signal, given the intent take_intent() found (or None)."""
    if intent:
        why = intent.get("why") or "no reason given"
        if intent["reason"] == "restart":
            return "restart", f"drain-restart by the supervisor (request {intent.get('request')}): {why}"
        return "owner_stop", f"owner stop: {why}"
    return "signal", f"{signame} with no supervisor intent (systemctl stop, a deploy or Ctrl-C)"


def crash_summary(exc):
    """One line: the exception and the last three frames."""
    tb = traceback.extract_tb(exc.__traceback__)[-3:]
    where = " <- ".join(f"{os.path.basename(f.filename)}:{f.lineno} {f.name}" for f in reversed(tb))
    return f"{type(exc).__name__}: {str(exc)[:300]}" + (f" (at {where})" if where else "")


# ------------------------------------------------------------------ events for the agent

def write_event(tasks_dir, kind, text):
    """A line for the agent's second watch (task.py notify), the same format as dispatch.write_event."""
    d = os.path.join(tasks_dir, "events")
    os.makedirs(d, mode=0o750, exist_ok=True)
    eid = "E" + time.strftime("%Y%m%d%H%M%S", time.gmtime()) + "-" + secrets.token_hex(3)
    tmp = os.path.join(d, f".{eid}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"id": eid, "kind": kind, "at": iso(), "text": text}, fh)
    os.replace(tmp, os.path.join(d, eid + ".json"))
    return eid


# ------------------------------------------------------------------ alarms from the heartbeat

class Alarms:
    """Items 1.3 and 1.6: turns each heartbeat into events, once per episode. `emit(text)` writes one
    (dispatch.py: an event of kind "dispatcher", the path DISPATCHER STARTED/STOPPED take, which
    task.py notify prints as it is).
      - TASK STALLED <id> when a running worker phase has had no output for stall_minutes() (stalled()),
        then one line when the episode ends: output again (TASK STALL CLEARED), or the task left the
        worker phase or stopped running (TASK STALL ENDED).
      - CONFIG DRIFT when status["config_drift"] appears or changes (the first heartbeat is the start),
        CONFIG DRIFT CLEARED when it goes.
    A stopped heartbeat raises nothing."""

    def __init__(self, emit):
        self.emit, self.stalls, self.drift = emit, {}, None

    def check(self, status, now):
        if not isinstance(status, dict) or status.get("state") == "stopped":
            return
        mins = stall_minutes(status)
        cur = dict(stalled(status, now))
        rows = {str(r.get("id")): r for r in status.get("running") or [] if isinstance(r, dict)}
        for tid, quiet in sorted(cur.items()):
            if tid not in self.stalls:
                self.stalls[tid] = now - quiet * 60
                r = rows.get(tid, {})
                self.emit(f"TASK STALLED {tid}: no worker output for {quiet} min (the alarm is at {mins:g} min); "
                          f"repo {r.get('repo')}, branch {r.get('branch')}. Look at task.py tail {tid} and "
                          "task.py health; if it stays stalled, a restart is allowed (task.py dispatcher restart "
                          "--reason \"...\"), and DM the owner")
        for tid in sorted(set(self.stalls) - set(cur)):
            since = self.stalls.pop(tid)
            r = rows.get(tid)
            if r and r.get("phase") == "worker" and not r.get("stopping"):
                self.emit(f"TASK STALL CLEARED {tid}: worker output again after {round((now - since) / 60)} min "
                          "without any")
            else:
                self.emit(f"TASK STALL ENDED {tid}: " + ("it is no longer running (its result follows as "
                                                          "TASK FINISHED)" if not r else
                                                          f"it left the worker phase ({r.get('phase')}"
                                                          + (", stopping" if r.get("stopping") else "") + ")"))
        d = status.get("config_drift")
        key = (d.get("installed_sha256"), d.get("recorded_sha256")) if isinstance(d, dict) else None
        if key != self.drift:
            if key:
                self.emit(f"CONFIG DRIFT: {d.get('why')} (task.py health). DM the owner")
            elif self.drift is not None:
                self.emit("CONFIG DRIFT CLEARED: the installed config.json matches its last apply again")
            self.drift = key


# ------------------------------------------------------------------ the heartbeat thread

class Heartbeat:
    """Writes `meta` + snapshot() + {"updated_at", "state", "flags", "loop_at"} to every path in `paths`
    every `interval` s from a daemon thread, at once on start, on a flag change and on stop."""

    def __init__(self, paths, meta, snap, interval=INTERVAL, clock=time.time, on_error=None, after=None):
        self.paths, self.meta, self.snap, self.interval, self.clock = list(paths), dict(meta), snap, interval, clock
        self.on_error, self.after = on_error, after     # after(status, now): the alarms, after each write
        self.flags, self.loop_at, self.state, self.stop_info = {}, None, "running", {}
        self._ev, self._lock, self._th = threading.Event(), threading.Lock(), None

    def build(self):
        now = self.clock()
        try:
            body = self.snap(now)
        except Exception as e:                 # a heartbeat without detail beats none
            body = {"snapshot_error": str(e)[:300]}
        return {**self.meta, **body, "state": self.state, "flags": dict(self.flags),
                "loop_at": iso(self.loop_at) if self.loop_at else None, "updated_at": iso(now), **self.stop_info}

    def write(self):
        with self._lock:
            o = self.build()
            for p in self.paths:
                try:
                    write_json(p, o, 0o640)
                except OSError as e:
                    if self.on_error:
                        self.on_error(p, e)
            if self.after:
                try:
                    self.after(o, self.clock())
                except Exception as e:         # never fail a heartbeat over an alarm
                    if self.on_error:
                        self.on_error("alarms", e)
            return o

    def _run(self):
        while not self._ev.wait(self.interval):
            self.write()

    def start(self):
        self.write()
        self._th = threading.Thread(target=self._run, name="heartbeat", daemon=True)
        self._th.start()
        return self

    def tick(self):
        self.loop_at = self.clock()

    def set_state(self, state, **info):
        self.state = state
        self.stop_info.update(info)
        self.write()

    def set_flag(self, name, value):
        if self.flags.get(name) != value:
            self.flags[name] = value
            self.write()

    def stop(self, reason, detail):
        self._ev.set()
        self.state = "stopped"
        self.stop_info.update(stop_reason=reason, stop_detail=(detail or "")[:600], stopped_at=iso(self.clock()))
        return self.write()


CURRENT = None                             # the running dispatcher's Heartbeat, if any


@contextlib.contextmanager
def flag(name):
    """Mark a step (the merge step) in the heartbeat while it runs; a no-op without a heartbeat."""
    hb = CURRENT
    if hb is not None:
        hb.set_flag(name, True)
    try:
        yield
    finally:
        if hb is not None:
            hb.set_flag(name, False)
