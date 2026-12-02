import json, os, signal, stat, subprocess, sys, time, unittest

from common import (AGENT, OWNER, STRANGER, GROUP, OTHER_GROUP, NEW_GROUP, AgentHome, config,
                    direct_msg, env_line, group_msg)


def sync_sent(**sent):
    return {"source": AGENT, "sourceUuid": AGENT, "timestamp": 5,
            "syncMessage": {"sentMessage": dict({"timestamp": 5, "message": "from my phone"}, **sent)}}


IN = "messages.jsonl"
OUT = "out-of-scope.jsonl"

# (description, envelope, expected file)
CASES = [
    ("allowed group", group_msg(GROUP), IN),
    ("allowed group, sent by owner", group_msg(GROUP, src=OWNER), IN),
    ("other group", group_msg(OTHER_GROUP), OUT),
    ("other group, sent by owner", group_msg(OTHER_GROUP, src=OWNER), OUT),
    ("allowed DM", direct_msg(OWNER), IN),
    ("allowed DM, upper-case uuid", direct_msg(OWNER.upper()), IN),
    ("other DM", direct_msg(STRANGER), OUT),
    ("agent sync-sent to allowed group", sync_sent(groupInfo={"groupId": GROUP}), IN),
    ("agent sync-sent to allowed DM", sync_sent(destination=OWNER, destinationUuid=OWNER), IN),
    ("agent sync-sent to other DM", sync_sent(destination=STRANGER, destinationUuid=STRANGER), OUT),
    ("agent sync-sent to other group", sync_sent(groupInfo={"groupId": OTHER_GROUP}), OUT),
    ("sync-sent claiming a stranger as source",
     dict(sync_sent(groupInfo={"groupId": GROUP}), source=STRANGER, sourceUuid=STRANGER), OUT),
    ("sync-sent story to allowed group",
     sync_sent(groupInfo={"groupId": GROUP}, storyMessage={"allowsReplies": True}), OUT),
    ("contacts sync", {"source": AGENT, "sourceUuid": AGENT, "syncMessage": {"type": "CONTACTS_SYNC"}}, OUT),
    ("read sync", {"source": AGENT, "sourceUuid": AGENT,
                   "syncMessage": {"readMessages": [{"sender": STRANGER, "timestamp": 1}]}}, OUT),
    ("receipt from owner", {"source": OWNER, "sourceUuid": OWNER,
                            "receiptMessage": {"isDelivery": True, "timestamps": [1]}}, IN),
    ("receipt from stranger", {"source": STRANGER, "sourceUuid": STRANGER,
                               "receiptMessage": {"isRead": True, "timestamps": [1]}}, OUT),
    ("typing in allowed group", {"sourceUuid": STRANGER,
                                 "typingMessage": {"action": "STARTED", "groupId": GROUP}}, IN),
    ("typing in other group", {"sourceUuid": OWNER,
                               "typingMessage": {"action": "STARTED", "groupId": OTHER_GROUP}}, OUT),
    ("typing, owner 1:1", {"sourceUuid": OWNER, "typingMessage": {"action": "STARTED"}}, IN),
    ("edit in other group", {"sourceUuid": OWNER, "editMessage": {
        "targetSentTimestamp": 1, "dataMessage": {"message": "x", "groupInfo": {"groupId": OTHER_GROUP}}}}, OUT),
    ("story from owner", {"source": OWNER, "sourceUuid": OWNER,
                          "storyMessage": {"allowsReplies": True, "textAttachment": {"text": "s"}}}, OUT),
    ("group message without an id", {"sourceUuid": OWNER, "dataMessage": {"message": "x", "groupInfo": {}}}, OUT),
]


