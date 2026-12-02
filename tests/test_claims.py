"""Harness 1130, B1 (claims, C1 to C3; decisions D7, D8, D9): the shared claims.md parser (scripts/claims.py),
task.py claims, the push guard's CLAIM HOLD (worker/hooks/block-publish.py) and the dispatcher's start hold,
push hold, release and CLAIMS events (worker/claimhold.py, worker/dispatch.py). Every claims file here is a
temp copy; GitHub is faked; nothing touches the live claims.md, the real state or the network."""
import datetime, json, os, pathlib, subprocess, sys, tempfile, time, unittest
from unittest import mock

from common import REPO
from test_worker_merge import Host
from test_worker_settings import hook
from worker_common import WorkerHome

sys.path.insert(0, os.path.join(REPO, "scripts"))
sys.path.insert(0, os.path.join(REPO, "worker"))
import claims  # noqa: E402
import claimhold  # noqa: E402

LINE = ("example-wallet | packages/core/src/modules/connected-agents/hcp/**, **/Hcp*.tsx | dev-session | "
        "#1237 feat/example-wiring | 2026-11-30 | 2026-12-14  # HCP screens, routes, views")
HEADER = "# repo | paths | owner | landing | since | review-by\n"
TODAY = datetime.date(2026, 12, 1)


def claim(text):
    c, why = claims.parse_line(text)
    assert c is not None, why
    return c


