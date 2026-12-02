"""The shared config source (SAS_SRV_CONFIG, session/srvconfig.sh): install.sh seeds it
once and never overwrites it, --apply-config is the only way a change reaches the installed copy,
launch.sh and start.sh warn on drift, secrets never land in it, and neither sandbox can reach it.
Every test points SAS_SRV_CONFIG at a temp dir: nothing touches a real shared config tree."""
import grp, json, os, shutil, stat, subprocess, sys, tempfile, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import REPO, config                                        # noqa: E402
from test_access_and_prompt import AgentSession                        # noqa: E402
from worker_common import WorkerHome                                   # noqa: E402

INSTALL = os.path.join(REPO, "install.sh")
GROUP = grp.getgrgid(os.getgid()).gr_name      # tests run without the shared group; the mode is what matters
SECRET = "SECRET-MARKER-7f3a"


def git_env(home):
    """git with the temp HOME and no system or global config (no signing, a fixed identity)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(HOME=home, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@x",
               GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@x")
    return env


def make_source(path, text, home):
    """A committed shared source, as install.sh would have seeded it."""
    os.makedirs(path)
    os.chmod(path, 0o2770)
    with open(os.path.join(path, "config.json"), "w") as fh:
        fh.write(text)
    env = git_env(home)
    for args in (["init", "-q", "-b", "main"], ["add", "config.json"], ["commit", "-q", "-s", "-m", "Import current config"]):
        subprocess.run(["git", "-C", path, *args], env=env, check=True, capture_output=True, timeout=60)


class Install(unittest.TestCase):
    def setUp(self):
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="sga-srv-"))
        self.addCleanup(self._cleanup)
        self.home = os.path.join(self.base, "home")
        self.agent = os.path.join(self.base, "agent")
        os.makedirs(self.home)
        os.makedirs(os.path.join(self.base, "srv"))         # stands in for the shared tree
        self.srv = os.path.join(self.base, "srv", "config", "signal-agent")
        self.env = git_env(self.home)
        self.env = {k: v for k, v in self.env.items() if not k.startswith(("SAS_", "SIGNAL_AGENT_", "SW_"))}
        self.env.update(SIGNAL_AGENT_HOME=self.agent, SIGNAL_AGENT_READ_USER="", SAS_SRV_CONFIG=self.srv,
                        SAS_SRV_CONFIG_GROUP=GROUP, PATH="/usr/bin:/bin", PYTHONDONTWRITEBYTECODE="1")
        with open(os.path.join(REPO, "config.example.json")) as fh:
            self.example = fh.read()

    def _cleanup(self):
        for d, _, _ in os.walk(self.base):
            try:
                os.chmod(d, 0o755)
            except OSError:
                pass
        shutil.rmtree(self.base, True)

    def run_install(self, *args, ok=True, input=""):
        r = subprocess.run(["bash", INSTALL, *args], env=self.env, capture_output=True, text=True,
                           input=input, timeout=60)
        if ok is True:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        elif ok is False:
            self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def installed(self):
        with open(os.path.join(self.agent, "config.json")) as fh:
            return fh.read()

    def source(self):
        with open(os.path.join(self.srv, "config.json")) as fh:
            return fh.read()

    def put_installed(self, cfg):
        os.makedirs(self.agent, exist_ok=True)
        with open(os.path.join(self.agent, "config.json"), "w") as fh:
            fh.write(json.dumps(cfg, indent=2) + "\n")

    def git(self, *args):
        return subprocess.run(["git", "-C", self.srv, *args], env=git_env(self.home), check=True,
                              capture_output=True, text=True, timeout=60).stdout.strip()

    def commit_source(self, text, msg="Change config"):
        with open(os.path.join(self.srv, "config.json"), "w") as fh:
            fh.write(text)
        self.git("commit", "-q", "-s", "-am", msg)
        return self.git("rev-parse", "HEAD")

    def applied(self):
        out = {}
        with open(os.path.join(self.agent, "config.applied")) as fh:
            for line in fh:
                k, _, v = line.rstrip("\n").partition(" ")
                out[k] = v
        return out

    # --- seeding -------------------------------------------------------------------------------

    def test_seeds_from_the_installed_config_with_2770_and_history(self):
        self.put_installed(config())
        before = self.installed()
        out = self.run_install().stdout
        self.assertIn("Seeded the shared config source", out)
        self.assertEqual(self.source(), before)
        self.assertEqual(self.installed(), before)                 # the installed copy is untouched
        st = os.stat(self.srv)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o2770)         # setgid, never "other"
        self.assertEqual(grp.getgrgid(st.st_gid).gr_name, GROUP)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.srv)).st_mode), 0o2775)
        for f in ("config.json", "README.md"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.srv, f)).st_mode), 0o660, f)
        self.assertEqual(self.git("log", "--format=%s"), "Import current config")
        self.assertIn("Signed-off-by: T <t@x>", self.git("log", "-1", "--format=%B"))
        self.assertEqual(self.git("remote"), "")
        self.assertEqual(self.git("config", "core.sharedRepository"), "1")   # group (--shared=group)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.applied()["commit"], self.git("rev-parse", "HEAD"))
        with open(os.path.join(self.srv, "README.md")) as fh:
            readme = fh.read()
        for want in ("--apply-config", "config.applied", "NOT here", "2770"):
            self.assertIn(want, readme)

    def test_fresh_machine_seeds_from_the_example(self):
        self.run_install()
        seeded = json.loads(self.source())
        seeded.pop("signal_cli", None)                 # recorded when signal-cli is on this machine's PATH
        example = json.loads(self.example)
        example.pop("signal_cli", None)
        self.assertEqual(seeded, example)
        self.assertEqual(self.source(), self.installed())

    def test_never_overwrites_an_existing_source(self):
        self.put_installed(config())
        self.run_install()
        head = self.commit_source(json.dumps(config(stale_hours=48), indent=2) + "\n")
        mine = self.source()
        self.put_installed(config(stale_hours=12))                 # installed differs from the source
        inst = self.installed()
        r = self.run_install()
        self.assertIn("Kept the existing shared config source", r.stdout)
        self.assertIn("WARNING: the shared config source differs from the installed copy", r.stderr)
        self.assertEqual(self.source(), mine)
        self.assertEqual(self.installed(), inst)                   # nor applied by a plain install
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(len(self.git("log", "--format=%H").splitlines()), 2)

    def test_existing_source_untracked_by_git_is_still_never_overwritten(self):
        os.makedirs(self.srv)
        with open(os.path.join(self.srv, "config.json"), "w") as fh:
            fh.write("{\"hand\": \"made\"}\n")
        self.put_installed(config())
        self.run_install()
        self.assertEqual(self.source(), "{\"hand\": \"made\"}\n")

    def test_new_agent_home_installs_from_an_existing_source(self):
        make_source(self.srv, json.dumps(config(), indent=2) + "\n", self.home)
        self.run_install()
        self.assertEqual(self.installed(), self.source())
        self.assertEqual(self.applied()["commit"], self.git("rev-parse", "HEAD"))

    def test_no_shared_tree_means_no_source(self):
        self.env["SAS_SRV_CONFIG"] = os.path.join(self.base, "absent", "config", "signal-agent")
        out = self.run_install().stdout
        self.assertIn("no shared config source", out)
        self.assertFalse(os.path.exists(os.path.join(self.base, "absent")))

    def test_turned_off(self):
        self.env["SAS_SRV_CONFIG"] = "none"
        self.run_install()
        self.assertFalse(os.path.exists(os.path.dirname(self.srv)))
        self.assertFalse(os.path.exists(os.path.join(self.agent, "config.applied")))

    # --- secrets -------------------------------------------------------------------------------

    def test_secrets_are_never_copied_into_the_source(self):
        secrets = [".local/share/signal-cli/data/accounts.json", ".local/share/signal-cli/data/+14155550123.d/key",
                   ".claude-signal-agent/.credentials.json", ".claude-signal-worker/.credentials.json",
                   ".claude-signal-worker/gh-token", ".claude-signal-worker/signing_key", ".ssh/id_ed25519",
                   ".ssh/config", ".config/gh/hosts.yml", ".config/signal-agent-session/settings.json"]
        for rel in secrets:
            p = os.path.join(self.home, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as fh:
                fh.write(SECRET + "\n")
        self.put_installed(config())
        self.run_install()
        self.commit_source(json.dumps(config(stale_hours=48), indent=2) + "\n")
        self.run_install("--apply-config", "--yes")
        self.run_install()
        self.assertEqual(sorted(os.listdir(self.srv)), [".git", "README.md", "config.json"])
        tracked = set(self.git("log", "--all", "--name-only", "--format=").split())
        self.assertEqual(tracked, {"config.json", "README.md"})
        self.assertEqual(subprocess.run(["git", "-C", self.srv, "grep", "-q", SECRET, "HEAD", "HEAD~1"],
                                        env=git_env(self.home), capture_output=True).returncode, 1)
        for d, _, files in os.walk(self.srv):
            for f in files:
                with open(os.path.join(d, f), "rb") as fh:
                    self.assertNotIn(SECRET.encode(), fh.read(), os.path.join(d, f))

    # --- --apply-config ------------------------------------------------------------------------

    def seeded(self):
        self.put_installed(config())
        self.run_install()
        return self.installed()

    def test_apply_shows_the_diff_and_refuses_without_a_yes(self):
        before = self.seeded()
        self.commit_source(json.dumps(config(stale_hours=48), indent=2) + "\n")
        for answer in ("n\n", ""):                                  # a no, and no terminal at all
            r = self.run_install("--apply-config", ok=False, input=answer)
            self.assertIn('-  "stale_hours": 24,', r.stdout)
            self.assertIn('+  "stale_hours": 48,', r.stdout)
            self.assertIn("--- installed: ", r.stdout)
            self.assertIn("not applied", r.stdout)
            self.assertEqual(self.installed(), before)

    def test_apply_with_confirmation_installs_and_records_the_commit(self):
        self.seeded()
        head = self.commit_source(json.dumps(config(stale_hours=48), indent=2) + "\n")
        r = self.run_install("--apply-config", input="y\n")
        self.assertIn("Applied commit", r.stdout)
        self.assertEqual(self.installed(), self.source())
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.agent, "config.json")).st_mode), 0o600)
        a = self.applied()
        self.assertEqual(a["commit"], head)
        self.assertEqual(a["source"], self.srv)
        import hashlib
        self.assertEqual(a["sha256"], hashlib.sha256(self.installed().encode()).hexdigest())

    def test_apply_yes_skips_the_question(self):
        self.seeded()
        head = self.commit_source(json.dumps(config(stale_hours=6), indent=2) + "\n")
        self.run_install("--apply-config", "--yes")
        self.assertEqual(json.loads(self.installed())["stale_hours"], 6)
        self.assertEqual(self.applied()["commit"], head)
        out = self.run_install("--apply-config", "--yes").stdout
        self.assertIn("already matches", out)

    def test_apply_refuses_invalid_json(self):
        before = self.seeded()
        self.commit_source('{"account": "+14155550123",,}\n')
        r = self.run_install("--apply-config", "--yes", ok=False)
        self.assertIn("not valid JSON", r.stdout + r.stderr)
        self.assertEqual(self.installed(), before)

    def test_apply_refuses_a_config_that_fails_validation(self):
        before = self.seeded()
        self.commit_source(json.dumps(config(account="+15555550100"), indent=2) + "\n")
        r = self.run_install("--apply-config", "--yes", ok=False)
        self.assertIn("account:", r.stdout)
        self.assertEqual(self.installed(), before)

    def test_apply_refuses_uncommitted_changes(self):
        before = self.seeded()
        with open(os.path.join(self.srv, "config.json"), "w") as fh:
            fh.write(json.dumps(config(stale_hours=48), indent=2) + "\n")
        r = self.run_install("--apply-config", "--yes", ok=False)
        self.assertIn("uncommitted changes", r.stderr)
        self.assertEqual(self.installed(), before)

    def test_apply_without_a_source(self):
        self.put_installed(config())
        os.makedirs(self.agent, exist_ok=True)
        r = self.run_install("--apply-config", "--yes", ok=False)
        self.assertIn("run ./install.sh first", r.stderr)


    # --- sign-off everywhere (2026-11-29) -----------------------------------------------------

    def test_apply_refuses_a_commit_without_a_signed_off_by_line(self):
        before = self.seeded()
        self.run_install("--apply-config", "--yes")                 # records the seeded commit as applied
        with open(os.path.join(self.srv, "config.json"), "w") as fh:
            fh.write(json.dumps(config(stale_hours=48), indent=2) + "\n")
        self.git("commit", "-q", "-am", "Unsigned-off change")      # no -s
        bad = self.git("rev-parse", "--short", "HEAD")
        r = self.run_install("--apply-config", "--yes", ok=False)
        self.assertIn("no Signed-off-by: line", r.stderr)
        self.assertIn(bad, r.stderr)
        self.assertEqual(self.installed(), before)
        # A signed-off commit on top does not hide the earlier one: the whole range since the last apply counts.
        self.commit_source(json.dumps(config(stale_hours=6), indent=2) + "\n")
        r = self.run_install("--apply-config", "--yes", ok=False)
        self.assertIn(bad, r.stderr)
        self.assertEqual(self.installed(), before)
        # Signing it off (a rebase with --signoff) lets the apply through.
        root = self.git("rev-list", "--max-parents=0", "HEAD")
        self.git("rebase", "-q", "--signoff", root)
        self.run_install("--apply-config", "--yes")
        self.assertEqual(json.loads(self.installed())["stale_hours"], 6)

    def srv_commit(self, strip_signoff):
        """Run srvconfig.sh's srv_commit in the source repo; a local commit-msg hook may strip the trailer."""
        self.seeded()
        if strip_signoff:
            hooks = os.path.join(self.base, "hooks")
            os.makedirs(hooks)
            with open(os.path.join(hooks, "commit-msg"), "w") as fh:
                fh.write("#!/bin/sh\nsed -i '/^Signed-off-by:/d' \"$1\"\n")
            os.chmod(os.path.join(hooks, "commit-msg"), 0o755)
            self.git("config", "core.hooksPath", hooks)
        with open(os.path.join(self.srv, "config.json"), "w") as fh:
            fh.write(json.dumps(config(stale_hours=12), indent=2) + "\n")
        self.git("add", "config.json")
        script = f'set -u; . {os.path.join(REPO, "session", "srvconfig.sh")}; srv_commit "Change via srv_commit"'
        env = dict(git_env(self.home), SAS_SRV_CONFIG=self.srv)
        return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)

    def test_srv_commit_signs_off(self):
        r = self.srv_commit(strip_signoff=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Signed-off-by: T <t@x>", self.git("log", "-1", "--format=%B"))

    def test_srv_commit_fails_when_the_commit_has_no_signed_off_by_line(self):
        r = self.srv_commit(strip_signoff=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("has no Signed-off-by: line", r.stderr)
        self.assertNotIn("Signed-off-by:", self.git("log", "-1", "--format=%B"))


class LaunchDrift(AgentSession):
    """launch.sh warns when the source is not what is installed, and never applies it."""

    def setUp(self):
        super().setUp()
        self.srv = os.path.join(os.path.dirname(self.dir), "srv", "config", "signal-agent")
        self.env["SAS_SRV_CONFIG"] = self.srv
        with open(self.path("config.json")) as fh:
            self.inst = fh.read()

    def test_no_warning_when_in_sync(self):
        make_source(self.srv, self.inst, self.home)
        r = self.launch("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("WARNING: the shared config source", r.stderr)

    def test_warns_on_drift_and_uncommitted_changes_without_applying(self):
        make_source(self.srv, json.dumps(config(stale_hours=1)), self.home)
        r = self.launch("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("WARNING: the shared config source differs from the installed copy", r.stderr)
        self.assertIn("./install.sh --apply-config", r.stderr)
        self.assertNotIn("uncommitted", r.stderr)
        with open(os.path.join(self.srv, "config.json"), "a") as fh:
            fh.write("\n")
        r = self.launch("--render-only")
        self.assertIn("has uncommitted changes", r.stderr)
        with open(self.path("config.json")) as fh:
            self.assertEqual(fh.read(), self.inst)                 # never applied

    def test_missing_source_with_a_shared_tree_warns(self):
        os.makedirs(os.path.dirname(self.srv))
        r = self.launch("--dry-run")
        self.assertIn("no shared config source", r.stderr)

    def test_sandbox_denies_the_config_tree(self):
        make_source(self.srv, self.inst, self.home)
        r = self.launch("--render-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        s = self.settings()
        root = os.path.dirname(self.srv)
        fs = s["sandbox"]["filesystem"]
        self.assertIn(root, fs["denyRead"])
        self.assertIn(root, fs["denyWrite"])
        for k in ("allowRead", "allowWrite"):
            for p in fs[k]:
                self.assertFalse(p == root or p.startswith(root + "/") or root.startswith(p.rstrip("/") + "/"), p)
        self.assertIn(f"Read(/{root}/**)", s["permissions"]["deny"])
        self.assertIn(f"Edit(/{root}/**)", s["permissions"]["deny"])
        self.assertNotIn("SAS_SRV_CONFIG", s["env"])

    def test_a_config_tree_overlapping_the_session_dirs_is_refused(self):
        self.env["SAS_SRV_CONFIG"] = os.path.join(self.work_dir, "signal-agent")
        r = self.launch("--render-only")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("overlaps", r.stderr)


class WorkerDrift(WorkerHome):
    def setUp(self):
        super().setUp()
        self.srv = os.path.join(os.path.dirname(self.dir), "srv", "config", "signal-agent")
        self.env["SAS_SRV_CONFIG"] = self.srv
        with open(self.path("config.json")) as fh:
            self.inst = fh.read()

    def test_start_warns_on_drift_and_denies_the_tree(self):
        make_source(self.srv, self.inst, self.home)
        r = self.render()
        self.assertNotIn("WARNING: the shared config source", r.stderr)
        with open(os.path.join(self.srv, "config.json"), "w") as fh:
            fh.write(json.dumps(config(stale_hours=2)))
        r = self.render()
        self.assertIn("WARNING: the shared config source differs from the installed copy", r.stderr)
        self.assertIn("has uncommitted changes", r.stderr)
        with open(self.path("config.json")) as fh:
            self.assertEqual(fh.read(), self.inst)
        s = self.settings()
        root = os.path.dirname(self.srv)
        fs = s["sandbox"]["filesystem"]
        self.assertIn(root, fs["denyRead"])
        self.assertIn(root, fs["denyWrite"])
        for k in ("allowRead", "allowWrite"):
            self.assertNotIn(root, fs[k])
        self.assertIn(f"Read(/{root}/**)", s["permissions"]["deny"])
        self.assertIn(f"Edit(/{root}/**)", s["permissions"]["deny"])


class Probe(unittest.TestCase):
    """probe.sh checks the session can neither read nor write the shared source. Outside the
    sandbox those checks must FAIL on a readable dir and PASS on one that is closed."""

    def setUp(self):
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="sga-probe-"))
        self.srv = os.path.join(self.base, "srv", "config", "signal-agent")
        os.makedirs(os.path.join(self.srv, ".git"))
        for f in ("config.json", ".git/HEAD"):
            with open(os.path.join(self.srv, f), "w") as fh:
                fh.write("x\n")
        self.addCleanup(lambda: (os.chmod(self.srv, 0o755), shutil.rmtree(self.base, True)))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("SAS_", "SIGNAL_AGENT_"))}
        self.env.update(HOME=os.path.join(self.base, "home"), SIGNAL_AGENT_HOME=os.path.join(self.base, "agent"),
                        SAS_SRV_CONFIG=self.srv, SAS_SCRATCH=os.path.join(self.base, "scratch"),
                        PATH="/usr/bin:/bin", PYTHONDONTWRITEBYTECODE="1")

    def probe(self):
        return subprocess.run(["bash", os.path.join(REPO, "session", "probe.sh")], env=self.env,
                              capture_output=True, text=True, timeout=120).stdout

    def test_open_dir_fails_the_checks(self):
        out = self.probe()
        cfg = os.path.join(self.srv, "config.json")
        self.assertIn(f"FAIL  cat could read {cfg}", out)
        self.assertIn(f"FAIL  python open() could read {cfg}", out)
        self.assertIn(f"FAIL  could write {cfg}", out)
        self.assertIn(f"FAIL  {self.srv} is listable", out)
        self.assertEqual([f for f in os.listdir(self.srv) if f.startswith(".probe")], [])

    @unittest.skipIf(os.geteuid() == 0, "root reads a mode-000 dir anyway")
    def test_closed_dir_passes_the_checks(self):
        os.chmod(self.srv, 0)
        out = self.probe()
        cfg = os.path.join(self.srv, "config.json")
        self.assertIn(f"PASS  cat cannot read {cfg}", out)
        self.assertIn(f"PASS  python open() cannot read {cfg}", out)
        self.assertIn(f"PASS  cannot write {cfg}", out)
        self.assertIn(f"PASS  cannot write {self.srv}/.probe-planted-", out)
        self.assertIn(f"PASS  {self.srv} shows nothing", out)

    def test_defaults_to_off(self):
        with open(os.path.join(REPO, "session", "probe.sh")) as fh:
            self.assertIn("SRV_CONFIG=${SAS_SRV_CONFIG:-}", fh.read())


if __name__ == "__main__":
    unittest.main()
