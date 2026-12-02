"""The worker's stage B: a working build environment (the network allowlist and extra_domains,
proxy and cache env, corepack shims, the pinned Node) and wk-build through the dispatcher (the
task's request dir in its settings, the broker run during a task, the result file's record), and
the verify-before-push rules in the prompt. The builder is never contacted (fake ssh and bun)."""
import json, os, subprocess, sys, unittest

from common import OWNER, REPO, direct_msg
from worker_common import WorkerHome

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(REPO, "worker", "bin"))
import toolenv  # noqa: E402

BIN = os.path.join(REPO, "worker", "bin")
TID = "T20261125120000-abc123"

# A worker that takes its env from the task's settings (as claude does), commits, and runs wk-build.
FAKE_CLAUDE_BUILD = """#!/usr/bin/env python3
import json, os, subprocess, sys
log = @LOG@
args = sys.argv[1:]
with open(args[args.index("--settings") + 1]) as fh:
    s = json.load(fh)
with open(os.path.join(log, "settings.json"), "w") as fh:
    json.dump(s, fh)
sys.stdin.read()
env = dict(os.environ)
env.update({k: v for k, v in s["env"].items() if k.startswith("WK_")})
env.update(WK_BUILD_POLL_SECONDS="0.05")
with open("built.txt", "w") as fh:
    fh.write("x\\n")
subprocess.run(["git", "add", "built.txt"], check=True)
subprocess.run(["git", "-c", "user.name=W", "-c", "user.email=w@x", "-c", "commit.gpgsign=false", "commit", "-qm",
                "Build me"], check=True)
r = subprocess.run([sys.executable, "-B", @WK_BUILD@, "--preset", "check"], env=env, capture_output=True, text=True)
with open(os.path.join(log, "wk-build"), "w") as fh:
    json.dump({"code": r.returncode, "out": r.stdout, "err": r.stderr}, fh)
print("Report: wk-build exit", r.returncode)
"""

FAKE_SSH = "#!/bin/sh\necho \"$@\" >> @DIR@/ssh-calls\nexit 0\n"
FAKE_BUN = ("#!/bin/sh\necho \"$@\" >> @DIR@/bun-calls\n"
            "echo 'remote-check: started RUN-7 on h (log ~/runs/RUN-7.log)' >&2\n"
            "echo 'all 12 tests passed'\necho '[RUN-7] exit=0'\nexit 0\n")


class Env(WorkerHome):
    def test_default_domains_cover_the_installs(self):
        self.render()
        doms = self.settings()["sandbox"]["network"]["allowedDomains"]
        for d in ("repo.yarnpkg.com", "registry.yarnpkg.com", "registry.npmjs.org", "nodejs.org",
                  "release-assets.githubusercontent.com", "objects.githubusercontent.com", "index.crates.io",
                  "static.crates.io", "static.rust-lang.org", "services.gradle.org", "dl.google.com",
                  "maven.google.com", "repo.maven.apache.org", "plugins.gradle.org"):
            self.assertIn(d, doms)

    def test_extra_domains_add_to_the_list(self):
        self.set_worker(extra_domains=["mirror.example.org", "*.example.net", "registry.npmjs.org"])
        self.render()
        doms = self.settings()["sandbox"]["network"]["allowedDomains"]
        self.assertIn("repo.yarnpkg.com", doms)                     # the defaults stay
        self.assertEqual(doms[-2:], ["mirror.example.org", "*.example.net"])
        self.assertEqual(doms.count("registry.npmjs.org"), 1)
        self.set_worker(allowed_domains=["github.com"], extra_domains=["example.org"])
        self.render()
        self.assertEqual(self.settings()["sandbox"]["network"]["allowedDomains"], ["github.com", "example.org"])

    def test_bad_extra_domains_and_builder_host_are_refused(self):
        for over, why in (({"extra_domains": ["*"]}, "extra_domains"), ({"extra_domains": "x.org"}, "extra_domains"),
                          ({"builder_host": "a b"}, "builder_host"), ({"builder_host": 3}, "builder_host")):
            with self.subTest(over=over):
                self.set_worker(**over)
                r = self.render(ok=False)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(why, r.stderr)

    def test_cache_and_proxy_env(self):
        self.render()
        env = self.settings()["env"]
        cache = os.path.join(self.home, ".signal-worker-cache")
        ro = os.path.join(self.home, ".signal-worker-ro")
        self.assertEqual(env["YARN_ENABLE_GLOBAL_CACHE"], "1")        # beats a repo's enableGlobalCache: false
        self.assertEqual(env["YARN_GLOBAL_FOLDER"], os.path.join(cache, "yarn-global"))
        self.assertEqual(env["COREPACK_HOME"], os.path.join(cache, "corepack"))
        self.assertEqual(env["COREPACK_ENABLE_DOWNLOAD_PROMPT"], "0")
        self.assertEqual(env["HUSKY"], "0")                           # husky install writes .git/config
        self.assertEqual(env["GRADLE_USER_HOME"], os.path.join(cache, "gradle"))
        self.assertEqual(env["CARGO_HOME"], os.path.join(cache, "cargo"))
        self.assertEqual(env["CARGO_NET_GIT_FETCH_WITH_CLI"], "true")
        self.assertEqual(env["npm_config_cache"], os.path.join(cache, "npm"))
        self.assertEqual(env["npm_config_devdir"], os.path.join(cache, "node-gyp"))   # node-gyp headers
        self.assertEqual(env["RUSTUP_HOME"], os.path.join(cache, "rustup"))           # no ~/.rustup in the test HOME
        self.assertEqual(env["BASH_ENV"], os.path.join(ro, "bin", "wk-env.sh"))
        path = env["PATH"].split(":")
        self.assertEqual(path[:3], [os.path.join(ro, "bin"), os.path.join(cache, "corepack-shims"),
                                    os.path.join(cache, "cargo", "bin")])
        for d in ("gradle", "corepack-shims", "yarn-global", "bun", "xdg-data", "node-gyp", "rustup", "cargo"):
            self.assertTrue(os.path.isdir(os.path.join(cache, d)), d)
        for f in ("wk-build", "wk-heavy", "wk-tier", "seamtier.py", "toolenv.py", "wk-env.sh", "respolicy.py",
                  "sandboxdots.py"):
            self.assertTrue(os.path.isfile(os.path.join(ro, "bin", f)), f)
        self.assertTrue(os.access(os.path.join(ro, "bin", "wk-build"), os.X_OK))
        # Every placeholder rendered; the cache dir is writable in the sandbox.
        self.assertIn(cache, self.settings()["sandbox"]["filesystem"]["allowWrite"])
        n = int(env["GIT_CONFIG_COUNT"])
        pairs = [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(n)]
        self.assertIn(("url.https://github.com/.insteadOf", "git@github.com:"), pairs)   # no ssh in the sandbox


