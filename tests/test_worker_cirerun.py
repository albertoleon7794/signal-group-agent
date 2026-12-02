"""CI re-runs, batch "CI rerun" (2026-11-30; the owner's approval supersedes D15): the upkeep poll's flake
retry, task.py submit --rerun-failed and its guards, the PR status head line, the health stall label and
the new worker settings. GitHub is faked in process; nothing reaches the network."""
import json, os, subprocess, sys, time, unittest

from worker_common import REPO, WorkerHome
import test_worker_upkeep as twu
from test_worker_housekeeping import load_dispatch
import test_worker_health_cli as thc

sys.path.insert(0, os.path.join(REPO, "worker"))
sys.path.insert(0, os.path.join(REPO, "scripts"))
import cirerun  # noqa: E402
import housekeep  # noqa: E402
import merging  # noqa: E402
import prwork  # noqa: E402
import workercfg  # noqa: E402

HEAD, OLDHEAD = twu.HEAD, twu.OLDHEAD
RUN = 111


def run(rid=RUN, conclusion="failure", status="completed", attempt=1, head=HEAD, wf="ci", event="pull_request",
        created="2026-11-30T10:00:00Z", branch="worker/x"):
    return {"databaseId": rid, "status": status, "conclusion": conclusion, "headSha": head, "headBranch": branch,
            "workflowName": wf, "event": event, "attempt": attempt, "createdAt": created, "url": f"u{rid}"}


JOBS = {"jobs": [{"id": 9001, "conclusion": "failure", "steps": [
    {"name": "checkout", "conclusion": "success", "started_at": "2026-11-30T10:00:00Z",
     "completed_at": "2026-11-30T10:00:05Z"},
    {"name": "install", "conclusion": "failure", "started_at": "2026-11-30T10:00:06Z",
     "completed_at": "2026-11-30T10:00:20Z"}]},
    {"id": 9002, "conclusion": "success", "steps": []}]}


def joblog(failed_line):
    return ("2026-11-30T10:00:01.1234567Z checkout ok\n"
            f"2026-11-30T10:00:10.5034567Z {failed_line}\n"
            "2026-11-30T10:00:25.0000000Z Post job cleanup.\n").encode()


# ------------------------------------------------------------------------------ pure helpers

class Patterns(unittest.TestCase):
    def test_defaults_agree(self):
        self.assertEqual(cirerun.DEFAULT_PATTERNS, workercfg.FLAKE_PATTERNS)
        self.assertEqual(workercfg.FLAKE_PATTERNS,
                         ["jwt:expired", "Failed to download", "ETIMEDOUT", "ECONNRESET", "503"])

    def test_matches_literally_and_in_any_case(self):
        P = cirerun.DEFAULT_PATTERNS
        for line, want in (("Error: jwt:expired while fetching OIDC token", "jwt:expired"),
                           ("failed to download https://x/y.tgz", "Failed to download"),
                           ("connect ETIMEDOUT 1.2.3.4:443", "ETIMEDOUT"),
                           ("read ECONNRESET", "ECONNRESET"),
                           ("HTTP 503 Service Unavailable", "503"),
                           ("2026-11-30T10:00:10.5034567Z got 503 from the registry", "503")):
            with self.subTest(line=line):
                self.assertEqual(cirerun.flake_match(line, P), want)

    def test_never_inside_a_longer_word_or_number_or_the_timestamp(self):
        P = cirerun.DEFAULT_PATTERNS
        for line in ("2026-11-30T10:05:03.5034567Z assertion failed: expected 1 got 2",
                     "port 15030 refused", "id 5031", "XETIMEDOUTX", "test 'x' failed"):
            with self.subTest(line=line):
                self.assertIsNone(cirerun.flake_match(line, P))
        self.assertIsNone(cirerun.flake_match("ECONNRESET", []))
        self.assertIsNone(cirerun.flake_match("a.*b", ["a.*c"]))          # literal, never a regex

    def test_step_window_and_newest_runs(self):
        text = joblog("ECONNRESET").decode()
        step = JOBS["jobs"][0]["steps"][1]
        self.assertEqual(cirerun.step_text(text, step).splitlines(), [text.splitlines()[1]])
        self.assertEqual(cirerun.step_text(text, {}), text)
        self.assertEqual(cirerun.step_text("no stamps", step), "no stamps")
        runs = [run(1, created="2026-11-30T09:00:00Z"), run(2, created="2026-11-30T10:00:00Z"),
                run(3, wf="lint"), run(4, event="push")]
        self.assertEqual(sorted(r["databaseId"] for r in cirerun.newest_runs(runs)), [2, 3, 4])

    def test_stream_tail_is_bounded(self):
        prog = "import sys\nfor i in range(200000): sys.stdout.write('line %d\\n' % i)\n"
        code, tail = cirerun.stream_tail([sys.executable, "-c", prog], dict(os.environ), keep=100)
        self.assertEqual(code, 0)
        self.assertLessEqual(len(tail), 100)
        self.assertTrue(tail.endswith(b"line 199999\n"))
        code, tail = cirerun.stream_tail([sys.executable, "-c", prog], dict(os.environ), keep=100, read_max=50_000)
        self.assertEqual(code, -1)                                         # stopped past read_max
        code, _tail = cirerun.stream_tail([sys.executable, "-c", "import time; time.sleep(30)"], dict(os.environ),
                                          timeout=0.5)
        self.assertEqual(code, -1)                                         # stopped past the timeout


