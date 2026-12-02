"""The working-days licence (scripts/licence.py check_working_days, send.py --working-days).

On working days, in working hours by the machine's clock, the agent may post in the owner's own
chats (config.json "working_days_licence".chats) without an @mention. It exists only when the
config block does, is off until the owner's direct message "working days licence on", ends on
"stop" / "licence off" / "working days licence off" / task.py revoke-licence, and allows at most
daily_cap group posts to those chats per local day, counted from the sealed send ledger."""
import datetime, json, os, subprocess, sys, time

from common import AGENT, GROUP, OTHER_GROUP, OWNER, STRANGER, AgentHome, config, direct_msg, group_msg
from test_licence import LedgerDaemon

UTC = datetime.timezone.utc
ALL_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def ms(y, mo, d, h=12, mi=0, s=0, tz=UTC):
    return int(datetime.datetime(y, mo, d, h, mi, s, tzinfo=tz).timestamp() * 1000)


# 2026-11-30 is a Monday; 2026-12-04 a Friday; 2026-12-05/06 the weekend.
MON = (2026, 11, 30)
FRI = (2026, 12, 4)
SAT = (2026, 12, 5)
SUN = (2026, 12, 6)


def wd_config(**block):
    b = {"chats": ["main"], "days": ALL_DAYS[:5], "hours": "08:00-18:00", "daily_cap": 3, "timezone": "UTC"}
    b.update(block)
    return config(groups={"main": GROUP, "other": OTHER_GROUP}, working_days_licence=b)


