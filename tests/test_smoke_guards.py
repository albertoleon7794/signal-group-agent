"""tools/smoke_systemd.py's guards, without systemd: the unit-name prefix guard, the sandbox env checks, the
user-manager verdict, the leftover judgement, the phase table, --plan, and the supervisor child's own guard
(run against a fake systemctl on PATH, so nothing reaches a user manager)."""
import contextlib, io, json, os, shutil, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
import smoke_systemd as sm  # noqa: E402  (its module level runs nothing)

P = "smoke0a1b2c-"


class GuardUnit(unittest.TestCase):
    def test_sandbox_unit_allowed(self):
        self.assertEqual(sm.guard_unit(P + "signal-worker", P), P + "signal-worker")
        self.assertEqual(sm.guard_unit(P + "signal-worker.service", P), P + "signal-worker")

    def test_live_and_foreign_units_refused(self):
        for name in ("signal-worker", "signal-worker.service", "signal-worker-supervisor.service",
                     "signal-worker-supervisor.timer", "wktask-T1", "smoke000000-signal-worker", P, P + ".service",
                     P + "*", P + "a b", P + "x/y", "", None):
            with self.subTest(name=name), self.assertRaises(sm.GuardError):
                sm.guard_unit(name, P)

    def test_bad_prefix_refused(self):
        for prefix in ("", "signal-", "smoke-", "smokeXYZ123-", "smoke0a1b2c", None, "smoke0a1b2c-x-"):
            with self.subTest(prefix=prefix), self.assertRaises(sm.GuardError):
                sm.guard_unit("smoke0a1b2c-signal-worker", prefix)

    def test_smoke_prefix_is_random_and_valid(self):
        a = sm.Smoke(type("A", (), {})())
        b = sm.Smoke(type("A", (), {})())
        self.assertTrue(sm.PREFIX_RE.fullmatch(a.prefix))
        self.assertNotEqual(a.prefix, b.prefix)
        self.assertEqual(sm.guard_unit(a.unit, a.prefix), a.unit)


class SandboxEnv(unittest.TestCase):
    def setUp(self):
        self.sb = tempfile.mkdtemp(prefix="sga-smoke-guard-")
        self.addCleanup(shutil.rmtree, self.sb, True)

    def env(self, **kw):
        h = os.path.join(self.sb, "home")
        e = {"HOME": h, "SIGNAL_AGENT_HOME": os.path.join(h, ".signal-agent"),
             "SIGNAL_AGENT_DATA": os.path.join(h, ".signal-agent-data"),
             "SW_STATE_DIR": os.path.join(h, ".local", "state", "signal-worker")}
        e.update(kw)
        return e

    def test_all_inside(self):
        self.assertEqual(sm.sandbox_violations(self.env(), self.sb), [])

    def test_outside_missing_and_escapes(self):
        bad = sm.sandbox_violations(self.env(SIGNAL_AGENT_DATA="/home/x/.signal-agent-data", SW_STATE_DIR=""),
                                    self.sb)
        self.assertEqual([k for k, _ in bad], ["SIGNAL_AGENT_DATA", "SW_STATE_DIR"])
        e = self.env(SIGNAL_AGENT_HOME=os.path.join(self.sb, "..", "elsewhere"))     # .. escapes
        self.assertEqual([k for k, _ in sm.sandbox_violations(e, self.sb)], ["SIGNAL_AGENT_HOME"])
        e = self.env(HOME=self.sb)                                                   # the root itself is not inside
        self.assertEqual([k for k, _ in sm.sandbox_violations(e, self.sb)], ["HOME"])
        e = self.env(SIGNAL_AGENT_HOME=self.sb + "-sibling/x")                       # a prefix sibling is outside
        self.assertEqual([k for k, _ in sm.sandbox_violations(e, self.sb)], ["SIGNAL_AGENT_HOME"])

    def test_symlink_out_of_the_sandbox(self):
        out = tempfile.mkdtemp(prefix="sga-smoke-out-")
        self.addCleanup(shutil.rmtree, out, True)
        os.symlink(out, os.path.join(self.sb, "link"))
        e = self.env(SAS_STATE_DIR=os.path.join(self.sb, "link", "s"))
        self.assertEqual(sm.sandbox_violations(e, self.sb, sm.SANDBOX_KEYS + ("SAS_STATE_DIR",)),
                         [("SAS_STATE_DIR", e["SAS_STATE_DIR"])])

    def test_supervisor_env_is_sandboxed(self):
        s = sm.Smoke(type("A", (), {})())
        s.sb, s.unit_dir = self.sb, "/run/user/0/systemd/user"
        s.deploy_env = dict(self.env(), SW_SUPERVISOR_START="bash start.sh", SW_SYSTEMCTL="/fake", PATH="/usr/bin")
        e = s.supervisor_env()
        self.assertNotIn("SW_SUPERVISOR_START", e)
        self.assertNotIn("SW_SYSTEMCTL", e)
        self.assertEqual(e["SW_UNIT_NAME"], s.unit)
        self.assertEqual(e["SAS_SYSTEMD_USER_DIR"], s.unit_dir)
        self.assertTrue(e["SW_DEPLOY_REQUESTS"].startswith(self.sb + "/"))
        self.assertEqual(sm.sandbox_violations(e, self.sb), [])


