"""The worker's rendered settings (worker/start.sh), its publishing hook, the config checks, and
`resume.sh --peek` with finished tasks waiting. Never starts claude."""
import json, os, shlex, stat, subprocess, sys, unittest

from common import REPO, FakeRPCDaemon, config
from test_resume_peek import snapshot
from worker_common import START, WORKER, WorkerHome

HOOK = os.path.join(WORKER, "hooks", "block-publish.py")


class Render(WorkerHome):
    def setUp(self):
        super().setUp()
        self.signal_cli = os.path.join(self.home, ".local", "share", "signal-cli")
        os.makedirs(self.signal_cli)
        open(self.path("socket"), "w").close()                 # where the daemon's socket lives

    def test_dry_run_writes_nothing(self):
        r = subprocess.run(["bash", START, "--dry-run"], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("dispatch.py", r.stdout)
        for d in (self.conf, self.state, os.path.join(self.home, ".claude-signal-worker"),
                  os.path.join(self.home, ".signal-worker-cache")):
            self.assertFalse(os.path.exists(d), d)

    def test_render_denies_the_signal_side(self):
        self.set_worker(allow_push=False)
        self.render()
        self.assertEqual(stat.S_IMODE(os.stat(self.conf).st_mode), 0o555)
        with open(os.path.join(self.conf, "settings.json")) as fh:
            raw = fh.read()
        self.assertNotRegex(raw, r"@[A-Z_]+@")
        s = json.loads(raw)
        fs, net, p = s["sandbox"]["filesystem"], s["sandbox"]["network"], s["permissions"]
        self.assertTrue(s["sandbox"]["enabled"])
        self.assertFalse(s["sandbox"]["allowUnsandboxedCommands"])
        for d in ("~/.local/share/signal-cli", self.dir, self.path("socket"), self.data, "~/.ssh",
                  os.path.join(self.home, ".claude-signal-worker"), self.state):
            self.assertIn(d, fs["denyRead"])
        for d in (self.dir, self.data, self.signal_cli):
            self.assertFalse(any(a == d or a.startswith(d + "/") for a in fs["allowRead"] + fs["allowWrite"]), d)
        self.assertIn(f"Read(/{self.dir}/**)", p["deny"])
        self.assertIn(f"Read(/{self.data}/**)", p["deny"])
        self.assertIn("Read(~/.local/share/signal-cli/**)", p["deny"])
        self.assertFalse(net["allowAllUnixSockets"])
        self.assertEqual(net["allowUnixSockets"], [])
        self.assertIn("github.com", net["allowedDomains"])
        self.assertIn("static.rust-lang.org", net["allowedDomains"])
        with open(os.path.join(WORKER, "settings.json.template")) as fh:
            tpl = json.load(fh)["sandbox"]["filesystem"]["denyRead"]
        for sock in ("/run/docker.sock", "/var/run/docker.sock", "@AGENT_HOME@/socket", "/run/user"):
            self.assertIn(sock, tpl)                            # absent ones are dropped at render
        self.assertEqual(fs["allowWrite"][:3], [self.work_dir, self.bot_dir, os.path.join(self.home, ".signal-worker-cache")])
        self.assertNotIn("send.py", raw)
        self.assertEqual(p["defaultMode"], "dontAsk")
        for rule in (f"Edit(/{self.work_dir}/**)", f"Write(/{self.work_dir}/**)", "Bash"):
            self.assertIn(rule, p["allow"])
        env = s["env"]
        n = int(env["GIT_CONFIG_COUNT"])
        pairs = [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(n)]
        self.assertIn(("safe.directory", self.repo), pairs)
        self.assertIn(("url.push-disabled-by-signal-worker://.pushInsteadOf", "https://"), pairs)
        self.assertEqual(env["CARGO_HOME"], os.path.join(self.home, ".signal-worker-cache", "cargo"))
        self.assertEqual(env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"], "35")
        cmds = [h["command"] for m in s["hooks"]["PreToolUse"] for h in m["hooks"]]
        self.assertTrue(any("block-publish.py" in c and "SW_ALLOW_PUSH=0" in c for c in cmds))
        wt_glob = os.path.join(self.work_dir, ".wk-worktrees") + "/*"
        self.assertTrue(any("protect-unpushed.py" in c and f"SAS_GIT_SAFE_DIRS='{self.repo}:{wt_glob}'" in c
                            for c in cmds), cmds)
        self.assertIn(("safe.directory", wt_glob), pairs)
        self.assertTrue(any("block-publish.py" in c and f"SW_WORK_DIR={self.work_dir}" in c for c in cmds))
        with open(os.path.join(self.home, ".claude-signal-worker", "settings.json")) as fh:
            self.assertTrue(json.load(fh)["sandbox"]["network"]["strictAllowlist"])

    def test_allow_push_and_domains(self):
        self.set_worker(allow_push=True, allowed_domains=["github.com", "example.org"])
        self.render()
        s = self.settings()
        self.assertEqual(s["sandbox"]["network"]["allowedDomains"], ["github.com", "example.org"])
        self.assertNotIn("push-disabled-by-signal-worker", json.dumps(s["env"]))
        self.assertIn("SW_ALLOW_PUSH=1", json.dumps(s["hooks"]))

    def test_render_adds_the_read_only_dir_wk_heavy_and_no_attribution(self):
        self.set_worker(reserve_gib=12)
        self.render()
        s = self.settings()
        ro = os.path.join(self.home, ".signal-worker-ro")
        fs, env = s["sandbox"]["filesystem"], s["env"]
        self.assertIn(ro, fs["allowRead"])
        self.assertIn(ro, fs["denyWrite"])
        self.assertNotIn(ro, fs["allowWrite"])
        self.assertIn(f"Edit(/{ro}/**)", s["permissions"]["deny"])
        self.assertEqual(env["PATH"].split(":")[0], os.path.join(ro, "bin"))
        self.assertEqual(env["WK_RESERVE_GIB"], "12")
        self.assertEqual(env["RES_STATE_DIR"], os.path.join(self.home, ".signal-worker-cache", "wk-heavy"))
        self.assertEqual(s["attribution"], {"commit": "", "pr": ""})
        self.assertIs(s["includeCoAuthoredBy"], False)
        for name, mode in (("wk-heavy", 0o555), ("respolicy.py", 0o444)):
            p = os.path.join(ro, "bin", name)
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), mode, name)
            with open(p) as a, open(os.path.join(WORKER, "bin", name)) as b:
                self.assertEqual(a.read(), b.read())
        self.render()                                          # re-render replaces read-only copies

    def test_bad_worker_config_refuses_to_render(self):
        for w, why in (({"repos": {"x": "/etc"}}, "not inside"), ({"repos": {}}, "empty"),
                       ({"repos": {"wallet": self.repo}, "allow_push": "yes"}, "true or false"),
                       ({"repos": {"wallet": self.repo}, "allowed_domains": ["*"]}, "host names"),
                       ({"repos": {"wallet": self.repo}, "reserve_gib": "lots"}, "reserve_gib: must be a positive"),
                       ({"repos": {"wallet": self.repo}, "gate_wait_minutes": -1}, "gate_wait_minutes")):
            with self.subTest(why=why):
                self.write_config(config(worker=w))
                r = self.render(ok=False)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(why, r.stderr)


