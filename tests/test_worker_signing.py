"""Signing fixes (2026-11-29):
  - the publishing hook refuses a push while any commit it would publish (base..HEAD: on no remote-tracking
    ref but the dispatcher's keep/ refs) lacks a Signed-off-by: trailer OR a good signature (%G? == G
    against the worker's allowed_signers), for new branches, merges with two parents and restack pushes;
  - a same-tree force push (--force-with-lease=<task branch>:<full sha>) is allowed, even with an open PR,
    only when the new head's tree equals the lease sha's tree; everything else stays refused;
  - every pass instruction (review, stacked review, merge/tip merge, restack) and every prompt carries the
    signing rule;
  - the rendered settings make %G? read G for the worker's own commits from the GIT_CONFIG_* env alone,
    and name the allowed_signers file to the hook;
  - a kept worktree whose only leftovers are untracked files no longer blocks the next task: the earlier
    task's own files and build output stay, anything else is moved aside into the keep area."""
import json, os, shutil, subprocess, sys, unittest

from common import REPO
from test_worker_settings import hook
from test_worker_stage_a import PR_BRANCH, TID, StageA
from worker_common import WorkerHome

sys.path.insert(0, os.path.join(REPO, "worker"))
import prwork  # noqa: E402

HAVE_KEYGEN = bool(shutil.which("ssh-keygen"))
BR = "worker/T1-x"


def keygen(path, comment="k"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", path], check=True,
                   capture_output=True, timeout=30)
    os.chmod(path, 0o600)
    with open(path + ".pub") as fh:
        return " ".join(fh.read().split()[:2])


