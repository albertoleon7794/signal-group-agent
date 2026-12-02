"""Deploy requests (blue/green B9.10), handled by the host-side supervisor (worker/supervisor.py tick).

Two routes, each ending in the same run: `worker-deploy` (the current release's tools/workerdeploy.py) as its own
transient user unit `worker-deploy-<id>`, which runs a dry run first and `--execute --yes` only when the dry run
passed. The supervisor's oneshot (5 min) never waits for a deploy: it starts the unit, and a later tick reads
the result the run wrote and answers the request.

- The agent: `task.py deploy request <sha12> --approved-msg <ts>` writes <agent data>/tasks/deploy-requests/
  P<ts14>-<hex6>.json. Accepted only when (design Q9, D-BG4): at least BOT_MIN_MANUAL clean manual B9 deploys
  are in deploys.jsonl; the agent's direct message `ts` is `DEPLOY harness <sha12> (<branch>): <summary>`,
  sealed in sent.jsonl and approved by the owner (scripts/approvedmsg.py against sent.jsonl and messages.jsonl in
  the agent home, which the agent cannot write), and not used before; the sha is on that branch; at most
  BOT_PER_DAY accepted in 24 h; not during a merge step (deferred, then refused). The run passes --from-bot:
  worker-deploy itself refuses a non-fast-forward, a first prompt that is not approved, a session relaunch
  (fingerprint) and --restore-state. Results: <agent data>/tasks/deploy-results/<id>.json, a DEPLOY event.
- a request user: `worker-deploy <ref> --execute` run as a user listed in config deploy.request_users (or
  SW_DEPLOY_REQUEST_USERS; default: nobody) writes <requests dir>/R<ts14>-<hex6>.json (SW_DEPLOY_REQUESTS or
  deploy.requests_dir, default <agent home>-deploy-requests; the dir belongs to the deploy owner, a shared
  group, mode 3770, created by hand once, see docs/OPERATING.md) and tails <id>.log there; the answer is
  <id>.result.json. Accepted only from a regular file owned by a user on that list in a dir owned by this user
  that nobody else outside the group can reach.

One deploy at a time (worker-deploy's own deploy.lock is the fence; this module also never starts a second one).
Every decision is a line in <state dir>/supervisor.jsonl (the bot's budget is counted from it)."""
import json, os, pwd, re, stat, subprocess, sys, time

WORKER_DIR = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(WORKER_DIR), "scripts"))
sys.path.insert(0, WORKER_DIR)
import approvedmsg  # noqa: E402
import heartbeat  # noqa: E402

BOT_ID = re.compile(r"^P[0-9]{14}-[0-9a-f]{6}$")
USER_ID = re.compile(r"^R[0-9]{14}-[0-9a-f]{6}$")
SHA12 = re.compile(r"^[0-9a-f]{12}$")
REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$")
DM = re.compile(r"^DEPLOY harness ([0-9a-f]{12}) \(([A-Za-z0-9][A-Za-z0-9._/-]{0,119})\): \S")
BOT_PER_DAY = 3
BOT_MIN_MANUAL = 3                     # D-BG4: bot deploys open after 3 clean manual B9 deploys
BOT_MAX_AGE_HOURS = 24
DEFER_MAX = 600
REQ_MAX_BYTES = 4096
RUN_MAX_S = 4 * 3600                   # the deploy unit's RuntimeMaxSec: G1 tests, gates, probation
UNIT_ENV = ("PATH", "HOME", "SIGNAL_AGENT_HOME", "SIGNAL_AGENT_DATA", "SW_STATE_DIR", "SW_RO_DIR", "SW_UNIT_NAME",
            "SW_UNIT_PREFIX", "SAS_SYSTEMD_USER_DIR", "SAS_STATE_DIR", "SW_DEPLOY_LOG_DIR", "SW_DEPLOY_TMP",
            "SW_HANDOVER_DEFER_SECONDS", "SW_VARTMP_TIDY", "SW_DEPLOY_PYTHONS", "SW_SYSTEMCTL", "SAS_PYTHON")


