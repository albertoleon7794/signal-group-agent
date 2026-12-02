"""The standing group-posting licence (scripts/licence.py, send.py --licence).

Only the owner turns it on: his own direct message "group licence on", or his 👍 on the agent's
DM with a "Group licence request:" line (text from the sealed send ledger). It lasts 7 days and
allows at most 4 posts per rolling 24 hours, counted from the DM copies in the sealed ledger.
Each licensed post first DMs the owner a copy and is refused if that fails. The owner's "stop" or
task.py revoke-licence ends it. Every scan and HARD rule still applies."""
import json, os, socket, subprocess, sys, threading, time

from common import AGENT, GROUP, OWNER, STRANGER, AgentHome, direct_msg, group_msg, reaction_msg

THUMBS = "\U0001F44D"
DAY = 86_400_000
REQUEST = "I'd like to post in the group while you're away.\nGroup licence request: 7 days, coordination only."


class LedgerDaemon:
    """A daemon socket behind the proxy, in one: answers each `send` with a timestamp and appends it to
    the sealed ledger (<home>/sent.jsonl) as rpc-proxy.py would. fail_direct: DMs get an error."""

    def __init__(self, path, ledger, fail_direct=False):
        self.ledger, self.fail_direct, self.requests = ledger, fail_direct, []
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(8)
        self.srv.settimeout(0.2)
        self.stopping = False
        self.ts = int(time.time() * 1000)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.stopping:
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                if b"\n" not in buf:
                    continue
                req = json.loads(buf.split(b"\n")[0])
                self.requests.append(req)
                p = req.get("params") or {}
                if self.fail_direct and p.get("recipient"):
                    resp = {"jsonrpc": "2.0", "id": req["id"], "error": {"code": -1, "message": "untrusted identity"}}
                else:
                    self.ts += 10
                    resp = {"jsonrpc": "2.0", "id": req["id"], "result": {"timestamp": self.ts, "results": []}}
                    with open(self.ledger, "a") as fh:
                        fh.write(json.dumps({"ts": self.ts, "recipients": p.get("recipient") or [],
                                             "group": p.get("groupId"), "note_to_self": False,
                                             "message": p.get("message"), "edit_of": None}) + "\n")
                conn.sendall((json.dumps(resp) + "\n").encode())

    def close(self):
        self.stopping = True
        self.srv.close()
        self.thread.join(5)


