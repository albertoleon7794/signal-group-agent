"""install.sh --supervisor / --uninstall-supervisor: the worker supervisor's user units are rendered
from service/*.template and the timer is enabled, with a fake systemctl and a temp unit dir."""
import os, subprocess

from common import REPO, AgentHome

INSTALL = os.path.join(REPO, "install.sh")


class SupervisorUnits(AgentHome):
    def setUp(self):
        super().setUp()
        base = os.path.dirname(self.dir)
        self.units = os.path.join(base, "units")
        self.calls = os.path.join(base, "systemctl-calls")
        fake = os.path.join(base, "systemctl")
        with open(fake, "w") as fh:
            fh.write(f'#!/bin/sh\necho "$*" >> {self.calls}\n')
        os.chmod(fake, 0o755)
        self.env.update(SAS_SYSTEMCTL=fake, SAS_SYSTEMD_USER_DIR=self.units)

    def install(self, *args):
        r = subprocess.run(["bash", INSTALL, *args], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def test_install_renders_both_units_and_enables_the_timer(self):
        out = self.install("--supervisor")
        self.assertIn("timer enabled", out)
        with open(os.path.join(self.units, "signal-worker-supervisor.service")) as fh:
            svc = fh.read()
        self.assertIn(f"ExecStart=", svc)
        self.assertIn(f"{REPO}/worker/supervisor.py tick", svc)
        self.assertIn(f"Environment=SIGNAL_AGENT_HOME={self.dir}", svc)
        self.assertIn(f"Environment=SIGNAL_AGENT_DATA={self.dir}-data", svc)
        self.assertIn("Type=oneshot", svc)
        self.assertNotIn("@", svc.split("[Unit]", 1)[1])               # every placeholder filled
        with open(os.path.join(self.units, "signal-worker-supervisor.timer")) as fh:
            self.assertIn("OnUnitActiveSec=1min", fh.read())
        with open(self.calls) as fh:
            calls = fh.read().splitlines()
        self.assertEqual(calls, ["--user daemon-reload", "--user enable --now signal-worker-supervisor.timer"])
        self.install("--supervisor")                                    # idempotent
        self.install("--uninstall-supervisor")
        self.assertEqual(os.listdir(self.units), [])
        with open(self.calls) as fh:
            self.assertIn("--user disable --now signal-worker-supervisor.timer", fh.read())