class InScope(AgentHome):
    def setUp(self):
        super().setUp()
        self.sf = self.load("scope_filter", "scope-filter.py")
        self.scope = self.sf.parse_scope(config())

    def test_cases_both_shapes(self):
        for desc, env, want in CASES:
            for shape in ("plain", "rpc"):
                with self.subTest(desc, shape=shape):
                    got = self.sf.route(env_line(env, shape), self.scope)
                    self.assertEqual(os.path.basename(got), want)

    def test_non_envelopes_denied(self):
        for raw in [b"not json\n", b"[]\n", b"null\n", b'{"jsonrpc":"2.0","result":{}}\n',
                    b'{"envelope": "string"}\n', b'\xff\xfe garbage\n']:
            with self.subTest(raw=raw):
                self.assertEqual(os.path.basename(self.sf.route(raw, self.scope)), OUT)

    def test_empty_direct_denies_all_dms(self):
        scope = self.sf.parse_scope(config(direct={}))
        self.assertFalse(self.sf.in_scope(json.loads(env_line(direct_msg(OWNER))), scope))
        scope = self.sf.parse_scope({k: v for k, v in config().items() if k != "direct"})
        self.assertFalse(self.sf.in_scope(json.loads(env_line(direct_msg(OWNER))), scope))

    def test_malformed_config_rejected(self):
        for bad in [{}, config(groups=["x"]), config(direct={"o": 5})]:
            with self.assertRaises(Exception):
                self.sf.parse_scope(bad)


class FilterProcess(AgentHome):
    def run_filter(self, data):
        return subprocess.run([sys.executable, self.path("scope-filter.py")], input=data, env=self.env,
                              capture_output=True, timeout=30)

    def test_routes_lines_unchanged_and_survives_garbage(self):
        good = env_line(group_msg(GROUP, text="ünïcode ✓"))
        dm = env_line(direct_msg(OWNER), "rpc")
        other = env_line(group_msg(OTHER_GROUP))
        garbage = b"\x00\xff{not json at all\n"
        r = self.run_filter(good + garbage + other + b"\n" + dm + b'{"envelope": {"sourceUuid": "x"}}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read(IN), good + dm)
        self.assertEqual(self.read(OUT), garbage + other + b'{"envelope": {"sourceUuid": "x"}}\n')
        for f in (IN, OUT):
            self.assertEqual(stat.S_IMODE(os.stat(self.path(f)).st_mode), 0o640)

    def test_missing_config_denies_everything_without_crashing(self):
        os.remove(self.path("config.json"))
        r = self.run_filter(env_line(group_msg(GROUP)) + env_line(direct_msg(OWNER)))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.read(IN), b"")
        self.assertEqual(self.read(OUT).count(b"\n"), 2)
        self.assertIn(b"cannot read config", r.stderr)

    def test_hot_reload_and_bad_reload_keeps_last_good(self):
        p = subprocess.Popen([sys.executable, self.path("scope-filter.py")], stdin=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=self.env)
        self.addCleanup(lambda: p.poll() is None and p.kill())

        def send(line, where):
            before = self.read(where)
            p.stdin.write(line)
            p.stdin.flush()
            deadline = time.time() + 10
            while time.time() < deadline:
                if self.read(where) == before + line:
                    return
                time.sleep(0.02)
            self.fail(f"{line!r} did not reach {where}")

        new_group = env_line(group_msg(NEW_GROUP, ts=10))
        send(new_group, OUT)                                     # not allowed yet
        self.write_config(config(groups={"main": GROUP, "new": NEW_GROUP}))
        send(new_group, IN)                                      # picked up without a restart
        self.write_config(None, raw='{"groups": {"main": ')      # half-written edit
        send(new_group, IN)                                      # last good allowlist stays
        send(env_line(direct_msg(OWNER)), IN)
        self.write_config(config(direct={}))                     # a valid edit applies again
        send(env_line(direct_msg(OWNER)), OUT)
        send(new_group, OUT)
        p.stdin.close()
        self.assertEqual(p.wait(timeout=10), 0)
        err = p.stderr.read()
        p.stderr.close()
        self.assertIn(b"config reload failed", err)