class Health(unittest.TestCase):
    def test_verdict(self):
        self.assertEqual(sm.health_verdict({"ok": True, "state": "running", "failed": 0, "reason": "r"}), (True, "r"))
        ok, why = sm.health_verdict({"ok": True, "state": "degraded", "failed": 2})
        self.assertFalse(ok)
        self.assertIn("--allow-degraded", why)
        self.assertTrue(sm.health_verdict({"ok": True, "state": "degraded", "failed": 2}, allow_degraded=True)[0])
        self.assertEqual(sm.health_verdict({"ok": False, "reason": "frozen"}, allow_degraded=True), (False, "frozen"))
        self.assertFalse(sm.health_verdict(None)[0])


class Leftover(unittest.TestCase):
    def test_stopped_clean(self):
        f = {"ActiveState": "inactive", "SubState": "dead", "MainPID": 0, "ControlGroup": "", "cgroup": [],
             "dispatchers": [], "old_alive": []}
        self.assertEqual(sm.judge_unit(f, "stopped"), [])

    def test_stopped_with_leftovers(self):
        f = {"ActiveState": "active", "SubState": "running", "MainPID": 0,
             "ControlGroup": "/user.slice/x/" + P + "signal-worker.service", "cgroup": [(42, 100)],
             "dispatchers": [43], "old_alive": [43]}
        probs = sm.judge_unit(f, "stopped")
        self.assertEqual(len(probs), 4, probs)
        self.assertTrue(any("42" in p for p in probs))

    def test_handover(self):
        cg = "/user.slice/x/" + P + "signal-worker.service"
        good = {"ActiveState": "active", "SubState": "running", "MainPID": 50, "ControlGroup": cg,
                "cgroup": [(50, 1000), (51, 1001)], "main_start": 1000, "dispatchers": [50], "old_pids": [40],
                "old_alive": []}
        self.assertEqual(sm.judge_unit(good, "handover"), [])
        stale = dict(good, cgroup=[(50, 1000), (39, 900)])               # a helper of the old dispatcher survived
        self.assertIn("39", " ".join(sm.judge_unit(stale, "handover")))
        orphan = dict(good, dispatchers=[50, 40], old_alive=[40])        # the old dispatcher outside the cgroup
        self.assertEqual(len(sm.judge_unit(orphan, "handover")), 2)
        same = dict(good, MainPID=40)
        self.assertTrue(sm.judge_unit(same, "handover"))