@unittest.skipUnless(HAVE_KEYGEN, "no ssh-keygen")
class SigningGuard(WorkerHome):
    def setUp(self):
        super().setUp()
        base = os.path.dirname(self.work_dir)
        self.origin = os.path.join(base, "origin.git")
        self.git("init", "-q", "--bare", "-b", "main", self.origin)
        self.git("-C", self.repo, "remote", "add", "origin", self.origin)
        self.git("-C", self.repo, "push", "-q", "origin", "main")       # unsigned, but on the remote
        self.wt = os.path.join(self.work_dir, ".wk-worktrees", "wallet", "T1")
        self.git("-C", self.repo, "worktree", "add", "-q", "-b", BR, self.wt)
        self.gh = os.path.join(self.bindir, "gh")
        self.gh_responses(("pr list --head worker/T1-x --state open", "0", 0))
        self.key = os.path.join(base, "worker_key")
        self.other_key = os.path.join(base, "other_key")
        pub = keygen(self.key)
        keygen(self.other_key)
        self.signers = os.path.join(base, "allowed_signers")
        with open(self.signers, "w") as fh:
            fh.write(f'worker@example.org namespaces="git" {pub}\n')

    def h(self, cmd, **over):
        task = dict(branch=BR, remote="origin", gh=self.gh, repo="acme/wallet")
        return hook(cmd, cwd=self.wt, allow_push=True, require_signed=True, allowed_signers=self.signers,
                    **dict(task, **over))

    def sgit(self, *args, key=None):
        return self.git("-c", "gpg.format=ssh", "-c", f"user.signingkey={key or self.key}", *args)

    def commit(self, msg, signoff=True, sign=True, name="f.txt", key=None, cwd=None):
        cwd = cwd or self.wt
        with open(os.path.join(cwd, name), "a") as fh:
            fh.write(msg + "\n")
        self.git("-C", cwd, "add", name)
        flags = (["-s"] if signoff else []) + (["-S"] if sign else ["--no-gpg-sign"])
        self.sgit("-C", cwd, "commit", "-q", *flags, "-m", msg, key=key)
        return self.git("-C", cwd, "rev-parse", "HEAD")

    def move_base(self):
        """main moves on the remote with someone else's commit: unsigned, not signed off."""
        self.git("-C", self.repo, "switch", "-q", "main")
        with open(os.path.join(self.repo, "main.txt"), "a") as fh:
            fh.write("base moved\n")
        self.git("-C", self.repo, "add", "main.txt")
        self.git("-C", self.repo, "commit", "-q", "-m", "Base moved (not ours)")
        self.git("-C", self.repo, "push", "-q", "origin", "main")
        self.git("-C", self.wt, "fetch", "-q", "origin")

    # ---- the pre-push check

    def test_good_commits_push(self):
        self.commit("One")
        self.commit("Two")
        for cmd in ("git push", "git push origin worker/T1-x", "git push origin HEAD:worker/T1-x"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd))

    def test_unsigned_commit_is_refused(self):
        self.commit("Good")
        self.commit("Signed off, not signed", sign=False)
        why = self.h("git push") or ""
        self.assertIn("lack a good signature", why)
        self.assertIn("'Signed off, not signed': unsigned", why)
        self.assertNotIn("'Good'", why)
        self.assertIn("git commit --amend --no-edit -s -S", why)
        self.assertIn("--force-with-lease=", why)                     # the same-tree repair is named

    def test_signed_but_not_signed_off_is_refused(self):
        self.commit("Signed, no sign-off", signoff=False)
        why = self.h("git push") or ""
        self.assertIn("lack a Signed-off-by: trailer", why)
        self.assertIn("no Signed-off-by", why)
        self.assertNotIn("lack a good signature", why)

    def test_a_key_not_in_allowed_signers_reads_u_and_is_refused(self):
        self.commit("Someone else's key", key=self.other_key)
        why = self.h("git push") or ""
        self.assertIn("not in the worker's allowed_signers", why)
        self.assertIn(self.signers, why)

    def test_without_the_allowed_signers_file_nothing_verifies(self):
        """A hook that cannot check signatures fails closed."""
        self.commit("Good")
        self.assertIn("lack a good signature", hook("git push", cwd=self.wt, allow_push=True, require_signed=True,
                                                    branch=BR, remote="origin", gh=self.gh) or "")

    def test_merge_commit_without_signoff_is_refused_and_base_commits_are_not_checked(self):
        self.commit("Work")
        self.move_base()
        self.sgit("-C", self.wt, "merge", "-q", "--no-ff", "-S", "--no-edit", "origin/main")   # no --signoff
        why = self.h("git push", open_pr="1") or ""
        self.assertIn("(merge)", why)
        self.assertIn("no Signed-off-by", why)
        self.assertNotIn("Base moved", why)                           # someone else's, already on the remote
        self.git("-C", self.wt, "reset", "-q", "--hard", "HEAD^")
        self.sgit("-C", self.wt, "merge", "-q", "--no-ff", "-S", "--signoff", "--no-edit", "origin/main")
        self.assertIsNone(self.h("git push", open_pr="1"))

    def test_an_unsigned_merge_commit_is_refused(self):
        self.commit("Work")
        self.move_base()
        self.sgit("-C", self.wt, "merge", "-q", "--no-ff", "--no-gpg-sign", "--signoff", "--no-edit", "origin/main")
        why = self.h("git push", open_pr="1") or ""
        self.assertIn("(merge)", why)
        self.assertIn("unsigned", why)

    def test_a_new_branch_checks_only_its_own_commits(self):
        """The base's commits (unsigned, on origin/main) are not the push's; the new ones are."""
        self.commit("New work")
        self.assertIsNone(self.h("git push"))
        self.commit("Unsigned new work", sign=False)
        self.assertIn("'Unsigned new work'", self.h("git push") or "")

    def test_keep_refs_on_the_remote_do_not_count_as_published(self):
        bad = self.commit("Parked earlier, unsigned", sign=False)
        self.git("-C", self.wt, "push", "-q", "origin", f"{bad}:refs/heads/keep/{BR}-{bad[:12]}")
        self.git("-C", self.wt, "fetch", "-q", "origin")               # now refs/remotes/origin/keep/...
        self.assertIn("'Parked earlier, unsigned'", self.h("git push") or "")

    def test_restack_push_checks_every_rebased_commit(self):
        self.commit("Mine")
        self.git("-C", self.wt, "push", "-q", "origin", BR)
        old = self.git("-C", self.wt, "rev-parse", "HEAD")
        self.git("-C", self.wt, "fetch", "-q", "origin")
        self.move_base()
        restack = dict(restack="1", lease_sha=old, open_pr="1")
        lease = f"git push --force-with-lease={BR}:{old}"
        self.git("-C", self.wt, "rebase", "-q", "--no-gpg-sign", "origin/main")   # rebased, unsigned
        self.assertIn("unsigned", self.h(lease, **restack) or "")
        self.sgit("-C", self.wt, "rebase", "-q", "-S", "--signoff", "origin/main")
        self.assertIsNone(self.h(lease, **restack))

    # ---- the same-tree force push

    def pushed_without_signoff(self):
        """The #1167 shape: a commit already on the PR that lacks its Signed-off-by:."""
        sha = self.commit("Pushed before the check", signoff=False)
        self.git("-C", self.wt, "push", "-q", "origin", BR)
        self.git("-C", self.wt, "fetch", "-q", "origin")
        return sha

    def test_same_tree_force_push_with_a_lease_is_allowed_with_an_open_pr(self):
        old = self.pushed_without_signoff()
        self.sgit("-C", self.wt, "commit", "-q", "--amend", "--no-edit", "-s", "-S")
        self.assertEqual(self.git("-C", self.wt, "rev-parse", "HEAD^{tree}"), self.git("-C", self.wt, "rev-parse",
                                                                                       old + "^{tree}"))
        for cmd in (f"git push --force-with-lease={BR}:{old}", f"git push --force-with-lease=refs/heads/{BR}:{old} "
                    f"origin {BR}", f"git push --force-with-lease={BR}:{old} --force-if-includes origin HEAD"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd, open_pr="1"))
        # and git really does it: the PR branch now has the signed-off commit, same tree
        env_push = self.git("-C", self.wt, "push", "-q", f"--force-with-lease={BR}:{old}", "origin", BR, check=False)
        self.assertEqual(env_push, "")
        self.assertIn("Signed-off-by:", self.git("-C", self.origin, "log", "-1", "--format=%B", BR))

    def test_a_rebase_that_repairs_sign_offs_is_allowed_with_an_open_pr(self):
        self.assertIsNone(self.h("git rebase -S --signoff origin/main", open_pr="1"))
        self.assertIsNone(self.h("git rebase --gpg-sign --signoff origin/main", open_pr="1"))
        for cmd in ("git rebase --signoff origin/main", "git rebase -S origin/main",
                    "git rebase -i -S --signoff origin/main", "git rebase -S --signoff --onto origin/x origin/main",
                    "git rebase -S --signoff --exec make origin/main"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.h(cmd, open_pr="1"), cmd)

    def test_different_tree_is_refused(self):
        old = self.pushed_without_signoff()
        with open(os.path.join(self.wt, "f.txt"), "a") as fh:
            fh.write("a real change\n")
        self.git("-C", self.wt, "add", "f.txt")
        self.sgit("-C", self.wt, "commit", "-q", "--amend", "--no-edit", "-s", "-S")
        why = self.h(f"git push --force-with-lease={BR}:{old}", open_pr="1") or ""
        self.assertIn("has an open pull request", why)
        self.assertIn("is not the remote head's tree", why)

    def test_same_tree_but_unsigned_is_refused_by_the_signing_check(self):
        old = self.pushed_without_signoff()
        self.sgit("-C", self.wt, "commit", "-q", "--amend", "--no-edit", "-s", "--no-gpg-sign")
        self.assertIn("unsigned", self.h(f"git push --force-with-lease={BR}:{old}", open_pr="1") or "")

    def test_other_forced_pushes_stay_refused(self):
        old = self.pushed_without_signoff()
        self.sgit("-C", self.wt, "commit", "-q", "--amend", "--no-edit", "-s", "-S")
        for cmd, why in (("git push --force-with-lease", "has an open pull request"),           # bare lease
                         ("git push --force-with-lease origin worker/T1-x", "has an open pull request"),
                         (f"git push --force-with-lease={BR}", "has an open pull request"),     # no sha
                         (f"git push --force-with-lease={BR}:{old[:12]}", "has an open pull request"),   # short sha
                         ("git push --force", "--force is blocked"), ("git push -f", "--force is blocked"),
                         (f"git push --force origin {BR}", "--force is blocked"),
                         (f"git push origin +{BR}", "+refspec"),
                         (f"git push --force-with-lease=worker/T2-x:{old} origin {BR}", "lease may name only"),
                         (f"git push --force-with-lease=main:{old} origin HEAD:main", "lease may name only"),
                         (f"git push --force-with-lease={BR}:{old} origin HEAD:main", "never main"),
                         (f"git push --force-with-lease={BR}:{old} origin HEAD:feature/x", "only worker/")):
            with self.subTest(cmd=cmd):
                self.assertIn(why, self.h(cmd, open_pr="1") or "", cmd)

    def test_a_non_wk_task_branch_cannot_force_push(self):
        self.git("-C", self.wt, "switch", "-q", "-c", "feature/x")
        old = self.commit("x")
        why = self.h(f"git push --force-with-lease=feature/x:{old} origin feature/x", branch="feature/x",
                     open_pr="1") or ""
        self.assertIn("only worker/", why)


