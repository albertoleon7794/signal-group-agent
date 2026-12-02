"""Commit-message hygiene (harness 1130, batch B2; findings 14d, 16, 16b, 24, 31, 32):
  - worker/hooks/msgcheck.py's rules: no '#' comment lines or Conflicts: block, no line starting with a git
    header word, the worker's Signed-off-by: in the final trailer block, no sign-off for anyone else; the
    cleanup git will apply; the message repair;
  - the worker's commit-msg hook under a real git: a conflicted merge committed with --no-edit is refused,
    the message-file recipe (-F ... --cleanup=strip) passes, a hand-typed sign-off with another address is
    refused, a header-word line is refused, and a missing checker fails closed;
  - the push guard (block-publish.py) runs the same rules on every commit a push would publish, and refuses
    a header-word line in gh pr create/edit titles and bodies;
  - the dispatcher: the same-tree repair of a bad message (MESSAGE REPAIRED), its lease failing when the head
    moved, and the header-word check of a PR's title and body before an enqueue."""
import os, shutil, subprocess, sys, tempfile, unittest

from common import REPO
import test_worker_signoff as tws
import test_worker_signoff_check as twsc
from test_worker_merge_signoff import SignoffStubs
from test_worker_merge import view

HAVE_KEYGEN, WORKER = twsc.HAVE_KEYGEN, twsc.WORKER

sys.path.insert(0, os.path.join(REPO, "worker", "hooks"))
sys.path.insert(0, os.path.join(REPO, "worker"))
import msgcheck  # noqa: E402
import signoff  # noqa: E402

HOOK_SRC = os.path.join(REPO, "worker", "githooks", "hook")
MSGCHECK_SRC = os.path.join(REPO, "worker", "hooks", "msgcheck.py")
ME = "Bot Dev <bot@example.org>"


class Rules(unittest.TestCase):
    def test_clean_message_passes(self):
        for text in ("Fix it\n\nSigned-off-by: " + ME + "\n",
                     "Fix it\n\nBody, #1234 and ## Notes are fine mid-body.\n\nRefs: #12\nSigned-off-by: " + ME + "\n",
                     "Merge origin/main into worker/x\n\nResolved a.ts\n\nSigned-off-by: " + ME + "\nCo-authored-by: A <a@x>\n"):
            with self.subTest(text=text):
                self.assertEqual(msgcheck.problems(text, "bot@example.org"), [])

    def test_conflicts_block_after_the_signoff(self):
        text = "Merge branch 'main'\n\nSigned-off-by: " + ME + "\n\n# Conflicts:\n#\ta.ts\n"
        found = msgcheck.problems(text, "bot@example.org")
        self.assertTrue(any("Conflicts" in f for f in found), found)
        self.assertTrue(any("'#'" in f for f in found), found)
        self.assertTrue(any("final trailer block" in f for f in found), found)
        self.assertTrue(msgcheck.problems("Merge\n\nConflicts:\n\ta.ts\n\nSigned-off-by: " + ME + "\n",
                                          "bot@example.org"))                       # older git, uncommented

    def test_header_words(self):
        for w in msgcheck.HEADER_WORDS:
            with self.subTest(word=w):
                self.assertTrue(msgcheck.problems(f"x\n\n{w} something\n\nSigned-off-by: {ME}\n", "bot@example.org"))
                self.assertTrue(msgcheck.text_problems(f"Body\n{w} x"))
        for ok in ("x\n\nparents are fine\nTree shaking\n  author indented\n\nSigned-off-by: " + ME + "\n",):
            self.assertEqual(msgcheck.problems(ok, "bot@example.org"), [])
        self.assertEqual(msgcheck.text_problems("The tree-shaking fix\n\nauthored by the worker"), [])

    def test_signoff_identity(self):
        other = "x\n\nSigned-off-by: Bot Dev <code@example.org>\nSigned-off-by: " + ME + "\n"
        self.assertTrue(any("code@example.org" in f for f in msgcheck.problems(other, "bot@example.org")))
        cherry = "x\n\nSigned-off-by: Alice <alice@example.org>\nSigned-off-by: " + ME + "\n"
        self.assertEqual(msgcheck.problems(cherry, "bot@example.org", ["alice@example.org"]), [])   # its author

    def test_cleanup_mode(self):
        raw = "m\n\n# Conflicts:\n#\ta\n"
        self.assertEqual(msgcheck.cleanup_mode(["git", "commit", "-F", "m", "--cleanup=strip"], "", raw), "strip")
        self.assertEqual(msgcheck.cleanup_mode(["git", "commit", "--cleanup", "verbatim"], "strip", raw), "verbatim")
        self.assertEqual(msgcheck.cleanup_mode(["git", "commit", "--no-edit"], "", raw), "whitespace")
        self.assertEqual(msgcheck.cleanup_mode([], "strip", raw), "strip")
        tmpl = raw + "# Please enter the commit message for your changes. Lines starting\n# with '#' will be ignored.\n"
        self.assertEqual(msgcheck.cleanup_mode(["git", "commit"], "", tmpl), "strip")
        self.assertEqual(msgcheck.cleaned(raw, "strip"), "m\n")

    def test_repair_message(self):
        bad = ("Merge branch 'main'\n\nparent PR merged first\nSigned-off-by: Bot Dev <code@example.org>\n\n"
               "Signed-off-by: " + ME + "\n\n# Conflicts:\n#\ta.ts\n#\tb.ts\n")
        fixed = msgcheck.repair_message(bad, ME)
        self.assertEqual(fixed, "Merge branch 'main'\n\n  parent PR merged first\n\nSigned-off-by: " + ME + "\n")
        self.assertEqual(msgcheck.problems(fixed, "bot@example.org"), [])
        self.assertEqual(msgcheck.repair_message("x\n\nRefs: #1\n", ME), "x\n\nRefs: #1\nSigned-off-by: " + ME + "\n")


