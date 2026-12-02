"""B9.13 (blue/green finish), against test_worker_deploy's fake Host and simulated unit: worker-deploy's warn-only
shadow diff (A-B9.7-4), and its refusal when the unit's environment (file plus drop-ins) differs from its own
(tools/unitenv.py). Nothing here runs systemctl or touches ~/.signal-agent*: every path is in a temp dir."""
import json, os, shutil, subprocess, sys, tempfile, types, unittest
from unittest import mock

from test_worker_deploy import SRC, Base, FakeHost, workerdeploy, release, setUpModule, tearDownModule  # noqa: F401


class ShadowHost(FakeHost):
    """FakeHost whose `dispatch.py --shadow` answer depends on the release: w.shadow[sha12] is the summary,
    w.shadow_rc[sha12] the exit status."""

    def run(self, argv, timeout=120, env=None, cwd=None):
        a = list(argv)
        script = next((x for x in a if x.endswith(".py")), "")
        if script.endswith("dispatch.py") and "--shadow" in a:
            self.w.calls.append(a + [f"timeout={timeout}"])
            rel = os.path.basename(os.path.dirname(os.path.dirname(script)))
            doc = self.w.shadow.get(rel, {"ok": True, "stub_calls": [], "refused": []})
            rc = self.w.shadow_rc.get(rel, 0)
            return subprocess.CompletedProcess(a, rc, doc if isinstance(doc, str) else json.dumps(doc), "boom")
        return super().run(argv, timeout=timeout, env=env, cwd=cwd)


def summary(*calls, refused=(), events=()):
    return {"ok": True, "stub_calls": [{"tool": t, "argv": v} for t, v in calls],
            "refused": [{"event": e} for e in refused], "events": list(events)}


class ShadowDiffFunctions(unittest.TestCase):
    def test_actions_read_the_summary_like_worker_shadow(self):
        doc = summary(("gh", ["--repo", "x", "pr", "view"]), ("git", ["fetch"]), refused=["write"], events=["poll"])
        self.assertEqual(workerdeploy.shadow_actions(doc), ["call gh x", "call git fetch", "refused write", "log poll"])
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "worker"))
        import shadow                                  # the two readings must agree
        self.assertEqual(workerdeploy.shadow_actions(doc), shadow.actions(doc))

    def test_diff_counts_repeats_and_is_sorted(self):
        old = summary(("git", ["fetch"]), ("git", ["fetch"]), ("gh", ["pr"]))
        new = summary(("git", ["fetch"]), ("bun", ["test"]), refused=["kill"])
        self.assertEqual(workerdeploy.shadow_diff(old, new),
                         ["- call gh pr", "- call git fetch", "+ call bun test", "+ refused kill"])
        self.assertEqual(workerdeploy.shadow_diff(old, old), [])

    def test_malformed_entries_do_not_raise(self):
        self.assertEqual(workerdeploy.shadow_actions({"stub_calls": ["x", None], "refused": [3]}),
                         ["call None", "call None", "refused None"])