class Parser(unittest.TestCase):
    def test_the_plans_example(self):
        c = claim(LINE)
        self.assertEqual(c["repo"], "example-wallet")
        self.assertEqual(c["paths"], ["packages/core/src/modules/connected-agents/hcp/**", "**/Hcp*.tsx"])
        self.assertEqual((c["owner"], c["landing_pr"], c["landing_branch"]), ("dev-session", 1237, "feat/example-wiring"))
        self.assertEqual((c["since"], c["review_by"]), (datetime.date(2026, 11, 30), datetime.date(2026, 12, 14)))
        self.assertEqual(c["comment"], "HCP screens, routes, views")

    def test_comments_and_the_landing_pr_number(self):
        text = HEADER + "\n   # an indented comment\n" + LINE.replace("# HCP", "# a | pipe in a comment, #2") + "\n"
        cs, bad = claims.parse(text)
        self.assertEqual(bad, [])
        self.assertEqual(len(cs), 1)
        self.assertEqual(cs[0]["line"], 4)
        self.assertEqual(cs[0]["landing_pr"], 1237)                # the landing field's #N is not a comment
        for landing, pr, br in (("#9", 9, None), ("feat/x", None, "feat/x"), ("feat/x #9", 9, "feat/x")):
            c = claim(f"wallet | a/** | x | {landing} | 2026-11-01 | 2026-11-02")
            self.assertEqual((c["landing_pr"], c["landing_branch"]), (pr, br))

    def test_key_survives_date_and_comment_edits(self):
        a = claim(LINE)
        b = claim(LINE.replace("2026-12-14", "2026-12-31").replace("# HCP", "# other"))
        self.assertEqual(a["key"], b["key"])
        self.assertNotEqual(a["key"], claim(LINE.replace("**/Hcp*.tsx", "**/Hcp*.ts"))["key"])

    def test_invalid_lines_fail_open_alone(self):
        live = ("example-wallet | packages/core/src/modules/connected-agents/hcp/**, **/Hcp*.tsx, HCP routes | "
                "dev session (the owner) | #1237 feat/example-wiring | 2026-11-30 | 2026-12-14")
        bad = {
            live: "not a path glob",
            "wallet | a/** | x | #1 | 2026-11-30": "5 field(s)",
            "wallet | a/** | Dev | #1 | 2026-11-30 | 2026-12-01": "owner",
            "wallet | a/** | x | #1 b c | 2026-11-30 | 2026-12-01": "landing",
            "wallet | a/** | x | | 2026-11-30 | 2026-12-01": "landing",
            "wallet | /etc/** | x | #1 | 2026-11-30 | 2026-12-01": "absolute",
            "wallet | a/../b | x | #1 | 2026-11-30 | 2026-12-01": "'..'",
            "wallet | a/**, | x | #1 | 2026-11-30 | 2026-12-01": "empty glob",
            "wallet | a/** | x | #1 | 30.11.2026 | 2026-12-01": "since",
            "wallet | a/** | x | #1 | 2026-11-30 | 2026-02-30": "review-by",
            "wallet | a/** | x | #1 | 2026-11-30 | 2026-11-01": "before since",
            "| wallet | a/** | x | #1 | 2026-11-30 | 2026-12-01 |": "repo",
        }
        text = "\n".join(list(bad) + [LINE])
        cs, inv = claims.parse(text)
        self.assertEqual([c["repo"] for c in cs], ["example-wallet"])     # the rest of the file still applies
        self.assertEqual(len(inv), len(bad))
        for (n, raw, why), want in zip(inv, bad.values()):
            self.assertIn(want, why, raw)
        _cs, inv = claims.parse("other | a/** | x | #1 | 2026-11-30 | 2026-12-01", repos={"wallet"})
        self.assertIn("not one of the worker's repos", inv[0][2])

    def test_globs_match_like_full_match(self):
        cases = {"a/**": ["a/x", "a/x/y"], "**/Hcp*.tsx": ["Hcp.tsx", "x/y/HcpA.tsx"], "**": ["x", "a/b/c"],
                 "a/*/b": ["a/q/b"], "a/**/b": ["a/b", "a/q/r/b"], "src/[ab]?.ts": ["src/a1.ts"],
                 "src/[!ab]?.ts": ["src/c1.ts"], "README.md": ["README.md"]}
        paths = ["a", "a/x", "a/x/y", "Hcp.tsx", "x/y/HcpA.tsx", "x/Hcp.ts", "a/q/b", "a/b", "a/q/r/b", "src/a1.ts",
                 "src/c1.ts", "x/README.md", "README.md", "x"]
        for g, want in cases.items():
            for p in paths:
                got = bool(claims.glob_regex(g).fullmatch(p))
                if hasattr(pathlib.PurePosixPath, "full_match"):       # Python 3.13+: the plan's reference
                    self.assertEqual(got, pathlib.PurePosixPath(p).full_match(g), (g, p))
                if p in want:
                    self.assertTrue(got, (g, p))
        self.assertTrue(claims.glob_regex("docs/").fullmatch("docs/a/b.md"))
        self.assertFalse(claims.glob_regex("a/*").fullmatch("a/b/c"))

    def test_matching_exemptions_and_stale(self):
        cs, _ = claims.parse(LINE + "\nexample-wallet | docs/** | worker | worker/T1-x | 2026-11-30 | 2026-12-14\n")
        files = ["packages/core/src/modules/connected-agents/hcp/a.ts", "x/HcpView.tsx", "docs/a.md", "y.ts"]
        hits = claims.matching(cs, "example-wallet", files)
        self.assertEqual([(c["owner"], h) for c, h in hits],
                         [("dev-session", files[:2]), ("worker", ["docs/a.md"])])
        self.assertEqual(claims.matching(cs, "wallet", files), [])
        self.assertEqual([c["owner"] for c, _h in claims.blocking(cs, "example-wallet", files)], ["dev-session"])
        self.assertEqual(claims.blocking(cs, "example-wallet", files, base="feat/example-wiring"), [])
        self.assertEqual(claims.blocking(cs, "example-wallet", files, prs=[1237]), [])
        self.assertEqual(len(claims.blocking(cs, "example-wallet", files, base="main", prs=[7])), 1)
        old = claim(LINE.replace("2026-12-14", "2026-11-30"))
        self.assertTrue(claims.stale(old, TODAY))
        self.assertEqual(len(claims.blocking([old], "example-wallet", files)), 1)   # stale: still enforced

    def test_changes_flag_other_owners(self):
        mine = "wallet | a/** | worker | #1 | 2026-11-30 | 2026-12-01"
        ch = claims.changes(HEADER + LINE + "\n" + mine + "\n", HEADER + mine + "\n")
        self.assertEqual(ch["others"], [LINE])
        self.assertIn("-" + LINE, ch["diff"])
        ch = claims.changes(HEADER + LINE + "\n" + mine + "\n", HEADER + LINE + "\n")
        self.assertEqual((ch["removed"], ch["others"]), ([mine], []))

    def test_open_pr_overlaps(self):
        snap = [{"number": 5, "author": "a", "head": "x", "files": ["f1", "f2"]},
                {"number": 6, "author": "b", "head": "worker/T1-x", "files": ["f1"]},
                {"number": 7, "author": "c", "head": "y", "files": ["f3"]}]
        got = claims.open_pr_overlaps(snap, ["f1", "f3"], skip_prs=[7], skip_heads=["worker/T1-x"])
        self.assertEqual([(p["number"], h) for p, h in got], [(5, ["f1"])])

    def test_load_unreadable(self):
        st = claims.load("/nonexistent/claims.md")
        self.assertTrue(st["error"])
        self.assertEqual(st["claims"], [])


