"""Work-order ids (item 9): rpc-proxy.py stamps WO-n into work-order DMs and the sealed ledger;
`task.py supersede` makes the dispatcher refuse a 👍 on the replaced order; `task.py pending` lists
the orders awaiting a 👍."""
import json, os, subprocess, sys

from common import GROUP, OWNER, reaction_msg
from test_rpc_proxy import ProxyHome
from test_worker_tracks import Rig, BID
from test_worker_stage_a import TID

THUMBS = "\U0001F44D"


class Stamping(ProxyHome):
    def send(self, c, params, rid):
        return c.call("send", params, rid=rid)["result"]["timestamp"]

    def test_ids_are_stamped_and_recorded(self):
        self.start()
        c = self.client()
        t1 = self.send(c, {"recipient": [OWNER], "message": "WO-?: fix the docs\n\nWork order: in wallet, fix it."}, "a")
        t2 = self.send(c, {"recipient": [OWNER], "message": "Plan.\nWork order (backlog):\nPart 1: wallet\nx"}, "b")
        self.send(c, {"recipient": [OWNER], "message": "Just chatting, no order."}, "c")
        self.send(c, {"groupId": GROUP, "message": "Work order: not in a group"}, "d")
        t5 = self.send(c, {"recipient": [OWNER], "message": "WO-?: fixed wording\nWork order: in wallet, fix it well.",
                           "editTimestamp": t1}, "e")
        t6 = self.send(c, {"recipient": [OWNER], "message": "WO-1 again!\nWork order: forged id"}, "f")
        e = {x["ts"]: x for x in self.entries()}
        self.assertEqual((e[t1]["wo"], e[t1]["message"]), (1, "WO-1: fix the docs\n\nWork order: in wallet, fix it."))
        self.assertEqual((e[t2]["wo"], e[t2]["message"].splitlines()[0]), (2, "WO-2"))
        self.assertEqual([x.get("wo") for x in self.entries()][2:4], [None, None])
        self.assertEqual((e[t5]["wo"], e[t5]["message"].splitlines()[0]), (1, "WO-1: fixed wording"))   # edit keeps it
        self.assertEqual((e[t6]["wo"], e[t6]["message"].splitlines()[0]), (3, "WO-3"))   # the real id goes in
        sent = [json.loads(r)["params"]["message"] for r in self.up.raw]
        self.assertIn("WO-1: fix the docs\n\nWork order: in wallet, fix it.", sent)   # signal-cli sent the stamped text

    def test_numbering_continues_from_the_ledger(self):
        with open(self.ledger, "w") as fh:
            fh.write(json.dumps({"ts": 5, "recipients": [OWNER], "message": "WO-41\nWork order: old", "wo": 41}) + "\n")
        self.start()
        c = self.client()
        t = self.send(c, {"recipient": [OWNER], "message": "Work order: next"}, "a")
        self.assertEqual({x["ts"]: x.get("wo") for x in self.entries()}[t], 42)


