"""local/flow-1129 (2026-11-29 workflow comparison, recommendations 1 and 3): a closed dependency ends the
wait at once (DEPENDENCY CLOSED), HELD-RISK at registration, filler from other approved work, the idle and
held-idle meter (status.json, DAILY DIGEST), the WIP cap (worker.wip_cap) and stacking only on merged or
cleared bases. GitHub is faked in process (as in test_worker_merge); nothing reaches the network, the real
state, config or work_dir."""
import json, os, subprocess, sys, time, unittest

from worker_common import REPO
from test_worker_merge import Host, view, SHA
from test_worker_tracks import Rig

sys.path.insert(0, os.path.join(REPO, "worker"))
sys.path.insert(0, os.path.join(REPO, "scripts"))
import flow  # noqa: E402
import workercfg  # noqa: E402

PARTNER = "example-reviewer"
RULE = {"reviewers": [PARTNER], "verdict": "CLEARED"}
BID = "B20261129010101-abcdef"
BID2 = "B20261129010102-abcdef"


def cleared(sha=SHA):
    return {"author": {"login": PARTNER}, "body": f"CLEARED at {sha}", "state": "COMMENTED",
            "submittedAt": "2026-11-29T12:00:00Z"}


class Pure(unittest.TestCase):
    def test_opens_new_pr(self):
        self.assertTrue(flow.opens_new_pr({"id": "T1", "repo": "wallet"}))
        self.assertTrue(flow.opens_new_pr({"id": "T1", "repo": "wallet", "base_pr": 9, "after_prs": [3]}))
        for t in ({"pr": 7}, {"branch": "worker/x"}, {"review_pass": True, "pr": 7}, {"merge_pass": True, "pr": 7},
                  {"restack_pass": True, "pr": 7}, {"merge": True, "pr": 7}, {"prs": [7, 8]}, {"segment": "B1"}, None):
            self.assertFalse(flow.opens_new_pr(t), t)

    def test_open_wk_heads_and_count(self):
        lst = [{"headRefName": "worker/a", "author": {"login": "WORKERACCT"}}, {"headRefName": "worker/b", "author": {"login": "workeracct"}},
               {"headRefName": "feature/c", "author": {"login": "workeracct"}}, {"headRefName": "worker/d", "author": {"login": "x"}},
               "junk"]
        heads = flow.open_wk_heads(lst, "workeracct")
        self.assertEqual(heads, {"worker/a", "worker/b"})
        self.assertEqual(flow.open_wk_heads(lst, ""), set())
        self.assertEqual(flow.wip_count(heads, ["worker/a", "worker/new", None]), 3)   # worker/a has its PR already

    def test_dep_risk(self):
        r = lambda v, **kw: flow.dep_risk(12, v, **dict(dict(ours_why=None, on_merge_repos=True, rule=RULE,
                                                                cleared=(True, "ok"), exempt=False), **kw))
        self.assertIsNone(r({"state": "MERGED"}))
        self.assertIn("closed unmerged", r({"state": "CLOSED"}))
        self.assertIn("could not be read", r(None))
        self.assertIn("not ours", r({"state": "OPEN"}, ours_why="opened by alice"))
        self.assertIn("merge_repos", r({"state": "OPEN"}, on_merge_repos=False))
        self.assertIn("no clearance path", r({"state": "OPEN"}, cleared=(False, "no formal review")))
        self.assertIsNone(r({"state": "OPEN"}, cleared=(False, "x"), exempt=True))
        self.assertIsNone(r({"state": "OPEN"}, cleared=None, rule=None))
        self.assertIsNone(r({"state": "OPEN"}))

    def test_meter_accounts_held_idle_per_blocking_pr(self):
        t0 = time.mktime((2026, 11, 29, 10, 0, 0, 0, 0, 0)) - time.timezone
        st = flow.tick({}, t0, idle=True, on=["wallet#12"])
        st = flow.tick(st, t0 + 300, idle=True, on=["wallet#12", "WIP cap wallet"])
        st = flow.tick(st, t0 + 600, idle=True, on=[])
        st = flow.tick(st, t0 + 900, idle=False, on=["wallet#12"])   # idle -> nothing held counted
        st = flow.tick(st, t0 + 1200, idle=True, on=[])
        st = flow.tick(st, t0 + 1200 + flow.METER_MAX_GAP + 1, idle=True, on=[])   # a gap: not counted
        td = st["today"]
        self.assertEqual((td["idle_s"], td["held_idle_s"]), (900.0, 600.0))
        self.assertEqual(td["blocking"], {"wallet#12": 600.0, "WIP cap wallet": 300.0})
        s = flow.status(st, t0 + 1200 + flow.METER_MAX_GAP + 1)
        self.assertEqual(s["held_idle_s_today"], 600.0)
        self.assertIsNotNone(s["idle_since"])
        self.assertIsNone(s["held_since"])
        line = flow.digest_line(st)
        self.assertEqual(line, "FLOW: worker idle 0.2 h, of which 0.2 h with approved work held "
                               "(behind wallet#12 0.2 h, WIP cap wallet 0.1 h).")
        flow.reset_digest(st)
        self.assertEqual(flow.digest_line(st), "FLOW: worker idle 0.0 h, of which 0.0 h with approved work held.")
        st = flow.tick(st, t0 + 86400, idle=True, on=["wallet#1"])   # a new day starts a new bucket
        self.assertEqual(st["today"]["idle_s"], 0.0)
        self.assertEqual(flow.status(st, t0 + 86400)["held_on"], ["wallet#1"])

    def test_wip_cap_config(self):
        w, problems = workercfg.parse({"worker": {"repos": {}}})
        self.assertEqual((w["wip_cap"], problems), (5, []))
        w, problems = workercfg.parse({"worker": {"repos": {}, "wip_cap": 0}})
        self.assertEqual((w["wip_cap"], problems), (0, []))
        for bad in (-1, 51, 2.5, True, "5"):
            with self.subTest(bad=bad):
                w, problems = workercfg.parse({"worker": {"repos": {}, "wip_cap": bad}})
                self.assertTrue(any("wip_cap" in p for p in problems))
                self.assertEqual(w["wip_cap"], 5)


