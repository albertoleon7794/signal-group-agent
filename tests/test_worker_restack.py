"""Native stacked PRs: a restack pass (SW_TASK_RESTACK=1 with SW_TASK_LEASE_SHA) may rebase the task's
open-PR branch and push it with one lease-pinned --force-with-lease; nothing else may. Every rebased
commit must still carry a Signed-off-by: trailer (they are on no remote, so the push check covers
them), and the instructions say how to keep sign-offs and signatures."""
import os, sys

from common import REPO
from test_worker_settings import hook
from worker_common import WorkerHome

sys.path.insert(0, os.path.join(REPO, "worker"))
import prwork  # noqa: E402

BR = "worker/T1-x"


class RestackHook(WorkerHome):
    def setUp(self):
        super().setUp()
        self.origin = os.path.join(os.path.dirname(self.work_dir), "origin.git")
        self.git("init", "-q", "--bare", "-b", "main", self.origin)
        self.git("-C", self.repo, "remote", "add", "origin", self.origin)
        self.git("-C", self.repo, "push", "-q", "origin", "main")
        self.wt = os.path.join(self.work_dir, ".wk-worktrees", "wallet", "T1")
        self.git("-C", self.repo, "worktree", "add", "-q", "-b", BR, self.wt)
        self.gh = os.path.join(self.bindir, "gh")
        self.gh_responses(("pr list --head " + BR + " --state open", "1", 0))

    def h(self, cmd, **over):
        task = dict(branch=BR, remote="origin", gh=self.gh, repo="acme/wallet", pr="7", open_pr="1")
        return hook(cmd, cwd=self.wt, allow_push=True, **dict(task, **over))

    def commit(self, where, msg, signoff, name):
        with open(os.path.join(where, name), "a") as fh:
            fh.write(msg + "\n")
        self.git("-C", where, "add", name)
        self.git("-C", where, "commit", "-q", *(["-s"] if signoff else []), "-m", msg)

    def published_pr(self, signoff=True):
        """The PR's branch, pushed, then its base (main here) moves on: a restack is due. Returns the
        branch's sha on the remote (the lease the dispatcher hands the pass)."""
        self.commit(self.wt, "PR work", signoff, "pr.txt")
        self.git("-C", self.wt, "push", "-q", "origin", BR)
        sha = self.git("-C", self.wt, "rev-parse", "HEAD")
        self.commit(self.repo, "Base moved", True, "base.txt")
        self.git("-C", self.repo, "push", "-q", "origin", "main")
        self.git("-C", self.wt, "fetch", "-q", "origin")
        return sha

    def restack(self, sha):
        return dict(restack="1", lease_sha=sha)

    def test_restack_pass_may_rebase_and_push_with_a_pinned_lease(self):
        sha = self.published_pr()
        r = self.restack(sha)
        for cmd in ("git rebase -S --signoff origin/main", "git rebase -S --signoff --fork-point origin/main",
                    f"git rebase -S --signoff --onto origin/main {sha}", "git rebase --continue",
                    "git rebase --abort"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd, **r))
        self.git("-C", self.wt, "rebase", "-q", "--signoff", "origin/main")
        for cmd in (f"git push --force-with-lease={BR}:{sha}", f"git push --force-with-lease=refs/heads/{BR}:{sha}",
                    f"git push origin --force-with-lease={BR}:{sha} {BR}",
                    f"git push --force-with-lease={BR}:{sha} --force-if-includes"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd, **r))

    def test_everything_else_stays_blocked_in_a_restack_pass(self):
        sha = self.published_pr()
        r = self.restack(sha)
        self.git("-C", self.wt, "rebase", "-q", "--signoff", "origin/main")
        other = "c" * 40
        for cmd in ("git rebase -i origin/main", "git rebase --interactive origin/main", "git rebase -Si origin/main",
                    "git rebase --exec 'make' origin/main", "git rebase -x make origin/main",
                    "git rebase --root", "git rebase --edit-todo",
                    "git push --force-with-lease", f"git push --force-with-lease={BR}",
                    f"git push --force-with-lease={BR}:{other}", f"git push --force-with-lease=worker/other:{sha}",
                    f"git push origin --force-with-lease={BR}:{sha} HEAD:worker/other",
                    "git push --force", "git push -f", f"git push origin +HEAD:{BR}",
                    f"git push --force-with-lease={BR}:{sha} origin HEAD:main",
                    "git pull --rebase"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.h(cmd, **r))

    def test_without_the_restack_flag_an_open_pr_is_never_rewritten(self):
        sha = self.published_pr()
        self.commit(self.wt, "More work", True, "more.txt")   # a different tree: no same-tree force push
        for over in ({}, {"restack": "1"}, {"restack": "1", "lease_sha": "nope"}, {"lease_sha": sha},
                     {"restack": "0", "lease_sha": sha}):
            # (`git rebase -S --signoff` alone is the sign-off repair, allowed: test_worker_signing)
            for cmd in ("git rebase --signoff origin/main", "git rebase -S origin/main",
                        f"git push --force-with-lease={BR}:{sha}"):
                with self.subTest(over=over, cmd=cmd):
                    self.assertIn("has an open pull request", self.h(cmd, **over) or "")

    def test_restack_does_not_unlock_another_branch(self):
        sha = self.published_pr()
        self.git("-C", self.wt, "switch", "-q", "-c", "worker/T1-side")
        self.assertIn("only on this task's branch", self.h("git rebase --signoff origin/main", **self.restack(sha)))

    def test_rebased_commits_must_be_signed_off(self):
        # An old commit without a sign-off, already on the remote: before the rebase nobody checks it again;
        # the rebase makes it a new, unpushed commit, so the push needs its trailer.
        sha = self.published_pr(signoff=False)
        r = self.restack(sha)
        self.git("-C", self.wt, "rebase", "-q", "origin/main")
        why = self.h(f"git push --force-with-lease={BR}:{sha}", **r) or ""
        self.assertIn("lack a Signed-off-by: trailer", why)
        self.assertIn("'PR work'", why)
        self.git("-C", self.wt, "rebase", "-q", "--signoff", "origin/main")      # up to date: --signoff still rewrites
        self.assertIn("Signed-off-by:", self.git("-C", self.wt, "log", "-1", "--format=%B"))
        self.assertIsNone(self.h(f"git push --force-with-lease={BR}:{sha}", **r))