class PassInstructions(WorkerHome):
    """Every pass instruction, and every prompt, carries the signing rule."""

    def setUp(self):
        super().setUp()
        from test_worker_housekeeping import load_dispatch
        self.d = load_dispatch()

    def test_every_fixed_instruction_carries_the_rule(self):
        rule = prwork.SIGNING_RULE
        for name in ("REVIEW_INSTRUCTION", "REVIEW_INSTRUCTION_STACKED", "MERGE_INSTRUCTION", "RESTACK_INSTRUCTION"):
            with self.subTest(name=name):
                text = getattr(prwork, name).format(pr=7, base="main", branch=BR, lease="a" * 40,
                                                    upstream="--fork-point origin/main")
                self.assertIn(rule, text)
        for must in ("git commit -s", "git merge --no-ff -S --signoff", "git rebase -S --signoff", "--no-gpg-sign",
                     "%G?", "Signed-off-by"):
            self.assertIn(must, rule)

    def prompt(self, owner_text, ctx=None, approval=None):
        return self.d.build_prompt("T1", "wallet", "/w", owner_text, 1795000000000, None, True, BR, nonce="n",
                                   ctx=dict({"pr": 7, "continuing": True}, **(ctx or {})), approval=approval)

    def test_every_pass_type_prompt_carries_the_rule(self):
        rv = {"granted_at": "2026-11-29T00:00:00Z", "passes_left": 3, "base_sha": "b" * 40, "block": "(comments)"}
        cases = {
            "review": (prwork.REVIEW_INSTRUCTION.format(pr=7), {"review": dict(rv)}),
            "review-stacked": (prwork.review_instruction(stacked=True).format(pr=7), {"review": dict(rv)}),
            "merge/tip merge": (prwork.MERGE_INSTRUCTION.format(pr=7, base="main"),
                                {"review": dict(rv, merge="main")}),
            "restack": (prwork.RESTACK_INSTRUCTION.format(pr=7, base="main", branch=BR, lease="a" * 40,
                                                          upstream="--fork-point origin/main"),
                        {"review": dict(rv, merge="main", restack=True)}),
            "owner request": ("Fix the docs", {}),
            "segment/upkeep without review ctx": ("Recover the branch", {"pr": None, "continuing": False}),
        }
        for name, (text, ctx) in cases.items():
            with self.subTest(kind=name):
                p = self.prompt(text, ctx)
                self.assertIn(prwork.SIGNING_RULE, p)
        appr = {"approval_ts": 1795000000000, "how": "👍", "kind": "reaction", "source": "ledger"}
        self.assertIn(prwork.SIGNING_RULE, self.prompt("WO-1: do it", {}, approval=appr))
        self.assertIn(prwork.SIGNING_RULE, self.prompt("WO-1: part", {"backlog": {"n": 1, "total": 2, "text": "x"}},
                                                       approval=appr))
        # The fixed pass instruction itself (inside the fence) carries it, not only the general rules.
        p = self.prompt(prwork.MERGE_INSTRUCTION.format(pr=7, base="main"), {"review": dict(rv, merge="main")})
        fenced = p[p.index("<<<MERGE-PASS-n"):p.index("MERGE-PASS-n>>>")]
        self.assertIn(prwork.SIGNING_RULE, fenced)

    def test_the_rules_name_the_same_tree_repair(self):
        p = self.prompt("Fix the docs")
        self.assertIn("--force-with-lease=<your branch>:<the sha now on the remote>", p)
        self.assertIn("keeps the pull request and its reviews", p)


