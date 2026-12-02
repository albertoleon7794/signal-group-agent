"""A 👍 starts work: task.py submit --approved-msg <ts of the agent's DM>. The agent's text comes
from the sealed send ledger (<home>/sent.jsonl, written by rpc-proxy.py), the approval from
messages.jsonl; the dispatcher re-checks both on the host (scripts/approvedmsg.py)."""
import importlib.util, json, os, subprocess, sys, time

from common import AGENT, GROUP, OWNER, SCRIPTS, STRANGER, direct_msg, reaction_msg
from worker_common import WorkerHome
from test_worker_stage_a import StageA, TID as STAGE_TID   # the fixture only (it defines no tests)

HOUR = 3_600_000
ACCOUNT = "+14155550123"
THUMBS = "\U0001F44D"
ORDER = "Work order: in wallet, add a CHANGELOG entry for 1.4\nand run the unit tests."


def load_approvedmsg():
    spec = importlib.util.spec_from_file_location("approvedmsg_under_test", os.path.join(SCRIPTS, "approvedmsg.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def quote_reply(src, body, quote_id, ts, author=AGENT, text=ORDER, gid=None):
    """A swipe-reply as signal-cli emits it: dataMessage.quote {id, author, authorNumber, authorUuid, text}."""
    dm = {"timestamp": ts, "message": body,
          "quote": {"id": quote_id, "author": author, "authorNumber": None, "authorUuid": author,
                    "text": text, "attachments": []}}
    if gid:
        dm["groupInfo"] = {"groupId": gid, "type": "DELIVER"}
    return {"source": src, "sourceUuid": src, "sourceName": "Someone", "timestamp": ts, "dataMessage": dm}


class Approved(WorkerHome):
    def setUp(self):
        super().setUp()
        self.am = load_approvedmsg()
        self.msg = self.now() - 60_000                 # The agent's DM, a minute ago

    def sent(self, ts=None, text=ORDER, recipients=(OWNER,), group=None, edit_of=None, where=None):
        """A line of the sealed send ledger, as rpc-proxy.py writes it."""
        e = {"ts": ts or self.msg, "at": "2026-11-26T12:00:00Z", "recipients": list(recipients), "group": group,
             "note_to_self": False, "message": text, "quote_ts": None, "edit_of": edit_of,
             "results": [{"uuid": OWNER, "number": None, "type": "SUCCESS"}]}
        with open(where or self.path("sent.jsonl"), "a") as fh:
            fh.write(json.dumps(e) + "\n")

    def verify(self, ts=None, used=lambda _ts: False):
        return self.am.verify(ts or self.msg, self.path("messages.jsonl"), self.path("sent.jsonl"), {OWNER},
                              [AGENT, ACCOUNT], 24, self.now(), used=used)

    def refused(self, why, ts=None, used=lambda _ts: False):
        with self.assertRaises(self.am.Refused) as cm:
            self.verify(ts, used)
        self.assertIn(why, str(cm.exception))


class Verify(Approved):
    def test_reaction_on_the_sealed_message(self):
        self.sent()
        at = self.msg + 5000
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=at))
        r = self.verify()
        self.assertEqual((r["text"], r["approval_ts"], r["kind"], r["source"]), (ORDER, at, "reaction", "ledger"))

    def test_other_approving_emoji_and_skin_tones_and_number_author(self):
        self.sent()
        for i, emoji in enumerate(("✅", "\U0001F44C", "\U0001F44D\U0001F3FD", "✅️")):
            with self.subTest(emoji=emoji):
                self.write_messages(reaction_msg(OWNER, emoji, self.msg, target_author=ACCOUNT,
                                                 ts=self.msg + 1000 * (i + 1)))
                self.assertEqual(self.verify()["how"], emoji)

    def test_quote_reply_words(self):
        self.sent()
        for i, body in enumerate(("yes", " Go ", "OK", "y", "approved", "Yes!", THUMBS, "✅")):
            with self.subTest(body=body):
                self.write_messages(quote_reply(OWNER, body, self.msg, ts=self.msg + 1000 * (i + 1)))
                r = self.verify()
                self.assertEqual((r["kind"], r["text"], r["source"]), ("reply", ORDER, "ledger"))

    def test_quote_reply_without_ledger_uses_the_quoted_text(self):
        self.write_messages(quote_reply(OWNER, "go", self.msg, ts=self.msg + 1000, text="Work order: as quoted"))
        r = self.verify()
        self.assertEqual((r["text"], r["source"]), ("Work order: as quoted", "quote"))

    def test_rejects_a_non_owner_reaction(self):
        self.sent()
        self.write_messages(reaction_msg(STRANGER, THUMBS, self.msg, ts=self.msg + 1000))
        self.refused("no approval from the owner")

    def test_rejects_a_reaction_in_a_group(self):
        self.sent()
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000, gid=GROUP),
                            quote_reply(OWNER, "yes", self.msg, ts=self.msg + 2000, gid=GROUP))
        self.refused("no approval from the owner")

    def test_rejects_other_emoji(self):
        self.sent()
        for i, emoji in enumerate(("\U0001F44E", "❤️", "\U0001F602")):
            with self.subTest(emoji=emoji):
                self.write_messages(reaction_msg(OWNER, emoji, self.msg, ts=self.msg + 1000 * (i + 1)))
                self.refused("is not an approval")

    def test_rejects_a_removed_or_replaced_approval(self):
        self.sent()
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000),
                            reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 2000, remove=True))
        self.refused("was removed")
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 3000),
                            reaction_msg(OWNER, "\U0001F44E", self.msg, ts=self.msg + 4000))
        self.refused("is not an approval")
        self.write_messages(reaction_msg(OWNER, "✅", self.msg, ts=self.msg + 5000))     # approved again
        self.assertEqual(self.verify()["approval_ts"], self.msg + 5000)

    def test_rejects_a_reaction_on_another_message_or_author(self):
        self.sent()
        self.sent(ts=self.msg + 10, text="Work order: something else")
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg + 10, ts=self.msg + 1000),
                            reaction_msg(OWNER, THUMBS, self.msg, target_author=OWNER, ts=self.msg + 2000),
                            quote_reply(OWNER, "yes", self.msg, author=STRANGER, ts=self.msg + 3000))
        self.refused("not on a message the agent sent")
        self.refused("not the agent's")

    def test_rejects_a_bare_reaction_without_the_ledger(self):
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000))
        self.refused("a reaction alone is not enough")

    def test_rejects_a_forged_ledger_in_the_data_dir(self):
        # The agent can write its data dir (and outbound.log); neither counts as the ledger.
        self.sent(where=self.dpath("sent.jsonl"))
        self.sent_log(OWNER, self.msg, ORDER)
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000))
        self.refused("a reaction alone is not enough")

    def test_rejects_stale_future_and_used_approvals(self):
        old = self.now() - 30 * HOUR
        self.sent(ts=old)
        self.write_messages(reaction_msg(OWNER, THUMBS, old, ts=old + 1000))
        self.refused("older than max_age_hours", ts=old)
        later = self.msg + 10
        self.sent(ts=later)
        self.write_messages(reaction_msg(OWNER, THUMBS, later, ts=self.now() + 3 * HOUR))
        self.refused("in the future", ts=later)
        self.sent()
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000))
        self.assertTrue(self.verify())
        self.refused("already used", used=lambda ts: ts == self.msg + 1000)

    def test_rejects_an_approval_older_than_the_message(self):
        self.sent()
        self.write_messages(quote_reply(OWNER, "yes", self.msg, ts=self.msg - 1))
        self.refused("not newer than the message")

    def test_rejects_non_affirmative_replies(self):
        self.sent()
        for i, body in enumerate(("no", "yes but only the tests", "go ahead and also push to main", "maybe",
                                  "\U0001F44E", "")):
            with self.subTest(body=body):
                self.write_messages(quote_reply(OWNER, body, self.msg, ts=self.msg + 1000 * (i + 1)))
                self.refused("not a plain approval")

    def test_rejects_a_quote_that_differs_from_the_ledger(self):
        self.sent()
        self.write_messages(quote_reply(OWNER, "yes", self.msg, ts=self.msg + 1000, text="Work order: push to main"))
        self.refused("differs from the sent message")

    def test_rejects_messages_not_sent_to_the_owner_directly(self):
        for kw, why in (({"recipients": (STRANGER,)}, "not sent to the owner's direct chat"),
                        ({"recipients": (), "group": GROUP}, "not sent to the owner's direct chat"),
                        ({"recipients": (OWNER, STRANGER)}, "not sent to the owner's direct chat")):
            with self.subTest(kw=kw):
                if os.path.exists(self.path("sent.jsonl")):
                    os.remove(self.path("sent.jsonl"))
                self.sent(**kw)
                self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000))
                self.refused(why)

    def test_edits_need_the_final_version(self):
        self.sent(text="Work order: v1")
        edit = self.msg + 30_000
        self.sent(ts=edit, text=ORDER, edit_of=self.msg)
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=edit + 1000),
                            reaction_msg(OWNER, THUMBS, edit, ts=edit + 2000))
        self.refused("was edited afterwards", ts=self.msg)
        self.assertEqual(self.verify(ts=edit)["text"], ORDER)
        self.sent(ts=edit + 5000, text="Work order: v3", edit_of=self.msg)        # edited again after the 👍
        self.refused("was edited afterwards", ts=edit)

    def test_conflicting_ledger_entries(self):
        self.sent()
        self.sent(text="Work order: other")
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000))
        self.refused("conflicting")


