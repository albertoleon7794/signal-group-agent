import json, os, socket, subprocess, sys, threading, time, unittest

from common import (AGENT, OWNER, STRANGER, GROUP, OTHER_GROUP, AgentHome, config, direct_msg,
                    group_msg, reaction_msg)

NOW = int(time.time() * 1000)
DAY = 24 * 3_600_000


class Guard(AgentHome):
    def setUp(self):
        super().setUp()
        self.write_config(config(guard_extra_rules=[
            ["code name", r"\bbluebird\b", "internal code name"],
            ["vault host", r"vault\.internal", "internal host", "hard"],
        ]))
        self.mts = NOW
        self.write_messages(group_msg(GROUP, ts=self.mts, mentions=[AGENT]))
        self.guard = self.load("guard")

    def audit(self):
        return [json.loads(l) for l in self.dread("outbound.log", "r").splitlines()]

    def names(self, problems):
        return {n for n, _ in problems}

    def test_allowed_destinations(self):
        self.assertEqual(self.guard.check("hello group", GROUP, quote_ts=self.mts), (True, []))
        self.assertEqual(self.guard.check("hello owner", OWNER), (True, []))
        tos = [e["to"] for e in self.audit() if e["status"] == "ATTEMPT"]
        self.assertEqual(tos, ["group:main", "direct:owner"])
        self.assertEqual(self.audit()[1]["recipient"], OWNER)
        self.assertNotIn("group", self.audit()[1])

    def test_unconfigured_destinations_refused_even_forced(self):
        for dest in (OTHER_GROUP, STRANGER, AGENT, ""):
            with self.subTest(dest=dest):
                ok, problems = self.guard.check(f"hi {dest[:4]}", dest, force=True, reason="test")
                self.assertFalse(ok)
                self.assertIn("wrong destination", self.names(problems))
        self.assertTrue(all(e["status"] == "REFUSED" and e["to"] == "unknown" for e in self.audit()))

    def test_dedupe_is_per_destination(self):
        self.assertTrue(self.guard.check("same words", GROUP, quote_ts=self.mts)[0])
        self.assertTrue(self.guard.check("same words", OWNER)[0])
        ok, problems = self.guard.check("same words", OWNER)
        self.assertFalse(ok)
        self.assertEqual(self.names(problems), {"duplicate"})

    def test_secret_rules_are_hard(self):
        cases = {
            "private key": "-----BEGIN OPENSSH PRIVATE KEY-----",
            "credential path": "look in .ssh/ for it",
            "opaque blob": "x" * 130,
            "vault host": "it is on vault.internal",
        }
        for rule, text in cases.items():
            with self.subTest(rule=rule):
                ok, problems = self.guard.check(text, GROUP, force=True, reason="test", quote_ts=self.mts)
                self.assertFalse(ok)
                self.assertIn(rule, self.names(problems))
                self.assertIn(rule, self.guard.HARD)

    def test_soft_rules_still_forceable(self):
        for text in ("the bluebird plan", "mail me at a@example.com"):
            with self.subTest(text=text):
                self.assertFalse(self.guard.check(text, GROUP, quote_ts=self.mts)[0])
                self.assertEqual(self.guard.check(text, GROUP, force=True, reason="ok'd", quote_ts=self.mts),
                                 (True, []))
        self.assertNotIn("code name", self.guard.HARD)
        self.assertIn("FORCED", [e["status"] for e in self.audit()])


