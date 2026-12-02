#!/usr/bin/env python3
"""Throughput metrics, batch B8: the v2 ledger (<state dir>/metrics.jsonl). Stdlib only.

Every line is one event with the v2 envelope:
  v     2 (lines back-filled from worker.log by the report carry v 1 and mono null; they are never written here)
  ts    UTC wall clock, ISO-8601 with milliseconds and Z (time.time())
  mono  time.monotonic() seconds. Durations come from mono differences, never ts, so an NTP step cannot distort
        them; mono is valid only within one `boot`
  boot  /proc/sys/kernel/random/boot_id
  host  short hostname
  seq   per-process counter (orders lines with the same ms)
  ev    the event type (EVENTS)
  ids   task, repo, pr, backlog, part, sha, ... (null fields are left out)

Intervals are a `phase: "start"` line and a `phase: "end"` line with the same `iv` (uuid4 hex); the end carries
`dur_s` (from mono; from ts with `dur_from: "ts"` when the start was on another boot) and `end_reason` (ok,
restart, crash, superseded). An interval known only afterwards is one line with `started` and `ended`.
Heartbeat: `hb` every HB_SECONDS with the open `iv`s, so a report closes an interval a crashed process left open at
its last hb. At enable() the dispatcher inherits the previous process's open run intervals of the same boot (an
adopted run ends with its true duration) and closes every other open interval at the previous process's last line
with end_reason "restart".

The dispatcher feeds the ledger through three thin hooks: observe() from log() (one mapping, from_log(), turns
worker.log events into ledger events; the report applies the same mapping to old worker.log lines, so live and
back-filled data mean the same thing), phase() where a run changes phase, and flow() from the flow meter's tick
(idle spans and hb). GitHub facts (ready, reviews, CI runs, closes) are not emitted live: the report pulls them
read-only (design §D).

metrics.jsonl is a statefmt "jsonl" file at version 0 (A-B9.6-2): `v` is a field of the event envelope, not the
`_schema` stamp, so no state-format change is needed (A-B8-1).
"""
import json
import os
import socket
import threading
import time
import uuid

V = 2
NAME = "metrics.jsonl"
HB_SECONDS = 60.0
ROTATE_BYTES = 16 * 1024 * 1024
KEEP_ROTATED = 6

EVENTS = ("proc", "task", "run", "phase", "check", "ci", "wait", "idle", "pr", "review", "gitop", "handover",
          "deploy", "hb", "note")
# A dependency wait is re-logged at least once an hour while it lasts (dispatch.AFTER_REMIND), so one not seen for
# longer than this ended at its last sighting ("lapsed"): pre-1130 logs re-keyed backlog parts on every pass.
LEASE_S = {"dependency": 3600.0 + 600.0}
WAIT_ON = ("dependency", "wip_cap", "load", "claim", "running_task", "user_manager", "risk")

# Run-kind and reason classification (design §D "Classification rules")
CATEGORIES = ("meaningful", "rework", "busywork", "discarded")


def iso_ms(t):
    t = float(t)
    ms = int(round((t - int(t)) * 1000))
    if ms == 1000:
        t, ms = int(t) + 1, 0
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(int(t))) + f".{ms:03d}Z"


