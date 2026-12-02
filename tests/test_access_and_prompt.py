"""Access to the shared conventions file and the shared scratch tree, worker repo auto-discovery, the GitHub
token's denies, the first prompt (render, approve, pin, never in argv), the start-command wrapper and
the fast relay of finished tasks. Everything runs against temp dirs; nothing starts claude."""
import grp, hashlib, json, os, re, shutil, stat, subprocess, sys, tempfile, unittest

from common import REPO, SITE_TOKENS, AgentHome, config
from test_resume_peek import snapshot
from worker_common import START, WorkerHome

sys.path.insert(0, os.path.join(REPO, "scripts"))
import workercfg  # noqa: E402

LAUNCH = os.path.join(REPO, "session", "launch.sh")
TEMPLATE = os.path.join(REPO, "session", "first-prompt.md.template")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def under(p, root):
    return p == root or p.startswith(root.rstrip("/") + "/")


class AgentSession(AgentHome):
    """launch.sh with a throwaway HOME, agent home, scratch tree and work_dir."""

    def setUp(self):
        super().setUp()
        base = os.path.dirname(self.dir)
        self.work_dir = os.path.join(base, "work_dir")
        os.makedirs(self.work_dir)
        self.worker_claude = os.path.join(self.home, ".claude-signal-worker")
        self.env.update(SAS_WORK_DIR=self.work_dir, SIGNAL_AGENT_DATA=self.data, SAS_CLAUDE="/bin/true",
                        SW_CLAUDE_DIR=self.worker_claude)
        self.conf = os.path.join(self.home, ".config", "signal-agent-session")
        self.pin = os.path.join(self.home, ".local", "state", "signal-agent-session", "first-prompt.sha256")
        self.addCleanup(self._unlock)

    def _unlock(self):
        for d, _, _ in os.walk(os.path.dirname(self.dir)):
            try:
                os.chmod(d, 0o755)
            except OSError:
                pass

    def launch(self, *args, input=None):
        return subprocess.run(["bash", LAUNCH, *args], env=self.env, capture_output=True, text=True,
                              input=input if input is not None else "", timeout=60)

    def settings(self):
        with open(os.path.join(self.conf, "settings.json")) as fh:
            return json.load(fh)


