"""Hotfix 1130, bug 2: cancels and revokes come before any start. Pure helpers.

On 2026-11-30 two restack passes started at 20:59:17 and 20:59:27 although cancel requests for them had
been waiting since 20:58:09 and 20:58:39: the dispatcher read tasks/cancel/ once at the top of a pass,
then spent minutes preparing the starts (fetches, the sign-off check) without looking again. Now every
start, queue drain, backlog part start, retry start and merge step first applies whatever cancel, revoke
or backlog-cancel request is waiting (dispatch.flush_cancels), and a job is checked again just before it
spends anything or moves to running/ (dispatch.cancel_checkpoint).
"""
import os

REQUEST_DIRS = ("cancel", "revoke", "backlog-cancel")


def pending(tasks_dir):
    """True when a cancel, revoke or backlog-cancel request file is waiting under `tasks_dir`. Cheap: one
    listdir per directory; a missing directory counts as empty."""
    for d in REQUEST_DIRS:
        try:
            names = os.listdir(os.path.join(tasks_dir, d))
        except OSError:
            continue
        if any(n.endswith(".json") and not n.startswith(".") for n in names):
            return True
    return False


def blocked(tid, src_gone=False, named=False, backlog_state=None, authority_why=None):
    """None when job `tid` may still start after the waiting requests were applied; else why not.
      src_gone: its queue file is gone (a cancel took it out of the queue and wrote its result);
      named: a cancel request named it by id (or --all) although it was in neither the queue nor running,
             e.g. a backlog part or a retry that was being prepared;
      backlog_state: the state of the backlog or sequence it is a part of (None: not a part);
      authority_why: for a review, merge or restack pass, why its grant or order no longer holds (a revoke,
             or the cancel of another task on the same PR, revoked it); None when it still holds."""
    if src_gone:
        return f"{tid} was cancelled before it started"
    if named:
        return f"a cancel request named {tid} before it started"
    if backlog_state is not None and backlog_state != "active":
        return f"its backlog was {backlog_state} before the part started"
    if authority_why:
        return f"its standing approval ended before it started: {authority_why}"
    return None
