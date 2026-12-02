"""SW_UNIT_NAME and SW_UNIT_PREFIX: a smoke run on the real user manager (tools/smoke_systemd.py) names its
dispatcher unit and its task and build units so they never match a live unit's name or `wktask-*` glob.
Unset, every name is exactly what it was (signal-worker, wktask-<id>, wkbuild-<id>-<n>)."""
import json, os, subprocess, sys, tempfile, unittest

from common import REPO

PROBE = """
import json, os, sys
sys.path[:0] = [os.path.join(%(repo)r, "worker"), os.path.join(%(repo)r, "tools")]
import taskunit, broker, release, workerdeploy
os.environ["SW_ALLOW_FOREGROUND"] = "0"
import dispatch
print(json.dumps({"task": taskunit.unit_name("T1"), "build": broker.unit_name("T1", 2),
                  "unit_file": release.UNIT_NAME, "deploy_unit": workerdeploy.UNIT, "worker_unit": dispatch.WORKER_UNIT,
                  "outside": dispatch.outside_unit()}))
"""


class UnitNames(unittest.TestCase):
    def probe(self, cgroup, **env):
        d = tempfile.mkdtemp(prefix="unitnames-")
        self.addCleanup(__import__("shutil").rmtree, d, True)
        cg = os.path.join(d, "cgroup")
        with open(cg, "w") as fh:
            fh.write(f"0::/user.slice/user-1001.slice/user@1001.service/app.slice/{cgroup}\n")
        e = {k: v for k, v in os.environ.items() if k not in ("SW_UNIT_NAME", "SW_UNIT_PREFIX")}
        e.update(env, HOME=d, SW_CGROUP_FILE=cg, PYTHONDONTWRITEBYTECODE="1", SIGNAL_AGENT_HOME=os.path.join(d, "a"))
        r = subprocess.run([sys.executable, "-c", PROBE % {"repo": REPO}], env=e, capture_output=True, text=True,
                           timeout=60)
        return r, (json.loads(r.stdout) if r.returncode == 0 else None)

    def test_defaults_are_unchanged(self):
        r, v = self.probe("signal-worker.service")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((v["task"], v["build"], v["unit_file"], v["deploy_unit"], v["worker_unit"]),
                         ("wktask-T1", "wkbuild-T1-2", "signal-worker.service", "signal-worker", "signal-worker"))
        self.assertIsNone(v["outside"])

    def test_overrides_rename_every_unit_and_the_cgroup_check(self):
        r, v = self.probe("smokeab12-signal-worker.service", SW_UNIT_NAME="smokeab12-signal-worker",
                          SW_UNIT_PREFIX="smokeab12-")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((v["task"], v["build"], v["unit_file"], v["deploy_unit"], v["worker_unit"]),
                         ("smokeab12-wktask-T1", "smokeab12-wkbuild-T1-2", "smokeab12-signal-worker.service",
                          "smokeab12-signal-worker", "smokeab12-signal-worker"))
        self.assertIsNone(v["outside"])
        for name in (v["task"], v["build"]):                   # never inside the live globs
            self.assertFalse(name.startswith(("wktask-", "wkbuild-", "signal-worker")))

    def test_a_renamed_dispatcher_in_the_live_unit_is_refused(self):
        r, v = self.probe("signal-worker.service", SW_UNIT_NAME="smokeab12-signal-worker")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("not running inside smokeab12-signal-worker.service", v["outside"])

    def test_a_bad_prefix_or_name_is_refused_not_ignored(self):
        for env in ({"SW_UNIT_PREFIX": "a b"}, {"SW_UNIT_PREFIX": "x/"}, {"SW_UNIT_NAME": "a;b"}):
            r, _ = self.probe("signal-worker.service", **env)
            self.assertNotEqual(r.returncode, 0, env)
            self.assertIn("ValueError", r.stderr)

    def test_the_unit_carries_the_overrides_only_when_set(self):
        sys.path.insert(0, os.path.join(REPO, "tools"))
        import release
        saved = {k: os.environ.pop(k, None) for k in release.UNIT_ENV}
        try:
            plain = release.render_unit("/h/a", path_env="/usr/bin", claude="/bin/claude", data="/h/d")
            self.assertNotIn("SW_UNIT", plain)
            os.environ.update(SW_UNIT_NAME="smokeab12-signal-worker", SW_UNIT_PREFIX="smokeab12-")
            body = release.render_unit("/h/a", path_env="/usr/bin", claude="/bin/claude", data="/h/d")
            self.assertIn('Environment="SW_UNIT_NAME=smokeab12-signal-worker"\n', body)
            self.assertIn('Environment="SW_UNIT_PREFIX=smokeab12-"\n', body)
            self.assertEqual(body.replace('Environment="SW_UNIT_NAME=smokeab12-signal-worker"\n', "")
                             .replace('Environment="SW_UNIT_PREFIX=smokeab12-"\n', ""), plain)
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
