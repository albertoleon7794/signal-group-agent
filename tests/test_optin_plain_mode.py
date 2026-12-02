"""With the worker off and session_hardening off (the default), the simple agent behaves as it did before the
session hardening existed: group posts are not restricted to @mention replies, the daemon records stdout straight
to messages.jsonl (no scope filter, no proxy, no send ledger), and the plain install adds no session launcher.
The same scripts with the explicit option on keep the hardened behaviour. Temp HOME and agent home only."""
import json, os, signal, stat, subprocess, sys, tempfile, time, unittest

from common import AGENT, GROUP, REPO, SHARED_ROOT, AgentHome, config, env_line, group_msg

INSTALL = os.path.join(REPO, "install.sh")


class PlainGuard(AgentHome):
    def check(self, **cfg):
        self.write_config(config(**cfg))
        return self.load("guard").check("hello group", GROUP)

    def test_plain_mode_does_not_require_a_mention_for_a_group_post(self):
        ok, problems = self.check(session_hardening=False)
        self.assertTrue(ok, problems)

    def test_hardened_option_requires_the_mention(self):
        ok, problems = self.check(session_hardening=True)
        self.assertFalse(ok)
        self.assertIn("unlicensed group post", {n for n, _ in problems})

    def test_a_worker_level_turns_the_hardening_on(self):
        ok, problems = self.check(session_hardening=False, worker={"level": "local", "repos": {}})
        self.assertFalse(ok)


class PlainDaemon(AgentHome):
    def setUp(self):
        super().setUp()
        fake = self.path("fake-signal-cli")
        with open(fake, "w") as fh:
            fh.write("#!/usr/bin/env bash\n"
                     'echo "$@" > "$SIGNAL_AGENT_HOME/fake-args"\n'
                     f"echo '{env_line(group_msg(GROUP)).decode().strip()}'\n"
                     "exec sleep 300\n")
        os.chmod(fake, 0o755)

    def run_daemon(self, **cfg):
        self.write_config(config(signal_cli=self.path("fake-signal-cli"), **cfg))
        p = subprocess.Popen(["bash", self.path("daemon.sh")], env=self.env, start_new_session=True)
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, signal.SIGKILL))
        deadline = time.time() + 10
        while time.time() < deadline and not (os.path.exists(self.path("messages.jsonl"))
                                              and os.path.getsize(self.path("messages.jsonl"))):
            time.sleep(0.05)
        return p

    def test_plain_daemon_writes_messages_directly_without_proxy_or_filter(self):
        self.run_daemon(session_hardening=False)
        self.assertIn(f"--socket {self.path('socket')}", self.read("fake-args", "r"))   # signal-cli owns <home>/socket
        self.assertFalse(os.path.exists(self.path("rpc")))
        self.assertFalse(os.path.exists(self.path("capture.fifo")))
        self.assertFalse(os.path.exists(self.path("sent.jsonl")))
        self.assertFalse(os.path.exists(self.path("out-of-scope.jsonl")))
        with open(self.path("messages.jsonl")) as fh:
            self.assertEqual(json.loads(fh.readline())["envelope"]["dataMessage"]["groupInfo"]["groupId"], GROUP)

    def test_hardened_daemon_uses_the_private_socket_and_filter(self):
        self.run_daemon(session_hardening=True)
        self.assertIn(f"--socket {self.path('rpc/socket')}", self.read("fake-args", "r"))
        self.assertEqual(stat.S_IMODE(os.stat(self.path("rpc")).st_mode), 0o700)


class PlainInstall(unittest.TestCase):
    def install(self, cfg):
        home = tempfile.mkdtemp(prefix="sga-inst-")
        self.addCleanup(subprocess.run, ["rm", "-rf", home])
        agent = os.path.join(home, "agent")
        os.makedirs(agent)
        with open(os.path.join(agent, "config.json"), "w") as fh:
            json.dump(cfg, fh)
        env = dict(os.environ, HOME=home, SIGNAL_AGENT_HOME=agent, SIGNAL_AGENT_READ_USER="", PYTHONDONTWRITEBYTECODE="1")
        for k in ("SAS_SRV_CONFIG", "SIGNAL_AGENT_DATA", "SIGNAL_AGENT_BIN_DIR"):
            env.pop(k, None)
        r = subprocess.run(["bash", INSTALL], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return home, r

    def test_plain_install_adds_no_launcher_and_no_shared_config(self):
        home, r = self.install(config(session_hardening=False))
        self.assertFalse(os.path.exists(os.path.join(home, "bin", "signal-agent-start")))
        self.assertNotIn(SHARED_ROOT, r.stdout + r.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(home, "agent")).st_mode), 0o700)

    def test_hardening_option_installs_the_launcher(self):
        home, _ = self.install(config(session_hardening=True))
        self.assertTrue(os.path.exists(os.path.join(home, "bin", "signal-agent-start")))


if __name__ == "__main__":
    unittest.main()