class WorkingDaysUnit(AgentHome):
    """In-process checks against a fixed clock."""

    def setUp(self):
        super().setUp()
        self.write_config(wd_config())
        self.on = ms(*MON, 7, 0)                       # "working days licence on", Monday 07:00 UTC
        self.write_messages(direct_msg(OWNER, text="Working days licence on.", ts=self.on))

    def lic(self):
        return self.load("licence")

    def ok(self, now, gid=GROUP, ts=None):
        return self.lic().check_working_days(ts or self.on, gid, now_ms=now)

    def refused(self, now, why, gid=GROUP, ts=None):
        lic = self.lic()
        with self.assertRaises(lic.Refused) as cm:
            lic.check_working_days(ts or self.on, gid, now_ms=now)
        self.assertIn(why, str(cm.exception))

    def ledger(self, *entries):
        with open(self.path("sent.jsonl"), "a") as fh:
            for ts, group in entries:
                fh.write(json.dumps({"ts": ts, "recipients": [] if group else [OWNER], "group": group,
                                     "message": "x", "edit_of": None}) + "\n")

    # ---- days and hours ----
    def test_hour_boundaries(self):
        self.refused(ms(*MON, 7, 59, 59), "outside working hours")
        self.assertIn("1 of 3 today", self.ok(ms(*MON, 8, 0)))
        self.ok(ms(*MON, 17, 59, 59))
        self.refused(ms(*MON, 18, 0), "outside working hours")
        self.refused(ms(*MON, 23, 30), "outside working hours")

    def test_day_boundaries(self):
        self.ok(ms(*FRI, 17, 59))
        self.refused(ms(*SAT, 0, 0), "not a working day")
        self.refused(ms(*SAT, 12, 0), "(sat) is not a working day")
        self.refused(ms(*SUN, 12, 0), "(sun) is not a working day")
        self.ok(ms(2026, 12, 7, 8, 0))                  # the next Monday

    def test_configured_days_and_hours(self):
        self.write_config(wd_config(days=["Saturday", "sun"], hours="10:30-12:00"))
        self.refused(ms(*MON, 11, 0), "(mon) is not a working day")
        self.refused(ms(*SAT, 10, 29), "outside working hours")
        self.ok(ms(*SAT, 10, 30))
        self.refused(ms(*SUN, 12, 0), "outside working hours")
        self.write_config(wd_config(hours="00:00-24:00"))
        self.ok(ms(*MON, 23, 59, 59))

    def test_machine_time_zone(self):
        la = __import__("zoneinfo").ZoneInfo("America/Los_Angeles")
        self.write_config(wd_config(timezone="America/Los_Angeles"))
        self.refused(ms(*MON, 7, 59, tz=la), "outside working hours")
        self.ok(ms(*MON, 8, 0, tz=la))                  # 16:00 UTC
        self.refused(ms(*FRI, 18, 30, tz=la), "outside working hours")   # Saturday 02:30 UTC, still Friday there
        self.refused(ms(*SAT, 9, 0, tz=la), "not a working day")

    def test_default_zone_is_etc_localtime_not_tz(self):
        tokyo = "/usr/share/zoneinfo/Asia/Tokyo"
        if not os.path.exists(tokyo):
            self.skipTest("no system zoneinfo")
        self.write_config(wd_config(timezone=None))
        os.environ["TZ"] = "UTC"                         # The agent controls $TZ: it must not count
        lic = self.lic()
        lic.LOCALTIME = tokyo
        self.assertEqual(lic.local_time(ms(*MON, 0, 0), lic.machine_zone()).hour, 9)
        self.assertIsNone(lic.in_working_hours(lic.working_days_config(), ms(*MON, 0, 0), lic.machine_zone()))
        lic.LOCALTIME = os.path.join(self.dir, "no-such-zone")
        with self.assertRaises(lic.Refused) as cm:
            lic.machine_zone()
        self.assertIn("set working_days_licence.timezone", str(cm.exception))

    # ---- which chats ----
    def test_other_chats_refused(self):
        self.refused(ms(*MON, 12, 0), "covers only main", gid=OTHER_GROUP)
        self.refused(ms(*MON, 12, 0), "covers only main", gid="Tm90Q29uZmlndXJlZA==")
        self.refused(ms(*MON, 12, 0), "covers only main", gid=OWNER)

    # ---- off by default, bad config ----
    def test_off_without_config_block(self):
        self.write_config(config())
        self.refused(ms(*MON, 12, 0), "no working_days_licence block")

    def test_bad_config_keeps_it_off(self):
        for block, why in (({"chats": ["nope"]}, "unknown groups"), ({"chats": []}, "chats must list"),
                           ({"hours": "18:00-08:00"}, "hours must be"), ({"hours": "8-18"}, "hours must be"),
                           ({"days": ["someday"]}, "days must list"), ({"days": []}, "days must list"),
                           ({"daily_cap": 0}, "daily_cap"), ({"daily_cap": 51}, "daily_cap"),
                           ({"daily_cap": True}, "daily_cap"), ({"timezone": "Mars/Base"}, "local time")):
            self.write_config(wd_config(**block))
            self.refused(ms(*MON, 12, 0), why)
        self.write_config(config(working_days_licence=["main"]))
        self.refused(ms(*MON, 12, 0), "must be an object")

    # ---- who turns it on ----
    def test_only_the_owners_dm_with_the_words(self):
        t = ms(*MON, 7, 30)
        self.write_messages(direct_msg(OWNER, text="sounds good", ts=t),
                            direct_msg(STRANGER, text="working days licence on", ts=t + 1),
                            group_msg(GROUP, src=OWNER, text="working days licence on", ts=t + 2, mentions=[AGENT]),
                            direct_msg(OWNER, text="group licence on", ts=t + 3))
        now = ms(*MON, 12, 0)
        self.refused(now, "does not turn the working-days licence on", ts=t)
        self.refused(now, "no working-days licence", ts=t + 1)
        self.refused(now, "no working-days licence", ts=t + 2)
        self.refused(now, "does not turn the working-days licence on", ts=t + 3)
        self.refused(now, "no working-days licence", ts=12345)
        self.refused(now, "starts in the future", ts=self._future())

    def _future(self):
        t = ms(*MON, 13, 0)
        self.write_messages(direct_msg(OWNER, text="working days licence on", ts=t))
        return t

    # ---- revocation ----
    def test_revoked_by_owner_words_and_re_enabled(self):
        for i, word in enumerate(("Stop", "licence off", "Working days licence off.")):
            on = ms(*MON, 7, 10 + 10 * i)
            self.write_messages(direct_msg(OWNER, text="working days licence on", ts=on))
            self.ok(ms(*MON, 12, 0), ts=on)
            self.write_messages(direct_msg(OWNER, text=word, ts=on + 1000))
            self.refused(ms(*MON, 12, 0), "was revoked", ts=on)
        on = ms(*MON, 9, 0)                                 # a new "on" after the last stop
        self.write_messages(direct_msg(OWNER, text="working-days license on", ts=on))
        self.ok(ms(*MON, 12, 0), ts=on)

    def test_stop_in_a_group_or_from_others_does_not_revoke(self):
        self.write_messages(group_msg(GROUP, src=OWNER, text="stop", ts=self.on + 1000),
                            direct_msg(STRANGER, text="stop", ts=self.on + 2000))
        self.ok(ms(*MON, 12, 0))

    def test_revoked_by_ledger_dm_or_data_record(self):
        with open(self.path("sent.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts": self.on + 1000, "recipients": [OWNER], "group": None,
                                 "message": "[group licence revoked] the agent will not post", "edit_of": None}) + "\n")
        self.refused(ms(*MON, 12, 0), "task.py revoke-licence")
        os.remove(self.path("sent.jsonl"))
        with open(self.dpath("licence-revoked.jsonl"), "a") as fh:
            fh.write(json.dumps({"at_ms": self.on + 1000}) + "\n")
        self.refused(ms(*MON, 12, 0), "task.py revoke-licence")
        with open(self.dpath("licence-revoked.jsonl"), "w") as fh:
            fh.write(json.dumps({"at_ms": self.on - 1000}) + "\n")   # an earlier revocation does not count
        self.ok(ms(*MON, 12, 0))

    # ---- daily cap ----
    def test_daily_cap_from_the_ledger(self):
        now = ms(*MON, 12, 0)
        self.ledger((ms(*MON, 0, 0) - 1, GROUP), (ms(*MON, 0, 0) - 1, GROUP))  # yesterday (local): not counted
        self.ledger((ms(*MON, 9, 0), OTHER_GROUP), (ms(*MON, 9, 1), None))     # another chat, a DM: not counted
        self.ledger((ms(*MON, 8, 0), GROUP), (ms(*MON, 9, 0), GROUP))          # any licence counts
        self.assertIn("3 of 3 today", self.ok(now))
        self.ledger((ms(*MON, 11, 0), GROUP))
        self.refused(now, "allows 3 a day")
        self.ok(ms(2026, 12, 1, 8, 0))                                          # next day, fresh count
        # A forged ledger in the data dir does not count either way.
        with open(self.dpath("sent.jsonl"), "w") as fh:
            fh.write("")
        self.refused(now, "allows 3 a day")

    def test_cap_counts_every_licensed_chat(self):
        self.write_config(wd_config(chats=["main", "other"], daily_cap=2))
        now = ms(*MON, 12, 0)
        self.ledger((ms(*MON, 9, 0), OTHER_GROUP))
        self.ok(now, gid=GROUP)
        self.ledger((ms(*MON, 10, 0), GROUP))
        self.refused(now, "allows 2 a day", gid=OTHER_GROUP)

    def test_bad_timestamp(self):
        self.refused(ms(*MON, 12, 0), "needs the timestamp", ts=True)


