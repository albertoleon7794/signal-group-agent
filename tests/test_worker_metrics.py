"""B8 throughput metrics: the v2 ledger (worker/metrics.py), the report (worker/metricsreport.py, tools/metrics.py),
the back-fill from a synthetic v1 ledger and worker.log, and the dispatcher's hooks. All fixtures are fake."""
import json
import os
import stat
import sys
import tempfile
import unittest

from common import OWNER, REPO, direct_msg
from worker_common import WorkerHome

sys.path.insert(0, os.path.join(REPO, "worker"))
import metrics  # noqa: E402
import metricsreport as mr  # noqa: E402

T0 = 1_796_000_000.0                       # 2026-11-30T... (a Monday, fake data)


class Clock:
    def __init__(self, t=T0, m=1000.0):
        self.t, self.m = t, m

    def time(self):
        return self.t

    def mono(self):
        return self.m

    def step(self, s, wall=None):
        self.m += s
        self.t += s if wall is None else wall


def ledger(path=None, clock=None, sink=None, boot="boot-a"):
    c = clock or Clock()
    return metrics.Ledger(path, sink=sink, clock=c.time, mono=c.mono, boot=boot, host="fakehost"), c


class Envelope(unittest.TestCase):
    def test_iso_ms_and_parse(self):
        self.assertEqual(metrics.iso_ms(0.1234), "1970-01-01T00:00:00.123Z")
        self.assertEqual(metrics.iso_ms(59.9996), "1970-01-01T00:01:00.000Z")
        for s, v in (("2026-11-30T19:00:00.123Z", 1796065200.123), ("2026-11-30T19:00:00Z", 1796065200.0),
                     ("2026-11-30T11:00:00-08:00", 1796065200.0), (1796065200123, 1796065200.123),
                     ("1796065200", 1796065200.0)):
            self.assertAlmostEqual(metrics.parse_ts(s), v, places=3, msg=s)
        for bad in (None, True, "", "yesterday", "2026-11-30T19:00:00+5"):
            self.assertIsNone(metrics.parse_ts(bad), bad)

    def test_line_fields_and_file_mode(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s", "metrics.jsonl")
            led, c = ledger(p)
            led.emit("note", op="x", task="T1", pr=None)
            led.emit("note", op="y")
            lines = metrics.read_lines(p)
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode) & 0o077, os.stat(p).st_mode & 0o040 & 0o077)
            self.assertFalse(os.stat(p).st_mode & 0o007)
        a, b = lines
        self.assertEqual({k for k in a if k != "op"}, {"v", "ts", "mono", "boot", "host", "seq", "ev", "task"})
        self.assertEqual((a["v"], a["ev"], a["boot"], a["host"], a["seq"], b["seq"]), (2, "note", "boot-a", "fakehost", 1, 2))
        self.assertRegex(a["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertNotIn("pr", a)                     # null ids are left out

    def test_duration_from_mono_survives_a_wall_clock_step(self):
        led, c = ledger(sink=[])
        led.sink = None
        out = []
        led._write = out.append
        led.start("run:T1", "run", task="T1")
        c.step(120, wall=-3600)                       # NTP steps the wall clock back an hour
        led.end("run:T1")
        self.assertEqual(out[-1]["dur_s"], 120.0)
        self.assertIsNone(out[-1].get("dur_from"))

    def test_rotation(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "metrics.jsonl")
            led, _ = ledger(p)
            old = metrics.ROTATE_BYTES
            metrics.ROTATE_BYTES = 200
            try:
                for i in range(10):
                    led.emit("note", op="x" * 50)
            finally:
                metrics.ROTATE_BYTES = old
            self.assertTrue(os.path.exists(p + ".1"))
            self.assertEqual(len(metrics.read_lines(p)), 10)   # rotated copies are read too


class Intervals(unittest.TestCase):
    def setUp(self):
        self.out = []
        self.led, self.c = ledger(sink=[])
        self.led.sink = None
        self.led._write = self.out.append

    def test_no_duplicate_open_and_hb_lists_open(self):
        self.assertIsNotNone(self.led.start("wait:dependency:T1", "wait", waiting_on="dependency"))
        self.assertIsNone(self.led.start("wait:dependency:T1", "wait", waiting_on="dependency"))
        hb = self.led.hb(force=True)
        self.assertEqual(hb["open"], [self.led.open["wait:dependency:T1"]["iv"]])
        self.assertIsNone(self.led.hb())              # not due yet
        self.c.step(61)
        self.assertIsNotNone(self.led.hb())

    def test_inherit_keeps_runs_of_this_boot_and_closes_the_rest(self):
        prev = []
        old, c = ledger(sink=prev)
        old.sink = None
        old._write = prev.append
        old.start("run:T1", "run", task="T1")
        old.start("wait:wip_cap:T2", "wait", task="T2", waiting_on="wip_cap")
        old.start("idle", "idle", ready=False)
        c.step(30)
        old.hb(force=True)
        new, c2 = ledger(clock=c)
        new._write = self.out.append
        self.assertEqual(new.inherit(prev), ["run:T1"])
        reasons = sorted((r["key"], r["end_reason"]) for r in self.out)
        self.assertEqual(reasons, [("idle", "restart"), ("wait:wip_cap:T2", "restart")])
        c.step(100)
        self.out.clear()
        new.observe("finish", {"id": "T1", "status": "done"})
        end = next(r for r in self.out if r.get("phase") == "end")
        self.assertEqual((end["key"], end["dur_s"]), ("run:T1", 130.0))   # the adopted run's true duration
        other, _ = ledger(clock=c, boot="boot-b")
        other._write = self.out.append
        self.out.clear()
        self.assertEqual(other.inherit(prev), [])        # another boot: mono means nothing, so crash
        self.assertIn("crash", {r["end_reason"] for r in self.out})

    def test_flow_idle_spans(self):
        self.led.flow(True, ["example-wallet#12"], busy=0)
        self.led.flow(True, ["example-wallet#12"], busy=0)     # no change: no new interval
        self.c.step(300)
        self.led.flow(False, [], busy=1)
        starts = [r for r in self.out if r.get("ev") == "idle" and r.get("phase") == "start"]
        ends = [r for r in self.out if r.get("ev") == "idle" and r.get("phase") == "end"]
        self.assertEqual(len(starts), 1)
        self.assertEqual((starts[0]["ready"], starts[0]["held_on"]), (True, ["example-wallet#12"]))
        self.assertEqual(ends[0]["dur_s"], 300.0)


class Mapping(unittest.TestCase):
    def replay(self, events):
        led = metrics.Ledger(sink=[], host="h", boot="")
        for e in events:
            led.observe(e["event"], e, at=metrics.parse_ts(e["at"]))
        return led

    def test_start_finish_queued_and_waits(self):
        led = self.replay([
            {"event": "waiting-for-prs", "at": "2026-11-30T10:00:00Z", "id": "T9", "backlog": "B1", "part": 2,
             "prs": [5]},
            {"event": "waiting-for-prs", "at": "2026-11-30T10:30:00Z", "id": "T10", "backlog": "B1", "part": 2,
             "prs": [5]},                                # a new task id every pass: the same wait
            {"event": "start", "at": "2026-11-30T11:00:00Z", "id": "T11", "repo": "wallet", "backlog": "B1",
             "part": 2, "owner_ts": 1796036400000, "pr": None},
            {"event": "grant", "at": "2026-11-30T11:40:00Z", "id": "T11", "repo": "wallet", "pr": 77},
            {"event": "finish", "at": "2026-11-30T11:45:00Z", "id": "T11", "status": "done"}])
        recs = led.sink
        waits = [r for r in recs if r["ev"] == "wait"]
        self.assertEqual([(w["phase"], w.get("dur_s")) for w in waits], [("start", None), ("end", 3600.0)])
        q = next(r for r in recs if r["ev"] == "task" and r["state"] == "queued")
        self.assertEqual(q["at_ts"], "2026-11-30T11:00:00.000Z")
        run_end = next(r for r in recs if r["ev"] == "run" and r["phase"] == "end")
        self.assertEqual((run_end["dur_s"], run_end["dur_from"], run_end["v"], run_end["src"]), (2700.0, "ts", 1, "log"))
        self.assertEqual(next(r for r in recs if r["ev"] == "pr")["state"], "opened")

    def test_dependency_wait_lapses_and_load_is_a_span(self):
        led = self.replay([
            {"event": "waiting-for-prs", "at": "2026-11-30T10:00:00Z", "id": "Ta", "prs": [5]},
            {"event": "waiting-for-prs", "at": "2026-11-30T10:20:00Z", "id": "Tb", "prs": [5]},
            {"event": "waiting-for-machine-load", "at": "2026-11-30T13:00:00Z", "id": "Tc", "waited_s": 90}])
        ends = [r for r in led.sink if r["ev"] == "wait" and r.get("phase") == "end"]
        self.assertEqual([(e["end_reason"], e["dur_s"]) for e in ends], [("lapsed", 1200.0)])
        span = next(r for r in led.sink if r["ev"] == "wait" and r.get("started"))
        self.assertEqual((span["waiting_on"], span["dur_s"]), ("load", 90.0))

    def test_restart_closes_waits_and_backfilled_runs(self):
        led = self.replay([
            {"event": "start", "at": "2026-11-30T10:00:00Z", "id": "T1", "repo": "wallet"},
            {"event": "wip-cap", "at": "2026-11-30T10:05:00Z", "id": "T2", "repo": "wallet", "open": 5, "cap": 5},
            {"event": "status-answered", "at": "2026-11-30T10:10:00Z", "id": "x"},
            {"event": "dispatcher-start", "at": "2026-11-30T12:00:00Z", "pid": 1}])
        ends = {r["key"]: r for r in led.sink if r.get("phase") == "end"}
        self.assertEqual(set(ends), {"run:T1", "wait:wip_cap:T2"})
        self.assertEqual(ends["run:T1"]["dur_s"], 600.0)          # at the old process's last line
        self.assertEqual(ends["run:T1"]["end_reason"], "restart")

    def test_other_events(self):
        cases = {"build": {"seconds": 60, "sha": "f" * 40, "status": "pass", "id": "T1"},
                 "merge-merged": {"repo": "wallet", "pr": 3}, "merge-queued": {"repo": "wallet", "pr": 3},
                 "upkeep-ready": {"repo": "wallet", "pr": 3, "ok": True},
                 "upkeep-cleared-already-ready": {"repo": "wallet", "pr": 3},
                 "ci-rerun": {"repo": "wallet", "sha": "a" * 40, "n": 1}, "handover": {"ids": ["T1"], "epoch": 2},
                 "adopted": {"ids": [], "epoch": 2}, "superseded": {"old": "WO-1", "new": "WO-2"}}
        for ev, kw in cases.items():
            ops = metrics.from_log(ev, dict(kw, at="2026-11-30T10:00:00Z"))
            self.assertTrue(ops, ev)
        self.assertEqual(metrics.from_log("upkeep-ready", {"ok": False, "pr": 3}), [])
        self.assertEqual(metrics.from_log("unknown-event", {}), [])

    def test_classify_every_kind(self):
        for kind in ("new", "continue"):
            self.assertEqual(metrics.classify(kind), "meaningful")
        for kind, reason in (("review", None), ("merge", None), ("tip", None), ("continue", "fix-review"),
                             ("continue", "conflict"), ("new", "fix-ci"), ("new", "repair"), ("new", "redo")):
            self.assertEqual(metrics.classify(kind, reason), "rework", (kind, reason))
        for kind in ("restack", "retarget", "close", "ready"):
            self.assertEqual(metrics.classify(kind, head_before="a", head_after="a"), "busywork")
        self.assertEqual(metrics.discarded_after("meaningful", True), "discarded")
        self.assertEqual(metrics.discarded_after("rework", True, has_merged_successor=True), "rework")
        self.assertEqual(metrics.discarded_after("busywork", True), "busywork")
        self.assertEqual(metrics.run_kind({"review_pass": True, "pr": 4}), "review")
        self.assertEqual(metrics.run_kind({"pr": 4}), "continue")
        self.assertEqual(metrics.run_kind({}), "new")


def iso(t):
    return metrics.iso_ms(t)


class Backfill(unittest.TestCase):
    """A synthetic v1 ledger and worker.log (all fake), plus a stubbed GitHub pull: the expected numbers."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "state")
        self.data = os.path.join(self.tmp.name, "data")
        os.makedirs(self.state)
        os.makedirs(os.path.join(self.data, "tasks", "done"))
        H = 3600
        b = T0
        log = [
            # PR 101: approved at b, started b+1h, run 1h, PR opened b+2h, CLEARED b+6h, merged b+7h
            ("start", b + 1 * H, {"id": "T1", "repo": "wallet", "owner_ts": int(b * 1000), "pr": None}),
            ("build", b + 1.5 * H, {"id": "T1", "seconds": 600, "sha": "a" * 40, "status": "pass"}),
            ("build", b + 1.6 * H, {"id": "T1", "seconds": 300, "sha": "a" * 40, "status": "pass"}),
            ("grant", b + 2 * H, {"id": "T1", "repo": "wallet", "pr": 101}),
            ("finish", b + 2 * H, {"id": "T1", "status": "done"}),
            ("merge-merged", b + 7 * H, {"repo": "wallet", "pr": 101}),
            # PR 102: a review pass task (v1 ledger says so) on an existing PR, then the PR closes unmerged
            ("start", b + 3 * H, {"id": "T2", "repo": "wallet", "pr": 102}),
            ("finish", b + 3.5 * H, {"id": "T2", "status": "done"}),
            ("wip-cap", b + 8 * H, {"id": "T3", "repo": "wallet", "open": 5, "cap": 5}),
            ("start", b + 9 * H, {"id": "T3", "repo": "wallet", "submitted_at": iso(b + 7.5 * H), "tier": "T0"}),
            ("finish", b + 10 * H, {"id": "T3", "status": "done"}),
            ("handover", b + 11 * H, {"ids": [], "epoch": 3}),
        ]
        with open(os.path.join(self.data, "worker.log"), "w") as fh:
            for ev, t, kw in log:
                fh.write(json.dumps({"at": time_s(t), "event": ev, **kw}) + "\n")
        with open(os.path.join(self.state, "ledger.jsonl"), "w") as fh:
            fh.write(json.dumps({"owner_ts": int((b + 2.5 * H) * 1000), "id": "T2", "at": time_s(b + 3 * H)}) + "\n")
            fh.write(json.dumps({"review_pass": "T2", "repo": "wallet", "pr": 102, "at": time_s(b + 3 * H)}) + "\n")
            fh.write(json.dumps({"launched": "T1", "at": time_s(b + H)}) + "\n")
        with open(os.path.join(self.state, "deploys.jsonl"), "w") as fh:
            fh.write(json.dumps({"at": time_s(b + 11 * H), "kind": "deploy", "result": "ok"}) + "\n")
            fh.write(json.dumps({"at": time_s(b + 11 * H), "kind": "deploy", "dry_run": True}) + "\n")
        self.gh = {"example-org/wallet": {"prs": [
            {"number": 101, "headRefName": "worker/T1-x", "author": {"login": "fake-bot-owner"},
             "createdAt": time_s(b + 2 * H), "mergedAt": time_s(b + 7 * H), "closedAt": time_s(b + 7 * H),
             "additions": 100, "deletions": 20, "labels": [{"name": "tier:T1"}], "title": "Add thing",
             "reviews": [{"author": {"login": "fake-partner"}, "state": "COMMENTED", "submittedAt": time_s(b + 4 * H),
                          "body": "CHANGES at abcdef1\nmore"},
                         {"author": {"login": "fake-partner"}, "state": "COMMENTED", "submittedAt": time_s(b + 6 * H),
                          "body": "CLEARED at abcdef2"},
                         {"author": {"login": "fake-bot-owner"}, "state": "COMMENTED",
                          "submittedAt": time_s(b + 2.5 * H), "body": "NOTE"}]},
            {"number": 102, "headRefName": "worker/T2-y", "author": {"login": "fake-bot-owner"},
             "createdAt": time_s(b + 2 * H), "mergedAt": None, "closedAt": time_s(b + 5 * H),
             "additions": 300, "deletions": 0, "labels": [], "title": "Add thing", "reviews": []},
            {"number": 103, "headRefName": "feature/z", "createdAt": time_s(b), "mergedAt": time_s(b + H)}],
            "runs": [
            {"headSha": "c" * 40, "headBranch": "worker/T1-x", "workflowName": "ci", "event": "pull_request",
             "createdAt": time_s(b + 2 * H), "startedAt": time_s(b + 2 * H), "updatedAt": time_s(b + 2.5 * H),
             "conclusion": "success", "attempt": 1},
            {"headSha": "c" * 40, "headBranch": "worker/T1-x", "workflowName": "ci", "event": "pull_request",
             "createdAt": time_s(b + 2.1 * H), "startedAt": time_s(b + 2.1 * H), "updatedAt": time_s(b + 2.35 * H),
             "conclusion": "success", "attempt": 1},
            {"headSha": "c" * 40, "headBranch": "main", "workflowName": "ci", "event": "push",
             "createdAt": time_s(b + 2 * H), "startedAt": time_s(b + 2 * H), "updatedAt": time_s(b + 3 * H)}]}}

    def tearDown(self):
        self.tmp.cleanup()

    def report(self, gh=True, **kw):
        d = mr.load(self.state, self.data, gh_data=self.gh if gh else {})
        return mr.compute(mr.build(d, T0 + 12 * 3600), T0, T0 + 12 * 3600, deploys=d["deploys"],
                          owners=["fake-bot-owner"], **kw)

    def test_expected_numbers(self):
        o = self.report()
        self.assertEqual(o["throughput"]["prs_merged"], 1)
        self.assertEqual(o["throughput"]["merged_source"], {"gh": 1, "log_only": 0})
        self.assertEqual(o["throughput"]["prs_merged_per_clock_day"], 2.0)       # 1 in half a clock day
        self.assertEqual(o["throughput"]["tasks_finished"], 3)
        ld = o["lead"]
        self.assertEqual((ld["n"], ld["median_h"]), (1, 7.0))
        # queue 1 h, run 1 h, CI 0.5 h (inside the open PR, outside the run), review wait 2..6 h minus CI = 3.5 h
        self.assertEqual(ld["components_sum_h"], {"queue": 1.0, "run": 1.0, "ci": 0.5, "review_wait": 3.5,
                                                  "other": 1.0})
        self.assertEqual(ld["cleared_to_merged_median_h"], 1.0)
        self.assertEqual(o["flow_efficiency"]["pooled"], round(1 / 7, 3))       # builder checks were inside the run
        self.assertEqual(o["task_queue"]["n"], 3)
        rv = o["review_wait_by_side"]
        self.assertEqual(rv["partner"]["reviews"], 2)
        self.assertEqual(rv["partner"]["verdicts"], {"CHANGES": 1, "CLEARED": 1})
        self.assertEqual(rv["partner"]["first_review_median_h"], 2.0)
        self.assertEqual(rv["ours"]["first_review_median_h"], 0.5)
        ci = o["ci"]
        self.assertEqual((ci["runs"], ci["repeat_runs"], ci["repeat_min"]), (2, 1, 15.0))
        self.assertEqual((ci["builder_runs"], ci["builder_repeat_after_pass"], ci["builder_repeat_min"]), (2, 1, 5.0))
        ch = o["churn"]
        self.assertEqual((ch["closed_unmerged"], ch["lines_closed_unmerged"], ch["duplicate_prs"]), (1, 300, 1))
        self.assertEqual(o["effort"]["by_category_share"], {"discarded": round(0.5 / 2.5, 3),
                                                            "meaningful": round(2 / 2.5, 3)})
        self.assertEqual(o["tiers"]["mix"], {"T1": 1})
        self.assertEqual(o["wip"]["held_h_by_reason"], {"wip_cap": 1.0})
        self.assertEqual(o["idle"]["held_h"], 1.0)
        self.assertEqual(o["idle"]["no_run_h"], 12 - 2.5)
        self.assertEqual((o["ops"]["handovers"], o["ops"]["deploys"]), (1, 1))

    def test_review_pass_kind_from_the_v1_ledger(self):
        d = mr.load(self.state, self.data)
        m = mr.build(d, T0 + 12 * 3600)
        self.assertEqual({r["task"]: r["kind"] for r in m["runs"]}, {"T1": "new", "T2": "review", "T3": "new"})
        self.assertEqual(m["tasks"]["T2"]["queued"], T0 + 2.5 * 3600)        # owner_ts from the v1 ledger

    def test_without_github_uses_the_log(self):
        o = self.report(gh=False)
        self.assertEqual(o["throughput"]["merged_source"], {"gh": 0, "log_only": 1})
        self.assertEqual(o["review_wait_by_side"], {})
        self.assertIsNone(o["tiers"])

    def test_v2_lines_replace_the_backfill_after_they_start(self):
        p = os.path.join(self.state, metrics.NAME)
        c = Clock(t=T0 + 10.5 * 3600)
        led = metrics.Ledger(p, clock=c.time, mono=c.mono, boot="b", host="h")
        led.start("run:T9", "run", task="T9", repo="wallet")
        c.step(600)
        led.end("run:T9")
        d = mr.load(self.state, self.data)
        self.assertEqual(d["src"]["v2_lines"], 2)
        m = mr.build(d, T0 + 12 * 3600)
        self.assertEqual(sorted(r["task"] for r in m["runs"]), ["T1", "T2", "T3", "T9"])   # back-fill up to the first v2 line

    def test_text_and_json_have_no_private_identifiers(self):
        o = self.report()
        txt = mr.text(o)
        blob = txt + json.dumps(o)
        for s in ("fake-partner", "fake-bot-owner", '"T2"', "Add thing", "abcdef", "worker/T"):
            self.assertNotIn(s, blob, s)
        self.assertIn("Lead time", txt)
        self.assertIn("per_pr", self.report(per_pr=True))

    def test_digest_line(self):
        line = mr.digest_line(self.state, self.data, now=T0 + 12 * 3600)
        self.assertTrue(line.startswith("METRICS 24 clock-h: merged 1 PRs"), line)
        self.assertIn("lead med 7.0h", line)
        self.assertNotIn("\n", line)

    def test_cli_json(self):
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            mr.main(["--json", "--state-dir", self.state, "--data-dir", self.data, "--from", time_s(T0),
                     "--to", time_s(T0 + 12 * 3600)])
        out = json.loads(buf.getvalue())
        self.assertEqual(out["sources"]["v2_lines"], 0)
        self.assertGreater(out["sources"]["backfilled_lines"], 5)


def time_s(t):
    return metrics.iso_ms(t)[:19] + "Z"


class Clocks(unittest.TestCase):
    def test_working_hours_across_dst_and_a_weekend(self):
        lo = metrics.parse_ts("2026-10-30T00:00:00Z")          # Fri 30 Oct to Tue 3 Nov (US DST ends 1 Nov)
        hi = metrics.parse_ts("2026-11-04T00:00:00Z")
        ivs = mr.work_intervals(lo, hi, "America/Los_Angeles")
        self.assertEqual(round(mr.total(ivs) / 3600), 1 + 9 + 9 + 7)   # Thu 1 h, Fri, Mon 9 h, Tue 7 h; no weekend
        mon = [s for s, e in ivs if mr.local_day(s) == "2026-11-02"][0]
        self.assertEqual(metrics.iso_ms(mon), "2026-11-02T17:00:00.000Z")    # 09:00 in the zone the test sets

    def test_interval_maths(self):
        self.assertEqual(mr.union([(1, 3), (2, 5), (7, 8)]), [(1, 5), (7, 8)])
        self.assertEqual(mr.subtract([(0, 10)], [(2, 3), (5, 6)]), [(0, 2), (3, 5), (6, 10)])
        self.assertEqual(mr.intersect([(0, 10)], [(8, 12)]), [(8, 10)])
        self.assertEqual(mr._max_level([(0, 5), (1, 2), (2, 3)], 0, 10), 2)
        self.assertEqual(mr.pct([1, 2, 3, 4], 50), 2.5)


class GitHubPull(unittest.TestCase):
    def test_fetch_is_capped_spaced_slimmed_and_private(self):
        calls, sleeps = [], []

        class R:
            returncode, stderr = 0, ""

            def __init__(self, out):
                self.stdout = out

        def run(args):
            calls.append(args)
            if args[1] == "pr":
                return R(json.dumps([{"number": 1, "headRefName": "worker/x", "reviews": [
                    {"author": {"login": "fake"}, "state": "COMMENTED", "submittedAt": "2026-11-30T10:00:00Z",
                     "body": "CLEARED at abcdef1\n\nlong private prose"}]}]))
            return R("[]")
        with tempfile.TemporaryDirectory() as d:
            out = mr.gh_fetch(["example-org/a", "example-org/b", "example-org/c", "example-org/d"], d, T0,
                              run=run, sleep=sleeps.append)
            p = mr.gh_cache_path(d, "example-org/a")
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode) & 0o007, 0)
            self.assertEqual(set(mr.gh_cached(d)), {"example-org/a", "example-org/b", "example-org/c"})
        self.assertEqual(len(calls), mr.GH_MAX_CALLS)
        self.assertEqual(sleeps, [mr.GH_GAP_S] * (mr.GH_MAX_CALLS - 1))
        self.assertTrue(all(a[0] == "gh" and a[1] in ("pr", "run") and a[2] == "list" for a in calls))
        rv = out["example-org/a"]["prs"][0]["reviews"][0]
        self.assertEqual(rv["body"], "CLEARED at abcdef1")
        self.assertEqual(mr.verdict_of(rv), ("CLEARED", "abcdef1"))
        self.assertEqual(mr.verdict_of({"body": "NOT CLEARED: waits on #3"}), ("CHANGES", None))
        self.assertEqual(mr.verdict_of({"body": "", "state": "APPROVED"}), ("CLEARED", None))


class DispatcherHooks(WorkerHome):
    """The dispatcher writes the v2 ledger: a run interval, its phases, the queued time and the idle spans."""

    def setUp(self):
        super().setUp()
        self.render()

    def test_a_run_lands_in_the_ledger(self):
        ts = self.now()
        self.write_messages(direct_msg(OWNER, text="Please add a CHANGELOG entry for 1.4", ts=ts))
        self.queue(self.task(ts, submitted_at="2026-11-30T10:00:00Z"))
        self.dispatch()
        self.assertEqual([e.get("reason") for e in self.worker_log() if e["event"] == "rejected"], [])
        recs = metrics.read_lines(os.path.join(self.state, "metrics.jsonl"))
        self.assertTrue(recs)
        self.assertTrue(all(r["v"] == 2 and r.get("boot") is not None for r in recs))
        evs = [(r["ev"], r.get("phase") or r.get("state") or r.get("op")) for r in recs]
        for want in (("proc", "start"), ("task", "queued"), ("task", "started"), ("run", "start"),
                     ("phase", "worker"), ("phase", "finishing"), ("run", "end"), ("task", "finished")):
            self.assertIn(want, evs)
        start = next(r for r in recs if r["ev"] == "run" and r["phase"] == "start")
        self.assertEqual((start["kind"], start.get("tier")), ("new", None))   # tier: once task files carry it
        self.assertEqual(next(r for r in recs if r.get("state") == "queued")["at_ts"], "2026-11-30T10:00:00.000Z")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.state, "metrics.jsonl")).st_mode) & 0o007, 0)

    def test_off_switch(self):
        self.env["SW_METRICS"] = "0"
        self.dispatch()
        self.assertFalse(os.path.exists(os.path.join(self.state, "metrics.jsonl")))


if __name__ == "__main__":
    unittest.main()
