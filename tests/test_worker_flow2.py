"""Harness round 1130, batch B5 (throughput): host-only orders outside worker slots (finding 14), the
max_parallel default of 3 (D10), QUEUE LOW (finding 5), the re-clear @mention (finding 4), repeated
wk-build runs in one task (O14b), the builder queue depth (finding 8) and estimate vs actual minutes per
part (finding 20). GitHub and the builder are faked; nothing reaches the network or the real state."""
import json, os, subprocess, sys, time, unittest

sys.dont_write_bytecode = True
from worker_common import REPO
from test_worker_merge import Host, SHA
from test_worker_broker import Base as BrokerBase, WK_BUILD, TID as BTID

sys.path.insert(0, os.path.join(REPO, "worker"))
sys.path.insert(0, os.path.join(REPO, "scripts"))
import broker  # noqa: E402
import merging  # noqa: E402
import throughput  # noqa: E402
import workercfg  # noqa: E402
import workorder  # noqa: E402

BID = "B20261130010101-abcdef"
T_WORK = "T20261130010101-aaaaaa"
T_READY = "T20261130010102-fedcba"
T_MERGE = "T20261130010103-cccccc"


class Pure(unittest.TestCase):
    def test_host_only(self):
        for t in ({"segment": BID, "ready": True, "pr": 7}, {"merge": True, "pr": 7}, {"prs": [7, 8], "merge": True},
                  {"prs": [7, 8]}):
            self.assertTrue(throughput.host_only(t), t)
        for t in ({"owner_ts": 1}, {"pr": 7, "approved_msg": 1}, {"review_pass": True, "pr": 7},
                  {"merge_pass": True, "pr": 7, "by": BID}, {"merge": "yes", "pr": 7}, None, [], "x"):
            self.assertFalse(throughput.host_only(t), t)

    def test_queue_low_once_per_episode(self):
        st, g = {}, throughput.QUEUE_LOW_GRACE
        self.assertFalse(throughput.queue_low_step(st, 1, False, 100.0))
        self.assertFalse(throughput.queue_low_step(st, 1, False, 100.0 + g - 1))
        self.assertTrue(throughput.queue_low_step(st, 1, False, 100.0 + g))
        self.assertFalse(throughput.queue_low_step(st, 1, False, 100.0 + 10 * g))      # once per episode
        self.assertFalse(throughput.queue_low_step(st, 2, False, 100.0 + 11 * g))      # episode ends
        self.assertEqual(st, {})
        for running, startable in ((0, False), (1, True), (3, False)):
            self.assertFalse(throughput.queue_low_step(st, running, startable, 0.0))
            self.assertFalse(throughput.queue_low_step(st, running, startable, 10 * g))
        self.assertFalse(throughput.queue_low_step(st, 1, False, 1000.0))
        self.assertTrue(throughput.queue_low_step(st, 1, False, 1000.0 + g))           # a new episode fires again

    def test_answered_reviewers(self):
        def item(kind, *authors):
            return {"kind": kind, "comments": [{"author": a, "body": "x"} for a in authors]}
        items = [item("thread", "carol"), item("review", "example-reviewer"), item("comment", "dave")]
        self.assertEqual(throughput.answered_reviewers(items), ["example-reviewer"])
        self.assertEqual(throughput.answered_reviewers([item("thread", "carol", "carol", "dave")]), ["carol", "dave"])
        self.assertEqual(throughput.answered_reviewers([item("thread", "bad login", "-x", "a" * 40, "ok-1")]), ["ok-1"])
        self.assertEqual(throughput.answered_reviewers([]), [])

    def test_last_verdict_reviewer(self):
        def rev(login, body, at):
            return {"author": {"login": login}, "body": body, "submittedAt": at}
        prd = {"reviews": {"nodes": [rev("example-reviewer", "CLEARED at " + SHA, "2026-11-29T10:00:00Z"),
                                     rev("carol", "CHANGES at " + SHA + "\n- fix", "2026-11-29T11:00:00Z"),
                                     rev("dave", "Looks good, CLEARED soon", "2026-11-29T12:00:00Z"),
                                     rev("workeracct", "CLEARED at " + SHA, "2026-11-29T13:00:00Z")]}}
        allowed = lambda login: login in ("example-reviewer", "carol")
        self.assertEqual(throughput.last_verdict_reviewer(prd, allowed, "workeracct"), "carol")
        self.assertIsNone(throughput.last_verdict_reviewer(prd, lambda login: False, "workeracct"))
        self.assertIsNone(throughput.last_verdict_reviewer({}, allowed))

    def test_mention_rule(self):
        self.assertEqual(throughput.mention_rule([]), "")
        self.assertEqual(throughput.mention_rule(["x y", "@z"]), "")
        r = throughput.mention_rule(["example-reviewer"])
        self.assertIn("`@example-reviewer`", r)
        self.assertIn("Mention no one else", r)

    def test_est_min_parses_on_any_part(self):
        parts = workorder.parse("Work order (backlog):\nPart 1: wallet --est-min 45\nDo A.\n"
                                "Part 2: wallet --track t --est-min 30\nB.\nPart 3: wallet --track t --est-min 20\nC.\n"
                                "Part 4: wallet --pr 7 --merge --est-min 5\nMerge it.\n")
        self.assertEqual([p.get("est_min") for p in parts], [45, 30, 20, 5])
        self.assertIn("--est-min 45", workorder.describe(parts[0]))
        for bad in ("0", "1441", "x", "-5"):
            with self.assertRaises(workorder.Invalid):
                workorder.parse(f"Work order (backlog):\nPart 1: wallet --est-min {bad}\nDo A.\n")

    def test_est_stats_per_kind(self):
        def part(n, est, start, end, **kw):
            return dict({"n": n, "repo": "wallet", "state": "done", "est_min": est, "started": start,
                         "finished": end}, **kw)
        bs = {BID: {"parts": [
            part(1, 30, "2026-11-30T01:00:00Z", "2026-11-30T01:45:00Z"),
            part(2, 20, "2026-11-30T02:00:00Z", "2026-11-30T02:50:00Z", track="t", task="T1"),
            part(3, 10, "2026-11-30T02:00:00Z", "2026-11-30T02:50:00Z", track="t", task="T1"),
            part(4, 15, "2026-11-30T03:00:00Z", "2026-11-30T03:10:00Z", pr=7),
            part(5, None, "2026-11-30T03:00:00Z", "2026-11-30T03:10:00Z"),            # no estimate: left out
            {"n": 6, "repo": "wallet", "state": "pending", "est_min": 40}]}}            # not finished: left out
        s = throughput.est_stats(bs)
        self.assertEqual(s, {"new": {"parts": 1, "est": 30, "actual": 45.0},
                             "track": {"parts": 1, "est": 30, "actual": 50.0},
                             "continue": {"parts": 1, "est": 15, "actual": 10.0}})
        line = throughput.est_line(s)
        self.assertIn("new 1 part(s), est 30 min, took 45 min (x1.5)", line)
        self.assertIn("track 1 part(s), est 30 min, took 50 min (x1.7)", line)
        since = throughput._epoch("2026-11-30T02:55:00Z")
        self.assertEqual(set(throughput.est_stats(bs, since)), {"continue"})
        self.assertIn("no finished part", throughput.est_line({}))
        self.assertEqual(throughput.part_note(bs[BID]["parts"][0]), ", est 30 min, took 45 min")
        self.assertEqual(throughput.part_note({"n": 1}), "")

    def test_queue_depth(self):
        d = broker.queue_depth({"T1": [(1, 100.0), (2, 160.0)], "T2": [(4, 130.0)], "T3": []}, 400.0)
        self.assertEqual(d, {"running": 2, "waiting": 1, "tasks": {"T1": [1, 2], "T2": [4]}, "oldest_age_s": 300})
        self.assertEqual(broker.queue_depth({}, 1.0)["oldest_age_s"], None)

    def test_max_parallel_default_is_3(self):
        self.assertEqual(workercfg.DEFAULTS["max_parallel"], 3)
        self.assertEqual(workercfg.MAX_PARALLEL, 3)


