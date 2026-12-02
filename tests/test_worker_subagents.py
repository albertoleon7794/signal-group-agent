"""Sub-agents in a worker run share the machine through wk-heavy: concurrent heavy steps from one
task queue on the reservation ledger instead of colliding. In the sandbox each command can get its
own pid namespace, so two steps may have the same pid in the same second: wk-heavy's reservation
names carry a random part, so they never share (and drop) one reservation."""
import json, os, subprocess, sys, time

from test_respolicy import WK_HEAVY, Machine


class ConcurrentHeavySteps(Machine):
    def start(self, seconds, wait_min="0.02"):
        env = dict(os.environ, WK_REPO="wallet", WK_RESERVE_GIB="8", WK_SYSTEMD_RUN="none",
                   WK_HEAVY_WAIT_MINUTES=wait_min, WK_HEAVY_POLL_SECONDS="0.2", PYTHONDONTWRITEBYTECODE="1")
        return subprocess.Popen([sys.executable, "-B", WK_HEAVY, "sh", "-c", f"sleep {seconds}; echo ran"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=self.dir)

    def reservations(self):
        try:
            with open(os.path.join(self.state, "reservations.json")) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def wait_for(self, n, timeout=20):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if len(self.reservations()) >= n:
                return True
            time.sleep(0.05)
        return False

    def test_second_step_waits_while_the_first_holds_the_memory(self):
        self.machine(mem_gib=14, load=1.0)                 # spare 6 GiB: one 4 GiB step fits, not two
        a = self.start(3)
        self.assertTrue(self.wait_for(1))
        b = self.start(0, wait_min="0.02")                  # gives up after ~1 s: the first still runs
        out_b, err_b = b.communicate(timeout=30)
        self.assertEqual(b.returncode, 75, err_b)
        self.assertNotIn("ran", out_b)
        out_a, _ = a.communicate(timeout=30)
        self.assertIn("ran", out_a)
        self.assertEqual(self.reservations(), {})
        c = self.start(0)                                   # now it fits
        self.assertIn("ran", c.communicate(timeout=30)[0])

    def test_two_steps_that_fit_hold_two_reservations(self):
        self.machine(mem_gib=20, load=1.0)                 # spare 12 GiB: both fit
        a, b = self.start(2), self.start(2)
        self.assertTrue(self.wait_for(2), self.reservations())
        names = list(self.reservations())
        self.assertEqual(len(set(names)), 2)
        self.assertTrue(all(n.startswith("wk-heavy-") and len(n.split("-")) == 5 for n in names), names)
        for p in (a, b):
            self.assertIn("ran", p.communicate(timeout=30)[0])
        self.assertEqual(self.reservations(), {})
