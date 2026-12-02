"""Owner approvals for commands the deletion guardrail blocks."""
import hashlib, json, os, re, subprocess, sys, time, unittest

from common import GROUP, OWNER, STRANGER, direct_msg, reaction_msg
from test_session_fixture import APPROVAL, GuardCase

CMD = "rm new.txt"


class Approvals(GuardCase):
    def setUp(self):
        super().setUp()
        self.write(self.repo, "new.txt", "draft\n")
        self.now = int(time.time() * 1000)

    def ask(self, cmd=CMD, ask_ts=None):
        """Request + `sent`, as the agent would. Returns (id, hash, ask_ts)."""
        out = self.approval("request", "--cmd", cmd)
        rid = re.search(r"request id: (R[0-9a-f]{6})", out).group(1)
        h = re.search(r"hash: ([0-9a-f]{12})", out).group(1)
        self.assertIn("send.py", out)
        self.assertIn("--to owner", out)
        ask_ts = ask_ts or self.now - 60_000
        self.approval("sent", rid, "--ts", str(ask_ts))
        return rid, h, ask_ts

    def quote_reply(self, text, ask_ts, quoted, ts):
        env = direct_msg(OWNER, text, ts=ts)
        env["dataMessage"]["quote"] = {"id": ask_ts, "author": "x", "text": quoted}
        return env

    def test_denial_explains_how_to_ask(self):
        why = self.assertDenied(CMD)
        self.assertIn("approval.py request --cmd 'rm new.txt'", why)
        self.assertIn("approval.py sent", why)

    def test_quoted_reply_approves_once(self):
        rid, h, ask = self.ask()
        self.messages(self.quote_reply("yes, approve", ask, f"Approval request {rid} [{h}]: ...", ask + 1000))
        d, why = self.bash(CMD)
        self.assertEqual(d, "allow", why)
        self.assertDenied(CMD, contains="already used")                # single use

    def test_quote_of_other_text_refused(self):
        rid, h, ask = self.ask()
        self.messages(self.quote_reply("approve", ask, "Approval request R000000 [000000000000]", ask + 1000))
        self.assertDenied(CMD)

    def test_reply_naming_id_approves(self):
        rid, h, ask = self.ask()
        self.messages(direct_msg(OWNER, f"{rid} ok go ahead", ts=ask + 1000))
        self.assertEqual(self.bash(CMD)[0], "allow")

    def test_thumbs_up_reaction_approves(self):
        rid, h, ask = self.ask()
        self.messages(reaction_msg(OWNER, "\U0001F44D", ask, ts=ask + 1000))
        self.assertEqual(self.bash(CMD)[0], "allow")
        self.assertDenied(CMD)

    def test_thumbs_down_declines(self):
        rid, h, ask = self.ask()
        self.messages(reaction_msg(OWNER, "\U0001F44E", ask, ts=ask + 1000))
        self.assertDenied(CMD, contains="DECLINED")
        # a later thumbs-up on the same ask does not revive it
        self.messages(reaction_msg(OWNER, "\U0001F44D", ask, ts=ask + 2000))
        self.assertDenied(CMD)

    def test_removed_reaction_does_not_count(self):
        rid, h, ask = self.ask()
        self.messages(reaction_msg(OWNER, "\U0001F44D", ask, ts=ask + 1000),
                      reaction_msg(OWNER, "\U0001F44D", ask, ts=ask + 2000, remove=True))
        self.assertDenied(CMD)

    def test_non_owner_refused(self):
        rid, h, ask = self.ask()
        self.messages(reaction_msg(STRANGER, "\U0001F44D", ask, ts=ask + 1000),
                      direct_msg(STRANGER, f"{rid} approve", ts=ask + 1100))
        self.assertDenied(CMD)

    def test_group_message_refused(self):
        rid, h, ask = self.ask()
        self.messages(reaction_msg(OWNER, "\U0001F44D", ask, ts=ask + 1000, gid=GROUP))
        g = direct_msg(OWNER, f"{rid} approve", ts=ask + 1100)
        g["dataMessage"]["groupInfo"] = {"groupId": GROUP, "type": "DELIVER"}
        self.messages(g)
        self.assertDenied(CMD)

    def test_answer_before_ask_refused(self):
        rid, h, ask = self.ask()
        self.messages(direct_msg(OWNER, f"{rid} approve", ts=ask - 10))
        self.assertDenied(CMD)

    def test_expired_refused(self):
        ask = self.now - 25 * 3_600_000
        rid, h, ask = self.ask(ask_ts=ask)
        self.messages(reaction_msg(OWNER, "\U0001F44D", ask, ts=ask + 1000))
        self.assertDenied(CMD, contains="expired")

    def test_hash_mismatch_refused(self):
        rid, h, ask = self.ask("rm -f new.txt")
        self.messages(reaction_msg(OWNER, "\U0001F44D", ask, ts=ask + 1000))
        self.assertDenied(CMD)                                         # a different command
        self.assertEqual(self.bash("rm -f new.txt")[0], "allow")

    def test_forged_request_file_cannot_grant(self):
        # 1. a request file nobody answered
        with open(os.path.join(self.data, "approval-requests", "Rdeadbe.json"), "w") as fh:
            json.dump({"id": "Rdeadbe", "hash": self._hash(CMD),
                       "cmd": CMD, "created": self.now, "ask_ts": self.now - 5000}, fh)
        self.assertDenied(CMD)
        # 2. re-pointing an approval already used for another command
        rid, h, ask = self.ask("rm -f new.txt")
        self.messages(reaction_msg(OWNER, "\U0001F44D", ask, ts=ask + 1000))
        self.assertEqual(self.bash("rm -f new.txt")[0], "allow")
        with open(os.path.join(self.data, "approval-requests", "Rforged.json"), "w") as fh:
            json.dump({"id": "Rforged", "hash": self._hash(CMD), "cmd": CMD, "created": self.now, "ask_ts": ask}, fh)
        self.assertDenied(CMD)
        # 3. junk in the request directory is ignored
        with open(os.path.join(self.data, "approval-requests", "junk.json"), "w") as fh:
            fh.write("{not json")
        self.assertDenied(CMD)

    def test_write_edit_key(self):
        p = self.write(self.repo, "draft.md", "".join(f"p {i}\n" for i in range(20)))
        ti = {"file_path": p, "content": ""}
        d, why = self.hook("Write", ti)
        self.assertEqual(d, "deny")
        key = re.search(r"approval.py request --cmd '([^']+)'", why).group(1)
        self.assertTrue(key.startswith(f"Write {p} sha256:"))
        rid, h, ask = self.ask(key)
        self.messages(reaction_msg(OWNER, "✅", ask, ts=ask + 1000))
        self.assertEqual(self.hook("Write", ti)[0], "allow")

    @staticmethod
    def _hash(key):
        import hashlib
        return hashlib.sha256(key.encode()).hexdigest()[:12]