def parse_ts(v):
    """Epoch seconds from an ISO-8601 UTC string (with or without ms, Z or +00:00), epoch seconds or epoch ms;
    None when unreadable."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) / 1000.0 if v > 1e11 else float(v)
    if not isinstance(v, str):
        return None
    s = v.strip()
    if s.isdigit():
        return parse_ts(int(s))
    if len(s) < 19:
        return None
    try:
        base = time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    import calendar
    t = float(calendar.timegm(base))
    rest = s[19:]
    if rest.startswith("."):
        digits = ""
        for ch in rest[1:]:
            if not ch.isdigit():
                break
            digits += ch
        if digits:
            t += float("0." + digits)
        rest = rest[1 + len(digits):]
    if rest in ("", "Z", "z", "+00:00"):
        return t
    if len(rest) == 6 and rest[0] in "+-" and rest[3] == ":":
        off = int(rest[1:3]) * 3600 + int(rest[4:6]) * 60
        return t - off if rest[0] == "+" else t + off
    return None


def boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _clean(d):
    return {k: v for k, v in d.items() if v is not None}


# ---------------------------------------------------------------------------- the ledger

class Ledger:
    """One writer of metrics.jsonl. `sink` (a list) replaces the file for the report's back-fill replay, where
    `at` (epoch s) is passed per call and mono is null."""

    def __init__(self, path=None, sink=None, clock=time.time, mono=time.monotonic, boot=None, host=None):
        self.path, self.sink = path, sink
        self.clock, self.mono = clock, mono
        self.boot = boot_id() if boot is None else boot
        self.host = (socket.gethostname().split(".")[0] if host is None else host)
        self.seq = 0
        self.open = {}                   # key -> {"iv", "ev", "mono", "t", "boot", fields}
        self.pr_of = {}                  # task -> pr, for "opened" detection
        self.last_hb = None
        self.idle_state = None           # (idle, held_on tuple)
        self.last_at = None              # the time of the last observed log line (back-fill restarts)
        self.lock = threading.Lock()

    # -- low level
    def _now(self, at):
        if at is not None:
            return float(at), None
        return float(self.clock()), float(self.mono())

    def _write(self, rec):
        if self.sink is not None:
            self.sink.append(rec)
            return
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, mode=0o750, exist_ok=True)
        try:
            if os.path.getsize(self.path) > ROTATE_BYTES:
                self._rotate()
        except OSError:
            pass
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def _rotate(self):
        """metrics.jsonl -> metrics.jsonl.1 (older ones shift up; at most KEEP_ROTATED kept). Not gzipped, so the
        report reads every file the same way (A-B8-6)."""
        for i in range(KEEP_ROTATED, 0, -1):
            src = self.path + (f".{i - 1}" if i > 1 else "")
            if os.path.exists(src):
                os.replace(src, f"{self.path}.{i}")

    def emit(self, ev, at=None, **f):
        t, m = self._now(at)
        with self.lock:
            self.seq += 1
            rec = {"v": V if self.sink is None else 1, "ts": iso_ms(t), "mono": None if m is None else round(m, 3),
                   "boot": self.boot if m is not None else None, "host": self.host, "seq": self.seq, "ev": ev}
            if self.sink is not None:
                rec["src"] = "log"
            rec.update(_clean(f))
            self._write(rec)
        return rec

    # -- intervals
    def start(self, key, ev, at=None, **f):
        """Open interval `key` (a stable string such as run:<task>); a second start of an open key is ignored."""
        if key in self.open:
            self.open[key]["touch"] = self._now(at)[0]
            return None
        t, m = self._now(at)
        iv = uuid.uuid4().hex
        self.open[key] = {"iv": iv, "ev": ev, "mono": m, "t": t, "boot": self.boot if m is not None else None,
                          "f": _clean(f), "touch": t, "lease": LEASE_S.get(f.get("waiting_on"))}
        return self.emit(ev, at=at, phase="start", iv=iv, key=key, **f)

    def end(self, key, end_reason="ok", at=None, **f):
        o = self.open.pop(key, None)
        if o is None:
            return None
        t, m = self._now(at)
        ended = f.get("ended")
        if ended is not None and parse_ts(ended) is not None:
            dur, src = parse_ts(ended) - o["t"], "ts"           # ended earlier than now (a lapsed lease)
        elif m is not None and o.get("mono") is not None and o.get("boot") == self.boot:
            dur, src = m - o["mono"], None
        else:
            dur, src = t - o["t"], "ts"
        ids = {k: v for k, v in o["f"].items() if k in ("task", "repo", "pr", "backlog", "part", "waiting_on",
                                                        "slot", "held_on", "ready")}
        ids.update(_clean(f))
        return self.emit(o["ev"], at=at, phase="end", iv=o["iv"], key=key, dur_s=round(max(0.0, dur), 3),
                         dur_from=src, end_reason=end_reason, **ids)

    def expire(self, now):
        """End leased waits not seen for longer than their lease, at their last sighting."""
        for k, o in list(self.open.items()):
            if o.get("lease") and now - o.get("touch", o["t"]) > o["lease"]:
                self.end(k, "lapsed", at=o.get("touch", o["t"]) if self.sink is not None else None,
                         ended=iso_ms(o.get("touch", o["t"])))

    def end_matching(self, pred, end_reason="ok", at=None):
        for k in [k for k in self.open if pred(k)]:
            self.end(k, end_reason, at=at)

    def span(self, ev, started, ended, at=None, **f):
        """An interval known only afterwards: one line with `started` and `ended` (UTC ms)."""
        return self.emit(ev, at=at, started=iso_ms(started), ended=iso_ms(ended),
                         dur_s=round(max(0.0, ended - started), 3), **f)

    def hb(self, force=False, at=None, **f):
        t, m = self._now(at)
        mark = m if m is not None else t
        if not force and self.last_hb is not None and mark - self.last_hb < HB_SECONDS:
            return None
        self.last_hb = mark
        return self.emit("hb", at=at, open=sorted(o["iv"] for o in self.open.values()), **f)

    # -- start-up: inherit or close what the previous process left open
    def inherit(self, lines):
        """`lines`: the parsed records of metrics.jsonl (oldest first). Open run intervals of this boot are kept
        (an adopted run ends with its real duration); every other open interval is closed at the previous
        process's last line, end_reason "restart" (or "crash" when it was on another boot)."""
        opened, last_t = {}, None
        for r in lines:
            if not isinstance(r, dict):
                continue
            last_t = parse_ts(r.get("ts")) or last_t
            if r.get("phase") == "start" and r.get("key"):
                opened[r["key"]] = r
            elif r.get("phase") == "end" and r.get("key"):
                old = opened.get(r["key"])
                if old is not None and old.get("iv") == r.get("iv"):
                    opened.pop(r["key"])
        for key, r in opened.items():
            t = parse_ts(r.get("ts")) or last_t or self.clock()
            keep = r.get("ev") == "run" and r.get("boot") == self.boot and r.get("mono") is not None
            f = {k: v for k, v in r.items() if k not in ("v", "ts", "mono", "boot", "host", "seq", "ev", "phase",
                                                         "iv", "key")}
            self.open[key] = {"iv": r.get("iv"), "ev": r.get("ev"), "mono": r.get("mono"), "t": t,
                              "boot": r.get("boot"), "f": f}
            if not keep:
                same = r.get("boot") == self.boot
                o = self.open.pop(key)
                end_t = last_t if last_t is not None else t
                self.emit(o["ev"], at=None, phase="end", iv=o["iv"], key=key, dur_s=round(max(0.0, end_t - t), 3),
                          dur_from="ts", end_reason="restart" if same else "crash", ended=iso_ms(end_t),
                          **{k: v for k, v in f.items() if k in ("task", "repo", "pr", "waiting_on", "slot")})
        return sorted(self.open)

    # -- the worker.log mapping (live and back-fill)
    def observe(self, event, kw, at=None):
        if at is None and isinstance(kw, dict) and kw.get("at") is None:
            kw = dict(kw, at=self.clock())       # live: log() adds `at` only to the line it writes
        self.expire(at if at is not None else self.clock())
        for op in from_log(event, kw, self):
            kind = op[0]
            if kind == "start":
                self.start(op[1], op[2], at=at, **op[3])
            elif kind == "end":
                self.end(op[1], op[2], at=at, **op[3])
            elif kind == "restart":
                # a dispatcher start: waits and idle spans of the old process end at its last line; in the
                # back-fill (pre-B9 logs, no adoption) its runs end there too. Live, enable() did this already.
                end_at = self.last_at if self.sink is not None else at
                self.end_matching(lambda k: k.startswith("wait:") or k == "idle" or
                                  (self.sink is not None and k.startswith("run:")), "restart", at=end_at)
                self.idle_state = None
            elif kind == "endtask":
                subs, tids = tuple(":" + x for x in op[1] if x), set(x for x in op[1] if x)
                self.end_matching(lambda k, subs=subs, tids=tids: k.startswith("wait:") and (
                    k.endswith(subs) or self.open[k]["f"].get("task") in tids), op[2], at=at)
            elif kind == "endprefix":
                pre = ":" + op[1]
                self.end_matching(lambda k, pre=pre: k.startswith("wait:") and pre in k, "ok", at=at)
            elif kind == "span":
                self.span(op[1], op[2], op[3], at=at, **op[4])
            else:
                rec_at = op[3] if len(op) > 3 else None
                if rec_at is not None:
                    self.emit(op[1], at=at, at_ts=iso_ms(rec_at), **op[2])
                else:
                    self.emit(op[1], at=at, **op[2])
        if at is not None:
            self.last_at = at

    def phase(self, task, phase, at=None, **f):
        return self.emit("phase", at=at, task=task, phase=phase, **f)

    def flow(self, idle, held_on=(), busy=0, ready=None, at=None):
        """The flow meter's tick: an `idle` interval while no worker runs (re-opened when what it is held on
        changes), and the 60 s heartbeat."""
        held = tuple(sorted(set(held_on or ())))
        state = (bool(idle), held if idle else ())
        if state != self.idle_state:
            self.end("idle", at=at)
            if idle:
                self.start("idle", "idle", at=at, ready=bool(held) if ready is None else bool(ready),
                           held_on=list(held) or None)
            self.idle_state = state
        self.hb(at=at, busy=busy)


