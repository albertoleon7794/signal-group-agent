"""Non-destructive recovery at task start (R5): an earlier run's unpushed commits, or uncommitted
changes in the worktree kept on the branch, are pushed to a new keep/<branch>-<sha> ref on the task's
push remote (never forced, checked with git ls-remote) before anything else; then the task adopts them
(it continues that branch) or parks them (the branch is reset to the remote head, only once the keep ref
is on the remote). When the keep push fails, the old behaviour applies (test_worker_stage_a)."""
import os, sys

from common import REPO
from test_worker_stage_a import PR_BRANCH, TID, StageA

sys.path.insert(0, os.path.join(REPO, "worker"))


class Recovery(StageA):
    def local_commit(self, parent, msg="Earlier run: unpushed work", name="earlier.txt"):
        """A commit on `parent` that only the owner's checkout has (the earlier run never pushed it)."""
        self.git("-C", self.repo, "fetch", "-q", "origin", f"{PR_BRANCH}:refs/remotes/origin/{PR_BRANCH}")
        tmp = os.path.join(os.path.dirname(self.work_dir), "mk")
        self.git("-C", self.repo, "worktree", "add", "-q", "--detach", tmp, parent)
        with open(os.path.join(tmp, name), "w") as fh:
            fh.write("earlier\n")
        self.git("-C", tmp, "add", name)
        self.git("-C", tmp, "commit", "-q", "-s", "-m", msg)
        sha = self.git("-C", tmp, "rev-parse", "HEAD")
        self.git("-C", self.repo, "worktree", "remove", "--force", tmp)
        self.git("-C", self.repo, "update-ref", "refs/heads/" + PR_BRANCH, sha)
        self.git("-C", self.repo, "update-ref", "-d", "refs/remotes/origin/" + PR_BRANCH)
        return sha

    def keep_refs(self):
        out = self.git("-C", self.origin, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/keep")
        return dict(reversed(line.split()) for line in out.splitlines() if line)

    def test_adopt_continues_on_top_of_the_unpushed_tip(self):
        self.github(pr=self.pr())
        tip = self.local_commit(self.pr_head)                 # ahead of the remote head: adoptable
        self.mode("commit", "push")
        self.run_task(pr=7)
        md = self.outcome("done", TID)
        self.assertIn("- status: done", md)
        ref = f"keep/{PR_BRANCH}-{tip[:12]}"
        self.assertEqual(self.keep_refs(), {tip: "refs/heads/" + ref})   # pushed, at the unpushed tip
        self.assertIn(f"- recovery: earlier unpushed work kept on {ref} ({tip[:12]}), adopted", md)
        self.assertIn("## Recovered earlier work", md)
        self.assertIn(f"git fetch origin refs/heads/{ref}", md)          # how to restore
        # The worker started on the old tip, and its push carried the adopted commit to the PR branch.
        self.assertEqual(self.git("-C", self.origin, "rev-parse", PR_BRANCH + "~1"), tip)
        self.assertIn(f"up to {tip[:12]} (adopted)", self.prompt())
        with open(os.path.join(self.data, "tasks", "notices", TID + ".md")) as fh:
            self.assertIn(ref, fh.read())
        self.assertTrue(any(e["event"] == "keep-ref-pushed" for e in self.worker_log()))

    def test_park_resets_only_after_the_keep_ref_is_on_the_remote(self):
        self.github(pr=self.pr())
        tip = self.local_commit("main")                       # diverged from the remote head: parked
        self.run_task(pr=7)
        md = self.outcome("done", TID)
        self.assertIn("- status: done", md)
        ref = f"keep/{PR_BRANCH}-{tip[:12]}"
        self.assertEqual(self.keep_refs(), {tip: "refs/heads/" + ref})
        self.assertIn("parked", md)
        self.assertIn("diverged", md)
        with open(os.path.join(self.claude_log, "branch")) as fh:
            self.assertEqual(fh.read().strip(), PR_BRANCH)
        # The local branch now is the remote head; the earlier commit lives on in the keep ref.
        self.assertEqual(self.git("-C", self.repo, "rev-parse", PR_BRANCH), self.pr_head)
        self.assertEqual(self.git("-C", self.origin, "rev-parse", ref), tip)

    def test_uncommitted_changes_are_preserved_on_the_keep_ref(self):
        self.github(pr=self.pr())
        self.git("-C", self.repo, "fetch", "-q", "origin", f"{PR_BRANCH}:{PR_BRANCH}")
        kept = os.path.join(self.work_dir, ".wk-worktrees", "wallet", "T20261120000000-aaaaaa")
        self.git("-C", self.repo, "worktree", "add", "-q", kept, PR_BRANCH)
        with open(os.path.join(kept, "revoke.txt"), "a") as fh:
            fh.write("edited, not committed\n")                # tracked, modified
        with open(os.path.join(kept, "notes.txt"), "w") as fh:
            fh.write("new, untracked\n")                       # untracked
        index_before = self.git("-C", kept, "status", "--porcelain")
        self.run_task(pr=7)
        md = self.outcome("done", TID)
        self.assertIn("- status: done", md)
        refs = self.keep_refs()
        self.assertEqual(len(refs), 1)
        wip, ref = next(iter(refs.items()))
        self.assertEqual(self.git("-C", self.origin, "rev-parse", wip + "^"), self.pr_head)
        self.assertEqual(self.git("-C", self.origin, "show", wip + ":notes.txt"), "new, untracked")
        self.assertIn("edited, not committed", self.git("-C", self.origin, "show", wip + ":revoke.txt"))
        self.assertIn("uncommitted changes", md)
        self.assertIn(f"git cherry-pick --no-commit {wip[:12]}", md)
        # The kept worktree is untouched apart from being detached at the same commit.
        self.assertEqual(self.git("-C", kept, "rev-parse", "--abbrev-ref", "HEAD"), "HEAD")
        self.assertEqual(self.git("-C", kept, "rev-parse", "HEAD"), self.pr_head)
        self.assertEqual(self.git("-C", kept, "status", "--porcelain"), index_before)

    def test_a_failed_keep_push_falls_back_and_releases_the_approval(self):
        self.github(pr=self.pr())
        self.refuse_keep_refs()
        tip = self.local_commit("main")
        self.run_task(pr=7)
        md = self.outcome("done", TID)
        self.assertIn("- status: failed", md)
        self.assertIn("- approval: not used up", md)
        self.assertIsNone(self.prompt())
        self.assertEqual(self.git("-C", self.repo, "rev-parse", PR_BRANCH), tip)   # never reset
        self.assertEqual(self.keep_refs(), {})

    def test_the_keep_push_is_never_forced(self):
        """An existing keep ref of the same name at another commit is never overwritten."""
        self.github(pr=self.pr())
        tip = self.local_commit("main")
        ref = f"refs/heads/keep/{PR_BRANCH}-{tip[:12]}"
        self.git("-C", self.origin, "update-ref", ref, self.pr_head)
        self.run_task(pr=7)
        md = self.outcome("done", TID)
        self.assertIn("- status: failed", md)
        self.assertEqual(self.git("-C", self.origin, "rev-parse", ref), self.pr_head)   # untouched
        self.assertEqual(self.git("-C", self.repo, "rev-parse", PR_BRANCH), tip)
        with open(os.path.join(REPO, "worker", "dispatch.py")) as fh:
            src = fh.read()
        body = src[src.index("def recover_earlier"):src.index("def recovery_text")]
        self.assertNotIn('"--force', body)                                  # no forcing flag in the code
        self.assertNotIn('"+', body)                                        # and no +refspec

    def test_a_secret_in_the_earlier_work_is_not_pushed(self):
        self.github(pr=self.pr())
        self.git("-C", self.repo, "fetch", "-q", "origin", f"{PR_BRANCH}:{PR_BRANCH}")
        kept = os.path.join(self.work_dir, ".wk-worktrees", "wallet", "T20261120000000-aaaaaa")
        self.git("-C", self.repo, "worktree", "add", "-q", kept, PR_BRANCH)
        secret = "gh" + "p_" + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv1Wx2"
        with open(os.path.join(kept, "conf.txt"), "w") as fh:
            fh.write("token: " + secret + "\n")
        with open(os.path.join(kept, "revoke.txt"), "a") as fh:     # a tracked change too: the keep-ref path
            fh.write("edited\n")                                    # (untracked-only leftovers are moved aside)
        self.run_task(pr=7)
        md = self.outcome("done", TID)
        self.assertIn("- status: failed", md)
        self.assertIn("looks like a secret", md)
        self.assertNotIn(secret, md)
        self.assertEqual(self.keep_refs(), {})
        self.assertEqual(self.git("-C", kept, "rev-parse", "--abbrev-ref", "HEAD"), PR_BRANCH)   # untouched