class Settings(unittest.TestCase):
    def parse(self, **worker):
        return workercfg.parse({"worker": dict({"level": "upkeep", "repos": {}}, **worker)}, work_dir="/nonexistent")

    def test_defaults(self):
        w, probs = self.parse()
        self.assertEqual((w["ci_flake_patterns"], w["rerun_repos"]), (workercfg.FLAKE_PATTERNS, []))
        self.assertFalse([p for p in probs if "ci_flake" in p or "rerun_repos" in p])

    def test_valid_values(self):
        w, probs = self.parse(ci_flake_patterns=[], rerun_repos=["example-wallet", "example-wallet"])
        self.assertEqual((w["ci_flake_patterns"], w["rerun_repos"]), ([], ["example-wallet"]))
        w, _ = self.parse(ci_flake_patterns=["ECONNRESET", "socket hang up"])
        self.assertEqual(w["ci_flake_patterns"], ["ECONNRESET", "socket hang up"])

    def test_invalid_values_are_dropped_and_reported(self):
        for bad in ("ECONNRESET", ["x"], ["a" * 101], ["two\nlines"], [" padded"], ["dup", "DUP"], [1],
                    ["p%d" % i for i in range(21)]):
            with self.subTest(bad=bad):
                w, probs = self.parse(ci_flake_patterns=bad)
                self.assertEqual(w["ci_flake_patterns"], workercfg.FLAKE_PATTERNS)
                self.assertTrue(any(p.startswith("worker.ci_flake_patterns:") for p in probs), probs)
        for bad in ("example-wallet", ["../x"], [3]):
            with self.subTest(bad=bad):
                w, probs = self.parse(rerun_repos=bad)
                self.assertEqual(w["rerun_repos"], [])
                self.assertTrue(any(p.startswith("worker.rerun_repos:") for p in probs), probs)

    def test_status_head_line(self):
        t = prwork.status_text({"state": "OPEN", "headRefName": "worker/x", "baseRefName": "main", "headRefOid": HEAD},
                               [], "o/wallet", 7)
        self.assertIn(f"head: {HEAD} (short {HEAD[:12]})", t)
        self.assertIn("head: unknown", prwork.status_text({}, [], "o/wallet", 7))


# ------------------------------------------------------------------------------ cancelled runs (A-rerun-12)

