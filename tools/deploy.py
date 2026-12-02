#!/usr/bin/env python3
"""Deploy a local/* branch to the agent and its worker, as the agent's Unix user (dev).

Dry run by default: it runs every preflight check and prints each step it would take.
--execute acts. It never rolls back, deletes anything or kills a process it cannot stop
the documented way.

  tools/deploy.py                            dry run: deploy local/autocompact-35-solo
  tools/deploy.py --execute                  do it
  tools/deploy.py --target local/foo         another branch (same repo)
  tools/deploy.py --verify-only              only the checks after a deploy (e.g. after the
                                             manual session restart)

Preflight (refuses on any failure): running as the agent's user with its own HOME; umask 002;
the deployed checkout is clean (tracked files) and on the deployed branch; the target
fast-forwards it; the installed ~/bin/signal-agent-start runs this checkout; no worker task in
tasks/running/ (--wait-idle MIN waits up to MIN minutes for them to finish); machine load
(MemAvailable, 1-minute load against nproc, 20 GiB free on /, as a shared-machine policy file may ask).

Act: git merge --ff-only <target> in the deployed checkout; ./install.sh; restart the
dispatcher when it runs as the transient user unit signal-worker (systemctl --user stop, then
worker/start.sh --systemd). A dispatcher running in a terminal, and the agent's interactive
session, cannot be restarted safely from here: the tool prints the exact manual step instead.

Verify: the rendered session settings (~/.config/signal-agent-session/settings.json) and the
rendered worker settings (~/.config/signal-worker-session/settings.json) carry every
--expect-env KEY=VALUE (default CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=35; "--expect-env none" turns
the check off), and the dispatcher is running.

Environment (as the repo's own scripts): HOME, SIGNAL_AGENT_DATA, SAS_CONF_DIR, SW_CONF_DIR,
SIGNAL_AGENT_BIN_DIR. For tests: SGA_DEPLOY_USER, SGA_DEPLOY_HOME, SGA_DEPLOY_MEMINFO,
SGA_DEPLOY_LOADAVG, SGA_DEPLOY_DISK_PATH, SGA_DEPLOY_MIN_DISK_GIB, SGA_DEPLOY_POLL_SECONDS, SGA_DEPLOY_STOP_TIMEOUT.
"""
import argparse, json, os, pwd, shlex, subprocess, sys, time

DEFAULT_TARGET = "local/autocompact-35-solo"
DEPLOYED_BRANCH = "local/scope-allowlist"
DEFAULT_EXPECT = ["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=35"]
UNIT = "signal-worker"
MIN_MEM_GIB = 2.0
MIN_DISK_GIB = float(os.environ.get("SGA_DEPLOY_MIN_DISK_GIB") or 20)


def env(name, default):
    return os.environ.get(name) or default


def say(msg=""):
    print(msg, flush=True)


def run(cmd, cwd=None, check=False):
    """(returncode, stdout+stderr stripped). A missing command is returncode 127."""
    try:
        p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    except FileNotFoundError:
        return 127, f"{cmd[0]}: not found"
    if check and p.returncode:
        raise SystemExit(f"FAILED ({p.returncode}): {shlex.join(cmd)}\n{p.stdout}")
    return p.returncode, p.stdout.strip()


class Paths:
    def __init__(self, checkout):
        home = os.path.expanduser("~")
        self.home = home
        self.checkout = checkout
        self.data = env("SIGNAL_AGENT_DATA", os.path.join(home, ".signal-agent-data"))
        self.running = os.path.join(self.data, "tasks", "running")
        self.queue = os.path.join(self.data, "tasks", "queue")
        self.session_conf = env("SAS_CONF_DIR", os.path.join(home, ".config", "signal-agent-session"))
        self.worker_conf = env("SW_CONF_DIR", os.path.join(home, ".config", "signal-worker-session"))
        self.start_cmd = os.path.join(env("SIGNAL_AGENT_BIN_DIR", os.path.join(home, "bin")), "signal-agent-start")