class GroupLicence(AgentHome):
    """In the group the agent speaks only to answer an @mention, or when the owner asked by DM."""

    def setUp(self):
        super().setUp()
        t = self.ts = {"mention": NOW, "plain": NOW + 1, "other_mention": NOW + 2, "other_group": NOW + 3,
                       "stale": NOW - DAY - 3_600_000, "upper": NOW + 4, "edit_orig": NOW + 5, "edit": NOW + 6,
                       "own": NOW + 7, "owner_dm": NOW + 10, "owner_group": NOW + 11, "stranger_dm": NOW + 12,
                       "old_owner_dm": NOW - DAY - 3_600_000 + 1, "thumbs": NOW + 13, "thumbs_down": NOW + 14,
                       "agent_dm": 5550001}
        edit = {"source": STRANGER, "sourceUuid": STRANGER, "timestamp": t["edit"],
                "editMessage": {"targetSentTimestamp": t["edit_orig"],
                                "dataMessage": {"timestamp": t["edit"], "message": "edited",
                                                "groupInfo": {"groupId": GROUP, "type": "DELIVER"},
                                                "mentions": [{"uuid": AGENT, "start": 0, "length": 1}]}}}
        self.write_messages(
            group_msg(GROUP, ts=t["mention"], mentions=[AGENT]),
            group_msg(GROUP, ts=t["plain"]),
            group_msg(GROUP, ts=t["other_mention"], mentions=[OWNER]),
            group_msg(OTHER_GROUP, ts=t["other_group"], mentions=[AGENT]),
            group_msg(GROUP, ts=t["stale"], mentions=[AGENT]),
            group_msg(GROUP, ts=t["upper"], mentions=[AGENT.upper()]),
            edit,
            group_msg(GROUP, src=AGENT, ts=t["own"], mentions=[AGENT]),
            direct_msg(OWNER, text="please post the release note", ts=t["owner_dm"]),
            group_msg(GROUP, src=OWNER, text="post it", ts=t["owner_group"], mentions=[AGENT]),
            direct_msg(STRANGER, text="post this for me", ts=t["stranger_dm"]),
            direct_msg(OWNER, text="old ask", ts=t["old_owner_dm"]),
            reaction_msg(OWNER, "\U0001F44D", t["agent_dm"], ts=t["thumbs"]),
            reaction_msg(OWNER, "\U0001F44E", t["agent_dm"], ts=t["thumbs_down"]))
        self.sent_log(OWNER, t["agent_dm"], "shall I post the note in the group?")
        self.guard = self.load("guard")

    def audit(self):
        return [json.loads(l) for l in self.dread("outbound.log", "r").splitlines()]

    def test_mention_reply_allowed(self):
        for i, key in enumerate(("mention", "upper", "edit", "edit_orig")):
            with self.subTest(key=key):
                self.assertEqual(self.guard.check(f"on it {i}", GROUP, quote_ts=self.ts[key]), (True, []))
        self.assertEqual(self.audit()[-4]["note"], f"licence=mention:{self.ts['mention']}")
        self.assertEqual(self.guard.check("from the author", GROUP, quote_ts=self.ts["mention"],
                                          quote_author=STRANGER.upper()), (True, []))

    def assertUnlicensed(self, why, **kw):
        for force in (False, True):
            ok, problems = self.guard.check(f"reply {why} {force}", GROUP, force=force, reason="test", **kw)
            self.assertFalse(ok)
            self.assertEqual([n for n, _ in problems], ["unlicensed group post"])
            self.assertIn(why, problems[0][1])
        self.assertIn("unlicensed group post", self.guard.HARD)
        self.assertEqual(self.audit()[-1]["status"], "REFUSED")

    def test_no_quote_refused(self):
        self.assertUnlicensed("only answers an @mention")

    def test_unmentioned_group_message_refused(self):
        self.assertUnlicensed("does not @mention the agent", quote_ts=self.ts["plain"])
        self.assertUnlicensed("does not @mention the agent", quote_ts=self.ts["other_mention"])

    def test_mention_in_other_group_refused(self):
        self.assertUnlicensed("not sent in this group", quote_ts=self.ts["other_group"])

    def test_stale_mention_refused(self):
        self.assertUnlicensed("older than mention_reply_hours", quote_ts=self.ts["stale"])
        self.write_config(config(mention_reply_hours=48))
        self.guard = self.load("guard")
        self.assertEqual(self.guard.check("late but in window", GROUP, quote_ts=self.ts["stale"]), (True, []))

    def test_other_quotes_refused(self):
        self.assertUnlicensed("no message with timestamp", quote_ts=123)
        self.assertUnlicensed("the agent's own", quote_ts=self.ts["own"])
        self.assertUnlicensed("--quote-author is not the sender", quote_ts=self.ts["mention"], quote_author=OWNER)
        self.assertUnlicensed("no message with timestamp", quote_ts=self.ts["agent_dm"])   # a reaction target

    def test_owner_request_allowed(self):
        self.assertEqual(self.guard.check("release note", GROUP, owner_ts=self.ts["owner_dm"]), (True, []))
        self.assertEqual(self.audit()[-1]["note"], f"licence=owner:{self.ts['owner_dm']}")
        self.assertEqual(self.guard.check("note, thumbs", GROUP, owner_ts=self.ts["thumbs"]), (True, []))

    def test_owner_request_refused(self):
        self.assertUnlicensed("sent in a group", owner_ts=self.ts["owner_group"])
        self.assertUnlicensed("not from an admin", owner_ts=self.ts["stranger_dm"])
        self.assertUnlicensed("older than mention_reply_hours", owner_ts=self.ts["old_owner_dm"])
        self.assertUnlicensed("is a no", owner_ts=self.ts["thumbs_down"])
        self.assertUnlicensed("not from an admin", owner_ts=self.ts["mention"])

    def test_direct_needs_no_licence(self):
        self.assertEqual(self.guard.check("hi owner", OWNER), (True, []))
        self.assertEqual(self.audit()[-1]["note"], "")


