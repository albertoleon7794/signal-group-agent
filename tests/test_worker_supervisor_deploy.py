"""Blue/green B9.10: the supervisor on a B9 install (systemctl --user start on the persistent unit instead of
start.sh --systemd) and its deploy requests from the agent and from owner (worker/deployreq.py). Fake
systemctl, systemd-run and git; temp dirs only; nothing here starts a unit or touches a real dispatcher."""
import json, os, shutil, subprocess, sys, tempfile, unittest
from unittest import mock

from common import REPO

sys.path.insert(0, os.path.join(REPO, "worker"))
import deployreq  # noqa: E402
import heartbeat  # noqa: E402
import supervisor  # noqa: E402

T0 = 1_800_000_000.0
SHA = "ab" * 20
SHA12 = SHA[:12]


class Fake:
    def __init__(self):
        self.unit, self.calls, self.units = "inactive", [], {}
        self.git = {"rev-parse": SHA, "is-ancestor": 0}
        self.run_rc = 0

    def __call__(self, cmd, **kw):
        cmd = list(cmd)
        self.calls.append(cmd)
        ok = lambda out="": subprocess.CompletedProcess(cmd, 0, out, "")   # noqa: E731
        if cmd[:3] == ["systemctl", "--user", "is-active"]:
            st = self.units.get(cmd[3], self.unit) if cmd[3] != supervisor.UNIT else self.unit
            return subprocess.CompletedProcess(cmd, 0 if st == "active" else 3, st + "\n", "")
        if cmd[:3] in (["systemctl", "--user", "reset-failed"],):
            return ok()
        if cmd[:3] == ["systemctl", "--user", "start"]:
            self.unit = "active"
            return ok()
        if cmd[:3] == ["systemctl", "--user", "stop"]:
            self.unit = "deactivating"
            return ok()
        if cmd[0] == "start":
            self.unit = "active"
            return ok("rendered\n")
        if cmd[0] == "git" and "rev-parse" in cmd:
            sha = self.git["rev-parse"]
            return subprocess.CompletedProcess(cmd, 0 if sha else 1, (sha or "") + "\n", "")
        if cmd[0] == "git" and "merge-base" in cmd:
            return subprocess.CompletedProcess(cmd, self.git["is-ancestor"], "", "")
        if cmd[0] == "systemd-run":
            unit = next(a.split("=", 1)[1] for a in cmd if a.startswith("--unit="))
            self.units[unit] = "active" if self.run_rc == 0 else "inactive"
            return subprocess.CompletedProcess(cmd, self.run_rc, "", "" if not self.run_rc else "no manager")
        raise AssertionError(cmd)

    def did(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]