def cr(rid, conclusion="", status="COMPLETED", wf="ci", name="build", started="2026-11-30T10:00:00Z",
       completed="2026-11-30T10:05:00Z"):
    c = {"__typename": "CheckRun", "workflowName": wf, "name": name, "status": status, "conclusion": conclusion,
         "startedAt": started, "completedAt": completed if status == "COMPLETED" else None,
         "detailsUrl": f"https://github.com/o/wallet/actions/runs/{rid}/job/{rid}1" if rid else ""}
    return c


class CancelledChecks(unittest.TestCase):
    def test_a_cancel_superseded_by_a_newer_run_is_pending(self):
        old = cr(100, "CANCELLED", started="2026-11-30T10:00:00Z", completed="2026-11-30T10:03:00Z")
        new = cr(101, status="IN_PROGRESS", started="2026-11-30T10:02:00Z")
        state, lines = merging.checks_state([old, new])
        self.assertEqual(state, "pending")
        self.assertIn("build: cancelled (superseded by a newer run)", lines)
        state, _ = merging.checks_state([old, cr(101, "SUCCESS", started="2026-11-30T10:02:00Z",
                                                 completed="2026-11-30T10:09:00Z")])
        self.assertEqual(state, "green")                                   # the newer run passed
        state, _ = merging.checks_state([old, cr(101, "FAILURE", started="2026-11-30T10:02:00Z",
                                                 completed="2026-11-30T10:09:00Z")])
        self.assertEqual(state, "failed")                                  # the newer run's own failure counts
        queued = cr(None, status="QUEUED", started="")                    # no link, not started: newer
        self.assertEqual(merging.checks_state([dict(old, detailsUrl=""), queued])[0], "pending")
        other_job = cr(101, status="IN_PROGRESS", name="lint", started="2026-11-30T10:02:00Z")
        self.assertEqual(merging.checks_state([old, other_job])[0], "pending")   # same workflow, another job

    def test_a_cancel_with_no_newer_run_still_fails(self):
        old = cr(100, "CANCELLED")
        for others in ([], [cr(99, "SUCCESS", name="lint")], [cr(200, status="IN_PROGRESS", wf="other")],
                       [cr(100, status="IN_PROGRESS", name="lint")]):        # same run, not newer
            with self.subTest(others=others):
                self.assertEqual(merging.checks_state([old] + others)[0], "failed")
        self.assertEqual(merging.checks_state([cr(100, "TIMED_OUT"), cr(101, status="IN_PROGRESS")])[0], "failed")
        self.assertFalse(merging.superseded_cancel({"context": "x", "state": "ERROR"}, []))


# ------------------------------------------------------------------------------ the poll's flake retry

