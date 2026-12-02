"""tools/deploy.py against a throwaway git repo, a temp HOME and fake pgrep/systemctl. Nothing
here touches the real checkout, <worker-home>, ~/.signal-agent* or a real systemd unit."""
import json, os, pwd, shutil, stat, subprocess, sys, tempfile, textwrap, unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(REPO, "tools", "deploy.py")
ME = pwd.getpwuid(os.geteuid()).pw_name

FAKE_SYSTEMCTL = """#!/bin/sh
echo "$*" >>"$FAKE/systemctl.log"
case "$2" in
  is-active) s=$(cat "$FAKE/unit-state" 2>/dev/null || echo inactive); echo "$s"; [ "$s" = active ] ;;
  stop) [ -e "$FAKE/stop-hangs" ] || echo inactive >"$FAKE/unit-state" ;;
esac
"""
# pgrep -a -u USER -f PATTERN: the dispatcher or session lines the test planted.
FAKE_PGREP = """#!/bin/sh
for last; do :; done
case "$last" in
  *dispatch*) f="$FAKE/pgrep-dispatch" ;;
  *) f="$FAKE/pgrep-session" ;;
esac
[ -s "$f" ] && cat "$f"
"""
FAKE_INSTALL = """#!/bin/bash
set -e
REPO=$(cd "$(dirname "$0")" && pwd -P)
echo "install from $REPO" >>"$FAKE/install.log"
[ -e "$FAKE/install-fails" ] && exit 3
mkdir -p "$HOME/bin"
printf '#!/usr/bin/env bash\\nexec bash %s "$@"\\n' "$REPO/session/launch.sh" >"$HOME/bin/signal-agent-start"
"""
FAKE_START = """#!/bin/bash
set -e
REPO=$(cd "$(dirname "$0")/.." && pwd -P)
echo "start $* from $REPO umask $(umask)" >>"$FAKE/start.log"
d=${SW_CONF_DIR:-$HOME/.config/signal-worker-session}
mkdir -p "$d"
cp "$REPO/worker/settings.json.template" "$d/settings.json"
[ "$1" = --systemd ] && echo active >"$FAKE/unit-state"
echo "1234 /usr/bin/python3 -B $REPO/worker/dispatch.py" >"$FAKE/pgrep-dispatch"
"""


def write(path, text, mode=0o664):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)
    os.chmod(path, mode)


