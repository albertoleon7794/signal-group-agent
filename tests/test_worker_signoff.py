"""Sign-off on every commit the worker publishes, merge commits included:
  - the publishing hook refuses a git push while a commit it would publish (on the pushed ref, on no
    remote) lacks a Signed-off-by: trailer, and says how to fix it;
  - it allows the push once they are signed off, and amending an unpushed commit is never blocked,
    not even with an open PR (that rule is about pushed history);
  - every merge instruction the dispatcher writes says `git merge --no-ff -S --signoff`."""
import os, re, sys

from common import REPO
from test_worker_settings import hook
from worker_common import WorkerHome

sys.path.insert(0, os.path.join(REPO, "worker"))
import prwork  # noqa: E402


class SignoffGuard(WorkerHome):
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

    def h(self, cmd, **over):
        task = dict(branch="worker/T1-x", remote="origin", gh=self.gh, repo="acme/wallet")
        return hook(cmd, cwd=self.wt, allow_push=True, **dict(task, **over))

    def commit(self, msg, signoff, name="f.txt"):
        with open(os.path.join(self.wt, name), "a") as fh:
            fh.write(msg + "\n")
        self.git("-C", self.wt, "add", name)
        self.git("-C", self.wt, "commit", "-q", *(["-s"] if signoff else []), "-m", msg)

    def test_unsigned_off_commit_blocks_the_push(self):
        self.commit("Signed", True)
        self.commit("Not signed off", False)
        for cmd in ("git push", "git push origin worker/T1-x", "git push origin HEAD:worker/T1-x"):
            with self.subTest(cmd=cmd):
                why = self.h(cmd) or ""
                self.assertIn("lack a Signed-off-by: trailer", why)
                self.assertIn("'Not signed off'", why)
                self.assertNotIn("'Signed'", why)
                self.assertIn("git commit --amend --no-edit -s -S", why)

    def test_signed_off_commits_push(self):
        self.commit("One", True)
        self.commit("Two", True)
        self.assertIsNone(self.h("git push"))
        self.assertIsNone(self.h("git push origin worker/T1-x"))

    def test_pushed_commits_are_not_checked_again(self):
        self.commit("Old, unsigned, already on the remote", False)
        self.git("-C", self.wt, "push", "-q", "origin", "worker/T1-x")
        self.commit("New", True)
        self.assertIsNone(self.h("git push"))

    def test_older_unpushed_commit_says_how_to_redo_it(self):
        self.commit("Unsigned", False)
        self.commit("Signed", True)
        why = self.h("git push") or ""
        self.assertIn("'Unsigned'", why)
        self.assertIn("older unpushed commits", why)

    def test_unsigned_off_merge_commit_is_caught(self):
        self.git("-C", self.repo, "switch", "-q", "main")
        with open(os.path.join(self.repo, "main.txt"), "w") as fh:
            fh.write("base moved\n")
        self.git("-C", self.repo, "add", "main.txt")
        self.git("-C", self.repo, "commit", "-q", "-s", "-m", "Base moved")
        self.git("-C", self.repo, "push", "-q", "origin", "main")
        self.git("-C", self.wt, "fetch", "-q", "origin")
        self.commit("Work", True)
        self.git("-C", self.wt, "merge", "-q", "--no-ff", "--no-edit", "origin/main")
        why = self.h("git push", open_pr="1") or ""
        self.assertIn("(merge)", why)
        # Amending the unpushed merge commit is allowed with an open PR, and fixes it.
        self.assertIsNone(self.h("git commit --amend --no-edit -s -S", open_pr="1"))
        self.git("-C", self.wt, "commit", "-q", "--amend", "--no-edit", "-s")
        self.assertIsNone(self.h("git push", open_pr="1"))
        self.git("-C", self.wt, "merge", "-q", "--no-ff", "--signoff", "--no-edit", "origin/main")   # no-op
        self.assertIsNone(self.h("git merge --no-ff -S --signoff origin/main", open_pr="1"))


class MergePrompts(WorkerHome):
    def test_every_merge_instruction_signs_off(self):
        self.assertIn("git merge --no-ff -S --signoff origin/{base}", prwork.MERGE_INSTRUCTION)
        self.assertIn("--signoff", prwork.REVIEW_INSTRUCTION)
        for f in ("worker/dispatch.py", "worker/prwork.py", "worker/hooks/block-publish.py",
                  "session/first-prompt.md.template"):
            with open(os.path.join(REPO, f), encoding="utf-8") as fh:
                text = re.sub(r"\"\s*\n\s*f?\"", "", fh.read())          # join wrapped string literals
            for m in re.finditer(r"git merge --no-ff[^`]*", text):
                with self.subTest(f=f, cmd=m.group(0)[:60]):
                    self.assertIn("-S --signoff", m.group(0))
        with open(os.path.join(REPO, "worker", "dispatch.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("`git merge --no-ff -S --signoff`", src)          # the general commit rule
        self.assertIn("Signed-off-by:", src)


if __name__ == "__main__":
    import unittest
    unittest.main()