class Base(unittest.TestCase):
    def setUp(self, b9=True, start_override=False):
        self.d = tempfile.mkdtemp(prefix="sup-deploy-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.env = {"SIGNAL_AGENT_HOME": os.path.join(self.d, "agent"), "SW_STATE_DIR": os.path.join(self.d, "state"),
                    "SW_SYSTEMCTL": "systemctl", "SAS_SYSTEMD_USER_DIR": os.path.join(self.d, "units"),
                    "SW_DEPLOY_REQUESTS": os.path.join(self.d, "deploy-requests"), "SW_SYSTEMD_RUN": "systemd-run",
                    "SW_DEPLOY_REPO": "/src/repo", "SAS_PYTHON": "/usr/bin/python3",
                    "SW_DEPLOY_REQUEST_USERS": "owner"}
        if start_override:
            self.env["SW_SUPERVISOR_START"] = "start --systemd"
        self.paths = supervisor.Paths(self.env)
        os.makedirs(self.paths.home)
        heartbeat.write_json(os.path.join(self.paths.home, "config.json"),
                             {"admins": {"owner-uuid-0000": "Owner"}, "direct": {"owner": "owner-uuid-0000"},
                              "agent_uuid": "agent-uuid-0000", "account": "+10000000000"})
        os.makedirs(self.env["SAS_SYSTEMD_USER_DIR"])
        if b9:
            with open(self.paths.unit_file, "w") as fh:
                fh.write("[Service]\nRestart=always\n")
        os.makedirs(self.env["SW_DEPLOY_REQUESTS"], mode=0o770)
        os.chmod(self.env["SW_DEPLOY_REQUESTS"], 0o3770)
        self.now = [T0]
        self.fake = Fake()
        self.live = set()
        self.owners = {}
        self.sup = supervisor.Supervisor(self.paths, clock=lambda: self.now[0], run=self.fake,
                                         alive=lambda pid, start: pid in self.live)
        self.sup.deploys = deployreq.Deploys(self.sup, env=self.env,
                                             owner_of=lambda uid: self.owners.get(uid, "dev"))
        self.n = 0

    def status(self, **kw):
        st = dict({"pid": 500, "proc_start": 1, "updated_at": heartbeat.iso(self.now[0] - 5), "state": "running",
                   "systemd": True, "running": [], "flags": {}, "config_applied": {"commit": "c1" * 20}}, **kw)
        heartbeat.write_json(self.paths.host_status, st)
        return st

    def manual_deploys(self, n):
        os.makedirs(self.paths.state, exist_ok=True)
        with open(os.path.join(self.paths.state, "deploys.jsonl"), "a") as fh:
            for _ in range(n):
                fh.write(json.dumps({"kind": "deploy", "result": "ok", "dry_run": False}) + "\n")

    def bot_request(self, sha12=SHA12, ts=1700000000123, at=None):
        self.n += 1
        rid = f"P2026120112{self.n:04d}-abcdef"
        heartbeat.write_json(os.path.join(self.paths.tasks, "deploy-requests", rid + ".json"),
                             {"id": rid, "sha12": sha12, "approved_msg": ts, "at": at or heartbeat.iso(self.now[0])})
        return rid

    def user_request(self, kind="deploy", ref="local/b9-finish", owner="owner", body=None):
        self.n += 1
        rid = f"R2026120112{self.n:04d}-abcdef"
        p = os.path.join(self.env["SW_DEPLOY_REQUESTS"], rid + ".json")
        with open(p, "w") as fh:
            json.dump(body or {"id": rid, "kind": kind, "ref": ref, "skip_tests": False}, fh)
        self.owners[os.stat(p).st_uid] = owner
        return rid

    def bot_result(self, rid):
        return heartbeat.read_json(os.path.join(self.paths.tasks, "deploy-results", rid + ".json"))

    def user_result(self, rid):
        return heartbeat.read_json(os.path.join(self.env["SW_DEPLOY_REQUESTS"], rid + ".result.json"))

    def approve(self, text):
        return mock.patch.object(deployreq.approvedmsg, "verify", return_value={"text": text})

    def runs(self):
        return self.fake.did("systemd-run")


class SupervisorOnB9(Base):
    def test_start_uses_systemctl_on_the_persistent_unit(self):
        self.status(state="stopped", updated_at=heartbeat.iso(self.now[0] - 999))
        rid = "D20261201120000-abcdef"
        heartbeat.write_json(os.path.join(self.paths.requests, rid + ".json"),
                             {"id": rid, "action": "start", "reason": "down", "at": heartbeat.iso(self.now[0])})
        self.sup.tick()
        self.assertTrue(self.fake.did("systemctl", "--user", "start", supervisor.UNIT))
        self.assertFalse(self.fake.did("start"), "start.sh --systemd refuses on a B9 install")
        self.assertEqual(heartbeat.read_json(os.path.join(self.paths.results, rid + ".json"))["decision"], "done")

    def test_restart_stops_then_starts_with_systemctl(self):
        self.status(updated_at=heartbeat.iso(self.now[0] - 900))
        self.live.add(500)
        self.fake.unit = "active"
        rid = "D20261201120001-abcdef"
        heartbeat.write_json(os.path.join(self.paths.requests, rid + ".json"),
                             {"id": rid, "action": "restart", "reason": "stale", "at": heartbeat.iso(self.now[0])})
        self.sup.tick()
        self.assertTrue(self.fake.did("systemctl", "--user", "stop", "--no-block", supervisor.UNIT))
        self.live.clear()
        self.fake.unit = "inactive"
        self.now[0] += 60
        self.sup.tick()
        self.assertTrue(self.fake.did("systemctl", "--user", "start", supervisor.UNIT))
        self.assertFalse(self.fake.did("start"))

    def test_pre_b9_keeps_start_sh(self):
        os.unlink(self.paths.unit_file)
        self.paths.start_cmd = ["start", "--systemd"]
        ok, text = self.sup.start_dispatcher()
        self.assertTrue(ok, text)
        self.assertTrue(self.fake.did("start", "--systemd"))
        self.assertFalse(self.fake.did("systemctl", "--user", "start"))


