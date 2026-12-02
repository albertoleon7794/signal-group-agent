"""The machine-load policy (worker/bin/respolicy.py) and wk-heavy, against fake /proc files in a
temp dir. Nothing here reads the real machine's numbers or touches the real cache dir."""
import importlib.util, json, os, shutil, subprocess, sys, tempfile, unittest

from common import REPO

BIN = os.path.join(REPO, "worker", "bin")
WK_HEAVY = os.path.join(BIN, "wk-heavy")


def load():
    spec = importlib.util.spec_from_file_location("respolicy_under_test", os.path.join(BIN, "respolicy.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(mod)
    return mod


class Machine(unittest.TestCase):
    """A fake machine: meminfo, loadavg, vmstat, nproc 8, and a state dir, all through RES_*."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="respolicy-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.state = os.path.join(self.dir, "state")
        self.saved = {k: os.environ.get(k) for k in ("RES_MEMINFO", "RES_LOADAVG", "RES_VMSTAT", "RES_NPROC",
                                                     "RES_STATE_DIR", "RES_SWAP_SAMPLE_SECONDS")}
        self.addCleanup(self._restore)
        self.env = {"RES_MEMINFO": self.p("meminfo"), "RES_LOADAVG": self.p("loadavg"), "RES_VMSTAT": self.p("vmstat"),
                    "RES_NPROC": "8", "RES_STATE_DIR": self.state, "RES_SWAP_SAMPLE_SECONDS": "0"}
        os.environ.update(self.env)
        self.machine()
        self.rp = load()

    def _restore(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def p(self, name):
        return os.path.join(self.dir, name)

    def machine(self, mem_gib=32, load=1.0, swap=(0, 0)):
        with open(self.p("meminfo"), "w") as fh:
            fh.write(f"MemTotal: 67108864 kB\nMemFree: 1000 kB\nMemAvailable: {int(mem_gib * 1048576)} kB\n")
        with open(self.p("loadavg"), "w") as fh:
            fh.write(f"{load} {load} {load} 2/300 999\n")
        with open(self.p("vmstat"), "w") as fh:
            fh.write(f"nr_free_pages 1\npswpin {swap[0]}\npswpout {swap[1]}\n")


class Policy(Machine):
    def test_reads_the_machine_and_fails_closed(self):
        self.assertAlmostEqual(self.rp.mem_available() / self.rp.GIB, 32, places=3)
        self.assertEqual(self.rp.load1(), 1.0)
        self.assertEqual(self.rp.nproc(), 8)
        os.environ["RES_MEMINFO"] = self.p("missing")
        os.environ["RES_LOADAVG"] = self.p("missing")
        self.assertEqual(self.rp.mem_available(), 0)
        self.assertEqual(self.rp.load1(), float("inf"))

    def test_swap_activity_is_a_rising_counter(self):
        calls = []

        def sleep(_s):                                     # swap moves while we "wait"
            calls.append(1)
            self.machine(swap=(5000, 5000))
        self.assertTrue(self.rp.swap_active(sample_seconds=3, sleep=sleep))
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.rp.swap_active(sample_seconds=3, sleep=lambda s: None))   # big but steady
        self.machine(swap=(10, 10))
        self.assertFalse(self.rp.swap_active(sample_seconds=3, sleep=lambda s: self.machine(swap=(20, 20))))

    def test_normalise_drops_job_counts_and_paths(self):
        n = self.rp.normalise
        self.assertEqual(n(["/usr/bin/cargo", "build", "-j", "8", "--release"]), "cargo build --release")
        self.assertEqual(n(["cargo", "build", "-j8", "--jobs=4"]), "cargo build")
        self.assertEqual(n(["FOO=1", "yarn", "test"]), "yarn test")

    def test_estimate_history_then_preset_then_default(self):
        rp = self.rp
        self.assertEqual(rp.estimate_gib("wallet", "make all"), (4.0, "default"))
        self.assertEqual(rp.estimate_gib("wallet", "cargo clippy --all-targets --all-features")[0], 14.0)
        self.assertEqual(rp.estimate_gib("wallet", "cargo doc --no-deps")[0], 28.0)
        self.assertEqual(rp.estimate_gib("wallet", "yarn install")[0], 4.0)
        self.assertEqual(rp.estimate_gib("wallet", "npx tsc --noEmit")[0], 4.0)
        for peak in (9, 1, 2, 3, 4, 5, 6):                 # only the last 5 count: 2..6
            rp.record_peak("wallet", "make all", peak)
        gib, src = rp.estimate_gib("wallet", "make all")
        self.assertEqual(gib, 7.5)                         # max(2..6) x 1.25
        self.assertIn("history (5 run(s)", src)
        self.assertEqual(rp.estimate_gib("other", "make all"), (4.0, "default"))       # keyed by repo
        rp.record_peak("wallet", "cargo doc --no-deps", 10)
        self.assertEqual(rp.estimate_gib("wallet", "cargo doc --no-deps")[0], 12.5)    # history beats preset

    def test_admission_counts_reserve_and_running_reservations(self):
        rp = self.rp
        self.machine(mem_gib=24)                           # 24 - 8 reserve = 16 spare
        ok, spare, _ = rp.try_reserve("a", 10, 8)
        self.assertTrue(ok)
        self.assertAlmostEqual(spare, 16)
        ok, spare, why = rp.try_reserve("b", 10, 8)        # 16 - 10 = 6 < 10: the same memory is not counted twice
        self.assertFalse(ok)
        self.assertIn("reserved 10.0", why)
        self.assertTrue(rp.try_reserve("c", 5, 8)[0])      # but a smaller step fits alongside
        self.assertEqual(rp.reserved_gib(), 15)
        rp.release("a")
        self.assertTrue(rp.try_reserve("b", 10, 8)[0])
        self.assertFalse(rp.check(4, 8)[0])                # 16 - 15 = 1 < 4

    def test_reservations_live_as_long_as_their_holder(self):
        rp = self.rp
        code = ("import sys, time; sys.path.insert(0, %r); import respolicy as rp; "
                "ok = rp.try_reserve('other', 6, 8)[0]; print(ok, flush=True); time.sleep(float(sys.argv[1]))") % BIN
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        p = subprocess.Popen([sys.executable, "-B", "-c", code, "30"], env=env, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(p.stdout.readline().strip(), "True")
            self.assertEqual(rp.reserved_gib(), 6)          # held by another (possibly sandboxed) process
        finally:
            p.kill()
            p.wait()
            p.stdout.close()
        self.assertEqual(rp.reserved_gib(), 0)             # it ended without releasing: the lock is gone
        with open(os.path.join(self.state, "reservations.json")) as fh:
            self.assertEqual(json.load(fh), {})

    def test_load_and_swap_refuse(self):
        rp = self.rp
        self.machine(mem_gib=64, load=8.0)
        ok, _, why = rp.check(4, 8)
        self.assertFalse(ok)
        self.assertIn("not below nproc 8", why)
        self.machine(mem_gib=64, load=7.9)
        self.assertTrue(rp.check(4, 8)[0])
        self.assertIn("swap", rp.check(4, 8, swap=True)[2])

    def test_wait_is_bounded(self):
        t = [0.0]
        sleeps = []

        def sleep(s):
            sleeps.append(s)
            t[0] += s
        ok, _, why, waited = self.rp.wait_for_admission(lambda: (False, 0, "busy"), 60, 30, sleep=sleep,
                                                        clock=lambda: t[0])
        self.assertFalse(ok)
        self.assertEqual(sleeps, [30, 30])
        self.assertEqual(waited, 60)
        answers = iter([(False, 0, "busy"), (True, 9, "ok")])
        ok, spare, _, _ = self.rp.wait_for_admission(lambda: next(answers), 60, 30, sleep=sleep, clock=lambda: t[0])
        self.assertTrue(ok)
        self.assertEqual(spare, 9)

    def test_jobs_from_free_cores_and_spare_memory(self):
        j = self.rp.jobs
        self.assertEqual(j("cargo", 100, n=8, load=0), 8)      # cores bound
        self.assertEqual(j("cargo", 7, n=8, load=0), 3)        # 7 GiB / 2 GiB a job
        self.assertEqual(j("node-test", 7, n=8, load=0), 7)    # 1 GiB a job
        self.assertEqual(j("cargo", 100, n=8, load=6.5), 1)    # 1.5 free cores
        self.assertEqual(j("cargo", 0.5, n=8, load=0), 1)      # never below 1
        self.assertEqual(j("doc", 100, n=8, load=0), 1)        # cargo doc stays at -j 1
        self.assertEqual(self.rp.job_kind("cargo doc --no-deps"), "doc")
        self.assertEqual(self.rp.job_kind("yarn test"), "node-test")
        env = self.rp.jobs_env(3, "cargo")
        self.assertEqual((env["CARGO_BUILD_JOBS"], env["GOFLAGS"], env["MAKEFLAGS"], env["JEST_WORKERS"]),
                         ("3", "-p=3", "-j3", "3"))
        self.assertEqual(self.rp.jobs_env(4, "doc")["CARGO_BUILD_JOBS"], "1")


FAKE_SCOPE = """#!/bin/sh
# systemd-run stand-in: records its arguments, then runs what follows --
echo "$@" >> @LOG@
[ "$4" = "true" ] && exit 0
while [ "$1" != "--" ]; do shift; done
shift
exec "$@"
"""


class WkHeavy(Machine):
    def heavy(self, *argv, extra=None):
        env = dict(os.environ, WK_REPO="wallet", WK_RESERVE_GIB="8", WK_SYSTEMD_RUN="none",
                   WK_HEAVY_WAIT_MINUTES="0.02", WK_HEAVY_POLL_SECONDS="0.2", PYTHONDONTWRITEBYTECODE="1")
        env.update(extra or {})
        return subprocess.run([sys.executable, "-B", WK_HEAVY, *argv], env=env, capture_output=True, text=True,
                              timeout=60, cwd=self.dir)

    def history(self):
        with open(os.path.join(self.state, "history.json")) as fh:
            return json.load(fh)

    def test_runs_niced_with_job_caps_and_records_its_peak(self):
        self.machine(mem_gib=16, load=1.0)                 # spare 8 GiB, 7 free cores
        r = self.heavy("sh", "-c", 'echo "nice=$(nice) jobs=$CARGO_BUILD_JOBS make=$MAKEFLAGS mask=$(umask)"')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"nice={min(os.nice(0) + 10, 19)}", r.stdout)
        self.assertIn("jobs=4 make=-j4", r.stdout)         # 8 GiB / 2 GiB a job
        self.assertIn("mask=0002", r.stdout)
        self.assertIn("no memory cap applied", r.stderr)
        self.assertIn("wallet::sh -c", next(iter(self.history())))
        with open(os.path.join(self.state, "reservations.json")) as fh:
            self.assertEqual(json.load(fh), {})                                            # released

    def test_exit_status_passes_through(self):
        self.assertEqual(self.heavy("sh", "-c", "exit 7").returncode, 7)

    def test_busy_machine_gives_up_with_75(self):
        self.machine(mem_gib=10)                           # spare 2 < 4 GiB default
        r = self.heavy("sh", "-c", "echo ran")
        self.assertEqual(r.returncode, 75)
        self.assertNotIn("ran", r.stdout)
        self.assertIn("stayed too busy", r.stderr)
        self.machine(mem_gib=64, load=9)
        self.assertEqual(self.heavy("true").returncode, 75)

    def test_memory_cap_through_a_systemd_scope(self):
        log = self.p("scope.log")
        fake = self.p("systemd-run")
        with open(fake, "w") as fh:
            fh.write(FAKE_SCOPE.replace("@LOG@", log))
        os.chmod(fake, 0o755)
        self.machine(mem_gib=20)                           # spare 12 GiB
        r = self.heavy("true", extra={"WK_SYSTEMD_RUN": fake})
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(log) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines[0], "--user --scope --quiet true")          # the capability probe
        self.assertIn(f"-p MemoryMax={12 * 1024 ** 3} -p MemorySwapMax=0 -- nice -n 10", lines[1])
        self.assertIn("memory cap MemoryMax=12.0G", r.stderr)

    def test_oom_kill_retries_once_at_half_the_jobs(self):
        self.machine(mem_gib=24)                           # spare 16 GiB: 7 free cores
        marker = self.p("first")
        script = (f'echo "jobs=$CARGO_BUILD_JOBS" >> {self.p("jobs")}; '
                  f'if [ ! -e {marker} ]; then touch {marker}; kill -9 $$; fi; exit 0')
        r = self.heavy("sh", "-c", script)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.p("jobs")) as fh:
            self.assertEqual(fh.read().split(), ["jobs=7", "jobs=3"])
        self.assertIn("retrying once with 3 job(s)", r.stderr)


if __name__ == "__main__":
    unittest.main()