@unittest.skipUnless(HAVE_KEYGEN, "no ssh-keygen")
class RenderedSigning(WorkerHome):
    """start.sh's GIT_CONFIG_* env alone (global config hidden, as in the sandbox) makes %G? read G."""

    def setUp(self):
        super().setUp()
        self.key = os.path.join(self.home, ".claude-signal-worker", "signing_key")
        keygen(self.key)

    def pairs(self):
        with open(os.path.join(self.conf, "settings.json")) as fh:
            env = json.load(fh)["env"]
        return [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env["GIT_CONFIG_COUNT"]))]

    def sandbox_git(self, *args, cwd):
        """git with only the rendered pairs: an empty HOME, no system config (like the sandbox, where dev's
        global config is not what git reads)."""
        empty = os.path.join(os.path.dirname(self.home), "empty-home")
        os.makedirs(empty, exist_ok=True)
        pairs = [(k, v) for k, v in self.pairs() if not k.startswith(("url.", "credential."))]
        env = {"PATH": os.environ["PATH"], "HOME": empty, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_COUNT": str(len(pairs) + 1), f"GIT_CONFIG_KEY_{len(pairs)}": "safe.directory",
               f"GIT_CONFIG_VALUE_{len(pairs)}": "*"}
        for i, (k, v) in enumerate(pairs):
            env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
        return subprocess.run(["git", "-C", cwd, *args], env=env, capture_output=True, text=True, timeout=60)

    def check_g(self):
        r = os.path.join(os.path.dirname(self.home), "sigrepo")
        shutil.rmtree(r, ignore_errors=True)
        self.git("init", "-q", r)
        c = self.sandbox_git("commit", "-q", "--allow-empty", "-s", "-m", "x", cwd=r)   # signs: commit.gpgsign
        self.assertEqual(c.returncode, 0, c.stderr)
        out = self.sandbox_git("log", "-1", "--format=%G?", cwd=r)
        self.assertEqual(out.stdout.strip(), "G", out.stderr)
        ok = self.sandbox_git("verify-commit", "HEAD", cwd=r)
        self.assertEqual(ok.returncode, 0, ok.stderr)

    def test_g_from_the_env_alone(self):
        with open(os.path.join(self.home, ".gitconfig"), "w") as fh:
            fh.write("[user]\n\tname = Dev User\n\temail = dev@example.org\n")
        self.render()
        self.check_g()

    def test_g_without_a_global_email(self):
        """No user.email in dev's global config: the worker's key still goes in (fixed principal)."""
        self.render()
        self.assertIn("gpg.ssh.allowedSignersFile", dict(self.pairs()))
        with open(dict(self.pairs())["gpg.ssh.allowedSignersFile"]) as fh:
            self.assertIn('signal-worker namespaces="git" ssh-ed25519 ', fh.read())
        r = os.path.join(os.path.dirname(self.home), "sigrepo")
        self.git("init", "-q", r)
        c = self.sandbox_git("-c", "user.email=w@x", "-c", "user.name=W", "commit", "-q", "-s", "--allow-empty", "-m", "x",
                             cwd=r)
        self.assertEqual(c.returncode, 0, c.stderr)
        self.assertEqual(self.sandbox_git("log", "-1", "--format=%G?", cwd=r).stdout.strip(), "G")