class Paths:
    def __init__(self, sup_paths, env=None):
        e = os.environ if env is None else env
        p = sup_paths
        self.home, self.data, self.state, self.tasks = p.home, p.data, p.state, p.tasks
        self.bot_requests = os.path.join(p.tasks, "deploy-requests")
        self.bot_results = os.path.join(p.tasks, "deploy-results")
        dcfg = {}
        try:
            with open(os.path.join(p.home, "config.json"), encoding="utf-8") as fh:
                dcfg = json.load(fh).get("deploy") or {}
        except (OSError, ValueError, AttributeError):
            pass
        if not isinstance(dcfg, dict):
            dcfg = {}
        rd = dcfg.get("requests_dir")
        self.user_dir = e.get("SW_DEPLOY_REQUESTS") or (rd if isinstance(rd, str) and os.path.isabs(rd) else None) \
            or p.home.rstrip("/") + "-deploy-requests"
        # Who may file deploy requests: SW_DEPLOY_REQUEST_USERS, else config deploy.request_users. Default: nobody.
        cu = dcfg.get("request_users")
        self.users = [u for u in (e.get("SW_DEPLOY_REQUEST_USERS") or "").split(",") if u] or \
            [u for u in (cu if isinstance(cu, list) else []) if isinstance(u, str) and u]
        self.jobs = os.path.join(p.state, "deploy-requests")
        self.deploys = os.path.join(p.state, "deploys.jsonl")
        self.repo = e.get("SW_DEPLOY_REPO") or os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        self.tool = e.get("SW_DEPLOY_TOOL") or os.path.join(p.home, "current", "tools", "workerdeploy.py")
        self.systemd_run = e.get("SW_SYSTEMD_RUN") or "systemd-run"
        self.systemctl = p.systemctl
        self.prefix = e.get("SW_UNIT_PREFIX") or ""
        self.python = e.get("SAS_PYTHON") or ("/usr/bin/python3" if os.path.exists("/usr/bin/python3")
                                              else sys.executable)
        self.config = os.path.join(p.home, "config.json")
        self.messages = os.path.join(p.home, "messages.jsonl")
        self.sent = os.path.join(p.home, "sent.jsonl")
        self.env = {k: e[k] for k in UNIT_ENV if e.get(k)}


def _jsonl(path):
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                try:
                    v = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(v, dict):
                    out.append(v)
    except OSError:
        pass
    return out


