"""The owner's read-only access (session/readacl.sh): the ACL calls, the exclusions, the file modes the
harness creates, and the prompt rule for files meant for the owner. setfacl is always a fake that
records its arguments; nothing here changes a real ACL."""
import json, os, re, shutil, stat, subprocess, tempfile, unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
READACL = os.path.join(REPO, "session", "readacl.sh")
FAKE_SETFACL = """#!/bin/sh
printf '%s\\n' "$*" >> "$SETFACL_LOG"
"""
READER = "root"          # a user that exists everywhere and is never the one running the tests


def tool(name):
    for d in ("/usr/bin", "/bin"):
        if os.path.exists(os.path.join(d, name)):
            return os.path.join(d, name)
    return shutil.which(name)


class ReadAcl(unittest.TestCase):
    def setUp(self):
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="sga-readacl-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.home = os.path.join(self.base, "home")
        self.agent = os.path.join(self.home, ".signal-agent")
        self.data = self.agent + "-data"
        self.state = os.path.join(self.home, ".local", "state", "signal-worker")
        for d in (self.agent + "/rpc", self.agent + "/attachments", self.data + "/tasks/done", self.state + "/runs",
                  self.state + "/gh-empty", self.home + "/.ssh", self.home + "/.local/share/signal-cli/data",
                  self.home + "/.claude-signal-agent", self.home + "/.claude-signal-worker",
                  self.home + "/.config/signal-agent-session", self.home + "/.signal-worker-cache/gh"):
            os.makedirs(d)
        os.chmod(self.home, 0o750)
        os.chmod(self.home + "/.local", 0o700)
        os.chmod(self.home + "/.local/state", 0o755)      # "other" may traverse it already: no entry needed
        for rel, mode in (("home/.signal-agent/config.json", 0o640), ("home/.signal-agent/messages.jsonl", 0o600),
                          ("home/.signal-agent/sent.jsonl", 0o640), ("home/.signal-agent/rpc/socket", 0o600),
                          ("home/.signal-agent-data/worker.log", 0o600), ("home/.signal-agent-data/tasks/done/T1.md", 0o600),
                          ("home/.signal-agent-data/gh-token", 0o600), ("home/.signal-agent-data/deploy.pem", 0o600),
                          ("home/.local/state/signal-worker/ledger.jsonl", 0o600),
                          ("home/.local/state/signal-worker/gh-empty/hosts.yml", 0o600),
                          ("home/.claude-signal-worker/gh-token", 0o600), ("home/.ssh/id_ed25519", 0o600)):
            p = os.path.join(self.base, rel)
            with open(p, "w") as fh:
                fh.write("{}\n")
            os.chmod(p, mode)
        os.symlink("/etc/passwd", os.path.join(self.data, "passwd-link"))
        self.bin = os.path.join(self.base, "bin")
        os.makedirs(self.bin)
        self.log = os.path.join(self.base, "setfacl.log")
        with open(os.path.join(self.bin, "setfacl"), "w") as fh:
            fh.write(FAKE_SETFACL)
        os.chmod(os.path.join(self.bin, "setfacl"), 0o755)
        self.env = {"HOME": self.home, "PATH": self.bin + ":/usr/bin:/bin", "SETFACL_LOG": self.log,
                    "SIGNAL_AGENT_READ_USER": READER, "LC_ALL": "C",
                    "SAS_SRV_CONFIG": os.path.join(self.base, "no-srv", "config", "signal-agent")}
        with open(os.path.join(self.agent, "config.json"), "w") as fh:       # the worker is on: its state is covered too
            json.dump({"worker": {"level": "local"}}, fh)

    def apply(self, *args, script=None):
        cmd = script or (f'AGENT_HOME="$1"; AGENT_DATA="$2"; . "{READACL}"; apply_read_acls ' + " ".join(args))
        r = subprocess.run(["bash", "-c", cmd, "x", self.agent, self.data], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def calls(self):
        """[(perms, path)] from the fake's log: `-m <perms> -- <path>...`, one row per path."""
        if not os.path.exists(self.log):
            return []
        out = []
        with open(self.log) as fh:
            for line in fh.read().splitlines():
                parts = line.split(" ")
                self.assertEqual(parts[0], "-m", line)              # only ever modify; never -R, -b, -k or -x
                self.assertEqual(parts[2], "--", line)
                out += [(parts[1], p) for p in parts[3:]]
        return out

    def perms_for(self, path):
        return {perms for perms, p in self.calls() if p == path}

    def test_grants_read_only_on_the_three_trees(self):
        self.apply()
        u = READER
        for d in (self.agent, self.agent + "/attachments", self.data, self.data + "/tasks", self.data + "/tasks/done",
                  self.state, self.state + "/runs"):
            self.assertEqual(self.perms_for(d), {f"u:{u}:r-x,d:u:{u}:r-X"}, d)
        for f in ("config.json", "messages.jsonl", "sent.jsonl"):
            self.assertEqual(self.perms_for(os.path.join(self.agent, f)), {f"u:{u}:r-X"}, f)
        for f in (self.data + "/worker.log", self.data + "/tasks/done/T1.md", self.state + "/ledger.jsonl"):
            self.assertEqual(self.perms_for(f), {f"u:{u}:r-X"}, f)
        # Traverse only on HOME and the dirs between it and the state dir; nothing above HOME's owner chain
        # is touched beyond what the test user owns.
        for d in (self.home, self.home + "/.local"):
            self.assertEqual(self.perms_for(d), {f"u:{u}:--x"}, d)
        self.assertEqual(self.perms_for(self.home + "/.local/state"), set())
        self.assertEqual(self.perms_for(self.base), set())                   # above HOME: untouched
        # Never write: no grant anywhere carries a w.
        for perms, p in self.calls():
            self.assertNotRegex(perms, r":[r-]w|:w", (perms, p))
        self.assertIn("read access:", self.apply().stdout)

    def test_exclusions_are_never_granted_and_explicitly_denied(self):
        self.apply()
        u = READER
        denied_dirs = [self.agent + "/rpc", self.state + "/gh-empty", self.home + "/.ssh",
                       self.home + "/.local/share/signal-cli", self.home + "/.claude-signal-agent",
                       self.home + "/.claude-signal-worker", self.home + "/.config/signal-agent-session",
                       self.home + "/.signal-worker-cache"]
        for d in denied_dirs:
            self.assertEqual(self.perms_for(d), {f"u:{u}:---,d:u:{u}:---"}, d)
        for f in (self.data + "/gh-token", self.data + "/deploy.pem"):    # secret-looking names in a readable tree
            self.assertEqual(self.perms_for(f), {f"u:{u}:---"}, f)
        # Nothing inside a denied dir, and no symlink, is ever named in a call.
        for _, p in self.calls():
            for d in denied_dirs:
                self.assertFalse(p.startswith(d + "/"), p)
            self.assertFalse(os.path.islink(p), p)
        # signal-cli's keys, the Claude dirs and ~/.ssh get no read grant, and no ancestor of theirs
        # that is not also an ancestor of a readable tree gets traverse.
        for d in (self.home + "/.local/share", self.home + "/.config"):
            self.assertEqual(self.perms_for(d), set(), d)

    def test_exclusion_list_names_every_secret_location(self):
        r = self.apply(script=f'AGENT_HOME="$1"; AGENT_DATA="$2"; . "{READACL}"; readacl_denied; '
                              'printf "%s\\n" "${READACL_SECRET_NAMES[@]}"')
        out = r.stdout.splitlines()
        for p in ("/.local/share/signal-cli", "/.claude-signal-agent", "/.claude-signal-worker", "/.ssh",
                  "/.config/signal-agent-session", "/.signal-agent/rpc", "/.signal-worker-cache", "/.gnupg",
                  "/.config/gh", "/.claude", "/.claude.json"):
            self.assertIn(self.home + p, out, p)
        for n in ("*token*", "*.pem", "*.key", "id_ed25519*", "signing_key*", "*credential*"):
            self.assertIn(n, out)
        targets = self.apply(script=f'AGENT_HOME="$1"; AGENT_DATA="$2"; . "{READACL}"; readacl_targets').stdout
        self.assertEqual(targets.split(), [self.agent, self.data, self.state])

    def test_idempotent(self):
        self.apply("quiet")
        first = self.calls()
        os.remove(self.log)
        r = self.apply("quiet")
        self.assertEqual(self.calls(), first)
        self.assertEqual(r.stdout, "")

    def test_missing_user_is_skipped(self):
        self.env["SIGNAL_AGENT_READ_USER"] = "no-such-user-sga-test"
        r = self.apply()
        self.assertEqual(self.calls(), [])
        self.assertIn("no user no-such-user-sga-test", r.stdout)
        self.assertEqual(self.apply("quiet").stdout, "")

    def test_off_and_config_key(self):
        for off in ("", "none"):
            self.env["SIGNAL_AGENT_READ_USER"] = off
            self.apply()
            self.assertEqual(self.calls(), [], off)
        del self.env["SIGNAL_AGENT_READ_USER"]
        with open(os.path.join(self.agent, "config.json"), "w") as fh:
            json.dump({"read_user": "none"}, fh)
        self.apply()
        self.assertEqual(self.calls(), [])
        with open(os.path.join(self.agent, "config.json"), "w") as fh:
            json.dump({"read_user": READER}, fh)
        self.apply()
        self.assertIn(f"u:{READER}:r-x,d:u:{READER}:r-X", self.perms_for(self.data))
        out = self.apply(script=f'AGENT_HOME="$1"; . "{READACL}"; readacl_user')
        self.assertEqual(out.stdout.strip(), READER)
        os.remove(os.path.join(self.agent, "config.json"))
        out = self.apply(script=f'AGENT_HOME="$1"; . "{READACL}"; readacl_user')
        self.assertEqual(out.stdout.strip(), "")                              # off by default

    def test_no_setfacl_warns_and_continues(self):
        # A PATH with the tools the script needs but no setfacl.
        os.remove(os.path.join(self.bin, "setfacl"))
        for t in ("bash", "find", "xargs", "stat", "id", "dirname", "python3", "grep", "getfacl"):
            p = tool(t)
            if p and not os.path.exists(os.path.join(self.bin, t)):
                os.symlink(p, os.path.join(self.bin, t))
        self.env["PATH"] = self.bin
        r = subprocess.run([tool("bash"), "-c", f'AGENT_HOME="$1"; AGENT_DATA="$2"; . "{READACL}"; apply_read_acls quiet; echo after',
                            "x", self.agent, self.data], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("setfacl not found", r.stderr)
        self.assertIn("after", r.stdout)

    def test_install_read_access_and_starts_apply_it(self):
        # install.sh --read-access runs the same step.
        env = dict(self.env, SIGNAL_AGENT_HOME=self.agent)
        r = subprocess.run(["bash", os.path.join(REPO, "install.sh"), "--read-access"], env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"u:{READER}:r-x,d:u:{READER}:r-X", self.perms_for(self.data))
        # The plain install, launch.sh and start.sh call it too (start.sh and launch.sh quietly).
        with open(os.path.join(REPO, "install.sh")) as fh:
            body = fh.read()
        self.assertRegex(body, r"if hardened_on; then install_start_command; fi\n  read_access\n}")
        for rel, src in (("session/launch.sh", '. "$SESSION_DIR/readacl.sh"'),
                         ("worker/start.sh", '. "$REPO_DIR/session/readacl.sh"')):
            with open(os.path.join(REPO, rel)) as fh:
                body = fh.read()
            self.assertIn(src + "\napply_read_acls quiet\n", body, rel)
            # Applied before --render-only stops, so a render alone refreshes it.
            self.assertLess(body.index("apply_read_acls quiet"), body.index('[ "$MODE" = render ] && exit 0'), rel)


class LaunchAppliesIt(unittest.TestCase):
    """launch.sh --render-only with the fake setfacl: the step runs and is quiet."""

    def test_launch_render(self):
        base = os.path.realpath(tempfile.mkdtemp(prefix="sga-readacl-launch-"))
        self.addCleanup(lambda: (subprocess.run(["chmod", "-R", "u+w", base]), shutil.rmtree(base, True)))
        home = os.path.join(base, "home")
        agent = os.path.join(home, ".signal-agent")
        os.makedirs(agent)
        os.makedirs(os.path.join(home, "scratch"))
        b = os.path.join(base, "bin")
        os.makedirs(b)
        log = os.path.join(base, "setfacl.log")
        with open(os.path.join(b, "setfacl"), "w") as fh:
            fh.write(FAKE_SETFACL)
        os.chmod(os.path.join(b, "setfacl"), 0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SAS_", "SIGNAL_AGENT_", "SW_"))}
        env.update(HOME=home, PATH=b + ":" + os.environ["PATH"], SETFACL_LOG=log, SIGNAL_AGENT_READ_USER=READER, SIGNAL_AGENT_DATA=agent + "-data",
                   SAS_SCRATCH=os.path.join(home, "scratch"), SAS_DEV_CLAUDE_MD=os.path.join(home, "CLAUDE.md"),
                   SAS_SRV_CONFIG=os.path.join(home, "no-srv", "config", "signal-agent"))
        r = subprocess.run(["bash", os.path.join(REPO, "session", "launch.sh"), "--render-only"], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("read access", r.stdout)
        with open(log) as fh:
            text = fh.read()
        self.assertIn(f"-m u:{READER}:r-x,d:u:{READER}:r-X -- {agent + '-data'}", text)
        self.assertIn(f"-m u:{READER}:---,d:u:{READER}:--- -- {agent}/rpc", text)
        self.assertIn(f"-m u:{READER}:---,d:u:{READER}:--- -- {home}/.claude-signal-agent", text)
        # The data dir is created 0750 so the ACL's mask lets the read user in.
        self.assertEqual(stat.S_IMODE(os.stat(agent + "-data").st_mode), 0o750)


class FileModes(unittest.TestCase):
    """Work products and logs are created 0640 (dirs 0750) so the default ACL takes effect; the
    secret-bearing and private ones keep 0600/0700."""

    def source(self, rel):
        with open(os.path.join(REPO, rel)) as fh:
            return fh.read()

    def test_no_private_modes_left_in_the_readable_trees(self):
        for rel in ("scripts/task.py", "scripts/licence.py", "scripts/agentcfg.py", "scripts/scope-filter.py",
                    "scripts/rpc-proxy.py", "scripts/attstage.py", "session/hooks/approval.py", "worker/prwork.py"):
            bad = [l.strip() for l in self.source(rel).splitlines()
                   if re.search(r"O_CREAT[^\n]*0o600|mode=0o700|mkdir\(d, 0o700\)|keep\), 0o600", l)]
            # attstage's temp file is 0600 only until its fchmod to the final mode.
            self.assertEqual([l for l in bad if "os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)" not in l], [], rel)
        d = self.source("worker/dispatch.py")
        # Only gh's config dir (the worker's token is used there) and the build request dir stay 0700
        # (made at launch, and again by an adopting leader, B9.2).
        sevens = [l.strip() for l in d.splitlines() if "0o700" in l]
        self.assertEqual(sevens, ["os.makedirs(d, mode=0o700, exist_ok=True)", "os.makedirs(reqdir, mode=0o700)",
                                  "os.makedirs(build_request_dir(tid), mode=0o700, exist_ok=True)"])
        self.assertIn('d = os.path.join(STATE_DIR, "gh-empty")\n    os.makedirs(d, mode=0o700', d)
        self.assertNotRegex(d, r"0o600\)")

    def test_rpc_proxy_socket_stays_owner_only(self):
        self.assertIn("self.srv.bind(p)\n            os.chmod(p, 0o600)", self.source("scripts/rpc-proxy.py"))

    def test_shell_modes(self):
        launch = self.source("session/launch.sh")
        self.assertIn('chmod 0750 "$AGENT_DATA/approval-requests" "$AGENT_DATA/tmp"', launch)
        self.assertIn('[ "$AGENT_DATA" = "$AGENT_HOME" ] || chmod 0750 "$AGENT_DATA"', launch)
        self.assertIn('chmod 0640 "$AGENT_DATA/NOTES.md"', launch)
        self.assertIn("os.mkdir(p, 0o700)", launch)                     # rpc/ stays private
        self.assertIn('mkdir -p "$CLAUDE_DIR" && chmod 0700 "$CLAUDE_DIR"', launch)
        start = self.source("worker/start.sh")
        self.assertIn('chmod 0750 "$STATE_DIR"', start)
        self.assertIn('mkdir -p "$d" && chmod 0700 "$d"', start)       # the Claude dir, cache and builds
        install = self.source("install.sh")
        self.assertIn('chmod "$(home_mode file)" "$AGENT_HOME/config.json"', install)
        self.assertIn('chmod "$(home_mode dir)" "$AGENT_HOME"', install)
        self.assertIn('echo 700 || echo 600', install)          # owner-only unless a read user is configured
        self.assertIn('echo 750 || echo 640', install)


class PromptRule(unittest.TestCase):
    def test_files_for_the_owner_go_to_the_notes_folder(self):
        with open(os.path.join(REPO, "session", "first-prompt.md.template")) as fh:
            flat = " ".join(fh.read().split())
        self.assertIn("Files meant for the owner or other people (notes, plans, reports, findings, drafts, scripts they "
                      "might want) go in `@NOTES_DIR@`, named `YYYY-MM-DD-<topic>.<ext>`: never only in "
                      "~/.signal-agent-data", flat)
        self.assertNotIn("dev" + "share", flat)


if __name__ == "__main__":
    unittest.main()
