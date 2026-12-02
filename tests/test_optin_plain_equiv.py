"""With the worker off and session_hardening unset the simple agent behaves as on `main`.

Differential: the scripts of `main` (git archive) and of this tree run on the same plain config and the same
inbound messages; the outputs must match. Skipped when `main` is not a known ref. The always-on checks below
state the same facts without needing it."""
import json, os, shutil, subprocess, sys, tarfile, tempfile, unittest, io

from common import REPO, SCRIPTS, AGENT, OWNER, STRANGER, GROUP, OTHER_GROUP, group_msg, direct_msg, reaction_msg, env_line

SECRET = "-----BEGIN " + "RSA PRIVATE KEY-----"


def main_scripts(dest):
    r = subprocess.run(["git", "-C", REPO, "archive", "main", "scripts"], capture_output=True, timeout=60)
    if r.returncode != 0:
        return None
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as t:
        t.extractall(dest, filter="data")
    return os.path.join(dest, "scripts")


class Plain(unittest.TestCase):
    def setUp(self):
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="sga-equiv-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.cfg = {"account": "+14155550123", "agent_uuid": AGENT, "groups": {"main": GROUP},
                    "admins": {OWNER: "owner"}, "direct": {"owner": OWNER}, "stale_hours": 24}   # "direct" is ignored

    def home(self, name, scripts):
        h = os.path.join(self.base, name, "home")
        a = os.path.join(h, ".signal-agent")
        os.makedirs(a)
        for f in os.listdir(scripts):
            p = os.path.join(scripts, f)
            if os.path.isfile(p):
                shutil.copy(p, a)
        with open(os.path.join(a, "config.json"), "w") as fh:
            json.dump(self.cfg, fh)
        return h, a

    def env(self, h, a):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("SIGNAL_AGENT_", "SW_", "SAS_"))}
        e.update(HOME=h, SIGNAL_AGENT_HOME=a, PYTHONDONTWRITEBYTECODE="1")
        return e

    def messages(self):
        return [group_msg(GROUP, STRANGER, "plain group chatter", ts=10),
                group_msg(GROUP, STRANGER, "hey bot", ts=11, mentions=(AGENT,)),
                group_msg(OTHER_GROUP, STRANGER, "elsewhere", ts=12),
                direct_msg(STRANGER, "private words", ts=13),
                direct_msg(OWNER, "owner dm", ts=14),
                reaction_msg(OWNER, "\U0001f44d", 10, ts=15, gid=GROUP),
                {"source": OWNER, "sourceUuid": OWNER, "sourceName": "Someone", "timestamp": 16,
                 "editMessage": {"targetSentTimestamp": 10, "dataMessage": {"timestamp": 16, "message": "edited",
                                 "groupInfo": {"groupId": GROUP}}}},
                {"source": STRANGER, "sourceUuid": STRANGER, "sourceName": "Someone", "timestamp": 17,
                 "dataMessage": {"timestamp": 17, "message": None, "groupInfo": {"groupId": GROUP},
                                 "attachments": [{"id": "att1", "contentType": "image/png", "size": 3,
                                                  "filename": "p.png"}]}}]

    def setup_pair(self):
        ms = main_scripts(os.path.join(self.base, "main-src"))
        if ms is None:
            self.skipTest("no `main` ref to compare against")
        out = []
        for name, scripts in (("main", ms), ("head", SCRIPTS)):
            h, a = self.home(name, scripts)
            with open(os.path.join(a, "messages.jsonl"), "wb") as fh:
                for m in self.messages():
                    fh.write(env_line(m))
            store = os.path.join(h, ".local", "share", "signal-cli", "attachments")
            os.makedirs(store)
            with open(os.path.join(store, "att1"), "wb") as fh:
                fh.write(b"png")
            out.append((h, a))
        return out

    def run_in(self, ha, argv, stdin=None):
        h, a = ha
        r = subprocess.run(argv, cwd=a, env=self.env(h, a), input=stdin, capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout.replace(h, "<h>"), r.stderr.replace(h, "<h>")

    def test_watch_filter_same_output(self):
        m, h = self.setup_pair()
        with open(os.path.join(m[1], "messages.jsonl")) as fh:
            lines = fh.read()
        self.assertEqual(self.run_in(m, [sys.executable, "watch-filter.py"], lines),
                         self.run_in(h, [sys.executable, "watch-filter.py"], lines))

    def test_reports_ingest_same_rows(self):
        m, h = self.setup_pair()
        outs = []
        for ha in (m, h):
            rc, out, _ = self.run_in(ha, [sys.executable, "reports.py", "ingest"])
            with open(os.path.join(ha[1], "reports.jsonl")) as fh:    # in the home, as on main
                rows = [json.loads(l) for l in fh]
            for r in rows:
                r.pop("added", None)
            outs.append((rc, [r for r in rows], out.split("\n", 1)[0]))
        self.assertEqual(outs[0], outs[1])
        self.assertEqual(len(outs[0][1]), 6)     # every message with text or a file, in every chat, as on main
        self.assertFalse(os.path.exists(h[1] + "-data"))

    def test_attachments_same_listing_and_inbox(self):
        m, h = self.setup_pair()
        a1, a2 = (self.run_in(ha, [sys.executable, "attachments.py"]) for ha in (m, h))
        self.assertEqual(a1[0], a2[0])
        self.assertEqual(a1[1].split("·")[1:], a2[1].split("·")[1:])
        self.assertEqual(sorted(os.listdir(os.path.join(m[1], "inbox"))).__len__(),
                         len(os.listdir(os.path.join(h[1], "inbox"))))

    def test_guard_same_decisions_and_audit_record(self):
        m, h = self.setup_pair()
        code = (f"import sys,json; sys.path.insert(0,'.'); import guard; G={GROUP!r};"
                f"print(sorted(getattr(guard,'HARD',['paused','wrong destination','empty'])));"
                f"print(guard.check('hello there', G)); print(guard.check({SECRET!r}+'x', G, force=True, reason='r'));"
                f"print(guard.check('mail a@b.example', G, force=True, reason='r'));"
                f"print(guard.check('hello there', 'not-a-group'))")
        r1, r2 = (self.run_in(ha, [sys.executable, "-c", code]) for ha in (m, h))
        self.assertEqual(r1, r2)
        l1, l2 = [], []
        for ha, dst in ((m, l1), (h, l2)):
            with open(os.path.join(ha[1], "outbound.log")) as fh:
                dst.extend(json.loads(l) for l in fh)
        for l in l1 + l2:
            l.pop("at")
        self.assertEqual(l1, l2)

    def test_send_refuses_hardened_only_options(self):
        _, h = self.setup_pair()
        rc, out, err = self.run_in(h, [sys.executable, "send.py", "x", "--owner-ts", "5"])
        self.assertEqual(rc, 2)
        self.assertIn("session hardening", err)

    def test_agentcfg_paths_match_main(self):
        m, h = self.setup_pair()
        code = ("import sys; sys.path.insert(0,'.'); import agentcfg as a;"
                "print([getattr(a,n) for n in ('HOME','SOCKET','MESSAGES','GROUPS','ADMINS','STALE_HOURS')])")
        r1, r2 = (self.run_in(ha, [sys.executable, "-c", code]) for ha in (m, h))
        self.assertEqual(r1, r2)
        rc, out, _ = self.run_in(h, [sys.executable, "-c",
            "import sys; sys.path.insert(0,'.'); import agentcfg as a;"
            "print(a.DATA==a.HOME, a.AUDIT==a.HOME+'/outbound.log', a.REPORTS_LOG==a.HOME+'/reports.jsonl', a.DIRECT, a.HARDENED)"])
        self.assertEqual(out.strip(), "True True True {} False")

    def test_resume_and_watch_scripts_keep_main_code_paths(self):
        """resume.sh's inline unanswered check of main is kept verbatim for plain mode, and the worker lines in
        resume.sh and second-watch.sh run only with a worker level above off."""
        r = subprocess.run(["git", "-C", REPO, "show", "main:scripts/resume.sh"], capture_output=True, text=True)
        if r.returncode != 0:
            self.skipTest("no `main` ref")
        a = r.stdout.index("python3 - <<'PY'\nimport json, io, datetime")
        block = r.stdout[a:r.stdout.index("PY\n", a + 20) + 3]
        with open(os.path.join(SCRIPTS, "resume.sh")) as fh:
            self.assertIn(block, fh.read())
        for f in ("resume.sh", "second-watch.sh"):
            with open(os.path.join(SCRIPTS, f)) as fh:
                src = fh.read()
            self.assertIn("worker_on", src)
            self.assertNotIn("task.py notify\n", src.replace("if worker_on; then python3 -u task.py notify 2>/dev/null & fi", ""))

    def test_plain_launch_renders_git_writable(self):
        """The launched session's read-only git is part of the hardening: a plain config renders 0."""
        sys.path.insert(0, SCRIPTS)
        import workercfg
        self.assertFalse(workercfg.hardened(self.cfg))
        self.assertTrue(workercfg.hardened(dict(self.cfg, session_hardening=True)))


if __name__ == "__main__":
    unittest.main()
