"""The agent's session (2026-11-28): read-only git subcommands pass and every git command that writes
is refused (SAS_GIT_READONLY=1); Write/Edit may change files in place in its own notes folder
(SAS_INPLACE_ROOTS, the notes folder) and nowhere else; the session settings allow the read-only
git subcommands and keep every existing deny."""
import json, os, unittest

from test_session_fixture import GuardCase, sh

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ReadOnlyGit(GuardCase):
    def setUp(self):
        super().setUp()
        self.env["SAS_GIT_READONLY"] = "1"
        self.env["SAS_GIT_SANDBOX"] = "0"

    def test_reads_pass(self):
        for cmd in ("git grep -n line", "git grep -n line HEAD -- a.txt", "git show HEAD", "git show --stat HEAD",
                    "git log --oneline -5", "git ls-tree -r --name-only HEAD", "git diff HEAD~0", "git blame a.txt",
                    "git -C . log -1", "git status", "git branch -a", "git branch --list 'worker/*'", "git tag -l",
                    "git stash list", "git remote -v", "git config --get remote.origin.url", "git worktree list",
                    "git rev-parse HEAD", "git cat-file -p HEAD", "git -c color.ui=never log -1",
                    "X=$(git rev-parse HEAD) && git show $X"):
            with self.subTest(cmd=cmd):
                self.assertAllowed(cmd)

    def test_writes_are_refused(self):
        for cmd in ("git commit -m x", "git add a.txt", "git push", "git fetch", "git pull", "git checkout -b x",
                    "git switch main", "git branch newbranch", "git branch -D main", "git tag v1", "git tag -d v1",
                    "git stash", "git stash pop", "git merge main", "git rebase main", "git reset HEAD",
                    "git config user.name x", "git config --unset user.name", "git remote add x /tmp/x",
                    "git worktree add ../w", "git notes add -m x", "git rm --cached a.txt", "git mv a.txt b.txt",
                    "git cherry-pick HEAD", "git apply x.patch", "git gc", "git clone /tmp/x y", "git init z",
                    "git update-ref refs/heads/x HEAD", "git -c alias.c=commit c -m x", "git frobnicate",
                    "git diff --output=out.txt", "git log --output out.txt", "git show --ext-diff HEAD",
                    "git grep -O vi line", "git grep --open-files-in-pager=vi line",
                    "git -c core.pager='rm -rf /' log", "git -c diff.external=x diff", "git --exec-path=/tmp log",
                    "git -p log", "GIT_PAGER=sh git log", "GIT_EXTERNAL_DIFF=x git diff"):
            with self.subTest(cmd=cmd):
                self.assertDenied(cmd, contains="may only read with git")

    def test_repo_alias_is_checked_as_what_it_expands_to(self):
        sh("git", "config", "alias.lg", "log --oneline", cwd=self.repo)
        sh("git", "config", "alias.ci", "commit", cwd=self.repo)
        self.assertAllowed("git lg -3")
        self.assertDenied("git ci -m x", contains="may only read with git")

    def test_without_the_mode_git_is_as_before(self):
        self.env.pop("SAS_GIT_READONLY")
        self.assertAllowed("git commit -m x")
        self.assertAllowed("git fetch")


class OutputOverwrite(GuardCase):
    def test_output_onto_an_unpushed_file_is_a_deletion_everywhere(self):
        self.write(self.repo, "notes.md", "draft\n")
        for cmd in ("git diff --output=notes.md", "git log --output notes.md -1"):
            with self.subTest(cmd=cmd):
                self.assertDenied(cmd)
        self.assertAllowed("git diff --output=new-file.txt")


class InPlaceEdits(GuardCase):
    def setUp(self):
        super().setUp()
        self.bot = os.path.join(self.base, "scratch", "agent_notes")
        os.makedirs(self.bot)
        self.env["SAS_PROTECT_ROOTS"] += ":" + self.bot
        self.env["SAS_INPLACE_ROOTS"] = self.bot
        self.text = "".join(f"para {i}\n" for i in range(30))
        self.notes = self.write(self.bot, "2026-11-28-notes.md", self.text)
        self.elsewhere = self.write(self.repo, "draft.md", self.text)
        self.datafile = self.write(self.data, "HANDOFF.md", self.text)

    def edit(self, path):
        return self.hook("Edit", {"file_path": path, "old_string": self.text, "new_string": "summary\n"})[0]

    def test_in_place_edits_only_in_the_notes_folder(self):
        self.assertEqual(self.edit(self.notes), "allow")
        self.assertEqual(self.hook("Write", {"file_path": self.notes, "content": "short\n"})[0], "allow")
        self.assertEqual(self.edit(self.elsewhere), "deny")          # work_dir: unchanged
        self.assertEqual(self.edit(self.datafile), "deny")           # the data dir: unchanged
        self.assertEqual(self.hook("Write", {"file_path": self.datafile, "content": "x\n"})[0], "deny")

    def test_a_symlink_out_of_the_folder_does_not_count(self):
        link = os.path.join(self.bot, "link.md")
        os.symlink(self.elsewhere, link)
        self.assertEqual(self.edit(link), "deny")

    def test_deleting_there_is_still_guarded(self):
        self.assertDenied(f"rm {self.notes}")
        self.assertDenied(f"echo x > {self.notes}")

    def test_without_the_setting_the_folder_is_guarded(self):
        self.env.pop("SAS_INPLACE_ROOTS")
        self.assertEqual(self.edit(self.notes), "deny")

    def test_a_root_that_holds_a_protected_root_is_ignored(self):
        self.env["SAS_INPLACE_ROOTS"] = self.base
        self.assertEqual(self.edit(self.elsewhere), "deny")


class SessionSettings(unittest.TestCase):
    def test_template(self):
        with open(os.path.join(REPO_DIR, "session", "settings.json.template")) as fh:
            t = json.load(fh)
        allow, deny = t["permissions"]["allow"], t["permissions"]["deny"]
        for sub in ("grep", "show", "log", "ls-tree", "diff", "blame"):
            self.assertIn(f"Bash(git {sub}:*)", allow)
        self.assertFalse([a for a in allow if a.startswith("Bash(git ") and a.split()[1].rstrip(":*)") not in
                          ("grep", "show", "log", "ls-tree", "diff", "blame")])
        for d in ("WebFetch", "WebSearch", "Read(/@CLAUDE_DIR@/**)", "Edit(/@CLAUDE_DIR@/**)", "Edit(/@AGENT_HOME@/**)",
                  "Read(/@SRV_CONFIG_ROOT@/**)", "Edit(/@SRV_CONFIG_ROOT@/**)"):
            self.assertIn(d, deny)
        self.assertEqual(t["sandbox"]["network"]["allowedDomains"], [])
        cmd = t["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertIn("SAS_GIT_READONLY=@GIT_READONLY@", cmd)   # 1 with the session hardening, 0 without (launch.sh)
        self.assertIn("SAS_INPLACE_ROOTS=@INPLACE_ROOTS@", cmd)


if __name__ == "__main__":
    unittest.main()