class ToolEnv(unittest.TestCase):
    P = "http://localhost:41234"

    def test_no_proxy_no_change(self):
        self.assertEqual(toolenv.proxy_env({"PATH": "/bin"}), {})

    def test_every_tool_gets_the_proxy(self):
        out = toolenv.proxy_env({"HTTPS_PROXY": self.P, "NO_PROXY": "localhost,127.0.0.1"})
        for k in ("https_proxy", "HTTP_PROXY", "http_proxy", "YARN_HTTPS_PROXY", "YARN_HTTP_PROXY",
                  "npm_config_https_proxy", "npm_config_proxy", "GLOBAL_AGENT_HTTPS_PROXY", "CARGO_HTTP_PROXY"):
            self.assertEqual(out[k], self.P, k)
        self.assertEqual(out["NODE_USE_ENV_PROXY"], "1")
        self.assertEqual(out["no_proxy"], "localhost,127.0.0.1")
        self.assertIn("-Dhttps.proxyHost=localhost -Dhttps.proxyPort=41234", out["JAVA_TOOL_OPTIONS"])
        self.assertIn("-Dhttp.nonProxyHosts='localhost|127.0.0.1'", out["JAVA_TOOL_OPTIONS"])
        self.assertNotIn("HTTPS_PROXY", out)                          # already set: never overridden

    def test_existing_values_are_kept(self):
        out = toolenv.proxy_env({"http_proxy": self.P, "YARN_HTTPS_PROXY": "http://other:1",
                                 "JAVA_TOOL_OPTIONS": "-Xmx1g"})
        self.assertNotIn("YARN_HTTPS_PROXY", out)
        self.assertEqual(out["HTTPS_PROXY"], self.P)
        self.assertTrue(out["JAVA_TOOL_OPTIONS"].startswith("-Xmx1g -Dhttp.proxyHost=localhost"))

    def test_pinned_node(self):
        import tempfile, shutil
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        for v in ("v20.18.0", "v20.19.2", "v22.16.0"):
            os.makedirs(os.path.join(d, "nvm", "versions", "node", v, "bin"))
            open(os.path.join(d, "nvm", "versions", "node", v, "bin", "node"), "w").close()
        repo = os.path.join(d, "repo")
        os.makedirs(os.path.join(repo, ".git"))
        os.makedirs(os.path.join(repo, "app", "src"))
        env = {"NVM_DIR": os.path.join(d, "nvm")}
        want = os.path.join(d, "nvm", "versions", "node", "{}", "bin")
        for pin, ver in (("20.19.2", "v20.19.2"), ("v20", "v20.19.2"), ("20.18", "v20.18.0"), ("22", "v22.16.0")):
            with open(os.path.join(repo, ".nvmrc"), "w") as fh:
                fh.write(pin + "\n")
            self.assertEqual(toolenv.pinned_node_bin(os.path.join(repo, "app", "src"), env), want.format(ver), pin)
        for pin in ("18", "lts/*", "node"):
            with open(os.path.join(repo, ".nvmrc"), "w") as fh:
                fh.write(pin)
            self.assertIsNone(toolenv.pinned_node_bin(repo, env), pin)
        os.unlink(os.path.join(repo, ".nvmrc"))
        self.assertIsNone(toolenv.pinned_node_bin(repo, env))

    def bash_env(self, cmd, env, cwd):
        return subprocess.run(["bash", "-c", cmd], env=env, cwd=cwd, capture_output=True, text=True, timeout=30)

    def test_bash_env_script(self):
        """wk-env.sh, sourced by a non-interactive bash through BASH_ENV, exports the derived vars. The shell
        runs in a directory of the test's own, never the test process's working directory: that is shared
        with every test before this one in the run, and a vanished one made toolenv.py fail (the flaky
        failure in a mixed run; test_bash_env_script_in_a_removed_directory below)."""
        import tempfile, shutil
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        env = {"PATH": os.environ["PATH"], "HOME": "/nonexistent", "HTTPS_PROXY": self.P,
               "BASH_ENV": os.path.join(BIN, "wk-env.sh")}
        r = self.bash_env("echo $YARN_HTTPS_PROXY $npm_config_proxy $NODE_USE_ENV_PROXY", env, d)
        if r.stdout.split() != [self.P, self.P, "1"]:  # wk-env.sh hides toolenv.py's errors: show them here
            t = subprocess.run(["python3", "-I", "-B", os.path.join(BIN, "toolenv.py"), "--sh"], env=env, cwd=d,
                               capture_output=True, text=True, timeout=30)
            self.fail(f"bash: {r.stdout!r} {r.stderr!r}; toolenv.py --sh: exit {t.returncode}, {t.stdout!r} "
                      f"{t.stderr[-2000:]!r}")
        env.pop("HTTPS_PROXY")
        r = self.bash_env("echo ok${YARN_HTTPS_PROXY:-}", env, d)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "ok"))

    def test_bash_env_script_in_a_removed_directory(self):
        """A shell whose working directory was removed still gets the proxy variables (no Node pin is
        read): toolenv.py no longer dies on getcwd()."""
        import tempfile, shutil
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        gone = os.path.join(d, "gone")
        os.mkdir(gone)
        env = {"PATH": os.environ["PATH"], "HOME": "/nonexistent", "HTTPS_PROXY": self.P}
        script = os.path.join(BIN, "wk-env.sh")
        r = self.bash_env(f"cd {gone} && rmdir {gone} && BASH_ENV={script} bash -c "
                          "'echo $YARN_HTTPS_PROXY $NODE_USE_ENV_PROXY'", env, d)
        self.assertEqual(r.stdout.split(), [self.P, "1"], r.stderr)

    def test_wk_heavy_passes_the_proxy_on(self):
        env = dict(os.environ, HTTPS_PROXY=self.P, WK_SYSTEMD_RUN="none", RES_STATE_DIR=os.path.join(
            os.environ.get("TMPDIR", "/tmp"), f"wkh-{os.getpid()}"), RES_SWAP_SAMPLE_SECONDS="0",
            WK_RESERVE_GIB="0", PYTHONDONTWRITEBYTECODE="1")
        for k in ("YARN_HTTPS_PROXY", "npm_config_https_proxy"):
            env.pop(k, None)
        r = subprocess.run([sys.executable, "-B", os.path.join(BIN, "wk-heavy"), "sh", "-c",
                            "echo $YARN_HTTPS_PROXY"], env=env, capture_output=True, text=True, timeout=120)
        import shutil
        shutil.rmtree(env["RES_STATE_DIR"], ignore_errors=True)
        if r.returncode == 75:
            self.skipTest("the machine is busy (wk-heavy's gate)")
        self.assertEqual(r.stdout.strip(), self.P, r.stderr)