class ShadowDiffGate(Base):
    def setUp(self):
        super().setUp()
        self.host = ShadowHost(self.w)
        self.w.shadow, self.w.shadow_rc = {}, {}
        self.a12, self.b12 = SRC["A"][:12], SRC["B"][:12]

    def blue_with_shadow(self):
        self.blue()
        with open(os.path.join(self.p.rel(self.a12), "worker", "dispatch.py"), "w") as fh:
            fh.write("# handles --shadow-pass\n")

    def shadow_calls(self):
        return [c for c in self.w.calls if "--shadow" in c]

    def test_differences_are_a_warning_and_recorded_never_a_refusal(self):
        self.blue_with_shadow()
        self.w.shadow[self.a12] = summary(("git", ["fetch"]))
        self.w.shadow[self.b12] = summary(("git", ["fetch"]), ("gh", ["pr"]), refused=["kill"])
        self.assertEqual(self.deploy(), 0, self.text)
        self.assertIn(f"WARN shadow: 2 difference(s) from {self.a12}'s pass", self.text)
        self.assertIn("shadow diff: + call gh pr", self.text)
        self.assertIn("[6/12] G3 shadow pass ok", self.text)
        rec = self.deploys()[-1]
        self.assertEqual(rec["result"], "ok")
        self.assertEqual(rec["shadow_diff"], {"against": self.a12, "n": 2,
                                              "diff": ["+ call gh pr", "+ refused kill"]})
        old_call = [c for c in self.shadow_calls() if f"/{self.a12}/worker/dispatch.py" in " ".join(c)]
        self.assertEqual(len(old_call), 1)
        self.assertIn("-I", old_call[0])                    # blue's code, in its own interpreter, bounded
        self.assertIn("timeout=300", old_call[0])

    def test_no_difference_is_quiet(self):
        self.blue_with_shadow()
        self.assertEqual(self.deploy(), 0, self.text)
        self.assertNotIn("WARN shadow", self.text)
        self.assertIn("shadow: no difference", self.text)
        self.assertEqual(self.deploys()[-1]["shadow_diff"], {"against": self.a12, "n": 0, "diff": []})

    def test_blue_pass_failing_is_a_warning_not_a_refusal(self):
        self.blue_with_shadow()
        self.w.shadow[self.a12] = "not json"
        self.w.shadow_rc[self.a12] = 1
        self.assertEqual(self.deploy(), 0, self.text)
        self.assertIn(f"WARN shadow: no comparison with {self.a12}", self.text)
        sd = self.deploys()[-1]["shadow_diff"]
        self.assertEqual(sd["against"], self.a12)
        self.assertIn("boom", sd["error"])

    def test_blue_pass_timing_out_is_a_warning(self):
        self.blue_with_shadow()
        self.w.shadow[self.a12] = ""
        self.w.shadow_rc[self.a12] = 124
        self.assertEqual(self.deploy(), 0, self.text)
        self.assertIn("WARN shadow: no comparison", self.text)

    def test_old_release_without_a_shadow_pass_is_skipped(self):
        self.blue()
        self.assertEqual(self.deploy(), 0, self.text)
        self.assertEqual(len(self.shadow_calls()), 1)       # green's only
        self.assertEqual(self.deploys()[-1]["shadow_diff"], {"skipped": "no old release with a shadow pass"})

    def test_green_pass_failing_still_refuses(self):
        self.blue_with_shadow()
        self.w.shadow[self.b12] = {"ok": False, "error": "cannot read tasks/x.json"}
        self.w.shadow_rc[self.b12] = 1
        self.assertEqual(self.deploy(), 1)
        self.assertIn("[6/12] G3 shadow pass FAIL: cannot read tasks/x.json", self.text)

    def test_no_release_code_is_imported(self):
        with open(workerdeploy.__file__) as fh:
            src = fh.read()
        self.assertNotIn("import shadow", src)
        self.assertNotIn("sys.path.insert(0, os.path.join(rel_dir", src)


# ------------------------------------------------------------------------------------------ unit env

import unitenv  # noqa: E402  (tools/ is on sys.path via test_worker_deploy)
HERE = os.path.dirname(os.path.realpath(__file__))


