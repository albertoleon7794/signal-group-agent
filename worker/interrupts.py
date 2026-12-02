"""Harness interruptions keep their approval (2026-11-29 proposal, section 2).

A task the harness interrupts (a stop, a drain-restart, a config-stale exit, a crash) is requeued
ONCE on its own approval (B9.3: a SIGUSR1 handover never counts: the task keeps running and the next
leader adopts it; only a unit that is then gone without an exit record is recovered, as "unit-lost") and continues in its kept worktree. A cancel ends it for good, and so does
The owner's owner stop (heartbeat.py: stop reason "owner_stop"). The requeue goes through the existing
host-side retry queue (housekeep.queue_put into <state dir>/retry-queue, which no sandbox can reach)
and is booked in retries.json under the order, slot "requeue" (housekeep.RetryBook), so it happens
at most once per order however often the harness stops.

Durable: when a task starts, the dispatcher writes <state dir>/runs/<id>.job.json (the job's task,
approved text and approval refs). A graceful stop requeues from memory; after a crash, the next start
(recover_orphans) requeues from that file, with the cause taken from the run record
(heartbeat.previous_cause). Only standalone orders are requeued: upkeep passes and backlog or
sequence parts have their own flows (their parts are marked failed as before).

Pure: paths, the clock and the "was it pushed" answer are passed in."""
import json, os, time
import sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "scripts"))   # scripts/branchprefix.py
import branchprefix  # noqa: E402

import housekeep
import statefmt  # the state-file registry (B9.6)

KIND = "interrupted"
CONTINUE = "continue from here"           # the stop marker asks the worker to end its report with this


def job_path(state_dir, tid):
    return os.path.join(state_dir, "runs", tid + ".job.json")


def eligible(job):
    task = job.get("task") or {}
    return not (job.get("review") or job.get("backlog") or job.get("sequence_ctx")
                or any(task.get(k) for k in ("review_pass", "merge_pass", "restack_pass", "segment", "by")))


def save_job(state_dir, job):
    """Record what a requeue needs (eligible jobs only). Returns the path or None."""
    if not eligible(job):
        return None
    p = job_path(state_dir, job["tid"])
    os.makedirs(os.path.dirname(p), mode=0o750, exist_ok=True)
    rec = {"tid": job["tid"], "task": job["task"], "text": job.get("text") or "", "approval": job.get("approval"),
           "auth_ts": job.get("auth_ts"), "msg_ts": job.get("msg_ts"), "order": job.get("order") or job["tid"],
           "retry_of": job.get("retry_of"), "retry_kind": job.get("retry_kind")}
    tmp = p + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640), "w", encoding="utf-8") as fh:
        json.dump(statefmt.stamp(p, rec), fh)
    os.replace(tmp, p)
    return p


def load_job(state_dir, tid):
    try:
        with open(job_path(state_dir, tid), encoding="utf-8") as fh:
            o = json.load(fh)
    except (OSError, ValueError):
        return None
    o = statefmt.accept(job_path(state_dir, tid), o)
    return o if isinstance(o, dict) and o.get("tid") == tid and isinstance(o.get("task"), dict) else None


def drop_job(state_dir, tid):
    try:
        os.unlink(job_path(state_dir, tid))
    except OSError:
        pass


def interrupted_by_harness(status, reason, stdout, stopping):
    """Whether a finished run counts as interrupted by the harness. `reason`: the dispatcher's stop
    reason (None when it is not stopping); `stopping`: the run had a stop window. A run that ended
    "interrupted" during a stop, or ended by itself during the stop window with "Continue from here"
    (it wrapped up unfinished, as the stop marker asks), counts; a cancel, a revoke, a timeout or an
    owner stop never does."""
    if reason is None or reason in ("owner_stop", "handover"):   # B9.3: a handover never interrupts a task
        return False
    if status == "interrupted":
        return True
    return bool(stopping and status in ("done", "failed") and CONTINUE in (stdout or "").lower())


def schedule(rec, tid, new_tid, cause, detail, resume, pushed, retries_path, queue_dir, now=None):
    """Requeue the job `rec` (save_job's record) once as `new_tid`. `resume`: {"worktree", "branch",
    "base", "base_sha"} when its worktree is kept, else None; `pushed`: the branch is on the remote.
    Returns (True, text) or (False, why)."""
    now = time.time() if now is None else now
    task = rec["task"]
    order = rec.get("order") or tid
    ok, e = housekeep.RetryBook(retries_path).claim(order, KIND, tid, new_tid, now)
    if not ok:
        return False, f"{e}: it is not requeued again. To continue, the owner's new go-ahead is needed."
    nt = dict(task, id=new_tid)
    branch = (resume or {}).get("branch")
    how = "starting over (nothing was kept or pushed)"
    if resume and resume.get("worktree"):
        how = f"continuing in its kept worktree {resume['worktree']} (branch {branch})"
    elif pushed and branch and not nt.get("pr"):
        nt["branch"] = branch                         # continue the pushed work, not start over
        nt.pop("base_commit", None)
        how = f"continuing the pushed branch {branch}"
    elif nt.get("pr") or nt.get("branch"):
        how = "continuing its PR or branch from the remote"
    note = (f"[dispatcher] This run resumes task {tid}, which the harness interrupted ({cause}). "
            + ("Its worktree is kept as it was: check git status and git log first, then continue from where it "
               "stopped." if resume and resume.get("worktree") else "Continue from where the earlier run stopped."))
    nt["note"] = ((str(task.get("note")) + "\n\n") if task.get("note") else "") + note
    housekeep.queue_put(queue_dir, new_tid, {
        "tid": new_tid, "of": tid, "order": order, "kind": KIND, "due": now, "detail": (detail or "")[:300],
        "resume": resume if resume and resume.get("worktree") else None,
        "job": {"task": nt, "text": rec.get("text") or "", "approval": rec.get("approval"),
                "auth_ts": rec.get("auth_ts"), "msg_ts": rec.get("msg_ts")}})
    text = (f"Task {tid} on {task.get('repo')} was interrupted by the harness ({cause}"
            + (f": {detail[:200]}" if detail else "") + f"). It is requeued once, as task {new_tid}, under the same "
            f"approval (no new 👍), {how}; it starts when the dispatcher runs again. This is the order's only "
            f"requeue. To stop it: task.py cancel {new_tid}.")
    return True, text


def check_resume(resume, root, busy, head_branch):
    """(True, "") when the kept worktree in `resume` can be reused: under the worktrees `root`, not
    held by a running task, and still on its branch (`head_branch(dir)` -> the checked-out branch or
    None). Else (False, why)."""
    if not isinstance(resume, dict):
        return False, "no kept worktree recorded"
    wt, branch = resume.get("worktree"), resume.get("branch")
    if not (isinstance(wt, str) and isinstance(branch, str) and branch.startswith(branchprefix.current())):
        return False, "the kept worktree record is incomplete"
    o = os.path.normpath(wt)
    if not o.startswith(os.path.normpath(root).rstrip("/") + "/"):
        return False, f"{wt} is not under the worker's worktrees"
    if not os.path.isdir(o):
        return False, f"the kept worktree {wt} is gone"
    if o in {os.path.normpath(b) for b in busy if b}:
        return False, f"{wt} is in use by a running task"
    got = head_branch(o)
    if got != branch:
        return False, f"{wt} is on {got or 'a detached HEAD'}, not {branch}"
    return True, ""
