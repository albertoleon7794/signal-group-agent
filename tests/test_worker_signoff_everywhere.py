"""Sign-off everywhere (2026-11-29): every commit or merge the worker or the dispatcher creates carries a
Signed-off-by: trailer and a signature, enforced at the earliest point and again at push.
  - the publishing hook (worker/hooks/block-publish.py) refuses, at the command: git commit without -s,
    merge/rebase/cherry-pick/revert/am without --signoff and -S, git pull other than --ff-only,
    --no-verify (commit -n), --no-signoff, --no-gpg-sign, any core.hooksPath / signing / identity override
    (-c, --config-env, git config, GIT_CONFIG_* env, env -i, env -u GIT_*), commit-writing plumbing, and
    GitHub's update-branch (gh pr update-branch, the REST and GraphQL forms);
  - the worker's git hooks dir (worker/githooks/hook, core.hooksPath in its git config): commit-msg refuses
    a message without the worker's own Signed-off-by: line, in a real git commit and merge; it chains to the
    repo's own hooks;
  - start.sh renders core.hooksPath and the hooks dir;
  - the dispatcher refuses update-branch in gh_run and signs off its keep/ snapshot commits."""
import os, shutil, stat, subprocess, tempfile, unittest

from test_worker_settings import hook
from worker_common import WorkerHome
from test_worker_hook_rules import Rig
from test_worker_parallel import load_dispatch

HOOK_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "worker", "githooks", "hook")
MSGCHECK_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "worker", "hooks", "msgcheck.py")


