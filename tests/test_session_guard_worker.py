"""Deletion guardrail, the development worker's cases: tidying its own unpushed history in its task
worktree (and only there), and running scripts without false alarms (JavaScript read with its own
rules, installed dependency code and the repository's own pushed scripts not inspected)."""
import os, unittest

from test_session_fixture import GuardCase, sh


class TaskWorktreeHistory(GuardCase):
    def setUp(self):
        super().setUp()
        self.wt = os.path.join(self.work_dir, ".wk-worktrees", "r", "T1")
        sh("git", "worktree", "add", "-q", "-b", "worker/T1-x", self.wt, cwd=self.repo)
        for i in (1, 2):
            self.write(self.wt, f"w{i}.txt", f"{i}\n")
            sh("git", "add", ".", cwd=self.wt)
            sh("git", "-c", "user.name=W", "-c", "user.email=w@x", "commit", "-qm", f"w{i}", cwd=self.wt)
        sh("git", "-c", "user.name=W", "-c", "user.email=w@x", "commit", "-q", "--allow-empty", "-m", "on main",
           cwd=self.repo)                                               # unpushed work in the owner's checkout

    TIDY = ["git commit --amend --no-edit", "git commit -s --amend -m 'Fix it'", "git reset --soft HEAD~2",
            "git rebase main", "git rebase --autosquash main",
            "GIT_SEQUENCE_EDITOR=true git rebase -i --autosquash main",
            "GIT_SEQUENCE_EDITOR=: git rebase --interactive main",
            "git push --force-with-lease", "git push --force-with-lease=worker/T1-x:abc origin worker/T1-x"]

    def task_env(self, branch="worker/T1-x", wt=None):
        self.env.update(SAS_TASK_WORKTREE=wt or self.wt, SAS_TASK_BRANCH=branch)

    def test_strict_without_the_task(self):
        for cmd in self.TIDY:
            with self.subTest(cmd=cmd):
                self.assertDenied(cmd, cwd=self.wt)

    def test_tidying_allowed_in_the_task_worktree(self):
        self.task_env()
        for cmd in self.TIDY:
            with self.subTest(cmd=cmd):
                self.assertAllowed(cmd, cwd=self.wt)

    def test_still_strict_for_other_commands_and_places(self):
        self.task_env()
        for cmd in ("git reset --hard HEAD~2", "git reset HEAD~2", "git rebase -i main",
                    "GIT_SEQUENCE_EDITOR=vim git rebase -i main", "git rebase --exec 'rm -rf x' main",
                    "git rebase -x 'make' main", "git push --force", "git push -f origin worker/T1-x",
                    "git push --force-with-lease --force origin worker/T1-x", "git push origin +worker/T1-x",
                    "git push origin :worker/T1-x", "git branch -D worker/T1-x"):
            with self.subTest(cmd=cmd):
                self.assertDenied(cmd, cwd=self.wt)
        for cmd in ("git commit --amend --no-edit", "git reset --soft HEAD~1", "git rebase origin/main",
                    "git push --force-with-lease"):
            with self.subTest(cmd=cmd):
                self.assertDenied(cmd, cwd=self.repo)                   # the owner's checkout: never

    def test_only_with_the_task_branch_checked_out(self):
        self.task_env()
        sh("git", "switch", "-q", "-c", "worker/T1-other", cwd=self.wt)
        self.assertDenied("git commit --amend --no-edit", cwd=self.wt)
        self.task_env(branch="worker/T1-main", wt=self.repo)                # a worktree outside .wk-worktrees
        sh("git", "switch", "-q", "-c", "worker/T1-main", cwd=self.repo)
        self.assertDenied("git commit --amend --no-edit", cwd=self.repo)
        self.task_env(branch="main")                                     # not a worker/ branch
        self.assertDenied("git commit --amend --no-edit", cwd=self.wt)


class Scripts(GuardCase):
    JS = ("const id = `rev-${n}`\nstore.delete(id)\nawait agents.remove(id)\ndelete cache[id]\n"
          "console.log(`done ${id}`)\nconst m = /x/.exec(s)\n")

    def test_javascript_reads_with_its_own_rules(self):
        self.write(self.work_dir, "scratch/smoke.mts", self.JS)
        self.write(self.work_dir, "scratch/smoke.cjs", self.JS)
        for cmd in ("node scratch/smoke.cjs", "npx tsx scratch/smoke.mts", "tsx scratch/smoke.mts",
                    "node --experimental-strip-types scratch/smoke.mts", "node -e 'console.log(`x ${1}`)'",
                    "node --test scratch/smoke.cjs"):
            with self.subTest(cmd=cmd):
                self.assertAllowed(cmd, cwd=self.work_dir)
        for body in ("require('fs').rmSync('x', {recursive: true})", "fs.writeFileSync(p, s)",
                     "import { rm } from 'node:fs/promises'\nawait rm(dir, {recursive: true})",
                     "const cp = require('child_process')", "execSync('rm -rf x')", "await $`rm -rf ${d}`",
                     "await fse.remove(dir)", "eval(code)", "require(name)", "await fs.promises.unlink(p)",
                     "fs.renameSync(a, b)", "Bun.write(p, s)", "const h = await fsp.open(p, 'w')"):
            with self.subTest(body=body):
                self.write(self.work_dir, "scratch/bad.mjs", body + "\n")
                self.assertDenied("node scratch/bad.mjs", cwd=self.work_dir)
        self.write(self.work_dir, "scratch/bad.py", "import os\nx = f'{1}'\nos.remove('a')\n")
        self.assertDenied("python3 scratch/bad.py", cwd=self.work_dir)       # Python keeps its rules
        self.write(self.work_dir, "scratch/tick.pl", "my $x = `ls`;\n")
        self.assertDenied("perl scratch/tick.pl", cwd=self.work_dir)         # a backtick runs a command in Perl

    def test_dependency_code_and_pushed_repo_scripts_are_not_inspected(self):
        tool = self.write(self.repo, "node_modules/eslint/bin/eslint.js",
                          "#!/usr/bin/env node\nrequire('child_process').spawn(`x`)\n")
        os.chmod(tool, 0o755)
        os.makedirs(os.path.join(self.repo, "node_modules", ".bin"))
        os.symlink("../eslint/bin/eslint.js", os.path.join(self.repo, "node_modules", ".bin", "eslint"))
        self.assertAllowed("node_modules/.bin/eslint --color packages")
        self.assertAllowed("node node_modules/eslint/bin/eslint.js packages")
        gen = "import fs from 'node:fs'\nfs.writeFileSync('ids.json', `[]`)\n"
        self.write(self.repo, "scripts/gen-testids.mjs", gen)
        self.assertDenied("node scripts/gen-testids.mjs --check")       # untracked: the agent may have written it
        sh("git", "add", "scripts", cwd=self.repo)
        sh("git", "-c", "user.name=W", "-c", "user.email=w@x", "commit", "-qm", "gen", cwd=self.repo)
        self.assertDenied("node scripts/gen-testids.mjs --check")       # committed, not pushed
        sh("git", "push", "-q", "origin", "main", cwd=self.repo)
        self.assertAllowed("node scripts/gen-testids.mjs --check")      # the repository's own, pushed
        self.write(self.repo, "scripts/gen-testids.mjs", gen + "fs.rmSync('x')\n")
        self.assertDenied("node scripts/gen-testids.mjs --check")       # changed locally: inspected again


if __name__ == "__main__":
    unittest.main()
