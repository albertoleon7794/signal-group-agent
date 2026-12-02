"""A-67: the lane and area WIP caps (worker/lanes.py and dispatch.lane_area_hold). Lanes, areas, branches and
logins are fake."""
import os, sys, unittest

from worker_common import REPO
from test_worker_flow import BID, BID2, FlowHost

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(REPO, "worker"))
sys.path.insert(0, os.path.join(REPO, "scripts"))
import lanes  # noqa: E402
import workercfg  # noqa: E402


def part(n, state="pending", lane="L1", area="widgets", tier=1, branch=None, **extra):
    p = {"repo": "wallet", "state": state, "map": {"lane": lane, "area": area, "tier": tier, "paths": []}}
    if branch:
        p["branch"] = branch
    p.update(extra)
    return p


class Pure(unittest.TestCase):
    def test_lane_open_counts_running_and_done_with_an_open_pr(self):
        bls = {"B1": {"parts": [part(1, "done", branch="worker/a"), part(2, "running"), part(3, "done", branch="worker/gone"),
                                part(4, lane="L2", state="running"), part(5)]},
               "B2": {"parts": [part(1, "done", branch="worker/b")]}}
        self.assertEqual(lanes.lane_open(bls, "wallet", "L1", {"worker/a", "worker/b"}), ["B1:1", "B1:2", "B2:1"])
        self.assertEqual(lanes.lane_open(bls, "other", "L1", {"worker/a"}), [])

    def test_area_waiting_counts_uncleared_t1_t2_only(self):
        bls = {"B1": {"parts": [part(1, "done", branch="worker/a"), part(2, "done", branch="worker/b", tier=0),
                                part(3, "done", branch="worker/c", seam_tier={"tier": "T2"}),
                                part(4, "done", branch="worker/d", tier=0, seam_tier={"tier": "T1"}),
                                part(5, "done", branch="worker/e", area="other")]}}
        heads = {"worker/a", "worker/b", "worker/c", "worker/d", "worker/e"}
        self.assertEqual(lanes.area_waiting(bls, "wallet", "widgets", heads, lambda b: None), ["B1:1", "B1:3", "B1:4"])
        self.assertEqual(lanes.area_waiting(bls, "wallet", "widgets", heads, lambda b: b == "worker/c"), ["B1:1", "B1:4"])

    def test_part_tier(self):
        self.assertEqual(lanes.part_tier({"map": {"tier": 0}}), 0)
        self.assertEqual(lanes.part_tier({"map": {"tier": 0}, "seam_tier": {"tier": "T2"}}), 2)
        self.assertEqual(lanes.part_tier({}), 1)
        self.assertEqual(lanes.row({"map": {"lane": "L3"}}), ("L3", None))

    def test_config(self):
        w, probs = workercfg.parse({})
        self.assertEqual((w["lane_wip_cap"], w["area_wait_cap"], probs), (2, 2, []))
        w, probs = workercfg.parse({"worker": {"lane_wip_cap": 0, "area_wait_cap": 7}})
        self.assertEqual((w["lane_wip_cap"], w["area_wait_cap"], probs), (0, 7, []))
        for k in ("lane_wip_cap", "area_wait_cap"):
            for bad in (-1, 51, True, "2", 1.5):
                w, probs = workercfg.parse({"worker": {k: bad}})
                self.assertEqual(probs, [f"worker.{k}: must be a whole number from 0 (off) to 50"], (k, bad))
                self.assertEqual(w[k], 2)


class Host(FlowHost):
    def setUp(self):
        super().setUp()
        self.w.update(wip_cap=10, lane_wip_cap=2, area_wait_cap=2, max_parallel=3)

    def test_lane_cap_holds_once_per_change_and_frees_when_a_pr_goes(self):
        self.open_wk = [("worker/a", "workeracct"), ("worker/b", "workeracct")]
        self.backlog(BID2, [part(1, "done", branch="worker/a", area="w1"), part(2, "done", branch="worker/b", area="w2")])
        self.backlog(BID, [part(1, area="w3"), part(2, lane="L2", area="w3")])
        self.start()
        self.assertEqual(self.started, [2])
        self.assertEqual(self.d.HELD_ON, {f"{BID}:0": ["lane cap wallet:L1"]})
        self.assertEqual(self.events("lane"), [f"LANE CAP: 2/2 open slices in lane L1 of wallet ({BID2}:1, {BID2}:2); "
                                               f"backlog {BID} part 1 waits until one merges or closes"])
        self.assertEqual(self.d.lane_area_status()["holds"]["lane cap wallet:L1"]["n"], 2)
        self.start()
        self.assertEqual(len(self.events("lane")), 1)      # not every pass
        self.d._WIP.clear()
        self.open_wk = [("worker/a", "workeracct")]
        self.started.clear()
        self.start()
        self.assertIn(1, self.started)

    def test_area_cap_counts_uncleared_t1_and_never_holds_a_t0_part(self):
        self.open_wk = [("worker/a", "workeracct"), ("worker/b", "workeracct"), ("worker/c", "workeracct")]
        self.backlog(BID2, [part(1, "done", branch="worker/a", lane="La"), part(2, "done", branch="worker/b", lane="Lb"),
                            part(3, "done", branch="worker/c", lane="Lc", tier=0)])
        self.backlog(BID, [part(1, lane="Ld"), part(2, lane="Le", tier=0)])
        self.start()
        self.assertEqual(self.started, [2])                 # the T0 part starts; the T1 part waits
        self.assertEqual(self.d.HELD_ON, {f"{BID}:0": ["area cap wallet:widgets"]})
        self.assertIn("AREA CAP: 2/2 of our open T1/T2 PRs in area widgets of wallet", self.events("area")[0])

    def test_area_cap_reads_clearance_where_a_rule_exists(self):
        self.open_wk = [("worker/a", "workeracct"), ("worker/b", "workeracct")]
        self.w["merge_clearance"] = {"wallet": {"reviewers": ["fake-partner"], "verdict": "CLEARED"}}
        self.d.pr_view = lambda token, up, n, now=None: {"headRefOid": "f" * 40, "baseRefName": "trunk"}
        self.d.pr_cleared = lambda w, repo, n, view, token, up, now=None: (n == 100, "fake")
        self.backlog(BID2, [part(1, "done", branch="worker/a", lane="La"), part(2, "done", branch="worker/b", lane="Lb")])
        self.backlog(BID, [part(1, lane="Lc")])
        self.start()
        self.assertEqual(self.started, [1])                 # PR 100 (worker/a) is cleared: 1 waiting < 2

    def test_no_map_no_cap_zero_off_and_passes_never_held(self):
        self.open_wk = [("worker/a", "workeracct"), ("worker/b", "workeracct")]
        self.backlog(BID2, [part(1, "done", branch="worker/a"), part(2, "done", branch="worker/b")])
        self.backlog(BID, [{}, part(2, pr=7)])
        self.start()
        self.assertEqual(sorted(self.started), [1, 2])
        self.started.clear()
        self.w.update(lane_wip_cap=0, area_wait_cap=0)
        self.backlog(BID, [part(1)])
        self.start()
        self.assertEqual(self.started, [1])

    def test_unreadable_open_prs_fail_open(self):
        self.d.gh_token = lambda: None
        self.backlog(BID2, [part(1, "running"), part(2, "running")])
        self.backlog(BID, [part(1)])
        self.start()
        self.assertEqual(self.started, [1])


if __name__ == "__main__":
    unittest.main()