class UnitEnvParse(unittest.TestCase):
    def env(self, *texts, home="/home/u"):
        env, notes = {}, []
        for i, t in enumerate(texts):
            unitenv.apply(t, env, home, notes, f"f{i}")
        self.notes = notes
        return env

    def test_quoting_and_several_assignments_per_line(self):
        env = self.env('[Service]\nEnvironment="A=x y" B=2 \'C=it"s\' "D=q\\"uote" E=a\\ b\n')
        self.assertEqual(env, {"A": "x y", "B": "2", "C": 'it"s', "D": 'q"uote', "E": "a b"})

    def test_later_overrides_earlier_and_other_sections_are_ignored(self):
        env = self.env("[Unit]\nEnvironment=A=unit-section\n[Service]\nEnvironment=A=1 B=1\n# Environment=A=c\n"
                       "; Environment=A=c\nEnvironment=A=2\n[Install]\nEnvironment=B=3\n")
        self.assertEqual(env, {"A": "2", "B": "1"})

    def test_empty_assignment_resets(self):
        self.assertEqual(self.env("[Service]\nEnvironment=A=1\n", "[Service]\nEnvironment=\nEnvironment=B=2\n"),
                         {"B": "2"})

    def test_specifiers_and_continuation(self):
        env = self.env('[Service]\nEnvironment="P=/opt/50%%/x" "H=%h/.signal-agent" \\\n  Q=1\n')
        self.assertEqual(env, {"P": "/opt/50%/x", "H": "/home/u/.signal-agent", "Q": "1"})

    def test_what_is_not_read_is_a_note(self):
        env = self.env('[Service]\nEnvironmentFile=/etc/x\nEnvironment="A=open\nEnvironment=notanassignment B=%u\n')
        self.assertEqual(env, {"B": "%u"})
        self.assertEqual(len(self.notes), 4, self.notes)       # EnvironmentFile, open quote, non-assignment, %u

    def test_release_escaping_round_trips(self):
        sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
        v = '/tmp/a b/50%/q"x\\y'
        env = self.env(f'[Service]\nEnvironment="K={release._unit_value(v)}"\n')
        self.assertEqual(env["K"], v)

    def test_dropins_in_lexical_order(self):
        d = tempfile.mkdtemp(prefix="sga-unitenv-")
        self.addCleanup(shutil.rmtree, d, True)
        u = os.path.join(d, "x.service")
        with open(u, "w") as fh:
            fh.write("[Service]\nEnvironment=A=unit B=unit C=unit\n")
        os.makedirs(u + ".d")
        for name, body in (("20-b.conf", "A=b"), ("10-a.conf", "A=a B=a"), ("z.conf.disabled", "C=no"),
                           ("30-c.conf", "C=c")):
            with open(os.path.join(u + ".d", name), "w") as fh:
                fh.write(f"[Service]\nEnvironment={body}\n")
        env, src, notes, files = unitenv.unit_env(u)
        self.assertEqual(env, {"A": "b", "B": "a", "C": "c"})
        self.assertEqual(src["A"], "x.service.d/20-b.conf")
        self.assertEqual([os.path.basename(f) for f in files], ["x.service", "10-a.conf", "20-b.conf", "30-c.conf"])
        env2, *_ = unitenv.unit_env(u, text="[Service]\nEnvironment=D=given\n")   # the bootstrap's unit-to-be
        self.assertEqual(env2, {"D": "given", "A": "b", "B": "a", "C": "c"})

    def test_defaults_are_start_sh_defaults(self):
        eff = unitenv.effective({"SW_STATE_DIR": ""}, "/home/u")
        self.assertEqual(eff, {"SIGNAL_AGENT_HOME": "/home/u/.signal-agent",
                               "SIGNAL_AGENT_DATA": "/home/u/.signal-agent-data",
                               "SW_STATE_DIR": "/home/u/.local/state/signal-worker",
                               "SW_RO_DIR": "/home/u/.signal-worker-ro", "SW_UNIT_PREFIX": "",
                               "SW_HANDOVER_DEFER_SECONDS": "600"})
        # start.sh appends "-data" to the home as given, so a trailing slash there is a different dir
        self.assertEqual(unitenv.effective({"SIGNAL_AGENT_HOME": "/a/h"}, "/x")["SIGNAL_AGENT_DATA"], "/a/h-data")
        self.assertEqual(unitenv.effective({"SIGNAL_AGENT_HOME": "/a/h/"}, "/x")["SIGNAL_AGENT_DATA"], "/a/h/-data")
        with open(os.path.join(os.path.dirname(HERE), "worker", "start.sh")) as fh:
            sh = fh.read()                         # the defaults above are start.sh's own
        for line in ("AGENT_HOME=${SIGNAL_AGENT_HOME:-$HOME/.signal-agent}", "AGENT_DATA=${SIGNAL_AGENT_DATA:-$AGENT_HOME-data}",
                     "STATE_DIR=${SW_STATE_DIR:-$HOME/.local/state/signal-worker}",
                     "RO_DIR=${SW_RO_DIR:-$HOME/.signal-worker-ro}"):
            self.assertIn(line, sh)

    def test_differences_normalize(self):
        unit = unitenv.effective({"SW_STATE_DIR": "/s/", "SW_HANDOVER_DEFER_SECONDS": "60"}, "/h")
        own = {"SIGNAL_AGENT_HOME": "/h/.signal-agent", "SIGNAL_AGENT_DATA": "/h/.signal-agent-data",
               "SW_STATE_DIR": "/s", "SW_RO_DIR": "/h/.signal-worker-ro", "SW_UNIT_PREFIX": "",
               "SW_HANDOVER_DEFER_SECONDS": 60.0}
        self.assertEqual(unitenv.differences(unit, own), [])
        own["SW_UNIT_PREFIX"] = "smoke1-"
        self.assertEqual(unitenv.differences(unit, own), [("SW_UNIT_PREFIX", "", "smoke1-")])


