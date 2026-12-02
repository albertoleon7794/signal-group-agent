import json, os, queue, signal, subprocess, sys, threading, time, unittest

from common import (REPO, AGENT, OWNER, STRANGER, GROUP, OTHER_GROUP, AgentHome, config, direct_msg, env_line,
                    group_msg, reaction_msg)

THUMBS_UP, THUMBS_DOWN, HEART = "\U0001F44D", "\U0001F44E", "\u2764\ufe0f"


class WatchFilter(AgentHome):
    def run_filter(self, *envs):
        data = "".join(json.dumps({"envelope": e}) + "\n" for e in envs)
        r = subprocess.run([sys.executable, self.path("watch-filter.py")], input=data, env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.splitlines()

    def test_labels_and_redaction(self):
        out = self.run_filter(group_msg(GROUP, text="group words"),
                              direct_msg(OWNER, text="owner words"),
                              direct_msg(STRANGER, text="stranger secret"),
                              group_msg(OTHER_GROUP, text="elsewhere"))
        self.assertEqual(len(out), 4)
        self.assertIn("[REPORT/main]", out[0])
        self.assertIn("'group words'", out[0])
        self.assertIn("[ADMIN-COMMAND/direct:owner]", out[1])
        self.assertIn("'owner words'", out[1])
        self.assertIn("[REPORT/direct]", out[2])
        self.assertNotIn("stranger secret", out[2])
        self.assertIn("redacted", out[2])
        self.assertIn("[REPORT/other-group]", out[3])
        for line in (out[0], out[3]):
            self.assertIn("[context-only: no @mention, do not reply]", line)
        self.assertNotIn("context-only", out[1])

    def test_mentions_and_reactions(self):
        edit = {"source": STRANGER, "sourceUuid": STRANGER, "sourceName": "Someone", "timestamp": 9,
                "editMessage": {"targetSentTimestamp": 8, "dataMessage": {
                    "timestamp": 9, "message": "edited ask", "groupInfo": {"groupId": GROUP},
                    "mentions": [{"uuid": AGENT.upper(), "start": 0, "length": 1}]}}}
        out = self.run_filter(group_msg(GROUP, text="\ufffc can you check", ts=5, mentions=[AGENT]),
                              group_msg(GROUP, text="\ufffc over to you", ts=6, mentions=[OWNER]),
                              edit,
                              reaction_msg(OWNER, THUMBS_UP, 77, ts=10),
                              reaction_msg(STRANGER, THUMBS_UP, 78, ts=11, gid=GROUP))
        self.assertEqual(len(out), 5)
        self.assertIn("[REPORT/main/MENTIONED]", out[0])
        self.assertIn("send.py --group main --quote-ts 5", out[0])
        self.assertNotIn("context-only", out[0])
        self.assertIn("[REPORT/main]", out[1])
        self.assertIn("context-only", out[1])
        self.assertIn("[REPORT/main/MENTIONED]", out[2])
        self.assertIn("--quote-ts 8", out[2])                  # an edit is answered by quoting the original
        self.assertIn("[ADMIN-COMMAND/direct:owner]", out[3])
        self.assertIn("reaction", out[3])
        self.assertIn("ts=77 (a message the agent sent)", out[3])
        self.assertIn("context-only", out[4])                  # a reaction never licenses a group reply

    def test_direct_without_admin_rights(self):
        self.write_config(config(admins={STRANGER: "someone-else"}))
        out = self.run_filter(direct_msg(OWNER, text="still shown"))
        self.assertIn("[REPORT/direct:owner]", out[0])
        self.assertIn("still shown", out[0])


class Reports(AgentHome):
    def ingest(self):
        r = subprocess.run([sys.executable, self.path("reports.py"), "ingest"], env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r, [json.loads(l) for l in self.dread("reports.jsonl", "r").splitlines()]

    def test_ingest_rows_only_for_mentions_and_direct(self):
        self.write_messages(group_msg(GROUP, text="chatter", ts=1),
                            direct_msg(OWNER, text="o", ts=2),
                            direct_msg(STRANGER, text="s", ts=3),
                            group_msg(GROUP, text="@agent help", ts=4, mentions=[AGENT]),
                            group_msg(GROUP, text="@owner look", ts=5, mentions=[OWNER]),
                            group_msg(GROUP, src=OWNER, text="owner chatter", ts=6),
                            reaction_msg(OWNER, THUMBS_UP, 99, ts=7))
        r, rows = self.ingest()
        self.assertEqual([(x["group"], x["msg_ts"]) for x in rows], [("direct:owner", 2), ("main", 4)])
        self.assertIn("[direct:owner] Someone: o", r.stdout)
        self.assertIn("[main] Someone: @agent help", r.stdout)
        self.assertNotIn("chatter", r.stdout)
        self.write_messages(group_msg(GROUP, text="later mention", ts=8, mentions=[AGENT]))
        _, rows = self.ingest()
        self.assertEqual([x["msg_ts"] for x in rows], [2, 4, 8])
        self.assertEqual(rows[-1]["id"], "IN-03")


class Approval(AgentHome):
    """Work for non-owners needs the owner's yes in their direct chat, checked on disk."""

    def setUp(self):
        super().setUp()
        now = int(time.time() * 1000)
        self.ts = {"owner_dm": now + 10, "owner_group": now + 11, "stranger_dm": now + 12,
                   "old_owner_dm": now - 3_600_000, "owner_req": 2000}
        self.msgs = [group_msg(GROUP, src=STRANGER, text="please deploy it", ts=1000, mentions=[AGENT]),
                     group_msg(GROUP, src=OWNER, text="owner wants a thing", ts=2000, mentions=[AGENT]),
                     direct_msg(OWNER, text="old yes", ts=self.ts["old_owner_dm"]),
                     direct_msg(OWNER, text="yes, go ahead", ts=self.ts["owner_dm"]),
                     group_msg(GROUP, src=OWNER, text="yes from the group", ts=self.ts["owner_group"]),
                     direct_msg(STRANGER, text="I approve myself", ts=self.ts["stranger_dm"])]
        with open(self.path("messages.jsonl"), "wb") as fh:
            for i, m in enumerate(self.msgs):
                fh.write(env_line(m, "rpc" if i % 2 else "plain"))
        self.assertEqual(self.rep("ingest").returncode, 0)
        self.rows = {json.loads(l)["msg_ts"]: json.loads(l)["id"] for l in self.dread("reports.jsonl", "r").splitlines()}
        self.req = self.rows[1000]

    def rep(self, *args):
        return subprocess.run([sys.executable, self.path("reports.py"), *args], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def state(self, rid):
        state = {}
        for l in self.dread("reports.jsonl", "r").splitlines():
            ev = json.loads(l)
            if ev["id"] == rid:
                state.update(ev)
        return state

    def test_approve_from_owner_dm(self):
        self.assertEqual(self.rep("ask", self.req, "--note", "deploy").returncode, 0)
        r = self.rep("pending")
        self.assertIn("AWAITING THE OWNER'S APPROVAL", r.stdout)
        self.assertIn(self.req, r.stdout)
        self.assertIn("needs-approval", self.rep("list").stdout)
        r = self.rep("approve", self.req, "--msg-ts", str(self.ts["owner_dm"]))
        self.assertEqual(r.returncode, 0, r.stderr)
        st = self.state(self.req)
        self.assertEqual((st["state"], st["decision_ts"], st["decision_text"], st["decided_by"]),
                         ("approved", self.ts["owner_dm"], "yes, go ahead", OWNER))
        self.assertNotIn("AWAITING THE OWNER", self.rep("pending").stdout)

    def test_decline_from_owner_dm(self):
        self.rep("ask", self.req, "--note", "deploy")
        r = self.rep("decline", self.req, "--msg-ts", str(self.ts["owner_dm"]))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.state(self.req)["state"], "declined")

    def assertRefused(self, ts, why, ask=True):
        if ask:
            self.rep("ask", self.req, "--note", "deploy")
        before = self.dread("reports.jsonl")
        r = self.rep("approve", self.req, "--msg-ts", str(ts))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED", r.stderr)
        self.assertIn(why, r.stderr)
        self.assertEqual(self.dread("reports.jsonl"), before)      # nothing recorded
        self.assertEqual(self.state(self.req)["state"], "needs-approval" if ask else "awaiting")

    def test_owner_group_message_refused(self):
        self.assertRefused(self.ts["owner_group"], "sent in a group")

    def test_non_admin_dm_refused(self):
        self.assertRefused(self.ts["stranger_dm"], "not from an admin")

    def test_unknown_ts_refused(self):
        self.assertRefused(123456789, "no message with timestamp")

    def test_owner_dm_before_the_ask_refused(self):
        self.assertRefused(self.ts["old_owner_dm"], "before the owner was asked")

    def test_approve_without_ask_refused(self):
        self.assertRefused(self.ts["owner_dm"], "not needs-approval", ask=False)

    def test_admin_rows_need_no_approval(self):
        r = self.rep("ask", self.rows[2000], "--note", "x")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("from an admin", r.stderr)


class ReactionApproval(AgentHome):
    """The owner may answer the agent's question with a reaction, when it is unambiguous."""

    def setUp(self):
        super().setUp()
        now = int(time.time() * 1000)
        self.ask_ts, self.other_ts, self.n = now + 1, now + 2, now + 10
        self.write_messages(group_msg(GROUP, text="please deploy it", ts=1000, mentions=[AGENT]))
        self.assertEqual(self.rep("ingest").returncode, 0)
        self.sent_log(OWNER, self.ask_ts, "IN-01: they ask to deploy; ok?")
        self.sent_log(OWNER, self.other_ts, "unrelated update")

    rep = Approval.rep
    state = Approval.state

    def react(self, emoji, target=None, **kw):
        self.n += 1
        kw.setdefault("src", OWNER)
        self.write_messages(reaction_msg(emoji=emoji, target_ts=target or self.ask_ts, ts=self.n, **kw))
        return self.n

    def decide(self, verb, ts, asked_ts=None):
        args = ["ask", "IN-01", "--note", "deploy"] + (["--asked-ts", str(asked_ts or self.ask_ts)])
        self.assertEqual(self.rep(*args).returncode, 0)
        return self.rep(verb, "IN-01", "--msg-ts", str(ts))

    def test_thumbs_up_on_the_ask_approves(self):
        r = self.decide("approve", self.react(THUMBS_UP + "\U0001F3FD"))     # skin tone is fine
        self.assertEqual(r.returncode, 0, r.stderr)
        st = self.state("IN-01")
        self.assertEqual((st["state"], st["decided_by"]), ("approved", OWNER))
        self.assertIn("reaction", st["decision_text"])

    def test_thumbs_down_declines(self):
        r = self.decide("decline", self.react(THUMBS_DOWN))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.state("IN-01")["state"], "declined")

    def assertRefused(self, r, why):
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED", r.stderr)
        self.assertIn(why, r.stderr)
        self.assertEqual(self.state("IN-01")["state"], "needs-approval")

    def test_thumbs_up_on_other_agent_message_refused(self):
        self.assertRefused(self.decide("approve", self.react(THUMBS_UP, target=self.other_ts)), "not on the question")

    def test_thumbs_up_on_unsent_or_someone_elses_message_refused(self):
        self.assertRefused(self.decide("approve", self.react(THUMBS_UP, target=424242)), "does not show the agent")
        self.assertRefused(self.decide("approve", self.react(THUMBS_UP, target_author=STRANGER)),
                           "not on a message the agent sent")

    def test_non_admin_reaction_refused(self):
        self.assertRefused(self.decide("approve", self.react(THUMBS_UP, src=STRANGER)), "not from an admin")

    def test_reaction_in_group_refused(self):
        self.assertRefused(self.decide("approve", self.react(THUMBS_UP, gid=GROUP)), "sent in a group")

    def test_ambiguous_emoji_refused(self):
        self.assertRefused(self.decide("approve", self.react(HEART)), "ambiguous reaction")
        self.assertRefused(self.rep("approve", "IN-01", "--msg-ts", str(self.react(THUMBS_DOWN))), "means decline")

    def test_removed_reaction_refused(self):
        self.assertRefused(self.decide("approve", self.react(THUMBS_UP, remove=True)), "removed")

    def test_ask_without_asked_ts_cannot_take_a_reaction(self):
        self.assertEqual(self.rep("ask", "IN-01", "--note", "deploy").returncode, 0)
        self.assertRefused(self.rep("approve", "IN-01", "--msg-ts", str(self.react(THUMBS_UP))), "ask in words")

    def test_asked_ts_must_be_a_sent_dm(self):
        r = self.rep("ask", "IN-01", "--note", "deploy", "--asked-ts", "424242")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no message 424242 sent to the owner", r.stderr)


class WatchScript(AgentHome):
    """The full watch.sh pipeline, including its sed redaction of the ingest output."""

    def test_pipeline(self):
        open(self.path("messages.jsonl"), "w").close()
        p = subprocess.Popen(["bash", self.path("watch.sh")], env=self.env, stdout=subprocess.PIPE,
                             text=True, start_new_session=True)
        self.addCleanup(lambda: (p.poll() is None and os.killpg(p.pid, signal.SIGKILL), p.wait(10), p.stdout.close()))
        lines = queue.Queue()
        threading.Thread(target=lambda: [lines.put(l) for l in p.stdout], daemon=True).start()
        time.sleep(1)                                    # let tail -F open the file
        with open(self.path("messages.jsonl"), "ab") as fh:
            fh.write(env_line(direct_msg(OWNER, text="owner says hi", ts=11)))
            fh.write(env_line(direct_msg(STRANGER, text="stranger secret", ts=12)))
            fh.write(env_line(group_msg(GROUP, text="just chatting", ts=13)))
            fh.write(env_line(group_msg(GROUP, text="agent, a question", ts=14, mentions=[AGENT])))
        got, deadline = [], time.time() + 20
        while time.time() < deadline and sum("ingested" in l for l in got) < 4:
            try:
                got.append(lines.get(timeout=0.5))
            except queue.Empty:
                pass
        text = "".join(got)
        self.assertIn("[ADMIN-COMMAND/direct:owner]", text)
        self.assertIn("owner says hi", text)
        self.assertIn("IN-01  [direct:owner] Someone: owner says hi", text)
        self.assertNotIn("stranger secret", text)
        self.assertIn("[REPORT/main] from Someone [5e5e5e5e] ts=13: 'just chatting' [context-only", text)
        self.assertIn("[REPORT/main/MENTIONED]", text)
        self.assertIn("IN-02  [main] Someone: agent, a question", text)   # no rows for the stranger or chatter
        self.assertNotIn("IN-03", text)


class InstallCheck(AgentHome):
    def check(self, **over):
        self.write_config(config(**over))
        return subprocess.run(["bash", os.path.join(REPO, "install.sh"), "--check"],
                              env=self.env, capture_output=True, text=True, timeout=30)

    def test_direct_validation(self):
        for direct, ok in [({"owner": OWNER}, True), ({}, True), (None, True),
                           ({"owner": "not-a-uuid"}, False),
                           ({"owner": "11111111-1111-1111-1111-111111111111"}, False),
                           (["x"], False)]:
            with self.subTest(direct=direct):
                r = self.check(direct=direct, session_hardening=False)   # plain config: direct is optional
                self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)
                self.assertEqual("direct:" in r.stdout, not ok, r.stdout)


if __name__ == "__main__":
    unittest.main()