class TaskPyClaims(unittest.TestCase):
    def run_task(self, *args):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "claims.md")
            with open(p, "w") as fh:
                fh.write(HEADER + LINE + "\nwallet | a b | x | #1 | 2026-11-30 | 2026-12-01\n")
            code = ("import sys, types; sys.path.insert(0, sys.argv[1]); "
                    "sys.modules['agentcfg'] = types.SimpleNamespace(**{k: '' for k in ('ACCOUNT', 'AGENT_UUID', "
                    "'MESSAGES', 'SENT', 'TASKS', 'AUDIT')}, ADMINS=[], DIRECT={}, READONLY=False, WORKER={}, "
                    "MENTION_REPLY_HOURS=1); import runpy; sys.argv = sys.argv[2:]; "
                    "runpy.run_path(sys.argv[0], run_name='__main__')")
            return subprocess.run([sys.executable, "-B", "-c", code, os.path.join(REPO, "scripts"),
                                   os.path.join(REPO, "scripts", "task.py"), "claims", "--file", p, *args],
                                  capture_output=True, text=True, timeout=60)

    def test_lists_and_checks(self):
        r = self.run_task()
        self.assertIn("line 2: example-wallet | packages/core/src/modules/connected-agents/hcp/**", r.stdout + r.stderr)
        self.assertIn("INVALID line 3", r.stdout)
        r = self.run_task("--repo", "example-wallet", "--files", "x/HcpView.tsx,y.ts")
        self.assertIn("CLAIMED: x/HcpView.tsx by dev-session", r.stdout)
        self.assertIn("result: CLAIMED", r.stdout)
        self.assertIn("claims checked ", r.stdout)
        r = self.run_task("--repo", "example-wallet", "--files", "x/HcpView.tsx", "--base", "feat/example-wiring")
        self.assertIn("EXEMPT", r.stdout)
        self.assertIn("result: clear", r.stdout)


class Scan(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.d]))
        self.f = os.path.join(self.d, "claims.md")
        self.state = os.path.join(self.d, "state")

    def write(self, text):
        with open(self.f, "w") as fh:
            fh.write(text)

    def kinds(self, today=TODAY):
        _st, ev = claimhold.scan(self.f, self.state, today=today)
        return ev

    def test_events_once_each(self):
        self.write(HEADER + LINE + "\n")
        self.assertEqual(self.kinds(), [])                            # first read: no CLAIMS CHANGED
        self.write(HEADER + LINE + "\nwallet | a b | x | #1 | 2026-11-30 | 2026-12-01\n")
        ev = self.kinds()
        self.assertEqual([k for k, _t in ev], ["claims-invalid", "claims-changed"])
        self.assertIn("CLAIMS INVALID: 1 line(s)", ev[0][1])
        self.assertIn("protect nothing until fixed", ev[0][1])
        self.assertEqual(self.kinds(), [])                            # the same problem is not repeated
        self.write(HEADER)
        ev = self.kinds()
        self.assertEqual([k for k, _t in ev], ["claims-changed"])
        self.assertIn("not owned by worker were removed", ev[0][1])  # D8
        self.assertIn("-" + LINE, ev[0][1])

    def test_unreadable_once_then_cleared(self):
        ev = self.kinds()
        self.assertEqual([k for k, _t in ev], ["claims-invalid"])
        self.assertIn("could not be read", ev[0][1])
        self.assertEqual(self.kinds(), [])
        self.write(HEADER)
        self.assertIn("can be read again", self.kinds()[0][1])

    def test_stale_once_a_day(self):
        self.write(HEADER + LINE.replace("2026-12-14", "2026-11-30") + "\n")
        ev = self.kinds()
        self.assertEqual([k for k, _t in ev], ["claim-stale"])
        self.assertIn("still enforced", ev[0][1])
        self.assertEqual(self.kinds(), [])
        self.assertEqual([k for k, _t in self.kinds(TODAY + datetime.timedelta(days=1))], ["claim-stale"])