def default_checkout():
    """The main checkout of the repo this file lives in, also when run from a linked worktree.
    Read from the .git entry rather than asked of git, so dev needs no safe.directory for the worktree."""
    root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    dotgit = os.path.join(root, ".git")
    if os.path.isdir(dotgit):
        return root
    try:
        with open(dotgit, encoding="utf-8") as fh:
            gitdir = fh.read().strip().partition("gitdir:")[2].strip()
    except OSError:
        raise SystemExit(f"not in a git checkout: {root} (pass --checkout)")
    main, sep, _ = os.path.realpath(os.path.join(root, gitdir)).partition("/.git/worktrees/")
    if not sep:
        raise SystemExit(f"cannot work out the main checkout from {dotgit} (pass --checkout)")
    return main


# ---- checks ---------------------------------------------------------------------------------

def git(paths, *args):
    return run(["git", "-C", paths.checkout, *args])


def running_tasks(paths):
    try:
        return sorted(n[:-5] for n in os.listdir(paths.running) if n.endswith(".json"))
    except FileNotFoundError:
        return []


def queued_count(paths):
    try:
        return sum(1 for n in os.listdir(paths.queue) if n.endswith(".json"))
    except FileNotFoundError:
        return 0


def current_umask():
    m = os.umask(0)
    os.umask(m)
    return m


def machine_load():
    """List of problems (empty when the machine is fine)."""
    problems = []
    try:
        with open(env("SGA_DEPLOY_MEMINFO", "/proc/meminfo")) as fh:
            kib = next(int(l.split()[1]) for l in fh if l.startswith("MemAvailable:"))
        if kib / 1048576 < MIN_MEM_GIB:
            problems.append(f"MemAvailable {kib / 1048576:.1f} GiB is under {MIN_MEM_GIB:g} GiB")
    except (OSError, StopIteration, ValueError) as e:
        problems.append(f"cannot read MemAvailable: {e}")
    try:
        with open(env("SGA_DEPLOY_LOADAVG", "/proc/loadavg")) as fh:
            l1 = float(fh.read().split()[0])
        n = os.cpu_count() or 1
        if l1 > 2 * n:
            problems.append(f"1-minute load {l1:.1f} is far above nproc {n}")
    except (OSError, ValueError, IndexError) as e:
        problems.append(f"cannot read the load average: {e}")
    st = os.statvfs(env("SGA_DEPLOY_DISK_PATH", "/"))
    free = st.f_bavail * st.f_frsize / 2**30
    if free < MIN_DISK_GIB:
        problems.append(f"/ has {free:.1f} GiB free, under the {MIN_DISK_GIB:g} GiB floor (vartmp-tidy check)")
    return problems


def pgrep(user, pattern):
    """[(pid, cmdline)] of user's processes whose command line matches pattern."""
    rc, out = run(["pgrep", "-a", "-u", user, "-f", pattern])
    if rc:
        return []
    procs = []
    for line in out.splitlines():
        pid, _, cmd = line.partition(" ")
        if pid.isdigit() and int(pid) != os.getpid():
            procs.append((int(pid), cmd))
    return procs


def dispatcher_state(user):
    """('systemd'|'terminal'|'stopped', [(pid, cmdline)])."""
    procs = pgrep(user, r"worker/dispatch\.py")
    rc, out = run(["systemctl", "--user", "is-active", UNIT])
    if out.splitlines()[-1:] == ["active"]:
        return "systemd", procs
    return ("terminal" if procs else "stopped"), procs


def session_procs(user, paths):
    return pgrep(user, os.path.join(paths.session_conf, "settings.json").replace(".", r"\."))


