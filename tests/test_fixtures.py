"""Drive the pipeline from a real-shape envelope (tests/fixtures/group_mention.jsonl):
signal-cli 0.14.10 mentions carry name/number/uuid/start/length, and the text holds
U+FFFC where each @name was. The fixture's ids match common.py's test config."""
import json, subprocess, sys, time, unittest

from common import AGENT, GROUP, AgentHome, fixture_line

SENDER = "c0ffee00-3333-4333-8333-000000000004"


class GroupMentionFixture(AgentHome):
    def setUp(self):
        super().setUp()
        self.ts = int(time.time() * 1000)
        self.line = fixture_line("group_mention.jsonl", ts=self.ts)
        self.envelope = json.loads(self.line)["envelope"]

    def run_script(self, name, *args, data=None):
        r = subprocess.run([sys.executable, self.path(name), *args], input=data, env=self.env,
                           capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.decode()

    def test_shape_is_what_the_code_reads(self):
        dm = self.envelope["dataMessage"]
        self.assertEqual(dm["message"][0], "\ufffc")
        for m in dm["mentions"]:
            self.assertEqual(set(m), {"name", "number", "uuid", "start", "length"})
            self.assertEqual(dm["message"][m["start"]], "\ufffc")
        self.assertIsNone(dm["mentions"][0]["number"])
        self.assertEqual(dm["mentions"][0]["name"], AGENT)

    def test_scope_filter_watch_filter_ingest_and_guard(self):
        # scope-filter: an allowed group, so it lands in messages.jsonl unchanged
        self.run_script("scope-filter.py", data=self.line)
        self.assertEqual(self.read("messages.jsonl"), self.line)
        self.assertEqual(self.read("out-of-scope.jsonl"), b"")

        # watch-filter: a mention of the agent, with the timestamp to quote
        out = self.run_script("watch-filter.py", data=self.line)
        self.assertIn("[REPORT/main/MENTIONED]", out)
        self.assertIn(f"send.py --group main --quote-ts {self.ts}", out)
        self.assertNotIn("context-only", out)

        # ingest: one row, with the text as sent
        out = self.run_script("reports.py", "ingest")
        self.assertIn("ingested 1 new", out)
        rows = [json.loads(l) for l in self.dread("reports.jsonl", "r").splitlines()]
        self.assertEqual([(r["group"], r["msg_ts"], r["reporter"]) for r in rows], [("main", self.ts, SENDER)])
        self.assertEqual(rows[0]["text"], self.envelope["dataMessage"]["message"])

        # guard: the mention licenses a quoted reply, attributed to its real sender
        guard = self.load("guard")
        self.assertEqual(guard.check("looking at it now", GROUP, quote_ts=self.ts, quote_author=SENDER), (True, []))
        ok, problems = guard.check("and another thing", GROUP, quote_ts=self.ts,
                                   quote_author="d00dd00d-4444-4444-8444-000000000005")
        self.assertFalse(ok)
        self.assertIn("unlicensed group post", {n for n, _ in problems})


if __name__ == "__main__":
    unittest.main()