def _subject(kw, tid):
    """What a wait is keyed by: a backlog part (it gets a new task id on every pass) or the task."""
    return f"{kw.get('backlog')}#{kw.get('part')}" if kw.get("backlog") else tid


def _ids(kw, *names):
    return {n: kw.get(n) for n in names if kw.get(n) is not None}


def from_log(event, kw, led=None):
    """The ledger events for one worker.log event: a list of ops
    ("start", key, ev, fields) | ("end", key, end_reason, fields) | ("endtask", task, end_reason) |
    ("span", ev, started, ended, fields) | ("point", ev, fields[, at]) | ("restart",). Pure apart from reading `led.open` and
    `led.pr_of` (the run's PR at its start, to tell a newly opened PR from an existing one)."""
    kw = kw if isinstance(kw, dict) else {}
    tid = kw.get("id") if isinstance(kw.get("id"), str) else None
    at = parse_ts(kw.get("at"))
    ops = []
    if event == "start" and tid:
        q = parse_ts(kw.get("submitted_at")) or parse_ts(kw.get("owner_ts"))
        f = _ids(kw, "repo", "pr", "backlog", "part", "branch", "model", "tier", "reason")
        if kw.get("base"):
            f["base_sha"] = kw["base"]
        if q is not None:
            ops.append(("point", "task", dict(task=tid, state="queued", **_ids(kw, "repo", "backlog", "part")), q))
        ops.append(("endtask", (tid, _subject(kw, tid)), "ok"))
        ops.append(("point", "task", dict(task=tid, state="started", **f)))
        ops.append(("start", "run:" + tid, "run", dict(task=tid, kind=kw.get("kind") or run_kind(kw), **f)))
        if led is not None:
            led.pr_of[tid] = kw.get("pr")
    elif event == "finish" and tid:
        f = _ids(kw, "status", "exit")
        ops.append(("end", "run:" + tid, "ok" if kw.get("status") != "interrupted" else "interrupted", f))
        ops.append(("endtask", (tid, _subject(kw, tid)), "ok"))
        ops.append(("point", "task", dict(task=tid, state="finished", **f)))
        if led is not None:
            led.pr_of.pop(tid, None)
    elif event in ("cancel", "cancelled-while-running", "rejected", "backlog-part-skipped", "revoked-while-running"):
        if tid or kw.get("backlog"):
            ops.append(("endtask", (tid, _subject(kw, tid)), "ok"))
        if tid:
            ops.append(("point", "task", dict(task=tid, state=event, **_ids(kw, "backlog", "part"))))
    elif event == "grant" and tid and kw.get("pr") is not None:
        new = led is not None and tid in led.pr_of and led.pr_of.get(tid) in (None, "")
        ops.append(("point", "pr", dict(task=tid, state="opened" if new else "seen", **_ids(kw, "repo", "pr"))))
    elif event == "build":
        secs = kw.get("seconds")
        if at is not None and isinstance(secs, (int, float)):
            ops.append(("span", "check", at - float(secs), at,
                        dict(where="builder", task=tid, **_ids(kw, "sha", "status", "n", "check", "exit"))))
    elif event == "ci-rerun":
        ops.append(("point", "ci", dict(op="rerun", task=tid, **_ids(kw, "repo", "sha", "n", "runs", "failed"))))
    elif event in ("wip-cap", "waiting-for-prs", "waiting-for-stack-base", "waiting-for-running-task",
                   "waiting-for-user-manager", "waiting-for-machine-load", "held-risk", "claim-hold"):
        on = {"wip-cap": "wip_cap", "waiting-for-prs": "dependency", "waiting-for-stack-base": "dependency",
              "waiting-for-running-task": "running_task", "waiting-for-user-manager": "user_manager",
              "waiting-for-machine-load": "load", "held-risk": "risk", "claim-hold": "claim"}[event]
        subject = _subject(kw, tid)
        if event == "waiting-for-prs" and not kw.get("backlog") and isinstance(kw.get("prs"), list):
            subject = "prs:" + ",".join(str(x) for x in sorted(kw["prs"], key=str))   # A-B8-4
        if subject:
            f = dict(task=tid, waiting_on=on, **_ids(kw, "repo", "backlog", "part", "open", "cap"))
            if kw.get("prs") is not None:
                f["on_prs"] = kw.get("prs")
            if event == "held-risk":
                ops.append(("point", "wait", dict(f, op="hold")))
            elif event == "waiting-for-machine-load":
                # the gate's own wait within one pass (waited_s); the task then stays queued for a slot, which
                # is queue time, not load (A-B8-5)
                w = kw.get("waited_s")
                if at is not None and isinstance(w, (int, float)) and w > 0:
                    ops.append(("span", "wait", at - float(w), at, f))
            else:
                ops.append(("start", f"wait:{on}:{subject}", "wait", f))
    elif event in ("backlog-cancelled", "backlog-finished") and kw.get("backlog"):
        ops.append(("endprefix", kw["backlog"] + "#"))
    elif event == "claim-released" and tid:
        ops.append(("end", f"wait:claim:{tid}", "ok", {}))
    elif event in ("merge-queued", "merge-merged", "merge-dequeued", "merge-refused", "upkeep-ready",
                   "pr-reopened", "merge-tip-queued"):
        state = {"merge-queued": "enqueued", "merge-merged": "merged", "merge-dequeued": "dequeued",
                 "merge-refused": "merge-refused", "upkeep-ready": "ready", "pr-reopened": "reopened",
                 "merge-tip-queued": "tip-merge"}[event]
        if event == "upkeep-ready" and kw.get("ok") is False:
            return ops
        ops.append(("point", "pr", dict(state=state, **_ids(kw, "repo", "pr", "backlog", "sha"))))
    elif event in ("upkeep-cleared-already-ready", "upkeep-cleared-ignored"):
        ops.append(("point", "review", dict(verdict="CLEARED", src_note="dispatcher saw", **_ids(kw, "repo", "pr"))))
    elif event == "review-pass-auto-queued":
        ops.append(("point", "review", dict(verdict="CHANGES", src_note="review pass queued", task=tid,
                                            **_ids(kw, "repo", "pr"))))
    elif event in ("upkeep-retarget", "stack-link", "keep-ref-pushed", "upkeep-restack-queued", "upkeep-merge-queued"):
        ops.append(("point", "gitop", dict(op=event, task=tid, **_ids(kw, "repo", "pr", "ok"))))
    elif event in ("leader", "handover", "adopted", "handed-over", "handover-refused", "handover-not-adopted"):
        f = _ids(kw, "epoch", "release", "status")
        if isinstance(kw.get("ids"), list):
            f["n"] = len(kw["ids"])
        ops.append(("point", "handover", dict(op=event, task=tid, **f)))
    elif event in ("dispatcher-start", "dispatcher-stop"):
        if event == "dispatcher-start":
            ops.append(("restart",))
        ops.append(("point", "proc", dict(op=event.split("-")[1], **_ids(kw, "pid", "reason")),))
    elif event == "backlog-registered":
        ops.append(("point", "task", dict(state="backlog-registered", **_ids(kw, "backlog", "parts"))))
    elif event == "superseded":
        ops.append(("point", "task", dict(state="superseded", **_ids(kw, "old", "new"))))
    elif event == "idle-alarm":
        ops.append(("point", "note", dict(op="idle-alarm")))
    return ops