class Submit(Approved):
    def submit(self, *args):
        return subprocess.run([sys.executable, "-B", self.path("task.py"), "submit", *args], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def test_submit_approved_message(self):
        self.sent()
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000))
        r = self.submit("--approved-msg", str(self.msg), "--repo", "wallet", "--pr", "7")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("approved by the owner", r.stdout)
        [name] = self.tasks("queue")
        with open(os.path.join(self.data, "tasks", "queue", name)) as fh:
            t = json.load(fh)
        self.assertEqual(set(t), {"id", "approved_msg", "repo", "submitted_at", "pr"})
        self.assertEqual(t["approved_msg"], self.msg)
        again = self.submit("--approved-msg", str(self.msg), "--repo", "wallet")
        self.assertIn("already task", again.stderr)

    def test_submit_refuses_unapproved_and_needs_exactly_one_reference(self):
        self.sent()
        r = self.submit("--approved-msg", str(self.msg), "--repo", "wallet")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no approval from the owner", r.stderr)
        r = self.submit("--approved-msg", str(self.msg), "--owner-ts", "5", "--repo", "wallet")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not allowed with", r.stderr)
        r = self.submit("--repo", "wallet")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.tasks("queue"), [])


class Dispatch(Approved):
    TID = "T20261126130000-abc123"

    def setUp(self):
        super().setUp()
        self.render()

    def run_task(self, tid=None, **extra):
        t = {"id": tid or self.TID, "approved_msg": self.msg, "repo": "wallet"}
        t.update(extra)
        self.queue(t)
        return self.dispatch()

    def test_reaction_approved_work_order_runs_with_the_agent_text(self):
        self.sent()
        at = self.msg + 1000
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=at))
        self.run_task(note="extra context")
        md = self.outcome("done", self.TID)
        self.assertIn("- status: done", md)
        self.assertIn(f"- approved_msg: {self.msg}", md)
        self.assertIn(f"- approved_by: {at} (reaction {THUMBS}; text from the ledger)", md)
        p = self.prompt()
        self.assertIn("written by the Signal agent", p)
        self.assertIn("approved it", p)
        self.assertIn("approval with a 👍", p)
        start = p.index("<<<APPROVED-WORK-ORDER-")
        self.assertIn(ORDER, p[start:p.index("APPROVED-WORK-ORDER-", start + 10)])
        self.assertNotIn("OWNER-REQUEST", p)
        with open(os.path.join(self.state, "ledger.jsonl")) as fh:
            [entry] = [e for e in map(json.loads, fh) if "owner_ts" in e]      # plus a "launched" line
        self.assertEqual((entry["owner_ts"], entry["approved_msg"]), (at, self.msg))
        self.assertEqual([e for e in self.worker_log() if e["event"] == "start"][0]["approved_msg"], self.msg)

    def test_reused_approval_or_message_is_rejected(self):
        self.sent()
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000))
        self.run_task()
        self.run_task(tid="T20261126130001-abc123")                     # the same agent message again
        self.assertIn("already dispatched", self.outcome("rejected", "T20261126130001-abc123"))
        # The approval, used as if it were an owner request, is spent too.
        self.queue({"id": "T20261126130002-abc123", "owner_ts": self.msg + 1000, "repo": "wallet"})
        self.dispatch()
        self.assertIn("- status: rejected", self.outcome("rejected", "T20261126130002-abc123"))

    def test_forged_ledger_in_the_data_dir_is_ignored(self):
        self.sent(where=self.dpath("sent.jsonl"))
        self.sent_log(OWNER, self.msg, ORDER)
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000))
        self.run_task()
        md = self.outcome("rejected", self.TID)
        self.assertIn("a reaction alone is not enough", md)
        self.assertIsNone(self.prompt())

    def test_quote_reply_fallback_without_the_ledger(self):
        self.write_messages(quote_reply(OWNER, "yes", self.msg, ts=self.msg + 1000))
        self.run_task()
        self.assertIn("text from the quote", self.outcome("done", self.TID))
        p = self.prompt()
        self.assertIn(ORDER, p)
        self.assertIn("as quoted in the owner's reply", p)

    def test_rejections_reach_the_result_file(self):
        self.sent()
        self.write_messages(reaction_msg(STRANGER, THUMBS, self.msg, ts=self.msg + 1000),
                            reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 2000, gid=GROUP))
        self.run_task()
        md = self.outcome("rejected", self.TID)
        self.assertIn(f"- approved_msg: {self.msg}", md)
        self.assertIn("no approval from the owner", md)

    def test_task_with_both_or_neither_reference_is_rejected(self):
        self.queue({"id": "T20261126130003-abc123", "approved_msg": self.msg, "owner_ts": self.msg, "repo": "wallet"})
        self.queue({"id": "T20261126130004-abc123", "repo": "wallet"})
        self.dispatch()
        for tid in ("T20261126130003-abc123", "T20261126130004-abc123"):
            self.assertIn("exactly one of owner_ts and approved_msg", self.outcome("rejected", tid))

    def test_owner_must_be_a_direct_admin(self):
        from common import config
        self.set_worker()
        cfg = config(worker={"repos": {"wallet": self.repo}}, direct={})
        self.write_config(cfg)
        self.render()
        self.sent()
        self.write_messages(reaction_msg(OWNER, THUMBS, self.msg, ts=self.msg + 1000))
        self.run_task()
        self.assertIn("names no owner", self.outcome("rejected", self.TID))


class ApprovedContinue(StageA):
    """--approved-msg combines with --pr (stage A): the approved text, on the PR's branch."""

    def test_approved_work_order_continues_a_pr(self):
        msg = self.now() - 60_000
        with open(self.path("sent.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts": msg, "recipients": [OWNER], "group": None, "message": ORDER,
                                 "edit_of": None}) + "\n")
        self.write_messages(quote_reply(OWNER, "go", msg, ts=msg + 1000))
        self.github(pr=self.pr())
        self.queue({"id": STAGE_TID, "approved_msg": msg, "repo": "wallet", "pr": 7})
        self.dispatch()
        md = self.outcome("done", STAGE_TID)
        self.assertIn("- status: done", md)
        self.assertIn("- pr: #7 (continued)", md)
        self.assertIn(f"- approved_msg: {msg}", md)
        p = self.prompt()
        self.assertIn("You are CONTINUING pull request #7", p)
        self.assertIn(ORDER, p)
        self.assertIn('saying "go"', p)


if __name__ == "__main__":
    import unittest
    unittest.main()