class HostOnly(Host):
    """drain_queue(): with every slot busy, a segment ready order and a merge order are still handled; a
    worker task waits."""

    def setUp(self):
        super().setUp()
        self.processed = []
        real = self.d.process

        def process(name, cfg, w, active=None):
            self.processed.append(name[:-5])
            return real(name, cfg, w, active)
        self.d.process = process
        self.d.launch = lambda job, w, active: self.fail(f"{job['tid']} must not launch while the slots are full")
        b = {"id": BID, "approved_msg": 123, "state": "active", "registered_at": "x", "text": "Work order (backlog)",
             "approval": self.approval(), "expires_at": "2099-01-01T00:00:00Z",
             "parts": [{"n": 1, "repo": "wallet", "text": "p", "state": "done", "pr": 12}],
             "segment": merging.new_segment(self.t, 20, 72)}
        b["segment"]["prs"] = [12]
        self.d.save_backlog(b)
        self.views[12] = [{"state": "OPEN", "headRefName": "worker/T1-x", "isDraft": True}]

    def queue(self, tid, **t):
        q = os.path.join(self.data, "tasks", "queue")
        os.makedirs(q, exist_ok=True)
        with open(os.path.join(q, tid + ".json"), "w") as fh:
            json.dump(dict({"id": tid, "repo": "wallet"}, **t), fh)

    def test_host_only_orders_run_while_the_slots_are_busy(self):
        self.queue(T_WORK, owner_ts=1)
        self.queue(T_READY, segment=BID, ready=True, pr=12)
        self.queue(T_MERGE, segment=BID, merge=True, pr=12)
        active = {"T1": {"repo": "wallet"}, "T2": {"repo": "wallet"}}
        self.assertEqual(self.w["max_parallel"], 2)
        started, waiting = self.d.drain_queue({}, self.w, active)
        self.assertEqual((started, waiting), (0, False))
        self.assertEqual(self.processed, [T_READY, T_MERGE])             # the worker task was not touched
        self.assertEqual(self.tasks("queue"), [T_WORK + ".json"])
        self.assertIn(["pr", "ready", "12", "--repo", "acme/wallet"], self.merges)
        self.assertIn("marked ready", self.outcome("done", T_READY))
        self.assertIn("registered as", self.outcome("done", T_MERGE))

    def test_host_only_orders_run_while_the_machine_gate_waits(self):
        self.queue(T_WORK, owner_ts=1)
        self.queue(T_READY, segment=BID, ready=True, pr=12)
        real = self.d.process

        def process(name, cfg, w, active=None):
            if name.startswith(T_WORK):
                self.processed.append(name[:-5])
                return self.d.WAIT
            return real(name, cfg, w, active)
        self.d.process = process
        self.processed.clear()
        started, waiting = self.d.drain_queue({}, self.w, {})
        self.assertEqual((started, waiting), (0, True))
        self.assertEqual(self.processed, [T_WORK, T_READY])               # the order after the WAIT still ran
        self.assertEqual(self.tasks("queue"), [T_WORK + ".json"])
        self.assertIn("marked ready", self.outcome("done", T_READY))

    def test_unreadable_file_is_not_host_only(self):
        q = os.path.join(self.data, "tasks", "queue")
        os.makedirs(q, exist_ok=True)
        with open(os.path.join(q, T_READY + ".json"), "w") as fh:
            fh.write("{not json")
        self.assertFalse(self.d.host_only_order(os.path.join(q, T_READY + ".json")))
        self.d.drain_queue({}, self.w, {"T1": {}, "T2": {}})
        self.assertEqual(self.processed, [])