class RestackInstruction(WorkerHome):
    def test_instruction_rebases_with_sign_off_and_a_pinned_lease_and_never_merges(self):
        t = prwork.RESTACK_INSTRUCTION.format(pr=7, base="worker/lower", branch=BR, lease="a" * 40,
                                              upstream=prwork.restack_upstream("worker/lower", None))
        self.assertIn("git rebase -S --signoff --fork-point origin/worker/lower", t)
        self.assertIn(f"git push --force-with-lease={BR}:{'a' * 40}", t)
        self.assertIn("Never merge", t)
        onto = prwork.RESTACK_INSTRUCTION.format(pr=7, base="main", branch=BR, lease="a" * 40,
                                                 upstream=prwork.restack_upstream("main", "b" * 40))
        self.assertIn(f"git rebase -S --signoff --onto origin/main {'b' * 40}", onto)
        self.assertNotIn("git merge", (t + onto).replace(prwork.SIGNING_RULE, ""))   # the shared rule names merges

    def test_review_instruction_never_merges_the_base_into_a_stacked_pr(self):
        self.assertIn("never merge the base", prwork.review_instruction(stacked=True).lower())
        self.assertIn("git merge --no-ff -S --signoff", prwork.review_instruction(stacked=False))

    def test_native_stacks_are_per_repo(self):
        self.assertTrue(prwork.native_stacks({"merge_upkeep_repos": []}, "wallet"))
        self.assertTrue(prwork.native_stacks({}, "wallet"))
        self.assertFalse(prwork.native_stacks({"merge_upkeep_repos": ["wallet"]}, "wallet"))


if __name__ == "__main__":
    import unittest
    unittest.main()