def preflight(a, paths, user):
    """List of problems; prints each check."""
    problems = []

    def check(ok, label, why=""):
        say(f"  [{'ok' if ok else 'FAIL'}] {label}" + ("" if ok else f": {why}"))
        if not ok:
            problems.append(f"{label}: {why}")

    me = pwd.getpwuid(os.geteuid())
    check(me.pw_name == user, f"running as {user}", f"running as {me.pw_name}")
    want_home = env("SGA_DEPLOY_HOME", me.pw_dir)
    check(os.path.realpath(paths.home) == os.path.realpath(want_home), f"HOME is {want_home}",
          f"HOME is {paths.home} (use a login shell, e.g. sudo -iu {user} or su - {user})")
    m = current_umask()
    check(m == 0o002, "umask 002", f"umask is {m:03o} (run: umask 002)")

    rc, head = git(paths, "symbolic-ref", "--short", "-q", "HEAD")
    check(rc == 0 and head == a.branch, f"{paths.checkout} is on {a.branch}", f"it is on {head or 'a detached HEAD'}")
    rc, dirty = git(paths, "status", "--porcelain", "--untracked-files=no")
    check(rc == 0 and not dirty, "checkout has no tracked changes", dirty.replace("\n", "; ") or "git status failed")
    rc, _ = git(paths, "rev-parse", "--verify", "-q", f"refs/heads/{a.target}")
    check(rc == 0, f"target branch {a.target} exists", "no such local branch")
    if rc == 0:
        rc, _ = git(paths, "merge-base", "--is-ancestor", "HEAD", a.target)
        check(rc == 0, f"{a.target} fast-forwards {a.branch}", "it does not contain the deployed HEAD (rebase it first)")

    launch = os.path.join(paths.checkout, "session", "launch.sh")
    if os.path.exists(paths.start_cmd):
        with open(paths.start_cmd, encoding="utf-8", errors="replace") as fh:
            body = fh.read()
        check(shlex.quote(launch) in body or launch in body, f"{paths.start_cmd} runs this checkout",
              f"it does not run {launch}; is another checkout deployed?")
    else:
        say(f"  [info] {paths.start_cmd} does not exist yet; install.sh will create it")

    busy = running_tasks(paths)
    if busy and a.wait_idle and a.execute:
        poll = float(env("SGA_DEPLOY_POLL_SECONDS", "15"))
        deadline = time.monotonic() + a.wait_idle * 60
        say(f"  [wait] {len(busy)} worker task(s) running; waiting up to {a.wait_idle:g} min for them to finish")
        while busy and time.monotonic() < deadline:
            time.sleep(poll)
            busy = running_tasks(paths)
    check(not busy, "no worker task running",
          f"running: {', '.join(busy)} (restarting the dispatcher would interrupt them; see "
          f"~/.signal-agent/task.py status, or pass --wait-idle MINUTES)")
    q = queued_count(paths)
    if q:
        say(f"  [info] {q} task(s) queued; they stay queued across the restart")

    load = machine_load()
    check(not load, "machine load", "; ".join(load))
    return problems


# ---- verify ---------------------------------------------------------------------------------

def settings_env(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh).get("env") or {}, None
    except (OSError, ValueError) as e:
        return None, str(e)


def verify(a, paths, user):
    """(problems, pending) after a deploy. Pending items wait on a manual step."""
    problems, pending = [], []
    say("Verify:")
    for label, conf, todo in (("session", paths.session_conf, "restart the agent's session (signal-agent-start)"),
                              ("worker", paths.worker_conf, "restart the dispatcher (worker/start.sh)")):
        path = os.path.join(conf, "settings.json")
        e, err = settings_env(path)
        if e is None:
            say(f"  [FAIL] {label} settings {path}: {err}")
            problems.append(f"{label} settings unreadable")
            continue
        for kv in a.expect_env:
            k, _, v = kv.partition("=")
            if e.get(k) == v:
                say(f"  [ok] {label} settings {path}: {k}={v}")
            else:
                say(f"  [PENDING] {label} settings {path}: {k}={e.get(k)!r}, want {v!r} ({todo})")
                pending.append(f"{label} settings lack {k}={v}: {todo}")
    state, procs = dispatcher_state(user)
    if state == "stopped":
        say("  [FAIL] dispatcher is not running")
        problems.append("dispatcher is not running")
    else:
        say(f"  [ok] dispatcher is running ({state}: pid {', '.join(str(p) for p, _ in procs) or '?'})")
    sp = session_procs(user, paths)
    say(f"  [{'ok' if sp else 'info'}] the agent's session " +
        (f"is running (pid {', '.join(str(p) for p, _ in sp)})" if sp else "is not running"))
    return problems, pending


# ---- main -----------------------------------------------------------------------------------