class QueueLowAndStatus(Host):
    def events(self, kind):
        ed = os.path.join(self.data, "tasks", "events")
        out = []
        for n in sorted(os.listdir(ed)) if os.path.isdir(ed) else []:
            with open(os.path.join(ed, n)) as fh:
                e = json.load(fh)
            if e["kind"] == kind:
                out.append(e["text"])
        return out

    def test_queue_low_event_once_per_episode(self):
        d, t, g = self.d, self.t, throughput.QUEUE_LOW_GRACE
        one = {"T20261130010101-aaaaaa": {"repo": "wallet"}}
        d.idle_check(one, now=t)
        d.idle_check(one, now=t + g + 1)
        d.idle_check(one, now=t + g + 60)
        self.assertEqual(len(self.events("queue")), 1)
        self.assertTrue(self.events("queue")[0].startswith("QUEUE LOW: only T20261130010101-aaaaaa is running"))
        d.idle_check({**one, "T2": {}}, now=t + g + 70)                    # two running: the episode ends
        d.idle_check(one, now=t + g + 80)
        d.idle_check(one, now=t + 2 * g + 81)
        self.assertEqual(len(self.events("queue")), 2)
        self.assertEqual(self.events("idle"), [])

    def test_no_queue_low_with_queued_or_pending_work(self):
        d, t, g = self.d, self.t, throughput.QUEUE_LOW_GRACE
        q = os.path.join(self.data, "tasks", "queue")
        os.makedirs(q, exist_ok=True)
        with open(os.path.join(q, T_WORK + ".json"), "w") as fh:
            json.dump({"id": T_WORK, "repo": "wallet", "owner_ts": 1}, fh)
        one = {"T1": {"repo": "wallet"}}
        d.idle_check(one, now=t)
        d.idle_check(one, now=t + g + 1)
        self.assertEqual(self.events("queue"), [])
        d.HELD.add(T_WORK)                                                 # held work is not startable
        try:
            d.idle_check(one, now=t + g + 2)
            d.idle_check(one, now=t + 2 * g + 3)
        finally:
            d.HELD.discard(T_WORK)
        self.assertEqual(len(self.events("queue")), 1)

    def test_status_carries_the_builder_queue(self):
        d = self.d
        tid = "T20261130010101-aaaaaa"
        req = d.build_request_dir(tid)
        os.makedirs(req, exist_ok=True)
        res = os.path.join(d.task_dir(tid), "builds")
        os.makedirs(res, exist_ok=True)
        for n in (1, 2, 3):
            with open(os.path.join(req, f"{n}.json"), "w") as fh:
                fh.write("{}")
        with open(os.path.join(res, "1.json"), "w") as fh:
            fh.write("{}")
        snap = d.status_snapshot({tid: {"repo": "wallet"}}, time.time())
        bq = snap["builder_queue"]
        self.assertEqual((bq["running"], bq["waiting"], bq["tasks"]), (1, 1, {tid: [2, 3]}))

    def test_backlog_list_and_digest_show_estimates(self):
        d = self.d
        b = {"id": BID, "approved_msg": 123, "state": "active", "registered_at": "x", "text": "Work order (backlog)",
             "approval": self.approval(), "expires_at": "2099-01-01T00:00:00Z",
             "parts": [{"n": 1, "repo": "wallet", "text": "p", "state": "done", "est_min": 30,
                        "started": d.now_iso(), "finished": d.now_iso()},
                       {"n": 2, "repo": "wallet", "text": "q", "state": "pending", "est_min": 20}]}
        d.save_backlog(b)
        d.write_backlogs_copy()
        with open(os.path.join(self.data, "tasks", "backlogs.txt")) as fh:
            text = fh.read()
        self.assertIn("--est-min 30: done, est 30 min, took 0 min", text)
        self.assertIn("ESTIMATES (estimate vs actual, per part kind): new 1 part(s), est 30 min, took 0 min", text)
        with open(d.DIGEST_STATE, "w") as fh:
            json.dump({"last": time.time() - 2 * 86400}, fh)
        self.assertIn("ESTIMATES", d.daily_digest(now=time.time() + 1))


