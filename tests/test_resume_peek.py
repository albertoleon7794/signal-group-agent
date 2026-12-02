"""`resume.sh --peek`: the same screen as a normal run, with nothing written. A live agent
owns ingest; a look from outside must not file the messages it has not seen yet."""
import hashlib, json, os, shutil, subprocess, sys, time, unittest

from common import AGENT, OWNER, GROUP, AgentHome, FakeRPCDaemon, direct_msg, group_msg


def snapshot(root):
    """path -> sha256 (files) or 'dir', for every entry under root; None if root is absent."""
    if not os.path.exists(root):
        return None
    out = {}
    for d, dirs, files in os.walk(root):
        for n in dirs:
            out[os.path.relpath(os.path.join(d, n), root)] = "dir"
        for n in files:
            p = os.path.join(d, n)
            if os.path.islink(p) or not os.path.isfile(p):
                out[os.path.relpath(p, root)] = "special"
                continue
            with open(p, "rb") as fh:
                out[os.path.relpath(p, root)] = hashlib.sha256(fh.read()).hexdigest()
    return out


class ResumePeek(AgentHome):
    def setUp(self):
        super().setUp()
        # An explicit SIGNAL_AGENT_DATA, away from the default sibling, so the override is honoured.
        self.sdata = os.path.join(os.path.dirname(self.dir), "explicit-data")
        os.makedirs(self.sdata, mode=0o700)
        self.env["SIGNAL_AGENT_DATA"] = self.sdata
        os.environ["SIGNAL_AGENT_DATA"] = self.sdata
        self.bindir = self.fake_bin()
        d = FakeRPCDaemon(self.path("socket"), {"version": {"version": "0.14.10"}})
        self.addCleanup(d.close)

    def fake_bin(self):
        """systemctl and pgrep stand-ins, so resume.sh never queries the real service."""
        d = os.path.join(self.home, "bin")
        os.makedirs(d)
        for name, body in (("systemctl", "echo inactive; exit 3"), ("pgrep", "exit 1"), ("launchctl", "exit 0")):
            p = os.path.join(d, name)
            with open(p, "w") as fh:
                fh.write("#!/bin/sh\n" + body + "\n")
            os.chmod(p, 0o755)
        return d

    def resume(self, *args, code=0):
        env = dict(self.env, PATH=self.bindir + os.pathsep + self.env["PATH"])
        env.pop("PYTHONDONTWRITEBYTECODE", None)       # prove --peek sets it itself
        r = subprocess.run(["bash", self.path("resume.sh"), *args], env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, code, r.stderr)
        return r.stdout

    def sdpath(self, name):
        return os.path.join(self.sdata, name)

    def rows(self):
        p = self.sdpath("reports.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(l) for l in fh if l.strip()]

    def seed(self):
        """A data dir as a live agent leaves it: one filed row, its render, a send, and a new
        @mention plus a direct message nobody has ingested yet."""
        now = int(time.time() * 1000)
        self.write_messages(group_msg(GROUP, text="old ask", ts=now - 7_200_000, mentions=[AGENT]))
        r = subprocess.run([sys.executable, "-B", self.path("reports.py"), "ingest"], env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.sdpath("outbound.log"), "a") as fh:
            fh.write(json.dumps({"status": "SENT", "to": "direct:owner", "recipient": OWNER,
                                 "note": "", "text": "x", "ts": now - 3_600_000}) + "\n")
        self.write_messages(group_msg(GROUP, text="new ask, unseen", ts=now - 60_000, mentions=[AGENT]),
                            direct_msg(OWNER, text="owner says hi", ts=now - 30_000))
        self.assertEqual(len(self.rows()), 1)
        # A render stamps the time to the second, so a re-render within the same second can
        # be byte-identical; mark the file so that any rewrite at all shows.
        with open(self.sdpath("REPORTS.md"), "a") as fh:
            fh.write("<!-- seeded -->\n")

    def test_peek_writes_nothing_and_says_so(self):
        self.seed()
        before_data, before_home = snapshot(self.sdata), snapshot(self.dir)
        before_sibling = snapshot(self.data)
        out = self.resume("--peek")
        self.assertEqual(snapshot(self.sdata), before_data)            # byte-identical, nothing added
        self.assertEqual(snapshot(self.dir), before_home)              # no __pycache__ in the home either
        self.assertEqual(snapshot(self.data), before_sibling)
        self.assertEqual(len(self.rows()), 1)
        # The same information as a normal run...
        self.assertIn("socket: 0.14.10 - serving", out)
        self.assertIn("!! WAITING group:main", out)
        self.assertIn("!! WAITING direct:owner", out)
        self.assertIn("would ingest 2 new", out)
        self.assertIn("new ask, unseen", out)
        self.assertIn("owner says hi", out)
        self.assertIn("UNTRIAGED", out)
        self.assertIn("old ask", out)
        # ...and plainly marked as a peek that filed nothing.
        self.assertIn("PEEK (read-only)", out)
        self.assertIn("NOT ingested", out)
        self.assertIn("nothing was ingested", out)
        self.assertNotIn("READ THESE BEFORE ACTING", out)

    def test_peek_does_not_create_a_missing_data_dir(self):
        shutil.rmtree(self.sdata)
        shutil.rmtree(self.data)
        self.write_messages(group_msg(GROUP, text="ask", ts=int(time.time() * 1000), mentions=[AGENT]))
        out = self.resume("--peek")
        self.assertFalse(os.path.exists(self.sdata))
        self.assertFalse(os.path.exists(self.data))
        self.assertIn("would ingest 1 new", out)

    def test_normal_run_still_ingests(self):
        self.seed()
        before = os.path.getsize(self.sdpath("REPORTS.md"))
        out = self.resume()
        self.assertIn("ingested 2 new", out)
        self.assertNotIn("PEEK", out)
        rows = self.rows()
        self.assertEqual([r["text"] for r in rows], ["old ask", "new ask, unseen", "owner says hi"])
        with open(self.sdpath("REPORTS.md")) as fh:
            self.assertIn("new ask, unseen", fh.read())
        self.assertNotEqual(os.path.getsize(self.sdpath("REPORTS.md")), before)
        # A peek after the ingest has nothing new to show.
        self.assertIn("would ingest 0 new", self.resume("--peek"))

    def test_bad_argument_and_help(self):
        self.assertIn("--peek", self.resume("--help"))
        self.assertFalse(os.path.exists(self.sdpath("reports.jsonl")))
        r = subprocess.run(["bash", self.path("resume.sh"), "--peak"], env=self.env, capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("unknown argument", r.stderr)


class ReportsReadOnly(AgentHome):
    def rep(self, *args, env=None):
        return subprocess.run([sys.executable, "-B", self.path("reports.py"), *args], env=env or self.env,
                              capture_output=True, text=True, timeout=30)

    def test_dry_run_and_readonly(self):
        self.write_messages(direct_msg(OWNER, text="first", ts=1))
        r = self.rep("ingest")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.write_messages(direct_msg(OWNER, text="second", ts=2))
        with open(self.dpath("REPORTS.md"), "a") as fh:     # so any re-render shows (see seed())
            fh.write("<!-- seeded -->\n")
        before = snapshot(self.data)
        r = self.rep("ingest", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would ingest 1 new", r.stdout)
        self.assertIn("second", r.stdout)
        self.assertEqual(snapshot(self.data), before)
        ro = dict(self.env, SIGNAL_AGENT_READONLY="1")
        for args in (("ingest",), ("stale",), ("list", "--all"), ("pending",)):
            r = self.rep(*args, env=ro)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(snapshot(self.data), before, args)
        r = self.rep("claim", "IN-01", "--owner", "me", env=ro)      # a mutation is refused, not dropped
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REFUSED", r.stderr)
        self.assertEqual(snapshot(self.data), before)


if __name__ == "__main__":
    unittest.main()