class Supersede(Rig):
    def order(self, n, text="Work order: in wallet, fix the README."):
        # A later order always gets a later ts. (now - 5000 - n gave two orders made 1 ms apart the
        # same ts, so the 👍 on the newer one resolved to the older, superseded one.)
        msg = self.now() - 60000 + 1000 * n
        e = {"ts": msg, "recipients": [OWNER], "group": None, "message": f"WO-{n}\n{text}", "edit_of": None, "wo": n}
        with open(self.path("sent.jsonl"), "a") as fh:
            fh.write(json.dumps(e) + "\n")
        return msg

    def test_a_thumbs_up_on_a_superseded_order_is_refused(self):
        self.github()
        old, new = self.order(5), self.order(6)
        self.write_messages(reaction_msg(OWNER, THUMBS, old, ts=old + 2000))
        r = self.task_py("supersede", "WO-5", "WO-6")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.task_py("submit", "--approved-msg", str(old), "--repo", "wallet")
        self.assertIn("WO-5 was superseded by WO-6", r.stderr)                 # task.py's early answer
        self.queue({"id": TID, "approved_msg": old, "repo": "wallet"})        # and if it is queued anyway
        self.dispatch()
        self.assertIn("work order WO-5 was superseded by WO-6", self.outcome("rejected", TID))
        with open(os.path.join(self.data, "tasks", "superseded.txt")) as fh:
            self.assertIn("WO-5 superseded by WO-6", fh.read())
        with open(os.path.join(self.state, "superseded.json")) as fh:
            self.assertEqual(json.load(fh)["5"]["by"], 6)
        # Deleting the agent-side copy does not undo it: the record is the dispatcher's.
        os.remove(os.path.join(self.data, "tasks", "superseded.txt"))
        tid = "T20261126120000-abc555"
        self.queue({"id": tid, "approved_msg": old, "repo": "wallet"})
        self.dispatch()
        self.assertIn("superseded", self.outcome("rejected", tid))
        # The new one runs, and its report names its id.
        self.write_messages(reaction_msg(OWNER, THUMBS, new, ts=new + 3000))
        tid2 = "T20261126120000-abc556"
        self.queue({"id": tid2, "approved_msg": new, "repo": "wallet"})
        self.dispatch()
        self.assertIn("- work order: WO-6", self.outcome("done", tid2))

    def test_superseded_backlog_is_refused(self):
        old = self.order(7, "Work order (backlog):\nPart 1: wallet\nx")
        self.order(8)
        self.write_messages(reaction_msg(OWNER, THUMBS, old, ts=old + 2000))
        self.task_py("supersede", "7", "WO-8")
        d = os.path.join(self.data, "tasks", "backlog-requests")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, BID + ".json"), "w") as fh:
            json.dump({"id": BID, "approved_msg": old, "submitted_at": "x"}, fh)
        self.dispatch()
        b = self.backlog()
        self.assertEqual(b["state"], "rejected")
        self.assertIn("WO-7 was superseded by WO-8", b["reason"])

    def test_supersede_needs_two_real_work_orders(self):
        self.order(5)
        for args, why in ((["WO-5", "WO-9"], "WO-9 is not a work order"), (["WO-5", "WO-5"], "two different"),
                          (["five", "WO-5"], "two different")):
            with self.subTest(args=args):
                self.assertIn(why, self.task_py("supersede", *args).stderr)
        # A forged request file (agent-writable) naming unknown ids is ignored by the dispatcher.
        d = os.path.join(self.data, "tasks", "supersede")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "R20261127000000-abcdef.json"), "w") as fh:
            json.dump({"old": 5, "new": 99}, fh)
        self.github()
        self.dispatch()
        sup = os.path.join(self.state, "superseded.json")
        if os.path.exists(sup):
            with open(sup) as fh:
                self.assertNotIn("5", json.load(fh))


class Pending(Rig):
    def test_pending_lists_orders_awaiting_a_thumbs_up(self):
        o1 = self.order_at(1, "Work order: in wallet, fix the README.")
        o2 = self.order_at(2, "Work order (backlog):\nPart 1: wallet\nx")
        o3 = self.order_at(3, "Work order: in wallet, add docs.")
        self.write_messages(reaction_msg(OWNER, THUMBS, o2, ts=o2 + 2000))
        self.task_py("supersede", "WO-3", "WO-1")
        out = self.task_py("pending").stdout
        self.assertIn(f"WO-1 (work order, {o1}): awaiting the owner's 👍 | Work order: in wallet, fix the README.", out)
        self.assertIn(f"WO-2 (backlog, {o2}): APPROVED", out)
        self.assertIn(f"task.py submit --approved-msg {o2} --backlog", out)
        self.assertNotIn("WO-3", out)
        self.assertIn("WO-3 (work order", self.task_py("pending", "--all").stdout)
        self.assertNotIn(str(o3), out)

    def order_at(self, n, text):
        msg = self.now() - 10_000 + n
        e = {"ts": msg, "recipients": [OWNER], "group": None, "message": f"WO-{n}\n{text}", "edit_of": None, "wo": n}
        with open(self.path("sent.jsonl"), "a") as fh:
            fh.write(json.dumps(e) + "\n")
        return msg