class Deploy(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="sga-deploy-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = os.path.join(self.root, "home")
        self.fake = os.path.join(self.root, "fake")
        self.bin = os.path.join(self.root, "bin")
        self.repo = os.path.join(self.root, "repo")
        for d in (self.home, self.fake, self.bin):
            os.makedirs(d)
        write(os.path.join(self.bin, "systemctl"), FAKE_SYSTEMCTL, 0o775)
        write(os.path.join(self.bin, "pgrep"), FAKE_PGREP, 0o775)
        write(os.path.join(self.fake, "meminfo"), "MemTotal: 67108864 kB\nMemAvailable: 33554432 kB\n")
        write(os.path.join(self.fake, "loadavg"), "0.50 0.40 0.30 1/100 1\n")
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("SAS_", "SW_", "SIGNAL_AGENT", "SGA_", "GIT_"))}
        self.env.update(
            HOME=self.home, FAKE=self.fake, PATH=self.bin + os.pathsep + os.environ["PATH"],
            GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1",
            GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.invalid",
            GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@example.invalid",
            SGA_DEPLOY_USER=ME, SGA_DEPLOY_HOME=self.home, SGA_DEPLOY_MEMINFO=os.path.join(self.fake, "meminfo"),
            SGA_DEPLOY_LOADAVG=os.path.join(self.fake, "loadavg"), SGA_DEPLOY_DISK_PATH=self.root,
            SGA_DEPLOY_MIN_DISK_GIB="0", SGA_DEPLOY_POLL_SECONDS="0.05", SGA_DEPLOY_STOP_TIMEOUT="0.5")
        self.make_repo()
        # Session settings as an earlier launch rendered them (before the change).
        write(os.path.join(self.home, ".config", "signal-agent-session", "settings.json"),
              json.dumps({"env": {"PYTHONDONTWRITEBYTECODE": "1"}}))
        write(os.path.join(self.home, ".config", "signal-worker-session", "settings.json"),
              json.dumps({"env": {"A": "1"}}))
        os.makedirs(os.path.join(self.home, ".signal-agent-data", "tasks", "running"))
        os.makedirs(os.path.join(self.home, ".signal-agent-data", "tasks", "queue"))

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], env=self.env, check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout.strip()

    def make_repo(self):
        os.makedirs(self.repo)
        self.git("init", "-q", "-b", "local/scope-allowlist")
        write(os.path.join(self.repo, "install.sh"), FAKE_INSTALL, 0o775)
        write(os.path.join(self.repo, "worker", "start.sh"), FAKE_START, 0o775)
        write(os.path.join(self.repo, "session", "launch.sh"), "#!/bin/bash\n", 0o775)
        write(os.path.join(self.repo, "worker", "settings.json.template"), json.dumps({"env": {"A": "1"}}))
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "-c", "local/autocompact-35-solo")
        write(os.path.join(self.repo, "worker", "settings.json.template"),
              json.dumps({"env": {"A": "1", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "35"}}))
        self.git("commit", "-qam", "autocompact")
        self.target = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "local/scope-allowlist")

    def deploy(self, *args, code=None):
        p = subprocess.run([sys.executable, TOOL, "--checkout", self.repo, *args], env=self.env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60,
                           preexec_fn=lambda: os.umask(0o002))
        if code is not None:
            self.assertEqual(p.returncode, code, p.stdout)
        return p.returncode, p.stdout

    def read(self, name):
        try:
            with open(os.path.join(self.fake, name)) as fh:
                return fh.read()
        except FileNotFoundError:
            return ""

    def head(self):
        return self.git("rev-parse", "HEAD")

    def systemd_dispatcher(self):
        write(os.path.join(self.fake, "unit-state"), "active\n")
        write(os.path.join(self.fake, "pgrep-dispatch"), f"999 /usr/bin/python3 -B {self.repo}/worker/dispatch.py\n")

    # ---- dry run and preflight ------------------------------------------------------------

    def test_dry_run_changes_nothing(self):
        self.systemd_dispatcher()
        _, out = self.deploy(code=0)
        self.assertIn("DRY RUN", out)
        self.assertIn("git merge --ff-only local/autocompact-35-solo", out)
        self.assertIn("systemctl --user stop signal-worker", out)
        self.assertIn("Dry run: nothing changed", out)
        self.assertEqual(self.head(), self.base)
        self.assertEqual(self.read("install.log") + self.read("start.log"), "")
        self.assertNotIn("stop", self.read("systemctl.log"))

    def test_refuses_wrong_user(self):
        self.env["SGA_DEPLOY_USER"] = "nobody-such-user"
        _, out = self.deploy("--execute", code=2)
        self.assertIn("REFUSED, nothing was changed", out)
        self.assertIn("running as nobody-such-user", out)
        self.assertEqual(self.head(), self.base)
        self.assertEqual(self.read("install.log"), "")

    def test_refuses_wrong_home(self):
        self.env["SGA_DEPLOY_HOME"] = "/nonexistent-home"
        _, out = self.deploy("--execute", code=2)
        self.assertIn("login shell", out)

    def test_refuses_umask_022(self):
        p = subprocess.run([sys.executable, TOOL, "--checkout", self.repo, "--execute"], env=self.env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60,
                           preexec_fn=lambda: os.umask(0o022))
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertIn("umask is 022", p.stdout)
        self.assertEqual(self.head(), self.base)

    def test_refuses_dirty_checkout(self):
        with open(os.path.join(self.repo, "install.sh"), "a") as fh:
            fh.write("# local edit\n")
        _, out = self.deploy("--execute", code=2)
        self.assertIn("[FAIL] checkout has no tracked changes", out)
        self.assertEqual(self.head(), self.base)

    def test_untracked_files_are_fine(self):
        write(os.path.join(self.repo, ".claude", "worktrees", "x"), "")
        self.deploy(code=0)

    def test_refuses_wrong_branch(self):
        self.git("switch", "-q", "-c", "other")
        _, out = self.deploy("--execute", code=2)
        self.assertIn("it is on other", out)

    def test_refuses_missing_target(self):
        _, out = self.deploy("--target", "local/nope", code=2)
        self.assertIn("no such local branch", out)

    def test_refuses_non_fast_forward(self):
        self.git("switch", "-q", "-c", "local/diverged", self.base)
        write(os.path.join(self.repo, "x"), "x")
        self.git("add", "x")
        self.git("commit", "-qm", "x")
        self.git("switch", "-q", "local/scope-allowlist")
        write(os.path.join(self.repo, "y"), "y")
        self.git("add", "y")
        self.git("commit", "-qm", "deployed moved on")
        _, out = self.deploy("--target", "local/diverged", "--execute", code=2)
        self.assertIn("does not contain the deployed HEAD", out)

    def test_refuses_start_command_from_another_checkout(self):
        write(os.path.join(self.home, "bin", "signal-agent-start"),
              "#!/usr/bin/env bash\nexec bash /elsewhere/session/launch.sh \"$@\"\n", 0o775)
        _, out = self.deploy(code=2)
        self.assertIn("is another checkout deployed?", out)

    def test_refuses_running_task(self):
        self.systemd_dispatcher()
        write(os.path.join(self.home, ".signal-agent-data", "tasks", "running", "t-1.json"), "{}")
        _, out = self.deploy("--execute", code=2)
        self.assertIn("running: t-1", out)
        self.assertIn("--wait-idle", out)
        self.assertEqual(self.head(), self.base)
        self.assertNotIn("stop", self.read("systemctl.log"))

    def test_wait_idle_times_out(self):
        write(os.path.join(self.home, ".signal-agent-data", "tasks", "running", "t-1.json"), "{}")
        _, out = self.deploy("--execute", "--wait-idle", "0.005", code=2)
        self.assertIn("waiting up to", out)
        self.assertIn("running: t-1", out)

    def test_wait_idle_proceeds_when_tasks_finish(self):
        self.systemd_dispatcher()
        task = os.path.join(self.home, ".signal-agent-data", "tasks", "running", "t-1.json")
        write(task, "{}")
        # A fake dispatcher finishing the task: a background shell removes it shortly.
        subprocess.Popen(["sh", "-c", f"sleep 0.3; rm -f {task}"])
        _, out = self.deploy("--execute", "--wait-idle", "1", code=0)
        self.assertIn("waiting up to", out)
        self.assertEqual(self.head(), self.target)

    def test_refuses_machine_load(self):
        write(os.path.join(self.fake, "meminfo"), "MemAvailable: 1024 kB\n")
        write(os.path.join(self.fake, "loadavg"), f"{(os.cpu_count() or 1) * 3 + 1}.0 0 0 1/1 1\n")
        _, out = self.deploy("--execute", code=2)
        self.assertIn("MemAvailable", out)
        self.assertIn("far above nproc", out)
        self.env["SGA_DEPLOY_MIN_DISK_GIB"] = "1e12"
        _, out = self.deploy(code=2)
        self.assertIn("vartmp-tidy", out)

    # ---- execute --------------------------------------------------------------------------

    def test_execute_systemd_dispatcher(self):
        self.systemd_dispatcher()
        write(os.path.join(self.fake, "pgrep-session"), "777 claude --settings x\n")
        _, out = self.deploy("--execute", code=0)
        self.assertEqual(self.head(), self.target)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), "local/scope-allowlist")
        self.assertIn(f"install from {self.repo}", self.read("install.log"))
        self.assertIn("--user stop signal-worker", self.read("systemctl.log"))
        self.assertIn(f"start --systemd from {self.repo} umask 0002", self.read("start.log"))
        self.assertIn("[ok] worker settings", out)
        self.assertIn("[PENDING] session settings", out)       # the session restart is manual
        self.assertIn("Type /exit", out)
        self.assertIn(f"previous local/scope-allowlist was {self.base}", out)
        self.assertIn(f"git reset --keep {self.base}", out)
        self.assertIn("RESULT: deployed; PENDING", out)

        # After the manual session restart, --verify-only passes.
        write(os.path.join(self.home, ".config", "signal-agent-session", "settings.json"),
              json.dumps({"env": {"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "35"}}))
        _, out = self.deploy("--verify-only", code=0)
        self.assertIn("RESULT: verified", out)

    def test_execute_terminal_dispatcher_is_left_alone(self):
        write(os.path.join(self.fake, "pgrep-dispatch"), f"999 /usr/bin/python3 -B {self.repo}/worker/dispatch.py\n")
        _, out = self.deploy("--execute", code=0)
        self.assertEqual(self.head(), self.target)
        self.assertNotIn("stop", self.read("systemctl.log"))
        self.assertEqual(self.read("start.log"), "")
        self.assertIn("in the dispatcher's terminal: Ctrl-C", out)
        self.assertIn("[PENDING] worker settings", out)

    def test_execute_stopped_dispatcher_not_started_without_flag(self):
        _, out = self.deploy("--execute", code=1)
        self.assertEqual(self.read("start.log"), "")
        self.assertIn("dispatcher is not running", out)
        self.assertIn("RESULT: FAILED", out)

    def test_execute_start_worker(self):
        _, out = self.deploy("--execute", "--start-worker", code=0)
        self.assertIn("start --systemd", self.read("start.log"))
        self.assertIn("[ok] dispatcher is running", out)

    def test_unit_that_will_not_stop_is_not_doubled(self):
        self.systemd_dispatcher()
        write(os.path.join(self.fake, "stop-hangs"), "")
        _, out = self.deploy("--execute", code=1)
        self.assertIn("did not stop in time", out)
        self.assertEqual(self.read("start.log"), "")
        self.assertIn("RESULT: FAILED: signal-worker did not stop", out)

    def test_install_failure_stops_before_restart(self):
        self.systemd_dispatcher()
        write(os.path.join(self.fake, "install-fails"), "")
        _, out = self.deploy("--execute", code=1)
        self.assertIn("install.sh failed", out)
        self.assertIn(f"git reset --keep {self.base}", out)
        self.assertNotIn("stop", self.read("systemctl.log"))

    def test_custom_expect_env_and_none(self):
        self.systemd_dispatcher()
        _, out = self.deploy("--execute", "--expect-env", "A=1", code=0)
        self.assertIn("[ok] worker settings", out)
        self.assertIn("[PENDING] session settings", out)        # the old session render has no A
        _, out = self.deploy("--verify-only", "--expect-env", "none", code=0)
        self.assertIn("RESULT: verified", out)

    def test_default_checkout_from_a_linked_worktree(self):
        wt = os.path.join(self.root, "wt")
        self.git("worktree", "add", "-q", wt, "local/autocompact-35-solo")
        for d in (self.repo, wt):
            os.makedirs(os.path.join(d, "tools"), exist_ok=True)
            shutil.copy(TOOL, os.path.join(d, "tools", "deploy.py"))
            code = ("import importlib.util as u, sys; s = u.spec_from_file_location('d', sys.argv[1]); "
                    "m = u.module_from_spec(s); s.loader.exec_module(m); print(m.default_checkout())")
            out = subprocess.run([sys.executable, "-B", "-c", code, os.path.join(d, "tools", "deploy.py")],
                                 env=self.env, check=True, stdout=subprocess.PIPE, text=True).stdout.strip()
            self.assertEqual(out, self.repo)

    def test_bad_expect_env(self):
        rc, out = self.deploy("--expect-env", "NOEQUALS")
        self.assertEqual(rc, 2)
        self.assertIn("KEY=VALUE", out)


if __name__ == "__main__":
    unittest.main()
