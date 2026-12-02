"""Backlogs: one 👍 on the agent's "Work order (backlog):" DM approves several parts.

task.py submit --approved-msg <ts> --backlog queues a request; the dispatcher checks the approval
again from the sealed send ledger (72-hour window), registers the backlog in its own state dir and
starts the parts in order. A stacked part waits for the one before it, and is skipped when that one
did not finish and push. Also: workorder.parse, backlog list/cancel, the relaxed duplicate check
and the notify/relay events."""
import importlib.util, json, os, subprocess, sys, time

from common import GROUP, OWNER, SCRIPTS, STRANGER, reaction_msg
from test_approved_msg import THUMBS, Approved

HOUR = 3_600_000


def load_workorder():
    sys.path.insert(0, SCRIPTS)
    spec = importlib.util.spec_from_file_location("workorder_under_test", os.path.join(SCRIPTS, "workorder.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def backlog_text(*parts):
    """A backlog DM: parts are (header options, text)."""
    lines = ["Here is tonight's plan.", "", "Work order (backlog):"]
    for i, (opts, text) in enumerate(parts, 1):
        lines.append(f"Part {i}: wallet{(' ' + opts) if opts else ''}")
        lines.append(text)
    return "\n".join(lines)


TWO = backlog_text(("", "Add a CHANGELOG entry."), ("", "Fix the README typo."))


class Parse(Approved):
    def setUp(self):
        super().setUp()
        self.wo = load_workorder()

    def bad(self, text, why):
        with self.assertRaises(self.wo.Invalid) as cm:
            self.wo.parse(text)
        self.assertIn(why, str(cm.exception))

    def test_parts_in_order_with_options(self):
        sha = "a" * 40
        parts = self.wo.parse(backlog_text(("--base develop --base-commit " + sha, "One\nline two"),
                                           ("--stack-on-previous", "Two"), ("--pr 12", "Three"),
                                           ("--branch worker/fix-it", "Four")))
        self.assertEqual([p["n"] for p in parts], [1, 2, 3, 4])
        self.assertEqual((parts[0]["base"], parts[0]["base_commit"], parts[0]["text"]), ("develop", sha, "One\nline two"))
        self.assertTrue(parts[1]["stack"])
        self.assertEqual((parts[2]["pr"], parts[3]["branch"]), (12, "worker/fix-it"))
        self.assertEqual(self.wo.describe(parts[1]), "part 2: wallet (stacked on the previous part)")
        self.assertTrue(self.wo.is_backlog(TWO))
        self.assertFalse(self.wo.is_backlog("Work order: one thing"))

    def test_rejects_bad_backlogs(self):
        self.bad("Work order: one thing", "no \"Work order (backlog):\" or \"Work order (track):\" line")
        self.bad(TWO + "\nWork order (backlog):\nPart 1: wallet\nx", "more than one")
        self.bad("Work order (backlog):\nPart 2: wallet\nx", "out of order")
        self.bad("Work order (backlog):\nPart 1: wallet\nx\nPart 3: wallet\ny", "out of order")
        self.bad("Work order (backlog):\nstray text\nPart 1: wallet\nx", "must be \"Part 1")
        self.bad("Work order (backlog):\n", "no parts")
        self.bad("Work order (backlog):\nPart 1: wallet\n", "has no text")
        self.bad(backlog_text(*[("", f"part {i}") for i in range(16)]), "at most 15 parts")
        self.assertEqual(len(self.wo.parse(backlog_text(*[("", f"part {i}") for i in range(15)]))), 15)
        self.bad(backlog_text(("--stack-on-previous", "x")), "part 1 cannot stack")
        self.bad("Work order (backlog):\nPart 1: wallet\nx\nPart 2: other --stack-on-previous\ny", "another repo")
        self.bad(backlog_text(("--pr 3 --base main", "x")), "at most one of")
        self.bad(backlog_text(("--stack-on-previous --stack-on-previous", "x")), "given twice")
        self.bad(backlog_text(("--merge", "x")), "--merge takes only --pr")
        self.bad(backlog_text(("--pr", "x")), "unknown or incomplete option")
        self.bad(backlog_text(("--pr abc", "x")), "not a pull request number")
        self.bad(backlog_text(("--branch main", "x")), "not a worker/ branch")
        self.bad(backlog_text(("--base-commit " + "a" * 40, "x")), "needs --base")
        self.bad(backlog_text(("--base main --base-commit abc", "x")), "full commit sha")
        self.bad(backlog_text(("", "x" * 4001)), "longer than 4000")
        self.bad("Work order (backlog):\nPart 1: ../evil\nx", "not a repo name")


class TaskPy(Approved):
    def task_py(self, *args, env=None):
        return subprocess.run([sys.executable, "-B", self.path("task.py"), *args], env=env or self.env,
                              capture_output=True, text=True, timeout=30)

    def test_tier_paths_runs_here_and_pr_queues_a_host_request(self):
        """A-66: task.py tier --paths predicts (method P) without the dispatcher; --pr queues a tier request."""
        r = self.task_py("tier", "--repo", "wallet", "--paths", "src/a.ts,docs/b.md", "--size", "40")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("seam tier of a planned slice in wallet (2 path(s)", r.stdout)
        self.assertRegex(r.stdout, r"\nTIER T[012] ")
        self.assertIn("worker.seam_tier is off", r.stdout)
        r = self.task_py("tier", "--repo", "wallet", "--pr", "7", "--wait", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = os.path.join(self.data, "tasks", "status-requests")
        [n] = [x for x in os.listdir(d) if x.endswith(".json")]
        with open(os.path.join(d, n)) as fh:
            o = json.load(fh)
        self.assertEqual((o["repo"], o["pr"], o["tier"]), ("wallet", 7, True))
        self.assertNotEqual(self.task_py("tier", "--repo", "nope", "--pr", "7").returncode, 0)
        self.assertIn("--pr goes alone", self.task_py("tier", "--repo", "wallet", "--pr", "7", "--paths", "a").stderr)

    def approve(self, text=TWO, ts=None):
        ts = ts or self.msg
        self.sent(ts=ts, text=text)
        self.write_messages(reaction_msg(OWNER, THUMBS, ts, ts=ts + 1000))

    def requests(self):
        d = os.path.join(self.data, "tasks", "backlog-requests")
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def test_submit_backlog_writes_a_request(self):
        self.approve()
        r = self.task_py("submit", "--approved-msg", str(self.msg), "--backlog")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("2 part(s)", r.stdout)
        self.assertIn("part 1: wallet", r.stdout)
        [name] = self.requests()
        p = os.path.join(self.data, "tasks", "backlog-requests", name)
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o640)
        with open(p) as fh:
            o = json.load(fh)
        self.assertEqual(set(o), {"id", "approved_msg", "submitted_at"})
        self.assertEqual((o["id"] + ".json", o["approved_msg"]), (name, self.msg))
        again = self.task_py("submit", "--approved-msg", str(self.msg), "--backlog")
        self.assertIn("already backlog request", again.stderr)
        self.assertEqual(len(self.requests()), 1)

    def test_backlog_refuses_other_options_and_bad_orders(self):
        self.approve()
        for extra in (("--repo", "wallet"), ("--note", "x"), ("--pr", "3"), ("--base", "main")):
            r = self.task_py("submit", "--approved-msg", str(self.msg), "--backlog", *extra)
            self.assertEqual(r.returncode, 2, extra)
            self.assertIn("--backlog takes only --approved-msg", r.stderr)
        r = self.task_py("submit", "--owner-ts", str(self.msg), "--backlog")
        self.assertIn("--backlog takes only", r.stderr)
        many = self.msg + 10
        self.approve(backlog_text(*[("", f"p{i}") for i in range(16)]), ts=many)
        r = self.task_py("submit", "--approved-msg", str(many), "--backlog")
        self.assertIn("at most 15 parts", r.stderr)
        other = self.msg + 20
        self.approve("Work order (backlog):\nPart 1: elsewhere\nx", ts=other)
        r = self.task_py("submit", "--approved-msg", str(other), "--backlog")
        self.assertIn("not in worker.repos", r.stderr)
        self.assertEqual(self.requests(), [])

    def test_backlog_needs_the_owners_approval(self):
        self.sent(text=TWO)
        self.write_messages(reaction_msg(STRANGER, THUMBS, self.msg, ts=self.msg + 1000))
        r = self.task_py("submit", "--approved-msg", str(self.msg), "--backlog")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no approval from the owner", r.stderr)

    def test_backlog_window_is_72_hours(self):
        old = self.now() - 48 * HOUR                  # past the 24h single-task window, inside 72h
        self.approve(ts=old)
        r = self.task_py("submit", "--approved-msg", str(old), "--backlog")
        self.assertEqual(r.returncode, 0, r.stderr)
        older = self.now() - 80 * HOUR
        self.approve(ts=older)
        r = self.task_py("submit", "--approved-msg", str(older), "--backlog")
        self.assertIn("older than max_age_hours (72h)", r.stderr)

    def test_single_submit_of_a_backlog_is_refused(self):
        self.approve()
        r = self.task_py("submit", "--approved-msg", str(self.msg), "--repo", "wallet")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--backlog", r.stderr)
        self.assertEqual(self.tasks("queue"), [])

    def test_registered_backlog_is_a_duplicate(self):
        self.approve()
        os.makedirs(os.path.join(self.data, "tasks"), exist_ok=True)
        with open(os.path.join(self.data, "tasks", "backlogs.txt"), "w") as fh:
            fh.write(f"B20261127010101-abcdef: active; work order {self.msg}; no part starts after x\n")
        r = self.task_py("submit", "--approved-msg", str(self.msg), "--backlog")
        self.assertIn("already backlog B20261127010101-abcdef (active)", r.stderr)
        with open(os.path.join(self.data, "tasks", "backlogs.txt"), "w") as fh:
            fh.write(f"B20261127010101-abcdef: rejected (bad); work order {self.msg}\n")
        r = self.task_py("submit", "--approved-msg", str(self.msg), "--backlog")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_list_and_cancel(self):
        self.assertIn("no backlogs reported yet", self.task_py("backlog", "list").stdout)
        self.approve()
        self.task_py("submit", "--approved-msg", str(self.msg), "--backlog")
        out = self.task_py("backlog", "list").stdout
        self.assertIn("waiting for the dispatcher", out)
        r = self.task_py("backlog", "cancel", "B20261127010101-abcdef")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = os.path.join(self.data, "tasks", "backlog-cancel")
        [n] = os.listdir(d)
        with open(os.path.join(d, n)) as fh:
            self.assertEqual(json.load(fh)["backlog"], "B20261127010101-abcdef")
        for bad in ("T20261127010101-abcdef", "../x", ""):
            self.assertEqual(self.task_py("backlog", "cancel", bad).returncode, 2, bad)
        ro = dict(self.env, SIGNAL_AGENT_READONLY="1")
        self.assertEqual(self.task_py("backlog", "cancel", "B20261127010101-abcdef", env=ro).returncode, 2)

    def finished(self, state, tid, key, ref, md):
        d = os.path.join(self.data, "tasks", state)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, tid + ".json"), "w") as fh:
            json.dump({"id": tid, key: ref, "repo": "wallet"}, fh)
        with open(os.path.join(d, tid + ".md"), "w") as fh:
            fh.write(md)

    def test_released_approval_may_be_resubmitted(self):
        self.sent()
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000))
        sub = ("submit", "--approved-msg", str(self.msg), "--repo", "wallet")
        self.finished("done", "T20261127010101-aaaaaa", "approved_msg", self.msg,
                      "# x\n- status: failed\n- approval: not used up: no worker ran, so ...\n")
        r = self.task_py(*sub)
        self.assertEqual(r.returncode, 0, r.stderr)
        for n in self.tasks("queue"):
            os.remove(os.path.join(self.data, "tasks", "queue", n))
        self.finished("rejected", "T20261127010102-aaaaaa", "approved_msg", self.msg, "# x\n- status: rejected\n")
        self.assertEqual(self.task_py(*sub).returncode, 0)
        # A queued one, or a finished one whose worker ran, still holds it.
        self.assertIn("already task", self.task_py(*sub).stderr)
        for n in self.tasks("queue"):
            os.remove(os.path.join(self.data, "tasks", "queue", n))
        self.finished("done", "T20261127010103-aaaaaa", "approved_msg", self.msg, "# x\n- status: failed\n")
        self.assertIn("already task T20261127010103-aaaaaa (done)", self.task_py(*sub).stderr)

    def event(self, kind, text, age=0, eid=None):
        d = os.path.join(self.data, "tasks", "events")
        os.makedirs(d, exist_ok=True)
        eid = eid or "E20261127010101-" + os.urandom(3).hex()
        p = os.path.join(d, eid + ".json")
        with open(p, "w") as fh:
            json.dump({"id": eid, "kind": kind, "at": "2026-11-27T01:01:01Z", "text": text}, fh)
        if age:
            t = time.time() - age
            os.utime(p, (t, t))
        return eid

    def test_notify_and_relay_show_events_and_idle(self):
        self.event("idle", "WORKER IDLE: nothing running since x. Ask the partner team")
        self.event("review", "REVIEW COMMENTS: 2 new on wallet PR #7")
        self.event("idle", "WORKER IDLE: stale", age=25 * 3600)
        out = self.task_py("notify", "--passes", "2", "--interval", "0").stdout
        self.assertEqual(out.count("WORKER IDLE: nothing running"), 1)            # once per run
        self.assertEqual(out.count("REVIEW COMMENTS: 2 new on wallet PR #7"), 1)
        self.assertNotIn("stale", out)
        with open(os.path.join(self.data, "tasks", "idle.json"), "w") as fh:
            json.dump({"idle": True, "since": "2026-11-27T01:00:00Z", "alarm": 1, "at": "x"}, fh)
        out = self.task_py("relay").stdout
        self.assertIn("WORKER IDLE since 2026-11-27T01:00:00Z", out)
        self.assertIn("REVIEW COMMENTS: 2 new", out)
        self.assertNotIn("stale", out)
        with open(os.path.join(self.data, "tasks", "idle.json"), "w") as fh:
            json.dump({"idle": False, "at": "2026-11-27T02:00:00Z"}, fh)
        self.assertIn("worker busy", self.task_py("relay").stdout)