def run_kind(task_or_kw):
    """The run's kind from the start event or task fields (design §D): review, merge, restack, tip, retarget,
    close, ready, continue (on an existing PR), new."""
    t = task_or_kw or {}
    for k, name in (("review_pass", "review"), ("merge_pass", "merge"), ("restack_pass", "restack"),
                    ("tip_merge", "tip"), ("retarget", "retarget"), ("close", "close"), ("ready", "ready")):
        if t.get(k):
            return name
    return "continue" if t.get("pr") else "new"


def classify(kind, reason=None, head_before=None, head_after=None):
    """The effort category of one run (design §D)."""
    if kind == "review" or reason == "fix-review":
        return "rework"
    if kind in ("merge", "tip") or reason == "conflict":
        return "rework"
    if reason in ("fix-ci", "repair", "redo"):
        return "rework"
    if kind in ("restack", "retarget", "close", "ready"):
        return "busywork" if head_before is None or head_before == head_after else "rework"
    return "meaningful"


def discarded_after(category, pr_closed_unmerged, has_merged_successor=False):
    """Meaningful or rework effort on a PR closed unmerged without a merged successor becomes discarded."""
    if pr_closed_unmerged and not has_merged_successor and category in ("meaningful", "rework"):
        return "discarded"
    return category


# ------------------------------------------------------------------------- the module singleton

_LED = [None]


def read_lines(path):
    out = []
    for p in ([f"{path}.{i}" for i in range(KEEP_ROTATED, 0, -1)] + [path]):
        try:
            with open(p, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(r, dict):
                        out.append(r)
        except OSError:
            continue
    return out


def enable(path):
    """Called by the dispatcher once at start (not by --check, --shadow or in-process tests). Off when
    SW_METRICS=0."""
    if os.environ.get("SW_METRICS", "1") == "0":
        _LED[0] = None
        return None
    led = Ledger(path)
    try:
        led.inherit(read_lines(path))
    except OSError:
        pass
    _LED[0] = led
    return led


def observe(event, kw):
    led = _LED[0]
    if led is not None:
        led.observe(event, kw)


def phase(task, ph, **f):
    led = _LED[0]
    if led is not None:
        led.phase(task, ph, **f)


def flow(idle, held_on=(), busy=0):
    led = _LED[0]
    if led is not None:
        led.flow(idle, held_on, busy)