class FlakePoll(twu.Poll):
    def setUp(self):
        super().setUp()
        self.logs = {}
        self.tail_calls = []

        def gh_tail(token, *args):
            self.tail_calls.append(list(args))
            jid = args[1].split("/")[-2]
            return (0, self.logs[jid]) if jid in self.logs else (1, b"")
        self.d.gh_tail = gh_tail
        self.answers["api repos/o/wallet/actions/runs/111/jobs"] = (0, JOBS)
        self.answers["run rerun 111"] = (0, "")

    def runs(self, *rs, head=HEAD):
        self.answers[f"run list --repo o/wallet --commit {head}"] = (0, list(rs))

    def reruns(self):
        return self.gh("run", "rerun")

    def actions(self):
        p = os.path.join(self.state, "actions.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(l) for l in fh if l.strip()]

    def test_flake_is_rerun_once_and_a_second_failure_is_reported(self):
        self.grant()
        self.logs["9001"] = joblog("npm ERR! network read ECONNRESET")
        self.runs(run())
        self.poll(self.pr())
        self.assertEqual(self.reruns(), [["run", "rerun", "111", "--failed", "--repo", "o/wallet"]])
        self.assertEqual(self.events("ci-flake"), [])                      # a retry is a digest line, not an event
        [a] = self.actions()
        self.assertTrue(a["what"].startswith("CI FLAKE RERUN:"), a)
        self.assertEqual(housekeep.RerunBook(self.d.CI_RERUNS).count("o/wallet", HEAD), 1)
        self.poll(self.pr())                                               # GitHub still shows attempt 1 failed
        self.poll(self.pr())
        self.assertEqual(len(self.reruns()), 1)
        self.assertEqual(len(self.tail_calls), 1)                          # the log was read once
        self.runs(run(status="in_progress", conclusion="", attempt=2))
        self.poll(self.pr())
        self.runs(run(attempt=2))                                          # the re-run failed too
        self.poll(self.pr())
        self.poll(self.pr())
        self.assertEqual(len(self.reruns()), 1)                            # never retried twice
        [e] = self.events("ci-flake")
        self.assertIn("CI FLAKE PERSISTS: wallet PR #7", e["text"])
        self.assertIn("ci run 111 failed again", e["text"])
        self.assertIn("'ECONNRESET'", e["text"])
        self.assertTrue(self.actions()[-1]["what"].startswith("CI FLAKE PERSISTS:"))

    def test_a_recovered_retry_is_quiet(self):
        self.grant()
        self.logs["9001"] = joblog("Error: jwt:expired")
        self.runs(run())
        self.poll(self.pr())
        self.runs(run(attempt=2, conclusion="success"))
        self.poll(self.pr())
        self.assertEqual((len(self.reruns()), self.events("ci-flake")), (1, []))
        self.assertTrue(twu_logged(self, "ci-flake-recovered"))

    def test_a_real_failure_is_never_rerun_and_its_log_read_once(self):
        self.grant()
        self.logs["9001"] = joblog("AssertionError: expected 2 got 3")
        self.runs(run())
        for _ in range(3):
            self.poll(self.pr())
        self.assertEqual((self.reruns(), self.events("ci-flake")), ([], []))
        self.assertEqual(len(self.tail_calls), 1)

    def test_the_match_is_on_the_failed_step_only(self):
        self.grant()
        log = (b"2026-11-30T10:00:01.0000000Z retrying after ECONNRESET\n"          # the checkout step: ignored
               b"2026-11-30T10:00:10.0000000Z AssertionError\n")
        self.logs["9001"] = log
        self.runs(run())
        self.poll(self.pr())
        self.assertEqual(self.reruns(), [])

    def test_the_shared_per_head_cap(self):
        self.grant()
        book = housekeep.RerunBook(self.d.CI_RERUNS)
        book.take("o/wallet", HEAD, 2)
        book.take("o/wallet", HEAD, 2)                                     # two post-push re-runs at this head
        self.logs["9001"] = joblog("Failed to download action 'actions/cache'")
        self.runs(run())
        self.poll(self.pr())
        self.assertEqual(self.reruns(), [])
        [e] = self.events("ci-flake")
        self.assertIn("CI FLAKE PERSISTS", e["text"])
        self.assertIn("already re-run 2 time(s)", e["text"])
        self.poll(self.pr())
        self.assertEqual(len(self.events("ci-flake")), 1)                  # reported once

    def test_cap_setting_and_patterns_off(self):
        self.logs["9001"] = joblog("ECONNRESET")
        self.runs(run())
        for extra in ({"ci_rerun_max": 0}, {"ci_flake_patterns": []}):
            with self.subTest(extra=extra):
                self.grant()
                self.wextra = extra
                self.poll(self.pr())
                self.assertEqual((self.gh("run", "list"), self.reruns()), ([], []))
        self.wextra = {"ci_rerun_max": 1}
        self.poll(self.pr())
        self.assertEqual(len(self.reruns()), 1)

    def test_only_the_current_head_and_completed_failures(self):
        self.grant()
        self.logs["9001"] = joblog("ETIMEDOUT")
        self.runs(run(head=OLDHEAD), run(2, status="in_progress", conclusion="", wf="b"),
                  run(3, conclusion="success", wf="c"), run(4, conclusion="cancelled", wf="d"))
        self.poll(self.pr())
        self.assertEqual((self.reruns(), self.tail_calls), ([], []))

    def test_a_superseded_cancelled_run_is_never_rerun(self):
        self.grant()
        self.logs["9001"] = joblog("ETIMEDOUT")
        self.answers["api repos/o/wallet/actions/runs/111/jobs"] = (0, {"jobs": [dict(JOBS["jobs"][0],
                                                                                       conclusion="cancelled")]})
        for runs in ([run(conclusion="cancelled", created="2026-11-30T09:00:00Z"),
                      run(222, status="in_progress", conclusion="", created="2026-11-30T10:00:00Z")],
                     [run(conclusion="cancelled")]):                     # superseded, or not: never by the poll
            with self.subTest(runs=len(runs)):
                self.runs(*runs)
                self.poll(self.pr())
                self.assertEqual((self.reruns(), self.tail_calls), ([], []))

    def test_only_the_newest_run_per_workflow(self):
        self.grant()
        self.logs["9001"] = joblog("ETIMEDOUT")
        self.runs(run(created="2026-11-30T09:00:00Z"), run(222, conclusion="success", created="2026-11-30T11:00:00Z"))
        self.poll(self.pr())
        self.assertEqual(self.reruns(), [])

    def test_no_live_grant_no_read(self):
        self.logs["9001"] = joblog("ETIMEDOUT")
        self.runs(run())
        self.grant(revoked="2026-01-01T00:00:00Z")
        self.poll(self.pr())
        self.grant(passes_left=0)
        self.poll(self.pr())
        self.assertEqual((self.gh("run"), self.tail_calls), ([], []))

    def test_a_github_error_does_not_stop_the_poll(self):
        self.grant()
        self.answers["run list"] = (1, "HTTP 502")
        self.poll(self.pr())
        self.assertEqual(self.reruns(), [])


def twu_logged(home, event):
    p = os.path.join(home.data, "worker.log")
    if not os.path.exists(p):
        return []
    return [e for e in home.worker_log() if e["event"] == event]


# ------------------------------------------------------------------------------ requested re-runs

RID = "X20261130120000-abc123"


class Requests(WorkerHome):
    def setUp(self):
        super().setUp()
        d = self.d = load_dispatch()
        os.makedirs(self.state, exist_ok=True)
        self.calls, self.answers, self.n = [], {}, 0
        d.gh_token = lambda: "tok"
        d.origin_slug = lambda path: ("o", "wallet")
        d.repo_path = lambda repo, w: self.repo
        d.gh_json = lambda token, *args: {"login": "workeracct"} if args[:2] == ("api", "user") else {}

        def gh_run(token, *args, timeout=60, repo=None):
            self.calls.append(list(args))
            line = " ".join(map(str, args))
            for prefix in sorted(self.answers, key=len, reverse=True):     # the most specific answer
                if line.startswith(prefix):
                    code, out = self.answers[prefix]
                    return code, out if isinstance(out, str) else json.dumps(out)
            return 1, "no answer"
        d.gh_run = gh_run
        self.w = {"allow_push": True, "repos": {"wallet": self.repo}, "rerun_repos": ["wallet"]}
        self.github()

    def github(self, rid=RUN, pr=7, author="workeracct", **over):
        self.answers[f"run view {rid} --repo o/wallet"] = (0, run(rid, **over))
        branch = over.get("branch", "worker/x")
        self.answers[f"pr list --repo o/wallet --head {branch}"] = (0, [
            {"number": pr, "author": {"login": author}, "headRefName": branch, "headRefOid": HEAD,
             "isCrossRepository": False}])
        self.answers[f"run rerun {rid}"] = (0, "")

    def ask(self, run_id=RUN, repo="wallet", w=None):
        self.n += 1
        rid = RID[:-1] + str(self.n % 10)
        q = os.path.join(self.data, "tasks", "ci-rerun")
        os.makedirs(q, exist_ok=True)
        with open(os.path.join(q, rid + ".json"), "w") as fh:
            json.dump({"id": rid, "repo": repo, "run": run_id}, fh)
        self.d.ci_rerun_requests(w or self.w)
        with open(os.path.join(self.data, "tasks", "ci-rerun-results", rid + ".txt")) as fh:
            return fh.read().strip()

    def reruns(self):
        return [c for c in self.calls if c[:2] == ["run", "rerun"]]

    def events(self):
        ed = os.path.join(self.data, "tasks", "events")
        out = []
        for n in sorted(os.listdir(ed)) if os.path.isdir(ed) else []:
            with open(os.path.join(ed, n)) as fh:
                e = json.load(fh)
            if e["kind"] == "ci-rerun":
                out.append(e["text"])
        return out

    def actions(self):
        p = os.path.join(self.state, "actions.jsonl")
        with open(p) as fh:
            return [json.loads(l) for l in fh if l.strip()]

    def refused(self, why, **kw):
        out = self.ask(**kw)
        self.assertTrue(out.startswith("refused: "), out)
        self.assertIn(why, out)
        self.assertEqual(self.reruns(), [])
        return out

    def test_rerun_then_done(self):
        out = self.ask()
        self.assertTrue(out.startswith("re-running the failed jobs of run 111 on wallet#7"), out)
        self.assertEqual(self.reruns(), [["run", "rerun", "111", "--failed", "--repo", "o/wallet"]])
        [e] = self.events()
        self.assertTrue(e.startswith("CI RERUN 111 on wallet#7:"), e)
        t = time.time()
        self.answers["run view 111 --repo o/wallet --json status,conclusion,attempt"] = (
            0, {"status": "completed", "conclusion": "failure", "attempt": 1})
        self.d.ci_rerun_pending(self.w, now=t + cirerun.PENDING_EVERY + 1)
        self.assertEqual(len(self.events()), 1)                            # the old attempt: still waiting
        self.answers["run view 111 --repo o/wallet --json status,conclusion,attempt"] = (
            0, {"status": "completed", "conclusion": "success", "attempt": 2})
        self.d.ci_rerun_pending(self.w, now=t + cirerun.PENDING_EVERY + 2)
        self.assertEqual(len(self.events()), 1)                            # checked at most every PENDING_EVERY
        self.d.ci_rerun_pending(self.w, now=t + 2 * cirerun.PENDING_EVERY + 3)
        [done] = [e for e in self.events() if e.startswith("CI RERUN DONE")]   # same-second events: any order
        self.assertTrue(done.startswith("CI RERUN DONE success: run 111 (ci) on wallet#7"), done)
        whats = [a["what"] for a in self.actions()]                        # both in the daily digest (in order)
        self.assertTrue(whats[0].startswith("CI RERUN 111 on wallet#7"), whats)
        self.assertTrue(whats[1].startswith("CI RERUN DONE success"), whats)
        self.assertIn("CI RERUN DONE success", self.d.merging.digest_text(self.actions(), 0, time.time()))
        self.assertTrue(self.ask().startswith("re-running"))               # no longer pending: allowed again

    def test_given_up_after_the_window(self):
        self.ask()
        self.d.ci_rerun_pending(self.w, now=time.time() + cirerun.PENDING_GIVE_UP + 1)
        self.assertTrue(any(e.startswith("CI RERUN DONE unknown: run 111 on wallet#7") for e in self.events()),
                        self.events())

    def test_one_pending_per_run(self):
        self.ask()
        self.calls.clear()
        self.refused("run 111 already has a re-run pending")

    def test_not_on_rerun_repos(self):
        self.refused("wallet is not on worker.rerun_repos (the owner's config; now empty)",
                     w=dict(self.w, rerun_repos=[]))
        self.refused("not in worker.repos", repo="other")
        self.refused("no valid workflow run id", run_id="111")
        self.refused("no valid workflow run id", run_id=True)
        self.assertEqual(self.calls, [])                                   # refused before any GitHub read

    def test_run_states(self):
        for over, why in (({"status": "in_progress", "conclusion": ""}, "run 111 is in_progress, not completed"),
                          ({"conclusion": "success"}, "run 111 ended success: only a failed, cancelled or timed-out"),
                          ({"branch": "feat/x"}, "branch feat/x, not a worker/ branch"),
                          ({"head": OLDHEAD}, f"ran on {OLDHEAD[:12]}, but PR #7's head is now {HEAD[:12]}")):
            with self.subTest(why=why):
                self.github(**over)
                self.refused(why)
        for rid, conc in ((201, "cancelled"), (202, "timed_out")):
            self.github(conclusion=conc, rid=rid)
            self.assertTrue(self.ask(run_id=rid).startswith("re-running"))

    def test_pr_guards(self):
        self.github(author="alice")
        self.refused("PR #7 was opened by alice, not the worker's account")
        self.github()
        self.answers["pr list --repo o/wallet --head worker/x"] = (0, [])
        self.refused("worker/x has no open pull request in o/wallet")
        self.answers["pr list --repo o/wallet --head worker/x"] = (0, [{"number": 7, "author": {"login": "workeracct"},
                                                                    "headRefName": "worker/x", "headRefOid": HEAD,
                                                                    "isCrossRepository": True}])
        self.refused("worker/x has no open pull request")
        self.answers["run view 111 --repo o/wallet"] = (1, "not found")
        self.refused("run 111 could not be read")

    def test_revoked_grant(self):
        g = {}
        prwork.make_grant(g, "wallet", "o/wallet", 7, "worker/x", "T1", 1)
        g["wallet#7"]["revoked"] = "2026-11-30T10:00:00Z"
        prwork.save_grants(self.d.GRANTS, g)
        self.refused("the standing approval for PR #7 was revoked at 2026-11-30T10:00:00Z")

    def test_a_live_or_missing_grant_needs_no_approval(self):
        g = {}
        prwork.make_grant(g, "wallet", "o/wallet", 7, "worker/x", "T1", 1)
        prwork.save_grants(self.d.GRANTS, g)
        self.assertTrue(self.ask().startswith("re-running"))
        with open(self.d.GRANTS) as fh:
            self.assertEqual(json.load(fh)["wallet#7"]["passes_left"], g["wallet#7"]["passes_left"])   # nothing spent

    def finish(self, rid):
        st = cirerun.RerunState(self.d.CI_RERUN_STATE)
        s = st.load()
        s["pending"].pop(f"o/wallet#{rid}", None)
        st.save(s, time.time())

    def test_per_pr_cap(self):
        for i in range(cirerun.PER_PR_DAY):
            self.github(rid=300 + i)
            self.assertTrue(self.ask(run_id=300 + i).startswith("re-running"))
        self.github(rid=399)
        self.calls.clear()
        self.refused("PR #7 already had 3 requested re-runs in the last 24 hours (at most 3 per PR per day)",
                     run_id=399)

    def test_per_repo_cap(self):
        for i in range(cirerun.PER_REPO_DAY):
            self.github(rid=400 + i, pr=10 + i, branch=f"worker/x{i}")
            self.assertTrue(self.ask(run_id=400 + i).startswith("re-running"))
        self.github(rid=499, pr=99, branch="worker/y")
        self.calls.clear()
        self.refused("wallet already had 10 requested re-runs in the last 24 hours (at most 10 per repo per day)",
                     run_id=499)

    def test_old_reruns_leave_the_window(self):
        st = cirerun.RerunState(self.d.CI_RERUN_STATE)
        s = st.load()
        s["done"] = [{"t": time.time() - cirerun.DAY - 10, "repo": "wallet", "pr": 7, "run": str(i)} for i in range(5)]
        st.save(s, time.time() - cirerun.DAY)
        self.assertTrue(self.ask().startswith("re-running"))

    def test_gh_failure_is_refused_and_not_counted(self):
        self.answers["run rerun 111"] = (1, "HTTP 403: Must have admin rights")
        out = self.ask()
        self.assertEqual(out, "refused: gh run rerun 111 --failed failed: HTTP 403: Must have admin rights")
        self.assertEqual(cirerun.RerunState(self.d.CI_RERUN_STATE).load(), {"pending": {}, "done": []})
        self.assertEqual(self.events(), [])


class SubmitCli(WorkerHome):
    def task_py(self, *args):
        return subprocess.run([sys.executable, "-B", self.path("task.py"), *args], env=self.env, capture_output=True,
                              text=True, timeout=60)

    def requests(self):
        d = os.path.join(self.data, "tasks", "ci-rerun")
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def test_writes_a_request(self):
        self.set_worker(rerun_repos=["wallet"])
        out_dir = os.path.join(self.data, "tasks", "ci-rerun-results")
        os.makedirs(out_dir, exist_ok=True)
        r = subprocess.Popen([sys.executable, "-B", self.path("task.py"), "submit", "--rerun-failed", "111", "--repo",
                              "wallet"], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 20
        while not self.requests() and time.time() < deadline:
            time.sleep(0.1)
        [n] = self.requests()
        with open(os.path.join(self.data, "tasks", "ci-rerun", n)) as fh:
            o = json.load(fh)
        self.assertEqual((o["repo"], o["run"], o["id"] + ".json"), ("wallet", 111, n))
        with open(os.path.join(out_dir, n[:-5] + ".txt"), "w") as fh:
            fh.write("refused: test answer\n")
        out, err = r.communicate(timeout=30)
        self.assertEqual(r.returncode, 0, err)
        self.assertIn("refused: test answer", out)
        later = self.task_py("rerun-result", n[:-5])
        self.assertIn("refused: test answer", later.stdout)

    def test_refusals(self):
        r = self.task_py("submit", "--rerun-failed", "111", "--repo", "wallet")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("wallet is not on worker.rerun_repos", r.stderr + r.stdout)
        self.set_worker(rerun_repos=["wallet"])
        for args, why in ((["--repo", "wallet", "--note", "x"], "takes only --repo <name>: not with --note"),
                          (["--repo", "wallet", "--pr", "7"], "not with --pr"),
                          (["--repo", "nope"], "--repo <name> is needed")):
            with self.subTest(why=why):
                r = self.task_py("submit", "--rerun-failed", "111", *args)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(why, r.stderr + r.stdout)
        r = self.task_py("submit", "--rerun-failed", "0", "--repo", "wallet")
        self.assertIn("is not a workflow run id", r.stderr + r.stdout)
        self.assertEqual(self.requests(), [])


# ------------------------------------------------------------------------------ the health stall label

iso = thc.iso


class HealthLabel(thc.AgentHome):
    run_task = thc.Cli.run_task
    beat = thc.Cli.beat

    def test_a_task_that_just_started_is_not_labelled_stalled(self):
        self.beat(running=[{"id": "T1", "repo": "wallet", "phase": "worker", "branch": "worker/x",
                            "last_output": iso(time.time() - 10), "worktree": "/w"}])
        out = self.run_task("health").stdout
        self.assertIn("  running: 1\n", out)
        self.assertNotIn("stalled", out.lower())
        self.assertIn("last output 0 min ago", out)

    def test_the_label_counts_only_stalled_tasks(self):
        self.beat(running=[{"id": "T1", "repo": "wallet", "phase": "worker", "branch": "worker/x",
                            "last_output": iso(time.time() - 25 * 60), "worktree": "/w"},
                           {"id": "T2", "repo": "wallet", "phase": "worker", "branch": "worker/y",
                            "last_output": iso(time.time() - 60), "worktree": "/w2"},
                           {"id": "T3", "repo": "wallet", "phase": "ci-poll", "branch": "worker/z",
                            "last_output": iso(time.time() - 40 * 60), "worktree": "/w3"}])
        out = self.run_task("health").stdout
        self.assertIn("  running: 3 (1 stalled: no output for 20 min or more)", out)
        self.assertEqual(out.count(" STALLED"), 1)


if __name__ == "__main__":
    unittest.main()