class BotRequests(Base):
    def test_refused_before_three_clean_manual_deploys(self):
        self.manual_deploys(2)
        rid = self.bot_request()
        with self.approve(f"DEPLOY harness {SHA12} (local/x): y"):
            self.sup.tick()
        self.assertEqual(self.bot_result(rid)["decision"], "refused")
        self.assertIn("3 clean manual", self.bot_result(rid)["why"])
        self.assertFalse(self.runs())

    def test_refused_without_the_owners_approval(self):
        self.manual_deploys(3)
        rid = self.bot_request()
        with mock.patch.object(deployreq.approvedmsg, "verify",
                               side_effect=deployreq.approvedmsg.Refused("no approving reaction")):
            self.sup.tick()
        self.assertEqual(self.bot_result(rid)["decision"], "refused")
        self.assertIn("no approving reaction", self.bot_result(rid)["why"])
        self.assertFalse(self.runs())

    def test_refused_when_the_message_names_another_sha_or_is_not_a_deploy_message(self):
        self.manual_deploys(3)
        r1 = self.bot_request()
        with self.approve("DEPLOY harness 000000000000 (local/x): y"):
            self.sup.tick()
        self.assertIn("names 000000000000", self.bot_result(r1)["why"])
        r2 = self.bot_request()
        with self.approve("please deploy " + SHA12):
            self.sup.tick()
        self.assertIn("does not start", self.bot_result(r2)["why"])
        self.assertFalse(self.runs())

    def test_refused_when_the_sha_is_not_on_the_named_branch(self):
        self.manual_deploys(3)
        self.fake.git["is-ancestor"] = 1
        rid = self.bot_request()
        with self.approve(f"DEPLOY harness {SHA12} (local/x): y"):
            self.sup.tick()
        self.assertIn("not on local/x", self.bot_result(rid)["why"])

    def test_accepted_runs_a_from_bot_deploy_unit_and_answers_when_it_ends(self):
        self.manual_deploys(3)
        self.status()
        rid = self.bot_request()
        with self.approve(f"DEPLOY harness {SHA12} (local/b9-finish): the B9 finish") as v:
            self.sup.tick()
        args = v.call_args[0]
        self.assertEqual((args[0], args[1], args[2], args[3]), (1700000000123, os.path.join(self.paths.home, "messages.jsonl"),
                                                                 os.path.join(self.paths.home, "sent.jsonl"), {"owner-uuid-0000"}))
        self.assertEqual(self.bot_result(rid)["decision"], "accepted")
        (argv,) = self.runs()
        self.assertIn(f"--unit=worker-deploy-{rid}", argv)
        self.assertEqual(argv[-2:], ["--run-request", os.path.join(self.paths.state, "deploy-requests", rid + ".json")])
        job = heartbeat.read_json(argv[-1])
        self.assertEqual((job["sha"], job["route"], job["skip_tests"]), (SHA, "bot", False))
        self.assertFalse(os.path.exists(os.path.join(self.paths.tasks, "deploy-requests", rid + ".json")))
        # a second request waits while the first runs
        r2 = self.bot_request()
        with self.approve(f"DEPLOY harness {SHA12} (local/b9-finish): again"):
            self.now[0] += 60
            self.sup.tick()
        self.assertIsNone(self.bot_result(r2))
        # the unit ends with a result
        self.fake.units[f"worker-deploy-{rid}"] = "inactive"
        heartbeat.write_json(argv[-1][:-5] + ".result.json", {"result": "ok", "summary": "DEPLOY ok"})
        self.now[0] += 60
        with mock.patch.object(deployreq.approvedmsg, "verify",
                               side_effect=deployreq.approvedmsg.Refused("used")):
            self.sup.tick()
        self.assertEqual(self.bot_result(rid)["decision"], "done")
        self.assertTrue(self.bot_result(rid)["final"])

    def test_at_most_three_a_day(self):
        self.manual_deploys(3)
        self.status()
        for i in range(4):
            rid = self.bot_request(ts=1700000000000 + i)
            with self.approve(f"DEPLOY harness {SHA12} (local/x): {i}"):
                self.sup.tick()
            s = self.sup.load_state()
            if s.get("deploy"):
                self.fake.units[s["deploy"]["unit"]] = "inactive"
                self.sup.tick()
            self.now[0] += 600
        self.assertEqual(self.bot_result(rid)["decision"], "refused")
        self.assertIn("at most 3", self.bot_result(rid)["why"])
        self.assertEqual(len(self.runs()), 3)

    def test_deferred_during_a_merge_step_then_refused(self):
        self.manual_deploys(3)
        self.status(flags={"merge_step": True})
        rid = self.bot_request()
        with self.approve(f"DEPLOY harness {SHA12} (local/x): y"):
            self.sup.tick()
            self.assertIsNone(self.bot_result(rid))
            self.now[0] += deployreq.DEFER_MAX + 1
            self.sup.tick()
        self.assertIn("merge step", self.bot_result(rid)["why"])
        self.assertFalse(self.runs())

    def test_malformed_request_is_refused_and_removed(self):
        rid = "P20261201120000-abcdef"
        heartbeat.write_json(os.path.join(self.paths.tasks, "deploy-requests", rid + ".json"),
                             {"id": rid, "sha12": "nothex", "approved_msg": 1})
        self.sup.tick()
        self.assertEqual(self.bot_result(rid)["decision"], "refused")
        self.assertFalse(os.listdir(os.path.join(self.paths.tasks, "deploy-requests")))


