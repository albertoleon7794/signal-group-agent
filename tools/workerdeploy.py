#!/usr/bin/env python3
"""worker-deploy (blue/green B9.8): one command that deploys a harness release without waiting for the worker
to be idle. Dry run by default; --execute acts. docs/OPERATING.md "Deploying with worker-deploy" is the runbook.

  worker-deploy <ref> [--execute] [--yes] [--repo R] [--skip-tests] [--no-shadow] [--allow-non-ff] [--probation S]
  worker-deploy --rollback [--execute] [--yes]       flip back to `previous` with the same handover
  worker-deploy --status                             leader, unit, releases, wktask-*/wkbuild-* units, deploys
  worker-deploy --bootstrap <ref> [--execute] [--stop-old]
                                                  once: from the pre-B9 transient unit to the release layout
  worker-deploy --run-request JOB                    the supervisor's deploy unit (B9.10): dry run, then --execute
  worker-deploy --relaunch [--execute] [--ready-timeout S] [--wait-fingerprint]
                                                  B9.9: RELAUNCH event, wait for <data>/relaunch-ready, print the
                                                  restart step (never restarts the session itself)
  worker-deploy --config [<commit>] [--execute] [--yes]
                                                  B9.12: install config.json from the shared source's commit
                                                  (default HEAD), re-rendered for the running release into
                                                  rendered/<sha12>-<cfg12>/, then a handover to that same release
  worker-deploy --rollback --restore-state <epoch> [--execute] [--yes]
                                                  B9.12: a rollback the previous release cannot read the state for:
                                                  stop the unit (idle only), put state-backups/<epoch>/ back, check,
                                                  then start the previous release

Run as another user than the deploy owner (SW_DEPLOY_OWNER, default the owner of the agent home), `worker-deploy <ref>
--execute` and `worker-deploy --rollback --execute` only file a request in the requests dir (SW_DEPLOY_REQUESTS, config deploy.requests_dir)
and follow its log; the owner's supervisor validates it and runs the dry run and the deploy (worker/deployreq.py).

The twelve steps (one line each): 1 lock, resolve, fast-forward, machine load (G0); 2 the user manager;
3 build releases/<sha12>; 4 tests (G1, cached by sha); 5 `dispatch.py --check` (G2); 6 `--shadow` (G3);
7 statefmt can-read both ways (G4); 8 the session fingerprint and the first-prompt pin (B9.9); 9 the leader (status.json pid, leader.json
{pid, start}, the unit's MainPID, all agreeing); 10 flip `current`, SIGUSR1 to the leader, bounded wait for its
`handover` exit; 11 green: the unit restarts on the new release (epoch + 1), then probation, auto-rollback on
a failure; 12 DEPLOY event, deploys.jsonl, the scratch log, release GC.

Never signals a pre-B9 dispatcher: it has no SIGUSR1 handler, so the signal's default action would kill it and
the tasks it runs as children. Everything that touches the host goes through Host, so the tests use a fake.

Exit status: 0 done (or a clean dry run), 1 refused before anything changed, 2 usage, 3 failed and rolled
back (the old release leads), 4 failed and needs a human (the message says what to type).

Environment (the same as worker/start.sh and tools/release.py): SIGNAL_AGENT_HOME, SIGNAL_AGENT_DATA,
SW_STATE_DIR, SW_RO_DIR, SAS_SYSTEMD_USER_DIR, SW_HANDOVER_DEFER_SECONDS, SW_SYSTEMCTL, SW_VARTMP_TIDY,
SAS_PYTHON, SW_UNIT_NAME and SW_UNIT_PREFIX (tools/smoke_systemd.py only). Own: SW_DEPLOY_LOG_DIR (the data dir), SW_DEPLOY_TMP (/var/tmp), SW_DEPLOY_PYTHONS (G1's
interpreters, colon-separated), SW_DEPLOY_GREEN_SECONDS (60), SW_DEPLOY_POLL_SECONDS (2),
SW_DEPLOY_MIN_MEM_GIB (2), SW_DEPLOY_MIN_HOME_GIB (2), SW_DEPLOY_KEEP (5 releases), SW_DEPLOY_PROBATION (600 s),
SW_DEPLOY_OWNER (owner of the agent home), SW_DEPLOY_REQUESTS (<home>-deploy-requests), SW_DEPLOY_REQUEST_WAIT (5400 s).
B9.9: SAS_STATE_DIR (the session's state dir), SIGNAL_AGENT_BIN_DIR (~/bin, signal-agent-start),
SW_RELAUNCH_READY_SECONDS (600), SW_RELAUNCH_POLL_SECONDS (10), SW_RELAUNCH_FP_SECONDS (900).
B9.12: SAS_SRV_CONFIG (the shared config source; off unless set), read only by --config.
"""
import argparse, collections, datetime, fcntl, getpass, hashlib, json, os, pwd, re, shutil, signal, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import release  # noqa: E402
import unitenv  # noqa: E402
import cfgrender  # noqa: E402  (B9.12: this tree's worker/cfgrender.py, put on the path by release.py)

UNIT = release.UNIT_BASE                      # SW_UNIT_NAME (smoke runs only), default signal-worker
UNIT_PREFIX = os.environ.get("SW_UNIT_PREFIX") or ""
STEPS = 12
OK, REFUSED, USAGE, ROLLED_BACK, NEEDS_HUMAN = 0, 1, 2, 3, 4
EXIT_78_CAUSES = ("refused-outside-unit", "state-version-refused")
UV311 = os.environ.get("SW_DEPLOY_PY311") or ""        # an extra python 3.11 to try (none by default)


def _env_f(name, default):
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return float(default)


SHADOW_DIFF_KEEP = 40                          # diff lines printed and kept in deploys.jsonl


def shadow_actions(doc):
    """What a shadow pass tried, as comparable strings: the same reading of a `dispatch.py --shadow` summary as
    worker/shadow.py's actions() (stub calls by tool and verb, refusals by event, log events). A local copy, so
    the comparison never imports a release's code (B9.13)."""
    acts = []
    for c in doc.get("stub_calls") or []:
        c = c if isinstance(c, dict) else {}
        verb = next((str(a) for a in c.get("argv") or [] if not str(a).startswith("-")), "")
        acts.append(f"call {c.get('tool')} {verb}".rstrip())
    for r in doc.get("refused") or []:
        acts.append(f"refused {(r if isinstance(r, dict) else {}).get('event')}")
    for e in doc.get("events") or []:
        acts.append(f"log {e}")
    return acts


def shadow_diff(old, new):
    """Sorted `- x` (only blue did it) and `+ x` (only green does) lines; a repeated action counts each time."""
    a, b = collections.Counter(shadow_actions(old)), collections.Counter(shadow_actions(new))
    out = [f"- {x}" for x in sorted(a - b) for _ in range((a - b)[x])]
    out += [f"+ {x}" for x in sorted(b - a) for _ in range((b - a)[x])]
    return out


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def parse_iso(s):
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            v = json.load(fh)
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


class Refused(Exception):
    """A gate said no: nothing live was changed."""


# ------------------------------------------------------------------------------------------ the host

class Host:
    """Every touch of the host: processes, signals, systemctl, /proc, the clock. Tests replace it."""

    def run(self, argv, timeout=120, env=None, cwd=None):
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd,
                                  stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as e:
            return subprocess.CompletedProcess(argv, 124, e.stdout or "", f"timed out after {timeout} s")
        except OSError as e:
            return subprocess.CompletedProcess(argv, 127, "", str(e))

    def run_interactive(self, argv):
        return subprocess.call(argv)

    def systemctl(self, *args, timeout=30):
        return self.run([os.environ.get("SW_SYSTEMCTL") or "systemctl", "--user", "--no-pager", *args],
                        timeout=timeout)

    def kill(self, pid, sig):
        os.kill(pid, sig)

    def proc_start(self, pid):
        try:
            with open(f"/proc/{int(pid)}/stat", encoding="utf-8", errors="replace") as fh:
                return int(fh.read().rsplit(")", 1)[1].split()[19])
        except (OSError, IndexError, ValueError, TypeError):
            return None

    def time(self):
        return time.time()

    def monotonic(self):
        return time.monotonic()

    def sleep(self, s):
        time.sleep(s)

    def mem_available_gib(self):
        try:
            with open("/proc/meminfo", encoding="utf-8") as fh:
                for ln in fh:
                    if ln.startswith("MemAvailable:"):
                        return int(ln.split()[1]) / 1048576
        except (OSError, ValueError, IndexError):
            pass
        return None

    def load1(self):
        return os.getloadavg()[0]

    def nproc(self):
        return os.cpu_count() or 1

    def free_gib(self, path):
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize / 2 ** 30

    def isatty(self):
        return sys.stdin.isatty()

    def ask(self, question):
        try:
            return input(question + " [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            return False


# ------------------------------------------------------------------------------------------ paths

class Paths:
    def __init__(self, env=None):
        e = os.environ if env is None else env
        x = os.path.expanduser
        self.home = os.path.normpath(x(e.get("SIGNAL_AGENT_HOME") or "~/.signal-agent"))
        self.data = x(e.get("SIGNAL_AGENT_DATA") or self.home + "-data")
        self.state = x(e.get("SW_STATE_DIR") or "~/.local/state/signal-worker")
        self.ro = x(e.get("SW_RO_DIR") or "~/.signal-worker-ro")
        self.unit_dir = x(e.get("SAS_SYSTEMD_USER_DIR") or "~/.config/systemd/user")
        self.log_dir = e.get("SW_DEPLOY_LOG_DIR") or self.data
        self.tmp_root = e.get("SW_DEPLOY_TMP") or "/var/tmp"
        self.status = os.path.join(self.state, "status.json")
        self.leader = os.path.join(self.state, "leader.json")
        self.worker_log = os.path.join(self.data, "worker.log")
        self.events = os.path.join(self.data, "tasks", "events")
        self.running = os.path.join(self.data, "tasks", "running")
        self.runs = os.path.join(self.state, "runs")
        self.deploys = os.path.join(self.state, "deploys.jsonl")
        self.tests_cache = os.path.join(self.state, "deploy-tests")
        self.lock = os.path.join(self.home, "deploy.lock")
        self.unit_file = os.path.join(self.unit_dir, release.UNIT_NAME)
        # B9.9: the agent's session (session/launch.sh's state dir) and its start command
        self.session_state = x(e.get("SAS_STATE_DIR") or "~/.local/state/signal-agent-session")
        self.session_fp = os.path.join(self.session_state, "session-fingerprint.json")
        self.bin_dir = x(e.get("SIGNAL_AGENT_BIN_DIR") or "~/bin")
        self.relaunch_ready = os.path.join(self.data, "relaunch-ready")
        # B9.12: the installed config, its record, and the shared source --config installs from
        self.config = os.path.join(self.home, "config.json")
        self.applied = os.path.join(self.home, "config.applied")
        self.srv = (e.get("SAS_SRV_CONFIG") or "").rstrip("/")          # off unless named
        self.backups = os.path.join(self.state, "state-backups")

    def rel(self, sha12):
        return os.path.join(release.releases_dir(self.home), sha12)


class LogTail:
    """worker.log (JSON lines) from a byte offset taken before the action under watch."""

    def __init__(self, path):
        self.path = path
        try:
            self.offset = os.path.getsize(path)
        except OSError:
            self.offset = 0

    def events(self, name=None):
        out = []
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.offset)
                data = fh.read()
        except OSError:
            return out
        for ln in data.decode("utf-8", "replace").splitlines():
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            if isinstance(ev, dict) and (name is None or ev.get("event") == name):
                out.append(ev)
        return out


# ------------------------------------------------------------------------------------------ the deploy