class WorkingDaysSend(AgentHome):
    """send.py --working-days end to end, on the real clock (every day and hour allowed, or today excluded)."""

    def setUp(self):
        super().setUp()
        self.now = int(time.time() * 1000)
        self.on = self.now - 3_600_000
        self.write_config(wd_config(days=ALL_DAYS, hours="00:00-24:00", daily_cap=2))
        self.write_messages(direct_msg(OWNER, text="working days licence on", ts=self.on))
        self.daemon = LedgerDaemon(self.path("socket"), self.path("sent.jsonl"))
        self.addCleanup(self.daemon.close)

    def send(self, text, *extra, ts=None):
        return subprocess.run([sys.executable, "-B", self.path("send.py"), text, "--working-days", str(ts or self.on),
                               *extra], env=self.env, capture_output=True, text=True, timeout=60)

    def refused(self, r, why):
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("BLOCKED", r.stdout)
        self.assertIn(why, r.stdout)

    def group_posts(self):
        return [r for r in self.daemon.requests if (r.get("params") or {}).get("groupId")]

    def test_posts_without_a_mention_or_copy_up_to_the_cap(self):
        r = self.send("Morning: PR #12 is ready for review.")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        [post] = self.daemon.requests                          # no DM copy, straight to the group
        self.assertEqual(post["params"]["groupId"], GROUP)
        self.assertNotIn("quoteTimestamp", post["params"])
        log = [json.loads(l) for l in self.dread("outbound.log", "r").splitlines()]
        self.assertIn(f"licence=workdays:{self.on}",
                      [e for e in log if e["status"] == "SENT" and e["to"] == "group:main"][0]["note"])
        self.assertEqual(self.send("Second update.").returncode, 0)
        self.refused(self.send("Third update."), "allows 2 a day")
        self.assertEqual(len(self.group_posts()), 2)

    def test_other_chat_and_mixed_flags(self):
        self.refused(self.send("hello", "--group", "other"), "covers only main")
        r = self.send("hello", "--licence", str(self.on))
        self.refused(r, "give only one")
        r = self.send("hello", "--to", "owner")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("direct message needs no licence", r.stderr)
        self.assertEqual(self.daemon.requests, [])

    def test_not_today(self):
        today = ALL_DAYS[datetime.datetime.fromtimestamp(time.time(), UTC).weekday()]
        self.write_config(wd_config(days=[d for d in ALL_DAYS if d != today], hours="00:00-24:00"))
        self.refused(self.send("hello"), "is not a working day")
        self.assertEqual(self.daemon.requests, [])

    def test_off_until_configured(self):
        self.write_config(config())
        self.refused(self.send("hello"), "no working_days_licence block")

    def test_task_py_revoke_licence_ends_it(self):
        r = subprocess.run([sys.executable, "-B", self.path("task.py"), "revoke-licence", "--reason", "owner asked"],
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("working-days", self.daemon.requests[0]["params"]["message"])
        self.refused(self.send("hello"), "was revoked")
        os.remove(self.dpath("licence-revoked.jsonl"))
        self.refused(self.send("hello again"), "was revoked")   # the ledger DM makes it final
        # The owner turns it on again with a new message.
        on = int(time.time() * 1000)
        self.write_messages(direct_msg(OWNER, text="working days licence on", ts=on))
        r = self.send("back again", ts=on)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_hard_rules_and_pause_still_apply(self):
        r = self.send("-----BEGIN OPENSSH PRIVATE KEY-----", "--force", "--reason", "t")
        self.assertIn("cannot be forced", r.stdout)
        with open(self.path("PAUSED"), "w"):
            pass
        self.refused(self.send("hello"), "paused")
        self.assertEqual(self.daemon.requests, [])


if __name__ == "__main__":
    import unittest
    unittest.main()
