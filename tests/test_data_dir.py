"""The agent-writable data dir, a sibling of the home (<home>-data): every script writes there
and only there, nothing imports from it, and install.sh moves an older install's files into it."""
import glob, json, os, re, shutil, stat, subprocess, tempfile, time, unittest

from common import AgentHome, REPO, SCRIPTS

# The only files a script may name in the home root: written by the operator or the daemon
# (attachments/: staged by scope-filter.py, read-only to the agent).
ROOT_FILES = {"config.json", "socket", "messages.jsonl", "out-of-scope.jsonl", "PAUSED", "sent.jsonl",
              "attachments"}
AGENT_WRITTEN = ("reports.jsonl", "REPORTS.md", "outbound.log", ".recent-sends.json",
                 "join-seen.json", "join-members.json", "inbox", "approval-requests")


def script_sources():
    """scripts/* without the __pycache__ dir a test run may leave there (it is no script to read)."""
    return [f for f in glob.glob(os.path.join(SCRIPTS, "*")) if os.path.basename(f) != "__pycache__"]


class DataPaths(AgentHome):
    def test_agentcfg_paths_and_creates_data(self):
        shutil.rmtree(self.data, True)
        cfg = self.load("agentcfg")
        data = self.data
        self.assertEqual(data, os.path.join(os.path.dirname(self.dir), "agent-data"))   # a sibling
        self.assertEqual(cfg.DATA, data)
        self.assertEqual(stat.S_IMODE(os.stat(data).st_mode), 0o750)
        self.assertFalse(os.path.exists(self.path("data")))
        self.assertTrue(os.path.isdir(data))
        for name in ("AUDIT", "RECENT", "REPORTS_LOG", "REPORTS_MD", "INBOX", "JOIN_SEEN", "JOIN_MEMBERS"):
            self.assertEqual(os.path.dirname(getattr(cfg, name)), data, name)
        self.assertEqual(os.path.dirname(cfg.MESSAGES), self.dir)       # daemon-written: root
        self.assertEqual(os.path.dirname(cfg.SOCKET), self.dir)
        self.assertEqual(os.path.dirname(cfg.ATTACHMENTS), self.dir)   # daemon-staged: read-only

    def test_agentcfg_data_trailing_slash_and_override(self):
        os.environ["SIGNAL_AGENT_HOME"] = self.dir + "/"
        self.assertEqual(self.load("agentcfg").DATA, self.data)
        other = os.path.join(self.home, "elsewhere")
        os.environ["SIGNAL_AGENT_DATA"] = other
        cfg = self.load("agentcfg")
        self.assertEqual(cfg.DATA, other)
        self.assertEqual(os.path.dirname(cfg.AUDIT), other)
        self.assertTrue(os.path.isdir(other))

    def test_modules_use_data(self):
        data = self.data + os.sep
        guard = self.load("guard")
        self.assertTrue(guard.AUDIT.startswith(data) and guard.RECENT.startswith(data))
        self.assertEqual(os.path.dirname(guard.PAUSE_FILE), self.dir)   # the kill switch stays read-only
        self.assertTrue(self.load("msglookup").AUDIT.startswith(data))
        self.assertTrue(self.load("unanswered").AUDIT.startswith(data))
        jc = self.load("join_check", "join-check.py")
        self.assertTrue(jc.SEEN.startswith(data) and jc.MEMBERS.startswith(data))

    def test_no_script_names_agent_files_in_the_root(self):
        for f in sorted(script_sources()):
            with open(f, encoding="utf-8") as fh:
                src = fh.read()
            for name in re.findall(r'os\.path\.join\(HOME,\s*"([^"]+)"', src):
                self.assertIn(name, ROOT_FILES, f"{os.path.basename(f)} joins HOME with {name}")
            self.assertNotRegex(src, r'os\.path\.join\(HOME,\s*"data"', f)   # the old in-home layout
            if f.endswith(".sh"):     # shell scripts cd into the home root; data paths come from agentcfg
                for name in AGENT_WRITTEN + ("data/",):
                    self.assertNotIn(name, src, f"{os.path.basename(f)} names {name}")

    def test_nothing_imports_from_data(self):
        """The data dir is agent-writable; a script that put it on sys.path, ran a file from it or
        cd'd into it would run planted modules unsandboxed (daemon.sh, scope-filter.py) or with
        the operator's rights."""
        files = script_sources() + glob.glob(os.path.join(REPO, "session", "hooks", "*.py")) \
            + [os.path.join(REPO, "install.sh"), os.path.join(REPO, "session", "launch.sh")]
        for f in files:
            with open(f, encoding="utf-8") as fh:
                src = fh.read()
            self.assertNotRegex(src, r"sys\.path\.(insert|append)\([^)]*(DATA|data|INBOX|request_dir)", f)
            self.assertNotRegex(src, r"PYTHONPATH", f)
            self.assertNotRegex(src, r'cd "?\$[A-Z_]*(DIR|HOME)[^"\s]*"?/data', f)
            self.assertNotRegex(src, r'cd "?\$\{?(AGENT_DATA|SIGNAL_AGENT_DATA)', f)
            self.assertNotRegex(src, r'(python3?|bash|sh|exec|source|\.)\s+"?\$\{?(AGENT_DATA|SIGNAL_AGENT_DATA)', f)
            self.assertNotRegex(src, r'-data/[^"\s]*\.(py|sh)\b', f)

    def test_hook_defaults_use_data(self):
        """Without the test overrides, the hook treats the data dir as agent-writable (scripts
        there are scanned, never trusted), guards deletions in it, and reads approval requests
        from <data>/approval-requests."""
        env = {k: v for k, v in self.env.items() if not k.startswith("SAS_")}
        code = ("import importlib.util, json, sys; sys.path.insert(0, sys.argv[1]); import approval; "
                "spec = importlib.util.spec_from_file_location('pu', sys.argv[1] + '/protect-unpushed.py'); "
                "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
                "print(json.dumps([approval.request_dir(), m.WRITABLE_ROOTS, m.PROTECT_ROOTS]))")
        r = subprocess.run(["python3", "-I", "-B", "-c", code, os.path.join(REPO, "session", "hooks")], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        req, roots, protect = json.loads(r.stdout)
        data = os.path.realpath(self.data)
        self.assertEqual(req, self.dpath("approval-requests"))
        self.assertIn(data, roots)
        self.assertNotIn(os.path.realpath(self.dir), roots)
        self.assertIn(data, protect)
        self.assertIn(os.path.realpath(self.dir), protect)


class Pgrep(unittest.TestCase):
    def test_every_process_check_is_scoped_to_this_user(self):
        files = glob.glob(os.path.join(SCRIPTS, "*.sh")) + glob.glob(os.path.join(REPO, "session", "*.sh")) \
            + [os.path.join(REPO, "link-device.sh"), os.path.join(REPO, "install.sh")]
        seen = 0
        for f in files:
            with open(f, encoding="utf-8") as fh:
                for line in fh:
                    for m in re.finditer(r"\b(pgrep|pkill)\b[^|;&]*", line.split("#", 1)[0]):
                        seen += 1
                        self.assertIn('-u "$(id -u)"', m.group(0), f"{os.path.basename(f)}: {line.strip()}")
        self.assertGreaterEqual(seen, 3)


class InstallMigration(unittest.TestCase):
    def setUp(self):
        base = os.path.realpath(tempfile.mkdtemp(prefix="sga-install-"))
        self.addCleanup(shutil.rmtree, base, True)
        self.home = os.path.join(base, "home")
        self.agent = os.path.join(base, "agent")
        self.data = self.agent + "-data"
        os.makedirs(self.home)
        os.makedirs(self.agent)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("SIGNAL_AGENT_")}
        self.env.update(HOME=self.home, SIGNAL_AGENT_HOME=self.agent, SIGNAL_AGENT_READ_USER="",
                        SAS_SRV_CONFIG=os.path.join(base, "no-srv", "config", "signal-agent"))   # never a real shared config tree  # no read ACLs from the harness scripts (tests/test_read_access.py covers them)

        self.put("config.json", json.dumps({"session_hardening": True}))   # the sibling data dir is the hardened layout

    def put(self, rel, text, mtime=None, root=None):
        p = os.path.join(root or self.agent, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(text)
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return p

    def get(self, rel):
        with open(os.path.join(self.data, rel)) as fh:
            return fh.read()

    def install(self):
        r = subprocess.run(["bash", os.path.join(REPO, "install.sh")], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def snapshot(self):
        out = {}
        for top in (self.agent, self.data):
            for d, dirs, files in os.walk(top):
                for f in files:
                    p = os.path.join(d, f)
                    with open(p, "rb") as fh:
                        out[os.path.relpath(p, os.path.dirname(top))] = fh.read()
        return out

    def test_fresh_install_creates_sibling_data(self):
        self.install()
        self.assertTrue(os.path.isdir(self.data))
        self.assertEqual(os.stat(self.data).st_mode & 0o777, 0o750)
        self.assertFalse(os.path.exists(os.path.join(self.agent, "data")))

    def test_installs_only_regular_scripts(self):
        """A stray scripts/__pycache__ (or any other file) must not be copied, nor break install."""
        repo = os.path.join(os.path.dirname(self.agent), "repo")
        shutil.copytree(REPO, repo, ignore=shutil.ignore_patterns("tests", ".git", "__pycache__"))
        os.makedirs(os.path.join(repo, "scripts", "__pycache__"))
        with open(os.path.join(repo, "scripts", "__pycache__", "x.cpython-311.pyc"), "wb") as fh:
            fh.write(b"\0")
        with open(os.path.join(repo, "scripts", "notes.txt"), "w") as fh:
            fh.write("n")
        os.symlink("/etc/hostname", os.path.join(repo, "scripts", "link.py"))
        r = subprocess.run(["bash", os.path.join(repo, "install.sh")], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        want = {f for f in os.listdir(os.path.join(REPO, "scripts")) if f.endswith((".py", ".sh"))
                and os.path.isfile(os.path.join(REPO, "scripts", f))}
        want.add("probe.sh")
        got = set(os.listdir(self.agent)) - {"config.json"}
        self.assertEqual(got, want)
        for f in want:
            self.assertTrue(os.access(os.path.join(self.agent, f), os.X_OK), f)

    def test_installs_probe_with_the_repo_session_dir(self):
        """The session can't run the repo's probe (outside its working dirs), so a copy goes in the
        agent home with the real session dir filled in."""
        self.install()
        with open(os.path.join(self.agent, "probe.sh")) as fh:
            text = fh.read()
        self.assertNotIn("__INSTALLED_SESSION_DIR__", text)
        self.assertIn('SESSION_DIR="%s"' % os.path.join(REPO, "session"), text)
        self.assertTrue(os.access(os.path.join(self.agent, "probe.sh"), os.X_OK))

    def test_probe_outside_the_sandbox_leaves_no_paused_file(self):
        """Run unsandboxed, every write check succeeds; it must not leave PAUSED (which mutes the
        agent) or any other file it created."""
        self.install()
        before = set(os.listdir(self.agent))
        env = dict(self.env, PATH="/usr/bin:/bin", PYTHONDONTWRITEBYTECODE="1")  # as the session sets
        subprocess.run(["bash", os.path.join(self.agent, "probe.sh")], env=env, capture_output=True,
                       text=True, timeout=120)
        self.assertFalse(os.path.exists(os.path.join(self.agent, "PAUSED")))
        self.assertEqual(set(os.listdir(self.agent)), before)

    def test_moves_old_data_dir_and_root_files_idempotently_newer_wins(self):
        now = time.time()
        # the layout before data/: files in the home root
        self.put("reports.jsonl", "R\n")
        self.put(".recent-sends.json", "{}")
        self.put("inbox/a.png", "png")
        self.put("outbound.log", "old root\n", now - 100)
        self.put("join-seen.json", "newer root", now)
        # the previous layout: <home>/data/
        self.put("data/REPORTS.md", "# md\n")
        self.put("data/approval-requests/R1.json", "{}")
        self.put("data/outbound.log", "newer data\n", now)              # newer than the root copy: wins
        self.put("data/join-seen.json", "older data", now - 100)         # older: replaced, kept aside
        self.put("data/inbox/b.png", "b")                                 # merged with the root inbox
        self.put("data/outbound.log.pre-data.1", "kept\n")               # an earlier aside moves too
        # the sibling already holds some data
        self.put("inbox/c.png", "c", root=self.data)
        self.put("join-members.json", "sibling newer", now, root=self.data)
        self.put("data/join-members.json", "home older", now - 100)
        self.put("messages.jsonl", "daemon\n")                            # daemon file: stays put
        out = self.install()
        self.assertIn("moved reports.jsonl into agent-data/", out)
        self.assertIn("moved data/REPORTS.md into agent-data/", out)
        self.assertEqual(self.get("reports.jsonl"), "R\n")
        self.assertEqual(self.get("REPORTS.md"), "# md\n")
        self.assertEqual(self.get(".recent-sends.json"), "{}")
        self.assertEqual(self.get("inbox/a.png"), "png")
        self.assertEqual(self.get("inbox/b.png"), "b")
        self.assertEqual(self.get("inbox/c.png"), "c")
        self.assertEqual(self.get("approval-requests/R1.json"), "{}")
        self.assertEqual(self.get("outbound.log.pre-data.1"), "kept\n")
        self.assertEqual(os.stat(os.path.join(self.data, "approval-requests")).st_mode & 0o777, 0o750)
        self.assertEqual(os.stat(self.data).st_mode & 0o777, 0o750)
        self.assertEqual(self.get("outbound.log"), "newer data\n")
        aside = [p for p in glob.glob(os.path.join(self.data, "outbound.log.pre-data.*"))
                 if not p.endswith(".pre-data.1")]
        self.assertEqual(len(aside), 1)
        with open(aside[0]) as fh:
            self.assertEqual(fh.read(), "old root\n")                     # nothing is lost
        self.assertEqual(self.get("join-seen.json"), "newer root")
        older = glob.glob(os.path.join(self.data, "join-seen.json.pre-data.*"))
        self.assertEqual(len(older), 1)
        with open(older[0]) as fh:
            self.assertEqual(fh.read(), "older data")
        self.assertEqual(self.get("join-members.json"), "sibling newer")
        self.assertEqual(len(glob.glob(os.path.join(self.data, "join-members.json.pre-data.*"))), 1)
        self.assertFalse(os.path.lexists(os.path.join(self.agent, "data")))     # emptied and removed
        for name in AGENT_WRITTEN:
            self.assertFalse(os.path.lexists(os.path.join(self.agent, name)), name)
        with open(os.path.join(self.agent, "messages.jsonl")) as fh:
            self.assertEqual(fh.read(), "daemon\n")
        before = self.snapshot()
        out = self.install()
        self.assertNotIn("moved", out)
        self.assertNotIn("kept", out.replace("Kept your existing", ""))
        self.assertEqual(self.snapshot(), before)

    def test_old_data_dir_moves_whole_when_sibling_absent(self):
        self.put("data/reports.jsonl", "R\n")
        self.put("data/inbox/a.png", "png")
        self.install()
        self.assertEqual(self.get("reports.jsonl"), "R\n")
        self.assertEqual(self.get("inbox/a.png"), "png")
        self.assertFalse(os.path.lexists(os.path.join(self.agent, "data")))
        self.assertEqual(os.stat(self.data).st_mode & 0o777, 0o750)

    def test_data_override(self):
        other = os.path.join(self.home, "elsewhere")
        self.env["SIGNAL_AGENT_DATA"] = other
        self.put("data/reports.jsonl", "R\n")
        self.install()
        with open(os.path.join(other, "reports.jsonl")) as fh:
            self.assertEqual(fh.read(), "R\n")
        self.assertFalse(os.path.exists(self.data))

    def test_symlinks_are_moved_not_followed(self):
        target = os.path.join(self.home, "secret")
        with open(target, "w") as fh:
            fh.write("s")
        os.makedirs(os.path.join(self.agent, "inbox"))
        os.symlink(target, os.path.join(self.agent, "inbox", "link"))
        os.makedirs(os.path.join(self.agent, "data", "inbox"))
        os.symlink(target, os.path.join(self.agent, "data", "inbox", "link2"))
        self.install()
        self.assertTrue(os.path.islink(os.path.join(self.data, "inbox", "link")))
        self.assertTrue(os.path.islink(os.path.join(self.data, "inbox", "link2")))
        with open(target) as fh:
            self.assertEqual(fh.read(), "s")

    def test_symlinked_old_data_dir_is_left_alone(self):
        elsewhere = os.path.join(self.home, "real")
        os.makedirs(elsewhere)
        self.put("reports.jsonl", "keep", root=elsewhere)
        os.symlink(elsewhere, os.path.join(self.agent, "data"))
        out = self.install()
        self.assertIn("not a plain directory", out)
        self.assertTrue(os.path.islink(os.path.join(self.agent, "data")))
        self.assertEqual(os.listdir(elsewhere), ["reports.jsonl"])

    def test_symlinked_data_dir_refused(self):
        elsewhere = os.path.join(self.home, "real")
        os.makedirs(elsewhere)
        os.symlink(elsewhere, self.data)
        r = subprocess.run(["bash", os.path.join(REPO, "install.sh")], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("symlink", r.stderr)


class PlainInstall(unittest.TestCase):
    """Without the session hardening (the default) the install leaves the agent's files where the simple agent has
    always kept them, in the home, and creates no sibling data dir; --migrate-data moves them on request."""

    def setUp(self):
        base = os.path.realpath(tempfile.mkdtemp(prefix="sga-plain-"))
        self.addCleanup(shutil.rmtree, base, True)
        self.home = os.path.join(base, "home")
        self.agent = os.path.join(base, "agent")
        self.data = self.agent + "-data"
        os.makedirs(self.home)
        os.makedirs(self.agent)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("SIGNAL_AGENT_")}
        self.env.update(HOME=self.home, SIGNAL_AGENT_HOME=self.agent, SIGNAL_AGENT_READ_USER="",
                        SAS_SRV_CONFIG=os.path.join(base, "no-srv", "config", "x"))
        self.put("config.json", json.dumps({"account": "+14155550123", "agent_uuid": "u", "groups": {"g": "G"},
                                            "direct": {"owner": "u1"}, "admins": {}}))

    def put(self, rel, text):
        p = os.path.join(self.agent, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(text)

    def run_install(self, *args):
        r = subprocess.run(["bash", os.path.join(REPO, "install.sh"), *args], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_plain_install_keeps_files_in_the_home(self):
        self.put("reports.jsonl", "R\n")
        self.put("outbound.log", "log\n")
        out = self.run_install()
        self.assertNotIn("into agent-data", out)
        self.assertFalse(os.path.exists(self.data))
        for name, text in (("reports.jsonl", "R\n"), ("outbound.log", "log\n")):
            with open(os.path.join(self.agent, name)) as fh:
                self.assertEqual(fh.read(), text)

    def test_migrate_data_moves_on_request(self):
        self.put("reports.jsonl", "R\n")
        self.run_install()
        self.run_install("--migrate-data")
        with open(os.path.join(self.data, "reports.jsonl")) as fh:
            self.assertEqual(fh.read(), "R\n")

    def test_plain_agentcfg_data_is_the_home_and_direct_is_ignored(self):
        code = ("import sys; sys.path.insert(0, %r); import agentcfg as a; print(a.DATA == a.HOME, a.DIRECT)" % SCRIPTS)
        r = subprocess.run(["python3", "-I", "-B", "-c", code], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.stdout.strip(), "True {}", r.stderr)


if __name__ == "__main__":
    unittest.main()