class Dispatch(TaskPy):
    def setUp(self):
        super().setUp()
        self.render()

    def request(self, ts=None, bid="B20261127010101-abcdef"):
        d = os.path.join(self.data, "tasks", "backlog-requests")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, bid + ".json"), "w") as fh:
            json.dump({"id": bid, "approved_msg": ts or self.msg, "submitted_at": "x"}, fh)
        return bid

    def backlog(self, bid="B20261127010101-abcdef"):
        p = os.path.join(self.state, "backlogs", bid + ".json")
        if not os.path.exists(p):
            return None
        with open(p) as fh:
            return json.load(fh)

    def rejected(self, why, bid="B20261127010101-abcdef", ran=False):
        b = self.backlog(bid)
        self.assertEqual(b["state"], "rejected", b)
        self.assertIn(why, b["reason"])
        if not ran:
            self.assertIsNone(self.prompt(), "a worker ran")

    def ledger(self):
        p = os.path.join(self.state, "ledger.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(l) for l in fh if l.strip()]

    def dones(self):
        out = {}
        for n in self.tasks("done"):
            if n.endswith(".md"):
                out[n[:-3]] = self.outcome("done", n[:-3])
        return out

    def test_two_parts_run(self):
        self.approve()
        r = self.task_py("submit", "--approved-msg", str(self.msg), "--backlog")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.dispatch()
        [b] = [self.backlog(n[:-5]) for n in os.listdir(os.path.join(self.state, "backlogs"))]
        self.assertEqual(b["state"], "finished")
        self.assertEqual([p["state"] for p in b["parts"]], ["done", "done"])
        mds = self.dones()
        self.assertEqual(len(mds), 2)
        self.assertEqual(sorted(l for md in mds.values() for l in md.splitlines() if l.startswith("- backlog:")),
                         [f"- backlog: {b['id']} part 1", f"- backlog: {b['id']} part 2"])
        p = self.prompt()
        self.assertIn("one part of a backlog", p)
        self.assertIn("Self-review before the final push", p)      # item 9: the worker reviews its own diff
        self.assertIn('a "Self-review" section', p)
        self.assertIn("Fix the README typo." if "part 2" in p else "Add a CHANGELOG entry.", p)
        [entry] = [e for e in self.ledger() if e.get("id") == b["id"]]
        self.assertEqual((entry["owner_ts"], entry["approved_msg"]), (self.msg + 1000, self.msg))
        with open(os.path.join(self.data, "tasks", "backlogs.txt")) as fh:
            self.assertIn(f"{b['id']}: finished; work order {self.msg}", fh.read())

    def test_parallel_map_is_stored_per_part_and_a_missing_one_only_warns(self):
        """A-65: task.py prints the map's warnings and still queues; the dispatcher stores each part's row."""
        text = ("Parallel map: 1.1 (area: docs)\nCritical path: 1 > 2\nGates (not dependencies): none\n"
                "| Part | Kind | Lane | Paths | Seams touched | Tier | Depends on | Size |\n"
                "|---|---|---|---|---|---|---|---|\n"
                "| 1 | contract | L1 | CHANGELOG.md | none | T0 | none | 5 |\n\n") + TWO
        self.approve(text=text)
        r = self.task_py("submit", "--approved-msg", str(self.msg), "--backlog")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("parallel map: part 2 has no row", r.stdout)
        draft = os.path.join(self.dir, "draft.md")
        with open(draft, "w") as fh:
            fh.write(text)
        m = self.task_py("map", "--file", draft)
        self.assertEqual(m.returncode, 0, m.stderr)
        self.assertIn("part 1: contract, lane L1, area docs, tier T0", m.stdout)
        self.assertIn("WARNING: part 2 has no row", m.stdout)
        self.dispatch()
        [b] = [self.backlog(n[:-5]) for n in os.listdir(os.path.join(self.state, "backlogs"))]
        self.assertEqual(b["parts"][0]["map"], {"lane": "L1", "area": "docs", "paths": ["CHANGELOG.md"],
                                                "tier": 0, "kind": "contract"})
        self.assertNotIn("map", b["parts"][1])
        self.assertEqual([p["state"] for p in b["parts"]], ["done", "done"])

    def test_forged_ledger_is_ignored(self):
        self.sent(text=TWO, where=self.dpath("sent.jsonl"))
        self.sent_log(OWNER, self.msg, TWO)
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000))
        self.request()
        self.dispatch()
        self.rejected("a reaction alone is not enough")

    def test_edited_message_is_rejected(self):
        self.sent(text=TWO)
        self.sent(ts=self.msg + 500, text=TWO + "\nPart 3: wallet\nsneaked in", edit_of=self.msg)
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000))
        self.request()
        self.dispatch()
        self.rejected("was edited afterwards")

    def test_replay_of_the_message_or_approval(self):
        self.approve()
        self.request()
        self.dispatch()
        self.assertEqual(self.backlog()["state"], "finished")
        self.request(bid="B20261127010102-abcdef")
        self.queue({"id": "T20261127010103-abcdef", "approved_msg": self.msg, "repo": "wallet"})
        self.queue({"id": "T20261127010104-abcdef", "owner_ts": self.msg + 1000, "repo": "wallet"})
        self.dispatch()
        self.rejected("already dispatched", bid="B20261127010102-abcdef", ran=True)
        self.assertIn("already dispatched", self.outcome("rejected", "T20261127010103-abcdef"))
        self.assertIn("- status: rejected", self.outcome("rejected", "T20261127010104-abcdef"))
        # A reused request name is never registered again.
        self.request()
        self.dispatch()
        self.assertEqual(self.backlog()["state"], "finished")

    def test_expired_approval(self):
        old = self.now() - 80 * HOUR
        self.approve(ts=old)
        self.request(ts=old)
        self.dispatch()
        self.rejected("older than max_age_hours (72h)")

    def test_wrong_sender_and_group_reaction(self):
        self.sent(text=TWO)
        self.write_messages(reaction_msg(STRANGER, THUMBS, self.msg, ts=self.msg + 1000))
        self.request()
        self.dispatch()
        self.rejected("no approval from the owner")
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 2000, gid=GROUP))
        self.request(bid="B20261127010102-abcdef")
        self.dispatch()
        self.rejected("no approval from the owner", bid="B20261127010102-abcdef")

    def test_more_than_15_parts(self):
        self.approve(backlog_text(*[("", f"p{i}") for i in range(16)]))
        self.request()
        self.dispatch()
        self.rejected("at most 15 parts")

    def test_extra_fields_in_the_request(self):
        self.approve()
        d = os.path.join(self.data, "tasks", "backlog-requests")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "B20261127010101-abcdef.json"), "w") as fh:
            json.dump({"id": "B20261127010101-abcdef", "approved_msg": self.msg, "text": "do evil"}, fh)
        self.dispatch()
        self.rejected("names only id and approved_msg")

    def test_stacked_part_is_skipped_and_an_independent_one_runs(self):
        # Part 1 finishes but does not push (no remote): part 2, stacked on it, is skipped; part 3 runs.
        self.approve(backlog_text(("", "First."), ("--stack-on-previous", "Second, on the first."),
                                  ("", "Third, on its own.")))
        self.request()
        self.dispatch()
        b = self.backlog()
        self.assertEqual([p["state"] for p in b["parts"]], ["done", "skipped", "done"])
        self.assertIn("did not finish and push", b["parts"][1]["reason"])
        skipped = [md for md in self.dones().values() if "- status: skipped" in md]
        self.assertEqual(len(skipped), 1)
        self.assertIn("part 2 of 3", skipped[0])
        self.assertIn("Third, on its own.", self.prompt())

    def write_backlog(self, expires_at, n=2):
        os.makedirs(os.path.join(self.state, "backlogs"), exist_ok=True)
        b = {"id": "B20261127010101-abcdef", "approved_msg": self.msg, "state": "active", "registered_at": "x",
             "approval": {"approval_ts": self.msg + 1000, "kind": "reaction", "how": THUMBS, "owner": OWNER,
                          "source": "ledger"},
             "expires_at": expires_at, "text": TWO,
             "parts": [{"n": i + 1, "repo": "wallet", "text": f"part {i + 1}", "state": "pending"} for i in range(n)]}
        with open(os.path.join(self.state, "backlogs", b["id"] + ".json"), "w") as fh:
            json.dump(b, fh)

    def test_pending_parts_expire_after_72_hours(self):
        self.write_backlog("2026-01-01T00:00:00Z")
        self.dispatch()
        b = self.backlog()
        self.assertEqual([p["state"] for p in b["parts"]], ["skipped", "skipped"])
        self.assertEqual(b["state"], "finished")
        self.assertIn("approval window ended", b["parts"][0]["reason"])
        self.assertIsNone(self.prompt())

    def test_cancel_stops_pending_parts(self):
        self.write_backlog("2099-01-01T00:00:00Z")
        r = self.task_py("backlog", "cancel", "B20261127010101-abcdef")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.dispatch()
        b = self.backlog()
        self.assertEqual(b["state"], "cancelled")
        self.assertEqual([p["state"] for p in b["parts"]], ["cancelled", "cancelled"])
        self.assertIsNone(self.prompt())
        self.assertIn("cancelled", self.task_py("backlog", "list").stdout)

    def test_released_approval_reruns_only_if_no_worker_launched(self):
        self.sent()
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000))
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "ledger.jsonl"), "w") as fh:
            for e in ({"owner_ts": self.msg + 1000, "id": "T20261127000000-aaaaaa", "approved_msg": self.msg},
                      {"released": "T20261127000000-aaaaaa"}):
                fh.write(json.dumps(e) + "\n")
        self.queue({"id": "T20261127010101-fedcba", "approved_msg": self.msg, "repo": "wallet"})
        self.dispatch()
        self.assertIn("- status: done", self.outcome("done", "T20261127010101-fedcba"))
        # Now the approval was launched (by the run above): a release line cannot bring it back.
        with open(os.path.join(self.state, "ledger.jsonl"), "a") as fh:
            fh.write(json.dumps({"released": "T20261127010101-fedcba"}) + "\n")
        self.queue({"id": "T20261127010102-fedcba", "approved_msg": self.msg, "repo": "wallet"})
        self.dispatch()
        self.assertIn("already dispatched", self.outcome("rejected", "T20261127010102-fedcba"))

    def test_early_failure_releases_and_resubmit_runs(self):
        self.sent()
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000))
        tid = "T20261127010101-cccccc"
        os.makedirs(os.path.join(os.path.dirname(self.repo), ".wk-worktrees", "wallet", tid), exist_ok=True)
        self.queue({"id": tid, "approved_msg": self.msg, "repo": "wallet"})
        self.dispatch()
        md = self.outcome("done", tid)
        self.assertIn("- status: failed", md)
        self.assertIn("- approval: not used up", md)
        self.assertIsNone(self.prompt())
        r = self.task_py("submit", "--approved-msg", str(self.msg), "--repo", "wallet")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.dispatch()
        [new] = [n[:-3] for n in self.tasks("done") if n.endswith(".md") and n[:-3] != tid]
        self.assertIn("- status: done", self.outcome("done", new))


if __name__ == "__main__":
    import unittest
    unittest.main()