class FlowHost(Host):
    """The dispatcher in process; GitHub faked: PR states (pr_states), dependency views, the open worker/ PR
    list, and the clearance gate (reviews)."""

    def setUp(self):
        super().setUp()
        self.states, self.open_wk, self.started = {}, [], []
        self.w.update(wip_cap=5, merge_clearance={})
        d = self.d
        base_run = d.gh_run

        def gh_run(token, *args, timeout=60, repo=None):
            if args[:2] == ("pr", "view") and "state,mergedAt" in args:
                st = self.states.get(int(args[2]))
                return (0, json.dumps({"state": st})) if st else (1, "not found")
            if args[:2] == ("pr", "list") and "--author" in args:
                self.merges.append(list(args))
                return (0, json.dumps([{"number": 100 + i, "headRefName": h, "author": {"login": a}}
                                       for i, (h, a) in enumerate(self.open_wk)]))
            return base_run(token, *args, timeout=timeout, repo=repo)
        d.gh_run = gh_run
        base_json = d.gh_json

        def gh_json(token, *args):
            if args[:2] == ("pr", "list") and "--head" in args:
                br = args[args.index("--head") + 1]
                return [{"number": n, "state": v[0]["state"]} for n, v in self.views.items()
                        if v[0].get("headRefName") == br][:1]
            return base_json(token, *args)
        d.gh_json = gh_json

        def launch(job, w, active):
            self.started.append(job["task"].get("part") or job["tid"])
            active[job["tid"]] = {"repo": job["task"]["repo"], "pr": job["task"].get("pr"), "branch": "worker/new-" + job["tid"],
                                  "task": job["task"]}
            return d.STARTED
        d.launch = launch

    def backlog(self, bid, parts, **extra):
        b = {"id": bid, "approved_msg": 123, "state": "active", "registered_at": "x", "text": "Work order (backlog)",
             "approval": self.approval(), "expires_at": "2099-01-01T00:00:00Z",
             "parts": [dict({"repo": "wallet", "text": f"part {i}", "state": "pending"}, n=i, **p)
                       for i, p in enumerate(parts, 1)]}
        b.update(extra)
        self.d.save_backlog(b)
        return b

    def start(self, active=None):
        self.d.HELD.clear()
        self.d.HELD_ON.clear()
        active = {} if active is None else active
        self.d.backlog_start({}, self.w, active)
        return active