class Deploys:
    """The deploy half of the supervisor. `sup` is the Supervisor (its record(), run and clock)."""

    def __init__(self, sup, paths=None, env=None, owner_of=None):
        self.sup = sup
        self.p = paths or Paths(sup.p, env)
        self.owner_of = owner_of or (lambda uid: pwd.getpwuid(uid).pw_name)

    # ------------------------------------------------------------- the record
    def history(self):
        return [e for e in self.sup.history() if e.get("action") in ("deploy-bot", "deploy-user")]

    def handled(self, rid):
        return any(e.get("id") == rid and e.get("decision") != "deferred" for e in self.history())

    def bot_today(self, now):
        return sum(1 for e in self.history() if e.get("action") == "deploy-bot" and e.get("decision") == "accepted"
                   and isinstance(e.get("t"), (int, float)) and now - e["t"] < 86400)

    def used_msg(self, ts):
        return any(e.get("action") == "deploy-bot" and e.get("decision") == "accepted"
                   and str(e.get("approved_msg")) == str(ts) for e in self.history())

    def clean_manual(self):
        return sum(1 for d in _jsonl(self.p.deploys) if d.get("kind") == "deploy" and d.get("result") == "ok"
                   and not d.get("dry_run") and not d.get("via"))

    def _user_result(self, rid, res):
        if not USER_ID.match(rid):
            return
        path = os.path.join(self.p.user_dir, rid + ".result.json")
        tmp = os.path.join(self.p.user_dir, f".{rid}.result.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o640)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(res, fh)
            os.replace(tmp, path)
        except OSError:
            pass

    def log(self, route, rid, decision, why, **kw):
        """One supervisor.jsonl line with the request id (record() keeps ids for the restart requests)."""
        now = self.sup.clock()
        e = {"at": heartbeat.iso(now), "t": now, "id": rid, "action": "deploy-bot" if route == "bot" else
             "deploy-user", "decision": decision, "why": why[:600], **kw}
        os.makedirs(self.p.state, mode=0o750, exist_ok=True)
        with open(os.open(self.sup.p.log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640), "a",
                  encoding="utf-8") as fh:
            fh.write(json.dumps(e) + "\n")
        return e

    def reply(self, route, rid, decision, why, final=True, event=None, **kw):
        e = self.log(route, rid, decision, why, **kw)
        res = {"id": rid, "action": "deploy", "decision": decision, "why": why[:600], "final": final, "at": e["at"]}
        if route == "bot":
            heartbeat.write_json(os.path.join(self.p.bot_results, rid + ".json"), res)
        else:
            self._user_result(rid, res)
        if event:
            heartbeat.write_event(self.p.tasks, "deploy", event)
        return e

    # ------------------------------------------------------------- the pass
    def tick(self, s, now):
        """The running deploy first; else at most one new request. Returns the decisions."""
        out = []
        job = s.get("deploy")
        if job:
            d = self.check_running(job, s, now)
            if d:
                out.append(d)
            if s.get("deploy"):
                return out
        for route, path in self.pending():
            d = self.take(route, path, s, now)
            if d:
                out.append(d)
            if s.get("deploy"):
                break
        return out

    def pending(self):
        """(route, path), oldest request id first (P/R ids sort by their timestamp)."""
        out = []
        try:
            out += [("bot", os.path.join(self.p.bot_requests, n)) for n in os.listdir(self.p.bot_requests)
                    if n.endswith(".json")]
        except OSError:
            pass
        ok, _why = self.user_dir_ok()
        if ok:
            try:
                out += [("user", os.path.join(self.p.user_dir, n)) for n in os.listdir(self.p.user_dir)
                        if n.endswith(".json") and not n.endswith(".result.json")]
            except OSError:
                pass
        return sorted(out, key=lambda x: os.path.basename(x[1])[1:])

    def user_dir_ok(self):
        try:
            st = os.lstat(self.p.user_dir)
        except OSError:
            return False, "missing"
        if not stat.S_ISDIR(st.st_mode):
            return False, f"{self.p.user_dir} is not a directory (or is a symlink)"
        if st.st_uid != os.getuid():
            return False, f"{self.p.user_dir} is not owned by {self.owner_of(os.getuid())}"
        if st.st_mode & 0o007:
            return False, f"{self.p.user_dir} is reachable by others (mode {oct(st.st_mode & 0o7777)})"
        return True, ""

    def drop(self, path):
        try:
            os.unlink(path)
        except OSError:
            pass

    # ------------------------------------------------------------- validation
    def read_bot(self, path):
        rid = os.path.basename(path)[:-5]
        try:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode) or st.st_size > REQ_MAX_BYTES:
                raise ValueError("not a small regular file")
            req = heartbeat.read_json(path)
        except (OSError, ValueError):
            req = None
        if not BOT_ID.match(rid) or not req or req.get("id") != rid or not SHA12.match(str(req.get("sha12"))) \
                or not isinstance(req.get("approved_msg"), int) or req["approved_msg"] <= 0:
            return rid, None
        return rid, req

    def read_user(self, path):
        rid = os.path.basename(path)[:-5]
        try:
            st = os.lstat(path)
        except OSError:
            return rid, None, "gone"
        if not stat.S_ISREG(st.st_mode):
            return rid, None, "not a regular file"
        try:
            owner = self.owner_of(st.st_uid)
        except KeyError:
            owner = str(st.st_uid)
        if owner not in self.p.users:
            return rid, None, f"written by {owner}, not one of {', '.join(self.p.users)}"
        if st.st_size > REQ_MAX_BYTES or st.st_nlink != 1:
            return rid, None, "too large or hard-linked"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, encoding="utf-8") as fh:
                req = json.load(fh)
        except (OSError, ValueError):
            return rid, None, "not JSON"
        if not USER_ID.match(rid) or not isinstance(req, dict) or req.get("id") != rid:
            return rid, None, "malformed id"
        kind = req.get("kind")
        if kind not in ("deploy", "rollback"):
            return rid, None, "kind must be deploy or rollback"
        if kind == "deploy" and not REF.match(str(req.get("ref"))):
            return rid, None, "malformed ref"
        if not isinstance(req.get("skip_tests", False), bool):
            return rid, None, "skip_tests must be true or false"
        req["user"] = owner
        return rid, req, ""

    def git_sha(self, rev):
        try:
            r = self.sup.run(["git", "-C", self.p.repo, "rev-parse", "--verify", "--quiet", rev + "^{commit}"],
                             capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return None
        sha = (r.stdout or "").strip()
        return sha if r.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", sha) else None

    def on_branch(self, sha, branch):
        try:
            r = self.sup.run(["git", "-C", self.p.repo, "merge-base", "--is-ancestor", sha, "refs/heads/" + branch],
                             capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return False
        return r.returncode == 0

    def approval(self, ts):
        """(spec text, None) or (None, why): approvedmsg.verify on the agent home's sealed records."""
        cfg = heartbeat.read_json(self.p.config) or {}
        admins = {str(u).lower() for u in (cfg.get("admins") or {})}
        owners = {str(u).lower() for u in (cfg.get("direct") or {}).values()} & admins
        owners.discard(str(cfg.get("agent_uuid") or "").lower())
        if not owners:
            return None, "config.json names no owner"
        try:
            r = approvedmsg.verify(ts, self.p.messages, self.p.sent, owners,
                                   [cfg.get("agent_uuid"), cfg.get("account")], BOT_MAX_AGE_HOURS,
                                   self.sup.clock() * 1000, used=self.used_msg)
        except approvedmsg.Refused as e:
            return None, str(e)
        return r.get("text") or "", None

    # ------------------------------------------------------------- one request
    def take(self, route, path, s, now):
        if route == "bot":
            return self.take_bot(path, s, now)
        return self.take_user(path, s, now)

    def take_bot(self, path, s, now):
        rid, req = self.read_bot(path)
        if req is None:
            self.drop(path)
            return self.reply("bot", rid if BOT_ID.match(rid) else None, "refused", "malformed request",
                              event=f"DEPLOY REQUEST REFUSED ({rid[:40]}): malformed")
        sha12, ts = req["sha12"], req["approved_msg"]

        def no(why):
            self.drop(path)
            return self.reply("bot", rid, "refused", why, sha12=sha12, approved_msg=ts,
                              event=f"DEPLOY REQUEST REFUSED (request {rid}, harness {sha12}): {why}. DM the owner")
        n = self.clean_manual()
        if n < BOT_MIN_MANUAL:
            return no(f"bot deploys open after {BOT_MIN_MANUAL} clean manual B9 deploys; {n} so far")
        spec, why = self.approval(ts)
        if spec is None:
            return no(f"message {ts} is not an approved DEPLOY message: {why}")
        m = DM.match(spec.strip())
        if not m:
            return no(f"message {ts} does not start `DEPLOY harness <sha12> (<branch>): `")
        if m.group(1) != sha12:
            return no(f"message {ts} names {m.group(1)}, the request {sha12}")
        n = self.bot_today(now)
        if n >= BOT_PER_DAY:
            return no(f"{n} bot deploys in the last 24 h (at most {BOT_PER_DAY})")
        sha = self.git_sha(sha12)
        if not sha:
            return no(f"{sha12} is not a commit in {self.p.repo}")
        if not self.on_branch(sha, m.group(2)):
            return no(f"{sha12} is not on {m.group(2)}")
        st = self.sup.status() or {}
        if (st.get("flags") or {}).get("merge_step"):
            first = heartbeat.parse_iso(req.get("at")) or now
            if now - first > DEFER_MAX:
                return no(f"a merge step was still running after {DEFER_MAX // 60} min")
            return self.log("bot", rid, "deferred", "a merge train step is running; retried next minute")
        return self.launch("bot", rid, path, s, now, {"kind": "deploy", "sha": sha, "ref": m.group(2),
                                                      "skip_tests": False}, approved_msg=ts)

    def take_user(self, path, s, now):
        rid, req, why = self.read_user(path)
        if why == "gone":
            return None
        if req is None:
            self.drop(path)
            if self.handled(rid):
                return None
            return self.reply("user", rid, "refused", why)
        if self.handled(rid):                         # the dir is sticky: a request user's file may outlive its answer
            return None
        job = {"kind": req["kind"], "skip_tests": bool(req.get("skip_tests"))}
        if req["kind"] == "deploy":
            sha = self.git_sha(req["ref"])
            if not sha:
                self.drop(path)
                return self.reply("user", rid, "refused", f"{req['ref']} is not a commit in {self.p.repo}")
            job.update(sha=sha, ref=req["ref"])
        return self.launch("user", rid, path, s, now, job, user=req["user"])

    # ------------------------------------------------------------- the run
    def out_path(self, route, rid):
        return os.path.join(self.p.jobs if route == "bot" else self.p.user_dir, rid + ".log")

    def launch(self, route, rid, path, s, now, job, **kw):
        job = dict(job, id=rid, route=route, repo=self.p.repo, at=heartbeat.iso(now))
        os.makedirs(self.p.jobs, mode=0o750, exist_ok=True)
        jpath = os.path.join(self.p.jobs, rid + ".json")
        heartbeat.write_json(jpath, job)
        unit = f"{self.p.prefix}worker-deploy-{rid}"
        out = self.out_path(route, rid)
        argv = [self.p.systemd_run, "--user", "--quiet", "--collect", f"--unit={unit}",
                f"--property=RuntimeMaxSec={RUN_MAX_S}", "--property=UMask=0002",
                f"--property=StandardOutput=append:{out}", f"--property=StandardError=append:{out}"]
        argv += [f"--setenv={k}={v}" for k, v in sorted(self.p.env.items())]
        argv += ["--", self.p.python, "-I", self.p.tool, "--run-request", jpath]
        self.drop(path)
        try:
            r = self.sup.run(argv, capture_output=True, text=True, timeout=60)
            err = None if r.returncode == 0 else (r.stderr or r.stdout or "").strip()[:300]
        except (OSError, subprocess.SubprocessError) as e:
            err = str(e)[:300]
        what = f"{job['kind']} {job.get('sha', '')[:12] or 'previous'}"
        if err is not None:
            return self.reply(route, rid, "failed", f"could not start {unit}: {err}", **kw,
                              event=f"DEPLOY REQUEST FAILED (request {rid}): could not start the deploy: {err}")
        s["deploy"] = {"id": rid, "route": route, "unit": unit, "since": now, "what": what}
        return self.reply(route, rid, "accepted", f"{what}: running as {unit} (dry run, then --execute)",
                          final=False, **kw,
                          event=f"DEPLOY REQUEST (request {rid}): accepted, {what} runs now (dry run first). "
                                "The result follows as a DEPLOY line")

    def unit_active(self, unit):
        try:
            r = self.sup.run([self.p.systemctl, "--user", "is-active", unit], capture_output=True, text=True,
                             timeout=30)
            return (r.stdout or "").strip() in ("active", "activating", "deactivating", "reloading")
        except (OSError, subprocess.SubprocessError):
            return True                               # unknown: look again next tick

    def check_running(self, job, s, now):
        rid, route = job["id"], job["route"]
        if self.unit_active(job["unit"]):
            return None
        res = heartbeat.read_json(os.path.join(self.p.jobs, rid + ".result.json"))
        s.pop("deploy", None)
        if not res:
            return self.reply(route, rid, "failed", f"{job['unit']} ended without a result (see {self.out_path(route, rid)})",
                              event=f"DEPLOY REQUEST FAILED (request {rid}): the deploy ended without a result. "
                                    "DM the owner")
        decision = {"ok": "done", "dry-run-refused": "refused"}.get(res.get("result"), "failed")
        why = f"{job.get('what')}: {res.get('result')}: {str(res.get('summary') or '')[:400]}"
        return self.reply(route, rid, decision, why)


def request_cmd(user_dir, kind, ref=None, skip_tests=False, clock=time.time):
    """the request user's side (worker-deploy run as another user): write the request, return (id, path)."""
    rid = "R" + time.strftime("%Y%m%d%H%M%S", time.gmtime(clock())) + "-" + os.urandom(3).hex()
    body = {"id": rid, "kind": kind, "skip_tests": bool(skip_tests), "at": heartbeat.iso(clock())}
    if ref:
        body["ref"] = ref
    tmp = os.path.join(user_dir, f".{rid}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(body, fh)
    path = os.path.join(user_dir, rid + ".json")
    os.replace(tmp, path)
    return rid, path

