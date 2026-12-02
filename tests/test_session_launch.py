"""The session settings template and launch.sh (render and dry run only; never starts claude)."""
import json, os, shlex, shutil, stat, subprocess, tempfile, unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SESSION = os.path.join(REPO, "session")
LAUNCH = os.path.join(SESSION, "launch.sh")


def covers(root, path):
    return path == root or path.startswith(root.rstrip("/") + "/")


class Launch(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="sas-home-"))
        self.addCleanup(self._cleanup)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("SAS_", "SIGNAL_AGENT_"))}
        self.env["HOME"] = self.home
        self.env["SIGNAL_AGENT_READ_USER"] = ""  # no read ACLs from the harness scripts (tests/test_read_access.py covers them)
        self.agent = f"{self.home}/.signal-agent"
        self.data = f"{self.home}/.signal-agent-data"
        self.claude_dir = f"{self.home}/.claude-signal-agent"
        self.env["SIGNAL_AGENT_DATA"] = self.data   # the hardened layout; the plain default has its own test
        # Never the real shared tree: a throwaway scratch and CLAUDE.md inside the temp HOME.
        self.scratch = f"{self.home}/srv-dev/scratch"
        self.bot_dir = f"{self.scratch}/agent_notes"
        self.dev_claude_md = f"{self.home}/srv-dev/CLAUDE.md"
        os.makedirs(self.scratch)
        with open(self.dev_claude_md, "w") as fh:
            fh.write("# shared\n")
        self.work_dir = f"{self.home}/work"
        self.env.update(SAS_SCRATCH=self.scratch, SAS_DEV_CLAUDE_MD=self.dev_claude_md, SAS_BOT_DIR=self.bot_dir,
                        SAS_WORK_DIR=self.work_dir,
                        SAS_SRV_CONFIG=f"{self.home}/no-srv/config/signal-agent")      # never a real shared config tree

    def _cleanup(self):
        for d, dirs, files in os.walk(self.home):
            os.chmod(d, 0o755)
        shutil.rmtree(self.home, True)

    def run_launch(self, *args, ok=True):
        r = subprocess.run(["bash", LAUNCH, *args], capture_output=True, text=True, env=self.env, timeout=60)
        if ok:
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout
        self.assertNotEqual(r.returncode, 0, r.stdout)
        return r.stderr

    def rendered(self):
        with open(os.path.join(self.home, ".config", "signal-agent-session", "settings.json")) as fh:
            return json.load(fh)

    def user_settings(self):
        with open(os.path.join(self.claude_dir, "settings.json")) as fh:
            return json.load(fh)

    def test_scripts_parse(self):
        for f in ("launch.sh", "probe.sh"):
            subprocess.run(["bash", "-n", os.path.join(SESSION, f)], check=True)

    def test_dry_run_prints_flags_and_writes_nothing(self):
        out = self.run_launch("--dry-run")
        conf = os.path.join(self.home, ".config", "signal-agent-session")
        for flag in (f"--settings {conf}/settings.json", "--strict-mcp-config", f"--mcp-config {conf}/mcp.json",
                     f"--add-dir {self.home}/.signal-agent --add-dir {self.data} ", "--permission-mode dontAsk", "--setting-sources user",
                     f"cd {self.work_dir}", f"env CLAUDE_CONFIG_DIR={self.claude_dir} claude "):
            self.assertIn(flag, out)
        self.assertNotIn(" -p", out)
        self.assertFalse(os.path.exists(conf))
        self.assertFalse(os.path.exists(self.claude_dir))
        self.assertFalse(os.path.exists(self.data))
        self.env["SIGNAL_AGENT_CLAUDE_DIR"] = os.path.join(self.home, "elsewhere")
        self.assertIn(f"CLAUDE_CONFIG_DIR={self.home}/elsewhere ", self.run_launch("--dry-run"))

    def test_render(self):
        os.makedirs(self.agent, mode=0o700)
        self.run_launch("--render-only")
        conf = os.path.join(self.home, ".config", "signal-agent-session")
        self.assertEqual(stat.S_IMODE(os.stat(conf).st_mode), 0o555)
        for f in ("settings.json", "mcp.json"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(conf, f)).st_mode), 0o444)
        with open(os.path.join(conf, "mcp.json")) as fh:
            self.assertEqual(json.load(fh), {"mcpServers": {}})
        with open(os.path.join(conf, "settings.json")) as fh:
            raw = fh.read()
        s = json.loads(raw)
        self.assertNotIn("@", raw.replace("@example", ""))             # every placeholder rendered
        agent = self.agent
        p = s["permissions"]
        self.assertEqual(p["defaultMode"], "dontAsk")
        self.assertTrue(p["blockReadsOutsideWorkingDirectories"])
        self.assertTrue(p["blockWritesOutsideWorkingDirectories"])
        self.assertIn(f"Read(/{agent}/out-of-scope.jsonl)", p["deny"])
        self.assertIn(f"Edit(/{agent}/**)", p["deny"])              # keeps the home read-only
        data = self.data
        for rule in p["deny"]:                                       # ... and no deny covers the data dir
            if rule.startswith("Edit(") or rule.startswith("Read("):
                path = rule[5:-1].lstrip("/").removesuffix("/**")
                self.assertFalse(covers("/" + path, data), rule)
        self.assertEqual(p["additionalDirectories"], [agent, data, self.bot_dir])
        self.assertIn(f"Read(/{data}/**)", p["allow"])
        self.assertEqual(s["env"]["SIGNAL_AGENT_DATA"], data)
        self.assertIn(f"Read(/{self.work_dir}/**)", p["allow"])
        sb = s["sandbox"]
        self.assertTrue(sb["enabled"] and sb["failIfUnavailable"])
        self.assertFalse(sb["allowUnsandboxedCommands"])
        self.assertEqual(sb["excludedCommands"], [])
        fs = sb["filesystem"]
        self.assertEqual(fs["denyRead"][0], "~/")
        self.assertIn(f"{agent}/out-of-scope.jsonl", fs["denyRead"])
        oos = os.path.join(agent, "out-of-scope.jsonl")                  # pre-created so the deny holds
        self.assertEqual(os.path.getsize(oos), 0)
        self.assertEqual(stat.S_IMODE(os.stat(oos).st_mode), 0o640)
        self.assertIn(agent, fs["allowRead"])
        self.assertIn(data, fs["allowRead"])                             # ~/ is denyRead
        self.assertEqual(fs["allowWrite"], [self.work_dir, data, self.bot_dir])   # directories only
        for d in fs["denyWrite"]:
            self.assertFalse(covers(d, data), d)
        for d in fs["denyRead"]:                                     # ~/ is re-opened by allowRead
            self.assertFalse(d != "~/" and covers(d, data), d)
        self.assertFalse(os.path.exists(os.path.join(agent, "data")))
        for d in ("", "inbox", "approval-requests"):
            self.assertTrue(os.path.isdir(os.path.join(data, d)), d)
        for d in ("", "approval-requests"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(data, d)).st_mode), 0o750, d)
        for f in ("reports.jsonl", "REPORTS.md", "outbound.log"):
            self.assertEqual(os.path.getsize(os.path.join(data, f)), 0, f)
        with open(os.path.join(data, ".recent-sends.json")) as fh:
            self.assertEqual(json.load(fh), {})
        for k in ("denyRead", "denyWrite"):                              # absent system paths are dropped
            for d in fs[k]:
                if d.startswith("/"):
                    self.assertTrue(os.path.lexists(d), d)
        self.assertIn(self.claude_dir, fs["denyRead"])
        self.assertIn(self.claude_dir, fs["denyWrite"])
        self.assertIn(f"Read(/{self.claude_dir}/**)", p["deny"])
        self.assertIn(f"Edit(/{self.claude_dir}/**)", p["deny"])
        self.assertEqual(sb["network"]["allowedDomains"], [])
        self.assertTrue(sb["network"]["strictAllowlist"])
        self.assertTrue(sb["network"]["allowAllUnixSockets"])
        self.assertIn(f"{agent}/socket", sb["network"]["allowUnixSockets"])
        self.assertTrue(s["disableClaudeAiConnectors"])
        hook = s["hooks"]["PreToolUse"][0]
        for t in ("Bash", "Monitor", "Write", "Edit", "NotebookEdit"):
            self.assertIn(t, hook["matcher"])
        self.assertIn(os.path.join(SESSION, "hooks", "protect-unpushed.py"), hook["hooks"][0]["command"])
        # the session's user scope: the keys honoured only there
        self.assertEqual(stat.S_IMODE(os.stat(self.claude_dir).st_mode), 0o700)
        self.assertEqual(self.user_settings(),
                         {"sandbox": {"network": {"strictAllowlist": True}, "filesystem": {"disabled": False}}})
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.claude_dir, "settings.json")).st_mode), 0o600)
        # re-rendering over the read-only files works, and keeps what the daemon wrote
        with open(oos, "a") as fh:
            fh.write("{}\n")
        with open(os.path.join(data, "outbound.log"), "a") as fh:
            fh.write("x\n")
        self.run_launch("--render-only")
        with open(oos) as fh:
            self.assertEqual(fh.read(), "{}\n")
        with open(os.path.join(data, "outbound.log")) as fh:
            self.assertEqual(fh.read(), "x\n")                       # existing data is never truncated

    def test_send_ledger_and_private_socket_are_out_of_reach(self):
        """sent.jsonl (rpc-proxy.py's sealed ledger) must not be writable, and signal-cli's private
        socket dir must be hidden, so every send goes through the recording proxy."""
        os.makedirs(self.agent, mode=0o700)
        self.run_launch("--render-only")
        s = self.rendered()
        fs, p, net = s["sandbox"]["filesystem"], s["permissions"], s["sandbox"]["network"]
        ledger, rpc = f"{self.agent}/sent.jsonl", f"{self.agent}/rpc"
        self.assertIn(ledger, fs["denyWrite"])
        self.assertFalse(any(covers(d, ledger) for d in fs["allowWrite"]))
        self.assertIn(f"Edit(/{self.agent}/**)", p["deny"])
        for r in p["allow"]:
            if r.startswith(("Edit(", "Write(")):
                self.assertFalse(covers("/" + r[r.index("(") + 1:-1].lstrip("/").removesuffix("/**"), ledger), r)
        self.assertIn(rpc, fs["denyRead"])
        self.assertIn(f"Read(/{rpc}/**)", p["deny"])
        self.assertFalse(any(covers(rpc, a) for a in fs["allowRead"]), fs["allowRead"])   # nothing re-opens it
        self.assertEqual(net["allowUnixSockets"], [f"{self.agent}/socket"])     # the proxy, not signal-cli
        # Pre-created so the denies hold on a fresh install (bwrap needs the paths to exist).
        self.assertTrue(os.path.isdir(rpc))
        self.assertEqual(stat.S_IMODE(os.stat(rpc).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(ledger).st_mode), 0o640)

    def test_shared_claude_md_is_copied_into_the_home(self):
        """The Read tool refuses a shared conventions file (outside the working dirs), so launch copies it
        into the agent home (read-only to the agent) every time, so edits reach the next session."""
        os.makedirs(self.agent)
        src = os.path.join(os.path.dirname(self.agent), "dev-CLAUDE.md")
        with open(src, "w") as fh:
            fh.write("v1\n")
        self.env["SAS_DEV_CLAUDE_MD"] = src
        self.run_launch("--render-only")
        copy = os.path.join(self.agent, "shared-CLAUDE.md")
        with open(copy) as fh:
            self.assertEqual(fh.read(), "v1\n")
        self.assertEqual(stat.S_IMODE(os.stat(copy).st_mode), 0o644)
        with open(src, "w") as fh:
            fh.write("v2\n")
        self.run_launch("--render-only")
        with open(copy) as fh:
            self.assertEqual(fh.read(), "v2\n")
        self.assertIn(f"Edit(/{self.agent}/**)", self.rendered()["permissions"]["deny"])   # agent can't edit it

    def test_notes_file_tmp_dir_and_kickoff(self):
        """NOTES.md (the agent's lessons file) and tmp/ (its free scratch folder for the guard) are
        made in the data dir; the kickoff tells the session to read NOTES.md; over the cap, to condense it."""
        os.makedirs(self.agent)
        self.run_launch("--render-only")
        notes = os.path.join(self.data, "NOTES.md")
        with open(notes) as fh:
            self.assertIn("Lessons learned", fh.read())
        self.assertEqual(stat.S_IMODE(os.stat(notes).st_mode), 0o640)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.data, "tmp")).st_mode), 0o750)
        hook = [h["command"] for m in self.rendered()["hooks"]["PreToolUse"] for h in m["hooks"]
                if "protect-unpushed" in h["command"]][0]
        self.assertIn(f"SAS_SCRATCH_ROOTS={self.data}/tmp ", hook)
        with open(notes, "a") as fh:
            fh.write("- a lesson\n")
        self.run_launch("--render-only")                                    # never overwritten
        with open(notes) as fh:
            self.assertIn("- a lesson", fh.read())
        out = self.run_launch("--dry-run")
        self.assertIn("NOTES.md", out)
        self.assertNotIn("condense", out)
        self.env["SAS_NOTES_MAX"] = "50"
        r = subprocess.run(["bash", LAUNCH, "--dry-run"], capture_output=True, text=True, env=self.env, timeout=60)
        self.assertIn("over the 50-byte cap", r.stderr)
        self.assertIn("condense", r.stdout)

    def test_old_layout_warns(self):
        os.makedirs(os.path.join(self.agent, "data"))
        err = subprocess.run(["bash", LAUNCH, "--render-only"], capture_output=True, text=True, env=self.env,
                             timeout=60).stderr
        self.assertIn(f"{self.agent}/data is outside", err)
        self.assertIn("install.sh --migrate-data", err)

    def test_data_inside_home_refused(self):
        os.makedirs(self.agent)
        self.env["SIGNAL_AGENT_DATA"] = f"{self.agent}/data"
        self.assertIn("must not be inside", self.run_launch("--render-only", ok=False))

    def test_git_readonly_follows_the_session_hardening(self):
        """Read-only git in the session is part of the hardening: a plain config renders SAS_GIT_READONLY=0."""
        os.makedirs(self.agent, mode=0o700)
        cfg = {"account": "+14155550123", "agent_uuid": "a", "groups": {"g": "G"}, "admins": {"0b0b0b0b-1111-4111-8111-000000000002": "o"}}
        got = {}
        for name, extra in (("plain", {}), ("hardened", {"session_hardening": True, "direct": {"owner": "0b0b0b0b-1111-4111-8111-000000000002"}})):
            with open(os.path.join(self.agent, "config.json"), "w") as fh:
                json.dump(dict(cfg, **extra), fh)
            self.run_launch("--render-only")
            cmd = self.rendered()["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
            got[name] = "SAS_GIT_READONLY=1 " in cmd, "SAS_GIT_READONLY=0 " in cmd
        self.assertEqual(got, {"plain": (False, True), "hardened": (True, False)})

    def test_plain_config_keeps_the_data_in_the_home(self):
        """Worker off and session_hardening unset: the data dir is the home itself (as the daemon uses it), not
        the sibling <home>-data; the hardening or SIGNAL_AGENT_DATA moves it."""
        os.makedirs(self.agent, mode=0o700)
        cfg = {"account": "+14155550123", "agent_uuid": "a", "groups": {"g": "G"}, "admins": {"0b0b0b0b-1111-4111-8111-000000000002": "o"}}
        del self.env["SIGNAL_AGENT_DATA"]
        got = {}
        for name, extra in (("plain", {}), ("hardened", {"session_hardening": True, "direct": {"owner": "0b0b0b0b-1111-4111-8111-000000000002"}})):
            with open(os.path.join(self.agent, "config.json"), "w") as fh:
                json.dump(dict(cfg, **extra), fh)
            self.run_launch("--render-only")
            got[name] = self.rendered()["env"]["SIGNAL_AGENT_DATA"]
            if name == "plain":
                self.assertFalse(os.path.exists(self.agent + "-data"))
        self.assertEqual(got, {"plain": self.agent, "hardened": self.agent + "-data"})
        shutil.rmtree(self.agent + "-data")
        # the home stays writable to the session in a plain config, but its code and config are named read-only
        with open(os.path.join(self.agent, "config.json"), "w") as fh:
            json.dump(cfg, fh)
        self.run_launch("--render-only")
        deny = self.rendered()["permissions"]["deny"]
        self.assertNotIn(f"Edit(/{self.agent}/**)", deny)
        self.assertIn(f"Edit(/{self.agent}/config.json)", deny)
        self.assertIn(f"Edit(/{self.agent}/scripts/**)", deny)
        # no data-dir migration warning for files that are already where the data lives
        self.assertTrue(os.path.isdir(os.path.join(self.agent, "inbox")))
        err = subprocess.run(["bash", LAUNCH, "--render-only"], capture_output=True, text=True, env=self.env, timeout=60).stderr
        self.assertNotIn("outside", err)

    def test_rendered_settings_auto_compact_at_35_percent(self):
        self.run_launch("--render-only")
        self.assertEqual(self.rendered()["env"]["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"], "35")

    def test_rendered_settings_keep_the_shell_in_the_working_directory(self):
        # Item 15 (2026-11-29): the sandbox looks for dangerous names (.mcp.json, .claude/, .git/hooks) below
        # the shell's working directory before each command and binds each one read-only; a `cd` into the
        # worker's worktrees brought their sandbox placeholders into that scan, and a worktree removed between
        # the scan and bwrap's start failed the command. Every command starts in work_dir again.
        self.run_launch("--render-only")
        self.assertEqual(self.rendered()["env"]["CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR"], "1")

    def test_render_without_agent_home_keeps_agent_denies(self):
        self.run_launch("--render-only")
        self.assertFalse(os.path.exists(self.agent))
        self.assertIn(f"{self.agent}/out-of-scope.jsonl", self.rendered()["sandbox"]["filesystem"]["denyRead"])

    def test_unknown_absent_agent_deny_path_stops_the_launch(self):
        os.makedirs(self.agent)
        session = os.path.join(self.home, "session")
        shutil.copytree(SESSION, session)
        os.makedirs(os.path.join(self.home, "scripts"))                 # launch.sh imports workercfg from there
        shutil.copy(os.path.join(REPO, "scripts", "workercfg.py"), os.path.join(self.home, "scripts"))
        shutil.copy(os.path.join(REPO, "scripts", "branchprefix.py"), os.path.join(self.home, "scripts"))
        tpl = os.path.join(session, "settings.json.template")
        with open(tpl) as fh:
            t = json.load(fh)
        t["sandbox"]["filesystem"]["denyWrite"].append("@AGENT_HOME@/PAUSED")
        with open(tpl, "w") as fh:
            json.dump(t, fh)
        r = subprocess.run(["bash", os.path.join(session, "launch.sh"), "--render-only"], capture_output=True,
                           text=True, env=self.env, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PAUSED does not exist", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.agent, "PAUSED")))   # never muted by accident

    def test_user_settings_merge_keeps_other_keys(self):
        os.makedirs(self.claude_dir)
        mine = {"theme": "dark", "permissions": {"allow": ["Bash(ls)"]},
                "sandbox": {"enabled": True, "network": {"allowedDomains": ["example.org"], "strictAllowlist": False},
                            "filesystem": {"disabled": True, "allowRead": ["/x"]}}}
        with open(os.path.join(self.claude_dir, "settings.json"), "w") as fh:
            json.dump(mine, fh)
        self.run_launch("--render-only")
        want = json.loads(json.dumps(mine))
        want["sandbox"]["network"]["strictAllowlist"] = True
        want["sandbox"]["filesystem"]["disabled"] = False
        self.assertEqual(self.user_settings(), want)
        self.assertEqual(os.listdir(self.claude_dir), ["settings.json"])             # no tmp file left
        before = os.stat(os.path.join(self.claude_dir, "settings.json")).st_mtime_ns
        self.run_launch("--render-only")                                         # already right: untouched
        self.assertEqual(os.stat(os.path.join(self.claude_dir, "settings.json")).st_mtime_ns, before)

    def test_user_settings_invalid_json_is_not_clobbered(self):
        os.makedirs(self.claude_dir)
        with open(os.path.join(self.claude_dir, "settings.json"), "w") as fh:
            fh.write("{not json")
        self.assertIn("not valid JSON", self.run_launch("--render-only", ok=False))
        with open(os.path.join(self.claude_dir, "settings.json")) as fh:
            self.assertEqual(fh.read(), "{not json")

    def test_template_allow_write_is_directories_only(self):
        with open(os.path.join(SESSION, "settings.json.template")) as fh:
            t = json.load(fh)
        fs = t["sandbox"]["filesystem"]
        self.assertEqual(fs["allowWrite"], ["@WORK_DIR@", "@AGENT_DATA@", "@BOT_DIR@"])
        self.assertIn("@AGENT_DATA@", fs["allowRead"])
        self.assertEqual(t["permissions"]["additionalDirectories"], ["@AGENT_HOME@", "@AGENT_DATA@", "@BOT_DIR@"])
        for k in ("allowWrite", "allowRead"):                      # directories, never single files ...
            for d in fs[k]:
                self.assertNotRegex(d, r"\.[a-z]+$", d)
        self.assertEqual([d for d in fs["allowRead"] if "CLAUDE_MD" in d], ["@DEV_CLAUDE_MD@"])   # ... but this one, read-only
        self.assertNotIn("@DEV_CLAUDE_MD@", fs["allowWrite"])
        self.assertIn("Edit(/@AGENT_HOME@/**)", t["permissions"]["deny"])
        for rule in t["permissions"]["deny"]:
            self.assertNotIn("@AGENT_DATA@", rule)
        for k in ("denyRead", "denyWrite"):
            self.assertNotIn("@AGENT_DATA@", " ".join(fs[k]))

    def test_template_is_user_agnostic(self):
        for f in ("settings.json.template", "launch.sh", "probe.sh", "README.md",
                  "hooks/protect-unpushed.py", "hooks/approval.py"):
            with open(os.path.join(SESSION, f)) as fh:
                self.assertNotIn("/home/", fh.read(), f)


    def test_hook_names_work_dir_repos_safe_and_writes_no_bytecode(self):
        work_dir = os.path.join(self.home, "work_dir")
        for d in ("wallet/.git", "vti/vta/.git", "vti/vtc/.git", "plain", "a:b/.git", ".hidden/.git",
                  "deep/x/y/.git"):
            os.makedirs(os.path.join(work_dir, d))
        os.symlink(os.path.join(work_dir, "wallet"), os.path.join(work_dir, "link"))
        self.env["SAS_WORK_DIR"] = work_dir
        os.makedirs(self.agent, mode=0o700)
        self.run_launch("--render-only")
        cmd = self.rendered()["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertIn(" -I -B ", cmd)
        words = shlex.split(cmd)
        self.assertEqual(words[0], "env")
        safe = [w for w in words if w.startswith("SAS_GIT_SAFE_DIRS=")]
        self.assertEqual(len(safe), 1)
        self.assertEqual(safe[0].split("=", 1)[1].split(":"),
                         [os.path.join(work_dir, "vti", "vta"), os.path.join(work_dir, "vti", "vtc"),
                          os.path.join(work_dir, "wallet")])

if __name__ == "__main__":
    unittest.main()