class GuardAtTheCommand(Rig):
    def denied(self, cmd, part=""):
        r = self.h(cmd)
        self.assertIsNotNone(r, cmd)
        if part:
            self.assertIn(part, r, cmd)

    def allowed(self, cmd):
        self.assertIsNone(self.h(cmd), cmd)

    def test_commit_needs_signoff(self):
        for cmd in ("git commit -m x", "git commit -am x", "git commit --amend --no-edit",
                    "git commit -s --no-signoff -m x", "git commit -m '-s'", "git commit --sign -m x"):
            with self.subTest(cmd=cmd):
                self.denied(cmd, "without -s")
        for cmd in ("git commit -s -m x", "git commit -sm x", "git commit -asm x", "git commit -m x -s",
                    "git commit --signoff -m x", "git commit --amend --no-edit -s -S", "git commit -s -F msg.txt"):
            with self.subTest(cmd=cmd):
                self.allowed(cmd)

    def test_no_verify_refused(self):
        for cmd in ("git commit -s --no-verify -m x", "git commit -sn -m x", "git commit -n -s -m x",
                    "git commit -s --no-verif -m x", "git merge --no-ff -S --signoff --no-verify origin/main",
                    "git rebase -S --signoff --no-verify origin/main", "git am -S -s --no-verify x.patch",
                    "git cherry-pick -S -s --no-verify abc", "git revert -S -s --no-verify abc"):
            with self.subTest(cmd=cmd):
                self.denied(cmd, "no-verify")
        self.allowed("git commit -s -m '--no-verify is a word here'")

    def test_no_gpg_sign_refused(self):
        for cmd in ("git commit -s --no-gpg-sign -m x", "git merge --no-ff -S --signoff --no-gpg-sign main",
                    "git commit -s --no-gpg -m x", "git -c commit.gpgsign=false commit -s -m x"):
            with self.subTest(cmd=cmd):
                self.denied(cmd, "sign")

    def test_hooks_path_and_identity_overrides_refused(self):
        for cmd in ("git -c core.hooksPath=/dev/null commit -s -m x", "git -c core.hookspath= commit -s -m x",
                    "git --config-env core.hooksPath=X commit -s -m x", "git --config-env=core.hooksPath=X commit -s -m x",
                    "git config core.hooksPath /tmp/h", "git config --worktree core.hooksPath /tmp/h",
                    "git config --unset core.hooksPath", "git config set core.hooksPath /tmp/h",
                    "git -c user.email=x@y commit -s -m x", "git config user.name Someone",
                    "git -c user.signingkey=/tmp/k commit -s -m x", "git -c gpg.format=openpgp commit -s -m x",
                    "git config gpg.ssh.program true"):
            with self.subTest(cmd=cmd):
                self.denied(cmd, "blocked")
        self.allowed("git config --get core.hooksPath")
        self.allowed("git config user.email")

    def test_git_config_env_refused(self):
        for cmd in ("GIT_CONFIG_COUNT=0 git commit -s -m x", "export GIT_CONFIG_COUNT=0",
                    "GIT_CONFIG_PARAMETERS=\"'core.hookspath'=''\" git commit -s -m x",
                    "env GIT_CONFIG_KEY_0=core.hooksPath git commit -s -m x", "unset GIT_CONFIG_COUNT",
                    "env -i git commit -s -m x", "env -u GIT_CONFIG_COUNT git commit -s -m x",
                    "GIT_COMMITTER_EMAIL=x@y git commit -s -m x", "GIT_CONFIG_GLOBAL=/dev/null git commit -s -m x"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.h(cmd), cmd)
        self.allowed("echo GIT_CONFIG_COUNT=0")

    def test_merge_family_needs_signoff_and_signature(self):
        for cmd in ("git merge origin/main", "git merge --no-ff origin/main", "git merge --no-ff -S origin/main",
                    "git merge --no-ff --signoff origin/main", "git merge -s ours -S origin/main",
                    "git rebase origin/main", "git rebase -S origin/main", "git rebase --signoff origin/main",
                    "git cherry-pick abc", "git cherry-pick -s abc", "git revert abc", "git revert -S abc",
                    "git am x.patch", "git am -s x.patch", "git merge --squash --commit origin/main"):
            with self.subTest(cmd=cmd):
                self.denied(cmd, "without")
        for cmd in ("git merge --no-ff -S --signoff origin/main", "git merge --ff-only origin/main",
                    "git merge --squash origin/main", "git merge --no-commit origin/main", "git merge --abort",
                    "git merge --continue", "git cherry-pick -S -s -x abc", "git cherry-pick -n abc",
                    "git cherry-pick --continue", "git revert -S --signoff abc", "git revert --no-commit abc",
                    "git am -S --signoff x.patch", "git am -3s -S x.patch", "git am --abort", "git rebase --continue"):
            with self.subTest(cmd=cmd):
                self.allowed(cmd)

    def test_restack_rebase_needs_both_flags(self):
        lease = "c" * 40
        self.assertIn("without", self.h("git rebase origin/main", restack="1", lease=lease) or "")
        self.assertIsNone(self.h("git rebase -S --signoff origin/main", restack="1", lease=lease))

    def test_pull_only_ff_only(self):
        for cmd in ("git pull", "git pull origin main", "git pull --no-rebase", "git pull --ff",
                    "git pull --ff-only --no-ff", "git pull --ff-only --rebase", "git -c pull.ff=true pull --ff-only"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.h(cmd), cmd)
        self.allowed("git pull --ff-only")
        self.allowed("git pull --ff-only origin main")

    def test_commit_plumbing_refused(self):
        for cmd in ("git commit-tree HEAD^{tree} -m x", "git filter-branch --msg-filter cat",
                    "git fast-import", "git replace abc def", "git filter-repo --force"):
            with self.subTest(cmd=cmd):
                self.denied(cmd, "commit-msg hook")

    def test_update_branch_refused(self):
        for cmd in ("gh pr update-branch 7", "gh pr update-branch 7 --rebase",
                    "gh api -X PUT repos/acme/wallet/pulls/7/update-branch",
                    "gh api repos/acme/wallet/pulls/7/update-branch -f expected_head_sha=abc",
                    "gh api graphql -f query='mutation { updatePullRequestBranch(input: {pullRequestId: \"x\"}) { clientMutationId } }'"):
            with self.subTest(cmd=cmd):
                self.denied(cmd, "update-branch")


def _git(cwd, *args, env=None, check=True):
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, env=env, check=check)


