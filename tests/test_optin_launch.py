"""Opt-in on the session side: the first prompt has no worker text with the worker off, launch.sh needs no
shared-tree paths and no `direct` entry or single group, the shared config source and the read ACLs are off
unless configured, config.example.json is ready for --check, and the signing / sign-off relaxations are inert
outside test mode. Everything runs in a temp HOME and temp agent home; the real config, state and output
directories are never touched."""
import copy, getpass, json, os, shutil, stat, subprocess, sys, tempfile, unittest

from common import REPO, AGENT, GROUP, OTHER_GROUP, OWNER, SHARED_ROOT, SITE_TOKENS, AgentHome, config

LAUNCH = os.path.join(REPO, "session", "launch.sh")
INSTALL = os.path.join(REPO, "install.sh")
WORKER_BLOCK = {"level": "pr", "repos": {"wallet": "/tmp/nonexistent-work_dir/wallet"}, "repos_root": "/tmp/nonexistent-work_dir"}


class Plain(AgentHome):
    """launch.sh with no shared tree anywhere: only HOME and the agent home exist."""

    def setUp(self):
        super().setUp()
        for k in ("SAS_SCRATCH", "SAS_DEV_CLAUDE_MD", "SAS_SRV_CONFIG", "SAS_BOT_DIR", "SAS_WORK_DIR"):
            self.env.pop(k, None)
        self.env.update(SIGNAL_AGENT_DATA=self.data, SAS_CLAUDE="/bin/true",
                        SW_CLAUDE_DIR=os.path.join(self.home, ".claude-signal-worker"))
        self.conf = os.path.join(self.home, ".config", "signal-agent-session")
        self.addCleanup(self._unlock)

    def _unlock(self):
        for d, _, _ in os.walk(os.path.dirname(self.dir)):
            try:
                os.chmod(d, 0o755)
            except OSError:
                pass

    def launch(self, *args):
        return subprocess.run(["bash", LAUNCH, *args], env=self.env, capture_output=True, text=True, input="",
                              timeout=60)

    def prompt(self, **over):
        over.setdefault("session_hardening", False)
        self.write_config(config(**over))
        r = self.launch("--render-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.conf, "first-prompt.md")) as fh:
            return fh.read()


class PromptIsOptIn(Plain):
    WORKER_TEXT = ("task.py submit", "Development work", "TASK FINISHED", "task.py health", "DISPATCHER", "CI re-runs")

    def test_worker_off_prompt_has_no_worker_text(self):
        for blk in ({}, {"level": "off"}):
            text = self.prompt(worker=blk) if blk else self.prompt()
            for w in self.WORKER_TEXT:
                self.assertNotIn(w, text, w)
            self.assertNotIn("@@", text)

    def test_worker_on_prompt_has_the_worker_sections(self):
        text = self.prompt(worker=WORKER_BLOCK)
        for w in ("task.py submit", "Development work", "TASK FINISHED"):
            self.assertIn(w, text, w)
        self.assertNotIn("@@", text)

    def test_prompt_has_no_site_strings(self):
        for text in (self.prompt(), self.prompt(worker=WORKER_BLOCK)):
            for s in SITE_TOKENS:
                if s != getpass.getuser():          # the prompt names the Unix user the tests run as
                    self.assertNotIn(s, text, s)

    def test_session_hardening_option_is_explicit(self):
        off, on = self.prompt(), self.prompt(session_hardening=True)
        self.assertNotIn("speak only when @mentioned", off)
        self.assertIn("speak only when @mentioned", on)


class MainStyleConfig(Plain):
    def test_no_direct_and_two_groups_still_render_and_launch_dry(self):
        cfg = config(groups={"main": GROUP, "other": OTHER_GROUP}, session_hardening=False)
        cfg.pop("direct")
        self.write_config(cfg)
        r = self.launch("--render-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.conf, "first-prompt.md")) as fh:
            text = fh.read()
        self.assertIn("`main`", text)
        self.assertIn("`other`", text)
        self.assertIn(OWNER, text)                     # the owner is the first admin
        self.assertIn("No direct chat is configured", text)
        r = self.launch("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_the_worker_needs_a_direct_chat(self):
        cfg = config(worker=WORKER_BLOCK)
        cfg.pop("direct")
        self.write_config(cfg)
        r = self.launch("--approve-prompt")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("direct", r.stderr)


class NoSrvDev(Plain):
    def test_defaults_come_from_home_and_config_not_srv_dev(self):
        self.write_config(config())
        r = self.launch("--render-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        work = os.path.join(self.home, "signal-agent-work")
        notes = os.path.join(self.data, "notes")
        self.assertTrue(os.path.isdir(work))
        self.assertTrue(os.path.isdir(notes))
        with open(os.path.join(self.conf, "settings.json")) as fh:
            s = json.load(fh)
        granted = s["permissions"]["additionalDirectories"] + s["sandbox"]["filesystem"]["allowWrite"]
        self.assertFalse([p for p in granted if p.startswith(SHARED_ROOT)], granted)
        self.assertIn(work, granted)
        self.assertNotIn(SITE_TOKENS[3], r.stdout + r.stderr)
        self.assertNotIn("srv/dev/config", r.stdout + r.stderr)

    def test_work_and_notes_dirs_follow_config(self):
        work, notes = os.path.join(self.home, "w"), os.path.join(self.home, "n")
        self.write_config(config(work_dir=work, notes_dir=notes))
        self.assertEqual(self.launch("--render-only").returncode, 0)
        self.assertTrue(os.path.isdir(work) and os.path.isdir(notes))

    def test_launch_scripts_are_bash32_safe(self):
        for f in ("session/launch.sh", "session/readacl.sh"):
            with open(os.path.join(REPO, f)) as fh:
                text = fh.read()
            code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#") and "# not mapfile" not in l)
            self.assertNotIn("mapfile", code, f)
            self.assertNotIn('"${EXTRA[@]}"', code.replace('${EXTRA[@]+"${EXTRA[@]}"}', ""), f)

    def test_the_sandbox_tools_are_required_on_linux_only(self):
        with open(LAUNCH) as fh:
            text = fh.read()
        self.assertIn('[ "$(uname -s)" = Linux ] && need="bwrap socat $need"', text)


class OffUnlessConfigured(unittest.TestCase):
    def sh(self, script, **env):
        e = dict(os.environ, **env)
        for k in ("SAS_SRV_CONFIG", "SAS_SRV_CONFIG_GROUP", "SIGNAL_AGENT_READ_USER"):
            if k not in env:
                e.pop(k, None)
        return subprocess.run(["bash", "-c", script], env=e, capture_output=True, text=True, timeout=30)

    def test_shared_config_source_is_off_by_default(self):
        r = self.sh(f'. "{REPO}/session/srvconfig.sh"; if srv_enabled; then echo on; else echo off; fi')
        self.assertEqual(r.stdout.strip(), "off", r.stderr)

    def test_read_user_is_off_by_default(self):
        d = tempfile.mkdtemp(prefix="sga-ro-")
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "config.json"), "w") as fh:
            json.dump(config(), fh)
        r = self.sh(f'AGENT_HOME="{d}"; AGENT_DATA="{d}-data"; . "{REPO}/session/readacl.sh"; echo "[$(readacl_user)]"')
        self.assertEqual(r.stdout.strip(), "[]", r.stderr)

    def test_worker_state_is_covered_only_when_the_worker_is_on(self):
        d = tempfile.mkdtemp(prefix="sga-ro-")
        self.addCleanup(shutil.rmtree, d, True)
        script = f'AGENT_HOME="{d}"; AGENT_DATA="{d}-data"; . "{REPO}/session/readacl.sh"; readacl_targets'
        with open(os.path.join(d, "config.json"), "w") as fh:
            json.dump(config(), fh)
        self.assertNotIn("signal-worker", self.sh(script).stdout)
        with open(os.path.join(d, "config.json"), "w") as fh:
            json.dump(config(worker=WORKER_BLOCK), fh)
        self.assertIn("signal-worker", self.sh(script).stdout)

    def test_example_config_has_no_personal_defaults(self):
        with open(os.path.join(REPO, "config.example.json")) as fh:
            c = json.load(fh)
        self.assertEqual(c["read_user"], "")
        self.assertNotIn("worker", c)
        text = json.dumps(c)
        for s in SITE_TOKENS:
            self.assertNotIn(s, text, s)


class ExampleConfigCheck(unittest.TestCase):
    def check(self, cfg, **extra):
        home = tempfile.mkdtemp(prefix="sga-chk-")
        self.addCleanup(shutil.rmtree, home, True)
        agent = os.path.join(home, "agent")
        os.makedirs(agent)
        bindir = os.path.join(home, "bin")
        os.makedirs(bindir)
        fake = os.path.join(bindir, "signal-cli")
        with open(fake, "w") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(fake, 0o755)
        with open(os.path.join(agent, "config.json"), "w") as fh:
            json.dump(cfg, fh)
        env = dict(os.environ, HOME=home, SIGNAL_AGENT_HOME=agent, PATH=bindir + os.pathsep + os.environ["PATH"])
        for k in ("SAS_SRV_CONFIG", "SIGNAL_AGENT_DATA", "SW_REQUIRE_SIGNED", "SW_SIGNOFF_CHECK"):
            env.pop(k, None)
        env.update(extra)
        return subprocess.run(["bash", INSTALL, "--check"], env=env, capture_output=True, text=True, timeout=60)

    def test_unedited_example_fails_only_on_the_identity_placeholders(self):
        with open(os.path.join(REPO, "config.example.json")) as fh:
            cfg = json.load(fh)
        r = self.check(cfg)
        self.assertNotEqual(r.returncode, 0)                  # the account, UUIDs and group ids are yours to fill
        self.assertNotIn("worker", r.stdout)                  # ...but nothing about the worker or its paths
        self.assertNotIn("does not exist", r.stdout)

    def test_example_with_identity_filled_in_passes_check(self):
        with open(os.path.join(REPO, "config.example.json")) as fh:
            cfg = json.load(fh)
        owner = "0b0b0b0b-1111-4111-8111-000000000002"
        cfg.update(account="+14155550123", agent_uuid=AGENT, groups={"main": GROUP},
                   direct={"owner": owner}, admins={owner: "owner"})
        r = self.check(cfg)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("looks complete", r.stdout)

    def test_the_worker_example_passes_check_once_repos_exist(self):
        with open(os.path.join(REPO, "config.example.worker.json")) as fh:
            wk = json.load(fh)["worker"]
        work_dir = tempfile.mkdtemp(prefix="sga-work_dir-")
        self.addCleanup(shutil.rmtree, work_dir, True)
        work_dir = os.path.realpath(work_dir)
        os.makedirs(os.path.join(work_dir, "example-wallet", ".git"))
        wk.update(repos_root=work_dir, repos={"example-wallet": work_dir + "/example-wallet"})
        with open(os.path.join(REPO, "config.example.json")) as fh:
            cfg = json.load(fh)
        owner = "0b0b0b0b-1111-4111-8111-000000000002"
        cfg.update(account="+14155550123", agent_uuid=AGENT, groups={"main": GROUP},
                   direct={"owner": owner}, admins={owner: "owner"}, worker=wk)
        r = self.check(cfg)
        if sys.platform == "linux":
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            r = self.check(cfg, SW_SIGNOFF_CHECK="0")           # a relaxation in the unit environment is an error
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("SW_SIGNOFF_CHECK=0", r.stdout)


class EnvRelaxationsAreTestModeOnly(unittest.TestCase):
    def values(self, **env):
        d = tempfile.mkdtemp(prefix="sga-env-")
        self.addCleanup(shutil.rmtree, d, True)
        e = {k: v for k, v in os.environ.items() if not k.startswith("SW_") or k in ("SW_WORKER_IDENT",)}
        e.update(HOME=d, SIGNAL_AGENT_HOME=d + "/a", **env)
        code = ("import importlib.util, sys\nsys.path[:0] = ['worker', 'scripts']\nout = []\n"
                "for n, f in (('dispatch', 'worker/dispatch.py'), ('bp', 'worker/hooks/block-publish.py')):\n"
                "    s = importlib.util.spec_from_file_location(n, f); m = importlib.util.module_from_spec(s)\n"
                "    s.loader.exec_module(m)\n"
                "    out.append(getattr(m, 'signoff_enabled', lambda: None)()); out.append(getattr(m, 'REQUIRE_SIGNED', None))\n"
                "print(out)")
        r = subprocess.run([sys.executable, "-B", "-c", code], cwd=REPO, env=e, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip().splitlines()[-1]

    def test_overrides_are_inert_outside_test_mode(self):
        self.assertEqual(self.values(SW_SIGNOFF_CHECK="0", SW_REQUIRE_SIGNED="0"), "[True, None, None, True]")
        self.assertEqual(self.values(SW_SIGNOFF_CHECK="0", SW_REQUIRE_SIGNED="0", SW_TEST_MODE="0"),
                         "[True, None, None, True]")

    def test_overrides_work_in_test_mode(self):
        self.assertEqual(self.values(SW_SIGNOFF_CHECK="0", SW_REQUIRE_SIGNED="0", SW_TEST_MODE="1"),
                         "[False, None, None, False]")


class SubmitRefusesWhenOff(AgentHome):
    def test_task_submit_refuses_with_the_worker_off(self):
        for blk in ({}, {"level": "off"}):
            self.write_config(config(worker=blk) if blk else config())
            r = subprocess.run([sys.executable, "-B", self.path("task.py"), "submit", "--repo", "wallet", "--owner-ts", "1"],
                               env=self.env, capture_output=True, text=True, timeout=60, cwd=self.dir)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("worker is not enabled", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
