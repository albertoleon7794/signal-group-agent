"""The operator helpers: daemonrpc (and join-check.py, list-groups.py and resume.sh's
probe through it), unanswered.py. (attachments.py: test_attachments_stage.py.)"""
import json, os, subprocess, sys, time, unittest

from common import (AGENT, OWNER, STRANGER, GROUP, OTHER_GROUP, NEW_GROUP, AgentHome, FakeRPCDaemon, config,
                    direct_msg, env_line, group_msg)

GROUPS_RESULT = [
    {"id": GROUP, "name": "Main", "members": [{"uuid": OWNER}, {"uuid": AGENT}]},
    {"id": OTHER_GROUP, "name": "Family", "members": [{"uuid": OWNER}]},
    {"id": NEW_GROUP, "name": "Book club", "members": []},
]


class RPC(AgentHome):
    def daemon(self, results=None, silent=False):
        d = FakeRPCDaemon(self.path("socket"), results or {}, silent=silent)
        self.addCleanup(d.close)
        return d

    def run_script(self, name, *args, env=None):
        r = subprocess.run([sys.executable, self.path(name), *args], env=env or self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_call_reads_past_notifications_to_its_own_id(self):
        d = self.daemon({"version": {"version": "0.14.10"}})
        rpc = self.load("daemonrpc")
        self.assertEqual(rpc.call("version", timeout=10)["result"], {"version": "0.14.10"})
        self.assertEqual(d.requests[0]["method"], "version")
        self.assertNotIn("params", d.requests[0])

    def test_call_times_out_instead_of_hanging(self):
        self.daemon(silent=True)
        rpc = self.load("daemonrpc")
        t0 = time.monotonic()
        with self.assertRaises(rpc.RPCError):
            rpc.call("version", timeout=1)
        self.assertLess(time.monotonic() - t0, 5)

    def test_join_check(self):
        self.write_config(config(join_watch_group="main"))
        group = dict(GROUPS_RESULT[0], requestingMembers=[{"uuid": STRANGER}])
        self.daemon({"listGroups": [group, GROUPS_RESULT[1]],
                     "listContacts": [{"profile": {"givenName": "Pat", "familyName": "Q"}}]})
        out = self.run_script("join-check.py")
        self.assertNotIn("ERROR", out)
        self.assertRegex(out, r"^JOIN REQUEST: Pat Q at ")
        self.assertNotIn(STRANGER, out)
        self.assertEqual(self.run_script("join-check.py"), "")        # alerts once

    def test_list_groups_shows_configured_and_counts_the_rest(self):
        self.daemon({"listGroups": GROUPS_RESULT})
        out = self.run_script("list-groups.py").splitlines()
        self.assertEqual(len(out), 2, out)
        self.assertTrue(out[0].startswith(GROUP) and out[0].endswith('[configured as "main"]'), out[0])
        self.assertIn("+2 other groups", out[1])
        self.assertNotIn("Family", "\n".join(out))

    def test_list_groups_all_and_missing(self):
        self.write_config(config(groups={"main": GROUP, "gone": "R29uZUdyb3VwSWQ="}))
        self.daemon({"listGroups": GROUPS_RESULT})
        out = self.run_script("list-groups.py", "--all")
        lines = out.splitlines()
        self.assertEqual([l.split()[0] for l in lines[:3]], [GROUP, OTHER_GROUP, NEW_GROUP])
        self.assertIn('[configured as "main"]', lines[0])
        self.assertTrue(lines[1].endswith("[not configured]"))
        self.assertIn('!! configured group "gone" is not among', out)
        self.assertNotIn("other group", out)

    def resume(self, extra_path_dir):
        env = dict(self.env, PATH=extra_path_dir + os.pathsep + self.env["PATH"])
        r = subprocess.run(["bash", self.path("resume.sh")], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def fake_bin(self):
        """systemctl and pgrep stand-ins, so resume.sh never queries the real service."""
        d = os.path.join(self.home, "bin")
        os.makedirs(d)
        for name, body in (("systemctl", "echo inactive; exit 3"), ("pgrep", 'echo "$@" >>"$HOME/pgrep-args"; exit 1'),
                           ("launchctl", "exit 0")):
            p = os.path.join(d, name)
            with open(p, "w") as fh:
                fh.write("#!/bin/sh\n" + body + "\n")
            os.chmod(p, 0o755)
        return d

    def test_resume_probe_and_unanswered(self):
        bindir = self.fake_bin()
        self.write_messages(group_msg(GROUP, text="￼ help?", ts=int(time.time() * 1000), mentions=[AGENT]))
        out = self.resume(bindir)
        self.assertIn("!! socket did not answer", out)
        self.assertIn("daemon.log incident lines: 0 ", out)
        with open(os.path.join(self.home, "pgrep-args")) as fh:     # only this user's daemon counts
            self.assertTrue(fh.read().startswith(f"-u {os.getuid()} -f "))
        self.assertIn("!! WAITING group:main", out)
        self.daemon({"version": {"version": "0.14.10"}})
        out = self.resume(bindir)
        self.assertIn("socket: 0.14.10 - serving", out)
        self.assertNotIn("did not answer", out)


class Unanswered(AgentHome):
    def run_check(self):
        r = subprocess.run([sys.executable, self.path("unanswered.py")], env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.splitlines()

    def sent(self, ts, group=None, recipient=None, at=None):
        e = {"at": at or "2026-01-01T00:00:00Z", "status": "SENT", "note": "", "text": "x"}
        if group:
            e.update(to="group:main", group=group)
        else:
            e.update(to="direct:owner", recipient=recipient)
        if ts is not None:
            e["ts"] = ts
        with open(self.dpath("outbound.log"), "a") as fh:
            fh.write(json.dumps(e) + "\n")

    def phone_sent(self, ts, **dest):
        self.write_messages({"source": AGENT, "sourceUuid": AGENT, "timestamp": ts,
                             "syncMessage": {"sentMessage": dict({"timestamp": ts, "message": "from my phone"}, **dest)}})

    def line(self, label):
        return next(l for l in self.run_check() if label in l)

    def test_nothing_yet(self):
        self.assertEqual(self.run_check(), ["group:main: nothing to answer", "direct:owner: nothing to answer",
                                            "nobody left hanging"])

    def test_group_mention_answered_by_daemon_send_then_asked_again(self):
        self.write_messages(group_msg(GROUP, text="￼ q1", ts=1000, mentions=[AGENT]))
        self.assertTrue(self.line("group:main").startswith("!! WAITING group:main: 1 message(s)"))
        self.sent(2000, group=GROUP)                         # the daemon send never comes back inbound
        self.assertTrue(self.line("group:main").startswith("group:main: answered"))
        self.assertIn("nobody left hanging", self.run_check())
        # Chatter, a mention of someone else, a mention in another group and an attempt that
        # was never sent leave it answered.
        self.write_messages(group_msg(GROUP, text="chatter", ts=3000),
                            group_msg(GROUP, text="￼ you?", ts=3001, mentions=[OWNER]),
                            group_msg(OTHER_GROUP, text="￼ elsewhere", ts=3002, mentions=[AGENT]))
        with open(self.dpath("outbound.log"), "a") as fh:
            fh.write(json.dumps({"status": "ATTEMPT", "group": GROUP, "text": "y", "ts": 9999}) + "\n")
        self.assertTrue(self.line("group:main").startswith("group:main: answered"))
        self.write_messages(group_msg(GROUP, text="￼ q2", ts=4000, mentions=[AGENT]),
                            group_msg(GROUP, text="￼ q3", ts=5000, mentions=[AGENT.upper()]))
        self.assertTrue(self.line("group:main").startswith("!! WAITING group:main: 2 message(s)"))
        self.assertNotIn("nobody left hanging", self.run_check())

    def test_direct_answered_from_the_phone_or_the_daemon(self):
        self.write_messages(direct_msg(OWNER, text="are you there", ts=1000))
        self.assertIn("!! WAITING direct:owner", self.line("direct:owner"))
        self.phone_sent(1500, destination=OWNER, destinationUuid=OWNER)
        self.assertTrue(self.line("direct:owner").startswith("direct:owner: answered"))
        self.write_messages(direct_msg(OWNER, text="and now?", ts=2000))
        self.assertIn("!! WAITING", self.line("direct:owner"))
        self.sent(2500, recipient=OWNER.upper())
        self.assertTrue(self.line("direct:owner").startswith("direct:owner: answered"))
        # A send to the group does not answer the direct chat, nor the other way round.
        self.write_messages(direct_msg(OWNER, text="third", ts=3000))
        self.phone_sent(3500, groupInfo={"groupId": GROUP})
        self.assertIn("!! WAITING", self.line("direct:owner"))

    def test_sent_entry_without_ts_falls_back_to_log_time(self):
        now = int(time.time() * 1000)
        self.write_messages(group_msg(GROUP, text="￼ q", ts=now - 3_600_000, mentions=[AGENT]))
        self.sent(None, group=GROUP, at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        self.assertTrue(self.line("group:main").startswith("group:main: answered"))


if __name__ == "__main__":
    unittest.main()