class UnitEnvGate(Base):
    def dropin(self, name, body):
        with open(os.path.join(self.p.unit_file + ".d", name), "w") as fh:
            fh.write("[Service]\n" + body + "\n")

    def test_match_deploys(self):
        self.blue()
        self.assertEqual(self.deploy(), 0, self.text)
        self.assertIn("unit env: SIGNAL_AGENT_HOME, SIGNAL_AGENT_DATA, SW_STATE_DIR", self.text)

    def test_mismatch_in_the_unit_refuses_with_both_values_and_the_fix(self):
        self.blue()
        with open(self.p.unit_file, "a") as fh:
            fh.write('Environment="SW_RO_DIR=/elsewhere/ro"\n')          # the drop-in still wins
        self.dropin("zz-other.conf", 'Environment="SW_STATE_DIR=/elsewhere/state"')
        rc = self.deploy()
        self.assertEqual(rc, 1, self.text)
        self.assertIn("[1/12] lock, resolve, fast-forward, load FAIL: the unit's environment differs", self.text)
        self.assertIn(f"SW_STATE_DIR is '/elsewhere/state' for the unit (set in signal-worker.service.d/"
                      f"zz-other.conf) but '{self.p.state}' for worker-deploy", self.text)
        self.assertNotIn("SW_RO_DIR is", self.text)
        self.assertIn("Fix: run worker-deploy with the unit's values (e.g. `SW_STATE_DIR=/elsewhere/state", self.text)
        self.assertIn("daemon-reload", self.text)
        self.assertEqual(self.w.signals, [])
        self.assertEqual(release.current(self.p.home), SRC["A"][:12])
        self.assertEqual(self.deploys()[-1]["result"], "refused")

    def test_dropin_override_fixes_the_unit(self):
        self.blue()
        with open(self.p.unit_file, "a") as fh:
            fh.write('Environment="SW_UNIT_PREFIX=old-"\n')
        self.assertEqual(self.deploy(), 1)
        self.assertIn("SW_UNIT_PREFIX is 'old-' for the unit", self.text)
        self.dropin("90-fix.conf", "Environment=SW_UNIT_PREFIX=")
        self.assertEqual(self.deploy(), 0, self.text)

    def test_unset_means_start_sh_default(self):
        self.blue()
        os.remove(os.path.join(self.p.unit_file + ".d", "test.conf"))
        self.assertEqual(self.deploy(), 1)
        home = os.path.expanduser("~")
        self.assertIn(f"SW_STATE_DIR is '{home}/.local/state/signal-worker' for the unit (unset there: start.sh's "
                      "default)", self.text)
        self.assertIn("SW_HANDOVER_DEFER_SECONDS is '600' for the unit (unset there: start.sh's default) but '60'",
                      self.text)

    def test_unit_home_drives_the_defaults(self):
        self.blue()
        fake_home = os.path.join(self.dir, "fakehome")
        self.dropin("test.conf", f'Environment="HOME={fake_home}" SW_HANDOVER_DEFER_SECONDS=60')
        self.p.state = os.path.join(fake_home, ".local", "state", "signal-worker")
        self.p.ro = os.path.join(fake_home, ".signal-worker-ro")
        d = workerdeploy.Deploy(types.SimpleNamespace(execute=False), self.host, self.p, out=lambda m: None)
        d.unit_env_check(1, "x")                                      # no Refused

    def test_rollback_checks_too(self):
        self.blue()
        self.assertEqual(self.deploy(), 0, self.text)
        self.dropin("zz-other.conf", "Environment=SW_HANDOVER_DEFER_SECONDS=5")
        self.assertEqual(self.run_tool("--rollback", "--execute", "--yes"), 1)
        self.assertIn("SW_HANDOVER_DEFER_SECONDS is '5'", self.text)

    def test_bootstrap_compares_the_unit_it_would_write_plus_existing_dropins(self):
        os.remove(self.p.unit_file)
        rc = self.run_tool("--bootstrap", SRC["B"], "--repo", SRC["repo"], "--skip-tests")
        self.assertEqual(rc, 0, self.text)
        self.assertIn("unit env: ", self.text)
        os.remove(os.path.join(self.p.unit_file + ".d", "test.conf"))
        rc = self.run_tool("--bootstrap", SRC["B"], "--repo", SRC["repo"], "--skip-tests")
        self.assertEqual(rc, 1)
        self.assertIn("the unit worker-deploy is about to write", self.text)
        self.assertIn("SW_STATE_DIR is", self.text)
        self.assertFalse(os.path.exists(self.p.unit_file))            # a refusal writes nothing