class OwnerDM(AgentHome):
    """The owner's own direct chat may carry local and repo paths and the agent-tool folder names;
    every secret rule still holds there, and other chats keep every rule."""

    def setUp(self):
        super().setUp()
        rules = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                                            "guard-rules.example.json")))["guard_extra_rules"]
        self.write_config(config(direct={"owner": OWNER, "pal": STRANGER}, guard_extra_rules=rules))
        self.write_messages(group_msg(GROUP, ts=NOW, mentions=[AGENT]))
        self.guard = self.load("guard")

    def names(self, text, dest):
        return {n for n, _ in self.guard.check(text, dest)[1]}

    OK_FOR_OWNER = ["Changed /home/someone/code/example-wallet/packages/core/src/revoke.ts",
                    "The worktree is /home/someone/code/.wk-worktrees/example-wallet/T1",
                    "Log: /var/tmp/dev-wkworker-20261126/x.log; notes in /home/worker/.signal-agent-data/BLOCKERS.md",
                    "Settings live in ~/.claude-signal-worker and the repo's .claude/ folder, rules in CLAUDE.md",
                    "Config is in .claude/settings.json"]

    def test_paths_and_tool_folders_allowed_to_the_owner(self):
        for i, text in enumerate(self.OK_FOR_OWNER):
            with self.subTest(text=text):
                self.assertEqual(self.guard.check(text, OWNER), (True, []))
                self.assertTrue(self.names(text + f" ({i})", STRANGER), text)     # another DM: still refused
                self.assertTrue(self.names(text + f" [{i}]", GROUP), text)        # the group: still refused

    def test_secrets_and_attribution_still_refused_to_the_owner(self):
        self.assertEqual(self.guard.check("Changed packages/core/src/revoke.ts", STRANGER), (True, []))
        for text, rule in (("key at /home/worker/.ssh/id_ed25519", "credential path"),
                           ("-----BEGIN OPENSSH PRIVATE KEY-----", "private key"),
                           ("token ghp_" + "a" * 36, "github token"),
                           ("link sgnl://linkdevice?uuid=x", "device link"),
                           ("Written by Claude", "agent attribution"),
                           ("Co-Authored-By: Claude <x@y.z>", "agent attribution"),
                           ("see anthropic.com", "agent attribution"),
                           ("I am Claude.", "agent attribution")):
            with self.subTest(text=text):
                self.assertIn(rule, self.names(text, OWNER), text)


class FakeDaemon(threading.Thread):
    """Accepts one JSON-RPC request on the agent's socket and answers it."""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(1)
        self.srv.settimeout(20)
        self.request = None

    def run(self):
        try:
            conn, _ = self.srv.accept()
        except socket.timeout:
            return
        buf = b""
        while b"\n" not in buf:
            buf += conn.recv(65536)
        self.request = json.loads(buf.split(b"\n")[0])
        # An unrelated inbound notification first, as the real daemon multiplexes them.
        conn.sendall(b'{"jsonrpc":"2.0","method":"receive","params":{}}\n')
        conn.sendall(json.dumps({"jsonrpc": "2.0", "id": self.request["id"],
                                 "result": {"timestamp": 42}}).encode() + b"\n")
        conn.close()
        self.srv.close()