class CommitMsgHook(unittest.TestCase):
    """The real hook, under a real git: core.hooksPath in command scope (GIT_CONFIG_*), as start.sh renders it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="signoff-hook-")
        self.hooks = os.path.join(self.tmp, "git-hooks")
        os.makedirs(self.hooks)
        for name in ("commit-msg", "pre-commit", "prepare-commit-msg"):
            shutil.copy(HOOK_SRC, os.path.join(self.hooks, name))
            os.chmod(os.path.join(self.hooks, name), 0o555)
        shutil.copy(MSGCHECK_SRC, os.path.join(self.hooks, "msgcheck.py"))      # start.sh copies it beside them
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        self.env = {"HOME": self.tmp, "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_COUNT": "4",
                    "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": self.hooks,
                    "GIT_CONFIG_KEY_1": "user.name", "GIT_CONFIG_VALUE_1": "Bot Dev",
                    "GIT_CONFIG_KEY_2": "user.email", "GIT_CONFIG_VALUE_2": "bot@example.org",
                    "GIT_CONFIG_KEY_3": "init.defaultBranch", "GIT_CONFIG_VALUE_3": "main"}
        _git(self.repo, "init", "-q", env=self.env)
        self.write("a", "1")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, text):
        with open(os.path.join(self.repo, name), "w") as fh:
            fh.write(text)
        _git(self.repo, "add", name, env=self.env)

    def test_commit_without_signoff_refused(self):
        r = _git(self.repo, "commit", "-q", "-m", "x", env=self.env, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Signed-off-by: Bot Dev <bot@example.org>", r.stderr)
        self.assertNotEqual(_git(self.repo, "rev-parse", "-q", "--verify", "HEAD", env=self.env, check=False).returncode, 0)

    def test_commit_with_signoff_passes(self):
        _git(self.repo, "commit", "-q", "-s", "-m", "x", env=self.env)
        self.assertIn("Signed-off-by: Bot Dev <bot@example.org>", _git(self.repo, "log", "-1", "--format=%B", env=self.env).stdout)

    def test_someone_elses_signoff_is_not_enough(self):
        r = _git(self.repo, "commit", "-q", "-m", "x\n\nSigned-off-by: Other <o@example.org>", env=self.env, check=False)
        self.assertNotEqual(r.returncode, 0)

    def test_merge_without_signoff_refused_with_it_passes(self):
        _git(self.repo, "commit", "-q", "-s", "-m", "base", env=self.env)
        _git(self.repo, "switch", "-q", "-c", "side", env=self.env)
        self.write("b", "2")
        _git(self.repo, "commit", "-q", "-s", "-m", "side", env=self.env)
        _git(self.repo, "switch", "-q", "main", env=self.env)
        self.write("c", "3")
        _git(self.repo, "commit", "-q", "-s", "-m", "main", env=self.env)
        r = _git(self.repo, "merge", "--no-ff", "-q", "-m", "m", "side", env=self.env, check=False)
        self.assertNotEqual(r.returncode, 0)
        _git(self.repo, "merge", "--abort", env=self.env, check=False)
        _git(self.repo, "merge", "--no-ff", "-q", "--signoff", "-m", "m", "side", env=self.env)
        self.assertIn("Signed-off-by: Bot Dev", _git(self.repo, "log", "-1", "--format=%B", env=self.env).stdout)

    def test_chains_to_the_repos_own_hook(self):
        own = os.path.join(self.repo, ".git", "hooks", "pre-commit")
        with open(own, "w") as fh:
            fh.write("#!/bin/sh\necho repo-hook-ran >&2\nexit 3\n")
        os.chmod(own, 0o755)
        r = _git(self.repo, "commit", "-q", "-s", "-m", "x", env=self.env, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("repo-hook-ran", r.stderr)
        os.chmod(own, 0o644)                                   # not executable: git would skip it too
        _git(self.repo, "commit", "-q", "-s", "-m", "x", env=self.env)

    def test_repo_hooks_path_is_chained(self):
        os.makedirs(os.path.join(self.repo, ".husky"))
        own = os.path.join(self.repo, ".husky", "commit-msg")
        with open(own, "w") as fh:
            fh.write("#!/bin/sh\necho husky-ran >&2\n")
        os.chmod(own, 0o755)
        _git(self.repo, "config", "core.hooksPath", ".husky", env=self.env)   # the repo's own, overridden by env
        r = _git(self.repo, "commit", "-q", "-s", "-m", "x", env=self.env)
        self.assertIn("husky-ran", r.stderr)


class StartShRendersHooks(WorkerHome):
    def test_hooks_path_in_git_config_and_hooks_dir_read_only(self):
        self.render()
        env = self.settings()["env"]
        n = int(env["GIT_CONFIG_COUNT"])
        pairs = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(n)}
        hooks = pairs.get("core.hooksPath")
        self.assertTrue(hooks and hooks.endswith("/git-hooks"), pairs)
        msg = os.path.join(hooks, "commit-msg")
        self.assertTrue(os.path.isfile(msg))
        self.assertFalse(os.stat(msg).st_mode & stat.S_IWUSR)
        self.assertFalse(os.stat(hooks).st_mode & stat.S_IWUSR)
        with open(msg) as fh, open(HOOK_SRC) as src:
            self.assertEqual(fh.read(), src.read())


class DispatcherSide(WorkerHome):
    """gh_run refuses update-branch before gh runs; snapshot_worktree's keep commit is signed off (and
    signed with the worker key when there is one). In process, under WorkerHome's temp HOME."""

    def setUp(self):
        super().setUp()
        self.d = load_dispatch()
        self.events = []
        self.d.log = lambda event, **kw: self.events.append((event, kw))

    def gh_calls(self):
        p = os.path.join(self.gh_dir, "calls")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [line for line in fh if line.strip()]

    def test_gh_run_refuses_update_branch(self):
        for args in (("pr", "update-branch", "7"), ("pr", "update-branch", "7", "--rebase"),
                     ("api", "-X", "PUT", "repos/acme/wallet/pulls/7/update-branch"),
                     ("api", "graphql", "-f", "query=mutation { updatePullRequestBranch(input: {}) { clientMutationId } }")):
            with self.subTest(args=args):
                code, out = self.d.gh_run("tok", *args)
                self.assertEqual(code, 1)
                self.assertIn("refused", out)
                self.assertIn("update-branch-refused", [e for e, _ in self.events])
        self.assertEqual(self.gh_calls(), [])                      # gh never ran
        self.gh_responses(["pr view 7", "ok", 0])
        self.assertEqual(self.d.gh_run("tok", "pr", "view", "7"), (0, "ok\n"))   # anything else still runs
        self.assertEqual(len(self.gh_calls()), 1)

    def dirty_worktree(self):
        main = os.path.join(self.home, "snap-repo")
        self.git("init", "-q", "-b", "main", main)
        with open(os.path.join(main, "a.txt"), "w") as fh:
            fh.write("one\n")
        self.git("-C", main, "add", "a.txt")
        self.git("-C", main, "commit", "-q", "-s", "-m", "base")
        with open(os.path.join(main, "a.txt"), "a") as fh:
            fh.write("two, uncommitted\n")
        with open(os.path.join(main, "new.txt"), "w") as fh:
            fh.write("untracked\n")
        return main

    def keep_commit(self, main, sha, fmt):
        return self.git("-C", main, "log", "-1", "--format=" + fmt, sha)

    def test_snapshot_keep_commit_is_signed_off(self):
        main = self.dirty_worktree()
        os.environ["SW_SIGNING_KEY"] = os.path.join(self.home, "no-such-key")   # no worker key: unsigned
        self.addCleanup(os.environ.pop, "SW_SIGNING_KEY", None)
        sha = self.d.snapshot_worktree(main, main, "worker/x")
        want = f"{self.d.KEEP_IDENT['GIT_COMMITTER_NAME']} <{self.d.KEEP_IDENT['GIT_COMMITTER_EMAIL']}>"
        self.assertEqual(self.keep_commit(main, sha, "%(trailers:key=Signed-off-by,valueonly)").strip(), want)
        self.assertIn("new.txt", self.git("-C", main, "show", "--name-only", "--format=", sha))
        self.assertIn("?? new.txt", self.git("-C", main, "status", "--porcelain"))   # worktree untouched

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_snapshot_keep_commit_is_signed_with_the_worker_key(self):
        main = self.dirty_worktree()
        key = os.path.join(self.home, "signing_key")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "worker", "-f", key], check=True,
                       capture_output=True, timeout=60)
        os.environ["SW_SIGNING_KEY"] = key
        self.addCleanup(os.environ.pop, "SW_SIGNING_KEY", None)
        sha = self.d.snapshot_worktree(main, main, "worker/x")
        with open(key + ".pub") as fh:
            pub = fh.read().split()
        signers = os.path.join(self.home, "allowed_signers")
        with open(signers, "w") as fh:
            fh.write(f"{self.d.KEEP_IDENT['GIT_COMMITTER_EMAIL']} {pub[0]} {pub[1]}\n")
        self.git("-C", main, "config", "gpg.ssh.allowedSignersFile", signers)
        self.assertEqual(self.keep_commit(main, sha, "%G?"), "G")
        self.assertIn("Signed-off-by: worker dispatcher", self.keep_commit(main, sha, "%B"))
        self.assertNotIn("keep-snapshot-unsigned", [e for e, _ in self.events])

if __name__ == "__main__":
    unittest.main()