class DaemonSupervision(AgentHome):
    """daemon.sh with a fake signal-cli: capture must restart rather than stop silently."""

    def setUp(self):
        super().setUp()
        fake = self.path("fake-signal-cli")
        with open(fake, "w") as fh:
            fh.write("#!/bin/bash\n"
                     f"echo '{env_line(group_msg(GROUP)).decode().strip()}'\n"
                     f"echo '{env_line(group_msg(OTHER_GROUP)).decode().strip()}'\n"
                     'echo $$ > "$SIGNAL_AGENT_HOME/fake-started"\n'
                     'if [ -e "$SIGNAL_AGENT_HOME/fake-exit" ]; then exit 3; fi\n'
                     "exec sleep 300\n")
        os.chmod(fake, 0o755)
        self.write_config(config(signal_cli=fake))

    def start(self):
        p = subprocess.Popen(["bash", self.path("daemon.sh")], env=self.env, start_new_session=True)
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, signal.SIGKILL))
        deadline = time.time() + 10
        while not self.read("fake-started").strip() and time.time() < deadline:
            time.sleep(0.05)
        return p

    def wait_lines(self):
        deadline = time.time() + 10
        while time.time() < deadline and not (self.read(IN) and self.read(OUT)):
            time.sleep(0.05)
        self.assertEqual(self.read(IN), env_line(group_msg(GROUP)))
        self.assertEqual(self.read(OUT), env_line(group_msg(OTHER_GROUP)))

    def pgrep(self, pattern):
        r = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
        return [int(x) for x in r.stdout.split()]

    def test_filter_death_stops_signal_cli_and_exits_nonzero(self):
        p = self.start()
        self.wait_lines()
        filt = self.pgrep(self.path("scope-filter.py"))
        self.assertTrue(filt)
        for pid in filt:
            os.kill(pid, signal.SIGKILL)
        self.assertEqual(p.wait(timeout=30), 1)
        cli = int(self.read("fake-started", "r"))
        self.assertFalse(os.path.exists(f"/proc/{cli}"), "signal-cli left running")
        self.assertIn("capture stopped", self.read("daemon.log", "r"))
        self.assertFalse(os.path.exists(self.path("capture.fifo")))

    def test_signal_cli_exit_exits_nonzero(self):
        open(self.path("fake-exit"), "w").close()
        p = self.start()
        self.assertEqual(p.wait(timeout=30), 1)
        self.wait_lines()

    def test_sigterm_stops_both_cleanly(self):
        p = self.start()
        self.wait_lines()
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertEqual(self.pgrep(self.path("scope-filter.py")), [])

    def test_sigterm_drains_what_signal_cli_writes_while_stopping(self):
        # signal-cli stops first; a line it writes on its way out must still be recorded.
        last = env_line(group_msg(GROUP, text="said while stopping", ts=99))
        with open(self.path("last-words"), "wb") as fh:
            fh.write(last)
        fake = self.path("fake-signal-cli")
        with open(fake, "w") as fh:
            fh.write("#!/bin/bash\n"
                     'trap \'kill "$S"; cat "$SIGNAL_AGENT_HOME/last-words"; exit 0\' TERM\n'
                     f"echo '{env_line(group_msg(GROUP)).decode().strip()}'\n"
                     f"echo '{env_line(group_msg(OTHER_GROUP)).decode().strip()}'\n"
                     'echo $$ > "$SIGNAL_AGENT_HOME/fake-started"\n'
                     "sleep 300 > /dev/null & S=$!\n"
                     'wait "$S"\n')
        p = self.start()
        self.wait_lines()
        t0 = time.monotonic()
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertLess(time.monotonic() - t0, 20, "stop must fit systemd's TimeoutStopSec=20")
        self.assertEqual(self.read(IN), env_line(group_msg(GROUP)) + last)
        self.assertEqual(self.pgrep(self.path("scope-filter.py")), [])
        self.assertFalse(os.path.exists(self.path("capture.fifo")))


if __name__ == "__main__":
    unittest.main()
