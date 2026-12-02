"""B9.9: session/launch.sh's --fingerprint, the fingerprint a launch writes, hooks through current/ when run from a
release, --approve-prompt --keep-previous, status.json's "session", and signal-agent-start rewritten for the release
layout. Temp HOME and agent home only; claude is /bin/true, the Signal daemon check is faked; nothing touches ~/bin,
~/.signal-agent* or the shared tree."""
import hashlib, json, os, shutil, stat, sys, tempfile, time, unittest

from common import REPO, config
from test_access_and_prompt import AgentSession
from test_worker_dispatch import load_dispatch
from worker_common import WorkerHome

sys.path.insert(0, os.path.join(REPO, "tools"))
import release  # noqa: E402

SHA_A, SHA_B = "a" * 12, "b" * 12


class Fingerprint(AgentSession):
    def fp(self, *args, launch=None):
        r = self.launch_at(launch, "--fingerprint", *args)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def launch_at(self, launch, *args, input=None):
        if launch is None:
            return self.launch(*args, input=input)
        import subprocess
        return subprocess.run(["bash", launch, *args], env=self.env, capture_output=True, text=True,
                              input=input if input is not None else "", timeout=60)

    def make_release(self, sha12):
        """<agent home>/releases/<sha12>/ with the repo's session/ and scripts/ (what launch.sh needs)."""
        d = os.path.join(self.dir, "releases", sha12)
        for sub in ("session", "scripts"):
            shutil.copytree(os.path.join(REPO, sub), os.path.join(d, sub),
                            ignore=shutil.ignore_patterns("__pycache__"))
        return os.path.join(d, "session", "launch.sh")

    def state(self):
        return os.path.join(self.home, ".local", "state", "signal-agent-session")

    def test_fingerprint_prints_hashes_and_writes_nothing(self):
        fp = self.fp()
        for k in ("settings", "mcp", "prompt", "fingerprint"):
            self.assertRegex(fp[k], r"^[0-9a-f]{64}$")
        self.assertIs(fp["prompt_approved"], False)
        self.assertIsNone(fp["release"])
        self.assertNotIn("--append-system-prompt-file", fp["cmd"])
        self.assertIn("--permission-mode", fp["cmd"])
        self.assertFalse(any("Keeping watch" in c for c in fp["cmd"]))
        self.assertNotIn("pid", fp)
        for p in (self.conf, self.state(), os.path.join(self.home, ".claude-signal-agent"), self.bot_dir):
            self.assertFalse(os.path.exists(p), p)
        self.assertEqual(self.fp()["fingerprint"], fp["fingerprint"])                  # stable
        self.assertEqual(self.fp("--", "--model", "x")["fingerprint"], fp["fingerprint"])   # extra args excluded

    def test_fingerprint_changes_with_the_prompt_and_says_when_it_is_approved(self):
        before = self.fp()
        r = self.launch("--approve-prompt", input="y\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        after = self.fp()
        self.assertIs(after["prompt_approved"], True)
        self.assertEqual(after["fingerprint"], before["fingerprint"])
        self.write_config(config(groups={"renamed": "x="}))
        changed = self.fp()
        self.assertNotEqual(changed["prompt"], before["prompt"])
        self.assertNotEqual(changed["fingerprint"], before["fingerprint"])
        self.assertEqual(changed["settings"], before["settings"])
        self.assertIs(changed["prompt_approved"], False)

    def test_release_dirs_register_hooks_through_current_and_fingerprint_alike(self):
        a, b = self.make_release(SHA_A), self.make_release(SHA_B)
        fa, fb = self.fp(launch=a), self.fp(launch=b)
        self.assertEqual((fa["release"], fb["release"]), (SHA_A, SHA_B))
        self.assertEqual(fa["fingerprint"], fb["fingerprint"], "the release a session runs from is not in it")
        self.assertNotEqual(fa["fingerprint"], self.fp()["fingerprint"], "a flat checkout's hooks differ")
        r = self.launch_at(a, "--render-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        hooks = os.path.join(self.dir, "current", "session", "hooks")
        cmds = [h["command"] for m in self.settings()["hooks"].values() for e in m for h in e["hooks"]]
        self.assertTrue(cmds)
        for c in cmds:
            self.assertIn(hooks + "/", c)
            self.assertNotIn(os.path.join("releases", SHA_A), c)

    def test_keep_previous_keeps_up_to_five_approved_prompts(self):
        r = self.launch("--keep-previous")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.launch("--approve-prompt", input="y\n").returncode, 0)
        first = self.fp()["prompt"]
        hashes = [first]
        for i in range(5):
            self.write_config(config(groups={f"g{i}": "x="}))
            r = self.launch("--approve-prompt", "--keep-previous", input="y\n")
            self.assertEqual(r.returncode, 0, r.stderr)
            hashes.insert(0, self.fp()["prompt"])
        with open(self.pin) as fh:
            lines = [ln.split()[0] for ln in fh if ln.strip()]
        self.assertEqual(lines, hashes[:5])                                  # newest first, at most 5
        self.assertNotIn(first, lines)
        self.write_config(config(groups={"g1": "x="}))                       # an earlier approved prompt
        self.assertIs(self.fp()["prompt_approved"], True)
        r = self.launch()                                                    # the pin check passes (no daemon later)
        self.assertNotIn("not the approved one", r.stderr)
        self.assertNotIn("has not been approved", r.stderr)
        self.write_config(config(groups={"g4": "x="}))
        self.assertEqual(self.launch("--approve-prompt", input="y\n").returncode, 0)   # a plain approve: one line
        with open(self.pin) as fh:
            self.assertEqual(len([ln for ln in fh if ln.strip()]), 1)
        self.write_config(config(groups={"g1": "x="}))
        self.assertIs(self.fp()["prompt_approved"], False)

    def test_a_launch_writes_the_fingerprint_before_exec(self):
        bindir = os.path.join(os.path.dirname(self.dir), "fakebin")
        os.makedirs(bindir)
        for b in ("bwrap", "socat"):
            with open(os.path.join(bindir, b), "w") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            os.chmod(os.path.join(bindir, b), 0o755)
        with open(self.path("daemonrpc.py"), "w") as fh:                      # the Signal daemon answers
            fh.write("import sys\nsys.exit(0)\n")
        self.env["PATH"] = bindir + ":" + self.env.get("PATH", "/usr/bin:/bin")
        self.assertEqual(self.launch("--approve-prompt", input="y\n").returncode, 0)
        want = self.fp()
        r = self.launch()                                                    # claude is /bin/true
        self.assertEqual(r.returncode, 0, r.stderr)
        p = os.path.join(self.state(), "session-fingerprint.json")
        with open(p) as fh:
            got = json.load(fh)
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        self.assertEqual(got["fingerprint"], want["fingerprint"])
        self.assertIsInstance(got["pid"], int)
        self.assertRegex(got["launched_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIsNone(got["release"])
        self.assertNotIn("prompt_approved", got)
        with open(os.path.join(self.conf, "first-prompt.md"), "rb") as fh:
            self.assertEqual(got["prompt"], hashlib.sha256(fh.read()).hexdigest())

    def test_a_release_launch_refuses_without_current_hooks(self):
        a = self.make_release(SHA_A)
        bindir = os.path.join(os.path.dirname(self.dir), "fakebin")
        os.makedirs(bindir)
        for b in ("bwrap", "socat"):
            with open(os.path.join(bindir, b), "w") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            os.chmod(os.path.join(bindir, b), 0o755)
        with open(self.path("daemonrpc.py"), "w") as fh:
            fh.write("import sys\nsys.exit(0)\n")
        self.env["PATH"] = bindir + ":" + self.env.get("PATH", "/usr/bin:/bin")
        self.assertEqual(self.launch_at(a, "--approve-prompt", input="y\n").returncode, 0)
        r = self.launch_at(a)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("does not point at a release with session/hooks", r.stderr)
        os.symlink(os.path.join("releases", SHA_A), os.path.join(self.dir, "current"))
        r = self.launch_at(os.path.join(self.dir, "current", "session", "launch.sh"))
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.state(), "session-fingerprint.json")) as fh:
            self.assertEqual(json.load(fh)["release"], SHA_A)


class StatusSession(WorkerHome):
    def test_status_snapshot_carries_the_session_fingerprint(self):
        d = load_dispatch()
        st = os.path.join(self.dir, "sas-state")
        os.makedirs(st)
        saved = os.environ.get("SAS_STATE_DIR")
        os.environ["SAS_STATE_DIR"] = st
        self.addCleanup(lambda: os.environ.pop("SAS_STATE_DIR") if saved is None else
                        os.environ.__setitem__("SAS_STATE_DIR", saved))
        self.assertIsNone(d.status_snapshot({}, time.time())["session"])
        with open(os.path.join(st, "session-fingerprint.json"), "w") as fh:
            json.dump({"fingerprint": "f" * 64, "pid": 42, "launched_at": "2026-12-01T00:00:00Z",
                       "release": SHA_A, "settings": "s"}, fh)
        self.assertEqual(d.status_snapshot({}, time.time())["session"],
                         {"fingerprint": "f" * 64, "pid": 42, "launched_at": "2026-12-01T00:00:00Z", "release": SHA_A})


class StartCommandForReleases(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="sga-start-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.home = os.path.join(self.dir, ".signal-agent")
        self.bin = os.path.join(self.dir, "bin")
        self.dest = os.path.join(self.bin, "signal-agent-start")

    def test_rewrites_ours_moves_a_foreign_one_aside_and_runs_current(self):
        os.makedirs(self.bin)
        with open(self.dest, "w") as fh:
            fh.write("#!/bin/sh\necho hand-written\n")
        p = release.write_start_command(self.home, self.bin, log=lambda m: None)
        self.assertEqual(p, self.dest)
        asides = [n for n in os.listdir(self.bin) if ".pre-repo." in n]
        self.assertEqual(len(asides), 1)
        with open(self.dest) as fh:
            body = fh.read()
        self.assertIn(release.START_MARKER, body.splitlines())
        with open(os.path.join(REPO, "install.sh")) as fh:
            self.assertIn(f'START_MARKER="{release.START_MARKER}"', fh.read())
        self.assertIn(os.path.join(self.home, "current", "session", "launch.sh"), body)
        self.assertTrue(os.access(self.dest, os.X_OK))
        release.write_start_command(self.home, self.bin, log=lambda m: None)   # ours: replaced in place
        self.assertEqual(len([n for n in os.listdir(self.bin) if ".pre-repo." in n]), 1)
        # it runs current's launch.sh, with the args passed on
        sess = os.path.join(self.home, "releases", SHA_A, "session")
        os.makedirs(sess)
        with open(os.path.join(sess, "launch.sh"), "w") as fh:
            fh.write('echo "ran $SIGNAL_AGENT_HOME $*"\n')
        os.symlink(os.path.join("releases", SHA_A), os.path.join(self.home, "current"))
        import subprocess
        env = {k: v for k, v in os.environ.items() if k != "SIGNAL_AGENT_HOME"}
        r = subprocess.run([self.dest, "--dry-run"], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.stdout.strip(), f"ran {self.home} --dry-run")

    def test_install_sh_start_command_follows_current_on_a_b9_install(self):
        import subprocess
        units = os.path.join(self.dir, "units")
        os.makedirs(units)
        os.makedirs(os.path.join(self.home, "releases", SHA_A, "session"))
        open(os.path.join(self.home, "releases", SHA_A, "session", "launch.sh"), "w").close()
        os.symlink(os.path.join("releases", SHA_A), os.path.join(self.home, "current"))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SAS_", "SIGNAL_AGENT_"))}
        env.update(HOME=self.dir, SIGNAL_AGENT_HOME=self.home, SIGNAL_AGENT_BIN_DIR=self.bin,
                   SAS_SYSTEMD_USER_DIR=units, SIGNAL_AGENT_READ_USER="")

        def install():
            r = subprocess.run(["bash", os.path.join(REPO, "install.sh"), "--start-command"], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(self.dest) as fh:
                return fh.read()
        self.assertIn(os.path.join(REPO, "session", "launch.sh"), install())          # pre-B9: the checkout
        open(os.path.join(units, "signal-worker.service"), "w").close()
        self.assertIn(os.path.join(self.home, "current", "session", "launch.sh"), install())

    def test_default_bin_dir_follows_the_env(self):
        saved = os.environ.get("SIGNAL_AGENT_BIN_DIR")
        os.environ["SIGNAL_AGENT_BIN_DIR"] = self.bin
        self.addCleanup(lambda: os.environ.pop("SIGNAL_AGENT_BIN_DIR") if saved is None else
                        os.environ.__setitem__("SIGNAL_AGENT_BIN_DIR", saved))
        self.assertEqual(release.start_command_path(), self.dest)


if __name__ == "__main__":
    unittest.main()
