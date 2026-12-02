"""Publishing hook (worker/hooks/block-publish.py), guard fixes of 2026-11-29 (the agent's report, section 4,
with the owner's decisions):
  - item 7: gh label list reads and is allowed; gh label create (and every other label change) stays blocked;
  - item 8: replying to a review thread (.../comments/<id>/replies, or .../comments with in_reply_to) and
    resolving or unresolving a thread, only on the task's own worker/ PR in the task's repository; a new line
    comment, a new review and --approve stay blocked;
  - item 9: gh run rerun stays blocked, and the refusal says the dispatcher reruns CI (2 per sha);
  - item 13: a refused chained command names the blocked part and says nothing ran."""
from test_worker_hook_rules import Rig
from test_worker_pr_actions import LOOKUP, MUT, thread

from test_worker_settings import hook

UNMUT = "mutation($id: ID!) { unresolveReviewThread(input: {threadId: $id}) { thread { isResolved } } }"


class G(Rig):
    def h(self, cmd, allow_push=True, **over):
        return hook(cmd, cwd=self.wt, allow_push=allow_push, **dict(self.task, **over))


class Labels(G):
    def test_list_reads_create_stays_blocked(self):
        for cmd in ("gh label list", "gh label list -R acme/wallet --json name", "gh -R acme/wallet label list"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd), cmd)
                self.assertIsNone(self.h(cmd, allow_push=False), cmd)
        for cmd in ("gh label create needs-review", "gh label edit bug --name defect", "gh label delete bug",
                    "gh label clone other/repo"):
            with self.subTest(cmd=cmd):
                self.assertIn("changes GitHub and is blocked", self.h(cmd) or "")


class ReviewThreadReplies(G):
    def test_replies_on_the_own_pr(self):
        for cmd in ("gh api -X POST repos/acme/wallet/pulls/7/comments/2547012345/replies -f body='Renamed.'",
                    "gh api -X POST repos/acme/wallet/pulls/7/comments -f body='Renamed.' -F in_reply_to=2547012345",
                    "gh api repos/acme/wallet/pulls/7/comments -f body=Done -f in_reply_to=2547012345",
                    "gh api repos/acme/wallet/pulls/12/comments -f body=Done -F in_reply_to=11"):  # head is ours
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd), cmd)
        # A task with no repository named (none in practice) may still use gh's placeholder.
        self.assertIsNone(self.h("gh api -X POST 'repos/{owner}/{repo}/pulls/7/comments/5/replies' -f body=x", repo=""))

    def test_refused_forms(self):
        self.gh_responses(("pr view 13", {"headRefName": "feature/theirs"}, 0),
                          ("pr view 14", {"headRefName": "worker/other-task"}, 0))
        for cmd, why in (
                ("gh api -X POST repos/acme/wallet/pulls/7/comments -f body=x -f commit_id=abc -f path=a.py -F line=3",
                 "new review line comment"),
                ("gh api -X POST repos/acme/wallet/pulls/7/comments -f body=x -F in_reply_to=5 -f path=a.py",
                 "only body and in_reply_to"),
                ("gh api -X POST repos/acme/wallet/pulls/7/comments -f body=x -F in_reply_to=abc", "only body and"),
                ("gh api -X POST repos/acme/wallet/pulls/13/comments -f body=x -F in_reply_to=5", "only this task's PR"),
                ("gh api -X POST repos/acme/wallet/pulls/14/comments/5/replies -f body=x", "only this task's PR"),
                ("gh api -X POST repos/other/repo/pulls/7/comments -f body=x -F in_reply_to=5", "task's repository"),
                ("gh api -X POST repos/other/repo/pulls/7/comments/5/replies -f body=x", "task's repository"),
                ("gh api -X POST 'repos/{owner}/{repo}/pulls/7/comments/5/replies' -f body=x", "name the repository"),
                ("gh api -X POST repos/acme/wallet/pulls/7/reviews -f body=x -f event=COMMENT", "mutating"),
                ("gh api -X POST repos/acme/wallet/pulls/7/reviews -f event=APPROVE", "mutating"),
                ("gh api -X PATCH repos/acme/wallet/pulls/comments/5 -f body=x", "mutating"),
                ("gh api -X DELETE repos/acme/wallet/pulls/comments/5", "mutating"),
                ("gh api -X POST repos/acme/wallet/pulls/7/comments/5/replies -f body='x' -f path=a",
                 "only the body field"),
                ("gh pr review 7 --approve", "--approve"),
        ):
            with self.subTest(cmd=cmd):
                self.assertIn(why, self.h(cmd) or "", cmd)
        self.assertIn("mutating", self.h("gh api repos/acme/wallet/pulls/7/comments -f body=x -F in_reply_to=5",
                                         allow_push=False) or "")