class Mention(Host):
    def test_merge_mention_names_the_newest_verdict_reviewer(self):
        d = self.d
        self.reviews[12] = [{"author": {"login": "example-reviewer"}, "body": "CHANGES at " + SHA,
                             "submittedAt": "2026-11-29T10:00:00Z"}]
        d.gh_run = lambda token, *a, timeout=60, repo=None: (0, json.dumps({"role_name": "write"}))
        self.assertIn("`@example-reviewer`", d.merge_mention("tok", "acme/wallet", 12, "T1"))
        self.reviews[12] = []
        self.assertEqual(d.merge_mention("tok", "acme/wallet", 12, "T1"), "")

    def test_merge_mention_survives_a_failed_read(self):
        def boom(token, *a):
            raise self.d.Reject("no fake answer")
        self.d.gh_json = boom
        self.assertEqual(self.d.merge_mention("tok", "acme/wallet", 12, "T1"), "")

    def test_worker_prompt_allows_repeated_wk_build(self):
        rule = self.d.builder_rule("builder-host")
        self.assertIn("as often as you need within one task", rule)
        with open(os.path.join(REPO, "worker", "settings.json.template")) as fh:
            allow = json.load(fh)["permissions"]["allow"]
        self.assertIn("Bash(wk-build:*)", allow)


class TwoBuilds(BrokerBase):
    """O14b: two wk-build runs in one task (the second on a newer head) both get a builder result."""

    def run_wk(self):
        env = dict(self.genv, WK_TASK_ID=BTID, WK_BUILD_REQUESTS=self.reqdir, WK_BUILD_RESULTS=self.resdir,
                   WK_BUILDER="builder-host", WK_BUILD_POLL_SECONDS="0.05", WK_BUILD_SLACK_SECONDS="30",
                   PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([sys.executable, "-B", WK_BUILD, "--preset", "check", "--wait-min", "1"], cwd=self.wt,
                              env=env, capture_output=True, text=True, timeout=90)

    def test_second_wk_build_in_one_task(self):
        b = self.make()
        b.start()
        self.addCleanup(b.stop)
        r1 = self.run_wk()
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.write(os.path.join(self.wt, "more.txt"), "more\n")
        self.git("-C", self.wt, "add", "more.txt")
        self.git("-C", self.wt, "commit", "-q", "-m", "more")
        r2 = self.run_wk()
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("request 2:", r2.stderr)
        self.assertEqual((self.result(1)["status"], self.result(2)["status"]), ("passed", "passed"))
        self.assertEqual(self.result(2)["sha"], self.head())
        self.assertEqual(broker.pending_requests(self.reqdir, self.resdir), [])
        self.assertEqual(len(self.calls("bun-calls")), 2)


if __name__ == "__main__":
    unittest.main()