class UserRequests(Base):
    def test_owners_request_runs_with_its_log_in_the_request_dir(self):
        rid = self.user_request()
        self.sup.tick()
        self.assertEqual(self.user_result(rid)["decision"], "accepted")
        (argv,) = self.runs()
        out = os.path.join(self.env["SW_DEPLOY_REQUESTS"], rid + ".log")
        self.assertIn(f"--property=StandardOutput=append:{out}", argv)
        job = heartbeat.read_json(argv[-1])
        self.assertEqual((job["kind"], job["sha"], job["route"]), ("deploy", SHA, "user"))

    def test_request_from_another_user_is_refused(self):
        rid = self.user_request(owner="mallory")
        self.sup.tick()
        self.assertEqual(self.user_result(rid)["decision"], "refused")
        self.assertIn("mallory", self.user_result(rid)["why"])
        self.assertFalse(self.runs())

    def test_symlinked_request_is_refused(self):
        tgt = os.path.join(self.d, "elsewhere.json")
        rid = "R20261201120000-abcdef"
        with open(tgt, "w") as fh:
            json.dump({"id": rid, "kind": "rollback"}, fh)
        os.symlink(tgt, os.path.join(self.env["SW_DEPLOY_REQUESTS"], rid + ".json"))
        self.sup.tick()
        self.assertIn("regular file", self.user_result(rid)["why"])
        self.assertFalse(self.runs())

    def test_a_dir_others_can_reach_is_ignored(self):
        os.chmod(self.env["SW_DEPLOY_REQUESTS"], 0o3777)
        self.user_request()
        self.sup.tick()
        self.assertFalse(self.runs())

    def test_unknown_ref_is_refused(self):
        self.fake.git["rev-parse"] = None
        rid = self.user_request(ref="local/nope")
        self.sup.tick()
        self.assertIn("not a commit", self.user_result(rid)["why"])

    def test_failed_unit_start_is_reported(self):
        self.fake.run_rc = 1
        rid = self.user_request(kind="rollback")
        self.sup.tick()
        self.assertEqual(self.user_result(rid)["decision"], "failed")
        self.assertFalse(self.sup.load_state().get("deploy"))

    def test_a_unit_that_ends_without_a_result_fails(self):
        rid = self.user_request()
        self.sup.tick()
        self.fake.units[f"worker-deploy-{rid}"] = "inactive"
        self.sup.tick()
        self.assertEqual(self.user_result(rid)["decision"], "failed")
        self.assertIn("without a result", self.user_result(rid)["why"])


class RequestFile(unittest.TestCase):
    def test_request_cmd_writes_an_id_the_supervisor_accepts(self):
        d = tempfile.mkdtemp(prefix="sup-deploy-rq-")
        self.addCleanup(shutil.rmtree, d, True)
        rid, path = deployreq.request_cmd(d, "deploy", "local/x", clock=lambda: T0)
        self.assertRegex(rid, deployreq.USER_ID)
        with open(path) as fh:
            self.assertEqual(json.load(fh)["ref"], "local/x")


if __name__ == "__main__":
    unittest.main()