class Deploy:
    def __init__(self, args, host=None, paths=None, builder=None, out=None, renderer=None):
        self.a = args
        self.host = host or Host()
        self.p = paths or Paths()
        self.builder = builder or release.build
        self.renderer = renderer or release.render_config    # B9.12: settings per (release, config)
        self.conf_dirs = {}                                   # release dir -> settings dir chosen for the gates
        self.out = out or (lambda m: print(m, flush=True))
        self.execute = bool(getattr(args, "execute", False))
        self.poll = _env_f("SW_DEPLOY_POLL_SECONDS", 2)
        self.green_s = _env_f("SW_DEPLOY_GREEN_SECONDS", 60)
        self.defer_s = _env_f("SW_HANDOVER_DEFER_SECONDS", 600)
        self.py = os.environ.get("SAS_PYTHON") or ("/usr/bin/python3" if os.path.exists("/usr/bin/python3")
                                                  else sys.executable)
        self.lines, self.tmp, self.lock_fh = [], None, None
        self.rec = {"user": getpass.getuser(), "dry_run": not self.execute}
        if getattr(args, "via", None):
            self.rec["via"] = args.via

    # ---------------------------------------------------------------- output
    def say(self, msg):
        self.lines.append(msg)
        self.out(msg)

    def step(self, n, label, ok=True, detail=""):
        self.say(f"[{n}/{STEPS}] {label} {'ok' if ok else 'FAIL'}" + (f": {detail}" if detail else ""))

    def refuse(self, n, label, why):
        self.step(n, label, False, why)
        raise Refused(why)

    # ---------------------------------------------------------------- small helpers
    def tmpdir(self):
        """Our own temp dir under the tmp root, with a .keep-until (never shared, never read back from a file)."""
        if not self.tmp:
            prefix = f"{getpass.getuser()}-workerdeploy-{time.strftime('%Y%m%d')}-"
            self.tmp = tempfile.mkdtemp(prefix=prefix, dir=self.p.tmp_root)
            os.chmod(self.tmp, 0o700)                # never setgid, never shared
            with open(os.path.join(self.tmp, ".keep-until"), "w", encoding="utf-8") as fh:
                fh.write(f"{iso(self.host.time() + 86400)[:10]}\nworker-deploy gates and dry-run build\n"
                         f"{getpass.getuser()}\n")
        return self.tmp

    def cleanup(self):
        t, self.tmp = self.tmp, None
        prefix = os.path.join(os.path.realpath(self.p.tmp_root), f"{getpass.getuser()}-workerdeploy-")
        if t and os.path.realpath(t).startswith(prefix) and not os.path.islink(t):
            release._writable(t)
            shutil.rmtree(t, ignore_errors=True)
        if self.lock_fh:
            self.lock_fh.close()
            self.lock_fh = None

    def take_lock(self):
        os.makedirs(self.p.home, exist_ok=True)
        self.lock_fh = open(self.p.lock, "a")
        try:
            fcntl.flock(self.lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock_fh.close()
            self.lock_fh = None
            raise Refused(f"another worker-deploy holds {self.p.lock}")

    def gate_env(self, rel_dir):
        env = dict(os.environ)
        conf = self.conf_dirs.get(rel_dir) or cfgrender.conf_dir(self.p.home, rel_dir, self.p.config)
        env.update(SW_CONF_DIR=conf, SW_RELEASE=os.path.basename(rel_dir),
                   SW_RELEASE_DIR=rel_dir, PYTHONDONTWRITEBYTECODE="1", SIGNAL_AGENT_HOME=self.p.home,
                   SIGNAL_AGENT_DATA=self.p.data, SW_STATE_DIR=self.p.state)
        return env

    def show(self, prop):
        r = self.host.systemctl("show", "-p", prop, "--value", UNIT, timeout=15)
        return (r.stdout or "").strip() if r.returncode == 0 else ""

    def alive(self, pid, start):
        return bool(pid) and self.host.proc_start(pid) is not None and \
            (start is None or self.host.proc_start(pid) == start)

    def git(self, repo, *args):
        return self.host.run(["git", "-C", repo, *args], timeout=60)

    # ---------------------------------------------------------------- the leader
    def leader(self):
        """{"kind": none|pre-b9|b9|mismatch, ...}: who leads now, every source cross-checked."""
        st, ld = read_json(self.p.status) or {}, read_json(self.p.leader)
        try:
            main = int(self.show("MainPID") or 0)
        except ValueError:
            main = 0
        info = {"status": st, "leader": ld, "main_pid": main, "active": self.show("ActiveState"),
                "epoch": (ld or {}).get("epoch") if isinstance((ld or {}).get("epoch"), int) else 0}
        spid = st.get("pid") if isinstance(st.get("pid"), int) else None
        s_alive = bool(spid) and self.alive(spid, st.get("proc_start"))
        if not main and not s_alive:
            return dict(info, kind="none")
        if "leader_epoch" not in st or not ld:
            return dict(info, kind="pre-b9", pid=spid or main)
        pid, start = ld.get("pid"), ld.get("start")
        why = []
        if not (spid == pid == main):
            why.append(f"pids disagree: status.json {spid}, leader.json {pid}, {UNIT} MainPID {main}")
        live = self.host.proc_start(pid) if pid else None
        if live is None or live != start or live != st.get("proc_start"):
            why.append(f"start times disagree: /proc {live}, leader.json {start}, status.json {st.get('proc_start')}")
        if st.get("leader_epoch") != ld.get("epoch"):
            why.append(f"epochs disagree: status.json {st.get('leader_epoch')}, leader.json {ld.get('epoch')}")
        if why:
            return dict(info, kind="mismatch", why="; ".join(why), pid=pid)
        return dict(info, kind="b9", pid=pid, start=start, release=ld.get("release"))

    def running_tasks(self):
        try:
            return sorted(n for n in os.listdir(self.p.running) if not n.startswith("."))
        except OSError:
            return []

    def bootstrap_text(self):
        return ("a pre-B9 dispatcher runs (no leader epoch). It has no SIGUSR1 handler, so it is never signalled. "
                "Switch once with the bootstrap: at an idle moment (tasks/running empty) run "
                f"`systemctl --user stop {UNIT}` (the SIGTERM drain with wrap-up), then "
                "`./worker-deploy --bootstrap <ref>` (dry run) and `./worker-deploy --bootstrap <ref> --execute`")

    # ---------------------------------------------------------------- the unit's environment (B9.13)
    def own_env(self):
        """worker-deploy's own effective values of unitenv.KEYS: the dirs it reads and the names it expects."""
        return {"SIGNAL_AGENT_HOME": self.p.home, "SIGNAL_AGENT_DATA": self.p.data, "SW_STATE_DIR": self.p.state,
                "SW_RO_DIR": self.p.ro, "SW_UNIT_PREFIX": UNIT_PREFIX, "SW_HANDOVER_DEFER_SECONDS": self.defer_s}

    def unit_env_check(self, n, label, bootstrap=False):
        """Refuse when the unit (file plus drop-ins; for the bootstrap, the unit it is about to write plus the
        drop-ins already there) would start the dispatcher with other dirs, unit prefix or handover wait than
        worker-deploy's own: it would watch the wrong status.json/leader.json/worker.log, or time the handover
        wrongly. Refusing is safer than writing a drop-in (A-B9.13-4)."""
        try:
            text = release.render_unit(self.p.home, data=self.p.data) if bootstrap else None
            env, src, notes, files = unitenv.unit_env(self.p.unit_file, text=text, home=os.path.expanduser("~"))
        except (OSError, UnicodeDecodeError, release.ReleaseError) as e:
            self.refuse(n, label, f"cannot read the unit's environment ({self.p.unit_file}): {e}")
        for x in notes:
            self.say(f"      note: unit env: {x}")
        unit_home = env.get("HOME") or os.path.expanduser("~")
        diffs = unitenv.differences(unitenv.effective(env, unit_home), self.own_env())
        if diffs:
            where = (f"the unit worker-deploy is about to write ({self.p.unit_file})" if bootstrap else
                     f"{self.p.unit_file}") + (f" plus {len(files) - 1} drop-in(s)" if len(files) > 1 else "")
            parts = []
            for k, uv, ov in diffs:
                how = f"set in {src[k]}" if k in src and env.get(k) else "unset there: start.sh's default"
                parts.append(f"{k} is {uv!r} for the unit ({how}) but {ov!r} for worker-deploy")
            fix = ("Fix: run worker-deploy with the unit's values (e.g. `" + " ".join(f"{k}={uv}" for k, uv, _ in diffs)
                   + " ./worker-deploy ...`), or, when the unit is the one that is wrong, change its Environment= "
                   f"(or a drop-in in {self.p.unit_file}.d/) and `systemctl --user daemon-reload`; the running "
                   "dispatcher keeps its environment until it next starts")
            self.refuse(n, label, f"the unit's environment differs from worker-deploy's ({where}): "
                        + "; ".join(parts) + ". " + fix)
        self.say(f"      unit env: {', '.join(unitenv.KEYS)} agree"
                 + (f" ({len(files) - 1} drop-in(s))" if len(files) > 1 else ""))

    # ---------------------------------------------------------------- gates
    def g0(self, n):
        mem = self.host.mem_available_gib()
        need = _env_f("SW_DEPLOY_MIN_MEM_GIB", 2)
        if mem is not None and mem < need:
            self.refuse(n, "machine load", f"MemAvailable {mem:.1f} GiB < {need:g} GiB")
        load, cores = self.host.load1(), self.host.nproc()
        if load > 2 * cores:
            self.refuse(n, "machine load", f"load {load:.1f} > 2 x {cores} cores")
        where = self.p.home
        while not os.path.isdir(where) and os.path.dirname(where) != where:
            where = os.path.dirname(where)
        hf = self.host.free_gib(where)
        hneed = _env_f("SW_DEPLOY_MIN_HOME_GIB", 2)
        if hf < hneed:
            self.refuse(n, "machine load", f"{hf:.1f} GiB free for {self.p.home} < {hneed:g} GiB")
        tidy = os.environ.get("SW_VARTMP_TIDY") or "none"      # a disk-space checker (path to its cli), off by default
        if tidy != "none":
            if not os.path.isfile(tidy):
                self.refuse(n, "machine load", f"vartmp-tidy not found at {tidy} (SW_VARTMP_TIDY=none skips it)")
            cmd = [shutil.which("bun") or os.path.expanduser("~/.bun/bin/bun"), tidy, "check"] \
                if tidy.endswith(".ts") else [tidy, "check"]
            r = self.host.run(cmd, timeout=120)
            if r.returncode != 0:
                self.refuse(n, "machine load", "vartmp-tidy check failed: "
                            + ((r.stdout or "") + (r.stderr or "")).strip()[-200:])
        return f"mem {mem if mem is None else round(mem, 1)} GiB, load {load:.1f}/{cores}, home {hf:.0f} GiB free"

    def usermgr(self, n, code_dir):
        p = os.path.join(code_dir, "worker", "usermgr.py")
        if not os.path.isfile(p):
            p = os.path.join(REPO, "worker", "usermgr.py")
        r = self.host.run([self.py, "-I", p, "--json"], timeout=60)
        try:
            res = json.loads(r.stdout)
        except ValueError:
            res = {"ok": False, "reason": (r.stderr or r.stdout or "").strip()[:300] or f"exit {r.returncode}"}
        if r.returncode != 0 or not res.get("ok"):
            self.refuse(n, "user manager", f"{res.get('reason')}. Fix: `systemctl --user reset-failed`, then find "
                        "what keeps failing (`systemctl --user list-units --state=failed`), and run again")
        self.step(n, "user manager", True, res.get("reason") or "")

    def gate_check(self, n, rel_dir, config=None):
        r = self.host.run([self.py, "-I", os.path.join(rel_dir, "worker", "dispatch.py"), "--check"]
                          + (["--config", config] if config else []), timeout=120, env=self.gate_env(rel_dir))
        try:
            rep = json.loads(r.stdout)
        except ValueError:
            rep = {}
        if r.returncode != 0 or not rep.get("ok"):
            probs = "; ".join(rep.get("problems") or []) or (r.stderr or r.stdout or "").strip()[-300:]
            self.refuse(n, "G2 dispatch.py --check", probs or f"exit {r.returncode}")
        mig = len(rep.get("migrations") or [])
        self.step(n, "G2 dispatch.py --check", True, f"{mig} migration(s), {len(rep.get('notes') or [])} note(s)")

    def gate_shadow(self, n, rel_dir, old_dir):
        if getattr(self.a, "no_shadow", False):
            self.step(n, "G3 shadow pass", True, "skipped (--no-shadow)")
            return
        tmp = self.tmpdir()
        r = self.host.run([self.py, "-I", os.path.join(rel_dir, "worker", "dispatch.py"), "--shadow",
                           os.path.join(tmp, "shadow-new")], timeout=300, env=self.gate_env(rel_dir))
        try:
            new = json.loads(r.stdout)
        except ValueError:
            new = {}
        if r.returncode != 0 or not new.get("ok"):
            self.refuse(n, "G3 shadow pass", str(new.get("error") or (r.stderr or "").strip()[-300:]
                                                 or f"exit {r.returncode}"))
        detail = f"{len(new.get('stub_calls') or [])} stub call(s), {len(new.get('refused') or [])} refusal(s)"
        od = os.path.join(old_dir or "", "worker", "dispatch.py")
        try:
            with open(od, encoding="utf-8") as fh:
                has_old = bool(old_dir) and "--shadow-pass" in fh.read()
        except OSError:
            has_old = False
        if has_old:                                   # A-B9.7-4: information only
            self.shadow_compare(old_dir, new, tmp)
        else:
            self.rec["shadow_diff"] = {"skipped": "no old release with a shadow pass"}
        self.step(n, "G3 shadow pass", True, detail)

    def ranges_file(self, rel_dir, name):
        """The read ranges of a release as a file, or "legacy" when it has no statefmt.py."""
        p = os.path.join(rel_dir or "", "worker", "statefmt.py")
        if not rel_dir or not os.path.isfile(p):
            return "legacy"
        r = self.host.run([self.py, "-I", p, "ranges"], timeout=60)
        if r.returncode != 0:
            raise Refused(f"{p} ranges failed: {(r.stderr or r.stdout or '').strip()[:200]}")
        f = os.path.join(self.tmpdir(), name)
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(r.stdout)
        return f

    def shadow_compare(self, old_dir, new, tmp):
        """B9.13 (A-B9.7-4): blue's own shadow pass, run by its own code in a subprocess (bounded), compared with
        green's as data only (shadow_diff, below): no release's code is imported into worker-deploy. Warn-only:
        a difference, or any error getting one, is a WARN line and a `shadow_diff` field in deploys.jsonl."""
        old12 = os.path.basename(old_dir)
        try:
            r = self.host.run([self.py, "-I", os.path.join(old_dir, "worker", "dispatch.py"), "--shadow",
                               os.path.join(tmp, "shadow-old")], timeout=300, env=self.gate_env(old_dir))
            try:
                old = json.loads(r.stdout or "")
            except ValueError:
                old = None
            if r.returncode != 0 or not isinstance(old, dict) or not old.get("ok"):
                why = (isinstance(old, dict) and old.get("error")) or (r.stderr or "").strip()[-200:] \
                    or f"exit {r.returncode}"
                raise RuntimeError(f"{old12}'s shadow pass failed: {why}")
            diff = shadow_diff(old, new)
        except Exception as e:                        # never fail the gate over the comparison
            self.rec["shadow_diff"] = {"against": old12, "error": str(e)[:300]}
            self.say(f"WARN shadow: no comparison with {old12} ({str(e)[:160]})")
            return
        self.rec["shadow_diff"] = {"against": old12, "n": len(diff), "diff": diff[:SHADOW_DIFF_KEEP]}
        if diff:
            self.say(f"WARN shadow: {len(diff)} difference(s) from {old12}'s pass (information only, A-B9.7-4)")
            for x in diff[:SHADOW_DIFF_KEEP]:
                self.say(f"      shadow diff: {x}")
            if len(diff) > SHADOW_DIFF_KEEP:
                self.say(f"      shadow diff: ... {len(diff) - SHADOW_DIFF_KEEP} more")
        else:
            self.say(f"      shadow: no difference from {old12}'s pass")

    def gate_compat(self, n, new_dir, old_dir):
        label = "G4 statefmt can-read both ways"
        try:
            old_ranges = self.ranges_file(old_dir, "old-ranges.json")
            new_ranges = self.ranges_file(new_dir, "new-ranges.json")
        except Refused as e:
            self.refuse(n, label, str(e))
        dirs = ["--state-dir", self.p.state, "--data-dir", self.p.data]
        checks = [("rollback", new_dir, old_ranges)]
        if old_dir and os.path.isfile(os.path.join(old_dir, "worker", "statefmt.py")):
            checks.append(("forward", old_dir, new_ranges))
        for what, rel_dir, ranges_ in checks:
            r = self.host.run([self.py, "-I", os.path.join(rel_dir, "worker", "statefmt.py"), "can-read",
                               "--old-ranges", ranges_] + dirs, timeout=120)
            if r.returncode != 0:
                bad = [ln for ln in (r.stdout or "").splitlines() if ln and not ln.startswith("note:")]
                self.refuse(n, label, f"{what}: " + ("; ".join(bad)[-400:] or (r.stderr or "").strip()[-300:]
                                                       or f"exit {r.returncode}"))
        self.step(n, label, True, " and ".join(w for w, _, _ in checks) + (" (old release: legacy ranges)"
                                                                             if old_ranges == "legacy" else ""))

    def gate_tests(self, n, repo, sha):
        sha12 = sha[:12]
        mark = os.path.join(self.p.tests_cache, sha12 + ".passed")
        if getattr(self.a, "skip_tests", False):
            self.step(n, "G1 tests", True, "skipped (--skip-tests)")
            return
        if os.path.isfile(mark):
            self.step(n, "G1 tests", True, f"cached ({mark})")
            return
        tmp = self.tmpdir()
        src = os.path.join(tmp, "g1")
        r = self.host.run(["git", "clone", "--quiet", "--shared", "--no-checkout", repo, src], timeout=300)
        if r.returncode == 0:
            r = self.git(src, "checkout", "--quiet", "--detach", sha)
        if r.returncode != 0:
            self.refuse(n, "G1 tests", f"could not check out {sha12} for the tests: {(r.stderr or '').strip()[:200]}")
        pys = [p for p in (os.environ.get("SW_DEPLOY_PYTHONS") or ("/usr/bin/python3" + (f":{UV311}" if UV311 else ""))).split(":")
               if p and os.path.exists(p)]
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", TMPDIR=tmp)
        for py in pys:
            r = self.host.run(["nice", "-n", "10", py, "-m", "unittest", "discover", "-s", "tests"], timeout=3600,
                              env=env, cwd=src)
            if r.returncode != 0:
                tail = (r.stderr or "").strip().splitlines()[-3:]
                self.refuse(n, "G1 tests", f"{py}: " + " | ".join(tail))
        if self.execute:
            os.makedirs(self.p.tests_cache, mode=0o750, exist_ok=True)
            with open(mark, "w", encoding="utf-8") as fh:
                fh.write(f"{iso(self.host.time())} {' '.join(pys)}\n")
        self.step(n, "G1 tests", True, f"{len(pys)} interpreter(s)")

    # ---------------------------------------------------------------- build
    def build(self, n, repo, sha, ref):
        """The release dir to gate: the real one (--execute), else an existing one, else a throwaway build."""
        sha12 = sha[:12]
        if release.read_release(self.p.rel(sha12)):
            self.step(n, f"build releases/{sha12}", True, "already built")
            return self.p.rel(sha12)
        if self.execute:
            try:
                d = self.builder(repo, sha, home=self.p.home, ro=self.p.ro, log=lambda m: None)
            except (release.ReleaseError, OSError, subprocess.SubprocessError) as e:
                self.refuse(n, f"build releases/{sha12}", str(e))
            self.step(n, f"build releases/{sha12}", True, d)
            return d
        th = os.path.join(self.tmpdir(), "home")        # dry run: a throwaway home with the config copies
        os.makedirs(th)
        for f in ("config.json", "config.applied"):
            if os.path.isfile(os.path.join(self.p.home, f)):
                shutil.copy2(os.path.join(self.p.home, f), os.path.join(th, f))
        env = dict(os.environ, SIGNAL_AGENT_HOME=th, SW_RO_DIR=os.path.join(self.tmp, "ro"))
        try:
            d = self.builder(repo, sha, home=th, ro=os.path.join(self.tmp, "ro"), env=env, log=lambda m: None)
        except (release.ReleaseError, OSError, subprocess.SubprocessError) as e:
            self.refuse(n, f"build releases/{sha12}", str(e))
        self.step(n, f"build releases/{sha12}", True, f"dry run: built in {d}")
        return d

    # ---------------------------------------------------------------- the cutover
    def wait(self, seconds, fn):
        """Poll fn() until it returns non-None or `seconds` pass; returns its value or None."""
        end = self.host.monotonic() + seconds
        while True:
            v = fn()
            if v is not None:
                return v
            if self.host.monotonic() >= end:
                return None
            self.host.sleep(self.poll)

    def handover(self, ld, tail):
        """SIGUSR1 to a B9 leader, then wait for its exit. ("handover", ids) or (cause, detail)."""
        pid, start = ld["pid"], ld["start"]
        if ld["kind"] != "b9":                        # belt and braces: never signal anything else
            return "refused", "not a B9 leader"
        try:
            self.host.kill(pid, signal.SIGUSR1)
        except ProcessLookupError:                    # B9.12: it handed over on its own (ConfigStale) and is gone
            pass

        def gone():
            if tail.events("handover-refused") or tail.events("handover-write-failed"):
                return "refused"
            return "exited" if not self.alive(pid, start) else None
        res = self.wait(self.defer_s + 60, gone)
        if res is None:
            return "timeout", f"pid {pid} still runs after {self.defer_s + 60:g} s"
        if res == "refused":
            ev = (tail.events("handover-refused") or tail.events("handover-write-failed"))[-1]
            return "refused", f"busy {ev.get('busy') or ev.get('error')}"
        stop = [e for e in tail.events("dispatcher-stop") if e.get("pid") == pid]
        reason = stop[-1].get("reason") if stop else None
        if reason != "handover":
            return "exited", f"pid {pid} exited with reason {reason or 'unknown (no dispatcher-stop line)'}"
        ho = [e for e in tail.events("handover") if e.get("epoch") == ld["epoch"]]
        return "handover", (ho[-1].get("ids") if ho else []) or []

    def exit78_cause(self, tail):
        for ev in reversed(tail.events()):
            if ev.get("event") in EXIT_78_CAUSES:
                return f"{ev['event']}: {str(ev.get('error') or ev.get('cgroup') or '')[:200]}".rstrip(": ")
        return "exit 78, cause not in worker.log"

    def wait_leader(self, sha12, epoch, tail):
        """The unit's next leader runs `sha12` at `epoch`. (True, info) or (False, why)."""
        def check():
            ld, st = read_json(self.p.leader) or {}, read_json(self.p.status) or {}
            e = ld.get("epoch") if isinstance(ld.get("epoch"), int) else 0
            if e > epoch:
                return False, f"leader epoch {e}, expected {epoch}: the new dispatcher restarted"
            if e == epoch:
                if ld.get("release") != sha12:
                    return False, f"leader epoch {e} runs {ld.get('release')}, expected {sha12}"
                try:
                    main = int(self.show("MainPID") or 0)
                except ValueError:
                    main = 0
                if st.get("leader_epoch") == e and st.get("release") == sha12 and st.get("pid") == ld.get("pid") \
                        == main and self.alive(main, ld.get("start")):
                    return True, {"pid": main, "start": ld.get("start"), "epoch": e}
            active, code = self.show("ActiveState"), self.show("ExecMainStatus")
            if active == "failed" or (active == "inactive" and code == "78"):
                if code == "78" or tail.events("refused-outside-unit") or tail.events("state-version-refused"):
                    return False, "exit 78: " + self.exit78_cause(tail)
                return False, f"{UNIT} failed (exit status {code or '?'})"
            return None
        res = self.wait(self.green_s, check)
        return res if res is not None else (False, f"no leader on {sha12} at epoch {epoch} within {self.green_s:g} s")

    def probation(self, sha12, g, handed, tail):
        """(True, adopted, builds) or (False, why)."""
        secs = getattr(self.a, "probation", None)
        secs = _env_f("SW_DEPLOY_PROBATION", 600) if secs is None else float(secs)
        end = self.host.monotonic() + secs
        while True:
            ld, st = read_json(self.p.leader) or {}, read_json(self.p.status) or {}
            if ld.get("epoch") != g["epoch"] or ld.get("pid") != g["pid"] or not self.alive(g["pid"], g["start"]):
                return False, f"the new dispatcher restarted or died (leader epoch {ld.get('epoch')}, pid " \
                              f"{ld.get('pid')}; was {g['epoch']}, {g['pid']})", None
            age = self.host.time() - (parse_iso(st.get("updated_at")) or 0)
            if age > 60:
                return False, f"heartbeat {age:.0f} s old", None
            nad = tail.events("handover-not-adopted")
            if nad:
                return False, f"handover-not-adopted: {nad[-1].get('ids')}", None
            if self.host.monotonic() >= end:
                break
            self.host.sleep(min(max(self.poll, 1), max(end - self.host.monotonic(), 0.01)))
        if not [e for e in tail.events("leader") if e.get("epoch") == g["epoch"]]:
            return False, "no `leader` line for the new epoch in worker.log", None
        adopted = set()
        for e in tail.events("adopted"):
            if e.get("epoch") == g["epoch"]:
                adopted |= set(map(str, e.get("ids") or []))
        missing = sorted(set(map(str, handed)) - adopted)
        if missing:
            return False, f"handed over but not adopted: {', '.join(missing)}", None
        return True, sorted(adopted), len(tail.events("build-adopted"))

    def start_unit(self):
        self.host.systemctl("reset-failed", UNIT, timeout=30)
        r = self.host.systemctl("start", UNIT, timeout=60)
        return r.returncode == 0, (r.stderr or "").strip()[:200]

    def roll_back(self, old12, new12, why, undo=None):
        """After green started (or failed to): flip back and make the old release lead again. Signals only a
        dispatcher that leader.json shows is the new release's leader and that is the unit's MainPID. `undo`
        (B9.12 --config: put the old config back) replaces the flip when the release stays the same."""
        self.say(f"      rolling back to {old12}: {why}")
        tail = LogTail(self.p.worker_log)             # fresh: green's own exit lines are not the rollback's
        try:
            if undo:
                undo()
            else:
                release.switch("previous", self.p.home, log=lambda m: None)
        except (release.ReleaseError, OSError) as e:
            return False, f"could not flip back: {e}"
        ldj = read_json(self.p.leader) or {}
        epoch = (ldj.get("epoch") if isinstance(ldj.get("epoch"), int) else 0) + 1
        try:
            main = int(self.show("MainPID") or 0)
        except ValueError:
            main = 0
        pid, start = ldj.get("pid"), ldj.get("start")
        if main and pid == main and ldj.get("release") == new12 and self.alive(pid, start):
            res, detail = self.handover({"kind": "b9", "pid": pid, "start": start, "epoch": ldj.get("epoch")}, tail)
            if res != "handover":
                return False, f"the new dispatcher did not hand back ({res}: {detail})"
        elif main:
            return False, f"{UNIT} runs pid {main}, which leader.json does not name as {new12}'s leader: not signalled"
        else:
            ok, err = self.start_unit()
            if not ok:
                return False, f"systemctl --user start {UNIT} failed: {err}"
        ok, info = self.wait_leader(old12, epoch, tail)
        return ok, (f"{old12} leads again at epoch {epoch}" if ok else info)

    def cutover(self, old12, new12, ld, first_n=9):
        """Steps 9-11. Returns (exit status, summary)."""
        tail = LogTail(self.p.worker_log)
        cur = release.current(self.p.home)
        if ld["kind"] == "b9" and ld.get("release") and cur != ld["release"] and \
                release.read_release(self.p.rel(ld["release"])):
            release.switch(ld["release"], self.p.home, log=lambda m: None)    # the leader's, so `previous` is right
            self.say(f"      current named {cur} but the leader runs {ld['release']}: re-pointed current first")
        release.switch(new12, self.p.home, log=lambda m: None)
        epoch = (ld.get("epoch") or 0) + 1
        handed = []
        if ld["kind"] == "b9":
            res, detail = self.handover(ld, tail)
            if res in ("refused", "timeout"):
                release.switch("previous", self.p.home, log=lambda m: None)
                self.step(10, f"flip {old12} -> {new12}, handover pid {ld['pid']}", False,
                          f"{res}: {detail}; flipped back, the old dispatcher keeps running")
                return ROLLED_BACK, f"handover {res}"
            if res == "exited":
                self.step(10, f"flip {old12} -> {new12}, handover pid {ld['pid']}", False, detail)
                ok, info = self.roll_back(old12, new12, detail)
                return (ROLLED_BACK if ok else NEEDS_HUMAN), f"blue exited without a handover; {info}"
            handed = detail
            self.step(10, f"flip {old12} -> {new12}, handover pid {ld['pid']}", True,
                      f"{len(handed)} task(s) handed over")
        else:
            ok, err = self.start_unit()
            self.step(10, f"flip {old12 or '(none)'} -> {new12}, start {UNIT}", ok, err)
            if not ok:
                if old12:
                    release.switch("previous", self.p.home, log=lambda m: None)
                return NEEDS_HUMAN, f"could not start {UNIT}: {err}"
        ok, info = self.wait_leader(new12, epoch, tail)
        if ok:
            pok, adopted, builds = self.probation(new12, info, handed, tail)
            if pok:
                self.rec.update(adopted=adopted, builds_adopted=builds, epoch=epoch)
                self.step(11, f"green {new12} epoch {epoch}, probation", True,
                          f"pid {info['pid']}, {len(adopted)} task(s) adopted, {builds} build(s) adopted")
                return OK, f"{len(adopted)} running task(s) adopted"
            info = adopted
        self.step(11, f"green {new12} epoch {epoch}", False, info)
        if not old12:
            return NEEDS_HUMAN, info
        rok, rinfo = self.roll_back(old12, new12, info)
        self.say(f"      rollback: {'ok' if rok else 'FAILED'}: {rinfo}")
        return (ROLLED_BACK if rok else NEEDS_HUMAN), f"{info}; rollback {'ok' if rok else 'FAILED: ' + rinfo}"

    # ---------------------------------------------------------------- after
    def event(self, text):
        os.makedirs(self.p.events, mode=0o750, exist_ok=True)
        eid = "E" + time.strftime("%Y%m%d%H%M%S", time.gmtime(self.host.time())) + "-" + os.urandom(3).hex()
        tmp = os.path.join(self.p.events, f".{eid}.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"id": eid, "kind": "deploy", "at": iso(self.host.time()), "text": text}, fh)
        os.replace(tmp, os.path.join(self.p.events, eid + ".json"))
        return os.path.join(self.p.events, eid + ".json")

    def record(self, text):
        """DEPLOY event, deploys.jsonl, the scratch log section (each best effort: a warning, never a failure)."""
        self.rec["at"] = iso(self.host.time())
        for what, fn in (("event", lambda: self.event(text)), ("deploys.jsonl", self._jsonl), ("log", self._md)):
            try:
                fn()
            except OSError as e:
                self.say(f"      warning: could not write the {what}: {e}")

    def _jsonl(self):
        os.makedirs(self.p.state, mode=0o750, exist_ok=True)
        with open(self.p.deploys, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(self.rec, sort_keys=True) + "\n")

    def _md(self):
        if not os.path.isdir(self.p.log_dir):
            return
        day = time.strftime("%Y-%m-%d", time.gmtime(self.host.time()))
        path = os.path.join(self.p.log_dir, f"{day}-worker-deploy-log.md")
        new = not os.path.exists(path)
        with open(path, "a", encoding="utf-8") as fh:
            if new:
                fh.write(f"# The agent deploy log, {day}\n")
            fh.write(f"\n## {self.rec['at']} worker-deploy {self.rec.get('kind')} {self.rec.get('from') or '-'} -> "
                     f"{self.rec.get('to') or '-'}: {self.rec.get('result')} ({self.rec['user']})\n\n")
            for ln in self.lines:
                fh.write(f"    {ln}\n")

    def keep_set(self):
        keep = {release.current(self.p.home), release.previous(self.p.home), (read_json(self.p.leader) or {}).get("release")}
        try:
            for n in os.listdir(self.p.runs):
                if n.endswith(".run.json"):
                    keep.add((read_json(os.path.join(self.p.runs, n)) or {}).get("release"))
        except OSError:
            pass
        names = {n for n in os.listdir(release.releases_dir(self.p.home)) if release.SHA12.fullmatch(n)}
        for u in self.units():
            r = self.host.systemctl("show", "-p", "ExecStart", "-p", "Environment", "--value", u["unit"], timeout=15)
            keep |= {n for n in names if n in (r.stdout or "")}
        return {k for k in keep if k}

    def gc(self):
        rels = release.releases_dir(self.p.home)
        try:
            names = [n for n in os.listdir(rels) if release.SHA12.fullmatch(n)]
        except OSError:
            return []
        keep_n = int(_env_f("SW_DEPLOY_KEEP", 5))
        by_age = sorted(names, key=lambda n: (release.read_release(os.path.join(rels, n)) or {}).get("built_at") or "",
                        reverse=True)
        keep = set(by_age[:keep_n]) | self.keep_set()
        gone = []
        for n in sorted(set(names) - keep):
            release.remove_tree(os.path.join(rels, n))
            release.remove_tree(release.ro_code_dir(n, self.p.ro))
            for d in release.config_renders(n, self.p.home):     # B9.12: its per-config settings
                release.remove_tree(d)
            gone.append(n)
        return gone

    def units(self):
        r = self.host.systemctl("list-units", f"{UNIT_PREFIX}wktask-*", f"{UNIT_PREFIX}wkbuild-*", "--all", "--plain", "--no-legend", timeout=30)
        out = []
        for ln in (r.stdout or "").splitlines():
            f = ln.split(None, 4)
            if f and f[0].startswith((f"{UNIT_PREFIX}wktask-", f"{UNIT_PREFIX}wkbuild-")):
                out.append({"unit": f[0], "load": f[1] if len(f) > 1 else "", "active": f[2] if len(f) > 2 else "",
                            "sub": f[3] if len(f) > 3 else ""})
        return out

    # ---------------------------------------------------------------- The agent's session (B9.9)
    def live_session(self, st=None):
        """The running session's fingerprint: status.json `session` (the dispatcher's heartbeat), else
        session-fingerprint.json itself (launch.sh writes it before exec). None when unknown."""
        s = (st if st is not None else read_json(self.p.status) or {}).get("session")
        if isinstance(s, dict) and s.get("fingerprint"):
            return s
        f = read_json(self.p.session_fp)
        return f if f and f.get("fingerprint") else None

    def fingerprint_of(self, rel_dir):
        """`bash <rel>/session/launch.sh --fingerprint`: (the JSON, why not)."""
        r = self.host.run(["bash", os.path.join(rel_dir, "session", "launch.sh"), "--fingerprint"], timeout=120,
                          env=self.gate_env(rel_dir))
        if r.returncode != 0:
            return None, ((r.stderr or "").strip().splitlines() or [f"exit {r.returncode}"])[-1][:200]
        try:
            d = json.loads((r.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None, "unreadable --fingerprint output"
        return (d, "") if isinstance(d, dict) and d.get("fingerprint") else (None, "no fingerprint in the output")

    def session_gate(self, n, new_dir, st, kind):
        """Step 8: the session fingerprint of the running session vs the new release's, and the new release's
        first prompt against the pin. Returns the relaunch need: True, False or None (unknown)."""
        label = "session fingerprint and first prompt"
        launch = os.path.join(new_dir, "session", "launch.sh")
        live = self.live_session(st)
        new, why = self.fingerprint_of(new_dir)
        diff = []
        if new is None:
            relaunch, detail = None, f"relaunch need unknown (the new release's fingerprint: {why})"
        elif kind == "bootstrap":
            relaunch, detail = True, "relaunch needed (the session's hooks move to current/)"
        elif live is None:
            relaunch, detail = None, "relaunch need unknown (no fingerprint of the running session)"
        else:
            diff = [k for k in ("settings", "mcp", "prompt", "cmd") if k in live and live.get(k) != new.get(k)]
            relaunch = live["fingerprint"] != new["fingerprint"]
            detail = (f"relaunch needed ({', '.join(diff) or 'fingerprint'} changed)" if relaunch
                      else "no relaunch (fingerprint unchanged)")
        approved = new.get("prompt_approved") if new else None
        self.rec["relaunch"] = relaunch
        if getattr(self.a, "from_bot", False) and (relaunch is not False or approved is not True):
            self.refuse(n, label, "a bot deploy may not change the first prompt or need a session relaunch "
                        f"({detail}; first prompt {'approved' if approved else 'not approved'}); deploy it as the agent user")
        if approved is False:
            ph = (new.get("prompt") or "")[:12]
            cmd = f"bash {launch} --approve-prompt --keep-previous"
            if kind == "rollback":
                detail += f"; first prompt {ph} not approved: approve it before the next launch (`{cmd}`)"
            elif not self.host.isatty():
                self.refuse(n, label, f"the new first prompt ({ph}) is not approved and there is no terminal to "
                            f"approve it on; as the agent user on a terminal: `{cmd}`, then run worker-deploy again")
            elif not self.execute:
                detail += f"; first prompt {ph} not approved yet (the --execute run shows it and asks first)"
            else:
                self.say(f"      the new first prompt ({ph}) is not approved: running `{cmd}` (the y/N is yours)")
                self.host.run_interactive(["bash", launch, "--approve-prompt", "--keep-previous"])
                again, _ = self.fingerprint_of(new_dir)
                if not again or again.get("prompt_approved") is not True:
                    self.refuse(n, label, "the new first prompt was not approved; nothing changed")
                detail += f"; first prompt {ph} approved now"
        elif approved is None and new is not None:
            detail += "; no first prompt rendered (no config.json?)"
        self.step(n, label, True, detail)
        return relaunch

    def relaunch_text(self, relaunch):
        return {True: "session relaunch needed: `worker-deploy --relaunch --execute`",
                None: "session relaunch need unknown: `worker-deploy --relaunch --execute` to be sure",
                False: "no relaunch"}[relaunch]

    # ---------------------------------------------------------------- commands
    def confirm(self, what):
        if getattr(self.a, "yes", False):
            return True
        if not self.host.isatty():
            raise Refused(f"{what}: no terminal to ask on; pass --yes")
        return self.host.ask(what + "?")

    def deploy(self):
        a, n1 = self.a, "lock, resolve, fast-forward, load"
        repo = os.path.realpath(a.repo or REPO)
        if self.execute:
            self.take_lock()
        try:
            sha = release.resolve(repo, a.ref)
        except release.ReleaseError as e:
            self.refuse(1, n1, str(e))
        new12 = sha[:12]
        ld = self.leader()
        if ld["kind"] == "pre-b9":
            self.refuse(1, n1, self.bootstrap_text())
        if ld["kind"] == "mismatch":
            self.refuse(1, n1, f"the leader is ambiguous ({ld['why']}); look before deploying")
        if not os.path.isfile(self.p.unit_file):      # a transient unit has no Restart=: nothing would start green
            self.refuse(1, n1, f"no persistent unit ({self.p.unit_file}): run the bootstrap first "
                        "(`./worker-deploy --bootstrap <ref>`)")
        old12 = ld.get("release") if ld["kind"] == "b9" else release.current(self.p.home)
        old_dir = self.p.rel(old12) if old12 and release.read_release(self.p.rel(old12)) else None
        if old12 == new12:
            self.refuse(1, n1, f"{new12} already leads")
        old_sha = (release.read_release(old_dir) or {}).get("sha") if old_dir else None
        if old_sha and not a.allow_non_ff:
            r = self.git(repo, "merge-base", "--is-ancestor", old_sha, sha)
            if r.returncode != 0:
                self.refuse(1, n1, f"{new12} does not fast-forward {old12} (--allow-non-ff to deploy it anyway)")
        self.rec.update(kind="deploy", ref=a.ref, sha=sha, to=new12, **{"from": old12})
        self.unit_env_check(1, n1)
        self.step(1, n1, True, f"{a.ref} = {new12}, from {old12 or '(none)'}; " + self.g0(1))
        self.usermgr(2, old_dir or repo)
        new_dir = self.build(3, repo, sha, a.ref)
        self.ensure_render(3, new_dir)
        self.gate_tests(4, repo, sha)
        self.gate_check(5, new_dir)
        self.gate_shadow(6, new_dir, old_dir)
        self.gate_compat(7, new_dir, old_dir)
        relaunch = self.session_gate(8, new_dir, ld.get("status"), "deploy")
        return self.finish(old12, new12, relaunch, f"harness {old12 or '(none)'} -> {new12} ({a.ref})")

    def rollback(self):
        if self.execute:
            self.take_lock()
        n1 = "lock, previous release, load"
        ld = self.leader()
        if ld["kind"] in ("pre-b9", "mismatch"):
            self.refuse(1, n1, self.bootstrap_text() if ld["kind"] == "pre-b9" else ld["why"])
        if not os.path.isfile(self.p.unit_file):
            self.refuse(1, n1, f"no persistent unit ({self.p.unit_file}): nothing to roll back")
        old12 = ld.get("release") if ld["kind"] == "b9" else release.current(self.p.home)
        cur, prev = release.current(self.p.home), release.previous(self.p.home)
        new12 = prev if cur == old12 else cur         # after an interrupted deploy, current may already be back
        if not new12 or new12 == old12 or not release.read_release(self.p.rel(new12)):
            self.refuse(1, n1, f"no release to roll back to (current {cur}, previous {prev}, leader {old12})")
        self.rec.update(kind="rollback", to=new12, **{"from": old12})
        if getattr(self.a, "restore_state", None):
            return self.restore_state(old12, new12, ld, n1)
        self.unit_env_check(1, n1)
        self.step(1, n1, True, f"{old12} -> {new12}; " + self.g0(1))
        old_dir, new_dir = self.p.rel(old12) if old12 else None, self.p.rel(new12)
        self.usermgr(2, old_dir or new_dir)
        self.step(3, "build", True, "not needed (already built)")
        self.ensure_render(3, new_dir)
        self.step(4, "G1 tests", True, "not needed (passed before)")
        self.gate_check(5, new_dir)
        self.step(6, "G3 shadow pass", True, "not needed for a rollback")
        self.gate_compat(7, new_dir, old_dir)
        relaunch = self.session_gate(8, new_dir, ld.get("status"), "rollback")
        return self.finish(old12, new12, relaunch, f"rollback harness {old12} -> {new12}")

    def finish(self, old12, new12, relaunch, what):
        ld = self.leader()                            # again: the tests may have taken minutes
        if ld["kind"] == "pre-b9":
            self.refuse(9, "leader", self.bootstrap_text())
        if ld["kind"] == "mismatch":
            self.refuse(9, "leader", ld["why"])
        if ld["kind"] == "b9" and ld.get("release") != old12:
            self.refuse(9, "leader", f"the leader changed to {ld.get('release')} while gating; run again")
        self.step(9, "leader", True, f"pid {ld['pid']}, epoch {ld['epoch']}, release {ld.get('release')}"
                  if ld["kind"] == "b9" else f"no dispatcher runs: the unit is started on {new12}")
        if not self.execute:
            self.say(f"dry run: nothing flipped or signalled. To do it: add --execute")
            return OK
        if not self.confirm(f"cut over {what}"):
            raise Refused("not confirmed")
        rc, summary = self.cutover(old12, new12, ld)
        self.rec.update(result={OK: "ok", ROLLED_BACK: "rolled-back"}.get(rc, "needs-human"), reason=summary)
        if rc == OK:
            self.say(f"      {self.relaunch_text(relaunch)}")
            text = (f"DEPLOY ok: {what}, {summary}, {self.relaunch_text(relaunch).split(':')[0]}. "
                    "Undo: worker-deploy --rollback --execute")
        elif rc == ROLLED_BACK:
            text = f"DEPLOY FAILED, rolled back: {what}: {summary}"
        else:
            text = f"DEPLOY FAILED, needs the owner: {what}: {summary}"
        try:
            gone = self.gc() if rc == OK else []
        except OSError as e:
            gone = []
            self.say(f"      warning: release GC: {e}")
        self.step(12, "event, log, GC", True, f"{len(gone)} old release(s) removed" + (f" ({', '.join(gone)})"
                                                                                       if gone else ""))
        self.record(text)
        self.say(text)
        return rc

    def bootstrap(self):
        """Once: from the pre-B9 transient unit to the persistent unit and the release layout."""
        a, n1 = self.a, "bootstrap: lock, resolve, no dispatcher, load"
        repo = os.path.realpath(a.repo or REPO)
        if self.execute:
            self.take_lock()
        try:
            sha = release.resolve(repo, a.bootstrap)
        except release.ReleaseError as e:
            self.refuse(1, n1, str(e))
        new12 = sha[:12]
        ld = self.leader()
        if ld["kind"] == "b9":
            self.refuse(1, n1, f"a B9 dispatcher leads already (epoch {ld['epoch']}): use `worker-deploy {a.bootstrap}`")
        if ld["kind"] != "none":
            busy = self.running_tasks()
            if self.execute and a.stop_old and not busy:
                self.say(f"      stopping the pre-B9 dispatcher: systemctl --user stop {UNIT} (tasks/running is empty)")
                r = self.host.systemctl("stop", UNIT, timeout=600)
                ld = self.leader()
                if r.returncode != 0 or ld["kind"] != "none":
                    self.refuse(1, n1, f"the old dispatcher did not stop: {(r.stderr or '').strip()[:200]}")
            else:
                self.refuse(1, n1, "a dispatcher runs (pid {}). Drain it first, at an idle moment: "
                            "`systemctl --user stop {}` (SIGTERM: the drain with wrap-up; never SIGUSR1){}"
                            .format(ld.get("pid") or ld.get("main_pid"), UNIT,
                                    f"; tasks/running has {len(busy)}: {', '.join(busy[:5])}" if busy else
                                    "; or add --stop-old to let worker-deploy do it while tasks/running is empty"))
        st = ld.get("status") or {}
        old_dir = st.get("harness_dir") if st.get("harness_dir") and os.path.isdir(st.get("harness_dir")) else None
        old_sha = st.get("harness_commit") if re.fullmatch(r"[0-9a-f]{40}", str(st.get("harness_commit"))) else None
        if old_sha and not a.allow_non_ff and self.git(repo, "merge-base", "--is-ancestor", old_sha, sha).returncode:
            self.refuse(1, n1, f"{new12} does not fast-forward the deployed {old_sha[:12]} (--allow-non-ff to go on)")
        self.rec.update(kind="bootstrap", ref=a.bootstrap, sha=sha, to=new12,
                        **{"from": (st.get("harness_commit") or "")[:12] or None})
        self.unit_env_check(1, n1, bootstrap=True)
        self.step(1, n1, True, f"{a.bootstrap} = {new12}, no dispatcher runs; " + self.g0(1))
        self.usermgr(2, repo)
        new_dir = self.build(3, repo, sha, a.bootstrap)
        self.gate_tests(4, repo, sha)
        self.gate_check(5, new_dir)
        self.gate_shadow(6, new_dir, None)
        self.gate_compat(7, new_dir, old_dir)
        self.session_gate(8, new_dir, st, "bootstrap")
        if os.path.exists(self.p.unit_file):
            self.say(f"      note: {self.p.unit_file} exists already; it is rewritten")
        self.step(9, "leader", True, "none (bootstrap)")
        if not self.execute:
            self.say("dry run: nothing written, linked or started. To do it: add --execute")
            return OK
        if not self.confirm(f"bootstrap the release layout on {new12}"):
            raise Refused("not confirmed")
        q = lambda m: None                            # noqa: E731
        release.switch(new12, self.p.home, log=q)
        release.link_scripts(self.p.home, log=q)
        release.write_dispatcher(self.p.home, log=q)
        release.write_unit(self.p.home, self.p.unit_dir, log=q, data=self.p.data)
        try:                                          # B9.9: signal-agent-start runs current/session/launch.sh
            self.say(f"      {release.write_start_command(self.p.home, self.p.bin_dir, log=q)} now runs "
                     "current/session/launch.sh")
        except OSError as e:
            self.say(f"      warning: could not rewrite signal-agent-start ({e}); run `./install.sh --start-command` "
                     "from the source checkout after the bootstrap")
        try:                                          # B9.10: the supervisor runs current/'s code from now on
            if release.write_supervisor_unit(self.p.home, self.p.unit_dir, data=self.p.data, log=q):
                self.say("      the supervisor's service now runs current/worker/supervisor.py")
        except (release.ReleaseError, OSError) as e:
            self.say(f"      warning: could not re-render the supervisor's service ({e}); run "
                     "`./install.sh --supervisor` from the source checkout after the bootstrap")
        r = self.host.systemctl("daemon-reload", timeout=60)
        if r.returncode != 0:
            self.rec.update(result="needs-human", reason="daemon-reload failed")
            self.record(f"DEPLOY FAILED, needs the owner: bootstrap {new12}: daemon-reload failed")
            return NEEDS_HUMAN
        old_epoch = ld.get("epoch") or 0
        rc, summary = self.cutover(None, new12, dict(ld, kind="none", epoch=old_epoch))
        self.rec.update(result="ok" if rc == OK else "needs-human", reason=summary)
        if rc == OK:
            self.say(f"      {self.relaunch_text(True)}")
            text = f"DEPLOY ok: bootstrap, harness {new12} ({a.bootstrap}) runs from the release layout; " \
                   f"session relaunch needed"
        else:
            text = f"DEPLOY FAILED, needs the owner: bootstrap {new12}: {summary}"
            self.say(f"      the way back (by hand): `systemctl --user stop {UNIT}; rm "
                     f"{self.p.unit_file}; systemctl --user daemon-reload`, then from the deployed checkout "
                     "`./install.sh && worker/start.sh --systemd` (the flat scripts are in pre-releases/)")
        self.step(12, "event, log", True)
        self.record(text)
        self.say(text)
        return rc

    # ---------------------------------------------------------------- B9.12: config per (release, config)
    def ensure_render(self, n, rel_dir):
        """The release's settings for the INSTALLED config.json, before it may lead: its own rendered/worker when
        it was built with that config, an existing per-config render, else a new one (`--execute`: into
        <home>/rendered/<sha12>-<cfg12>/; a dry run: into its temp dir, for the gates only). Without this a
        release built against an older config would start on stale settings and stop with ConfigStale."""
        if not os.path.isfile(self.p.config):
            return
        dg = cfgrender.digest(self.p.config) or ""
        m = cfgrender.matching(self.p.home, rel_dir, self.p.config)
        if m:
            self.conf_dirs[rel_dir] = m
            if m != os.path.join(rel_dir, "rendered", "worker"):
                self.say(f"      settings: rendered for the installed config {dg[:12]} ({m})")
            return
        home = self.p.home if self.execute else os.path.join(self.tmpdir(), "render-home")
        try:
            d = self.renderer(rel_dir, self.p.config, home=home, commit=self.applied().get("commit"),
                              log=lambda m: None)
        except (release.ReleaseError, OSError, subprocess.SubprocessError) as e:
            self.refuse(n, "settings for the installed config", str(e))
        self.conf_dirs[rel_dir] = d
        self.say(f"      settings: {os.path.basename(rel_dir)} re-rendered for the installed config {dg[:12]}"
                 + ("" if self.execute else " (dry run: in a temp dir)") + f": {d}")

    def applied(self):
        """config.applied (session/srvconfig.sh's format): {"commit", "sha256", ...}; {} when unreadable."""
        out = {}
        try:
            with open(self.p.applied, encoding="utf-8") as fh:
                for ln in fh:
                    k, _, v = ln.strip().partition(" ")
                    if k in ("commit", "source", "applied", "sha256"):
                        out[k] = v
        except OSError:
            pass
        if not re.fullmatch(r"[0-9a-f]{40}", out.get("commit", "")):
            out.pop("commit", None)
        return out

    def srv_git(self, *args):
        srv = self.p.srv
        return self.host.run(["git", "-C", srv, "-c", f"safe.directory={srv}", *args], timeout=60)

    def write_atomic(self, path, data, mode=0o640):
        tmp = f"{path}.tmp.{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)

    def install_config(self, cand, commit):
        """config.json from the candidate (0640, rename(2)), then config.applied as srvconfig.sh writes it."""
        with open(cand, "rb") as fh:
            data = fh.read()
        self.write_atomic(self.p.config, data)
        rec = (f"commit {commit}\nsource {self.p.srv}\napplied {iso(self.host.time())} by {getpass.getuser()}\n"
               f"sha256 {hashlib.sha256(data).hexdigest()}\n")
        self.write_atomic(self.p.applied, rec.encode())

    def save_config(self):
        """The installed config.json and config.applied as bytes (None when absent), to put back on a failure; a
        copy of the config also goes to config.json.previous (0640) for a human."""
        saved = {}
        for k, path in (("config", self.p.config), ("applied", self.p.applied)):
            try:
                with open(path, "rb") as fh:
                    saved[k] = fh.read()
            except FileNotFoundError:
                saved[k] = None
        if saved["config"] is not None:
            self.write_atomic(self.p.config + ".previous", saved["config"])
        return saved

    def restore_config(self, saved):
        for k, path in (("config", self.p.config), ("applied", self.p.applied)):
            if saved[k] is None:
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
            else:
                self.write_atomic(path, saved[k])
        self.say("      the previous config.json and config.applied are back")

    def config(self):
        """B9.12 `--config [<commit>]` (design Q6): config.json from the shared source's commit, validated by the
        running release's own `--check --config`, rendered for that release into rendered/<sha12>-<cfg12>/,
        installed with config.applied, then a handover to the same release (tasks keep the settings they
        started with), probation, and the old config back on a failure."""
        a, n1 = self.a, "lock, config commit, sign-off, load"
        if self.execute:
            self.take_lock()
        srv = self.p.srv
        if not srv or srv == "none":
            self.refuse(1, n1, "the shared config source is turned off (SAS_SRV_CONFIG); nothing to install from")
        r = self.srv_git("rev-parse", "--verify", "--quiet", f"{a.config}^{{commit}}")
        commit = (r.stdout or "").strip()
        if r.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", commit):
            self.refuse(1, n1, f"{a.config} does not name a commit in {srv}")
        r = self.srv_git("status", "--porcelain")
        if r.returncode != 0 or (r.stdout or "").strip():
            self.refuse(1, n1, f"{srv} has uncommitted changes (or is not a git repo); commit them with "
                        f"`git -C {srv} commit -s` and run again")
        last = self.applied().get("commit")
        if last and last != commit and self.srv_git("merge-base", "--is-ancestor", last, commit).returncode == 0:
            rng, one = [f"{last}..{commit}"], []
        else:
            rng, one = [commit], ["-n", "1"]
        r = self.srv_git("log", *one, "--format=%h %s%x1f%(trailers:key=Signed-off-by,valueonly,separator=%x2c)",
                         *rng, "--")
        gaps = [ln.split("\x1f")[0] for ln in (r.stdout or "").splitlines() if "\x1f" in ln and not ln.split("\x1f")[1]]
        if r.returncode != 0 or gaps:
            self.refuse(1, n1, "commits without a Signed-off-by: line: " + ("; ".join(gaps) or "git log failed")
                        + f". Amend them with -s in {srv} and run again")
        r = self.srv_git("show", f"{commit}:config.json")
        try:
            body = json.loads(r.stdout or "") if r.returncode == 0 else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            self.refuse(1, n1, f"{commit[:12]} has no config.json that is a JSON object")
        cand = os.path.join(self.tmpdir(), f"config-{commit[:12]}.json")
        self.write_atomic(cand, r.stdout.encode("utf-8"), mode=0o600)
        ld = self.leader()
        if ld["kind"] == "pre-b9":
            self.refuse(1, n1, self.bootstrap_text())
        if ld["kind"] == "mismatch":
            self.refuse(1, n1, f"the leader is ambiguous ({ld['why']}); look before deploying")
        if not os.path.isfile(self.p.unit_file):
            self.refuse(1, n1, f"no persistent unit ({self.p.unit_file}): run the bootstrap first; before it, "
                        "`./install.sh --apply-config` is the way")
        rel12 = ld.get("release") if ld["kind"] == "b9" else release.current(self.p.home)
        rel_dir = self.p.rel(rel12) if rel12 else None
        if not rel_dir or not release.read_release(rel_dir):
            self.refuse(1, n1, f"no release leads or is current ({rel12}): run the bootstrap first")
        new_dg, old_dg = cfgrender.digest(cand), cfgrender.digest(self.p.config)
        self.rec.update(kind="config", release=rel12, config=commit, to=commit[:12],
                        **{"from": (last or "")[:12] or None})
        self.unit_env_check(1, n1)
        self.step(1, n1, True, f"{a.config} = {commit[:12]} (installed: {(last or 'unknown')[:12]}), release "
                  f"{rel12}; " + self.g0(1))
        try:
            with open(self.p.config, encoding="utf-8") as fh:
                old = json.load(fh)
        except (OSError, ValueError):
            old = {}
        keys = sorted(k for k in set(old) | set(body) if old.get(k) != body.get(k)) if isinstance(old, dict) else []
        if new_dg == old_dg and cfgrender.matching(self.p.home, rel_dir, self.p.config) and \
                (ld["kind"] != "b9" or ld.get("release") == rel12):
            self.say(f"      the installed config.json already has {commit[:12]}'s content: nothing to hand over")
            if self.execute and last != commit:
                self.install_config(cand, commit)
                self.say(f"      recorded {commit[:12]} in {self.p.applied}")
            self.rec.update(result="ok", reason="unchanged")
            if self.execute:
                self.record(f"DEPLOY ok: config {commit[:12]} (unchanged content), release {rel12}")
            return OK
        self.say("      changed top-level keys: " + (", ".join(keys) or "(none: formatting only)"))
        if self.host.isatty() and not getattr(a, "from_bot", False):      # values: the terminal only, never a log
            import difflib
            self.out("".join(difflib.unified_diff(json.dumps(old, indent=2, sort_keys=True).splitlines(True),
                                                  json.dumps(body, indent=2, sort_keys=True).splitlines(True),
                                                  "installed", commit[:12])).rstrip("\n"))
        self.usermgr(2, rel_dir)
        home = self.p.home if self.execute else os.path.join(self.tmpdir(), "render-home")
        label = f"render {rel12} for config {new_dg[:12]}"
        try:
            conf = self.renderer(rel_dir, cand, home=home, commit=commit, log=lambda m: None)
        except (release.ReleaseError, OSError, subprocess.SubprocessError) as e:
            self.refuse(3, label, str(e))
        self.conf_dirs[rel_dir] = conf
        self.step(3, label, True, conf + ("" if self.execute else " (dry run: a temp dir)"))
        self.step(4, "G1 tests", True, "not needed (config only: the release is unchanged)")
        self.gate_check(5, rel_dir, config=cand)
        self.step(6, "G3 shadow pass", True, "not run for a config change")
        self.step(7, "G4 statefmt", True, f"not needed (the same release, {rel12}, before and after)")
        self.step(8, "session fingerprint", True, "checked after the install (the session reads the installed config)")
        ld = self.leader()
        if ld["kind"] in ("pre-b9", "mismatch") or (ld["kind"] == "b9" and ld.get("release") != rel12):
            self.refuse(9, "leader", ld.get("why") or f"the leader changed ({ld['kind']} {ld.get('release')}); run again")
        self.step(9, "leader", True, f"pid {ld['pid']}, epoch {ld['epoch']}, release {rel12}" if ld["kind"] == "b9"
                  else "no dispatcher runs: config installed, nothing started")
        if not self.execute:
            self.say("dry run: nothing installed, rendered in place or signalled. To do it: add --execute")
            return OK
        if not self.confirm(f"install config {commit[:12]} and hand over to {rel12} again"):
            raise Refused("not confirmed")
        rc, summary = self.cutover_config(rel12, ld, cand, commit)
        self.rec.update(result={OK: "ok", ROLLED_BACK: "rolled-back"}.get(rc, "needs-human"), reason=summary)
        what = f"config {(last or 'unknown')[:12]} -> {commit[:12]} on {rel12}"
        relaunch = self.config_session(rel_dir) if rc == OK else None
        if rc == OK:
            text = f"DEPLOY ok: {what}, {summary}, {self.relaunch_text(relaunch).split(':')[0]}. Undo: worker-deploy " \
                   f"--config {(last or '<previous commit>')[:12]} --execute"
        elif rc == ROLLED_BACK:
            text = f"DEPLOY FAILED, rolled back: {what}: {summary}"
        else:
            text = f"DEPLOY FAILED, needs the owner: {what}: {summary}"
        self.step(12, "event, log", True)
        self.record(text)
        self.say(text)
        return rc

    def cutover_config(self, rel12, ld, cand, commit):
        """Steps 10-11 of --config. Returns (exit status, summary)."""
        tail = LogTail(self.p.worker_log)
        saved = self.save_config()
        undo = lambda: self.restore_config(saved)    # noqa: E731
        self.install_config(cand, commit)
        if ld["kind"] != "b9":
            self.step(10, "install config", True, f"no dispatcher runs: the next start of {UNIT} uses it")
            return OK, "installed (no dispatcher runs)"
        epoch = (ld.get("epoch") or 0) + 1
        label = f"install config {commit[:12]}, handover pid {ld['pid']}"
        res, detail = self.handover(ld, tail)
        if res in ("refused", "timeout"):
            undo()
            self.step(10, label, False, f"{res}: {detail}; the dispatcher keeps running on the old config")
            return ROLLED_BACK, f"handover {res}"
        if res == "exited":
            self.step(10, label, False, detail)
            ok, info = self.roll_back(rel12, rel12, detail, undo=undo)
            return (ROLLED_BACK if ok else NEEDS_HUMAN), f"the dispatcher exited without a handover; {info}"
        self.step(10, label, True, f"{len(detail)} task(s) handed over")
        ok, info = self.wait_leader(rel12, epoch, tail)
        if ok:
            pok, adopted, builds = self.probation(rel12, info, detail, tail)
            if pok:
                self.rec.update(adopted=adopted, builds_adopted=builds, epoch=epoch)
                self.step(11, f"{rel12} epoch {epoch} on the new config, probation", True,
                          f"pid {info['pid']}, {len(adopted)} task(s) adopted")
                return OK, f"{len(adopted)} running task(s) adopted"
            info = adopted
        self.step(11, f"{rel12} epoch {epoch} on the new config", False, info)
        rok, rinfo = self.roll_back(rel12, rel12, info, undo=undo)
        self.say(f"      rollback: {'ok' if rok else 'FAILED'}: {rinfo}")
        return (ROLLED_BACK if rok else NEEDS_HUMAN), f"{info}; rollback {'ok' if rok else 'FAILED: ' + rinfo}"

    def config_session(self, rel_dir):
        """After a config install: does the agent's session need a relaunch (it renders from the installed config),
        and is the first prompt still approved? On a terminal the approval runs here; otherwise it is printed."""
        new, why = self.fingerprint_of(rel_dir)
        live = self.live_session()
        relaunch = None if not new or not live else live.get("fingerprint") != new.get("fingerprint")
        self.rec["relaunch"] = relaunch
        self.say(f"      session: {self.relaunch_text(relaunch)}" + (f" ({why})" if not new else ""))
        if new and new.get("prompt_approved") is False:
            launch = os.path.join(rel_dir, "session", "launch.sh")
            cmd = f"bash {launch} --approve-prompt --keep-previous"
            if self.host.isatty():
                self.say(f"      the first prompt changed with the config: running `{cmd}` (the y/N is yours)")
                self.host.run_interactive(["bash", launch, "--approve-prompt", "--keep-previous"])
            else:
                self.say(f"      the first prompt changed with the config and is not approved: before the next launch, "
                         f"as the agent user on a terminal: `{cmd}`")
        return relaunch

    # ---------------------------------------------------------------- B9.12: --rollback --restore-state <epoch>
    def backup_files(self, bdir):
        """[(root, rel)] of the regular files under <bdir>/state and <bdir>/data (statefmt.migrate's layout).
        Refused: a symlink, anything but a regular file or dir, a name with '..'."""
        out = []
        for root in ("state", "data"):
            base = os.path.join(bdir, root)
            if not os.path.isdir(base):
                continue
            for d, dirs, files in os.walk(base):
                for x in dirs + files:
                    p = os.path.join(d, x)
                    if os.path.islink(p) or not (os.path.isdir(p) or os.path.isfile(p)):
                        raise Refused(f"{p} is not a regular file or dir: restore it by hand")
                for f in files:
                    rel = os.path.relpath(os.path.join(d, f), base)
                    if rel.startswith("..") or os.path.isabs(rel):
                        raise Refused(f"{rel}: outside {base}")
                    out.append((root, rel))
        return sorted(out)

    def unreadable(self, rel_dir):
        """[problem] the release's own statefmt.py finds in the live state (`scan`), None for a legacy release."""
        p = os.path.join(rel_dir, "worker", "statefmt.py")
        if not os.path.isfile(p):
            return None
        r = self.host.run([self.py, "-I", p, "scan", "--state-dir", self.p.state, "--data-dir", self.p.data],
                          timeout=120)
        try:
            doc = json.loads(r.stdout or "")
        except ValueError:
            doc = None
        if r.returncode != 0 or not isinstance(doc, dict):
            return [f"statefmt.py scan failed: {(r.stderr or r.stdout or '').strip()[-200:]}"]
        return [f"{x[0]} ({x[1]}) version {x[2]}" if isinstance(x, list) and len(x) == 3 else str(x)
                for x in doc.get("unreadable") or []]

    def restore_state(self, old12, new12, ld, n1):
        """Design Q5: the previous release cannot read the state (a contract change got through, or a migration
        went wrong): stop the unit (only while tasks/running is empty), copy state-backups/<epoch>/ back over the
        live files (each live file kept in state-backups/pre-restore-<now>/ first), check the previous release
        reads all of it and passes G2, then flip and start it. A failed check puts the live files back and
        starts the release that ran."""
        n1 = n1.replace("previous release", "previous release, state backup")
        epoch = str(self.a.restore_state)
        if not re.fullmatch(r"[0-9]{1,12}", epoch):
            self.refuse(1, n1, f"--restore-state {epoch!r}: an epoch is the number of a dir in {self.p.backups}")
        bdir = os.path.join(self.p.backups, epoch)
        if not os.path.isdir(bdir) or os.path.islink(bdir):
            have = sorted(x for x in os.listdir(self.p.backups) if x.isdigit()) if os.path.isdir(self.p.backups) else []
            self.refuse(1, n1, f"no backup {bdir} (there: {', '.join(have[-5:]) or 'none'})")
        try:
            files = self.backup_files(bdir)
        except Refused as e:
            self.refuse(1, n1, str(e))
        if not files:
            self.refuse(1, n1, f"{bdir} holds no state files")
        busy = self.running_tasks()
        if busy:
            self.refuse(1, n1, f"tasks/running has {len(busy)} ({', '.join(busy[:5])}): restoring state stops the "
                        "dispatcher, so it waits for an idle moment; run it again then")
        self.rec.update(kind="restore-state", backup=epoch)
        self.unit_env_check(1, n1)
        self.step(1, n1, True, f"{old12} -> {new12}, {len(files)} file(s) from state-backups/{epoch}; " + self.g0(1))
        old_dir, new_dir = self.p.rel(old12) if old12 else None, self.p.rel(new12)
        self.usermgr(2, old_dir or new_dir)
        self.step(3, "build", True, "not needed (already built)")
        self.ensure_render(3, new_dir)
        self.step(4, "G1 tests", True, "not needed (passed before)")
        now = self.unreadable(new_dir)
        self.step(5, "G2 dispatch.py --check", True, "after the restore (the state is what it checks)")
        self.step(6, "G3 shadow pass", True, "not needed for a rollback")
        self.step(7, f"G4 {new12} reads the state", True,
                  "legacy release: no versions to check" if now is None else
                  f"now: {len(now)} file(s) it cannot read" + (f" ({'; '.join(now[:3])})" if now else "")
                  + "; checked again after the restore")
        relaunch = self.session_gate(8, new_dir, ld.get("status"), "rollback")
        ld = self.leader()
        if ld["kind"] in ("pre-b9", "mismatch") or (ld["kind"] == "b9" and ld.get("release") != old12):
            self.refuse(9, "leader", ld.get("why") or f"the leader changed to {ld.get('release')}; run again")
        self.step(9, "leader", True, f"pid {ld['pid']}, epoch {ld['epoch']}, release {old12}; it is stopped, not "
                  "handed over" if ld["kind"] == "b9" else "no dispatcher runs")
        for root, rel in files[:20]:
            self.say(f"      restore {root}/{rel}")
        if len(files) > 20:
            self.say(f"      ... {len(files) - 20} more")
        if not self.execute:
            self.say("dry run: nothing stopped, copied or flipped. To do it: add --execute")
            return OK
        if not self.confirm(f"stop {UNIT}, restore state-backups/{epoch} and start {new12}"):
            raise Refused("not confirmed")
        rc, summary = self.restore_cutover(old12, new12, ld, bdir, files)
        self.rec.update(result={OK: "ok", ROLLED_BACK: "rolled-back"}.get(rc, "needs-human"), reason=summary)
        what = f"rollback harness {old12} -> {new12} with state-backups/{epoch}"
        if rc == OK:
            self.say(f"      {self.relaunch_text(relaunch)}")
            text = f"DEPLOY ok: {what}, {summary}, {self.relaunch_text(relaunch).split(':')[0]}"
        elif rc == ROLLED_BACK:
            text = f"DEPLOY FAILED, rolled back: {what}: {summary}"
        else:
            text = f"DEPLOY FAILED, needs the owner: {what}: {summary}"
        self.step(12, "event, log", True)
        self.record(text)
        self.say(text)
        return rc

    def restore_cutover(self, old12, new12, ld, bdir, files):
        roots = {"state": self.p.state, "data": self.p.data}
        tail = LogTail(self.p.worker_log)
        epoch = (ld.get("epoch") or 0) + 1
        if ld["kind"] == "b9":
            r = self.host.systemctl("stop", UNIT, timeout=600)
            gone = self.wait(60, lambda: True if not self.alive(ld["pid"], ld["start"]) else None)
            if r.returncode != 0 or not gone:
                return NEEDS_HUMAN, f"{UNIT} did not stop: {(r.stderr or '').strip()[:200] or 'still running'}"
        kept = os.path.join(self.p.backups, f"pre-restore-{int(self.host.time())}")
        done = []                                      # (live path, kept copy or None)
        try:
            for root, rel in files:
                dst = os.path.join(roots[root], rel)
                keep = None
                if os.path.lexists(dst):
                    keep = os.path.join(kept, root, rel)
                    os.makedirs(os.path.dirname(keep), mode=0o750, exist_ok=True)
                    shutil.copy2(dst, keep)
                os.makedirs(os.path.dirname(dst), mode=0o750, exist_ok=True)
                shutil.copy2(os.path.join(bdir, root, rel), dst + ".restore.tmp")
                os.replace(dst + ".restore.tmp", dst)
                done.append((dst, keep))
        except OSError as e:
            return self.restore_undo(done, old12, epoch, tail, f"copy failed: {e}")
        self.step(10, f"stop {UNIT}, restore {len(done)} file(s)", True, f"the live ones kept in {kept}")
        bad = self.unreadable(self.p.rel(new12))
        if bad:
            return self.restore_undo(done, old12, epoch, tail, f"{new12} still cannot read: {'; '.join(bad[:3])}")
        try:
            self.gate_check(10, self.p.rel(new12))
        except Refused as e:
            return self.restore_undo(done, old12, epoch, tail, f"G2 after the restore: {e}")
        release.switch(new12, self.p.home, log=lambda m: None)
        ok, err = self.start_unit()
        if not ok:
            return NEEDS_HUMAN, f"could not start {UNIT} on {new12}: {err}"
        ok, info = self.wait_leader(new12, epoch, tail)
        if ok:
            pok, adopted, _b = self.probation(new12, info, [], tail)
            if pok:
                self.rec.update(epoch=epoch)
                self.step(11, f"{new12} epoch {epoch} on the restored state, probation", True, f"pid {info['pid']}")
                return OK, f"{len(files)} state file(s) restored"
            info = adopted
        self.step(11, f"{new12} epoch {epoch}", False, info)
        return NEEDS_HUMAN, f"{info}; the restored state stays (the live files are in {kept}); look before " \
                            f"starting {old12} again (`worker-deploy --rollback`)"

    def restore_undo(self, done, old12, epoch, tail, why):
        """Put back the live files the restore replaced, then start the release that ran (nothing flipped)."""
        self.step(10, "restore", False, why)
        for dst, keep in reversed(done):
            try:
                if keep:
                    shutil.copy2(keep, dst + ".restore.tmp")
                    os.replace(dst + ".restore.tmp", dst)
                else:
                    os.remove(dst)
            except OSError as e:
                return NEEDS_HUMAN, f"{why}; and putting {dst} back failed: {e}"
        ok, err = self.start_unit()
        if not ok:
            return NEEDS_HUMAN, f"{why}; the live files are back but {UNIT} did not start: {err}"
        ok, info = self.wait_leader(old12, epoch, tail)
        return (ROLLED_BACK if ok else NEEDS_HUMAN), f"{why}; the live files are back, " + \
            (f"{old12} leads again at epoch {epoch}" if ok else info)

    def relaunch(self):
        """B9.9 `--relaunch`: a RELAUNCH event asks the session to update HANDOFF.md and write <data>/relaunch-ready;
        a bounded wait for that file; then the restart step is PRINTED (worker-deploy never restarts the session:
        herdr's `/exit` cannot be tested here, design Q7 step 4); --wait-fingerprint then waits, bounded, for the
        new launch's fingerprint and compares it with the current release's."""
        cur = release.current(self.p.home)
        if not cur or not release.read_release(self.p.rel(cur)):
            self.say(f"refused: no current release in {self.p.home} (run the bootstrap first)")
            return REFUSED
        live = self.live_session()
        want, why = self.fingerprint_of(self.p.rel(cur))
        self.say("running session: " + (f"pid {live.get('pid')}, launched {live.get('launched_at')}, release "
                                        f"{live.get('release')}" if live else "no fingerprint (launched before B9.9?)"))
        self.say(f"current release {cur}: " + (f"fingerprint {want['fingerprint'][:12]}" if want else
                                              f"no fingerprint ({why})"))
        if live and want and live["fingerprint"] == want["fingerprint"]:
            self.say("the session already runs the current release's fingerprint: no relaunch needed")
            return OK
        if want and want.get("prompt_approved") is False:
            self.say(f"refused: the current first prompt is not approved, so the new launch would refuse; as the agent user on "
                     f"a terminal: `bash {self.p.rel(cur)}/session/launch.sh --approve-prompt --keep-previous`")
            return REFUSED
        ready_s = getattr(self.a, "ready_timeout", None) or _env_f("SW_RELAUNCH_READY_SECONDS", 600)
        poll = _env_f("SW_RELAUNCH_POLL_SECONDS", 10)
        ready = self.p.relaunch_ready
        pid = (live or {}).get("pid")
        restart = (f"in the session's pane type `/exit` (or `kill -TERM {pid or '<claude pid>'}`), then run "
                   "`signal-agent-start` in the same pane")
        if not self.execute:
            self.say(f"dry run: --execute writes a RELAUNCH event (update HANDOFF.md, then write {ready}), waits up "
                     f"to {ready_s:.0f} s for it, then prints the restart step: {restart}")
            return OK
        try:
            os.remove(ready)                          # only a file written after this notice counts
        except FileNotFoundError:
            pass
        except OSError as e:
            self.say(f"      warning: could not remove the old {ready}: {e}")
        notice = self.event(f"RELAUNCH: the agent's session restarts on release {cur} shortly. Update HANDOFF.md, "
                            f"then write {ready}")
        since = os.stat(notice).st_mtime
        self.say(f"RELAUNCH event written; waiting up to {ready_s:.0f} s for {ready}")
        end = self.host.monotonic() + ready_s
        got = False
        while True:
            try:
                got = os.stat(ready).st_mtime >= since
            except OSError:
                got = False
            if got or self.host.monotonic() >= end:
                break
            self.host.sleep(poll)
        if not got:
            self.say(f"no {ready} after {ready_s:.0f} s: the session keeps running on its old settings. Restart it "
                     f"when it suits ({restart}), or run `worker-deploy --relaunch --execute` again")
            return REFUSED
        self.say(f"the session is ready ({ready}). Now, by hand: {restart}")
        if not getattr(self.a, "wait_fingerprint", False):
            return OK
        fp_s = _env_f("SW_RELAUNCH_FP_SECONDS", 900)
        self.say(f"waiting up to {fp_s:.0f} s for the new launch's fingerprint")
        end = self.host.monotonic() + fp_s
        while True:
            now = read_json(self.p.session_fp)
            if now and now.get("fingerprint") and (not live or (now.get("pid"), now.get("launched_at")) !=
                                                    (live.get("pid"), live.get("launched_at"))):
                break
            if self.host.monotonic() >= end:
                self.say(f"no new launch after {fp_s:.0f} s ({self.p.session_fp} unchanged)")
                return REFUSED
            self.host.sleep(poll)
        if want and now["fingerprint"] == want["fingerprint"]:
            self.say(f"relaunched: pid {now.get('pid')}, release {now.get('release')}, fingerprint matches the "
                     "current release")
            return OK
        self.say(f"relaunched (pid {now.get('pid')}), but its fingerprint is not the current release's: look before "
                 "relying on it")
        return REFUSED

    def status(self):
        ld = self.leader()
        st = ld.get("status") or {}
        age = self.host.time() - (parse_iso(st.get("updated_at")) or 0) if st.get("updated_at") else None
        self.say(f"leader: {ld['kind']}" + (f", pid {ld.get('pid')}, epoch {ld.get('epoch')}, release "
                                             f"{ld.get('release') or st.get('release')}" if ld["kind"] != "none" else "")
                 + (f", heartbeat {age:.0f} s ago" if age is not None else "") + (f" ({ld['why']})" if ld.get("why") else ""))
        self.say(f"unit {UNIT}: MainPID {ld['main_pid']}, {ld['active'] or 'unknown'}")
        rs = release.status(self.p.home)
        self.say(f"current {rs['current']}, previous {rs['previous']}")
        for r in rs["releases"]:
            self.say(f"  release {r['sha12']} {r['ref'] or ''} {r['built_at'] or ''}{'' if r['complete'] else ' (incomplete)'}")
        us = self.units()
        self.say(f"units: {len(us)} wktask-*/wkbuild-*")
        for u in us:
            self.say(f"  {u['unit']} {u['active']} {u['sub']}")
        try:
            with open(self.p.deploys, encoding="utf-8") as fh:
                last = fh.read().splitlines()[-5:]
        except OSError:
            last = []
        self.say(f"last {len(last)} deploy(s):")
        for ln in last:
            try:
                d = json.loads(ln)
            except ValueError:
                continue
            self.say(f"  {d.get('at')} {d.get('kind')} {d.get('from')} -> {d.get('to')}: {d.get('result')} "
                     f"({d.get('user')})")
        return OK


def parse(argv):
    ap = argparse.ArgumentParser(prog="worker-deploy", description=__doc__.split("\n")[0])
    ap.add_argument("ref", nargs="?")
    ap.add_argument("--execute", action="store_true", help="act (default: dry run)")
    ap.add_argument("--yes", action="store_true", help="do not ask before the cutover")
    ap.add_argument("--repo", help="the source repo (default: the one this tool is in)")
    ap.add_argument("--skip-tests", action="store_true", help="skip G1")
    ap.add_argument("--no-shadow", action="store_true", help="skip G3")
    ap.add_argument("--allow-non-ff", action="store_true")
    ap.add_argument("--probation", type=float, help="seconds of probation after the cutover (600)")
    ap.add_argument("--rollback", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--bootstrap", metavar="REF")
    ap.add_argument("--stop-old", action="store_true", help="--bootstrap: stop the pre-B9 unit if no task runs")
    ap.add_argument("--relaunch", action="store_true", help="ask the agent's session to get ready for a restart")
    ap.add_argument("--ready-timeout", type=float, help="--relaunch: seconds to wait for relaunch-ready (600)")
    ap.add_argument("--wait-fingerprint", action="store_true",
                    help="--relaunch: then wait (bounded) for the new launch's fingerprint")
    ap.add_argument("--config", nargs="?", const="HEAD", metavar="COMMIT",
                    help="install config.json from the shared source's COMMIT (HEAD) and hand over to the same release")
    ap.add_argument("--restore-state", metavar="EPOCH",
                    help="--rollback: first put <state dir>/state-backups/EPOCH/ back (stops the unit; idle only)")
    ap.add_argument("--run-request", metavar="JOB", help=argparse.SUPPRESS)
    ap.add_argument("--from-bot", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--via", choices=("bot", "owner"), help=argparse.SUPPRESS)
    ap.add_argument("--no-wait", action="store_true", help="as another user: file the request, do not follow it")
    a = ap.parse_args(argv)
    modes = sum(map(bool, (a.ref, a.rollback, a.status, a.bootstrap, a.run_request, a.relaunch, a.config)))
    if modes != 1:
        ap.error("give exactly one of <ref>, --rollback, --status, --bootstrap <ref>, --relaunch, --config [<commit>]"
                 + ("; code and config go one after the other: deploy the ref, then --config" if a.ref and a.config
                    else ""))
    if a.restore_state is not None and not a.rollback:
        ap.error("--restore-state goes with --rollback")
    if a.from_bot and (a.allow_non_ff or a.skip_tests or a.rollback or a.bootstrap or a.relaunch or a.config
                       or a.restore_state is not None):
        ap.error("--from-bot: fast-forward deploys only, with the tests")
    return a


# ------------------------------------------------------------------------------------------ requests (B9.10)

def owner():
    """The user that runs deploys: SW_DEPLOY_OWNER, else the owner of the agent home (no personal default)."""
    if os.environ.get("SW_DEPLOY_OWNER"):
        return os.environ["SW_DEPLOY_OWNER"]
    try:
        import pwd
        home = os.path.expanduser(os.environ.get("SIGNAL_AGENT_HOME") or "~/.signal-agent")
        return pwd.getpwuid(os.stat(home).st_uid).pw_name
    except (ImportError, KeyError, OSError):
        return whoami()


def requests_dir():
    """Where a non-owner files deploy requests: SW_DEPLOY_REQUESTS, else config.json deploy.requests_dir, else
    <agent home>-deploy-requests."""
    if os.environ.get("SW_DEPLOY_REQUESTS"):
        return os.environ["SW_DEPLOY_REQUESTS"]
    home = os.path.expanduser(os.environ.get("SIGNAL_AGENT_HOME") or "~/.signal-agent")
    try:
        with open(os.path.join(home, "config.json"), encoding="utf-8") as fh:
            v = (json.load(fh).get("deploy") or {}).get("requests_dir")
        if isinstance(v, str) and os.path.isabs(v):
            return v
    except (OSError, ValueError, AttributeError):
        pass
    return home.rstrip("/") + "-deploy-requests"


def whoami():
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return str(os.getuid())


def run_request(job_path, host=None, paths=None, builder=None, out=None):
    """The supervisor's deploy unit: the job (written by worker/deployreq.py into the state dir, which only the owner
    can write) names a sha or a rollback. Dry run first; --execute --yes only when it passed. Writes
    <job>.result.json next to the job: {"result": ok|dry-run-refused|refused|rolled-back|needs-human, ...}."""
    job = read_json(job_path) or {}
    rid, kind = str(job.get("id") or ""), job.get("kind")
    say = out or (lambda m: print(m, flush=True))
    via = "bot" if job.get("route") == "bot" else "owner"
    if kind == "deploy" and re.fullmatch(r"[0-9a-f]{40}", str(job.get("sha"))):
        argv = [job["sha"], "--repo", str(job.get("repo") or REPO), "--via", via]
        if via == "bot":
            argv.append("--from-bot")
        elif job.get("skip_tests"):
            argv.append("--skip-tests")
    elif kind == "rollback" and via == "owner":
        argv = ["--rollback", "--via", via]
    else:
        argv = None
    res = {"id": rid, "at": iso(time.time())}
    if argv is None:
        res.update(result="refused", summary="malformed job")
    else:
        say(f"== worker-deploy request {rid} ({via}): dry run")
        lines = []
        rc = main(argv, host, paths, builder, lambda m: (lines.append(m), say(m)))
        if rc != OK:
            res.update(result="dry-run-refused", summary=(lines[-1] if lines else f"exit {rc}"), rc=rc)
        else:
            say(f"== worker-deploy request {rid} ({via}): --execute")
            lines = []
            rc = main(argv + ["--execute", "--yes"], host, paths, builder, lambda m: (lines.append(m), say(m)))
            res.update(rc=rc, summary=(lines[-1] if lines else f"exit {rc}"),
                       result={OK: "ok", REFUSED: "refused", ROLLED_BACK: "rolled-back"}.get(rc, "needs-human"))
    tmp = job_path[:-5] + ".result.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(res, fh)
    os.replace(tmp, job_path[:-5] + ".result.json")
    return OK if res["result"] == "ok" else REFUSED


def file_request(a, out=None, clock=time.time, sleep=time.sleep):
    """As a user other than the owner: write the request and follow its log, bounded."""
    say = out or (lambda m: print(m, flush=True))
    sys.path.insert(0, os.path.join(REPO, "worker"))
    import deployreq                                  # noqa: E402
    d = requests_dir()
    if a.status or a.bootstrap or a.relaunch or a.config or a.restore_state is not None:
        say(f"--status, --bootstrap, --relaunch, --config and --restore-state run as {owner()} only, on a terminal "
            f"(this is {whoami()})")
        return USAGE
    if not a.execute:
        say(f"as {whoami()}, worker-deploy files a request that {owner()}'s supervisor runs (a dry run first, then "
            "the deploy). Add --execute to file it; the dry run's output comes back here")
        return OK
    if not os.path.isdir(d):
        say(f"no request dir {d}: {owner()} creates it once (docs/OPERATING.md, \"Deploy requests\")")
        return REFUSED
    try:
        rid, path = deployreq.request_cmd(d, "rollback" if a.rollback else "deploy", a.ref,
                                          skip_tests=a.skip_tests, clock=clock)
    except OSError as e:
        say(f"could not write the request in {d}: {e}")
        return REFUSED
    say(f"request {rid} filed ({path}); the supervisor picks it up within a minute")
    if a.no_wait:
        say(f"follow it: tail -f {d}/{rid}.log; the answer: {d}/{rid}.result.json")
        return OK
    log, res_p, pos = os.path.join(d, rid + ".log"), os.path.join(d, rid + ".result.json"), 0
    end = clock() + _env_f("SW_DEPLOY_REQUEST_WAIT", 5400)
    while True:
        try:
            with open(log, encoding="utf-8", errors="replace") as fh:
                fh.seek(pos)
                chunk = fh.read()
                pos = fh.tell()
            for ln in chunk.splitlines():
                say(ln)
        except OSError:
            pass
        res = read_json(res_p)
        if res and res.get("final"):
            say(f"request {rid}: {res.get('decision')}: {res.get('why')}")
            return OK if res.get("decision") == "done" else REFUSED
        if clock() >= end:
            say(f"still running after the wait; the answer will be in {res_p}")
            return OK
        sleep(2)


def main(argv=None, host=None, paths=None, builder=None, out=None, renderer=None):
    a = parse(argv)
    if a.run_request:
        return run_request(a.run_request, host, paths, builder, out)
    if whoami() != owner() and host is None:
        return file_request(a, out)
    d = Deploy(a, host, paths, builder, out, renderer)
    try:
        if a.status:
            return d.status()
        if a.config:
            return d.config()
        if a.rollback:
            return d.rollback()
        if a.bootstrap:
            return d.bootstrap()
        if a.relaunch:
            return d.relaunch()
        return d.deploy()
    except Refused as e:
        d.say(f"refused: {e}" if not d.lines or not d.lines[-1].endswith(str(e)) else "refused: nothing changed")
        if d.execute and d.rec.get("kind"):           # a refused --execute is a failed deploy: say so too
            d.rec.update(result="refused", reason=str(e)[:300])
            d.record(f"DEPLOY refused, nothing changed: {d.rec.get('kind')} {d.rec.get('from') or '-'} -> "
                     f"{d.rec.get('to') or '-'}: {str(e)[:200]}")
        return REFUSED
    finally:
        d.cleanup()


if __name__ == "__main__":
    sys.exit(main())
