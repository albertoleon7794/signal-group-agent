"""Where a person's own details go: two untracked JSON files (config.json, deploy.site.json), never committed, and a
tracked neutral template for each; `install.sh --check` says what is missing and what is optional."""
import json, os, shutil, subprocess, sys, tempfile, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import AGENT, GROUP, REPO  # noqa: E402

INSTALL = os.path.join(REPO, "install.sh")
OWNER = "0b0b0b0b-1111-4111-8111-000000000002"
SITE_KEYS = {"target", "agent_user", "read_user", "srv_config", "srv_group", "work_dir", "log_dir", "worker_keys",
             "repo_names"}


def git(*args):
    return subprocess.run(["git", "-C", REPO, *args], capture_output=True, text=True)


class Ignored(unittest.TestCase):
    def test_site_files_are_ignored_and_templates_are_tracked(self):
        for name in ("config.json", "deploy.site.json", "my.site.json", ".env", ".env.local", "messages.jsonl",
                     "inbox/x.json", "outbound.log"):
            r = git("check-ignore", "-q", name)
            self.assertEqual(r.returncode, 0, f"{name} must be git-ignored")
        tracked = git("ls-files").stdout.split("\n")
        for name in ("config.example.json", "config.example.worker.json", "deploy.site.example.json"):
            self.assertIn(name, tracked)
            self.assertNotEqual(git("check-ignore", "-q", name).returncode, 0, f"{name} is a template: tracked")
        for name in ("config.json", "deploy.site.json", ".env"):
            self.assertNotIn(name, tracked)

    def test_deploy_site_example_only_names_keys_the_tool_reads(self):
        with open(os.path.join(REPO, "deploy.site.example.json")) as fh:
            o = json.load(fh)
        self.assertEqual({k for k in o if not k.startswith("_")}, SITE_KEYS)
        with open(os.path.join(REPO, "scripts", "deploy.ts")) as fh:
            src = fh.read()
        for k in SITE_KEYS:
            self.assertIn(k, src)


class CheckReport(unittest.TestCase):
    def check(self, cfg, site=None, site_file=None):
        home = tempfile.mkdtemp(prefix="sga-site-")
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
        site_path = os.path.join(home, "site", "deploy.site.json")    # never the checkout's own file
        os.makedirs(os.path.dirname(site_path))
        if site is not None:
            with open(site_path, "w") as fh:
                fh.write(site if isinstance(site, str) else json.dumps(site))
        env = dict(os.environ, HOME=home, SIGNAL_AGENT_HOME=agent, PATH=bindir + os.pathsep + os.environ["PATH"],
                   SGA_DEPLOY_SITE=site_path)
        for k in ("SAS_SRV_CONFIG", "SIGNAL_AGENT_DATA", "SW_REQUIRE_SIGNED", "SW_SIGNOFF_CHECK"):
            env.pop(k, None)
        r = subprocess.run(["bash", INSTALL, "--check"], env=env, capture_output=True, text=True, timeout=60)
        return r, home

    def base(self):
        with open(os.path.join(REPO, "config.example.json")) as fh:
            cfg = json.load(fh)
        cfg.update(account="+14155550123", agent_uuid=AGENT, groups={"main": GROUP}, direct={"owner": OWNER},
                   admins={OWNER: "owner"})
        return cfg

    def worker_cfg(self):
        cfg = self.base()
        cfg["worker"] = {"level": "local", "repos": {}}
        return cfg

    def test_plain_config_reports_optional_keys_and_says_nothing_about_deploy(self):
        r, _ = self.check(self.base())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("looks complete", r.stdout)
        self.assertIn("Optional, not set", r.stdout)
        for k in ("work_dir", "read_user", "hide_paths", "session_hardening"):
            self.assertIn(k, r.stdout)
        self.assertNotIn("deploy.site.json", r.stdout)

    def test_missing_required_keys_are_listed_apart_from_optional_ones(self):
        r, _ = self.check(dict(self.base(), account="+15555550100"))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not ready (required)", r.stdout)
        self.assertIn("account:", r.stdout)
        self.assertIn("Optional, not set", r.stdout)
        self.assertNotIn("looks complete", r.stdout)

    def test_worker_on_without_a_deploy_site_file_is_only_a_note(self):
        r, _ = self.check(self.worker_cfg())
        if sys.platform != "linux":
            self.skipTest("the worker level needs Linux")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("deploy.site.json is absent", r.stdout)
        self.assertIn("deploy.site.example.json", r.stdout)

    def test_deploy_site_file_lists_its_unset_optional_keys(self):
        r, _ = self.check(self.base(), site={"target": "main", "agent_user": "someone"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("deploy.site.json: optional, not set:", r.stdout)
        self.assertIn("log_dir", r.stdout)
        self.assertNotIn("target,", r.stdout.split("deploy.site.json: optional, not set:")[1])

    def test_deploy_site_file_with_an_unknown_key_or_bad_json_is_an_error(self):
        r, _ = self.check(self.base(), site={"targets": "main"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unknown key(s) targets", r.stdout)
        r, _ = self.check(self.base(), site="{not json")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not valid JSON", r.stdout)


if __name__ == "__main__":
    unittest.main()