class ResolveAndUnresolve(G):
    STARTED = "2026-11-28T10:00:00Z"

    def run_mut(self, q, tid="PRRT_abc", **over):
        return self.h(f"gh api graphql -f query='{q}' -f id={tid}", started=self.STARTED, **over)

    def test_unresolve_on_the_own_pr(self):
        self.gh_responses((LOOKUP, thread(mine=False, at="2026-11-01T00:00:00Z", resolved=True), 0))
        self.assertIsNone(self.run_mut(UNMUT))                       # no reply needed to reopen
        self.assertIn("addressed", self.run_mut(MUT) or "")         # resolving still needs the task's reply

    def test_refused_off_the_own_pr(self):
        for over, why in ((dict(number=12, head="feature/theirs"), "not a worker/ branch"),
                          (dict(number=99, head="worker/other"), "not this task's PR"),
                          (dict(repo="other/repo"), "this task's repository")):
            for q in (MUT, UNMUT):
                with self.subTest(over=over, q=q[:30]):
                    self.gh_responses((LOOKUP, thread(**over), 0))
                    self.assertIn(why, self.run_mut(q) or "")
        self.gh_responses()
        self.assertIn("could not be read", self.run_mut(UNMUT) or "")
        self.gh_responses((LOOKUP, thread(), 0))
        self.assertIsNotNone(self.run_mut(UNMUT, allow_push=False))


class RunRerun(G):
    def test_stays_blocked_with_the_reason(self):
        for cmd in ("gh run rerun 123", "gh run rerun 123 --failed", "gh -R acme/wallet run rerun 5"):
            with self.subTest(cmd=cmd):
                why = self.h(cmd) or ""
                self.assertIn("dispatcher reruns failed CI", why)
                self.assertIn("2 times per head sha", why)
        self.assertIsNone(self.h("gh run view 123 --log-failed"))


class ChainedRefusal(G):
    def test_the_message_names_the_blocked_part(self):
        why = self.h("git status && gh label create x && echo done") or ""
        self.assertIn("Blocked part of this chained command: `gh label create x`", why)
        self.assertIn("Nothing in the command ran", why)
        why = self.h("gh label create x") or ""
        self.assertNotIn("chained command", why)
        self.assertIsNone(self.h("gh label list && git status"))


import test_worker_stage_a as twsa  # noqa: E402


class TmpdirForFileTools(twsa.StageA):
    """Item 12: the task's rendered settings let the file tools (Read/Edit/Write) use its TMPDIR, which
    blockWritesOutsideWorkingDirectories otherwise refuses; the shell already could."""
    def test_tmpdir_in_additional_directories_and_allow_rules(self):
        self.github()
        self.mode("commit", "push")
        self.run_task()
        s = self.task_settings()
        tmp = s["env"]["TMPDIR"]
        self.assertTrue(tmp.endswith(twsa.TID), tmp)
        self.assertIn(tmp, s["permissions"]["additionalDirectories"])
        for t in ("Read", "Edit", "Write"):
            self.assertIn(f"{t}(/{tmp}/**)", s["permissions"]["allow"])
        self.assertIn(tmp, s["sandbox"]["filesystem"]["allowWrite"])
        self.assertTrue(s["permissions"]["blockWritesOutsideWorkingDirectories"])      # still on
        self.assertNotIn(f"Write(/{tmp}/**)", s["permissions"].get("deny", []))


class GhQuietInTheSandbox(twsa.StageA):
    """Item 14: gh's telemetry (to cafe.github.com) and update checks are turned off in the worker's
    environment instead of adding hosts to the sandbox's network allowlist."""
    def test_env_turns_off_telemetry_and_update_checks(self):
        self.github()
        self.mode("commit", "push")
        self.run_task()
        s = self.task_settings()
        env = s["env"]
        self.assertEqual(env["GH_TELEMETRY"], "false")
        self.assertEqual(env["DO_NOT_TRACK"], "1")
        self.assertEqual(env["GH_NO_UPDATE_NOTIFIER"], "1")
        self.assertEqual(env["GH_NO_EXTENSION_UPDATE_NOTIFIER"], "1")
        self.assertFalse(any("cafe" in d for d in s["sandbox"]["network"].get("allowedDomains") or []))
