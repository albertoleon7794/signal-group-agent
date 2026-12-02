"""PR actions in the publishing hook (worker/hooks/block-publish.py), 2026-11-28:
  - reviewers, labels and assignees on the task's own PR (adding only);
  - resolving review threads: only on the task's own worker/ PR, only threads the task answered;
  - comment-only reviews with a verdict line on the PRs a work order names (--review-prs): never
    --approve, never --request-changes, never on an unnamed PR."""
import os

from test_worker_hook_rules import Rig

HEAD = "0123456789abcdef0123456789abcdef01234567"
LOOKUP = "api graphql -f query=query($id: ID!)"
MUT = "mutation($id: ID!) { resolveReviewThread(input: {threadId: $id}) { thread { isResolved } } }"


def thread(number=7, head="worker/T1-x", repo="acme/wallet", mine=True, at="2026-11-28T12:00:00Z", resolved=False):
    return {"data": {"node": {"isResolved": resolved, "pullRequest": {
        "number": number, "headRefName": head, "repository": {"nameWithOwner": repo}},
        "comments": {"nodes": [{"viewerDidAuthor": mine, "createdAt": at}]}}}}


class ReviewersLabelsAssignees(Rig):
    def test_adding_on_the_own_pr_only(self):
        for cmd in ("gh pr edit 7 --add-reviewer alice", "gh pr edit 7 --add-label needs-review --add-assignee example-owner",
                    "gh pr edit 7 --add-reviewer=org/team -R acme/wallet"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd), cmd)
        self.assertIsNone(self.h("gh pr edit 12 --add-label x"))             # head is the task's branch
        for cmd, why in (("gh pr edit 7 --remove-label x", "is blocked"),
                         ("gh pr edit 7 --remove-reviewer alice", "is blocked"),
                         ("gh pr edit 7 --add-label x -R other/repo", "this task's repository")):
            with self.subTest(cmd=cmd):
                self.assertIn(why, self.h(cmd) or "")
        self.gh_responses(("pr view 13", {"headRefName": "feature/theirs"}, 0))
        self.assertIn("only this task's PR", self.h("gh pr edit 13 --add-reviewer alice") or "")
        self.assertIn("allow_push is off", self.h("gh pr edit 7 --add-label x", allow_push=False) or "")

    def h(self, cmd, allow_push=True, **over):
        from test_worker_settings import hook
        return hook(cmd, cwd=self.wt, allow_push=allow_push, **dict(self.task, **over))


class ResolveThreads(Rig):
    STARTED = "2026-11-28T10:00:00Z"

    def resolve(self, tid="PRRT_abc", **over):
        return self.h(f"gh api graphql -f query='{MUT}' -f id={tid}", started=self.STARTED, **over)

    def test_a_thread_the_task_answered_on_its_own_pr(self):
        self.gh_responses((LOOKUP, thread(), 0))
        self.assertIsNone(self.resolve())
        self.assertIsNone(self.h('gh api graphql -f query=\'mutation { resolveReviewThread(input: {threadId: '
                                 '"PRRT_abc"}) { thread { id } } }\'', started=self.STARTED))
        calls = [c["args"] for c in self.gh_calls()]
        self.assertTrue(any("id=PRRT_abc" in a for c in calls for a in c), calls)

    def test_refused_unless_answered_on_our_pr(self):
        for over, why in ((dict(mine=False), "addressed"),
                          (dict(at="2026-11-27T09:00:00Z"), "addressed"),          # replied before this task
                          (dict(number=12, head="feature/theirs"), "not a worker/ branch"),
                          (dict(number=99, head="worker/other"), "not this task's PR"),
                          (dict(repo="other/repo"), "this task's repository")):
            with self.subTest(over=over):
                self.gh_responses((LOOKUP, thread(**over), 0))
                self.assertIn(why, self.resolve() or "")
        self.gh_responses()
        self.assertIn("could not be read", self.resolve() or "")
        self.gh_responses((LOOKUP, thread(), 0))
        self.assertIn("addressed", self.h(f"gh api graphql -f query='{MUT}' -f id=PRRT_abc") or "")   # no start time

    def test_only_the_resolve_mutation(self):
        self.gh_responses((LOOKUP, thread(), 0))
        for cmd in ("gh api graphql -f query='mutation { resolveReviewThread(input: {threadId: \"x\"}) "
                    "{ thread { id } } addComment(input: {}) { clientMutationId } }'",
                    # (unresolveReviewThread on the own PR is allowed since 2026-11-29: test_worker_guard_fixes_1129)
                    "gh api graphql -f query='mutation { addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: "
                    "\"x\", body: \"y\"}) { comment { id } } }'",
                    f"gh api graphql -f query='{MUT}' -f id=PRRT_abc -f other=1",
                    f"gh api graphql -X PUT -f query='{MUT}' -f id=PRRT_abc"):
            with self.subTest(cmd=cmd[:70]):
                self.assertIsNotNone(self.h(cmd, started=self.STARTED), cmd)
        self.assertIsNotNone(self.resolve(allow_push=False))

    def h(self, cmd, allow_push=True, **over):
        from test_worker_settings import hook
        return hook(cmd, cwd=self.wt, allow_push=allow_push, **dict(self.task, **over))


