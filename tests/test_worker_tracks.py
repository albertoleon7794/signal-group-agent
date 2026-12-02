"""Harness round 3a: model choice (--model, worker.default_model, per backlog part), tracks (several
parts as one worker run), start conditions (--after-pr, --base-pr), and --retarget/--close bound to
the approved text. GitHub is a fake gh; origin a local bare repo (stage A)."""
import importlib.util, json, os, subprocess, sys

from common import OWNER, SCRIPTS, reaction_msg
from test_worker_stage_a import PR_BRANCH, TID, StageA

THUMBS = "\U0001F44D"
BID = "B20261127010101-abcdef"


def load(name):
    sys.path.insert(0, SCRIPTS)
    spec = importlib.util.spec_from_file_location(name + "_under_test", os.path.join(SCRIPTS, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Rig(StageA):
    def approve(self, text):
        msg = self.now() - 5000
        e = {"ts": msg, "at": "2026-11-27T12:00:00Z", "recipients": [OWNER], "group": None, "note_to_self": False,
             "message": text, "quote_ts": None, "edit_of": None, "results": [{"uuid": OWNER, "type": "SUCCESS"}]}
        with open(self.path("sent.jsonl"), "a") as fh:
            fh.write(json.dumps(e) + "\n")
        self.write_messages(reaction_msg(OWNER, THUMBS, msg, ts=msg + 1000))
        return msg

    def backlog_request(self, text):
        msg = self.approve(text)
        d = os.path.join(self.data, "tasks", "backlog-requests")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, BID + ".json"), "w") as fh:
            json.dump({"id": BID, "approved_msg": msg, "submitted_at": "x"}, fh)
        return msg

    def backlog(self):
        with open(os.path.join(self.state, "backlogs", BID + ".json")) as fh:
            return json.load(fh)

    def args(self):
        with open(os.path.join(self.claude_log, "args")) as fh:
            return fh.read().split("\n")

    def runs(self):
        p = os.path.join(self.claude_log, "runs")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [l for l in fh.read().splitlines() if l.startswith("start")]

    def task_py(self, *args):
        return subprocess.run([sys.executable, "-B", self.path("task.py"), *args], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def hook_of(self, tid):
        with open(os.path.join(self.state, "runs", tid + ".settings.json")) as fh:
            s = json.load(fh)
        return next(h["command"] for m in s["hooks"]["PreToolUse"] for h in m["hooks"]
                    if "block-publish.py" in h["command"])

    def done_mds(self):
        return {n[:-3]: self.outcome("done", n[:-3]) for n in self.tasks("done") if n.endswith(".md")}


class Models(Rig):
    def test_config_default_model_is_validated(self):
        wc = load("workercfg")
        w, problems = wc.parse({"worker": {"repos": {}, "default_model": "sonnet"}}, self.work_dir)
        self.assertEqual((w["default_model"], problems), ("sonnet", []))
        w, problems = wc.parse({"worker": {"repos": {}, "default_model": "claude-opus-4-1; rm -rf /"}}, self.work_dir)
        self.assertEqual(w["default_model"], "opus")
        self.assertIn("worker.default_model", problems[0])
        self.assertEqual(wc.parse({"worker": {"repos": {}}}, self.work_dir)[0]["timeout_minutes"], 480)

    def test_default_model_is_passed_and_reported(self):
        self.github()
        self.run_task()
        a = self.args()
        self.assertEqual(a[a.index("--model") + 1], "opus")
        self.assertIn("- model: opus (claude --model opus)", self.outcome("done", TID))

    def test_task_model_overrides_the_default(self):
        self.github()
        self.run_task(model="sonnet")
        a = self.args()
        self.assertEqual(a[a.index("--model") + 1], "sonnet")
        self.assertIn("- model: sonnet", self.outcome("done", TID))

    def test_unknown_model_in_a_task_file_is_rejected(self):
        for bad in ("gpt-4", "--dangerously-skip-permissions", "", 3, ["opus"]):
            with self.subTest(bad=bad):
                tid = "T20261126120000-abc12" + str(len(str(bad)) % 10)
                self.queue(self.task(self.ts, tid=tid, model=bad))
                self.dispatch()
                self.assertIn("model is not one of", self.outcome("rejected", tid))
        self.assertIsNone(self.prompt())

    def test_task_py_validates_model(self):
        r = self.task_py("submit", "--owner-ts", str(self.ts), "--repo", "wallet", "--model", "haiku")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--model 'haiku' is not one of opus, sonnet", r.stderr)
        r = self.task_py("submit", "--owner-ts", str(self.ts), "--repo", "wallet", "--model", "sonnet")
        self.assertEqual(r.returncode, 0, r.stderr)
        [n] = self.tasks("queue")
        with open(os.path.join(self.data, "tasks", "queue", n)) as fh:
            self.assertEqual(json.load(fh)["model"], "sonnet")

    def test_backlog_part_model(self):
        wo = load("workorder")
        with self.assertRaises(wo.Invalid):
            wo.parse("Work order (backlog):\nPart 1: wallet --model gpt\nx")
        [p] = wo.parse("Work order (backlog):\nPart 1: wallet --model sonnet\nx")
        self.assertEqual(p["model"], "sonnet")


class Tracks(Rig):
    TRACK = ("Tonight's track.\n\nWork order (backlog):\nPart 1: wallet --track A --model sonnet\nAdd the CHANGELOG.\n"
             "Part 2: wallet --track A\nFix the README typo.\nPart 3: wallet\nSomething independent.")

    def test_parse_rules(self):
        wo = load("workorder")
        for text, why in (
                ("Work order (backlog):\nPart 1: wallet --track A\nx\nPart 2: other --track A\ny", "same repo"),
                ("Work order (backlog):\nPart 1: wallet --track A\nx\nPart 2: wallet --track A --pr 3\ny",
                 "only the first part of track"),
                ("Work order (backlog):\nPart 1: wallet --track A\nx\nPart 2: wallet\ny\nPart 3: wallet --track A\nz",
                 "must be consecutive"),
                ("Work order (track):\nPart 1: wallet\nx\nPart 2: wallet --stack-on-previous\ny", "one track already"),
                ("Work order (backlog):\nPart 1: wallet --track 'a b'\nx", "is not a short name"),
                ("Work order (backlog):\nPart 1: wallet --retarget dev\nx", "need --pr"),
                ("Work order (backlog):\nPart 1: wallet --pr 3 --retarget dev --close\nx", "not both"),
                ("Work order (backlog):\nPart 1: wallet --base-pr 4 --base dev\nx", "at most one of"),
                ("Work order (backlog):\nPart 1: wallet --after-pr 4,x\nx", "--after-pr takes")):
            with self.subTest(text=text):
                with self.assertRaises(wo.Invalid) as cm:
                    wo.parse(text)
                self.assertIn(why, str(cm.exception))
        parts = wo.parse("Work order (track):\nPart 1: wallet --base dev\nx\nPart 2: wallet\ny")
        self.assertEqual([p["track"] for p in parts], ["track", "track"])
        self.assertEqual(wo.track_runs(parts), [[0, 1]])
        self.assertTrue(wo.is_backlog("Work order (track):"))

    def test_a_track_is_one_run_with_one_branch(self):
        self.github()
        self.backlog_request(self.TRACK)
        self.dispatch()
        b = self.backlog()
        self.assertEqual([p["state"] for p in b["parts"]], ["done", "done", "done"])
        self.assertEqual(b["parts"][0]["task"], b["parts"][1]["task"])
        self.assertNotEqual(b["parts"][0]["task"], b["parts"][2]["task"])
        self.assertEqual(len(self.runs()), 2)
        mds = self.done_mds()
        track = mds[b["parts"][0]["task"]]
        self.assertIn(f"- backlog: {BID} part 1-2", track)
        self.assertIn("- model: sonnet", track)
        self.assertIn("- model: opus", mds[b["parts"][2]["task"]])

    def test_track_prompt(self):
        self.github()
        self.backlog_request("Work order (track):\nPart 1: wallet\nAdd the CHANGELOG.\nPart 2: wallet\nFix the typo.")
        self.dispatch()
        p = self.prompt()
        self.assertIn("You do parts 1 and 2 of 2, as one track: one branch, one pull request, and one commit per "
                      "part", p)
        self.assertIn("Part 1 (commit 1 of 2 in this track):\nAdd the CHANGELOG.", p)
        self.assertIn("Part 2 (commit 2 of 2 in this track):\nFix the typo.", p)
        self.assertIn("SELF-REVIEW that part's diff", p)
        self.assertIn("never rebase", p)


class AfterPR(Rig):
    def view(self, n, state):
        return (f"pr view {n} --repo acme/wallet --json state,mergedAt", {"state": state}, 0)

    def test_waits_while_open_then_starts_after_merge(self):
        self.github(extra=[self.view(12, "OPEN")])
        self.run_task(after_prs=[12])
        self.assertEqual(self.tasks("queue"), [TID + ".json"])
        self.assertIsNone(self.prompt())
        self.assertTrue(any(e.get("event") == "waiting-for-prs" and e.get("prs") == [12] for e in self.worker_log()))
        self.github(extra=[self.view(12, "MERGED")])
        self.dispatch()
        self.assertIn("- status: done", self.outcome("done", TID))
        self.assertIn("started from origin/main", self.prompt())

    def test_closed_unmerged_pr_rejects(self):
        self.github(extra=[self.view(12, "MERGED"), self.view(13, "CLOSED")])
        self.run_task(after_prs=[12, 13])
        self.assertIn("PR #13 was closed without merging", self.outcome("rejected", TID))

    def test_held_task_does_not_block_others_or_count_as_work(self):
        self.github(extra=[self.view(12, "OPEN")])
        self.queue(self.task(self.ts, tid=TID, after_prs=[12]))
        other = "T20261126120001-abc124"
        from common import direct_msg
        ts2 = self.now()
        self.write_messages(direct_msg(OWNER, text="And fix the README", ts=ts2))
        self.queue(self.task(ts2, tid=other))
        self.dispatch()
        self.assertEqual(self.tasks("queue"), [TID + ".json"])
        self.assertIn("- status: ", self.outcome("done", other))

    def test_expires_with_the_approval(self):
        self.github(extra=[self.view(12, "OPEN")])
        old = self.now() - 25 * 3_600_000
        from common import direct_msg
        self.write_messages(direct_msg(OWNER, text="Do it after #12", ts=old))
        self.queue(self.task(old, tid=TID, after_prs=[12]))
        self.dispatch()
        self.assertIn("older than worker.max_age_hours", self.outcome("rejected", TID))

    def test_bad_after_prs_in_a_task_file(self):
        for bad in ([], [0], [3, 3], "12", list(range(1, 13))):
            with self.subTest(bad=bad):
                tid = "T20261126120000-abc1" + format(len(str(bad)) % 100, "02d")
                self.queue(self.task(self.ts, tid=tid, after_prs=bad))
                self.dispatch()
                self.assertIn("after_prs is not a list", self.outcome("rejected", tid))

    def test_backlog_part_waits_while_an_independent_part_runs(self):
        self.github(extra=[self.view(12, "OPEN")])
        self.backlog_request("Work order (backlog):\nPart 1: wallet --after-pr 12\nAfter the merge.\n"
                             "Part 2: wallet --stack-on-previous\nOn top.\nPart 3: wallet\nIndependent.")
        self.dispatch()
        self.assertEqual([p["state"] for p in self.backlog()["parts"]], ["pending", "pending", "done"])
        self.github(extra=[self.view(12, "CLOSED")])
        self.dispatch()
        b = self.backlog()
        self.assertEqual([p["state"] for p in b["parts"]], ["skipped", "skipped", "done"])
        self.assertIn("closed without merging", b["parts"][0]["reason"])


class BasePR(Rig):
    def test_base_pr_resolves_to_its_head_branch_at_start(self):
        self.github(extra=[("pr view 9 --repo acme/wallet --json state,headRefName", {
            "state": "OPEN", "headRefName": PR_BRANCH, "baseRefName": "main", "isCrossRepository": False}, 0)])
        self.mode("commit", "push")
        self.run_task(base_pr=9)
        md = self.outcome("done", TID)
        self.assertIn(f"- base: origin/{PR_BRANCH} ({self.pr_head[:12]})", md)
        self.assertIn(f"SW_TASK_BASE={PR_BRANCH}", self.hook_command())

    def test_base_pr_merged_uses_its_base_and_fork_head_is_refused(self):
        self.github(extra=[("pr view 9 --repo acme/wallet --json state,headRefName", {
            "state": "MERGED", "headRefName": PR_BRANCH, "baseRefName": "main", "isCrossRepository": False}, 0)])
        self.run_task(base_pr=9)
        self.assertIn("- base: origin/main", self.outcome("done", TID))
        tid = "T20261126120000-abc999"
        self.github(extra=[("pr view 9 --repo acme/wallet --json state,headRefName", {
            "state": "OPEN", "headRefName": "x", "baseRefName": "main", "isCrossRepository": True}, 0)])
        from common import direct_msg
        ts2 = self.now()
        self.write_messages(direct_msg(OWNER, text="Start on PR 9", ts=ts2))
        self.queue(self.task(ts2, tid=tid, base_pr=9))
        self.dispatch()
        self.assertIn("its head is on a fork", self.outcome("rejected", tid))

    def test_base_pr_with_base_or_pr_is_rejected(self):
        self.queue(self.task(self.ts, tid=TID, base_pr=9, base="main"))
        self.dispatch()
        self.assertIn("base_pr is a pull request number, and only for a new branch", self.outcome("rejected", TID))


class RetargetClose(Rig):
    def test_owner_text_must_ask_for_close_and_retarget(self):
        self.github(pr=self.pr())
        self.run_task(pr=7, close=True)       # "Please apply the three contract fixes ..." says nothing of closing
        self.assertIn("--close: the approved text does not ask for it", self.outcome("rejected", TID))
        tid = "T20261126120000-abc777"
        self.queue(self.task(self.ts, tid=tid, pr=7, retarget="develop"))
        self.dispatch()
        self.assertIn("--retarget develop: the approved text does not ask for it", self.outcome("rejected", tid))

    def test_work_order_must_carry_the_option(self):
        self.github(pr=self.pr())
        msg = self.approve("Work order: in wallet, close PR 7, it is superseded.")
        self.queue({"id": TID, "approved_msg": msg, "repo": "wallet", "pr": 7, "close": True})
        self.dispatch()
        self.assertIn("a work order must carry `--close`", self.outcome("rejected", TID))
        msg = self.approve("Work order: in wallet, PR 7 is superseded by #9. --close")
        tid = "T20261126120000-abc778"
        self.queue({"id": tid, "approved_msg": msg, "repo": "wallet", "pr": 7, "close": True})
        self.dispatch()
        self.assertIn("- status: done", self.outcome("done", tid))
        self.assertIn("SW_TASK_ALLOW_CLOSE=1", self.hook_of(tid))
        self.assertIn("gh pr close 7", self.prompt())

    def test_retarget_reaches_the_hook_and_prompt(self):
        self.github(pr=self.pr())
        msg = self.approve("Work order: in wallet, PR 7 --retarget develop and merge develop into it.")
        self.queue({"id": TID, "approved_msg": msg, "repo": "wallet", "pr": 7, "retarget": "develop"})
        self.dispatch()
        self.assertIn("SW_TASK_ALLOW_BASE=develop", self.hook_command())
        self.assertIn("gh pr edit 7 --base develop", self.prompt())

    def test_task_py_rules(self):
        r = self.task_py("submit", "--owner-ts", str(self.ts), "--repo", "wallet", "--close")
        self.assertIn("give --pr <N>", r.stderr)
        r = self.task_py("submit", "--owner-ts", str(self.ts), "--repo", "wallet", "--pr", "7", "--retarget", "a..b")
        self.assertIn("is not a plain branch name", r.stderr)
        r = self.task_py("submit", "--owner-ts", str(self.ts), "--repo", "wallet", "--after-pr", "7,x")
        self.assertIn("--after-pr takes pull request numbers", r.stderr)
        r = self.task_py("submit", "--owner-ts", str(self.ts), "--repo", "wallet", "--after-pr", "#7,8",
                         "--base-pr", "9")
        self.assertEqual(r.returncode, 0, r.stderr)
        [n] = self.tasks("queue")
        with open(os.path.join(self.data, "tasks", "queue", n)) as fh:
            t = json.load(fh)
        self.assertEqual((t["after_prs"], t["base_pr"]), ([7, 8], 9))


class SubAgentCap(Rig):
    def test_prompt_caps_sub_agents_by_free_cores(self):
        self.github()
        self.set_machine(mem_gib=64, load=0.5)               # nproc 8: (8 - 0.5) / 4 -> 1
        self.run_task()
        self.assertIn("run at most 1 sub-agent(s) at once", self.prompt())
        self.assertIn("never `isolation: worktree`", self.prompt())

    def test_no_spare_cores_no_sub_agents(self):
        self.github()
        self.set_machine(mem_gib=64, load=5.5)               # (8 - 5.5) / 4 -> 0
        self.run_task()
        self.assertIn("do not start any (the Agent tool)", self.prompt())