class Table(unittest.TestCase):
    def test_phase_table(self):
        res = [("0", "a", True, ""), ("1", "b", True, ""), ("4", "c", True, ""), ("4", "d", False, "")]
        rows = {ln.split()[0]: ln.split()[1] for ln in sm.phase_table(res, err_phase="5")[1:]}
        self.assertEqual(rows["0"], "PASS")
        self.assertEqual(rows["4"], "FAIL")
        self.assertEqual(rows["5"], "FAIL")                               # stopped there without a check
        self.assertEqual(rows["9"], "NOT")                                # "NOT RUN"
        self.assertEqual(len(rows), len(sm.PHASES))

    def test_plan(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = sm.main(["--plan"])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertNotIn("BAD", buf.getvalue())
        self.assertIn("PHASE 9", buf.getvalue())


class SupervisorDriver(unittest.TestCase):
    """The child that runs Supervisor.start_dispatcher(): a fake `systemctl` first on PATH records every call."""

    def setUp(self):
        self.sb = tempfile.mkdtemp(prefix="sga-smoke-sup-")
        self.addCleanup(shutil.rmtree, self.sb, True)
        self.bin = os.path.join(self.sb, "bin")
        self.units = os.path.join(self.sb, "units")
        os.makedirs(self.bin)
        os.makedirs(self.units)
        self.calls = os.path.join(self.sb, "calls")
        with open(os.path.join(self.bin, "systemctl"), "w") as fh:
            fh.write(f'#!/bin/sh\necho "$*" >> {self.calls}\ncase "$*" in *is-active*) echo active;; esac\nexit 0\n')
        os.chmod(os.path.join(self.bin, "systemctl"), 0o755)
        self.unit = P + "signal-worker"
        with open(os.path.join(self.units, self.unit + ".service"), "w") as fh:
            fh.write("[Service]\n")
        h = os.path.join(self.sb, "home")
        self.env = {"PATH": self.bin + ":/usr/bin:/bin", "HOME": h, "SIGNAL_AGENT_HOME": os.path.join(h, ".sa"),
                    "SIGNAL_AGENT_DATA": os.path.join(h, ".sa-data"), "SW_STATE_DIR": os.path.join(h, "state"),
                    "SW_UNIT_NAME": self.unit, "SAS_SYSTEMD_USER_DIR": self.units,
                    "SW_DEPLOY_REQUESTS": os.path.join(self.sb, "req")}

    def drive(self, env, unit=None, prefix=P):
        r = subprocess.run([sys.executable, "-I", "-c", sm.SUPERVISOR_DRIVER, os.path.join(REPO, "worker"),
                            unit or self.unit, prefix, self.sb, self.units], env=env, capture_output=True, text=True,
                           timeout=60)
        try:
            with open(self.calls) as fh:
                calls = fh.read().splitlines()
        except OSError:
            calls = []
        return r, json.loads(r.stdout.strip().splitlines()[-1]), calls

    def test_starts_only_the_sandbox_unit(self):
        r, res, calls = self.drive(self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(res["ok"], res)
        self.assertEqual(calls, [f"--user reset-failed {self.unit}", f"--user start {self.unit}",
                                 f"--user is-active {self.unit}"])

    def test_live_unit_name_refused_before_any_call(self):
        for unit in ("signal-worker", "signal-worker-supervisor"):
            with self.subTest(unit=unit):
                r, res, calls = self.drive(dict(self.env, SW_UNIT_NAME=unit), unit=unit)
                self.assertEqual(r.returncode, 2)
                self.assertIn("guard", res["why"])
                self.assertEqual(calls, [])

    def test_unset_unit_name_refused(self):
        e = dict(self.env)
        del e["SW_UNIT_NAME"]                               # supervisor.UNIT falls back to signal-worker
        r, res, calls = self.drive(e)
        self.assertEqual(r.returncode, 2)
        self.assertIn("'signal-worker'", res["why"])
        self.assertEqual(calls, [])

    def test_env_outside_sandbox_refused(self):
        for k, v in (("SIGNAL_AGENT_DATA", "/nonexistent/.signal-agent-data"), ("SW_SUPERVISOR_START", "true"),
                     ("SW_SYSTEMCTL", os.path.join(self.bin, "systemctl")),
                     ("SAS_SYSTEMD_USER_DIR", os.path.join(self.sb, "other"))):
            with self.subTest(k=k):
                r, res, calls = self.drive(dict(self.env, **{k: v}))
                self.assertEqual(r.returncode, 2, res)
                self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
