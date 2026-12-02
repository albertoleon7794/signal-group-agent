"""Parallel worker tasks (worker.max_parallel), the per-task memory reservation, and the
dispatcher's side jobs: the idle alarm and the automatic review-pass poll."""
import importlib.util, json, os, subprocess, sys, time

from common import OWNER, direct_msg, reaction_msg
from test_approved_msg import THUMBS
from test_backlog import backlog_text
from worker_common import DISPATCH, WorkerHome


def load_dispatch():
    spec = importlib.util.spec_from_file_location("dispatch_parallel_under_test", DISPATCH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Parallel(WorkerHome):
    def setUp(self):
        super().setUp()
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="fix the docs", ts=self.ts),
                            direct_msg(OWNER, text="fix the tests", ts=self.ts + 1))

    def flag(self, name):
        with open(os.path.join(self.claude_log, name), "w"):
            pass

    def runs(self):
        p = os.path.join(self.claude_log, "runs")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [l.split() for l in fh if l.strip()]

    def started(self):
        return [r[1] for r in self.runs() if r[0] == "start"]

    def wait_for(self, cond, timeout=60):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.1)
        return False

    def start_dispatch(self):
        p = subprocess.Popen([sys.executable, "-B", DISPATCH, "--once"], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        return p

    def finish(self, p):
        self.flag("release")
        out, err = p.communicate(timeout=120)
        self.assertEqual(p.returncode, 0, out + err)

    def reservations(self):
        p = os.path.join(self.home, ".signal-worker-cache", "wk-heavy", "reservations.json")
        if not os.path.exists(p):
            return {}
        with open(p) as fh:
            return json.load(fh)

    def test_two_independent_tasks_overlap_and_hold_reservations(self):
        self.render()
        self.flag("hold")
        a, b = "T20261127010101-aaaaaa", "T20261127010102-fedcba"
        self.queue(self.task(self.ts, tid=a))
        self.queue(self.task(self.ts + 1, tid=b))
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: len(self.started()) == 2), self.runs())
        self.assertEqual(sorted(self.started()), [a, b])
        self.assertEqual([r for r in self.runs() if r[0] == "end"], [])        # both run at once
        res = self.reservations()
        self.assertIn(f"wkworker-{a}", res)
        self.assertIn(f"wkworker-{b}", res)
        self.finish(p)
        for t in (a, b):
            self.assertIn("- status: done", self.outcome("done", t))
        self.assertEqual(self.reservations(), {})                              # released after the run

    def test_max_parallel_1_runs_serially(self):
        self.set_worker(max_parallel=1)
        self.render()
        self.flag("hold")
        a, b = "T20261127010101-aaaaaa", "T20261127010102-fedcba"
        self.queue(self.task(self.ts, tid=a))
        self.queue(self.task(self.ts + 1, tid=b))
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: len(self.started()) == 1))
        time.sleep(1.5)
        self.assertEqual(self.started(), [a])
        self.assertEqual(self.tasks("queue"), [b + ".json"])
        self.finish(p)
        self.assertEqual([r[0] for r in self.runs()], ["start", "end", "start", "end"])

    def test_stacked_part_waits_for_the_part_before_it(self):
        self.render()
        self.flag("hold")
        msg = self.now() - 60_000
        with open(self.path("sent.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts": msg, "recipients": [OWNER], "group": None, "message": backlog_text(
                ("", "First."), ("--stack-on-previous", "Second.")), "edit_of": None}) + "\n")
        self.write_messages(reaction_msg(OWNER, THUMBS, msg, ts=msg + 1000))
        d = os.path.join(self.data, "tasks", "backlog-requests")
        os.makedirs(d)
        with open(os.path.join(d, "B20261127010101-abcdef.json"), "w") as fh:
            json.dump({"id": "B20261127010101-abcdef", "approved_msg": msg}, fh)
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: len(self.started()) == 1))
        time.sleep(1.5)
        self.assertEqual(len(self.started()), 1)              # part 2 waits, though a slot is free
        with open(os.path.join(self.state, "backlogs", "B20261127010101-abcdef.json")) as fh:
            self.assertEqual([x["state"] for x in json.load(fh)["parts"]], ["running", "pending"])
        self.finish(p)


class Conflict(WorkerHome):
    def test_same_pr_or_branch_never_runs_twice(self):
        d = load_dispatch()
        active = {"T1": {"repo": "wallet", "pr": 7, "branch": "worker/one"}}
        self.assertIn("PR #7", d.conflict({"repo": "wallet", "pr": 7}, active))
        self.assertIn("branch worker/one", d.conflict({"repo": "wallet", "branch": "worker/one"}, active))
        self.assertIn("branch worker/one", d.conflict({"repo": "wallet", "base": "worker/one"}, active))   # stacked
        self.assertIsNone(d.conflict({"repo": "wallet", "pr": 8}, active))
        self.assertIsNone(d.conflict({"repo": "other", "pr": 7}, active))
        self.assertIsNone(d.conflict({"repo": "wallet", "base": "main"}, active))