class SmokeDropin(unittest.TestCase):
    """tools/smoke_systemd.py's own write_dropin(): its sandbox drop-in must satisfy the check, both for the
    bootstrap (render_unit + drop-in) and for the deploys after it (the written unit + drop-in)."""

    def test_smoke_dropin_passes(self):
        sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
        import smoke_systemd                                      # noqa: E402  (its module level runs nothing)
        base = tempfile.mkdtemp(prefix="sga-smoke-dropin-")
        self.addCleanup(shutil.rmtree, base, True)
        sb, prefix = os.path.join(base, "sb 50%"), "smoke0a1b2c-"      # a space and a % on purpose
        h = os.path.join(sb, "home")
        unit_env = {"SW_UNIT_NAME": "signal-worker", "SW_UNIT_PREFIX": prefix, "HOME": h,
                    "SW_STATE_DIR": os.path.join(h, ".local", "state", "signal-worker"),
                    "SW_RO_DIR": os.path.join(h, ".signal-worker-ro"), "SIGNAL_AGENT_HOME": os.path.join(h, ".signal-agent"),
                    "SIGNAL_AGENT_DATA": os.path.join(h, ".signal-agent-data"), "SW_HANDOVER_DEFER_SECONDS": "15",
                    "SW_POLL_SECONDS": "2", "PYTHONDONTWRITEBYTECODE": "1"}
        deploy_env = dict(unit_env, PATH="/sb/bin:/usr/bin", SAS_SYSTEMD_USER_DIR=os.path.join(base, "units"))
        stand_in = types.SimpleNamespace(unit_dir=deploy_env["SAS_SYSTEMD_USER_DIR"], made_unit_dir=False,
                                         unit="signal-worker", deploy_env=deploy_env, unit_env=unit_env,
                                         unit_written=False)
        smoke_systemd.Smoke.write_dropin(stand_in)
        self.assertTrue(os.path.isfile(os.path.join(stand_in.unit_dir, "signal-worker.service.d", "smoke.conf")))
        p = workerdeploy.Paths(deploy_env)
        with mock.patch.object(workerdeploy, "UNIT_PREFIX", prefix), \
                mock.patch.dict(os.environ, {"SW_UNIT_PREFIX": prefix, "SW_HANDOVER_DEFER_SECONDS": "15",
                                             "HOME": h}):
            d = workerdeploy.Deploy(types.SimpleNamespace(execute=False), None, p, out=lambda m: None)
            d.unit_env_check(1, "bootstrap", bootstrap=True)        # render_unit + the smoke's drop-in
            release.write_unit(p.home, p.unit_dir, log=lambda m: None, data=p.data)
            d.unit_env_check(1, "deploy")                           # the written unit + the drop-in
            self.assertTrue(any("unit env:" in x and "1 drop-in" in x for x in d.lines), d.lines)
            p.state = os.path.join(base, "other")                    # and a real difference is still seen
            with self.assertRaises(workerdeploy.Refused):
                d.unit_env_check(1, "deploy")


if __name__ == "__main__":
    unittest.main()
