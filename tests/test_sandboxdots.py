"""Sandbox placeholders (worker/bin/sandboxdots.py): the empty mount points the sandbox leaves in a
task worktree are not changes, for wk-build, the broker and the dispatcher; real content still is."""
import os, shutil, subprocess, sys, tempfile, unittest

from common import REPO

sys.path.insert(0, os.path.join(REPO, "worker", "bin"))
import sandboxdots as sd  # noqa: E402


class Placeholders(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sbdots-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(HOME=self.tmp, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@x",
                        GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@x")
        self.main = os.path.join(self.tmp, "main")
        self.git("init", "-q", self.main)
        self.put(os.path.join(self.main, "a.txt"), "a\n")
        os.makedirs(os.path.join(self.main, ".claude"))
        self.put(os.path.join(self.main, ".claude", "keep"), "")          # a tracked, empty file under .claude
        self.git("-C", self.main, "add", "-A")
        self.git("-C", self.main, "commit", "-q", "-m", "i")
        self.wt = os.path.join(self.tmp, "wt")
        self.git("-C", self.main, "worktree", "add", "-q", "-b", "worker/x", self.wt)

    def git(self, *a):
        return subprocess.run(["git", *a], env=self.env, capture_output=True, text=True, check=True).stdout

    def put(self, p, text):
        with open(p, "w") as fh:
            fh.write(text)

    def status(self):
        return self.git("-C", self.wt, "status", "--porcelain", "--untracked-files=normal")

    def dirty(self, mode="all"):
        return sd.dirty_lines(self.wt, env=self.env, untracked=mode)

    def placeholders(self):
        for n in (".bashrc", ".bash_profile", ".profile", ".zshrc", ".zprofile", ".gitconfig", ".gitmodules",
                  ".ripgreprc", ".mcp.json"):
            self.put(os.path.join(self.wt, n), "")
        os.makedirs(os.path.join(self.wt, ".idea"))
        os.makedirs(os.path.join(self.wt, ".vscode", "sub"))
        self.put(os.path.join(self.wt, ".claude", "settings.json"), "")
        os.makedirs(os.path.join(self.wt, ".claude", "commands"))

    def test_placeholders_are_clean_in_both_modes(self):
        self.placeholders()
        self.assertNotEqual(self.git("-C", self.wt, "status", "--porcelain"), "")   # git itself sees them
        self.assertEqual(self.dirty("all"), [])
        self.assertEqual(self.dirty("normal"), [])

    def test_real_content_still_counts(self):
        self.placeholders()
        for p, text in ((".bashrc", "echo hi\n"), (".claude/settings.json", "{}"), ("new.txt", "")):
            with self.subTest(p=p):
                self.put(os.path.join(self.wt, p), text)
                self.assertTrue(self.dirty(), p)
                if p == "new.txt":
                    os.unlink(os.path.join(self.wt, p))
                else:
                    self.put(os.path.join(self.wt, p), "")
        self.put(os.path.join(self.wt, ".vscode", "sub", "x.json"), "{}")            # nested content
        self.assertTrue(self.dirty("normal"))
        self.assertTrue(self.dirty("all"))

    def test_other_names_symlinks_and_tracked_changes_count(self):
        os.symlink("/etc/passwd", os.path.join(self.wt, ".bashrc"))
        self.assertTrue(self.dirty())
        os.unlink(os.path.join(self.wt, ".bashrc"))
        self.put(os.path.join(self.wt, ".npmrc"), "")                                # not a placeholder name
        self.assertTrue(self.dirty())
        os.unlink(os.path.join(self.wt, ".npmrc"))
        self.put(os.path.join(self.wt, "a.txt"), "")                                 # tracked, emptied
        self.assertTrue(self.dirty())

    def test_parser_edge_cases(self):
        self.assertFalse(sd.is_placeholder(self.wt, ' M .bashrc'))
        self.assertFalse(sd.is_placeholder(self.wt, '?? ".bashrc x"'))
        self.assertFalse(sd.is_placeholder(self.wt, '?? .claude/../a.txt'))
        self.assertFalse(sd.is_placeholder(self.wt, '?? .bashrc'))                   # absent: not empty

    def test_remove_placeholders_only_removes_empty_untracked_ones(self):
        self.placeholders()
        self.put(os.path.join(self.wt, ".zshrc"), "alias x=y\n")                    # real: kept
        removed = sd.remove_placeholders(self.wt, self.status())
        self.assertIn(".bashrc", removed)
        self.assertIn(".claude/settings.json", removed)         # an empty untracked file in a tracked dir
        self.assertNotIn(".zshrc", removed)
        self.assertNotIn(".claude", removed)                    # partly tracked: never removed wholesale
        self.put(os.path.join(self.wt, ".mcp.json"), "")
        os.makedirs(os.path.join(self.wt, ".claude2"))
        self.assertEqual(sd.remove_placeholders(self.wt, self.status()), [".mcp.json"])
        self.assertTrue(os.path.exists(os.path.join(self.wt, ".claude", "keep")))
        self.assertTrue(os.path.exists(os.path.join(self.wt, ".zshrc")))
        self.assertFalse(os.path.exists(os.path.join(self.wt, ".bashrc")))
        self.assertEqual(self.dirty(), ["?? .zshrc"])

    def test_git_has_no_per_worktree_exclude(self):
        """Why the checks filter instead of writing an exclude file: a linked worktree's own
        $GIT_DIR/info/exclude is not read, and the common one would also hide these names in the
        owner's checkout."""
        gd = self.git("-C", self.wt, "rev-parse", "--absolute-git-dir").strip()
        os.makedirs(os.path.join(gd, "info"), exist_ok=True)
        self.put(os.path.join(gd, "info", "exclude"), ".bashrc\n")
        self.put(os.path.join(self.wt, ".bashrc"), "x\n")
        self.assertIn(".bashrc", self.git("-C", self.wt, "status", "--porcelain"))


if __name__ == "__main__":
    unittest.main()