@unittest.skipUnless(HAVE_KEYGEN, "no ssh-keygen")
class HookGetsTheSigners(StageA):
    def test_task_settings_name_allowed_signers_to_the_hook(self):
        keygen(os.path.join(self.home, ".claude-signal-worker", "signing_key"))
        with open(os.path.join(self.home, ".gitconfig"), "a") as fh:
            fh.write("[user]\n\tname = Dev User\n\temail = dev@example.org\n")
        self.render()
        self.github(pr=self.pr())
        self.run_task(pr=7)
        signers = os.path.join(self.home, ".signal-worker-ro", "allowed_signers")
        self.assertIn(f"SW_ALLOWED_SIGNERS={signers}", self.hook_command())
        self.assertNotIn("SW_REQUIRE_SIGNED", self.hook_command())     # the real hook always checks


class UntrackedLeftovers(StageA):
    OLD = "T20261120000000-aaaaaa"

    def kept(self):
        self.git("-C", self.repo, "fetch", "-q", "origin", f"{PR_BRANCH}:{PR_BRANCH}")
        kept = os.path.join(self.work_dir, ".wk-worktrees", "wallet", self.OLD)
        self.git("-C", self.repo, "worktree", "add", "-q", kept, PR_BRANCH)
        return kept

    def ledger(self, *paths):
        os.makedirs(os.path.join(self.state, "runs"), exist_ok=True)
        with open(os.path.join(self.state, "runs", self.OLD + ".created.jsonl"), "a") as fh:
            for p in paths:
                st = os.lstat(p)
                fh.write(json.dumps({"confirmed": "k", "path": p, "dev": st.st_dev, "ino": st.st_ino}) + "\n")

    def write(self, path, text="x\n"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)

    def test_own_files_and_build_output_do_not_block_and_stay(self):
        self.github(pr=self.pr())
        self.refuse_keep_refs()                     # no keep/ ref is needed (or possible)
        kept = self.kept()
        own = os.path.join(kept, "scratch-notes.md")
        own_dir = os.path.join(kept, "tmp-out")
        self.write(own)
        self.write(os.path.join(own_dir, "a.log"))
        self.ledger(own, own_dir)                   # the file, and a directory the task made
        for b in ("node_modules/x/index.js", "target/debug/app", "pkg/__pycache__/m.cpython-311.pyc", "dist/out.js"):
            self.write(os.path.join(kept, b))
        self.run_task(pr=7)
        md = self.outcome("done", TID)
        self.assertIn("- status: done", md)
        self.assertIn("## Kept worktree leftovers", md)
        self.assertIn("6 untracked file(s) left in place", md)
        self.assertNotIn("moved aside", md)
        self.assertNotIn("- recovery:", md)
        for p in (own, os.path.join(own_dir, "a.log"), os.path.join(kept, "node_modules/x/index.js")):
            self.assertTrue(os.path.exists(p), p)   # nothing moved or deleted
        self.assertEqual(self.git("-C", kept, "rev-parse", "--abbrev-ref", "HEAD"), "HEAD")   # detached
        self.assertFalse(os.path.exists(os.path.join(self.work_dir, ".wk-worktrees", ".keep")))

    def test_unknown_untracked_files_are_moved_aside_and_reported(self):
        self.github(pr=self.pr())
        self.refuse_keep_refs()
        kept = self.kept()
        own = os.path.join(kept, "mine.txt")
        self.write(own, "own\n")
        self.ledger(own)
        self.write(os.path.join(kept, "stray.txt"), "keep me\n")
        self.write(os.path.join(kept, "docs", "draft.md"), "draft\n")
        replaced = os.path.join(kept, "replaced.txt")
        self.write(replaced, "first\n")
        self.ledger(replaced)
        # Same path, another file: not the task's own. The new file is written before the old one goes, so it
        # cannot reuse the old inode (a remove-then-write may, on ext4, and the test then flaked).
        self.write(replaced + ".new", "not the ledger's inode\n")
        os.replace(replaced + ".new", replaced)
        self.run_task(pr=7)
        md = self.outcome("done", TID)
        self.assertIn("- status: done", md)
        self.assertIn("3 other untracked file(s) moved aside (not deleted)", md)
        aside = os.path.join(self.work_dir, ".wk-worktrees", ".keep", TID, self.OLD)
        for rel, text in (("stray.txt", "keep me\n"), ("docs/draft.md", "draft\n"),
                          ("replaced.txt", "not the ledger's inode\n")):
            with open(os.path.join(aside, rel)) as fh:
                self.assertEqual(fh.read(), text)
            self.assertFalse(os.path.exists(os.path.join(kept, rel)))
        self.assertTrue(os.path.exists(own))                        # the task's own file stayed
        with open(os.path.join(self.data, "tasks", "notices", TID + ".md")) as fh:
            self.assertIn("moved aside", fh.read())
        self.assertTrue(any(e["event"] == "kept-worktree-untracked" for e in self.worker_log()))

    def test_tracked_changes_still_take_the_keep_ref_path(self):
        self.github(pr=self.pr())
        self.refuse_keep_refs()
        kept = self.kept()
        with open(os.path.join(kept, "revoke.txt"), "a") as fh:
            fh.write("edited\n")
        self.write(os.path.join(kept, "stray.txt"))
        self.run_task(pr=7)
        md = self.outcome("done", TID)
        self.assertIn("- status: failed", md)
        self.assertTrue(os.path.exists(os.path.join(kept, "stray.txt")))   # untouched
        self.assertFalse(os.path.exists(os.path.join(self.work_dir, ".wk-worktrees", ".keep")))

    def test_a_failed_move_deletes_nothing_and_fails_before_the_run(self):
        self.github(pr=self.pr())
        kept = self.kept()
        self.write(os.path.join(kept, "stray.txt"), "keep me\n")
        keep = os.path.join(self.work_dir, ".wk-worktrees", ".keep")
        self.write(keep, "a file where the keep area should be\n")    # makedirs fails
        self.run_task(pr=7)
        md = self.outcome("done", TID)
        self.assertIn("- status: failed", md)
        self.assertIn("could not be moved aside", md)
        self.assertIn("nothing was deleted", md)
        self.assertIsNone(self.prompt())
        with open(os.path.join(kept, "stray.txt")) as fh:
            self.assertEqual(fh.read(), "keep me\n")


if __name__ == "__main__":
    unittest.main()