class DependencyClosed(FlowHost):
    def test_queued_after_pr_closed_fails_at_once_with_the_event(self):
        self.states = {12: "CLOSED"}
        with self.assertRaises(self.d.Reject) as e:
            self.d.after_prs_hold({"id": "T1", "repo": "wallet", "after_prs": [12]}, self.repo, self.w)
        self.assertIn("closed without merging", str(e.exception))
        ev = self.events("dependency")
        self.assertEqual(len(ev), 1)
        self.assertTrue(ev[0].startswith("DEPENDENCY CLOSED: T1 waited on wallet#12, closed unmerged"))
        self.assertIn("approval was not used", ev[0])

    def test_backlog_part_after_pr_closed_is_skipped_and_the_rest_go_on(self):
        self.states = {12: "CLOSED"}
        self.backlog(BID, [{"after_prs": [12]}, {}])
        self.start()
        parts = self.rec(BID)["parts"]
        self.assertEqual([p["state"] for p in parts], ["skipped", "running"])   # part 2 started (launch stub)
        self.assertEqual(self.started, [2])
        ev = self.events("dependency")
        self.assertTrue(ev and ev[0].startswith(f"DEPENDENCY CLOSED: {BID} part 1 waited on wallet#12"))

    def test_stacked_base_closed_skips_the_stacked_part(self):
        self.w["merge_clearance"] = {"wallet": RULE}
        self.views = {41: [view(41, state="CLOSED", headRefName="worker/T41-x")]}
        self.backlog(BID, [{"state": "done", "pushed": True, "branch": "worker/T41-x"}, {"stack": True}])
        self.start()
        self.assertEqual(self.rec(BID)["parts"][1]["state"], "skipped")
        self.assertIn("closed without merging", self.rec(BID)["parts"][1]["reason"])
        self.assertTrue(self.events("dependency")[0].startswith(f"DEPENDENCY CLOSED: {BID} part 2 waited on wallet#41"))
        self.assertEqual(self.started, [])


class Stacking(FlowHost):
    def setUp(self):
        super().setUp()
        self.w["merge_clearance"] = {"wallet": RULE}
        self.views = {41: [view(41, headRefName="worker/T41-x")]}
        self.backlog(BID, [{"state": "done", "pushed": True, "branch": "worker/T41-x"}, {"stack": True}])

    def test_waits_until_cleared_at_head_then_starts(self):
        self.start()
        self.assertEqual(self.started, [])
        self.assertEqual(self.d.HELD_ON, {f"{BID}:1": ["wallet#41"]})
        self.assertTrue(any(e.get("event") == "waiting-for-stack-base" for e in self.log_lines()))
        self.reviews[41] = [cleared()]
        self.d._VIEWS.clear()
        self.start()
        self.assertEqual(self.started, [2])

    def test_merged_base_or_no_seam_exemption_lets_it_start(self):
        self.views = {41: [view(41, headRefName="worker/T41-x", state="MERGED")]}
        self.start()
        self.assertEqual(self.started, [2])

    def test_exempt_by_a_no_seam_merge_order(self):
        self.backlog(BID2, [{"pr": 41, "merge": True, "no_seam": True, "seq": True}])
        self.start()
        self.assertEqual(self.started, [2])

    def test_repo_without_a_clearance_rule_stacks_as_before(self):
        self.w["merge_clearance"] = {}
        self.start()
        self.assertEqual(self.started, [2])

    def test_queued_base_pr_waits_then_starts(self):
        self.views = {9: [view(9)]}
        t = {"id": "T1", "repo": "wallet", "base_pr": 9}
        self.assertEqual(self.d.base_ready("wallet", self.repo, self.w, n=9)[0], "wait")
        self.reviews[9] = [cleared()]
        self.d._VIEWS.clear()
        self.assertEqual(self.d.base_ready("wallet", self.repo, self.w, n=9)[:2], ("go", 9))
        self.assertTrue(t)

    def log_lines(self):
        with open(self.d.LOG) as fh:
            return [json.loads(l) for l in fh if l.strip()]