class SideJobs(WorkerHome):
    def setUp(self):
        super().setUp()
        self.d = load_dispatch()
        os.makedirs(self.state, exist_ok=True)

    def events(self, kind):
        ed = os.path.join(self.data, "tasks", "events")
        out = []
        for n in sorted(os.listdir(ed)) if os.path.isdir(ed) else []:
            with open(os.path.join(ed, n)) as fh:
                e = json.load(fh)
            if e["kind"] == kind:
                out.append(e)
        return out

    def test_idle_alarm_fires_once_repeats_and_rearms(self):
        d, t = self.d, 1_000_000.0
        d.idle_check({}, now=t)
        self.assertEqual(self.events("idle"), [])                   # within the grace period
        d.idle_check({}, now=t + d.IDLE_GRACE + 1)
        [e] = self.events("idle")
        self.assertTrue(e["text"].startswith("WORKER IDLE:"))
        with open(os.path.join(self.data, "tasks", "idle.json")) as fh:
            self.assertTrue(json.load(fh)["idle"])
        d.idle_check({}, now=t + d.IDLE_GRACE + 60)
        self.assertEqual(len(self.events("idle")), 1)                # not again within the repeat
        d.idle_check({}, now=t + d.IDLE_GRACE + d.IDLE_REPEAT + 2)
        self.assertEqual(len(self.events("idle")), 2)                # repeated while still idle
        d.idle_check({"T1": {}}, now=t + d.IDLE_GRACE + d.IDLE_REPEAT + 10)     # busy: re-armed
        with open(os.path.join(self.data, "tasks", "idle.json")) as fh:
            self.assertFalse(json.load(fh)["idle"])
        t2 = t + d.IDLE_GRACE + d.IDLE_REPEAT + 20
        d.idle_check({}, now=t2)
        d.idle_check({}, now=t2 + d.IDLE_GRACE + 1)
        self.assertEqual(len(self.events("idle")), 3)                # a new idle period alarms again

    def test_queued_work_is_not_idle(self):
        d = self.d
        self.queue({"id": "T20261127010101-aaaaaa", "owner_ts": 1, "repo": "wallet"})
        d.idle_check({}, now=1000.0)
        d.idle_check({}, now=1000.0 + d.IDLE_GRACE + 1)
        self.assertEqual(self.events("idle"), [])

    def grant(self, **over):
        from datetime import datetime, timezone
        exp = datetime.fromtimestamp(time.time() + 86400, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        g = {"repo": "wallet", "upstream": "o/wallet", "pr": 7, "branch": "worker/x", "granted_at": "x",
             "expires_at": exp, "passes_left": 3, "used": [], "revoked": None}
        g.update(over)
        with open(self.d.GRANTS, "w") as fh:
            json.dump({"wallet#7": g}, fh)

    def poll(self, comments, now, w=None):
        d = self.d
        d.gh_token = lambda: "tok"
        calls = []

        def fetch(token, upstream, pr):
            calls.append(pr)
            return {"state": "OPEN"}, "", "me", lambda login: True, lambda login: "write"

        def fake(token, upstream, pr, nonce, fetched=None):
            return [{"comments": comments}], ""
        d.fetch_pr = fetch
        d.review_comments = fake
        d.review_poll(w or {"allow_push": True, "auto_review_passes": True, "level": "upkeep", "repos": {"wallet": self.repo}}, {}, now=now)
        return calls

    def test_review_poll_queues_a_pass_after_the_debounce(self):
        d = self.d
        self.grant()
        now = time.time()
        c = {"author": "rev", "at": self.d.prwork.now_iso(now - 60), "url": "u1", "body": "fix this"}
        self.assertEqual(self.poll([c], now), [7])
        self.assertEqual(self.tasks("queue"), [])                    # too fresh: waits for the debounce
        later = now + d.REVIEW_DEBOUNCE + d.REVIEW_POLL
        self.poll([c], later)
        [n] = self.tasks("queue")
        with open(os.path.join(self.data, "tasks", "queue", n)) as fh:
            t = json.load(fh)
        self.assertEqual((t["review_pass"], t["pr"], t["repo"]), (True, 7, "wallet"))
        [e] = self.events("review")
        self.assertIn("REVIEW COMMENTS: 1 new on wallet PR #7", e["text"])
        # Queued already: not read again, and once that pass is gone the seen comment queues nothing.
        self.assertEqual(self.poll([c], later + d.REVIEW_POLL + 1), [])
        os.remove(os.path.join(self.data, "tasks", "queue", n))
        self.poll([c], later + 2 * d.REVIEW_POLL + 2)
        self.assertEqual(self.tasks("queue"), [])

    def test_review_poll_needs_a_live_grant(self):
        now = time.time()
        c = {"author": "rev", "at": "2026-01-01T00:00:00Z", "url": "u1", "body": "fix this"}
        self.assertEqual(self.poll([c], now), [])                    # no grant at all
        self.grant(revoked="2026-01-01T00:00:00Z")
        self.assertEqual(self.poll([c], now + self.d.REVIEW_POLL + 1), [])
        self.grant(passes_left=0)
        self.assertEqual(self.poll([c], now + 2 * self.d.REVIEW_POLL + 2), [])
        self.assertEqual(self.tasks("queue"), [])


if __name__ == "__main__":
    import unittest
    unittest.main()