def _git(cwd, *args, env=None, check=True):
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, env=env, check=check)


class Hook(unittest.TestCase):
    """The real commit-msg hook with msgcheck.py beside it, as start.sh lays them out."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="msg-hook-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.hooks = os.path.join(self.tmp, "git-hooks")
        os.makedirs(self.hooks)
        shutil.copy(HOOK_SRC, os.path.join(self.hooks, "commit-msg"))
        os.chmod(os.path.join(self.hooks, "commit-msg"), 0o555)
        shutil.copy(MSGCHECK_SRC, os.path.join(self.hooks, "msgcheck.py"))
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        self.env = {"HOME": self.tmp, "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_NOSYSTEM": "1",
                    "LANG": "C", "GIT_CONFIG_COUNT": "4",
                    "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": self.hooks,
                    "GIT_CONFIG_KEY_1": "user.name", "GIT_CONFIG_VALUE_1": "Bot Dev",
                    "GIT_CONFIG_KEY_2": "user.email", "GIT_CONFIG_VALUE_2": "bot@example.org",
                    "GIT_CONFIG_KEY_3": "init.defaultBranch", "GIT_CONFIG_VALUE_3": "main"}
        _git(self.repo, "init", "-q", env=self.env)

    def g(self, *args, check=True, **env):
        return _git(self.repo, *args, env=dict(self.env, **env), check=check)

    def write(self, name, text):
        with open(os.path.join(self.repo, name), "w") as fh:
            fh.write(text)
        self.g("add", name)

    def conflicted_merge(self):
        self.write("a", "base\n")
        self.g("commit", "-q", "-s", "-m", "base")
        self.g("switch", "-q", "-c", "side")
        self.write("a", "side\n")
        self.g("commit", "-q", "-s", "-m", "side")
        self.g("switch", "-q", "main")
        self.write("a", "main\n")
        self.g("commit", "-q", "-s", "-m", "main")
        self.assertNotEqual(self.g("merge", "-q", "--no-ff", "--signoff", "side", check=False).returncode, 0)
        self.write("a", "resolved\n")

    def head_msg(self):
        return self.g("log", "-1", "--format=%B").stdout

    def test_conflicted_merge_with_no_edit_is_refused(self):
        self.conflicted_merge()
        for args in (["--no-edit"], ["-s", "--no-edit"]):
            with self.subTest(args=args):
                r = self.g("commit", "-q", *args, check=False)
                self.assertNotEqual(r.returncode, 0)                    # without -s: git drops --signoff
                self.assertIn("--cleanup=strip", r.stderr)
                if "-s" in args:
                    self.assertIn("Conflicts", r.stderr)
        self.assertIn("main", self.head_msg())                             # nothing was committed

    def test_message_file_with_cleanup_strip_passes(self):
        self.conflicted_merge()
        msg = os.path.join(self.tmp, "merge-msg")
        with open(msg, "w") as fh:
            fh.write("Merge side into main\n\nResolved a by hand.\n\n# Conflicts:\n#\ta\n")   # stripped by git
        self.g("commit", "-q", "-s", "-F", msg, "--cleanup=strip")
        text = self.head_msg()
        self.assertNotIn("#", text)
        self.assertEqual(text.strip().splitlines()[-1], "Signed-off-by: " + ME)

    def test_editor_commit_is_judged_after_strip(self):
        self.conflicted_merge()
        self.g("commit", "-q", "-s", GIT_EDITOR="true")                   # git strips its template and the block
        self.assertNotIn("#", self.head_msg())

    def test_typed_signoff_with_another_address_is_refused(self):
        self.write("b", "1\n")
        r = self.g("commit", "-q", "-s", "-m", "x\n\nSigned-off-by: Bot Dev <code@example.org>", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("code@example.org", r.stderr)

    def test_header_word_line_is_refused(self):
        self.write("b", "1\n")
        r = self.g("commit", "-q", "-s", "-m", "x\n\nparent PR #3 merged first", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("header word", r.stderr)
        self.g("commit", "-q", "-s", "-m", "x\n\nThe parent PR #3 merged first")

    def test_missing_checker_fails_closed(self):
        os.remove(os.path.join(self.hooks, "msgcheck.py"))
        self.write("b", "1\n")
        r = self.g("commit", "-q", "-s", "-m", "x", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("missing", r.stderr)


class PushGuard(tws.SignoffGuard):
    def test_conflicts_block_blocks_the_push(self):
        with open(os.path.join(self.wt, "f.txt"), "a") as fh:
            fh.write("x\n")
        self.git("-C", self.wt, "add", "f.txt")
        self.git("-C", self.wt, "commit", "-q", "-m",
                 "Merge it\n\nSigned-off-by: T <t@x>\n\n# Conflicts:\n#\tf.txt", "--cleanup=verbatim")
        why = self.h("git push") or ""
        self.assertIn("bad message", why)
        self.assertIn("Conflicts", why)
        self.assertIn("--cleanup=strip", why)

    def test_header_word_and_foreign_signoff_block_the_push(self):
        self.commit("Fine", True)
        with open(os.path.join(self.wt, "g.txt"), "w") as fh:
            fh.write("y\n")
        self.git("-C", self.wt, "add", "g.txt")
        self.git("-C", self.wt, "commit", "-q", "-s", "-m", "x\n\ncommitter note\n\nSigned-off-by: T <other@x>")
        why = self.h("git push") or ""
        self.assertIn("header word", why)
        self.assertIn("other@x", why)

    def test_the_recipe_is_allowed_at_the_command(self):
        for cmd in ('git commit -S -s -F "$TMPDIR/merge-msg" --cleanup=strip',
                    'git commit --amend -S -s -F "$TMPDIR/msg" --cleanup=strip'):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd))

    def test_clean_messages_push(self):
        self.commit("One", True)
        self.assertIsNone(self.h("git push"))

    def test_gh_pr_create_and_edit_refuse_header_words(self):
        body = os.path.join(self.wt, "body.md")
        with open(body, "w") as fh:
            fh.write("Summary\n\ntree shaking fix\n")
        for cmd in ("gh pr create --title 'parent fix' --body x", "gh pr create --title t --body-file body.md",
                    "gh pr create --title t --body \"$(printf 'a\\nauthor x')\"\nauthor x"):
            with self.subTest(cmd=cmd):
                self.assertIn("header word", self.h(cmd) or "", cmd)
        self.assertIn("header word", self.h("gh pr edit 7 --body-file body.md", pr="7") or "")
        self.assertNotIn("header word", self.h("gh pr create --title 'Tree-shaking fix' --body 'the parent PR'") or "")


@unittest.skipUnless(HAVE_KEYGEN, "needs ssh-keygen")
class MessageRepair(twsc.OncePerSha):
    def test_bad_message_is_repaired_with_the_same_tree(self):
        self.r.git("commit", "-q", "--amend", "-S", "--cleanup=verbatim", "-m",
                   "work\n\nSigned-off-by: " + WORKER + "\n\n# Conflicts:\n#\tb.txt\n")
        self.head = self.r.sha("HEAD")
        self.r.git("push", "-q", "-f", self.origin, "worker/x")
        new = self.d.signoff_fix("wallet", self.ctx(), "workeracct", "test")
        self.assertEqual(self.r.git("--git-dir", self.origin, "rev-parse", "worker/x").stdout.strip(), new)
        self.assertEqual(self.r.sha(new + "^{tree}"), self.r.sha(self.head + "^{tree}"))
        self.assertNotIn("#", self.r.out("log", "-1", "--format=%B", new))
        self.assertIn("MESSAGE REPAIRED", self.events("upkeep")[-1]["text"])

    def test_lease_fails_when_the_head_moved(self):
        ctx = self.ctx()
        moved = self.r.commit("c.txt", "c\n", "someone pushed meanwhile", who=WORKER)
        self.r.git("push", "-q", self.origin, "worker/x")
        with self.assertRaisesRegex(self.d.SignoffRefused, "leased to"):
            self.d.signoff_fix("wallet", ctx, "workeracct", "test")
        self.assertEqual(self.r.git("--git-dir", self.origin, "rev-parse", "worker/x").stdout.strip(), moved)
        self.assertIn("SIGNOFF REFUSED", self.events("upkeep")[-1]["text"])


class EnqueueText(SignoffStubs):
    def test_enqueue_refused_on_a_header_word_body(self):
        self.bad = set()
        self.queue_on = True
        self.views = {7: [view(7, mergeStateStatus="BLOCKED", body="Summary\ncommitter see below")]}
        bid = self.train([7])
        self.step()
        self.assertEqual(self.enqueue_calls(), [])
        p = self.rec(bid)["parts"][0]
        self.assertEqual(p["state"], "refused")
        self.assertIn("header word", p["reason"])

    def test_clean_body_enqueues(self):
        self.bad = set()
        self.queue_on = True
        self.views = {7: [view(7, mergeStateStatus="BLOCKED", title="Fix the tree walk", body="The parent PR")]}
        self.train([7])
        self.step()
        self.assertEqual(len(self.enqueue_calls()), 1)


if __name__ == "__main__":
    unittest.main()