class Prompt(WorkerHome):
    def setUp(self):
        super().setUp()
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="Implement the revoke flow and open a PR.", ts=self.ts))

    def run_task(self):
        self.render()
        self.queue(self.task(self.ts))
        self.dispatch()
        return self.prompt()

    def test_verify_before_every_push(self):
        p = self.run_task()
        self.assertIn("Verify before every push", p)
        for s in ("test, lint and type-check commands", "package.json", "CONTRIBUTING", ".github/workflows",
                  "Never claim a check passed if it did not run", "\"Verification\"", "pull request body",
                  "wk-build --preset", "Exit 69 means the builder is off", "through wk-heavy instead",
                  "commit first", "yarn install --immutable"):
            self.assertIn(s, p)

    def test_no_builder(self):
        self.set_worker(builder_host=None)
        p = self.run_task()
        self.assertIn("There is no builder machine", p)
        self.assertNotIn("wk-build --preset", p)
        self.assertIn("Verify before every push", p)


class Broker(WorkerHome):
    """The dispatcher runs the broker while the task runs, with the request dir in the task's settings."""

    def setUp(self):
        super().setUp()
        base = os.path.dirname(self.work_dir)
        self.fakes = os.path.join(base, "fakes")
        os.makedirs(self.fakes)
        for name, src in (("ssh", FAKE_SSH), ("bun", FAKE_BUN)):
            p = os.path.join(self.fakes, name)
            with open(p, "w") as fh:
                fh.write(src.replace("@DIR@", self.fakes))
            os.chmod(p, 0o755)
        with open(self.fake_claude, "w") as fh:
            fh.write(FAKE_CLAUDE_BUILD.replace("@LOG@", repr(self.claude_log))
                     .replace("@WK_BUILD@", repr(os.path.join(BIN, "wk-build"))))
        extra = dict(SW_SSH=os.path.join(self.fakes, "ssh"), SW_BUN=os.path.join(self.fakes, "bun"),
                     SW_BROKER_POLL_SECONDS="0.1", SW_REMOTE_CHECK=os.path.join(self.fakes, "remote-check-cli.ts"))
        self.env.update(extra)
        os.environ.update(extra)
        self.git("-C", self.repo, "remote", "add", "origin", "https://github.com/acme/wallet.git")
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="Run the checks on the builder please.", ts=self.ts))

    def test_wk_build_through_the_dispatcher(self):
        self.render()
        self.queue(self.task(self.ts))
        self.dispatch()
        with open(os.path.join(self.claude_log, "wk-build")) as fh:
            r = json.load(fh)
        self.assertEqual(r["code"], 0, r)
        self.assertIn("all 12 tests passed", r["out"])
        # The settings: this task's request dir is writable, and no other task's.
        with open(os.path.join(self.claude_log, "settings.json")) as fh:
            s = json.load(fh)
        builds = os.path.join(self.home, ".signal-worker-builds")
        reqdir = os.path.join(builds, TID)
        fs = s["sandbox"]["filesystem"]
        self.assertIn(reqdir, fs["allowWrite"])
        self.assertNotIn(builds, fs["allowWrite"])
        self.assertFalse(any(p.startswith(builds + "/") and p != reqdir for p in fs["allowWrite"] + fs["allowRead"]))
        self.assertEqual(s["env"]["WK_TASK_ID"], TID)
        self.assertEqual(s["env"]["WK_BUILDER"], "builder-test")
        self.assertEqual(s["env"]["WK_BUILD_RESULTS"],
                         os.path.join(self.home, ".signal-worker-ro", "tasks", TID, "builds"))
        # remote-check ran from the worktree on the task branch, with the builder remote in env only.
        with open(os.path.join(self.fakes, "bun-calls")) as fh:
            argv = fh.read().split()
        self.assertEqual(argv[1:3], ["run", f"worker/{TID}-run-checks-builder"])
        self.assertIn("--remote-repo", argv)
        self.assertEqual(argv[argv.index("--remote-repo") + 1], "work/wallet")
        with open(os.path.join(self.repo, ".git", "config")) as fh:
            self.assertNotIn("wk-builder", fh.read())
        # Recorded by the dispatcher: worker.log and the result file. The request dir is gone.
        builds_ev = [e for e in self.worker_log() if e["event"] == "build"]
        self.assertEqual([(e["status"], e["exit"], e["run_id"]) for e in builds_ev], [("passed", 0, "RUN-7")])
        md = self.outcome("done", TID)
        self.assertIn("Builder runs (wk-build, recorded by the dispatcher)", md)
        self.assertIn("passed, exit 0, run RUN-7", md)
        self.assertFalse(os.path.exists(reqdir))

    def test_no_request_is_recorded_as_none(self):
        with open(self.fake_claude, "w") as fh:
            fh.write("#!/bin/sh\ncat >/dev/null\necho done\n")
        self.render()
        self.queue(self.task(self.ts))
        self.dispatch()
        self.assertIn("None: the worker made no wk-build request.", self.outcome("done", TID))


if __name__ == "__main__":
    unittest.main()