class Rules(unittest.TestCase):
    def rec(self, **kw):
        c = claim(LINE)
        m = {"repo": "example-wallet", "claims": [{"key": c["key"], "owner": c["owner"], "landing": c["landing"],
                                                   "landing_pr": 1237, "files": ["x/Hcp.tsx"]}]}
        m.update(kw)
        return claimhold.new_hold("T20261130010101-abcdef", "push", m)

    def test_release_reasons(self):
        rec = self.rec()
        st = {"claims": [claim(LINE)], "error": None}
        self.assertIsNone(claimhold.release_reason(rec, st, lambda r, n: "OPEN"))
        self.assertIn("landing PR #1237 merged", claimhold.release_reason(rec, st, lambda r, n: "MERGED"))
        self.assertIn("was removed", claimhold.release_reason(rec, {"claims": [], "error": None}, lambda r, n: ""))
        self.assertIsNone(claimhold.release_reason(rec, {"claims": [], "error": "gone"}, lambda r, n: ""))
        self.assertIsNone(claimhold.release_reason(rec, None, lambda r, n: ""))
        c3 = self.rec(claims=[], prs=[{"number": 5, "files": ["f"]}])
        self.assertIsNone(claimhold.release_reason(c3, None, lambda r, n: "OPEN"))
        self.assertIn("PR #5 is closed", claimhold.release_reason(c3, None, lambda r, n: "CLOSED"))

    def test_texts(self):
        t = claimhold.hold_text(self.rec(), "task T20261130010101-abcdef")
        self.assertTrue(t.startswith("CLAIM HOLD T20261130010101-abcdef: "))
        self.assertIn("claimed by dev-session", t)
        self.assertIn("task.py claims release T20261130010101-abcdef --approved-msg", t)
        self.assertIn("task.py cancel T20261130010101-abcdef", t)
        self.assertTrue(claimhold.approved_release("Relay: " + t, "T20261130010101-abcdef"))
        self.assertFalse(claimhold.approved_release(t, "T20261130010101-abcde"))
        self.assertFalse(claimhold.approved_release("CLAIM HOLD B20261130010101-abcdef:12", "B20261130010101-abcdef:1"))

    def test_stale_order(self):
        now = time.time()
        self.assertTrue(claimhold.stale_order((now - 13 * 3600) * 1000, 12, now))
        self.assertFalse(claimhold.stale_order((now - 11 * 3600) * 1000, 12, now))
        self.assertFalse(claimhold.stale_order((now - 13 * 3600) * 1000, 0, now))
        self.assertFalse(claimhold.stale_order(None, 12, now))