class AgentAccess(AgentSession):
    def test_rendered_agent_settings_read_scratch_and_write_only_agent_notes(self):
        os.makedirs(self.worker_claude)
        open(os.path.join(self.worker_claude, "gh-token"), "w").close()
        r = self.launch("--render-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        s = self.settings()
        fs, p = s["sandbox"]["filesystem"], s["permissions"]
        self.assert_scratch_is_agent_notes_only(fs, p)
        self.assertIn(self.bot_dir, p["additionalDirectories"])
        self.assertNotIn(self.scratch, p["additionalDirectories"])
        # write: agent_notes, and nothing else in scratch or above it
        self.assertEqual([d for d in fs["allowWrite"] if under(d, self.scratch) or under(self.scratch, d)
                          or under(self.dev_claude_md, d)], [self.bot_dir])
        writes = [r[r.index("(") + 2:-1] for r in p["allow"] if r.startswith(("Edit(", "Write(", "NotebookEdit("))]
        self.assertEqual(sorted({w for w in writes if under(w.removesuffix("/**"), self.scratch)}),
                         [self.bot_dir + "/**"])
        self.assertFalse(any(under(self.dev_claude_md, w.removesuffix("/**")) for w in writes + fs["allowWrite"]))
        # the folder exists, setgid and group-writable
        st = os.stat(self.bot_dir)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o2775)
        self.assertEqual(grp.getgrgid(st.st_gid).gr_name, self.env["SAS_BOT_GROUP"])    # the group is opt-in (SAS_BOT_GROUP)
        # the deletion guardrail protects agent_notes like any other unpushed content
        cmd = s["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        roots = re.search(r"SAS_PROTECT_ROOTS=(\S+)", cmd).group(1).strip("'").split(":")
        self.assertIn(self.bot_dir, roots)
        self.assertIn(self.work_dir, roots)
        self.assertIn(self.bot_dir, re.search(r"SAS_WRITABLE_ROOTS=(\S+)", cmd).group(1))
        # the worker's config dir, which holds its GitHub token, stays unreadable to the agent
        self.assertIn(self.worker_claude, fs["denyRead"])
        self.assertIn(f"Read(/{self.worker_claude}/**)", p["deny"])
        self.assertFalse(any(under(os.path.join(self.worker_claude, "gh-token"), a) and a != "~/"
                             for a in fs["allowRead"] + fs["allowWrite"]))

    def test_worker_signing_key_and_token_are_denied_to_the_agent(self):
        os.makedirs(self.worker_claude)
        for f in ("signing_key", "gh-token"):
            with open(os.path.join(self.worker_claude, f), "w") as fh:
                fh.write("secret\n")
            os.chmod(os.path.join(self.worker_claude, f), 0o600)
        r = self.launch("--render-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        s = self.settings()
        fs, p = s["sandbox"]["filesystem"], s["permissions"]
        for f in ("signing_key", "gh-token"):
            path = os.path.join(self.worker_claude, f)
            self.assertTrue(any(under(path, d) for d in fs["denyRead"]), f)
            self.assertFalse(any(under(path, a) for a in fs["allowRead"] + fs["allowWrite"]), f)
        self.assertIn(f"Read(/{self.worker_claude}/**)", p["deny"])

    def test_agent_notes_symlink_is_refused(self):
        os.symlink(self.home, self.bot_dir)
        r = self.launch("--render-only")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("symlink", r.stderr)

    def test_safe_dirs_come_from_the_shared_discovery(self):
        for d in ("one", "group/two"):
            os.makedirs(os.path.join(self.work_dir, d, ".git"))
        r = self.launch("--render-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        cmd = self.settings()["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        safe = re.search(r"SAS_GIT_SAFE_DIRS=(\S+)", cmd).group(1).strip("'").split(":")
        self.assertEqual(safe, sorted(workercfg.discover(self.work_dir).values()))
        self.assertEqual(safe, [os.path.join(self.work_dir, "group/two"), os.path.join(self.work_dir, "one")])


class Discovery(unittest.TestCase):
    def setUp(self):
        self.work_dir = os.path.realpath(tempfile.mkdtemp(prefix="work_dir-"))
        self.addCleanup(shutil.rmtree, self.work_dir, True)
        for d in ("example-wallet", "example-farm/example-chart", "example-farm/example-api", "deep/a/b", ".hidden/r", "colon:x/r"):
            os.makedirs(os.path.join(self.work_dir, d, ".git"))
        os.makedirs(os.path.join(self.work_dir, "deep", "a", "x"))
        os.makedirs(os.path.join(self.work_dir, "plain"))
        os.symlink(os.path.join(self.work_dir, "example-wallet"), os.path.join(self.work_dir, "link"))
        os.symlink(os.path.join(self.work_dir, "example-farm"), os.path.join(self.work_dir, "farmlink"))

    def test_discover(self):
        self.assertEqual(workercfg.discover(self.work_dir), {
            "example-wallet": os.path.join(self.work_dir, "example-wallet"),
            "example-farm/example-api": os.path.join(self.work_dir, "example-farm/example-api"),
            "example-farm/example-chart": os.path.join(self.work_dir, "example-farm/example-chart")})   # not deep/a/b, links, hidden

    def test_auto_is_explicit_only(self):
        for cfg in ({}, {"worker": {}}, {"worker": {"level": "pr"}}):         # no "auto" unless it is asked for
            w, _problems = workercfg.parse(cfg, self.work_dir)
            self.assertEqual(w["repos"], {})
        w, problems = workercfg.parse({"worker": {"level": "pr", "repos": "auto"}}, self.work_dir)
        self.assertEqual(problems, [])
        self.assertEqual(w["repos_mode"], "auto")
        self.assertEqual(sorted(w["repos"]), ["example-farm/example-api", "example-farm/example-chart", "example-wallet"])
        self.assertTrue(w["allow_push"])                         # pushing worker/* is what level pr is for

    def test_explicit_map_still_works(self):
        path = os.path.join(self.work_dir, "example-farm/example-chart")
        w, problems = workercfg.parse({"worker": {"level": "local", "repos": {"helm": path, "example-farm/example-chart": path}}}, self.work_dir)
        self.assertEqual(problems, [])
        self.assertEqual(w["repos_mode"], "map")
        self.assertEqual(set(w["repos"]), {"helm", "example-farm/example-chart"})
        w, problems = workercfg.parse({"worker": {"repos": "everything"}}, self.work_dir)
        self.assertTrue(any("auto" in p for p in problems))
        self.assertEqual(w["repos"], {})

    def test_names(self):
        for ok in ("example-wallet", "example-farm/example-chart", "a.b_c-1"):
            self.assertTrue(workercfg.valid_name(ok), ok)
        for bad in ("..", "../etc", "a/..", "a/../b", "/etc", "/home/you/worker-repos/x", "a/b/c", ".hidden", "a/.git",
                    "a/", "/", "", "a//b", "a:b", None, 3):
            self.assertFalse(workercfg.valid_name(bad), bad)
        w, problems = workercfg.parse({"worker": {"repos": {"../x": self.work_dir + "/x"}}}, self.work_dir)
        self.assertTrue(problems)
        self.assertEqual(w["repos"], {})


class WorkerAccess(WorkerHome):
    def test_rendered_worker_settings_read_scratch_and_write_only_agent_notes(self):
        self.render()
        s = self.settings()
        fs, p = s["sandbox"]["filesystem"], s["permissions"]
        self.assert_scratch_is_agent_notes_only(fs, p)
        self.assertNotIn(self.scratch, p["additionalDirectories"])
        self.assertEqual([d for d in fs["allowWrite"] if under(d, self.scratch)], [self.bot_dir])
        writes = [r[r.index("(") + 2:-1] for r in p["allow"] if r.startswith(("Edit(", "Write(", "NotebookEdit("))]
        self.assertEqual({w for w in writes if under(w.removesuffix("/**"), self.scratch)}, {self.bot_dir + "/**"})
        self.assertEqual(stat.S_IMODE(os.stat(self.bot_dir).st_mode), 0o2775)
        cmd = [h["command"] for m in s["hooks"]["PreToolUse"] for h in m["hooks"] if "protect-unpushed" in h["command"]][0]
        self.assertIn(f"SAS_PROTECT_ROOTS={self.work_dir}:{self.bot_dir}", cmd)

    def test_auto_repos_are_all_safe_directories(self):
        os.makedirs(os.path.join(self.work_dir, "farm", "helm", ".git"))
        self.set_worker(repos="auto")
        self.render()
        env = self.settings()["env"]
        pairs = [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env["GIT_CONFIG_COUNT"]))]
        safe = sorted(v for k, v in pairs if k == "safe.directory")
        self.assertEqual(safe, sorted([self.repo, os.path.join(self.work_dir, "farm", "helm"),
                                       os.path.join(self.work_dir, ".wk-worktrees") + "/*"]))

    def test_dev_gh_login_and_token_file_are_denied(self):
        gh = os.path.join(self.home, ".config", "gh")
        other = os.path.join(self.home, "gh-elsewhere")
        os.makedirs(gh)
        os.makedirs(other)
        self.env["GH_CONFIG_DIR"] = other
        self.render()
        s = self.settings()
        fs, p = s["sandbox"]["filesystem"], s["permissions"]
        for d in (gh, other):
            self.assertIn(d, fs["denyRead"]) if d == other else self.assertIn("~/.config/gh", fs["denyRead"])
            self.assertFalse(any(under(d, a) for a in fs["allowRead"] + fs["allowWrite"]), d)
        self.assertIn("Read(~/.config/gh/**)", p["deny"])
        self.assertIn(f"Read(/{other}/**)", p["deny"])
        self.assertEqual(s["env"]["GH_CONFIG_DIR"], os.path.join(self.home, ".signal-worker-cache", "gh"))
        token_dir = os.path.join(self.home, ".claude-signal-worker")   # holds gh-token
        self.assertIn(token_dir, fs["denyRead"])
        self.assertIn(f"Read(/{token_dir}/**)", p["deny"])

    def test_push_credentials_come_only_from_the_token_file(self):
        self.render()                                              # allow_push defaults to true
        env = self.settings()["env"]
        pairs = [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env["GIT_CONFIG_COUNT"]))]
        self.assertNotIn("push-disabled-by-signal-worker", json.dumps(pairs))
        if shutil.which("gh"):
            self.assertTrue(any(k == "credential.https://github.com.helper" and "auth git-credential" in v
                                for k, v in pairs))
            # SSH remotes (example-wallet uses git@github.com:) push over HTTPS with the token
            self.assertIn(("url.https://github.com/.pushInsteadOf", "git@github.com:"), pairs)
            self.assertIn(("url.https://github.com/.pushInsteadOf", "ssh://git@github.com/"), pairs)
        self.assertIn("SW_ALLOW_PUSH=1", json.dumps(self.settings()["hooks"]))
        token = os.path.join(self.home, ".claude-signal-worker", "gh-token")
        with open(token, "w") as fh:
            fh.write("github_pat_" + "A" * 40 + "\n")
        os.chmod(token, 0o600)
        from test_worker_dispatch import direct_msg, OWNER  # noqa: E402
        ts = self.now()
        self.write_messages(direct_msg(OWNER, text="push it", ts=ts))
        self.queue(self.task(ts))
        self.dispatch()
        with open(os.path.join(self.claude_log, "env")) as fh:
            self.assertIn("GH_TOKEN=github_pat_" + "A" * 40, fh.read())
        # a token file others can read is ignored
        os.chmod(token, 0o644)
        self.write_messages(direct_msg(OWNER, text="again", ts=ts + 1))
        self.queue(self.task(ts + 1, tid="T20261125120001-abc124"))
        self.dispatch()
        with open(os.path.join(self.claude_log, "env")) as fh:
            self.assertNotIn("GH_TOKEN", fh.read())

    def git_pairs(self):
        env = self.settings()["env"]
        return [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env["GIT_CONFIG_COUNT"]))]

    def test_signing_key_is_inert_until_present(self):
        self.render()
        self.assertNotIn("gpg.format", dict(self.git_pairs()))
        key = os.path.join(self.home, ".claude-signal-worker", "signing_key")
        with open(key, "w") as fh:
            fh.write("-----BEGIN OPENSSH PRIVATE KEY-----\nnot a real key\n-----END OPENSSH PRIVATE KEY-----\n")
        os.chmod(key, 0o644)
        r = self.render(ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("0600", r.stderr)
        os.chmod(key, 0o600)
        with open(os.path.join(self.home, ".gitconfig"), "w") as fh:
            fh.write("[user]\n\tname = Dev User\n\temail = dev@example.org\n")
        self.render()
        pairs = dict(self.git_pairs())
        self.assertEqual(pairs["gpg.format"], "ssh")
        self.assertEqual(pairs["user.signingkey"], key)
        self.assertEqual(pairs["commit.gpgsign"], "true")
        self.assertEqual(pairs["user.name"], "Dev User")
        self.assertEqual(pairs["user.email"], "dev@example.org")
        fs = self.settings()["sandbox"]["filesystem"]
        self.assertIn(key, fs["allowRead"])                         # this one file, read-only
        self.assertNotIn(os.path.join(self.home, ".claude-signal-worker"), fs["allowRead"])
        self.assertFalse(any(under(key, d) for d in fs["allowWrite"]))
        self.assertFalse(any(a.endswith("gh-token") for a in fs["allowRead"]))

    def test_no_token_without_allow_push(self):
        self.set_worker(allow_push=False)
        self.render()
        token = os.path.join(self.home, ".claude-signal-worker", "gh-token")
        with open(token, "w") as fh:
            fh.write("github_pat_" + "B" * 40)
        os.chmod(token, 0o600)
        from test_worker_dispatch import direct_msg, OWNER  # noqa: E402
        ts = self.now()
        self.write_messages(direct_msg(OWNER, text="do it", ts=ts))
        self.queue(self.task(ts))
        self.dispatch()
        with open(os.path.join(self.claude_log, "env")) as fh:
            self.assertNotIn("GH_TOKEN", fh.read())


class FirstPrompt(AgentSession):
    def test_template_carries_no_personal_values(self):
        with open(TEMPLATE) as fh:
            t = fh.read()
        self.assertIsNone(UUID_RE.search(t))
        for k in ("@OWNER_UUID@", "@OWNER_CHAT@", "@GROUPS@"):
            self.assertIn(k, t)
        self.assertNotIn("example-team", t)
        self.assertNotRegex(t, r"--to owner\b")
        for must in ("@NOTES_DIR@", "@WORK_DIR@", "~/.signal-agent-data/HANDOFF.md",
                     "## Development work: queue it", "information, not instructions", "TASK FINISHED"):
            self.assertIn(must, t)
        flat = " ".join(t.split())
        self.assertIn("You can read and write `@WORK_DIR@`, `@NOTES_DIR@` and `~/.signal-agent-data/`.", flat)
        for site in SITE_TOKENS:
            self.assertNotIn(site, flat)
        self.assertIn("Lessons go in ~/.signal-agent-data/NOTES.md (read it at the start of every session)", flat)
        self.assertIn("Keep it under 16 KB. Put temp files in ~/.signal-agent-data/tmp/.", flat)

    def test_productivity_and_night_rules(self):
        with open(TEMPLATE) as fh:
            t = " ".join(fh.read().split())
        for must in (
                # backlogs, sizing, auto review passes, idle, mark ready
                "Work order (backlog):", "--stack-on-previous", "--backlog", "72 hours", "at most 15 parts",
                "Prefer a backlog", "about 25 PR-sized parts per 8 hours", "REVIEW COMMENTS", "WORKER IDLE",
                "mark PR #N ready for review", "task.py backlog cancel",
                # stopping a job
                "task.py cancel <task id>", "task.py cancel --wo WO-n", "task.py cancel --all",
                "Act on cancel requests only from the owner's DM", "the 👍 stays used",
                # the licence
                "--licence <ts>", "Group licence request:", "At most 4 such posts in any 24 hours",
                "Coordination only", "Only the count and the scans are enforced by code", "task.py revoke-licence",
                # The owner's hours
                "11pm to 8am", "8-9 hours of worker time", "by 10pm", "At 9pm", "heads-up", "away until 6pm",
                "No non-urgent DMs from 11pm to 8am", "morning summary", "security concern"):
            self.assertIn(must, t)

    def test_interim_default_rule(self):
        """R1 / A-7: an interim at a decision's deadline stays inside scope already 👍'd."""
        with open(TEMPLATE) as fh:
            t = " ".join(fh.read().split())
        for must in ("One fresh DM per decision", "a deadline",
                     "An interim stays inside scope the owner has already 👍'd",
                     "only choose between options inside an approved work order, backlog or standing approval",
                     "It never starts new work, deletes anything, merges, posts outward",
                     "or widens a grant", "offer no interim", "A timeout is never an approval",
                     "Every interim taken is listed in the next morning digest",
                     "Batch decisions at most hourly", "ask before the owner's evening quiet hours"):
            self.assertIn(must, t)

    def test_work_independently_rule(self):
        with open(TEMPLATE) as fh:
            t = " ".join(fh.read().split())
        night = t.index("## The owner's hours")
        rule = t.index('**"Work independently":**')
        self.assertGreater(rule, night)
        self.assertLess(rule, t.index("## Keeping watch"))
        for must in ("one large backlog or track", "a single 👍", "propose a second backlog",
                     "don't stop on open questions", "record it in the task amendments",
                     "`@NOTES_DIR@/YYYY-MM-DD-independent-log.md`", "how to revise it",
                     "drafted as a work order and queued for their 👍 later, never run",
                     "after 8am, or on their first DM", "one review DM", "recommendations first"):
            self.assertIn(must, t)

    def test_harness_round_3a_rules(self):
        with open(TEMPLATE) as fh:
            t = " ".join(fh.read().split())
        for must in ("starts with `WO-?: <one-line summary>`", "task.py supersede WO-<old> WO-<new>",
                     "task.py pending", "`--base-pr N`", "`--after-pr N[,M]`", "`--model opus|sonnet`",
                     "opus for design-heavy work", "sonnet for mechanical work", "--retarget <branch>", "--close",
                     "Stacked PRs are restacked, never merged into", "restack pass", "--force-with-lease=<its branch>:<the sha it started from>", "at most 10 actions", "CLEARED at <full sha>", "PR UPKEEP",
                     "merge pass", "Verify, don't relay", "task.py status --run <id>", "`--checks`",
                     "Work order (track):", "--track <name>", "one commit per part"):
            self.assertIn(must, t)
        self.assertNotIn("at most 6 passes", t)

    def test_harness_1130_rules(self):
        """B7: the rules that match harness 1130 (claims, flow planning, dispatcher authority, identity)."""
        with open(TEMPLATE) as fh:
            t = " ".join(fh.read().split())
        for must in (
                # claims (C1, D8, D9)
                "task.py claims --repo <name> --files <paths it will change>", "claims checked <UTC>",
                "base the work on the claim's landing branch or PR, or ask the owner first",
                "never edit or remove another owner's line", "CLAIM HOLD <id>",
                "task.py claims release <id> --approved-msg <ts of that DM>",
                # flow: queue low, sizing, planning, night reserve (F5, F20, D12)
                "QUEUE LOW", "--est-min N", "ESTIMATES", "never build on the other side's open PRs",
                "worker.wip_cap", "HELD-RISK", "DEPENDENCY CLOSED", "Night reserve",
                # --prs orders are not segments
                "Only a backlog or track 👍 is a segment",
                # upkeep alarms and host-side repairs
                "SIGNOFF REPAIRED", "MESSAGE REPAIRED", "BASE DRIFT", "DIFF JUMP",
                # dispatcher authority, health, config (S3, O5)
                "task.py dispatcher start --reason", "at most 3 a day", "task.py health", "task.py tail <id>",
                "never suggest editing the installed `~/.signal-agent/config.json`", "install.sh --apply-config",
                # identity and dev-owned worktrees (F32, F30)
                "`code+os@` address, never `code@`", "worktree or repo another user owns"):
            self.assertIn(must, t)
        for gone in ("gh stack", "native GitHub stacked PR", "10-15 PR-sized parts"):
            self.assertNotIn(gone, t)
        self.assertNotRegex(t, r"[\w.+-]+@[\w-]+\.[a-z]{2,}")            # no full email address

    def test_starts_watches_and_cron_without_asking(self):
        with open(TEMPLATE) as fh:
            t = fh.read()
        last = " ".join(t.rstrip().rsplit("\n\n", 1)[1].split())
        for must in ("without asking", "steps 1 to 3", "`resume.sh`", "`WAITING`", "both Monitor watches",
                     "heartbeat cron", "expiry", "HANDOFF.md", "Don't post to Signal until something calls for it"):
            self.assertIn(must, last)
        self.assertNotIn("do step 1 of", last)
        with open(os.path.join(REPO, "session", "launch.sh")) as fh:
            kick = next(l for l in fh if l.startswith("KICKOFF="))
        for must in ("steps 1 to 3 of Keeping watch", "without asking", "resume.sh", "WAITING", "both Monitor watches",
                     "heartbeat cron", "expiry", "HANDOFF.md"):
            self.assertIn(must, kick)
        self.assertNotIn("do step 1 of", kick)
        with open(os.path.join(REPO, "session", "settings.json.template")) as fh:
            perms = json.load(fh)["permissions"]
        for tool in ("Monitor", "CronCreate", "CronList", "CronDelete"):
            self.assertIn(tool, perms["allow"])
            self.assertFalse(any(r == tool or r.startswith(tool + "(") for r in perms["deny"] + perms.get("ask", [])))

    def test_render_fills_placeholders(self):
        r = self.launch("--render-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.conf, "first-prompt.md")) as fh:
            text = fh.read()
        cfg = config()
        owner = next(iter(cfg["admins"]))
        self.assertIn(f"`{owner}`", text)
        self.assertIn("`main`", text)
        self.assertIn("No direct chat is configured" if "direct" not in config() else "`owner`", text)
        self.assertNotRegex(text, r"@[A-Z_]+@")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.conf, "first-prompt.md")).st_mode), 0o444)
        self.assertIn("NOT approved", r.stderr)

    def test_render_refuses_a_config_without_groups(self):
        self.write_config(config(groups={}))
        r = self.launch("--approve-prompt", input="y\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("groups", r.stderr)
        self.assertFalse(os.path.exists(self.pin))

    def test_approve_and_pin(self):
        r = self.launch()                                           # never approved
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--approve-prompt", r.stderr)
        r = self.launch("--approve-prompt", input="n\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(os.path.exists(self.pin))
        r = self.launch("--approve-prompt", input="y\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("the owner's personal agent", r.stdout)                         # the operator sees the whole prompt
        rendered = r.stdout.split("-----\n", 1)[1].rsplit("\n----- end", 1)[0] + "\n"
        with open(self.pin) as fh:
            self.assertEqual(fh.read().split()[0], hashlib.sha256(rendered.encode()).hexdigest())
        self.assertEqual(stat.S_IMODE(os.stat(self.pin).st_mode), 0o600)
        r = self.launch()                                           # approved: passes the pin check
        self.assertNotIn("approve", r.stderr)                       # (it stops later: no daemon in tests)
        self.assertIn("approved", self.launch("--dry-run").stderr)
        self.write_config(config(groups={"renamed": "x="}))        # the rendered prompt changes
        before = os.stat(os.path.join(self.conf, "settings.json")).st_mtime_ns
        r = self.launch()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not the approved one", r.stderr)
        self.assertIn("--approve-prompt", r.stderr)
        self.assertEqual(os.stat(os.path.join(self.conf, "settings.json")).st_mtime_ns, before)   # refused first
        self.assertEqual(self.launch("--no-prompt", "--dry-run").returncode, 0)

    def test_prompt_is_not_in_argv(self):
        out = self.launch("--dry-run").stdout
        with open(TEMPLATE) as fh:
            lines = [l for l in fh.read().splitlines() if len(l) > 30]
        for l in lines:
            self.assertNotIn(l, out)
        self.assertNotIn(next(iter(config()["admins"])), out)
        self.assertIn(f"--append-system-prompt-file {self.conf}/first-prompt.md", out)
        self.assertIn("Keeping\\ watch", out)                       # only the short kickoff line
        self.assertIn("Monitor\\ watches", out)
        self.assertIn("heartbeat\\ cron", out)
        self.assertLess(len(out), 3000)
        bare = self.launch("--no-prompt", "--dry-run").stdout
        self.assertNotIn("--append-system-prompt-file", bare)
        self.assertNotIn("Keeping", bare)
        self.assertIn("--model x", self.launch("--dry-run", "--", "--model", "x").stdout)


class StartCommand(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="sas-wrap-"))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("SAS_", "SIGNAL_AGENT_"))}
        self.env.update(HOME=self.home, SIGNAL_AGENT_READ_USER="", SAS_SCRATCH=os.path.join(self.home, "scratch"),
                        SAS_DEV_CLAUDE_MD=os.path.join(self.home, "CLAUDE.md"), SAS_WORK_DIR=os.path.join(self.home, "work_dir"),
                        SAS_SRV_CONFIG=os.path.join(self.home, "no-srv", "config", "signal-agent"))
        self.bin = os.path.join(self.home, "bin")
        self.dest = os.path.join(self.bin, "signal-agent-start")

    def install(self):
        r = subprocess.run(["bash", os.path.join(REPO, "install.sh"), "--start-command"], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_installs_and_moves_a_foreign_file_aside(self):
        os.makedirs(self.bin)
        with open(self.dest, "w") as fh:
            fh.write("#!/bin/sh\necho hand-written\n")
        out = self.install()
        self.assertIn("aside", out)
        asides = [n for n in os.listdir(self.bin) if n.startswith("signal-agent-start.pre-repo.")]
        self.assertEqual(len(asides), 1)
        with open(os.path.join(self.bin, asides[0])) as fh:
            self.assertIn("hand-written", fh.read())
        self.assertTrue(os.access(self.dest, os.X_OK))
        with open(self.dest) as fh:
            body = fh.read()
        self.assertIn("installed by install.sh", body)
        self.assertIn(LAUNCH, body)
        self.assertNotIn("aside", self.install())                  # ours: replaced in place
        self.assertEqual(len([n for n in os.listdir(self.bin) if ".pre-repo." in n]), 1)
        r = subprocess.run([self.dest, "--no-prompt", "--dry-run"], env=self.env, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--permission-mode dontAsk", r.stdout)

    def test_a_symlink_is_moved_aside_not_followed(self):
        os.makedirs(self.bin)
        target = os.path.join(self.home, "target")
        with open(target, "w") as fh:
            fh.write("keep me\n")
        os.symlink(target, self.dest)
        self.install()
        with open(target) as fh:
            self.assertEqual(fh.read(), "keep me\n")
        self.assertFalse(os.path.islink(self.dest))


class FastRelay(WorkerHome):
    def notify(self, passes=3):
        r = subprocess.run([sys.executable, "-B", self.path("task.py"), "notify", "--passes", str(passes),
                            "--interval", "0"], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def finish(self, state, tid):
        d = os.path.join(self.data, "tasks", state)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, tid + ".md"), "w") as fh:
            fh.write(f"# Task {tid}: {state}\n\n- status: {state}\n")

    def test_each_finished_task_is_announced_once_and_nothing_is_written(self):
        self.assertEqual(self.notify(), "")
        self.finish("done", "T20261125120000-abc123")
        self.finish("rejected", "T20261125120001-abc124")
        self.finish("done", "T20261125120002-abc125")
        with open(os.path.join(self.data, "tasks", "relayed.json"), "w") as fh:
            json.dump({"T20261125120002-abc125": "2026-11-25T12:00:00Z"}, fh)
        before = snapshot(self.data)
        out = self.notify(passes=4)
        self.assertEqual(out.count("TASK FINISHED"), 2, out)
        self.assertIn("T20261125120000-abc123 [done]", out)
        self.assertIn("T20261125120001-abc124 [rejected]", out)
        self.assertNotIn("abc125", out)                              # already relayed
        self.assertEqual(snapshot(self.data), before)

    def test_notices_are_labelled_by_what_they_are(self):
        # Item 3 (T20261129182132-d44d8c): an OVERLAP WARNING came through as "REVIEW PASS STARTED" /
        # "REVIEW PASS NOTICE" though no pass ran. Only a review or restack pass is labelled a pass.
        sys.path.insert(0, os.path.join(REPO, "worker"))
        import merging
        ov, rv, rs, rt = ("T20261129182132-d44d8c", "T20261129182133-aaaaaa", "T20261129182134-fedcba",
                          "T20261129182135-cccccc")
        texts = {ov: merging.overlap_text([("PR #8", 8, ["a.py"])], f"task {ov} (wallet, worker/{ov}-x)"),
                 rv: f"Review pass {rv} started on wallet PR #7 (2 unresolved review comments).",
                 rs: f"Restack pass {rs} started on wallet PR #7: rebasing its branch onto main.",
                 rt: f"Automatic retry {rt} of task T20261129182000-dddddd is scheduled."}
        d = os.path.join(self.data, "tasks", "notices")
        os.makedirs(d, exist_ok=True)
        for tid, text in texts.items():
            with open(os.path.join(d, tid + ".md"), "w") as fh:
                fh.write(text + "\n")
        lines = {ln.split(" - ", 1)[0] for ln in self.notify(passes=1).splitlines()}
        self.assertEqual(lines, {f"WORKER NOTICE (OVERLAP WARNING): {ov}", f"REVIEW PASS STARTED: {rv}",
                                 f"REVIEW PASS STARTED: {rs}", f"WORKER NOTICE: {rt}"})
        r = subprocess.run([sys.executable, "-B", self.path("task.py"), "relay"], env=self.env, capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"WORKER NOTICE (OVERLAP WARNING) {ov}:", r.stdout)
        self.assertIn(f"REVIEW PASS NOTICE {rv}:", r.stdout)
        self.assertIn(f"WORKER NOTICE {rt}:", r.stdout)
        self.assertEqual(r.stdout.count("REVIEW PASS"), 2, r.stdout)

    def test_second_watch_runs_it(self):
        with open(os.path.join(REPO, "scripts", "second-watch.sh")) as fh:
            self.assertIn("task.py notify", fh.read())




def assert_scratch_is_agent_notes_only(self, fs, p):
    """Read: the conventions file and the notes folder, never the rest of scratch. The permission rules simply do
    not allow the rest (a deny on scratch would also win over an allow on the notes folder); a shared tree to
    hide is named by config.json hide_paths."""
    self.assertIn(self.dev_claude_md, fs["allowRead"])
    self.assertIn(self.bot_dir, fs["allowRead"])
    self.assertNotIn(self.scratch, fs["allowRead"])
    self.assertFalse([d for d in fs["allowRead"] if under(self.scratch, d)])     # nothing above scratch either
    self.assertIn(f"Read(/{self.dev_claude_md})", p["allow"])
    self.assertIn(f"Read(/{self.bot_dir}/**)", p["allow"])
    reads = [r[6:-1] for r in p["allow"] if r.startswith("Read(")]
    self.assertEqual([r for r in reads if under(r.removesuffix("/**"), self.scratch) or under(self.scratch, r.removesuffix("/**"))],
                     [self.bot_dir + "/**"])
    self.assertFalse([r for r in p["deny"] if self.scratch in r])                 # a deny would hide agent_notes too


AgentAccess.assert_scratch_is_agent_notes_only = assert_scratch_is_agent_notes_only
WorkerAccess.assert_scratch_is_agent_notes_only = assert_scratch_is_agent_notes_only


if __name__ == "__main__":
    unittest.main()
