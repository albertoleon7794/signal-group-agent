"""The publishing hook's rules for the worker's PR workflow: marking its own PR ready or back to
draft, opening a PR against the task's base, read-only GitHub calls (and the ways a mutating gh
api call could be dressed up as one), replies to review threads on its own PR, and tidying its
own unpushed history (lease pushes, amend, soft reset, rebase) on the task branch only."""
import os, unittest

from test_worker_settings import hook
from worker_common import WorkerHome


class WorkerPRWorkflow(WorkerHome):
    def setUp(self):
        super().setUp()
        self.wt = os.path.join(self.work_dir, ".wk-worktrees", "wallet", "T1")
        self.git("-C", self.repo, "worktree", "add", "-q", "-b", "worker/T1-x", self.wt)
        self.gh = os.path.join(self.bindir, "gh")
        self.gh_responses(("pr view 12", {"headRefName": "worker/T1-x"}, 0), ("pr view 13", {"headRefName": "worker/other"}, 0),
                          ("pr list --head worker/T1-x --state open", "0", 0))    # no open PR yet: tidying is fine
        self.task = dict(branch="worker/T1-x", remote="origin", pr="7", gh=self.gh, repo="acme/wallet")

    def h(self, cmd, cwd=None, **over):
        return hook(cmd, cwd=cwd or self.wt, allow_push=True, **dict(self.task, **over))

    def test_ready_and_undo_on_the_tasks_own_pr(self):
        for cmd in ("gh pr ready 7", "gh pr ready 7 --undo", "gh pr ready --undo 7", "gh pr ready 12",
                    "gh pr ready 7 -R acme/wallet"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd), cmd)
        for cmd, why in (("gh pr ready 13", "head is worker/other"), ("gh pr ready 99", "only this task's PR"),
                         ("gh pr ready", "exactly one PR"), ("gh pr ready 7 8", "exactly one PR"),
                         ("gh pr ready 7 --undo=true", "takes no value"), ("gh pr ready 7 -R evil/wallet", "evil/wallet"),
                         ("gh pr ready 7 --merge", "--merge")):
            with self.subTest(cmd=cmd):
                self.assertIn(why, self.h(cmd) or "", cmd)
        self.assertIn("allow_push is off", hook("gh pr ready 7", cwd=self.wt, **self.task))

    def test_pr_create_targets_only_the_tasks_base(self):
        self.assertIsNone(self.h("gh pr create --draft --fill"))
        # A-68: ready in one call, with title, body file, reviewers and labels.
        self.assertIsNone(self.h("gh pr create --title t --body-file body.md --reviewer fake-reviewer "
                                 "--reviewer fake-other --label tier:T1 --label seam:ui"))
        self.assertIn("--base is blocked", self.h("gh pr create --base feat/x --fill"))
        b = dict(base="feat/example-base")
        for cmd in ("gh pr create --base feat/example-base --fill", "gh pr create -B feat/example-base --fill",
                    "gh pr create --base=feat/example-base --title t --body b",
                    "gh pr create --repo acme/wallet --head workeracct:worker/T1-x --base feat/example-base --fill"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd, **b), cmd)
        for cmd in ("gh pr create --fill", "gh pr create --base main --fill",
                    "gh pr create --base feat/example-base --base main --fill",
                    "gh pr create -Bmain --base feat/example-base", "gh pr create --base 'feat/example-base main'",
                    "gh pr create --base feat/example-base --head worker/other --fill",
                    "gh pr create --base feat/example-base --repo evil/wallet --fill"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.h(cmd, **b), cmd)

    READS = ["gh pr view 7", "gh pr view 7 --json state,statusCheckRollup", "gh pr checks 7", "gh pr diff 7",
             "gh pr list --state open", "gh run view 123 --log-failed", "gh run list --branch worker/T1-x",
             "gh api repos/acme/wallet/pulls/7/comments", "gh api repos/acme/wallet/pulls/7/comments --paginate",
             "gh api -X GET repos/acme/wallet/pulls -f state=open", "gh api --method=GET search/issues -f q=x",
             "gh api -i repos/acme/wallet", "gh api repos/{owner}/{repo}/pulls/7/reviews --jq '.[].body'",
             "gh api -H 'Accept: application/vnd.github+json' repos/acme/wallet/collaborators/bob/permission",
             "gh api graphql -f query='query { viewer { login } }'"]
    MUTATIONS = ["gh api -XPOST repos/acme/wallet/issues", "gh api -X POST repos/acme/wallet/issues",
                 "gh api --method=POST repos/acme/wallet/issues", "gh api --method post repos/acme/wallet/issues",
                 "gh api -X=PATCH repos/acme/wallet/pulls/7", "gh api -iXPOST repos/acme/wallet/issues",
                 "gh api -iX DELETE repos/acme/wallet/git/refs/heads/x",
                 "gh api repos/acme/wallet/issues -f title=x", "gh api repos/acme/wallet/issues -ftitle=x",
                 "gh api repos/acme/wallet/issues -Ftitle=x", "gh api repos/acme/wallet/issues --field=title=x",
                 "gh api repos/acme/wallet/issues --raw-field title=x", "gh api repos/acme/wallet/issues --input b.json",
                 "gh api repos/acme/wallet/issues --input=b.json", "gh api -X GET -X POST repos/acme/wallet/issues",
                 "gh api graphql -f query='mutation { x }'", "gh api graphql -F query=@q.graphql",
                 "gh api graphql --input q.json", "gh api --unknown-flag repos/acme/wallet",
                 "gh api -Z repos/acme/wallet", "gh pr merge 7", "gh pr close 7", "gh pr review 7 --approve",
                 "gh run rerun 123", "gh run cancel 123", "gh workflow run ci.yml", "gh issue create -t x",
                 "gh api -X PUT repos/acme/wallet/pulls/7/merge"]

    def test_read_only_github_is_allowed_and_mutations_are_not(self):
        for push in (True, False):
            for cmd in self.READS:
                with self.subTest(cmd=cmd, push=push):
                    self.assertIsNone(hook(cmd, cwd=self.wt, allow_push=push, **self.task), cmd)
            for cmd in self.MUTATIONS:
                with self.subTest(cmd=cmd, push=push):
                    self.assertIsNotNone(hook(cmd, cwd=self.wt, allow_push=push, **self.task), cmd)

    def test_gh_pr_checkout_only_outside_owners_checkout(self):
        self.assertIn("the owner's own checkout", self.h("gh pr checkout 7", cwd=self.repo))
        self.assertIsNone(self.h("gh pr checkout 7"))

    def test_review_thread_replies_on_the_tasks_own_pr(self):
        with open(os.path.join(self.wt, "reply.md"), "w") as fh:
            fh.write("Fixed in the latest push.\n")
        with open(os.path.join(self.wt, "credit.md"), "w") as fh:
            fh.write("Fixed.\n\nGenerated with Claude Code\n")
        for cmd in ("gh api -X POST repos/acme/wallet/pulls/7/comments/123/replies -f body='Fixed in abc1234'",
                    "gh api repos/acme/wallet/pulls/7/comments/123/replies -f body=Done",
                    "gh api --method POST /repos/acme/wallet/pulls/7/comments/123/replies -F body=@reply.md",
                    "gh api -X POST repos/ACME/Wallet/pulls/12/comments/9/replies -f body=ok",
                    "gh pr comment 7 --body 'Thanks, fixed'"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd), cmd)
        for cmd, why in (("gh api -X POST repos/acme/wallet/pulls/13/comments/9/replies -f body=x", "head is worker/other"),
                         ("gh api -X POST repos/acme/wallet/pulls/99/comments/9/replies -f body=x", "only this task's PR"),
                         ("gh api -X POST repos/evil/wallet/pulls/7/comments/9/replies -f body=x", "evil/wallet"),
                         ("gh api -X POST repos/acme/wallet/pulls/7/comments/9/replies -f body=x -f in_reply_to=3",
                          "only the body"),
                         ("gh api -X POST repos/acme/wallet/pulls/7/comments/9/replies --input b.json", "mutating"),
                         ("gh api -X PATCH repos/acme/wallet/pulls/7/comments/9/replies -f body=x", "mutating"),
                         ("gh api -X POST repos/acme/wallet/pulls/7/comments -f body=x", "new review line comment"),
                         # 2026-11-29: the task names its repository, so the placeholder is refused
                         ("gh api -X POST repos/{owner}/{repo}/pulls/7/comments/9/replies -f body=ok",
                          "name the repository"),
                         ("gh api -X POST repos/acme/wallet/pulls/7/comments/9/replies/x -f body=x", "mutating"),
                         ("gh api -X POST repos/acme/wallet/pulls/7/comments/9/replies -f 'body=Done\n\n"
                          "Co-Authored-By: Claude <noreply@anthropic.com>'", "tool-credit"),
                         ("gh api -X POST repos/acme/wallet/pulls/7/comments/9/replies -F body=@credit.md", "tool-credit")):
            with self.subTest(cmd=cmd):
                self.assertIn(why, self.h(cmd) or "", cmd)
        self.assertIn("mutating", hook("gh api -X POST repos/acme/wallet/pulls/7/comments/9/replies -f body=x",
                                       cwd=self.wt, **self.task))

    def test_tidying_unpushed_history_on_the_task_branch(self):
        for cmd in ("git commit --amend --no-edit -s", "git commit -s --amend -m 'Fix it'", "git reset --soft HEAD~2",
                    "git rebase -S --signoff origin/main",
                    "GIT_SEQUENCE_EDITOR=true git rebase -i --autosquash -S --signoff origin/main",
                    "git rebase --continue", "git push --force-with-lease",
                    "git push --force-with-lease=worker/T1-x origin worker/T1-x",
                    "git push --force-with-lease=refs/heads/worker/T1-x:abc123 origin worker/T1-x",
                    "git push --force-with-lease=worker/T1-x:abc123 --force-if-includes origin HEAD"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd), cmd)
        for cmd, why in (("git push --force-with-lease=main origin worker/T1-x", "lease may name only"),
                         ("git push --force-with-lease=worker/T2-x:abc origin worker/T1-x", "lease may name only"),
                         ("git push --force-with-lease origin worker/T2-x", "only its own branch"),
                         ("git push --force-with-lease origin HEAD:main", "never main"),
                         ("git push --force-with-lease origin +worker/T1-x", "+refspec"),
                         ("git push -f origin worker/T1-x", "--force"), ("git push --force", "--force"),
                         ("git push --force-with-lease fork worker/T1-x", "remote"),
                         ("git push --force-with-lease origin worker/T1-x:worker/T2-x", "only its own branch")):
            with self.subTest(cmd=cmd):
                self.assertIn(why, self.h(cmd) or "", cmd)
        self.git("-C", self.wt, "switch", "-q", "-c", "worker/T1-other")
        for cmd in ("git commit --amend --no-edit", "git reset --soft HEAD~1", "git rebase origin/main"):
            with self.subTest(cmd=cmd):
                self.assertIn("only on this task's branch", self.h(cmd) or "", cmd)
        self.assertIsNone(self.h("git commit -s -m x"))                     # plain commits are not rewriting


if __name__ == "__main__":
    unittest.main()