class CommentReviews(Rig):
    def setUp(self):
        super().setUp()
        self.gh_responses(("pr view 1130", {"headRefOid": HEAD}, 0))
        self.body = os.path.join(self.wt, "review.md")

    def body_file(self, text):
        with open(self.body, "w") as fh:
            fh.write(text)
        return self.body

    def h(self, cmd, allow_push=True, **over):
        from test_worker_settings import hook
        return hook(cmd, cwd=self.wt, allow_push=allow_push, **dict(self.task, **dict({"review_prs": "1130,1131"}, **over)))

    def test_comment_review_with_a_verdict_on_a_named_pr(self):
        for text in (f"CLEARED at {HEAD[:12]}\n\nLooks right.", f"CHANGES at {HEAD}\n\n1. Rename x.", "NOTE\n\nFYI."):
            with self.subTest(text=text[:20]):
                self.assertIsNone(self.h(f"gh pr review 1130 --comment --body-file {self.body_file(text)}"))
        self.assertIsNone(self.h("gh pr review 1130 -c -b 'NOTE: one question about the schema'"))
        self.assertIsNone(self.h(f"gh pr review 1130 --comment -F {self.body_file('NOTE')} -R acme/wallet"))

    def test_approve_and_request_changes_are_refused(self):
        f = self.body_file(f"CLEARED at {HEAD[:12]}\n")
        for cmd, why in ((f"gh pr review 1130 --approve --body-file {f}", "never approves"),
                         ("gh pr review 1130 -a", "never approves"),
                         (f"gh pr review 1130 --comment --approve --body-file {f}", "never approves"),
                         (f"gh pr review 1130 --request-changes --body-file {f}", "--request-changes is blocked"),
                         ("gh pr review 1130 -r -b x", "--request-changes is blocked"),
                         ("gh api -X POST repos/acme/wallet/pulls/1130/reviews -f event=APPROVE", "mutating"),
                         ("gh api graphql -f query='mutation { addPullRequestReview(input: {event: APPROVE}) "
                          "{ clientMutationId } }'", "mutating"),
                         ("gh pr merge 1130", "always blocked")):
            with self.subTest(cmd=cmd[:50]):
                self.assertIn(why, self.h(cmd) or "", cmd)

    def test_unnamed_pr_and_bad_bodies_are_refused(self):
        f = self.body_file(f"CLEARED at {HEAD[:12]}\n")
        for cmd, over, why in ((f"gh pr review 1200 --comment --body-file {f}", {}, "names with --review-prs"),
                               (f"gh pr review 1130 --comment --body-file {f}", {"review_prs": ""}, "none here"),
                               (f"gh pr review 1130 --body-file {f}", {}, "needs --comment"),
                               (f"gh pr review 1130 --comment --body-file {f} -R other/repo", {}, "repository"),
                               ("gh pr review 1130 --comment -b 'Looks good'", {}, "first line must be the verdict"),
                               ("gh pr review 1130 --comment -b 'CLEARED at deadbeef0'", {}, "the PR's head is"),
                               ("gh pr review 1130 --comment --body-file -", {}, "not stdin"),
                               ("gh pr review 1130 --comment -b \"$(cat x)\"", {}, "--body-file"),
                               ("gh pr review 1130 1131 --comment -b NOTE", {}, "exactly one PR"),
                               ("gh pr review 1130 --comment -b 'NOTE Generated with Claude Code'", {}, "tool-credit")):
            with self.subTest(cmd=cmd[:60], over=over):
                self.assertIn(why, self.h(cmd, **over) or "", cmd)
        self.assertIn("allow_push is off", self.h(f"gh pr review 1130 --comment --body-file {f}", allow_push=False))
        self.gh_responses()
        self.assertIn("unknown", self.h(f"gh pr review 1130 --comment --body-file {f}") or "")   # head lookup fails
