"""Fixture for the session guardrail tests: a throwaway protected root with git repos (and a
bare "remote"), an agent home with config.json and messages.jsonl, and a state dir. Nothing
touches a real work dir, ~/.signal-agent or ~/.local/state."""
import json, os, shutil, subprocess, sys, tempfile, unittest

from common import config, env_line

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SESSION = os.path.join(REPO, "session")
HOOK = os.path.join(SESSION, "hooks", "protect-unpushed.py")
APPROVAL = os.path.join(SESSION, "hooks", "approval.py")


def sh(*args, cwd=None):
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                       env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1"))
    if r.returncode:
        raise AssertionError(f"{args}: {r.stderr}")
    return r.stdout


class GuardCase(unittest.TestCase):
    def setUp(self):
        base = tempfile.mkdtemp(prefix="sas-")
        self.addCleanup(shutil.rmtree, base, True)
        self.base = os.path.realpath(base)
        self.work_dir = os.path.join(self.base, "work_dir")
        self.agent = os.path.join(self.base, "agent")
        self.data = self.agent + "-data"
        self.state = os.path.join(self.base, "state")
        os.makedirs(self.work_dir)
        os.makedirs(self.agent)
        os.makedirs(os.path.join(self.data, "approval-requests"))
        with open(os.path.join(self.agent, "config.json"), "w") as fh:
            json.dump(config(), fh)
        open(os.path.join(self.agent, "messages.jsonl"), "w").close()
        self.env = dict(os.environ, SIGNAL_AGENT_HOME=self.agent, SAS_STATE_DIR=self.state,
                        SAS_PROTECT_ROOTS=f"{self.work_dir}:{self.agent}:{self.data}",
                        SAS_WRITABLE_ROOTS=f"{self.work_dir}:{self.data}",
                        SAS_REQUEST_DIR=os.path.join(self.data, "approval-requests"))
        self.env.pop("SIGNAL_AGENT_DATA", None)
        self.env.pop("SAS_APPROVAL_TTL_HOURS", None)
        self.repo = self.make_repo("r")

    def make_repo(self, name):
        """A repo with one pushed commit (a.txt, .gitignore ignoring build/), a pushed
        upstream, an ignored build/ dir and nothing else."""
        remote = os.path.join(self.base, name + ".git")
        sh("git", "init", "-q", "--bare", remote)
        r = os.path.join(self.work_dir, name)
        sh("git", "init", "-q", "-b", "main", r)
        sh("git", "config", "user.email", "t@example.com", cwd=r)
        sh("git", "config", "user.name", "t", cwd=r)
        self.write(r, "a.txt", "".join(f"line {i}\n" for i in range(30)))
        self.write(r, ".gitignore", "build/\n")
        sh("git", "add", ".", cwd=r)
        sh("git", "commit", "-qm", "init", cwd=r)
        sh("git", "remote", "add", "origin", remote, cwd=r)
        sh("git", "push", "-q", "-u", "origin", "main", cwd=r)
        self.write(r, "build/out.o", "binary\n")
        return r

    def write(self, d, rel, text):
        p = os.path.join(d, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(text)
        return p

    def hook(self, tool, tool_input, cwd=None):
        data = {"session_id": "t", "hook_event_name": "PreToolUse", "tool_name": tool,
                "tool_input": tool_input, "cwd": cwd or self.repo}
        r = subprocess.run([sys.executable, "-I", "-B", HOOK], input=json.dumps(data), capture_output=True,
                           text=True, env=self.env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        if not r.stdout.strip():
            return "allow", ""
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PreToolUse")
        return out["permissionDecision"], out["permissionDecisionReason"]

    def bash(self, cmd, cwd=None):
        return self.hook("Bash", {"command": cmd}, cwd)

    def assertAllowed(self, cmd, cwd=None):
        d, why = self.bash(cmd, cwd)
        self.assertEqual(d, "allow", f"{cmd!r} was denied:\n{why}")

    def assertDenied(self, cmd, cwd=None, contains=None):
        d, why = self.bash(cmd, cwd)
        self.assertEqual(d, "deny", f"{cmd!r} was allowed")
        if contains:
            self.assertIn(contains, why)
        return why

    def messages(self, *envs):
        with open(os.path.join(self.agent, "messages.jsonl"), "ab") as fh:
            for e in envs:
                fh.write(env_line(e))

    def approval(self, *args):
        r = subprocess.run([sys.executable, "-I", "-B", APPROVAL, *args], capture_output=True, text=True,
                           env=self.env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout
