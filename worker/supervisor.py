#!/usr/bin/env python3
"""The dispatcher's host-side supervisor: the agent's restart authority (2026-11-29 proposal, section 3,
approved by the owner), implemented like merges: the agent only writes a request file; this program,
run as dev OUTSIDE every sandbox by a systemd user timer (signal-worker-supervisor.timer, once a
minute), checks the conditions itself and acts. The agent gets no shell on the host.

  supervisor.py tick                         the timer's job: handle requests and a pending restart
  supervisor.py stop --owner [--reason ".."] the owner's owner stop: the dispatcher drains and the tasks it
                                             interrupts are NOT requeued (a plain systemctl stop requeues)
  supervisor.py status                       the pending restart and the last decisions

Requests (written by task.py dispatcher start|restart into <agent data>/tasks/dispatcher-requests/):
  - start:   allowed only when the dispatcher is down: no live dispatch.py for the host heartbeat
             (<state dir>/status.json, which the agent cannot write) and the signal-worker unit is not
             active. Runs worker/start.sh --systemd (which re-renders the settings from the installed
             config). At most one attempt per START_COOLDOWN s. Never after the owner's owner stop.
  - restart: a graceful drain-restart, allowed only while the dispatcher runs as the signal-worker unit
             and at least one condition holds: the heartbeat is stale (older than heartbeat.DOWN_AFTER s
             while the process lives), a running task is stalled (heartbeat.stalled(): no output for
             worker.stall_minutes, default 20, the same definition as the TASK STALLED alarm), or the config was applied (config.applied) but the dispatcher still runs on an older one.
             At most RESTARTS_PER_DAY accepted in any 24 h. Deferred (never forced) while the dispatcher
             is in a merge step (the heartbeat's merge_step flag: a merge train's enqueue), for at most
             DEFER_MAX s, then refused. The restart writes a stop intent ("restart") and runs
             `systemctl --user stop --no-block signal-worker`: the dispatcher drains (running tasks get
             worker.stop_wrapup_minutes to commit, push and report, and are requeued once on their
             approvals), exits, and the next ticks start it again with worker/start.sh --systemd.
Never: applying or editing config, killing without the wrap-up (no SIGKILL, no kill of a worker),
restarting during a merge step, or anything else. Each request gets a result file
(<agent data>/tasks/dispatcher-results/<id>.json), a DISPATCHER ... event for the agent's second watch
(the agent DMs the owner each use), and a line in <state dir>/supervisor.jsonl (host only; the restart
budget is counted from it, so the agent cannot reset it).

B9 installs (blue/green B9.10): once the persistent unit file exists (~/.config/systemd/user/signal-worker.service,
written by the bootstrap), `worker/start.sh --systemd` refuses, so the start (and the start half of a restart) is
`systemctl --user reset-failed` + `systemctl --user start signal-worker`; the stop half stays `systemctl --user stop
--no-block` (Restart=always does not restart a unit stopped on purpose). A pre-B9 install keeps start.sh --systemd.
The same tick also handles deploy requests from the agent and from the owner (worker/deployreq.py).

Overrides (tests): SIGNAL_AGENT_HOME, SIGNAL_AGENT_DATA, SW_STATE_DIR, SW_SYSTEMCTL, SW_SUPERVISOR_START
(the start command, split with shlex; set, it is used on any install), SAS_SYSTEMD_USER_DIR, SW_UNIT_NAME."""
import argparse, json, os, re, shlex, signal, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import heartbeat  # noqa: E402
import deployreq  # noqa: E402

WORKER_DIR = os.path.dirname(os.path.realpath(__file__))
UNIT = os.environ.get("SW_UNIT_NAME") or "signal-worker"   # SW_UNIT_NAME: tools/smoke_systemd.py only
REQ_ID = re.compile(r"^D[0-9]{14}-[0-9a-f]{6}$")
ACTIONS = ("start", "restart")
RESTARTS_PER_DAY = 3
START_COOLDOWN = 300
STOP_WAIT = 55 * 60                       # the unit's TimeoutStopSec is 45 min; then give up and report
DEFER_MAX = 600
START_TIMEOUT = 180
PRESENT = ("active", "activating", "deactivating", "reloading", "refreshing")


class Paths:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        home = os.path.normpath(os.path.expanduser(env.get("SIGNAL_AGENT_HOME") or "~/.signal-agent"))
        data = os.path.expanduser(env.get("SIGNAL_AGENT_DATA") or home + "-data")
        state = os.path.expanduser(env.get("SW_STATE_DIR") or "~/.local/state/signal-worker")
        self.home, self.data, self.state = home, data, state
        self.tasks = os.path.join(data, "tasks")
        self.requests = os.path.join(self.tasks, "dispatcher-requests")
        self.results = os.path.join(self.tasks, "dispatcher-results")
        self.host_status = os.path.join(state, "status.json")
        self.intent = os.path.join(state, "stop-intent.json")
        self.log = os.path.join(state, "supervisor.jsonl")
        self.sup_state = os.path.join(state, "supervisor-state.json")
        self.applied = os.path.join(home, "config.applied")
        self.systemctl = env.get("SW_SYSTEMCTL") or "systemctl"
        start = env.get("SW_SUPERVISOR_START")
        self.start_override = bool(start)
        self.start_cmd = shlex.split(start) if start else ["bash", os.path.join(WORKER_DIR, "start.sh"), "--systemd"]
        unit_dir = os.path.expanduser(env.get("SAS_SYSTEMD_USER_DIR") or "~/.config/systemd/user")
        self.unit_file = os.path.join(unit_dir, UNIT + ".service")
        self.env = env

    def b9(self):
        """The persistent unit file exists (the bootstrap wrote it): start through systemctl, never start.sh."""
        return not self.start_override and os.path.isfile(self.unit_file)


class Supervisor:
    def __init__(self, paths=None, clock=time.time, run=subprocess.run, alive=heartbeat.pid_is_dispatcher,
                 deploys=None):
        self.p, self.clock, self.run, self.alive_fn = paths or Paths(), clock, run, alive
        self.deploys = deploys or deployreq.Deploys(self, env=self.p.env)

    # ------------------------------------------------------------- what is there
    def status(self):
        return heartbeat.read_json(self.p.host_status)

    def unit(self):
        try:
            r = self.run([self.p.systemctl, "--user", "is-active", UNIT], capture_output=True, text=True, timeout=30)
            return (r.stdout or "").strip() or "unknown"
        except (OSError, subprocess.SubprocessError) as e:
            return f"unknown ({e})"

    def alive(self, st):
        return bool(st) and st.get("state") != "stopped" and self.alive_fn(st.get("pid"), st.get("proc_start"))

    def running(self, st=None):
        """(present, why): a live dispatcher process or an active unit."""
        st = self.status() if st is None else st
        u = self.unit()
        if self.alive(st):
            return True, f"dispatch.py pid {st.get('pid')} is alive (unit {u})"
        if u in PRESENT:
            return True, f"the {UNIT} unit is {u}"
        return False, f"no live dispatcher (unit {u})"

    def conditions(self, st, now):
        """The restart conditions that hold now (strings)."""
        out = []
        a = heartbeat.age(st, now)
        if a is not None and a > heartbeat.DOWN_AFTER and self.alive(st):
            out.append(f"the heartbeat is stale ({round(a)} s old while dispatch.py pid {st.get('pid')} lives)")
        for tid, mins in heartbeat.stalled(st, now):
            out.append(f"task {tid} is stalled (no output for {mins} min; the alarm is at "
                       f"{heartbeat.stall_minutes(st):g} min, worker.stall_minutes)")
        now_c = heartbeat.parse_applied(self.p.applied).get("commit")
        loaded = ((st or {}).get("config_applied") or {}).get("commit")
        if now_c and loaded and now_c != loaded:
            out.append(f"config commit {now_c[:12]} is applied but the dispatcher runs on {loaded[:12]}")
        return out

    # ------------------------------------------------------------- the record
    def history(self):
        out = []
        try:
            with open(self.p.log, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(e, dict):
                        out.append(e)
        except OSError:
            pass
        return out

    def restarts_today(self, now):
        return sum(1 for e in self.history() if e.get("action") == "restart" and e.get("decision") == "accepted"
                   and isinstance(e.get("t"), (int, float)) and now - e["t"] < 86400)

    def record(self, rid, action, decision, why, reason="", event=None, final=True):
        now = self.clock()
        e = {"at": heartbeat.iso(now), "t": now, "id": rid, "action": action, "decision": decision,
             "why": why[:600], "reason": (reason or "")[:300]}
        os.makedirs(self.p.state, mode=0o750, exist_ok=True)
        with open(os.open(self.p.log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(e) + "\n")
        if rid:
            heartbeat.write_json(os.path.join(self.p.results, rid + ".json"),
                                 {"id": rid, "action": action, "decision": decision, "why": why[:600],
                                  "final": final, "at": e["at"]})
        if event:
            heartbeat.write_event(self.p.tasks, "dispatcher", event)
        return e

    def load_state(self):
        return heartbeat.read_json(self.p.sup_state) or {}

    def save_state(self, s):
        heartbeat.write_json(self.p.sup_state, s)

    # ------------------------------------------------------------- acting
    def start_dispatcher(self):
        """(ok, text): run the start command, then check the unit. A unit that ended "failed" (a config-stale
        exit 1) keeps its name until reset, and systemd-run would refuse the name: reset it first."""
        try:
            self.run([self.p.systemctl, "--user", "reset-failed", UNIT], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass
        b9 = self.p.b9()
        cmd = [self.p.systemctl, "--user", "start", UNIT] if b9 else self.p.start_cmd
        what = f"systemctl --user start {UNIT}" if b9 else "worker/start.sh --systemd"
        try:
            r = self.run(cmd, capture_output=True, text=True, timeout=START_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"the start command failed to run: {e}"
        tail = " ".join(((r.stderr or "") + " " + (r.stdout or "")).split())[-400:]
        if r.returncode != 0:
            return False, f"{what} exited {r.returncode}: {tail}"
        u = self.unit()
        if u not in PRESENT:
            return False, f"{what} finished, but the {UNIT} unit is {u}: {tail}"
        return True, f"started (unit {u}{', persistent' if b9 else ''})"

    def requests(self):
        try:
            names = sorted(n for n in os.listdir(self.p.requests) if n.endswith(".json"))
        except OSError:
            return []
        return [os.path.join(self.p.requests, n) for n in names]

    def tick(self):
        """One pass: the pending restart, then each request, oldest first. Returns the decisions."""
        now = self.clock()
        out = []
        s = self.load_state()
        if s.get("restart"):
            out += self.pending_restart(s, now)
        for path in self.requests():
            d = self.handle(path, s, now)
            if d:
                out.append(d)
        try:
            out += self.deploys.tick(s, now)
        except Exception as e:                        # a deploy request never stops the restart authority
            out.append(self.record(None, "deploy", "error", f"deploy requests: {type(e).__name__}: {e}"[:300]))
        self.save_state(s)
        self.prune_results()
        return out

    def pending_restart(self, s, now):
        pr = s["restart"]
        present, why = self.running()
        if not present:
            ok, text = self.start_dispatcher()
            s.pop("restart", None)
            s["last_start"] = now
            if ok:
                return [self.record(pr.get("id"), "restart", "done", f"drained and {text}", pr.get("reason"),
                                    f"DISPATCHER RESTARTED (request {pr.get('id')}): the dispatcher drained, exited and "
                                    f"was started again ({text}). Interrupted tasks are requeued once on their "
                                    "approvals. DM the owner that the restart finished (task.py health)")]
            return [self.record(pr.get("id"), "restart", "failed", text, pr.get("reason"),
                                f"DISPATCHER RESTART FAILED (request {pr.get('id')}): it stopped, but starting it again "
                                f"failed: {text}. It is DOWN: DM the owner now")]
        if now - float(pr.get("since") or now) > STOP_WAIT:
            s.pop("restart", None)
            return [self.record(pr.get("id"), "restart", "failed",
                                f"still not stopped after {STOP_WAIT // 60} min ({why})", pr.get("reason"),
                                f"DISPATCHER RESTART STALLED (request {pr.get('id')}): the dispatcher has not stopped "
                                f"after {STOP_WAIT // 60} min ({why}); the supervisor does nothing more. DM the owner now")]
        return []

    def handle(self, path, s, now):
        rid = os.path.basename(path)[:-5]
        req = heartbeat.read_json(path)
        if not REQ_ID.match(rid) or not req or req.get("id") != rid or req.get("action") not in ACTIONS \
                or not isinstance(req.get("reason", ""), str):
            self._drop(path)
            return self.record(rid if REQ_ID.match(rid) else None, str((req or {}).get("action"))[:20], "refused",
                               "malformed request", "", f"DISPATCHER REQUEST REFUSED ({rid[:40]}): malformed")
        action, reason = req["action"], " ".join(str(req.get("reason") or "").split())[:300]
        st = self.status()
        if action == "start":
            d = self.decide_start(rid, reason, st, s, now)
        else:
            d = self.decide_restart(rid, reason, st, s, now, req)
        if d.get("decision") != "deferred":
            self._drop(path)
        return d

    def decide_start(self, rid, reason, st, s, now):
        present, why = self.running(st)
        if present:
            return self.record(rid, "start", "refused", f"the dispatcher is running: {why}", reason,
                               f"DISPATCHER START REFUSED (request {rid}): it is running ({why}). A start is only for "
                               "when the heartbeat says DOWN; a stale or stalled one needs task.py dispatcher restart")
        if (st or {}).get("state") == "stopped" and st.get("stop_reason") == "owner_stop":
            return self.record(rid, "start", "refused", "the owner stopped it (owner stop); only he starts it again",
                               reason, f"DISPATCHER START REFUSED (request {rid}): The owner stopped the dispatcher "
                                       "himself (owner stop). Ask him; do not request it again")
        if s.get("restart"):
            return self.record(rid, "start", "refused", "a restart is in progress; it starts the dispatcher itself",
                               reason, f"DISPATCHER START REFUSED (request {rid}): a restart is in progress")
        last = s.get("last_start")
        if isinstance(last, (int, float)) and now - last < START_COOLDOWN:
            return self.record(rid, "start", "refused",
                               f"a start was tried {round(now - last)} s ago (at most one per {START_COOLDOWN} s)",
                               reason, f"DISPATCHER START REFUSED (request {rid}): a start was tried "
                                       f"{round(now - last)} s ago; check task.py health, then DM the owner")
        down_why = heartbeat.down(st, now)[1]
        s["last_start"] = now
        ok, text = self.start_dispatcher()
        if ok:
            return self.record(rid, "start", "done", f"{down_why}; {text}", reason,
                               f"DISPATCHER START (request {rid}): the supervisor started the dispatcher at the agent's "
                               f"request ({down_why}; {text}). Reason given: {reason or '(none)'}. DM the owner now "
                               "with the reason, then check task.py health")
        return self.record(rid, "start", "failed", text, reason,
                           f"DISPATCHER START FAILED (request {rid}): {text}. It is still DOWN: DM the owner now")

    def decide_restart(self, rid, reason, st, s, now, req):
        if not reason:
            return self.record(rid, "restart", "refused", "a restart needs --reason", "",
                               f"DISPATCHER RESTART REFUSED (request {rid}): no reason given")
        if s.get("restart"):
            return self.record(rid, "restart", "refused", f"restart {s['restart'].get('id')} is already in progress",
                               reason, f"DISPATCHER RESTART REFUSED (request {rid}): a restart is already in progress")
        if not self.alive(st):
            present, why = self.running(st)
            return self.record(rid, "restart", "refused", f"no live dispatcher to restart ({why})", reason,
                               f"DISPATCHER RESTART REFUSED (request {rid}): {why}. If the heartbeat says DOWN, use "
                               "task.py dispatcher start")
        if not st.get("systemd"):
            return self.record(rid, "restart", "refused", "the dispatcher runs in a terminal, not as the unit", reason,
                               f"DISPATCHER RESTART REFUSED (request {rid}): it runs in a terminal, which only "
                               "The owner can restart. DM him")
        n = self.restarts_today(now)
        if n >= RESTARTS_PER_DAY:
            return self.record(rid, "restart", "refused", f"{n} restarts in the last 24 h (at most {RESTARTS_PER_DAY})",
                               reason, f"DISPATCHER RESTART REFUSED (request {rid}): the daily budget of "
                                       f"{RESTARTS_PER_DAY} restarts is used. DM the owner")
        conds = self.conditions(st, now)
        if not conds:
            return self.record(rid, "restart", "refused", "none of the restart conditions holds (stale heartbeat, a "
                               "stalled task, config applied but not loaded)", reason,
                               f"DISPATCHER RESTART REFUSED (request {rid}): no restart condition holds (task.py "
                               "health shows the heartbeat, the tasks' last output and the config)")
        if (st.get("flags") or {}).get("merge_step"):
            first = heartbeat.parse_iso(req.get("at")) or now
            if now - first > DEFER_MAX:
                return self.record(rid, "restart", "refused", f"a merge step was still running after "
                                   f"{DEFER_MAX // 60} min", reason,
                                   f"DISPATCHER RESTART REFUSED (request {rid}): a merge train step ran the whole "
                                   f"{DEFER_MAX // 60} min. DM the owner")
            return self.record(rid, "restart", "deferred", "a merge train step is running; retried next minute",
                               reason, None, final=False)
        heartbeat.write_intent(self.p.intent, "restart", st.get("pid"), reason, rid, now)
        try:
            r = self.run([self.p.systemctl, "--user", "stop", "--no-block", UNIT], capture_output=True, text=True,
                         timeout=30)
            err = None if r.returncode == 0 else (r.stderr or r.stdout or "").strip()[:300]
        except (OSError, subprocess.SubprocessError) as e:
            err = str(e)[:300]
        if err is not None:
            try:
                os.unlink(self.p.intent)
            except OSError:
                pass
            return self.record(rid, "restart", "failed", f"systemctl stop failed: {err}", reason,
                               f"DISPATCHER RESTART FAILED (request {rid}): systemctl stop failed: {err}. DM the owner")
        s["restart"] = {"id": rid, "since": now, "reason": reason, "conditions": conds}
        return self.record(rid, "restart", "accepted", "; ".join(conds), reason,
                           f"DISPATCHER RESTART (request {rid}): accepted ({'; '.join(conds)}). Reason given: {reason}. "
                           "The dispatcher drains (running tasks get their wrap-up window to commit, push and report, "
                           "and are requeued once on their approvals), then the supervisor starts it again. "
                           f"{n + 1} of {RESTARTS_PER_DAY} restarts in 24 h. DM the owner now with the reason",
                           final=False)

    def owner_stop(self, why):
        st = self.status()
        if not self.alive(st):
            return False, "no live dispatcher to stop"
        pid = st["pid"]
        heartbeat.write_intent(self.p.intent, "owner_stop", pid, why, None, self.clock())
        if self.unit() in PRESENT:
            r = self.run([self.p.systemctl, "--user", "stop", "--no-block", UNIT], capture_output=True, text=True,
                         timeout=30)
            ok, how = r.returncode == 0, f"systemctl --user stop --no-block {UNIT}"
        else:
            try:
                os.kill(pid, signal.SIGTERM)
                ok, how = True, f"SIGTERM to pid {pid}"
            except OSError as e:
                ok, how = False, f"SIGTERM to pid {pid} failed: {e}"
        self.record(None, "owner_stop", "done" if ok else "failed", how, why,
                    f"DISPATCHER OWNER STOP: The owner stopped the dispatcher ({why or 'no reason given'}). Running tasks "
                    "wrap up and end; they are not requeued. Do not start it again unless the owner asks"
                    if ok else None)
        return ok, how

    def _drop(self, path):
        try:
            os.unlink(path)
        except OSError:
            pass

    def prune_results(self, keep=100):
        try:
            names = sorted(n for n in os.listdir(self.p.results) if n.endswith(".json"))
        except OSError:
            return
        for n in names[:-keep]:
            self._drop(os.path.join(self.p.results, n))


def main(argv=None):
    ap = argparse.ArgumentParser(description="The dispatcher's host-side supervisor (the agent's restart authority).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tick", help="handle the agent's requests and a pending restart (the timer's job)")
    s = sub.add_parser("stop", help="the owner's owner stop: drain, and do not requeue what it interrupts")
    s.add_argument("--owner", action="store_true", required=True)
    s.add_argument("--reason", default="")
    sub.add_parser("status", help="the pending restart and the last decisions")
    a = ap.parse_args(argv)
    os.umask(0o002)
    sup = Supervisor()
    if a.cmd == "tick":
        for d in sup.tick():
            print(f"{d['at']} {d.get('id')} {d['action']}: {d['decision']} ({d['why']})", flush=True)
        return 0
    if a.cmd == "stop":
        ok, how = sup.owner_stop(" ".join(a.reason.split())[:300])
        print(("owner stop sent: " if ok else "owner stop failed: ") + how)
        return 0 if ok else 1
    s = sup.load_state()
    print("pending restart: " + (json.dumps(s["restart"]) if s.get("restart") else "none"))
    print("running deploy: " + (json.dumps(s["deploy"]) if s.get("deploy") else "none"))
    for e in sup.history()[-20:]:
        print(f"{e.get('at')} {e.get('id')} {e.get('action')}: {e.get('decision')} ({e.get('why')})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
