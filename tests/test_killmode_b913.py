"""B9.13: the persistent signal-worker unit stops with KillMode=mixed, while tasks (wktask-*) and wk-builds
(wkbuild-*) are separate transient units that keep their own KillMode=control-group. The unit is rendered
into a temp dir and systemd-run is never called (subprocess.run is replaced while launching)."""
import os, re, shutil, subprocess, sys, tempfile, unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, os.path.join(REPO, "worker"))
import release  # noqa: E402
import taskunit  # noqa: E402
import broker  # noqa: E402


class PersistentUnit(unittest.TestCase):
    def test_rendered_unit_has_killmode_mixed_once(self):
        d = tempfile.mkdtemp(prefix="sga-killmode-")
        self.addCleanup(shutil.rmtree, d, True)
        body = release.render_unit(home=os.path.join(d, ".signal-agent"), path_env="/usr/bin", claude="/opt/claude",
                                   data=os.path.join(d, "data"))
        self.assertEqual(re.findall(r"(?m)^KillMode=.*$", body), ["KillMode=mixed"])
        p = release.write_unit(os.path.join(d, ".signal-agent"), os.path.join(d, "units"), log=lambda m: None,
                               path_env="/usr/bin", claude="/opt/claude", data=os.path.join(d, "data"))
        with open(p) as fh:
            self.assertIn("\nKillMode=mixed\n", fh.read())


class TransientUnits(unittest.TestCase):
    """taskunit.launch is how both a task and a wk-build (broker) start; record its systemd-run argv."""

    def launch(self, **kw):
        d = tempfile.mkdtemp(prefix="sga-killmode-")
        self.addCleanup(shutil.rmtree, d, True)
        calls = []

        def fake_run(argv, *a, **k):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "0\n", "")
        with mock.patch.object(taskunit.subprocess, "run", fake_run):
            taskunit.launch(kw.pop("tid"), ["true"], d, {"PATH": "/usr/bin"}, kw.pop("prompt"), os.path.join(d, "runs"),
                            60, **kw)
        (argv,) = [c for c in calls if "--user" in c and any(x.startswith("--unit=") for x in c)
                   and c[0] == taskunit.systemd_run()]
        return argv

    def check_separate(self, argv, unit):
        self.assertEqual(argv[0], taskunit.systemd_run())
        self.assertIn("--user", argv)
        self.assertIn(f"--unit={unit}", argv)
        props = [a for a in argv[:argv.index("--")] if a.startswith("--property=KillMode=")]
        self.assertEqual(props, ["--property=KillMode=control-group"])     # its own, never the dispatcher's mixed
        self.assertNotIn("KillMode=mixed", " ".join(argv))

    def test_task_is_its_own_unit(self):
        tid = "T20261201120000-abcdef"
        self.check_separate(self.launch(tid=tid, prompt="p\n"), taskunit.unit_name(tid))
        self.assertTrue(taskunit.unit_name(tid).startswith(taskunit.unit_prefix() + "wktask-"))

    def test_build_is_its_own_unit(self):
        unit = broker.unit_name("T20261201120000-abcdef", 1)
        self.assertTrue(unit.startswith(taskunit.unit_prefix() + "wkbuild-"))
        self.check_separate(self.launch(tid="1", prompt=None, unit=unit, kind="build", runtime_max=100), unit)

    def test_broker_starts_builds_through_taskunit_launch(self):
        with open(os.path.join(REPO, "worker", "broker.py")) as fh:
            src = fh.read()
        self.assertIn("taskunit.launch(", src)
        self.assertNotIn("KillMode=mixed", src)
        self.assertNotRegex(src, r"systemd-run\"?,\s*\"--scope")         # never a scope inside the dispatcher's cgroup


if __name__ == "__main__":
    unittest.main()
