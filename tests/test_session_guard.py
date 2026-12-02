"""Deletion guardrail hook: what it blocks on unpushed content and lets through otherwise."""
import os, subprocess, unittest

from test_session_fixture import GuardCase, sh


class DeletePatterns(GuardCase):
    def setUp(self):
        super().setUp()
        self.write(self.repo, "new.txt", "draft\n")                    # untracked, not ignored

    def test_rm_untracked_blocked_tracked_clean_and_ignored_allowed(self):
        self.assertDenied("rm new.txt", contains="new.txt")
        self.assertAllowed("rm a.txt")                                 # content is in pushed HEAD
        self.assertAllowed("rm -rf build")                             # ignored
        self.assertAllowed("rm -f does-not-exist.txt")

    def test_modified_tracked_file_blocked(self):
        self.write(self.repo, "a.txt", "changed\n")
        self.assertDenied("rm a.txt")
        self.assertDenied("unlink a.txt")
        self.assertDenied("shred -u a.txt")
        self.assertDenied("truncate -s 0 a.txt")

    def test_staged_change_blocked(self):
        self.write(self.repo, "staged.txt", "x\n")
        sh("git", "add", "staged.txt", cwd=self.repo)
        self.assertDenied("rm staged.txt")

    def test_whole_repo_and_parent(self):
        self.assertDenied("rm -rf .")
        self.assertDenied(f"rm -rf {self.repo}")
        self.assertDenied(f"rm -rf {self.work_dir}")
        os.remove(os.path.join(self.repo, "new.txt"))
        self.assertAllowed(f"rm -rf {self.repo}")                       # everything pushed

    def test_repo_level_state(self):
        os.remove(os.path.join(self.repo, "new.txt"))
        sh("git", "branch", "local-only", cwd=self.repo)                # no upstream
        self.assertDenied(f"rm -rf {self.repo}", contains="no upstream")
        sh("git", "branch", "-D", "local-only", cwd=self.repo)
        self.write(self.repo, "a.txt", "x\n")
        sh("git", "stash", cwd=self.repo)
        self.assertDenied(f"rm -rf {self.repo}/.git", contains="stash")

    def test_outside_git_repo_is_unpushed(self):
        self.write(self.work_dir, "notes/loose.md", "hi\n")
        self.assertDenied("rm -rf notes", cwd=self.work_dir)
        self.assertDenied(f"rm {self.work_dir}/notes/loose.md")

    def test_outside_protected_roots_allowed(self):
        p = self.write(self.base, "elsewhere/x.txt", "x\n")
        self.assertAllowed(f"rm {p}")

    def test_redirect_overwrite(self):
        self.assertDenied("echo hi > new.txt")
        self.assertDenied("cat a.txt >| new.txt")
        self.assertAllowed("echo hi >> new.txt")
        self.assertAllowed("echo hi > fresh.txt")                      # did not exist
        self.assertAllowed("echo hi > a.txt")                          # clean tracked
        self.assertAllowed("ls 2>&1 >/dev/null")

    def test_mv_cp_overwrite(self):
        self.write(self.repo, "other.txt", "o\n")
        self.assertDenied("mv other.txt new.txt")
        self.assertDenied("cp a.txt new.txt")
        self.assertAllowed("cp -n a.txt new.txt")
        self.assertAllowed("cp new.txt copy.txt")
        self.assertAllowed("mv new.txt renamed.txt")                   # stays in the repo
        self.assertDenied(f"mv new.txt {self.base}/")                  # leaves the protected tree
        self.assertDenied("ln -sf a.txt new.txt")
        self.assertDenied("dd if=/dev/zero of=new.txt count=1")
        self.assertDenied("echo x | tee new.txt")
        self.assertAllowed("echo x | tee -a new.txt")
        self.assertDenied("sed -i s/draft/x/ new.txt")
        self.assertAllowed("sed s/draft/x/ new.txt")

    def test_agent_home_is_protected(self):
        p = self.write(self.agent, "reports.jsonl", "{}\n")
        self.assertDenied(f"rm {p}")