def manual_session_steps(paths):
    return [
        "The agent's session is an interactive claude in a terminal; this tool will not stop it. In that terminal:",
        "  1. Ask the agent to bring ~/.signal-agent-data/HANDOFF.md up to date, and wait for it to finish.",
        "  2. Type /exit (do not run resume.sh from outside while it is live).",
        "  3. Run: signal-agent-start      (re-renders its settings from this checkout; no --approve-prompt needed",
        "     unless launch refuses because the first prompt changed)",
        f"  4. Then check: {shlex.quote(os.path.join(paths.checkout, 'tools', 'deploy.py'))} --verify-only",
    ]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    p.add_argument("--execute", action="store_true", help="act (the default is a dry run)")
    p.add_argument("--target", default=DEFAULT_TARGET, help=f"branch to deploy (default {DEFAULT_TARGET})")
    p.add_argument("--branch", default=DEPLOYED_BRANCH, help=f"the deployed branch (default {DEPLOYED_BRANCH})")
    p.add_argument("--checkout", help="the deployed checkout (default: this repo's main checkout)")
    p.add_argument("--wait-idle", type=float, default=0, metavar="MIN",
                   help="with --execute: wait up to MIN minutes for running worker tasks to finish")
    p.add_argument("--start-worker", action="store_true",
                   help="start the dispatcher (worker/start.sh --systemd) when it is not running at all")
    p.add_argument("--expect-env", action="append", metavar="KEY=VALUE",
                   help=f"verify this env entry in both rendered settings (repeatable; default "
                        f"{DEFAULT_EXPECT[0]}; 'none' for no check)")
    p.add_argument("--verify-only", action="store_true", help="only run the verify checks")
    a = p.parse_args(argv)
    if a.expect_env is None:
        a.expect_env = list(DEFAULT_EXPECT)
    elif a.expect_env == ["none"]:
        a.expect_env = []
    for kv in a.expect_env:
        if "=" not in kv:
            p.error(f"--expect-env needs KEY=VALUE, got {kv!r}")

    user = env("SGA_DEPLOY_USER", "dev")
    paths = Paths(os.path.realpath(a.checkout or default_checkout()))

    if a.verify_only:
        problems, pending = verify(a, paths, user)
        say()
        say("RESULT: " + ("FAILED: " + "; ".join(problems) if problems else
                          "PENDING: " + "; ".join(pending) if pending else "verified"))
        return 1 if problems or pending else 0

    say(f"{'EXECUTE' if a.execute else 'DRY RUN'}: deploy {a.target} to {paths.checkout} ({a.branch}) as {user}")
    say("Preflight:")
    problems = preflight(a, paths, user)
    if problems:
        say()
        say("REFUSED, nothing was changed:")
        for pr in problems:
            say(f"  - {pr}")
        return 2

    _, prev = git(paths, "rev-parse", "HEAD")
    _, new = git(paths, "rev-parse", a.target)
    _, log = git(paths, "log", "--oneline", f"{prev}..{new}")
    state, procs = dispatcher_state(user)
    sess = session_procs(user, paths)
    co = shlex.quote(paths.checkout)
    start_sh = os.path.join(paths.checkout, "worker", "start.sh")

    say()
    say(f"Deployed {a.branch} is at {prev}; {a.target} is at {new}. Commits to deploy:")
    for line in (log.splitlines() or ["(none: already deployed)"]):
        say(f"  {line}")
    say(f"Dispatcher: {state}" + (f" (pid {', '.join(str(p) for p, _ in procs)})" if procs else ""))
    say(f"The agent's session: {'running (pid ' + ', '.join(str(p) for p, _ in sess) + ')' if sess else 'not running'}")
    say()
    say("Steps:")
    say(f"  1. cd {co} && git merge --ff-only {a.target}")
    say(f"  2. cd {co} && ./install.sh")
    if state == "systemd":
        say(f"  3. systemctl --user stop {UNIT}; wait for it to stop; {shlex.quote(start_sh)} --systemd")
    elif state == "terminal":
        say("  3. MANUAL: the dispatcher runs in a terminal; Ctrl-C it there, then run "
            f"{shlex.quote(start_sh)} (or with --systemd)")
    elif a.start_worker:
        say(f"  3. {shlex.quote(start_sh)} --systemd   (the dispatcher is not running; --start-worker)")
    else:
        say(f"  3. none: the dispatcher is not running (pass --start-worker to start it)")
    say("  4. MANUAL: restart the agent's session (instructions printed at the end)")
    say("  5. verify the rendered settings and the dispatcher")

    if not a.execute:
        say()
        say("Dry run: nothing changed. Re-run with --execute to deploy.")
        return 0

    say()
    say(f"[1] fast-forward {a.branch} to {a.target}")
    run(["git", "-C", paths.checkout, "merge", "--ff-only", a.target], check=True)
    say(f"[2] ./install.sh")
    rc, out = run(["bash", os.path.join(paths.checkout, "install.sh")], cwd=paths.checkout)
    say("\n".join("    " + l for l in out.splitlines()))
    if rc:
        say(f"install.sh failed ({rc}); stopping here. The checkout is now at {new}.")
        rollback_hint(paths, a, prev)
        return 1

    manual, failed = [], []   # failed: a restart step that went wrong (exit 1)
    if state == "systemd":
        busy = running_tasks(paths)
        if busy:
            say(f"[3] a worker task started meanwhile ({', '.join(busy)}); not stopping the dispatcher")
            manual.append(f"Restart the dispatcher once no task runs: systemctl --user stop {UNIT}; "
                          f"{start_sh} --systemd")
        else:
            say(f"[3] systemctl --user stop {UNIT}")
            run(["systemctl", "--user", "stop", UNIT])
            deadline = time.monotonic() + float(env("SGA_DEPLOY_STOP_TIMEOUT", "300"))
            while dispatcher_state(user)[0] == "systemd" and time.monotonic() < deadline:
                time.sleep(min(2.0, float(env("SGA_DEPLOY_POLL_SECONDS", "2"))))
            if dispatcher_state(user)[0] == "systemd":
                say(f"    {UNIT} did not stop in time; not starting a second one")
                failed.append(f"{UNIT} did not stop")
                manual.append(f"Check `systemctl --user status {UNIT}`; when it has stopped: {start_sh} --systemd")
            else:
                say(f"    {start_sh} --systemd")
                rc, out = run(["bash", start_sh, "--systemd"], cwd=paths.checkout)
                say("\n".join("    " + l for l in out.splitlines()))
                if rc:
                    failed.append("worker/start.sh --systemd failed")
                    manual.append(f"worker/start.sh --systemd failed ({rc}); see above, then re-run it")
    elif state == "terminal":
        say("[3] dispatcher runs in a terminal: not touched")
        manual.append("When ~/.signal-agent/task.py status shows nothing running (Ctrl-C interrupts running jobs), "
                      f"in the dispatcher's terminal: Ctrl-C, then run {start_sh} (or {start_sh} --systemd)")
    elif a.start_worker:
        say(f"[3] {start_sh} --systemd")
        rc, out = run(["bash", start_sh, "--systemd"], cwd=paths.checkout)
        say("\n".join("    " + l for l in out.splitlines()))
        if rc:
            failed.append("worker/start.sh --systemd failed")
            manual.append(f"worker/start.sh --systemd failed ({rc}); see above, then re-run it")
    else:
        say("[3] dispatcher not running: not started")
        manual.append(f"Start the dispatcher when you want it: {start_sh} --systemd")

    say()
    problems, pending = verify(a, paths, user)
    problems = failed + problems
    say()
    say(f"Deployed {a.target} ({new}); previous {a.branch} was {prev}.")
    rollback_hint(paths, a, prev)
    say()
    say("Still to do by hand:")
    for m in manual:
        say(f"  - {m}")
    for line in manual_session_steps(paths):
        say(f"  {line}")
    say()
    if problems:
        say("RESULT: FAILED: " + "; ".join(problems))
        return 1
    say("RESULT: " + ("deployed; PENDING: " + "; ".join(pending) if pending else "deployed and verified"))
    return 0


def rollback_hint(paths, a, prev):
    say(f"Rollback (not done automatically): cd {shlex.quote(paths.checkout)} && git reset --keep {prev} "
        f"&& ./install.sh, then restart the dispatcher and the agent's session the same way.")


if __name__ == "__main__":
    sys.exit(main())
