"""Fixtures for the development worker tests: an agent home (common.AgentHome) plus a throwaway
work_dir tree with a git repo, the worker's dirs under the temp HOME, and a fake `claude` that
records what it was given. Nothing touches the real ~/.signal-agent*, work_dir or ~/.claude*."""
import json, os, subprocess, sys, time

from common import REPO, AgentHome, config

WORKER = os.path.join(REPO, "worker")
START = os.path.join(WORKER, "start.sh")
DISPATCH = os.path.join(WORKER, "dispatch.py")

FAKE_CLAUDE = """#!/bin/sh
# A stand-in for claude -p: records its arguments, cwd, environment and prompt (stdin).
log=@LOG@
if [ -e "$log/ignoreterm" ]; then trap 'echo term >> "$log/signals"' TERM; fi
echo $$ > "$log/pid"
pwd > "$log/cwd"
printf '%s\\n' "$@" > "$log/args"
env > "$log/env"
cat > "$log/prompt"
git rev-parse --abbrev-ref HEAD > "$log/branch" 2>/dev/null
nice > "$log/nice"
td="$HOME/.signal-worker-ro/tasks/$(basename "$PWD")"
echo "start $(basename "$PWD")" >> "$log/runs"
if [ -e "$log/hold" ]; then
  i=0; while [ ! -e "$log/release" ] && [ $i -lt 300 ]; do sleep 0.1; i=$((i+1)); done
fi
if [ -e "$log/waitamend" ]; then
  i=0; while [ ! -e "$td/amendments/2.md" ] && [ $i -lt 150 ]; do sleep 0.1; i=$((i+1)); done
  cat "$td"/amendments/*.md > "$log/amendments" 2>/dev/null
fi
if [ -e "$log/waittimeup" ]; then
  i=0; while [ ! -e "$td/TIME-UP" ] && [ $i -lt 200 ]; do sleep 0.1; i=$((i+1)); done
  [ -e "$td/TIME-UP" ] && cp "$td/TIME-UP" "$log/timeup"
fi
if [ -e "$log/commit" ]; then
  echo "worker change" > worker-change.txt && git add worker-change.txt &&
    git -c user.name=W -c user.email=w@x commit -q -m "Worker change" >/dev/null 2>&1
fi
if [ -e "$log/push" ]; then git push -q origin HEAD >/dev/null 2>&1; fi
if [ -e "$log/dirty" ]; then echo "left over" > scratch-notes.txt; fi
if [ -e "$log/sleep" ]; then sleep 30; fi
echo "end $(basename "$PWD")" >> "$log/runs"
if [ -e "$log/fail" ]; then echo "something broke" >&2; exit 3; fi
if [ -e "$log/stream" ]; then cat "$log/stream"; exit 0; fi
echo "Changed README. Branch worker/x. Commit abc1234 Fix it. Tests: 3 passed. Nothing blocked."
"""


FAKE_GH = """#!/usr/bin/env python3
# A stand-in for gh: logs each call (args, GH_TOKEN, GH_CONFIG_DIR) and answers from responses.json,
# a list of [args prefix, stdout (JSON or text), exit code]; the first matching prefix wins.
import json, os, sys
d = "@DIR@"
args = sys.argv[1:]
with open(os.path.join(d, "calls"), "a") as fh:
    fh.write(json.dumps({"args": args, "token": os.environ.get("GH_TOKEN"),
                         "config": os.environ.get("GH_CONFIG_DIR")}) + "\\n")
try:
    with open(os.path.join(d, "responses.json")) as fh:
        rules = json.load(fh)
except (OSError, ValueError):
    rules = []
line = " ".join(args)
for prefix, out, code in rules:
    if line.startswith(prefix):
        if not isinstance(out, str):
            out = json.dumps(out)
        if "--jq" in args and out.startswith("{"):
            out = str(json.loads(out).get(args[args.index("--jq") + 1].lstrip("."), ""))
        sys.stdout.write(out + "\\n")
        sys.exit(code)
sys.stderr.write("fake gh: no response for " + line + "\\n")
sys.exit(1)
"""