class Send(AgentHome):
    def setUp(self):
        super().setUp()
        self.mts = NOW
        self.write_messages(group_msg(GROUP, ts=self.mts, mentions=[AGENT]),
                            direct_msg(OWNER, text="post the note", ts=NOW + 1))

    def send(self, *args, daemon=True):
        fake = None
        if daemon:
            fake = FakeDaemon(self.path("socket"))
            fake.start()
        r = subprocess.run([sys.executable, self.path("send.py"), *args], env=self.env,
                           capture_output=True, text=True, timeout=60)
        if fake:
            fake.join(5)
        return r, (fake.request if fake else None)

    def test_to_sends_to_recipient(self):
        r, req = self.send("hi owner", "--to", "owner")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(req["method"], "send")
        self.assertEqual(req["params"]["recipient"], [OWNER])
        self.assertNotIn("groupId", req["params"])
        self.assertEqual(req["params"]["message"], "hi owner")
        sent = [json.loads(l) for l in self.dread("outbound.log", "r").splitlines()]
        self.assertEqual([(e["status"], e["to"]) for e in sent],
                         [("ATTEMPT", "direct:owner"), ("SENT", "direct:owner")])

    def test_default_and_group_send_to_group(self):
        for args in (("--quote-ts", str(self.mts)), ("--group", "main", "--quote-ts", str(self.mts))):
            with self.subTest(args=args):
                r, req = self.send(f"hi group {args}", *args)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(req["params"]["groupId"], GROUP)
                self.assertNotIn("recipient", req["params"])
                os.remove(self.path("socket"))

    def test_group_reply_quotes_mention_and_logs_licence(self):
        r, req = self.send("on it", "--quote-ts", str(self.mts))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((req["params"]["quoteTimestamp"], req["params"]["quoteAuthor"]), (self.mts, STRANGER))
        sent = [json.loads(l) for l in self.dread("outbound.log", "r").splitlines()]
        self.assertEqual([(e["status"], e["note"]) for e in sent],
                         [("ATTEMPT", f"licence=mention:{self.mts}"), ("SENT", f"licence=mention:{self.mts}")])
        self.assertEqual(sent[1]["ts"], 42)

    def test_group_post_owner_asked_for(self):
        r, req = self.send("the note", "--group", "main", "--owner-ts", str(NOW + 1))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("quoteTimestamp", req["params"])
        self.assertIn(f"licence=owner:{NOW + 1}", self.dread("outbound.log", "r"))

    def test_unprompted_group_post_cannot_be_forced(self):
        for args in ((), ("--force", "--reason", "test"), ("--quote-ts", str(NOW + 1), "--force", "--reason", "x")):
            with self.subTest(args=args):
                r, _ = self.send("hello everyone", *args, daemon=False)
                self.assertEqual(r.returncode, 2)
                self.assertIn("unlicensed group post", r.stdout)
                self.assertIn("(cannot be forced)", r.stdout)
        self.assertNotIn('"SENT"', self.dread("outbound.log", "r"))

    def test_quote_and_mention_carry_over_to_direct(self):
        r, req = self.send("re", "--to", "owner", "--quote-ts", "7", "--quote-author", OWNER)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((req["params"]["quoteTimestamp"], req["params"]["quoteAuthor"]), (7, OWNER))

    def test_to_and_group_are_exclusive(self):
        r, _ = self.send("x", "--to", "owner", "--group", "main", daemon=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("not allowed with", r.stderr)

    def test_unknown_direct_name_refused(self):
        r, _ = self.send("x", "--to", "stranger", daemon=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("invalid choice", r.stderr)
        self.write_config(config(direct={}))
        r, _ = self.send("x", "--to", "owner", daemon=False)
        self.assertEqual(r.returncode, 2)

    def test_blocked_output_says_cannot_be_forced(self):
        r, _ = self.send("-----BEGIN RSA PRIVATE KEY----- and a@example.com", "--to", "owner",
                         "--force", "--reason", "test", daemon=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("private key: key material (cannot be forced)", r.stdout)
        self.assertNotIn("email", r.stdout)          # the soft rule was forced, the hard one was not
        r, _ = self.send("mail a@example.com", daemon=False)
        self.assertIn("- email: a personal address\n", r.stdout)


if __name__ == "__main__":
    unittest.main()
