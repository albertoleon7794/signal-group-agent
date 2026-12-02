"""Durable run records, the leader epoch and the handover file (blue/green B9.2).

A worker task runs in its own unit (B9.1, taskunit), so it can outlive the dispatcher that launched it.
What the next dispatcher needs to adopt it lives in files, never only in memory:

- runs/<id>.run.json: the unit (taskunit.Handle.to_record), the task log offset, wall-clock deadlines
  (`started_wall`, `timeout_s`, ...), the nonce, `owner_epoch`, the release that launched it, and `ctx`, the
  plain-JSON context the result step needs (dispatch.finish_run). Written right after the unit starts,
  updated as the run goes, removed once the result is recorded (the task file's move from tasks/running to
  tasks/done is the commit point; a run.json whose running/ file is gone is stale and only removed).
- leader.json: {epoch, pid, start, release, at}. Written right after dispatch.lock is taken; the epoch goes
  up by one with every leader. A run record carries the epoch of the leader that owns it; a dispatcher never
  acts on a record whose owner_epoch is higher than its own (a stale leader that somehow survived).
- handover.json: written (fsynced) by a leader that hands over on SIGUSR1, listing the tasks it left
  running; it exits only after this write succeeded. The next leader reads it as a cross-check (adoption
  itself works from run.json and the units, so a missing handover file loses nothing).
- runs/<id>.exit.json: written by wkrun (stdlib only, no statefmt import: it stays stable across releases),
  version 0; read through statefmt.accept.

Every file goes through statefmt (stamp on write, accept on read)."""
import json, os, time

import statefmt


def run_path(state_dir, tid):
    return os.path.join(state_dir, "runs", tid + ".run.json")


def exit_path(state_dir, tid):
    return os.path.join(state_dir, "runs", tid + ".exit.json")


def leader_path(state_dir):
    return os.path.join(state_dir, "leader.json")


def handover_path(state_dir):
    return os.path.join(state_dir, "handover.json")


def _write(path, obj, mode=0o640):
    """stamp() and write atomically, fsynced (file and dir): these files must survive a crash or a power cut
    right after the write, because the next leader acts on them."""
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o750, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w", encoding="utf-8") as fh:
        json.dump(statefmt.stamp(path, obj), fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    try:
        fd = os.open(d, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _read(path):
    """The accepted object, None when missing or not JSON. StateVersionError propagates (never treated as empty)."""
    try:
        with open(path, encoding="utf-8") as fh:
            obj = json.load(fh)
    except (OSError, ValueError):
        return None
    obj = statefmt.accept(path, obj)
    return obj if isinstance(obj, dict) else None


# ------------------------------------------------------------------------------------------ run records

def save_run(state_dir, tid, rec):
    _write(run_path(state_dir, tid), dict(rec, tid=tid))


def load_run(state_dir, tid):
    rec = _read(run_path(state_dir, tid))
    return rec if rec and rec.get("tid") == tid else None


def update_run(state_dir, tid, **fields):
    """Merge `fields` into the record; False when there is none (the run finished meanwhile)."""
    rec = load_run(state_dir, tid)
    if rec is None:
        return False
    rec.update(fields)
    save_run(state_dir, tid, rec)
    return True


def drop_run(state_dir, tid):
    try:
        os.unlink(run_path(state_dir, tid))
    except OSError:
        pass


def run_ids(state_dir):
    import re
    try:
        names = os.listdir(os.path.join(state_dir, "runs"))
    except OSError:
        return []
    return sorted(n[:-9] for n in names if n.endswith(".run.json") and re.match(r"^T\d{14}-[0-9a-f]{6}$", n[:-9]))


def load_exit(path):
    """wkrun's exit record (version 0, read through statefmt.accept); None when missing."""
    try:
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        return {"code": None, "error": f"unreadable exit.json: {e}"}
    if not isinstance(rec, dict):
        return {"code": None, "error": "exit.json is not an object"}
    return statefmt.accept(path, rec)


# ------------------------------------------------------------------------------------------ leader

def proc_start_time(pid):
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            return int(fh.read().rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def take_leadership(state_dir, release=None, pid=None, now=None):
    """Called right after dispatch.lock is taken: epoch = the previous leader's + 1. Returns (epoch, previous
    record or None). Raises OSError when leader.json cannot be written (the caller refuses to lead)."""
    prev = _read(leader_path(state_dir))
    last = prev.get("epoch") if prev else 0
    last = last if isinstance(last, int) and not isinstance(last, bool) and last >= 0 else 0
    pid = pid or os.getpid()
    rec = {"epoch": last + 1, "pid": pid, "start": proc_start_time(pid), "release": release,
           "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}
    _write(leader_path(state_dir), rec)
    return rec["epoch"], prev


def read_leader(state_dir):
    return _read(leader_path(state_dir))


# ------------------------------------------------------------------------------------------ handover

def write_handover(state_dir, epoch, tasks, release=None, pid=None, now=None):
    """The handing-over leader's last write; raises OSError when it fails (the leader then keeps running)."""
    _write(handover_path(state_dir), {"epoch": epoch, "pid": pid or os.getpid(), "release": release,
                                      "tasks": sorted(tasks),
                                      "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))})


def take_handover(state_dir):
    """Read and remove handover.json (the new leader's cross-check); None when there is none."""
    p = handover_path(state_dir)
    rec = _read(p)
    try:
        os.unlink(p)
    except OSError:
        pass
    return rec