class InstallCheck(WorkerHome):
    def test_check_reports_worker_problems(self):
        self.write_config(config(worker={"repos": {"wallet": self.repo, "gone": self.work_dir + "/gone", "bad": "/etc"},
                                         "timeout_minutes": 0}))
        r = subprocess.run(["bash", os.path.join(REPO, "install.sh"), "--check"], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        for why in ("worker.repos.gone", "does not exist", "worker.repos.bad", "worker.timeout_minutes"):
            self.assertIn(why, r.stdout)
        self.assertNotIn("worker.repos.wallet", r.stdout)


def hook(cmd, cwd="/", allow_push=False, tool="Bash", require_signed=False, allowed_signers="", **task):
    """Run block-publish.py; `task` sets the per-task env (branch=, remote=, pr=, gh=). The fixture's
    commits are unsigned, so the signature check is off unless `require_signed` (test_worker_signing
    covers it); the real hook has it on (SW_REQUIRE_SIGNED unset)."""
    env = dict(os.environ, SW_ALLOW_PUSH="1" if allow_push else "0", SW_WORK_DIR=os.environ.get("SAS_WORK_DIR", ""))
    for k in ("SW_HOOK_LOG", "SW_TASK_BRANCH", "SW_TASK_REMOTE", "SW_TASK_PR", "SW_TASK_BASE", "SW_TASK_REPO",
              "SW_TASK_OPEN_PR", "SW_TASK_ALLOW_BASE", "SW_TASK_ALLOW_CLOSE", "SW_TASK_RESTACK", "SW_TASK_LEASE_SHA",
              "SW_REQUIRE_SIGNED", "SW_ALLOWED_SIGNERS"):
        env.pop(k, None)
    if not require_signed:
        env["SW_REQUIRE_SIGNED"] = "0"
    if allowed_signers:
        env["SW_ALLOWED_SIGNERS"] = allowed_signers
    for k, v in task.items():
        env["SW_GH" if k == "gh" else "SW_TASK_" + k.upper()] = v
    r = subprocess.run([sys.executable, "-B", HOOK], input=json.dumps(
        {"tool_name": tool, "tool_input": {"command": cmd}, "cwd": cwd}), env=env, capture_output=True,
        text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"] if r.stdout.strip() else None


class PublishHook(WorkerHome):
    def setUp(self):
        super().setUp()
        self.wt = os.path.join(self.work_dir, ".wk-worktrees", "wallet", "T1")
        self.git("-C", self.repo, "worktree", "add", "-q", "-b", "worker/T1-x", self.wt)
    BLOCKED = [
        "git push", "git push origin worker/T1-x", "git -C . push", "env FOO=1 nice git push -u origin HEAD",
        "cd /tmp && git push", "bash -c 'git push origin x'", "echo hi; git push", "x=$(git push)",
        "gh pr create --fill", "gh pr merge 12", "gh release create v1", "gh -R a/b release upload v1 f",
        "gh api -X POST repos/a/b/issues", "gh api --method=DELETE repos/a/b", "gh api repos/a/b/issues -f title=x",
        "gh api graphql -f query='mutation { x }'", "gh repo edit --visibility public",
        "npm publish", "pnpm publish --access public", "yarn npm publish", "yarn publish",
        "cargo publish", "cargo yank --version 1.0.0", "docker push ghcr.io/a/b:1", "podman push x",
        "git commit --no-gpg-sign -m x", "git -c commit.gpgsign=false commit -m x",
        "git -c alias.p=push p", "git config alias.p push", "git send-email x.patch",
        "$G push origin x",
    ]
    ALLOWED = [
        "git status", "git log --oneline -5", "git diff", "git add -A", "git fetch origin", "git pull --ff-only",
        "git switch -c worker/T1-x", "git commit -s -m 'fix the git push docs'", "git branch -a",
        "grep -r 'git push' docs", "gh pr list", "gh pr view 3", "gh api repos/a/b/pulls", "gh api -X GET repos/a/b",
        "gh api graphql -f query='query { viewer { login } }'", "npm test", "npm install", "yarn install",
        "cargo build --release", "cargo test", "docker ps", "ls -la", "echo done > out.txt",
    ]

    def test_blocks_publishing(self):
        for cmd in self.BLOCKED:
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(hook(cmd, cwd=self.work_dir), cmd)

    def test_allows_ordinary_work(self):
        for cmd in self.ALLOWED:
            with self.subTest(cmd=cmd):
                self.assertIsNone(hook(cmd, cwd=self.wt), cmd)

    def test_main_branch(self):
        self.assertIn("git commit on main", hook("git commit -s -m x", cwd=self.repo))
        self.assertIn("git commit on main", hook(f"cd {self.repo} && git commit -m x", cwd="/"))
        self.assertIsNotNone(hook(f"git -C {self.repo} merge feature", cwd="/"))
        self.git("-C", self.wt, "switch", "-q", "-c", "main-copy")
        self.git("-C", self.wt, "symbolic-ref", "HEAD", "refs/heads/master")
        self.assertIn("git commit on master", hook("git commit -s -m x", cwd=self.wt))
        self.git("-C", self.wt, "switch", "-q", "worker/T1-x")
        self.assertIsNone(hook("git commit -s -m x", cwd=self.wt))

    MAIN_CHECKOUT_BLOCKED = [
        "git switch main", "git switch -c worker/T9-x", "git checkout worker/T1-x", "git checkout -b worker/T9-x",
        "git checkout -B x", "git checkout -- README.md", "git restore README.md", "git reset --hard",
        "git reset HEAD~1", "git stash", "git stash push -m x", "git stash pop", "git commit -s -m x",
        "git merge --no-ff -S --signoff worker/T1-x", "git pull --ff-only", "git rebase -S --signoff main",
        "git cherry-pick -S --signoff abc", "git revert -S --signoff abc", "nice -n 10 git commit -s -m x",
        "bash -c 'git stash'",
    ]

    def test_branch_changes_blocked_in_owners_checkout(self):
        subprocess.run(["git", "-C", self.repo, "symbolic-ref", "HEAD", "refs/heads/wip"], check=True)
        for cmd in self.MAIN_CHECKOUT_BLOCKED:
            with self.subTest(cmd=cmd):
                self.assertIn("the owner's own checkout", hook(cmd, cwd=self.repo) or "", cmd)
                self.assertIsNone(hook(cmd, cwd=self.wt), cmd)              # fine in the worktree
        for cmd in ("git merge worker/T1-x", "git rebase main", "git cherry-pick abc", "nice -n 10 git commit -m x"):
            with self.subTest(cmd=cmd):                                     # the sign-off check runs after this one
                self.assertIn("the owner's own checkout", hook(cmd, cwd=self.repo) or "", cmd)
        for cmd in (f"cd {self.repo} && git switch main", f"git -C {self.repo} switch main",
                    "git -C ../../../wallet stash", f"cd {self.repo}; git reset --hard", "cd ../../../wallet && git commit -m x",
                    f"bash -c 'cd {self.repo} && git checkout -b x'", f"pushd {self.repo} && git commit -m x"):
            with self.subTest(cmd=cmd):
                self.assertIn("the owner's own checkout", hook(cmd, cwd=self.wt) or "", cmd)
        for cmd in ("cd $REPO && git commit -m x", "cd - && git switch main", "GIT_DIR=../x/.git git commit -m x",
                    "env GIT_WORK_TREE=/x git checkout main", "export GIT_DIR=/x; git commit -m x",
                    "git --git-dir=/x/.git commit -m x", "git --work-tree /x reset --hard"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(hook(cmd, cwd=self.wt), cmd)           # cannot tell where: fail closed
        for cmd in ("git status", "git log -3", "git diff", "git fetch origin", "git stash list", "git stash show",
                    "git branch -a", f"cd {self.wt} && git commit -s -m x", "ls"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(hook(cmd, cwd=self.repo), cmd)
        self.assertIsNotNone(hook("git commit -m x", cwd=self.work_dir))       # work_dir itself is not a worktree

    def test_gh_repo_fork_is_the_dispatchers_now(self):
        for cmd in ("gh repo fork --remote --remote-name fork", "gh repo fork --clone=false --remote=false",
                    "gh repo fork OpenVTC/other", "gh repo delete x --yes", "gh repo rename y"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(hook(cmd, cwd=self.wt, allow_push=True), cmd)
        self.assertIn("dispatcher sets up", hook("gh repo fork --remote --remote-name fork", cwd=self.wt, allow_push=True))
        # The rest of the fallback: push the task branch to the fork, then a PR against upstream.
        self.assertIsNone(hook("git push fork worker/T1-x", cwd=self.wt, allow_push=True, branch="worker/T1-x", remote="fork"))
        self.assertIsNone(hook("git push", cwd=self.wt, allow_push=True, branch="worker/T1-x", remote="fork"))
        self.assertIsNone(hook("gh pr create --repo OpenVTC/vti-setup --head workeracct:worker/T1-x --fill", cwd=self.wt,
                               allow_push=True))
        for cmd in ("git push fork worker/T1-x:main", "git push fork main", "git push fork --tags",
                    "git push fork --delete worker/T1-x", "gh pr merge 3", "git push origin worker/T1-x"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(hook(cmd, cwd=self.wt, allow_push=True, branch="worker/T1-x", remote="fork"), cmd)

    def test_allow_push_unlocks_only_agent_branches_and_pr_create(self):
        subprocess.run(["git", "-C", self.repo, "symbolic-ref", "HEAD", "refs/heads/worker/T1-x"], check=True)
        for cmd in ("git push origin worker/T1-x", "git push", "git push origin HEAD",
                    "git push origin HEAD:refs/heads/worker/T1-x", "gh pr create --draft --fill"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(hook(cmd, cwd=self.repo, allow_push=True))
                self.assertIsNone(hook(cmd, cwd=self.repo, allow_push=True, branch="worker/T1-x", remote="origin"))
        self.gh_responses(("pr list --head worker/T1-x --state open", "0", 0))     # no PR yet: tidying is fine
        self.assertIsNone(hook("git push --force-with-lease origin worker/T1-x", cwd=self.repo, allow_push=True,
                               branch="worker/T1-x", gh=os.path.join(self.bindir, "gh")))
        self.assertIn("only to the task's own branch",
                      hook("git push --force-with-lease origin worker/T1-x", cwd=self.repo, allow_push=True))
        for cmd, why in (("git push -u origin worker/T1-x", "plain `git push`"), ("git push -fu origin worker/T1-x", "plain"),
                         ("git push --set-upstream origin HEAD", "plain"), ("git push -f origin worker/T1-x", "--force"),
                         ("git push --force origin worker/T1-x", "--force-with-lease"),
                         ("git push origin +worker/T1-x", "+refspec")):
            with self.subTest(cmd=cmd):
                self.assertIn(why, hook(cmd, cwd=self.repo, allow_push=True, branch="worker/T1-x") or "", cmd)
        for cmd in ("gh pr merge 3", "git push origin worker/T1-x:main", "git push origin master",
                    "git push origin feature", "git push origin HEAD:release", "git push --mirror",
                    "git push origin --delete worker/T1-x", "git push --tags", "git push origin v1.0",
                    "gh api -X PUT repos/a/b/pulls/3/merge", "gh api -X POST repos/a/b/issues",
                    "gh release create v1", "gh repo edit --visibility public", "gh pr comment 3 -b hi",
                    "gh pr close 3", "gh pr edit 3 --title x", "gh pr ready 3",
                    "npm publish", "pnpm publish", "yarn npm publish", "cargo publish", "cargo yank --version 1",
                    "docker push ghcr.io/a/b:1", "twine upload dist/*", "python3 -m twine upload dist/x",
                    "poetry publish", "uv publish", "gem push x.gem", "git commit --no-gpg-sign -m x"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(hook(cmd, cwd=self.repo, allow_push=True), cmd)
        subprocess.run(["git", "-C", self.repo, "symbolic-ref", "HEAD", "refs/heads/main"], check=True)
        self.assertIn("only worker/", hook("git push", cwd=self.repo, allow_push=True))

    def test_other_tools_and_bad_input(self):
        self.assertIsNone(hook("git push", tool="Read"))
        self.assertIn("unbalanced", hook("git push 'oops"))
        r = subprocess.run([sys.executable, "-B", HOOK], input="nonsense", capture_output=True, text=True, timeout=30)
        self.assertIn('"deny"', r.stdout)


class PRUpdatesAndCredit(WorkerHome):
    """gh pr edit/comment only on the task's PR (or one opened from the task's branch), and no tool
    credit in commits or PRs."""

    def setUp(self):
        super().setUp()
        self.wt = os.path.join(self.work_dir, ".wk-worktrees", "wallet", "T1")
        self.git("-C", self.repo, "worktree", "add", "-q", "-b", "worker/T1-x", self.wt)
        self.gh = os.path.join(self.bindir, "gh")
        self.gh_responses(("pr view 12", {"headRefName": "worker/T1-x"}, 0), ("pr view 13", {"headRefName": "worker/other"}, 0),
                          ("pr view 14", {"headRefName": "feature"}, 0), ("pr list --head worker/T1-x", "0", 0))
        self.task = dict(branch="worker/T1-x", remote="origin", pr="7", gh=self.gh)

    def h(self, cmd, **over):
        return hook(cmd, cwd=self.wt, allow_push=True, **dict(self.task, **over))

    def test_edit_and_comment_on_the_tasks_own_pr(self):
        for cmd in ("gh pr edit 7 --title 'Revoke: fix the contract'", "gh pr edit 7 --body-file body.md",
                    "gh pr comment 7 --body 'Follow-up pushed'",
                    "gh pr edit 7 -R acme/wallet --title x", "gh pr comment 12 -b done"):   # 12: head is the task branch
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd), cmd)
        self.assertIsNone(self.h("gh pr edit 12 --title x", pr=""))     # a PR this task opened

    def test_other_prs_and_other_changes_are_denied(self):
        for cmd, why in (("gh pr edit 13 --title x", "head is worker/other"), ("gh pr comment 14 -b x", "head is feature"),
                         ("gh pr edit 99 --title x", "only this task's PR"), ("gh pr edit --title x", "exactly one PR"),
                         ("gh pr edit 7 --remove-reviewer bob", "--remove-reviewer"), ("gh pr edit 7 --base main", "--base"),
                         ("gh pr comment 7 --edit-last -b x", "--edit-last"), ("gh pr close 7", "only a work order that says --close"),
                         ("gh pr merge 7", "merging is never the worker's"), ("gh pr ready 99", "only this task's PR")):
            with self.subTest(cmd=cmd):
                self.assertIn(why, self.h(cmd) or "", cmd)
        self.assertIn("not this task's PR", hook("gh pr edit 12 --title x", cwd=self.wt, allow_push=True))
        self.assertIn("allow_push is off", hook("gh pr edit 7 --title x", cwd=self.wt, **self.task))

    def test_pushes_only_to_the_task_branch_and_remote(self):
        self.assertIsNone(self.h("git push"))
        self.assertIsNone(self.h("git push origin worker/T1-x"))
        self.assertIsNone(self.h("git push --force-with-lease"))
        for cmd in ("git push origin worker/T2-other", "git push origin HEAD:worker/T2-other", "git push fork worker/T1-x",
                    "git push --force-with-lease origin worker/T2-other"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.h(cmd), cmd)

    CREDIT = ["\U0001F916 Generated with [Claude Code](https://claude.com/claude-code)",
              "Co-Authored-By: Claude <noreply@anthropic.com>", "co-authored-by: claude opus",
              "Generated with Claude Code", "see https://www.anthropic.com/claude"]

    def test_tool_credit_is_denied(self):
        with open(os.path.join(self.wt, "clean.md"), "w") as fh:
            fh.write("Fix the revoke contract\n\nThree call sites changed.\n")
        for line in self.CREDIT:
            with open(os.path.join(self.wt, "msg.txt"), "w") as fh:
                fh.write(f"Fix it\n\n{line}\n")
            q = shlex.quote(f"Fix it\n\n{line}")
            for cmd in (f"git commit -s -m {q}", "git commit -s -F msg.txt", "git commit -s --file=msg.txt",
                        f"git commit -s -m \"$(cat <<'EOF'\nFix it\n\n{line}\nEOF\n)\"",
                        f"gh pr create --title x --body {q}", "gh pr create --fill --body-file msg.txt",
                        "gh pr edit 7 --body-file msg.txt", f"gh pr comment 7 -b {q}"):
                with self.subTest(line=line, cmd=cmd[:40]):
                    self.assertIn("tool-credit", self.h(cmd) or "", cmd)
        for cmd in ("git commit -s -m 'Fix the revoke contract'", "git commit -s -F clean.md",
                    "gh pr create --title 'Revoke' --body-file clean.md", "gh pr edit 7 --body-file clean.md",
                    "git commit -s -m 'Generated with protoc from the schema'"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd), cmd)


class PeekWithTasks(WorkerHome):
    def test_peek_lists_finished_tasks_and_writes_nothing(self):
        bindir = os.path.join(self.home, "bin")
        os.makedirs(bindir)
        for name, body in (("systemctl", "echo inactive; exit 3"), ("pgrep", "exit 1")):
            with open(os.path.join(bindir, name), "w") as fh:
                fh.write("#!/bin/sh\n" + body + "\n")
            os.chmod(os.path.join(bindir, name), 0o755)
        d = FakeRPCDaemon(self.path("socket"), {"version": {"version": "0.14.10"}})
        self.addCleanup(d.close)
        done = os.path.join(self.data, "tasks", "done")
        os.makedirs(done)
        with open(os.path.join(done, "T20261125120000-abc123.md"), "w") as fh:
            fh.write("# Task T20261125120000-abc123: done\n\n- status: done\n- repo: wallet (/x)\n- owner_ts: 1\n\n"
                     "## Worker report\n\nAdded the changelog entry on worker/T20261125120000-abc123-changelog.\n")
        env = dict(self.env, PATH=bindir + os.pathsep + self.env["PATH"])
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        before_data, before_home = snapshot(self.data), snapshot(self.dir)
        r = subprocess.run(["bash", self.path("resume.sh"), "--peek"], env=env, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("T20261125120000-abc123  [done]  repo=wallet", r.stdout)
        self.assertIn("Added the changelog entry", r.stdout)
        self.assertIn("task.py ack T20261125120000-abc123", r.stdout)
        self.assertEqual(snapshot(self.data), before_data)
        self.assertEqual(snapshot(self.dir), before_home)


if __name__ == "__main__":
    unittest.main()