class ApprovalPaths(GuardCase):
    """The approval DM shows paths the send guard lets through: repo-relative, work_dir-relative or ~."""

    def dm(self, cmd):
        env = dict(self.env, SAS_WORK_DIR=self.work_dir, HOME=self.base)
        r = subprocess.run([sys.executable, "-I", "-B", APPROVAL, "request", "--cmd", cmd], capture_output=True,
                           text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout.split("send this to the owner:", 1)[1]
        return out[out.index("Approval request"):out.index("Expires in")]

    def test_paths_are_relative_in_the_message_and_the_hash_binds_the_exact_command(self):
        os.makedirs(os.path.join(self.repo, "src"), exist_ok=True)
        notes = os.path.join(self.work_dir, "notes")
        os.makedirs(notes)
        cmd = (f"rm {self.repo}/src/old.py {self.repo} {notes}/x.md {self.base}/scratch.txt /etc/hosts "
               f"&& cat '{self.repo}/a.txt'")
        out = self.dm(cmd)
        self.assertIn("rm r/src/old.py r work_dir/notes/x.md ~/scratch.txt /etc/hosts && cat ", out)
        self.assertIn("r/a.txt", out)
        self.assertNotIn(self.base, out)
        h = re.search(r"\[([0-9a-f]{12})\]", out).group(1)
        self.assertEqual(h, hashlib.sha256(cmd.encode()).hexdigest()[:12])
        # The DM passes the default send-guard rules for local paths.
        self.assertNotRegex(out, r"/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+|/srv" + r"/dev\b")


if __name__ == "__main__":
    unittest.main()