class WipCap(FlowHost):
    def test_cap_holds_new_prs_once_per_change_and_never_passes(self):
        self.w["wip_cap"] = 2
        self.open_wk = [("worker/a", "workeracct"), ("worker/b", "workeracct"), ("feature/x", "workeracct"), ("worker/c", "alice")]
        self.backlog(BID, [{}, {"pr": 7}])                # part 2 continues an existing PR
        self.start()
        self.assertEqual(self.started, [2])
        self.assertEqual(self.d.HELD_ON, {f"{BID}:0": ["WIP cap wallet"]})
        ev = self.events("wip")
        self.assertEqual(ev, [f"WIP CAP: 2/2 open worker/ PRs in wallet; {BID} part 1 waits"])
        self.start()
        self.assertEqual(len(self.events("wip")), 1)       # not every pass
        self.d._WIP.clear()
        self.open_wk = [("worker/a", "workeracct")]
        self.start()
        self.assertIn(1, self.started)

    def test_running_new_pr_tasks_count_and_zero_turns_it_off(self):
        self.w["wip_cap"] = 2
        self.open_wk = [("worker/a", "workeracct")]
        self.backlog(BID, [{}, {}, {}])
        self.w["max_parallel"] = 3
        self.start()
        self.assertEqual(self.started, [1])               # 1 open + 1 running = 2: the cap
        self.started.clear()
        self.w["wip_cap"] = 0
        self.backlog(BID, [{}, {}])
        self.start()
        self.assertEqual(self.started, [1, 2])

    def test_unreadable_count_fails_open(self):
        self.d.gh_token = lambda: None
        self.backlog(BID, [{}])
        self.start()
        self.assertEqual(self.started, [1])

    def test_status_block(self):
        self.w["wip_cap"] = 2
        self.open_wk = [("worker/a", "workeracct"), ("worker/b", "workeracct")]
        self.backlog(BID, [{}])
        self.start()
        s = self.d.wip_status()
        self.assertEqual(s["cap"], self.d.WIP_CFG[0])
        self.assertEqual(s["repos"]["wallet"]["open"], 2)


class Filler(FlowHost):
    def test_held_parts_leave_room_for_other_approved_backlogs(self):
        self.states = {12: "OPEN"}
        self.backlog(BID, [{"after_prs": [12]}, {"after_prs": [12]}])
        self.backlog(BID2, [{}])
        self.start()
        self.assertEqual(self.started, [1])               # BID2's part 1 is the filler
        self.assertEqual(self.d.HELD_ON, {f"{BID}:0": ["wallet#12"], f"{BID}:1": ["wallet#12"]})
        self.assertEqual(self.rec(BID2)["parts"][0]["state"], "running")

    def test_unapproved_or_finished_records_are_never_filler(self):
        self.states = {12: "OPEN"}
        self.backlog(BID, [{"after_prs": [12]}])
        self.backlog(BID2, [{}], state="cancelled")
        self.start()
        self.assertEqual(self.started, [])


class HeldRisk(FlowHost):
    def setUp(self):
        super().setUp()
        self.w["merge_clearance"] = {"wallet": RULE}

    def test_backlog_registration_warns_never_refuses(self):
        self.views = {12: [view(12, headRefName="feature/theirs", author={"login": "alice"})],
                      13: [view(13)], 14: [view(14, state="MERGED")]}
        b = self.backlog(BID, [{"after_prs": [12]}, {"after_prs": [13]}, {"after_prs": [14]}, {"stack": True}])
        texts = self.d.backlog_held_risk(b, self.w)
        self.assertEqual(len(texts), 3)
        self.assertTrue(texts[0].startswith(f"HELD-RISK: {BID} part 1 depends on wallet#12 is not ours"))
        self.assertIn("no clearance path", texts[1])
        self.assertIn("a stacked part starts only once", texts[2])
        self.assertEqual(len(self.events("held-risk")), 3)
        self.assertEqual(self.rec(BID)["state"], "active")

    def test_own_pr_with_clearance_or_off_merge_repos(self):
        self.views = {13: [view(13)]}
        self.reviews[13] = [cleared()]
        self.assertEqual(self.d.dep_risks("wallet", self.repo, self.w, [13]), [])
        self.w["merge_repos"] = []
        self.d._VIEWS.clear()
        self.assertIn("merge_repos", self.d.dep_risks("wallet", self.repo, self.w, [13])[0])

    def test_queued_task_is_checked_once(self):
        self.views = {12: [view(12, headRefName="feature/theirs", author={"login": "alice"})]}
        t = {"id": "T1", "repo": "wallet", "after_prs": [12]}
        self.assertIn("HELD-RISK: T1", self.d.task_held_risk(t, self.repo, self.w))
        self.assertIsNone(self.d.task_held_risk(t, self.repo, self.w))
        self.assertEqual(len(self.events("held-risk")), 1)