class GitPatterns(GuardCase):
    def test_clean(self):
        self.assertAllowed("git clean -fd")                            # nothing untracked
        self.write(self.repo, "new.txt", "x\n")
        self.assertDenied("git clean -fd", contains="new.txt")
        self.assertDenied("git clean -fdx")
        self.assertAllowed("git clean -fdX")                            # ignored only
        self.assertAllowed("git clean -n")

    def test_reset_checkout_restore(self):
        self.assertAllowed("git reset --hard")
        self.write(self.repo, "a.txt", "changed\n")
        self.assertDenied("git reset --hard")
        self.assertDenied("git reset --keep HEAD")
        self.assertDenied("git checkout -- a.txt")
        self.assertDenied("git checkout .")
        self.assertDenied("git restore a.txt")
        self.assertAllowed("git restore --staged a.txt")
        self.assertDenied("git checkout -f main")
        self.assertAllowed("git status && git diff")

    def test_unpushed_commits(self):
        self.write(self.repo, "b.txt", "b\n")
        sh("git", "add", "b.txt", cwd=self.repo)
        sh("git", "commit", "-qm", "local", cwd=self.repo)
        self.assertDenied("git reset --hard HEAD~1")
        self.assertDenied("git reset HEAD~1")                           # mixed: still drops a commit from the branch
        self.assertDenied("git commit --amend -m x")
        self.assertDenied("git rebase -i HEAD~1")
        sh("git", "push", "-q", cwd=self.repo)
        self.assertAllowed("git commit --amend -m x")
        self.assertAllowed("git reset --hard HEAD~1")

    def test_stash_and_branch(self):
        self.assertAllowed("git stash drop")                            # no stash: nothing to lose
        self.write(self.repo, "a.txt", "changed\n")
        sh("git", "stash", cwd=self.repo)
        self.assertDenied("git stash drop")
        self.assertDenied("git stash clear")
        self.assertAllowed("git stash list")
        sh("git", "branch", "topic", cwd=self.repo)
        self.assertDenied("git branch -D topic", contains="no upstream")
        sh("git", "push", "-q", "-u", "origin", "topic", cwd=self.repo)
        self.assertAllowed("git branch -d topic")

    def test_push_force_and_delete(self):
        for c in ("git push --force", "git push -f origin main", "git push --force-with-lease",
                  "git push origin --delete main", "git push origin :main", "git push origin +main"):
            self.assertDenied(c)
        self.assertAllowed("git push origin main")

    def test_history_maintenance(self):
        self.assertDenied("git filter-branch --tree-filter true HEAD")
        self.assertDenied("git reflog expire --expire=now --all")
        self.assertDenied("git gc --prune=now")
        self.assertAllowed("git gc")

    def test_worktree_remove_and_alias(self):
        wt = os.path.join(self.work_dir, "wt")
        sh("git", "worktree", "add", "-q", "-b", "wtb", wt, cwd=self.repo)
        self.write(wt, "w.txt", "w\n")
        self.assertDenied(f"git worktree remove --force {wt}")
        sh("git", "config", "alias.nuke", "!rm -rf new.txt", cwd=self.repo)
        self.write(self.repo, "new.txt", "x\n")
        self.assertDenied("git nuke")
        self.assertDenied("git -c alias.zap='!rm new.txt' zap")

    def test_git_dash_C(self):
        self.write(self.repo, "new.txt", "x\n")
        self.assertDenied(f"git -C {self.repo} clean -fd", cwd=self.work_dir)