class WorkerHome(AgentHome):
    def setUp(self):
        super().setUp()
        base = os.path.dirname(self.dir)
        self.work_dir = os.path.join(base, "work_dir")
        self.repo = os.path.join(self.work_dir, "wallet")
        os.makedirs(self.repo)
        self.git("init", "-q", "-b", "main", self.repo)
        with open(os.path.join(self.repo, "README.md"), "w") as fh:
            fh.write("wallet\n")
        self.git("-C", self.repo, "add", "README.md")
        self.git("-C", self.repo, "commit", "-q", "-s", "-m", "initial")   # signed off: the hook checks
        self.conf = os.path.join(self.home, ".config", "signal-worker-session")
        self.state = os.path.join(self.home, ".local", "state", "signal-worker")
        self.claude_log = os.path.join(base, "claude-log")
        os.makedirs(self.claude_log)
        bindir = os.path.join(base, "bin")
        os.makedirs(bindir)
        self.fake_claude = os.path.join(bindir, "claude")
        with open(self.fake_claude, "w") as fh:
            fh.write(FAKE_CLAUDE.replace("@LOG@", self.claude_log))
        os.chmod(self.fake_claude, 0o755)
        # The machine-load policy reads fake /proc files: plenty of memory, an idle CPU, no swap.
        self.proc = os.path.join(base, "proc")
        os.makedirs(self.proc)
        self.set_machine(mem_gib=64, load=0.5)
        self.tmp_root = os.path.join(base, "var-tmp")
        os.makedirs(self.tmp_root)
        extra = dict(SAS_WORK_DIR=self.work_dir, SW_CLAUDE=self.fake_claude, SIGNAL_AGENT_DATA=self.data,
                     PYTHONDONTWRITEBYTECODE="1", RES_MEMINFO=os.path.join(self.proc, "meminfo"),
                     RES_LOADAVG=os.path.join(self.proc, "loadavg"), RES_VMSTAT=os.path.join(self.proc, "vmstat"),
                     RES_NPROC="8", RES_SWAP_SAMPLE_SECONDS="0", SW_VARTMP_TIDY="none", SW_TMP_ROOT=self.tmp_root,
                     SW_GATE_POLL_SECONDS="0.2", SW_CI_POLL_SECONDS="0.1", SW_CI_WAIT_SECONDS="3", SW_CI_NONE_SECONDS="0.3", RES_STATE_DIR=os.path.join(self.home, ".signal-worker-cache", "wk-heavy"), SW_SYNC_SECONDS="0.2", SW_GH=os.path.join(bindir, "gh"))
        self.bindir = bindir
        self.gh_dir = os.path.join(base, "gh")
        os.makedirs(self.gh_dir)
        with open(os.path.join(bindir, "gh"), "w") as fh:
            fh.write(FAKE_GH.replace("@DIR@", self.gh_dir))
        os.chmod(os.path.join(bindir, "gh"), 0o755)
        self.env.update(extra)
        os.environ.update(extra)
        self.set_worker()
        self.addCleanup(self._unlock)

    def git(self, *args, check=True):
        """git in the fixture: the temp HOME (no global config), a fixed identity."""
        env = dict(os.environ, HOME=self.home, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@x",
                   GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@x")
        for k in [k for k in env if k.startswith("GIT_CONFIG_") and k != "GIT_CONFIG_NOSYSTEM"]:
            env.pop(k)
        r = subprocess.run(["git", *args], env=env, capture_output=True, text=True, check=False, timeout=60)
        if check and r.returncode != 0:
            raise AssertionError(f"git {' '.join(args)}: {r.stderr}")
        return r.stdout.strip()

    def gh_responses(self, *rules):
        with open(os.path.join(self.gh_dir, "responses.json"), "w") as fh:
            json.dump([list(r) for r in rules], fh)

    def gh_calls(self):
        p = os.path.join(self.gh_dir, "calls")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(l) for l in fh if l.strip()]

    def set_machine(self, mem_gib=64, load=0.5, swap=(0, 0)):
        with open(os.path.join(self.proc, "meminfo"), "w") as fh:
            fh.write(f"MemTotal: {128 * 1024 * 1024} kB\nMemAvailable: {int(mem_gib * 1024 * 1024)} kB\n")
        with open(os.path.join(self.proc, "loadavg"), "w") as fh:
            fh.write(f"{load} {load} {load} 1/100 12345\n")
        with open(os.path.join(self.proc, "vmstat"), "w") as fh:
            fh.write(f"pswpin {swap[0]}\npswpout {swap[1]}\n")

    def _unlock(self):
        for d, _, _ in os.walk(os.path.dirname(self.dir)):
            try:
                os.chmod(d, 0o755)
            except OSError:
                pass

    def set_worker(self, **over):
        w = {"repos": {"wallet": self.repo}, "claims_file": None, "builder_host": "builder-test"}   # never the live claims.md (test_claims sets one)
        w.update(over)
        self.write_config(config(worker=w))

    def render(self, ok=True):
        r = subprocess.run(["bash", START, "--render-only"], env=self.env, capture_output=True, text=True, timeout=60)
        if ok:
            self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def settings(self):
        with open(os.path.join(self.conf, "settings.json")) as fh:
            return json.load(fh)

    def now(self):
        return int(time.time() * 1000)

    def queue(self, task, name=None):
        q = os.path.join(self.data, "tasks", "queue")
        os.makedirs(q, exist_ok=True)
        with open(os.path.join(q, name or task["id"] + ".json"), "w") as fh:
            json.dump(task, fh)

    def task(self, ts, tid="T20261125120000-abc123", repo="wallet", **extra):
        t = {"id": tid, "owner_ts": ts, "repo": repo}
        t.update(extra)
        return t

    def dispatch(self):
        r = subprocess.run([sys.executable, "-B", DISPATCH, "--once"], env=self.env, capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def tasks(self, state):
        d = os.path.join(self.data, "tasks", state)
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def outcome(self, state, tid):
        with open(os.path.join(self.data, "tasks", state, tid + ".md")) as fh:
            return fh.read()

    def prompt(self):
        p = os.path.join(self.claude_log, "prompt")
        if not os.path.exists(p):
            return None
        with open(p) as fh:
            return fh.read()

    def worker_log(self):
        p = os.path.join(self.data, "worker.log")
        with open(p) as fh:
            return [json.loads(l) for l in fh if l.strip()]