class Licence(AgentHome):
    def setUp(self):
        super().setUp()
        self.now = int(time.time() * 1000)
        self.on = self.now - 3_600_000                     # "group licence on", an hour ago
        self.daemon = None

    def start_daemon(self, fail_direct=False):
        self.daemon = LedgerDaemon(self.path("socket"), self.path("sent.jsonl"), fail_direct)
        self.addCleanup(self.daemon.close)

    def turn_on(self, ts=None, text="Group licence on", src=OWNER, gid=None):
        env = direct_msg(src, text=text, ts=ts or self.on) if not gid else group_msg(gid, src=src, text=text,
                                                                                      ts=ts or self.on)
        self.write_messages(env)

    def send(self, text, *extra, lic=None):
        r = subprocess.run([sys.executable, "-B", self.path("send.py"), text, "--licence", str(lic or self.on),
                            *extra], env=self.env, capture_output=True, text=True, timeout=60)
        return r

    def task_py(self, *args):
        return subprocess.run([sys.executable, "-B", self.path("task.py"), *args], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def group_posts(self):
        return [r for r in self.daemon.requests if (r.get("params") or {}).get("groupId")]

    def dms(self):
        return [r["params"]["message"] for r in self.daemon.requests if (r.get("params") or {}).get("recipient")]

    def refused(self, r, why):
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("BLOCKED", r.stdout)
        self.assertIn(why, r.stdout)

    def test_owner_turns_it_on_and_each_post_dms_a_copy(self):
        self.turn_on()
        self.start_daemon()
        r = self.send("Any work for the worker tonight?")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        [post] = self.group_posts()
        self.assertEqual(post["params"]["message"], "Any work for the worker tonight?")
        self.assertNotIn("quoteTimestamp", post["params"])
        self.assertEqual(self.dms(), ["[posted to group under licence] Any work for the worker tonight?"])
        self.assertLess(self.daemon.requests.index(next(r for r in self.daemon.requests
                                                        if r["params"].get("recipient"))),
                        self.daemon.requests.index(post))                   # the copy goes first
        log = [json.loads(l) for l in self.dread("outbound.log", "r").splitlines()]
        self.assertIn(f"licence=standing:{self.on}", [e for e in log if e["status"] == "SENT"
                                                       and e["to"] == "group:main"][0]["note"])

    def test_approved_licence_request(self):
        msg = self.now - 600_000
        with open(self.path("sent.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts": msg, "recipients": [OWNER], "group": None, "message": REQUEST,
                                 "edit_of": None}) + "\n")
        self.write_messages(reaction_msg(OWNER, THUMBS, msg, ts=msg + 1000))
        self.start_daemon()
        r = self.send("PR #12 is ready for review.", lic=msg)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.group_posts()), 1)

    def test_an_approved_work_order_is_not_a_licence(self):
        msg = self.now - 600_000
        with open(self.path("sent.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts": msg, "recipients": [OWNER], "group": None,
                                 "message": "Work order: fix the docs", "edit_of": None}) + "\n")
        self.write_messages(reaction_msg(OWNER, THUMBS, msg, ts=msg + 1000))
        self.start_daemon()
        self.refused(self.send("hello", lic=msg), "not a licence request")
        self.assertEqual(self.daemon.requests, [])

    def test_forged_licence_request_in_the_data_dir(self):
        msg = self.now - 600_000
        with open(self.dpath("sent.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts": msg, "recipients": [OWNER], "group": None, "message": REQUEST}) + "\n")
        self.sent_log(OWNER, msg, REQUEST)
        self.write_messages(reaction_msg(OWNER, THUMBS, msg, ts=msg + 1000))
        self.start_daemon()
        self.refused(self.send("hello", lic=msg), "unlicensed group post")
        self.refused(self.send("hello again", lic=12345), "unlicensed group post")       # no such message
        self.assertEqual(self.daemon.requests, [])

    def test_owner_words_must_turn_it_on(self):
        self.turn_on(text="sounds good")
        self.start_daemon()
        self.refused(self.send("hello"), "does not turn the licence on")

    def test_non_owner_or_group_cannot_turn_it_on(self):
        self.turn_on(src=STRANGER)
        self.turn_on(ts=self.on + 1, gid=GROUP)                 # the owner, but in the group
        self.write_messages(group_msg(GROUP, src=OWNER, text="group licence on", ts=self.on + 2, mentions=[AGENT]))
        self.start_daemon()
        for ts in (self.on, self.on + 1, self.on + 2):
            self.refused(self.send(f"hello {ts}", lic=ts), "unlicensed group post")
        self.assertEqual(self.daemon.requests, [])

    def test_expired_after_seven_days(self):
        old = self.now - 7 * DAY - 60_000
        self.turn_on(ts=old)
        self.start_daemon()
        self.refused(self.send("hello", lic=old), "expired")
        msg = self.now - 8 * DAY
        with open(self.path("sent.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts": msg, "recipients": [OWNER], "group": None, "message": REQUEST}) + "\n")
        self.write_messages(reaction_msg(OWNER, THUMBS, msg, ts=msg + 1000))
        self.refused(self.send("hello again", lic=msg), "older than")

    def test_fifth_post_in_24_hours_is_refused(self):
        self.turn_on()
        # One copy from yesterday, outside the window, does not count.
        with open(self.path("sent.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts": self.now - DAY - 60_000, "recipients": [OWNER], "group": None,
                                 "message": "[posted to group under licence] old"}) + "\n")
        self.start_daemon()
        for i in range(4):
            r = self.send(f"status update {i}")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.refused(self.send("status update 5"), "at most 4")
        self.assertEqual(len(self.group_posts()), 4)
        # Quoted replies to an @mention and owner-asked posts are not counted or limited.
        self.write_messages(group_msg(GROUP, ts=self.now, mentions=[AGENT]))
        r = subprocess.run([sys.executable, "-B", self.path("send.py"), "answering you", "--quote-ts",
                            str(self.now)], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_copy_failure_refuses_the_post(self):
        self.turn_on()
        self.start_daemon(fail_direct=True)
        self.refused(self.send("Any work tonight?"), "did not go through")
        self.assertEqual(self.group_posts(), [])
        log = [json.loads(l) for l in self.dread("outbound.log", "r").splitlines()]
        self.assertTrue(any(e["status"] == "REFUSED" and "licence copy" in e["note"] for e in log))

    def test_owner_stop_revokes(self):
        self.turn_on()
        self.write_messages(direct_msg(OWNER, text="Stop.", ts=self.on + 1000))
        self.start_daemon()
        self.refused(self.send("hello"), "revoked")
        # A new "group licence on" after the stop starts a new licence.
        self.turn_on(ts=self.on + 2000)
        r = self.send("hello", lic=self.on + 2000)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_task_py_revoke_licence(self):
        self.turn_on()
        self.start_daemon()
        r = self.task_py("revoke-licence", "--reason", "the owner said so")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("group licence revoked", r.stdout)
        self.assertTrue(self.dms()[0].startswith("[group licence revoked]"))
        self.refused(self.send("hello"), "revoked")
        # Deleting the data-dir record does not bring it back: the DM is in the sealed ledger.
        os.remove(self.dpath("licence-revoked.jsonl"))
        self.refused(self.send("hello again"), "revoked")
        self.assertEqual(self.group_posts(), [])

    def test_hard_rules_still_block(self):
        self.turn_on()
        self.start_daemon()
        for text in ("-----BEGIN OPENSSH PRIVATE KEY-----", "look in .ssh/ for it", "x" * 130):
            r = subprocess.run([sys.executable, "-B", self.path("send.py"), text, "--licence", str(self.on),
                                "--force", "--reason", "test"], env=self.env, capture_output=True, text=True,
                               timeout=60)
            self.assertEqual(r.returncode, 2, r.stdout)
            self.assertIn("cannot be forced", r.stdout)
        self.refused(self.send("mail me at a@example.com"), "email")
        self.assertEqual(self.daemon.requests, [])

    def test_paused_and_mixed_flags(self):
        self.turn_on()
        self.start_daemon()
        self.write_messages(group_msg(GROUP, ts=self.now, mentions=[AGENT]))
        r = subprocess.run([sys.executable, "-B", self.path("send.py"), "hi", "--licence", str(self.on),
                            "--quote-ts", str(self.now)], env=self.env, capture_output=True, text=True, timeout=60)
        self.refused(r, "give only one")
        r = subprocess.run([sys.executable, "-B", self.path("send.py"), "hi", "--licence", str(self.on), "--to",
                            "owner"], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        with open(self.path("PAUSED"), "w"):
            pass
        self.refused(self.send("hello"), "paused")
        self.assertEqual(self.daemon.requests, [])


if __name__ == "__main__":
    import unittest
    unittest.main()