class Meter(FlowHost):
    def test_flow_tick_and_digest_line(self):
        self.d.HELD_ON.update({"T1": ["wallet#12"]})
        self.d.HELD.add("T1")
        self.d.flow_tick({}, now=self.t)
        self.d.flow_tick({}, now=self.t + 120)
        st = self.d.heartbeat.read_json(self.d.FLOW_STATE)
        self.assertEqual(st["since_digest"]["held_idle_s"], 120.0)
        self.assertEqual(self.d.FLOW_SNAP[0]["held_on"], ["wallet#12"])
        with open(self.d.DIGEST_STATE, "w") as fh:
            json.dump({"last": self.t - 2 * 86400}, fh)
        text = self.d.daily_digest(now=self.t + 130)
        self.assertIn("FLOW: worker idle 0.0 h, of which 0.0 h with approved work held (behind wallet#12 0.0 h).", text)
        self.assertEqual(self.d.heartbeat.read_json(self.d.FLOW_STATE)["since_digest"]["held_idle_s"], 0.0)
        self.assertIn("FLOW:", self.events("digest")[0])

    def test_status_snapshot_carries_flow_wip_and_held_on(self):
        self.d.HELD_ON.update({"T1": ["wallet#12"]})
        self.d.flow_tick({}, now=self.t)
        snap = self.d.status_snapshot({}, self.t)
        self.assertEqual(snap["held_on"], {"T1": ["wallet#12"]})
        self.assertIn("held_idle_s_today", snap["flow"])
        self.assertEqual(snap["wip"]["cap"], 5)


class EndToEnd(Rig):
    """The dispatcher as a process (fake claude and gh): the queued-task path."""

    def view12(self, state):
        return (f"pr view 12 --repo acme/wallet --json state,mergedAt", {"state": state}, 0)

    def test_closed_after_pr_event_and_the_approval_stays_reusable(self):
        self.github(extra=[self.view12("CLOSED")])
        self.run_task(after_prs=[12])
        self.assertIn("closed without merging", self.outcome("rejected", self.tid()))
        ev = self.events_of("dependency")
        self.assertTrue(ev and ev[0].startswith("DEPENDENCY CLOSED: "))
        self.github()                                    # the same owner message, resubmitted without it
        self.queue(self.task(self.ts, tid="T20261126120000-abc777"))
        self.dispatch()
        self.assertIn("- status: ", self.outcome("done", "T20261126120000-abc777"))

    def test_held_task_shows_in_flow_json(self):
        self.github(extra=[self.view12("OPEN")])
        self.run_task(after_prs=[12])
        with open(os.path.join(self.state, "flow.json")) as fh:
            st = json.load(fh)
        self.assertEqual(st["obs"], {"idle": True, "on": ["wallet#12"]})
        self.assertTrue(self.events_of("held-risk"))      # the dependency view is unanswered: unknown path

    def test_submit_prints_the_dependency_note(self):
        r = self.task_py("submit", "--owner-ts", str(self.ts), "--repo", "wallet", "--after-pr", "12")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("HELD-RISK event", r.stdout)
        self.assertIn("nothing is refused", r.stdout)

    def test_wip_cap_holds_a_queued_new_pr_but_not_a_continuation(self):
        self.set_worker(wip_cap=2)
        self.render()
        mine = [{"number": n, "headRefName": f"worker/T{n}-x", "author": {"login": "workeracct"}} for n in (1, 2)]
        self.github(pr=self.pr(), extra=[("pr list --repo acme/wallet --state open --author workeracct", mine, 0)])
        self.run_task()
        self.assertEqual(self.tasks("queue"), [self.tid() + ".json"])
        self.assertEqual(self.events_of("wip"), [f"WIP CAP: 2/2 open worker/ PRs in wallet; {self.tid()} waits"])
        self.dispatch()
        self.assertEqual(len(self.events_of("wip")), 1)
        other = "T20261126120000-abc778"
        from common import direct_msg, OWNER
        ts2 = self.now()
        self.write_messages(direct_msg(OWNER, text="Continue PR 7 please", ts=ts2))
        self.queue(self.task(ts2, tid=other, pr=7))
        self.dispatch()
        self.assertIn("- status: ", self.outcome("done", other))   # a continuation is never held
        self.assertEqual(self.tasks("queue"), [self.tid() + ".json"])

    def tid(self):
        from test_worker_stage_a import TID
        return TID

    def events_of(self, kind):
        ed = os.path.join(self.data, "tasks", "events")
        out = []
        for n in sorted(os.listdir(ed)) if os.path.isdir(ed) else []:
            with open(os.path.join(ed, n)) as fh:
                e = json.load(fh)
            if e["kind"] == kind:
                out.append(e["text"])
        return out


if __name__ == "__main__":
    unittest.main()