class Parsing(GuardCase):
    def setUp(self):
        super().setUp()
        self.write(self.repo, "new.txt", "draft\n")

    def test_chains_and_subshells(self):
        self.assertDenied("ls && rm new.txt")
        self.assertDenied("true; rm new.txt")
        self.assertDenied("false || rm new.txt")
        self.assertDenied("(cd . && rm new.txt)")
        self.assertDenied("{ rm new.txt; }")
        self.assertDenied("echo $(rm new.txt)")
        self.assertDenied("echo `rm new.txt`")
        self.assertDenied("if true; then rm new.txt; fi")
        self.assertDenied(f"cd {self.work_dir} && rm r/new.txt", cwd=self.base)
        self.assertDenied("sudo -n rm new.txt")
        self.assertDenied("FOO=1 nice -n 5 timeout 10 rm new.txt")

    def test_shell_strings(self):
        self.assertDenied("bash -c 'rm new.txt'")
        self.assertDenied('sh -c "cd . && rm -f new.txt"')
        self.assertDenied("bash <<'EOF'\nrm new.txt\nEOF")

    def test_xargs_and_find(self):
        self.assertDenied("ls | xargs rm", contains="xargs")
        self.assertAllowed("ls | xargs grep draft")
        self.assertDenied("find . -name '*.txt' -delete")
        self.assertDenied("find . -name '*.txt' -exec rm {} +")
        self.assertAllowed("find build -name '*.o' -delete")            # ignored tree only
        self.assertAllowed("find build -exec rm {} \\;")
        self.assertAllowed("find . -name '*.txt'")

    def test_globs_expand(self):
        self.assertDenied("rm *.txt")                                   # matches new.txt
        self.assertAllowed("rm build/*.o")

    def test_fail_closed(self):
        self.assertDenied("rm $FILE", contains="variable")
        self.assertDenied("rm \"$(cat list)\"")
        self.assertDenied("rm 'unterminated", contains="cannot tell")
        self.assertDenied("rm {a,new}.txt")
        self.assertDenied("python3 -c 'import os; os.remove(\"new.txt\")'", contains="python3")
        self.assertDenied("perl -e 'unlink \"new.txt\"'")
        self.assertDenied("node -e 'require(\"fs\").unlinkSync(\"new.txt\")'")
        self.assertDenied("python3 - <<'EOF'\nimport shutil; shutil.rmtree('x')\nEOF")
        self.assertDenied("cat x.sh | bash")
        self.assertDenied("$CMD new.txt")

    def test_agent_written_scripts_are_inspected(self):
        self.write(self.repo, "wipe.sh", "#!/bin/bash\nrm -rf new.txt\n")
        self.write(self.repo, "wipe.py", "import os\nos.remove('new.txt')\n")
        self.write(self.repo, "ok.py", "print('hi')\n")
        self.assertDenied("bash wipe.sh")
        self.assertDenied("python3 wipe.py")
        self.assertAllowed("python3 ok.py")
        os.chmod(os.path.join(self.repo, "wipe.sh"), 0o755)
        self.assertDenied("./wipe.sh")

    def test_read_only_and_harmless(self):
        for c in ("ls -la", "cat a.txt | grep line | wc -l", "git log --oneline -5", "git status",
                  "python3 -c 'print(1)'", "echo '$(rm new.txt)'", "grep -r 'rm -rf' .",
                  "make test", "python3 ~/.signal-agent/send.py 'rm new.txt is a phrase' --to owner"):
            self.assertAllowed(c)

    def test_monitor_tool_is_guarded(self):
        d, _ = self.hook("Monitor", {"command": "rm new.txt", "description": "x"})
        self.assertEqual(d, "deny")
        d, _ = self.hook("Monitor", {"command": "bash watch.sh", "description": "x"})
        self.assertEqual(d, "allow")

    def test_audit_log(self):
        self.bash("rm new.txt")
        self.bash("ls")
        with open(os.path.join(self.state, "guard.log")) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn('"deny"', lines[0])
        self.assertIn('"allow"', lines[1])


class WriteEdit(GuardCase):
    def setUp(self):
        super().setUp()
        self.draft = self.write(self.repo, "draft.md", "".join(f"para {i}\n" for i in range(20)))

    def test_write(self):
        d, _ = self.hook("Write", {"file_path": self.draft, "content": "para 0\n"})
        self.assertEqual(d, "deny")                                    # 19 of 20 lines lost
        d, _ = self.hook("Write", {"file_path": self.draft, "content": "".join(f"para {i}\n" for i in range(18))})
        self.assertEqual(d, "allow")                                   # 2 lines lost: under threshold
        d, _ = self.hook("Write", {"file_path": self.draft, "content": ""})
        self.assertEqual(d, "deny")
        d, _ = self.hook("Write", {"file_path": os.path.join(self.repo, "a.txt"), "content": ""})
        self.assertEqual(d, "allow")                                   # clean tracked: recoverable
        d, _ = self.hook("Write", {"file_path": os.path.join(self.repo, "brand-new.md"), "content": "x"})
        self.assertEqual(d, "allow")

    def test_edit(self):
        old = "".join(f"para {i}\n" for i in range(10))
        d, why = self.hook("Edit", {"file_path": self.draft, "old_string": old, "new_string": ""})
        self.assertEqual(d, "deny")                                    # 10 lines dropped > 8
        self.assertIn("drops 10", why)
        small = "".join(f"para {i}\n" for i in range(8))
        d, _ = self.hook("Edit", {"file_path": self.draft, "old_string": small, "new_string": "summary\n"})
        self.assertEqual(d, "allow")
        d, _ = self.hook("Edit", {"file_path": self.draft, "old_string": old, "new_string": old.upper()[:0] + old + "more\n"})
        self.assertEqual(d, "allow")

    def test_notebook_delete_cell(self):
        import json
        nb = {"cells": [{"id": "c1", "cell_type": "code", "source": [f"x{i} = {i}\n" for i in range(12)]}],
              "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
        p = self.write(self.repo, "n.ipynb", json.dumps(nb))
        d, _ = self.hook("NotebookEdit", {"notebook_path": p, "cell_id": "c1", "edit_mode": "delete", "new_source": ""})
        self.assertEqual(d, "deny")
        d, _ = self.hook("NotebookEdit", {"notebook_path": p, "cell_id": "c1", "edit_mode": "insert", "new_source": "y"})
        self.assertEqual(d, "allow")


if __name__ == "__main__":
    unittest.main()
