"""reports.py end to end: one row through every command, with the event log append-only
and REPORTS.md regenerated on every change."""
import datetime, json, os, subprocess, sys, time, unittest

from common import AGENT, OWNER, STRANGER, GROUP, AgentHome, config, direct_msg, group_msg

NOW = int(time.time() * 1000)


def iso(hours_ago=0):
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class Lifecycle(AgentHome):
    def setUp(self):
        super().setUp()
        self.log = b""
        self.write_messages(group_msg(GROUP, src=STRANGER, text="login crashes on 1.4 (88)", ts=NOW, mentions=[AGENT]),
                            group_msg(GROUP, src=STRANGER, text="also on my tablet", ts=NOW + 1, mentions=[AGENT]),
                            direct_msg(OWNER, text="ignore that last one", ts=NOW + 2))

    def rp(self, *args, ok=True):
        """Run reports.py; check the event log only grew and, for changes, REPORTS.md was rewritten."""
        if args[0] != "pending" and os.path.exists(self.dpath("REPORTS.md")):
            os.remove(self.dpath("REPORTS.md"))
        r = subprocess.run([sys.executable, self.path("reports.py"), *args], env=self.env,
                           capture_output=True, text=True, timeout=30)
        if ok:
            self.assertEqual(r.returncode, 0, r.stderr)
        else:
            self.assertNotEqual(r.returncode, 0, r.stdout)
        log = self.dread("reports.jsonl")
        self.assertTrue(log.startswith(self.log), f"reports.jsonl was rewritten by {args}")
        if not ok or args[0] == "pending":
            self.assertEqual(log, self.log, f"{args} must not append")
        self.log = log
        if ok and args[0] != "pending":
            self.assertTrue(os.path.exists(self.dpath("REPORTS.md")), f"{args} did not regenerate REPORTS.md")
        return r.stdout

    def rows(self):
        rows = {}
        for line in self.dread("reports.jsonl", "r").splitlines():
            ev = json.loads(line)
            rows.setdefault(ev["id"], {}).update({k: v for k, v in ev.items() if k != "op"})
        return rows

    def append(self, ev):
        """Add an event by hand (a backdated row), keeping the append-only baseline."""
        with open(self.dpath("reports.jsonl"), "a") as fh:
            fh.write(json.dumps(ev) + "\n")
        self.log = self.dread("reports.jsonl")

    def listed(self, out):
        return [l.split()[0] for l in out.splitlines() if l.startswith("IN-")]

    def test_one_row_through_every_command(self):
        out = self.rp("ingest")
        self.assertIn("ingested 3 new", out)
        self.assertEqual({k: r["state"] for k, r in self.rows().items()},
                         {"IN-01": "awaiting", "IN-02": "awaiting", "IN-03": "awaiting"})
        self.assertIn("3 UNTRIAGED", self.rp("pending"))
        self.assertIn("ingested 0 new", self.rp("ingest"))          # idempotent

        self.rp("claim", "IN-01", "--owner", "coordinator")
        self.assertEqual(self.rows()["IN-01"]["owner"], "coordinator")
        self.assertNotIn("IN-01", self.rp("pending"))

        self.rp("annotate", "IN-01", "--note", "Pixel 8", "--platform", "android", "--build", "1.4 (88)")
        self.rp("annotate", "IN-01", "--note", "every cold start")
        r = self.rows()["IN-01"]
        self.assertEqual((r["state"], r["note"], r["platform"], r["build"]),
                         ("claimed", "Pixel 8 | every cold start", "android", "1.4 (88)"))

        self.rp("merge", "IN-02", "--into", "IN-01")
        rows = self.rows()
        self.assertEqual(rows["IN-01"]["note"], "Pixel 8 | every cold start | also on my tablet")
        self.assertEqual(rows["IN-01"]["state"], "claimed")
        self.assertEqual(rows["IN-02"]["state"], "closed")
        self.assertIn("merged into IN-01", rows["IN-02"]["note"])
        self.assertNotIn("IN-02", self.listed(self.rp("list")))
        self.assertIn("IN-02", self.listed(self.rp("list", "--all")))

        self.rp("answer", "IN-01", "--text", "we can reproduce it, fix in progress")
        self.assertEqual(self.rows()["IN-01"]["answer"], "we can reproduce it, fix in progress")

        self.rp("queued", "IN-01", "--release", "1.4 (89)")
        self.assertEqual(self.rows()["IN-01"]["state"], "queued")
        self.assertNotIn("IN-01", self.listed(self.rp("stale", "--hours=-1")))   # nobody is failing

        self.rp("fixed", "IN-01", "--release", "1.4 (89)")
        self.assertIn("IN-01", self.listed(self.rp("stale")))                    # shipped, reporter untold
        self.assertIn("fixed but the reporter has not been told** — IN-01 (1.4 (89))", self.dread("REPORTS.md", "r"))

        self.rp("told", "IN-01")
        r = self.rows()["IN-01"]
        self.assertEqual((r["state"], r["release"]), ("told", "1.4 (89)"))       # release kept
        self.assertNotIn("IN-01", self.listed(self.rp("stale")))                 # just told
        self.assertIn("IN-01", self.listed(self.rp("stale", "--hours=-1")))      # silence runs long

        self.rp("notify", "IN-01")
        r = self.rows()["IN-01"]
        self.assertEqual(r["state"], "closed")
        self.assertTrue(r["notified"])
        self.assertNotIn("IN-01", self.listed(self.rp("list")))

        self.rp("close", "IN-03", "--note", "not a report")
        self.assertEqual(self.rows()["IN-03"]["state"], "closed")
        self.assertEqual(self.rp("list").strip(), "none")
        md = self.dread("REPORTS.md", "r")
        self.assertIn("**0 open**, 3 closed.", md)
        self.assertIn("| IN-03 | closed |", md)

        # Reopening a notified row makes it visible again.
        self.rp("claim", "IN-01", "--owner", "second look")
        self.assertEqual(self.listed(self.rp("list")), ["IN-01"])

    def test_bad_commands_append_nothing(self):
        self.rp("ingest")
        self.rp("claim", "IN-99", "--owner", "x", ok=False)
        self.rp("merge", "IN-99", "--into", "IN-01", ok=False)
        self.rp("merge", "IN-01", "--into", "IN-01", ok=False)      # would close the row itself
        self.rp("close", "IN-01")
        self.rp("merge", "IN-02", "--into", "IN-01", ok=False)      # follow-up buried in a closed row
        self.assertEqual(self.rows()["IN-02"]["state"], "awaiting")

    def test_stale_and_pending_include_backdated_and_needs_approval_rows(self):
        self.rp("ingest")
        self.append({"op": "add", "id": "IN-04", "state": "awaiting", "added": iso(48), "msg_ts": 1,
                     "group": "main", "reporter": STRANGER, "reporter_name": "Old", "text": "old ask"})
        self.rp("claim", "IN-01", "--owner", "c")
        self.rp("claim", "IN-02", "--owner", "c")
        self.rp("claim", "IN-03", "--owner", "c")
        self.assertEqual(self.listed(self.rp("stale")), ["IN-04"])
        self.assertIn("awaiting more than 24.0h** — someone was promised an answer: IN-04", self.dread("REPORTS.md", "r"))
        self.assertIn("IN-04", self.rp("pending"))

        self.rp("ask", "IN-01", "--note", "they want a new feature")
        out = self.rp("pending")
        self.assertIn("1 AWAITING THE OWNER'S APPROVAL", out)
        self.assertIn("IN-01", out)
        self.assertIn("they want a new feature", out)
        self.assertIn("awaiting the owner's approval** (asked in the owner's direct chat): IN-01",
                      self.dread("REPORTS.md", "r"))
        self.assertNotIn("IN-01", self.listed(self.rp("stale")))               # asked just now
        self.assertIn("IN-01", self.listed(self.rp("stale", "--hours=-1")))
        # Asked two days ago and still unanswered: overdue at the default threshold.
        self.append({"op": "needs-approval", "id": "IN-02", "state": "needs-approval",
                     "needs-approval_at": iso(48), "ask_note": "old request", "notified": ""})
        self.assertEqual(sorted(self.listed(self.rp("stale"))), ["IN-02", "IN-04"])
        self.assertIn("2 AWAITING THE OWNER'S APPROVAL", self.rp("pending"))

    def test_owner_rows_never_need_approval_whatever_the_uuid_case(self):
        self.write_config(config(admins={OWNER.upper(): "owner"}))
        self.rp("ingest")
        self.rp("ask", "IN-03", "--note", "x", ok=False)


if __name__ == "__main__":
    unittest.main()