class PushGuard(WorkerHome):
    """The push guard on a real git worktree (origin a local bare repo)."""
    def setUp(self):
        super().setUp()
        self.origin = os.path.join(os.path.dirname(self.work_dir), "origin.git")
        self.git("init", "-q", "--bare", "-b", "main", self.origin)
        self.git("-C", self.repo, "remote", "add", "origin", self.origin)
        self.git("-C", self.repo, "push", "-q", "origin", "main")
        self.wt = os.path.join(self.work_dir, ".wk-worktrees", "wallet", "T1")
        self.git("-C", self.repo, "worktree", "add", "-q", "-b", "worker/T1-x", self.wt)
        self.gh = os.path.join(self.bindir, "gh")
        self.gh_responses(("pr list --head worker/T1-x --state open", "0", 0))
        base = os.path.dirname(self.work_dir)
        self.cf = os.path.join(base, "claims.md")
        self.marker = os.path.join(base, "T1.claim-hold.json")
        self.write_claims("wallet | src/hcp/**, **/Hcp*.tsx | dev-session | #1237 feat/hcp | 2026-11-30 | 2026-12-14\n")

    def write_claims(self, text):
        with open(self.cf, "w") as fh:
            fh.write(HEADER + text)

    def commit(self, name, msg="x"):
        p = os.path.join(self.wt, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a") as fh:
            fh.write(msg + "\n")
        self.git("-C", self.wt, "add", name)
        self.git("-C", self.wt, "commit", "-q", "-s", "-m", msg)

    def push(self, **env):
        e = {"SW_CLAIMS_FILE": self.cf, "SW_CLAIM_REPO": "wallet", "SW_CLAIM_MARKER": self.marker,
             "SW_CLAIM_BASE_BRANCH": "main", "SW_CLAIM_PRS": "", "SW_CLAIM_OPEN_PRS": "", "SW_CLAIM_RELEASED": ""}
        e.update(env)
        with mock.patch.dict(os.environ, e):
            return hook("git push", cwd=self.wt, allow_push=True, branch="worker/T1-x", remote="origin", gh=self.gh,
                        repo="acme/wallet")

    def test_claimed_file_is_held_with_a_marker(self):
        self.commit("src/hcp/a.ts")
        why = self.push() or ""
        self.assertIn("CLAIM HOLD", why)
        self.assertIn("src/hcp/a.ts claimed by dev-session", why)
        with open(self.marker) as fh:
            m = json.load(fh)
        self.assertEqual(m["repo"], "wallet")
        self.assertEqual(m["claims"][0]["files"], ["src/hcp/a.ts"])
        self.assertEqual(m["claims"][0]["landing_pr"], 1237)

    def test_pushes_that_go_through(self):
        self.commit("other/a.ts")
        self.assertIsNone(self.push())                                  # no claimed file
        self.commit("ui/HcpView.tsx")
        self.assertIn("CLAIM HOLD", self.push() or "")
        os.unlink(self.marker)
        for env in ({"SW_CLAIM_RELEASED": "1"}, {"SW_CLAIM_BASE_BRANCH": "feat/hcp"}, {"SW_CLAIM_PRS": "1237"},
                    {"SW_CLAIMS_FILE": ""}, {"SW_CLAIMS_FILE": self.cf + ".missing"}):
            with self.subTest(env=env):
                self.assertIsNone(self.push(**env))
        self.write_claims("wallet | ui/** | worker | worker/T2-y | 2026-11-30 | 2026-12-14\n")
        self.assertIsNone(self.push())                                  # The agent's own claim
        self.write_claims("wallet | ui/** HCP views | dev-session | #1237 | 2026-11-30 | 2026-12-14\n")
        self.assertIsNone(self.push())                                  # an invalid line fails open (D7)
        self.assertFalse(os.path.exists(self.marker))

    def test_landed_claim_and_base_merges_do_not_hold(self):
        self.write_claims("wallet | README.md, ui/** | dev-session | #1237 | 2026-11-30 | 2026-12-14\n")
        self.commit("ui/x.ts")
        self.gh_responses(("pr list --head worker/T1-x --state open", "0", 0), ("pr view 1237", "MERGED", 0))
        self.assertIsNone(self.push())                                  # its landing PR merged
        self.gh_responses(("pr list --head worker/T1-x --state open", "0", 0), ("pr view 1237", "OPEN", 0))
        self.assertIn("CLAIM HOLD", self.push() or "")
        self.git("-C", self.wt, "reset", "-q", "--hard", "origin/main")
        with open(os.path.join(self.repo, "README.md"), "a") as fh:  # the base changes a claimed file
            fh.write("more\n")
        self.git("-C", self.repo, "commit", "-q", "-s", "-am", "base")
        self.git("-C", self.repo, "push", "-q", "origin", "main")
        self.git("-C", self.wt, "fetch", "-q", "origin")
        self.commit("other.ts")
        self.git("-C", self.wt, "merge", "-q", "--no-ff", "-s", "ort", "--signoff", "-m", "Merge main", "origin/main")
        self.assertIsNone(self.push())                                  # the merge brings it in; not our change

    def test_c3_open_pr_overlap(self):
        self.write_claims("")
        snap = os.path.join(os.path.dirname(self.work_dir), "open-prs.json")
        with open(snap, "w") as fh:
            json.dump({"prs": [{"number": 40, "author": "someone", "head": "feature/z", "files": ["lib/a.ts"]},
                               {"number": 41, "author": "workeracct", "head": "worker/T1-x", "files": ["lib/a.ts"]}]}, fh)
        self.commit("lib/a.ts")
        why = self.push(SW_CLAIM_OPEN_PRS=snap) or ""
        self.assertIn("already changed by open PR #40 (someone)", why)
        self.assertNotIn("#41", why)
        with open(self.marker) as fh:
            self.assertEqual(json.load(fh)["prs"][0]["number"], 40)
        self.assertIsNone(self.push(SW_CLAIM_OPEN_PRS=snap, SW_CLAIM_PRS="40"))
        self.assertIsNone(self.push())                                  # no snapshot: a fresh order


class OncePass(WorkerHome):
    """dispatch.py --once with worker.claims_file set: the pass reads it and reports an invalid line."""
    def test_once_pass_reports_invalid_lines(self):
        cf = os.path.join(os.path.dirname(self.work_dir), "claims.md")
        with open(cf, "w") as fh:
            fh.write(HEADER + "wallet | src/** HCP routes | dev session | #1 | 2026-11-30 | 2026-12-14\n")
        self.set_worker(claims_file=cf)
        self.render()
        self.dispatch()
        d = os.path.join(self.data, "tasks", "events")
        texts = []
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            with open(os.path.join(d, n)) as fh:
                texts.append(json.load(fh)["text"])
        self.assertEqual(len([t for t in texts if t.startswith("CLAIMS INVALID: 1 line(s)")]), 1, texts)


TID = "T20261130010101-abcdef"


class Dispatcher(Host):
    """The dispatcher's side in process: start hold, push hold, release on 👍 / removal / landing merge."""
    def setUp(self):
        super().setUp()
        d = self.d
        self.cf = os.path.join(os.path.dirname(self.work_dir), "claims.md")
        with open(self.cf, "w") as fh:
            fh.write(HEADER + "wallet | src/hcp/** | dev-session | #1237 feat/hcp | 2026-11-30 | 2099-12-14\n")
        self.w.update(claims_file=self.cf, stale_part_hours=12.0)
        self.pr_state = {1237: "OPEN"}
        self.pr_files = {7: ["src/hcp/a.ts"], 8: ["docs/x.md"]}

        def gh_run(token, *args, timeout=60, repo=None):
            if args[:2] == ("pr", "view") and "state" in args:
                return 0, json.dumps({"state": self.pr_state.get(int(args[2]), "OPEN")})
            if args[:2] == ("pr", "list"):
                return 0, json.dumps([{"number": 40, "author": {"login": "someone"}, "headRefName": "feature/z",
                                       "files": [{"path": "lib/a.ts"}]}])
            return 1, ""
        d.gh_run = gh_run
        d.own_pr_files = lambda token, up, pr: self.pr_files.get(pr, [])
        d._CLAIM_PR.clear()
        d._OPEN_PRS.clear()
        d._CLAIM_FILES.clear()

    def event_texts(self, kind):
        return list(self.events(kind))

    def test_start_hold_on_a_pr_continuation(self):
        d = self.d
        d.claims_tick({}, self.w)
        task = {"id": TID, "repo": "wallet", "pr": 7}
        self.assertTrue(d.claim_start_hold(task, self.repo, self.w, TID, int(time.time() * 1000), f"task {TID}"))
        self.assertTrue(d.claim_start_hold(task, self.repo, self.w, TID, int(time.time() * 1000), f"task {TID}"))
        texts = self.event_texts("claim-hold")
        self.assertEqual(len(texts), 1)                                 # announced once
        self.assertIn(f"CLAIM HOLD {TID}: task {TID} on wallet is held before it starts", texts[0])
        self.assertFalse(d.claim_start_hold(dict(task, pr=8), self.repo, self.w, TID, 1, "x"))   # other files
        self.assertFalse(d.claim_start_hold(dict(task, base="feat/hcp"), self.repo, self.w, TID, 1, "x"))
        self.assertFalse(d.claim_start_hold({"id": TID, "repo": "wallet"}, self.repo, self.w, TID, 1, "x"))
        self.assertFalse(d.claim_start_hold(dict(task, review_pass=True), self.repo, self.w, TID, 1, "x"))
        self.pr_state[1237] = "MERGED"
        d._CLAIM_PR.clear()
        self.assertFalse(d.claim_start_hold(task, self.repo, self.w, TID, 1, "x"))   # landed

    def test_c3_at_start_only_for_old_orders(self):
        d = self.d
        d.claims_tick({}, self.w)
        self.pr_files[9] = ["lib/a.ts"]
        d._CLAIM_FILES.clear()
        task = {"id": TID, "repo": "wallet", "pr": 9}
        now = time.time()
        self.assertFalse(d.claim_start_hold(task, self.repo, self.w, TID, int((now - 11 * 3600) * 1000), "x"))
        self.assertTrue(d.claim_start_hold(task, self.repo, self.w, TID, int((now - 13 * 3600) * 1000), "x"))
        self.assertIn("also changed by open PR #40 (someone)", self.event_texts("claim-hold")[-1])

    def held_run(self, backlog=None):
        """A run whose push the guard refused: its marker, then the dispatcher's finish."""
        d = self.d
        os.makedirs(os.path.join(d.STATE_DIR, "runs"), exist_ok=True)
        with open(claimhold.marker_path(d.STATE_DIR, TID), "w") as fh:
            json.dump({"repo": "wallet", "branch": "worker/T1-x", "claims": [
                {"key": claim("wallet | src/hcp/** | dev-session | #1237 feat/hcp | 2026-11-30 | 2099-12-14")["key"],
                 "owner": "dev-session", "landing": "#1237 feat/hcp", "landing_pr": 1237, "files": ["src/hcp/a.ts"]}],
                "prs": []}, fh)
        wt = os.path.join(self.work_dir, ".wk-worktrees", "wallet", TID)
        os.makedirs(wt)
        job = {"tid": TID, "task": {"id": TID, "repo": "wallet", "approved_msg": 5}, "text": "Work order: x",
               "approval": {"approval_ts": 4}, "auth_ts": 4, "msg_ts": 5}
        if backlog:
            job.update(backlog=backlog, backlog_ctx={"n": 2})
        sec = d.claim_after_run(job, "done", "worker/T1-x", wt, "origin/main", "a" * 40)
        return job, sec, wt

    def queued(self):
        q = self.d.RETRY_QUEUE
        out = []
        for n in sorted(os.listdir(q)) if os.path.isdir(q) else []:
            with open(os.path.join(q, n)) as fh:
                out.append(json.load(fh))
        return out

    def test_push_hold_then_release_on_claim_removal(self):
        d = self.d
        _job, sec, wt = self.held_run()
        self.assertEqual(sec[0], "Claim hold")
        self.assertIn(f"CLAIM HOLD {TID}", sec[1])
        self.assertIn("approval and its worktree are kept", sec[1])
        self.assertFalse(os.path.exists(claimhold.marker_path(d.STATE_DIR, TID)))
        self.assertIn(TID, claimhold.load_holds(d.STATE_DIR))
        d.claims_tick({}, self.w)
        self.assertEqual(self.queued(), [])                             # still claimed: still held
        with open(self.cf, "w") as fh:
            fh.write(HEADER)
        d.claims_tick({}, self.w)
        q = self.queued()
        self.assertEqual(len(q), 1)
        self.assertEqual((q[0]["kind"], q[0]["of"], q[0]["claims_released"]), (claimhold.KIND, TID, False))
        self.assertEqual(q[0]["resume"]["worktree"], wt)
        self.assertIn("which a claim held", q[0]["job"]["task"]["note"])
        self.assertEqual(claimhold.load_holds(d.STATE_DIR), {})
        self.assertIn("was removed", self.event_texts("claim-released")[0])
        self.assertTrue(self.event_texts("claims-changed"))

    def test_release_on_landing_pr_merge(self):
        d = self.d
        self.held_run()
        self.pr_state[1237] = "MERGED"
        d.claims_tick({}, self.w)
        self.assertEqual(len(self.queued()), 1)
        self.assertIn("landing PR #1237 merged", self.event_texts("claim-released")[0])

    def release_request(self, hid, ts=77):
        d = os.path.join(self.data, "tasks", "claims-release")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "R20261130010101-abcdef.json"), "w") as fh:
            json.dump({"hold": hid, "approved_msg": ts}, fh)

    def answer(self):
        with open(os.path.join(self.data, "tasks", "claims-release-results", "R20261130010101-abcdef.txt")) as fh:
            return fh.read()

    def test_release_on_thumbs_up(self):
        d = self.d
        _job, sec, _wt = self.held_run()
        texts = {77: "Relaying: " + sec[1], 78: "Work order: something else"}
        d.approved_message = lambda ts, cfg, w: {"text": texts[ts], "approval_ts": 1000 + ts}
        self.release_request(TID, 78)
        d.claims_tick({}, self.w)
        self.assertIn("not the CLAIM HOLD notice", self.answer())
        self.assertEqual(self.queued(), [])
        self.release_request(TID, 77)
        d.claims_tick({}, self.w)
        self.assertEqual(self.answer(), f"{TID}: released\n")
        q = self.queued()
        self.assertEqual(len(q), 1)
        self.assertTrue(q[0]["claims_released"])                       # the next run skips the checks
        self.assertTrue(d.ledger_has(1077))                             # the 👍 is used up
        self.release_request(TID, 77)
        d.claims_tick({}, self.w)
        self.assertIn("not held by a claim now", self.answer())

    def test_backlog_part_hold_and_release(self):
        d = self.d
        bid = "B20261130010101-abcdef"
        job, sec, wt = self.held_run(backlog=(bid, 1))
        self.assertTrue(sec[1].startswith(f"CLAIM HOLD {bid}:2: backlog {bid} part 2"))
        self.assertEqual(job["claim_hold"], f"{bid}:2")
        rec = {"id": bid, "state": "active", "kind": "backlog", "parts": [
            {"n": 1, "state": "done", "repo": "wallet"}, {"n": 2, "state": "running", "repo": "wallet", "task": TID}]}
        d.save_backlog(rec)
        d.backlog_part_finished(job, "done", "worker/T1-x", False)
        p = d.load_backlogs()[bid]["parts"][1]
        self.assertEqual((p["state"], p["claim_hold"], p["branch"]), ("pending", f"{bid}:2", "worker/T1-x"))
        self.pr_state[1237] = "MERGED"
        d.claims_tick({}, self.w)
        p = d.load_backlogs()[bid]["parts"][1]
        self.assertNotIn("claim_hold", p)
        self.assertEqual(p["resume"]["worktree"], wt)

    def test_cancel_ends_a_hold(self):
        d = self.d
        self.held_run()
        line = d.cancel_one(TID, "no", {})
        self.assertIn("held by a claim: cancelled, it will not resume", line)
        self.assertEqual(claimhold.load_holds(d.STATE_DIR), {})

    def test_unreadable_file_fails_open_with_an_event(self):
        d = self.d
        os.unlink(self.cf)
        d.claims_tick({}, self.w)
        self.assertIn("could not be read", self.event_texts("claims-invalid")[0])
        self.assertFalse(d.claim_start_hold({"id": TID, "repo": "wallet", "pr": 7}, self.repo, self.w, TID, 1, "x"))

    def test_hook_env(self):
        d = self.d
        td = tempfile.mkdtemp()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", td]))
        job = {"auth_ts": int((time.time() - 13 * 3600) * 1000), "path": self.repo}
        env = d.claim_env(TID, {"id": TID, "repo": "wallet", "pr": 7, "base": "feat/x"}, self.w, td, job)
        self.assertEqual((env["SW_CLAIMS_FILE"], env["SW_CLAIM_REPO"], env["SW_CLAIM_PRS"], env["SW_CLAIM_RELEASED"],
                          env["SW_CLAIM_BASE_BRANCH"]), (self.cf, "wallet", "7", "", "feat/x"))
        with open(env["SW_CLAIM_OPEN_PRS"]) as fh:
            self.assertEqual(json.load(fh)["prs"][0]["number"], 40)
        env = d.claim_env(TID, {"id": TID, "repo": "wallet"}, self.w, td, dict(job, auth_ts=int(time.time() * 1000),
                                                                             claims_released=True))
        self.assertNotIn("SW_CLAIM_OPEN_PRS", env)
        self.assertEqual(env["SW_CLAIM_RELEASED"], "1")
        self.assertEqual(d.claim_env(TID, {"id": TID, "repo": "wallet", "pr": 7, "review_pass": True}, self.w, td, job), {})


if __name__ == "__main__":
    unittest.main()
