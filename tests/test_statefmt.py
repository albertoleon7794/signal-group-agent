"""worker/statefmt.py (B9.6): the state files' `_schema` versions, the read ranges, the refusal on a version this
release cannot read, expand migrations with backups, and can_read() for the cutover gate. Temp dirs only."""
import fnmatch, glob, json, os, re, shutil, subprocess, sys, tempfile, unittest

from common import REPO, OWNER, direct_msg
from worker_common import DISPATCH, WorkerHome

sys.path.insert(0, os.path.join(REPO, "worker"))
import statefmt  # noqa: E402
import heartbeat  # noqa: E402
import housekeep  # noqa: E402
import interrupts  # noqa: E402
import prwork  # noqa: E402

STATEFMT = os.path.join(REPO, "worker", "statefmt.py")


class Tmp(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="statefmt-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.state = os.path.join(self.d, "state")
        self.data = os.path.join(self.d, "data")
        os.makedirs(self.state)
        os.makedirs(os.path.join(self.data, "tasks"))

    def put(self, path, obj):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump(obj, fh)
        return path

    def raw(self, path):
        with open(path) as fh:
            return json.load(fh)


class Registry(unittest.TestCase):
    def test_names_unique_and_ranges_sane(self):
        self.assertEqual(len({s.name for s in statefmt.SPECS}), len(statefmt.SPECS))
        for s in statefmt.SPECS:
            lo, hi = s.reads
            self.assertTrue(0 <= lo <= hi, s.name)
            self.assertTrue(lo <= s.writes <= hi, f"{s.name}: writes a version it cannot read")
            self.assertLessEqual(s.legacy, hi, s.name)
            if s.shape in ("map", "task", "list", "jsonl"):
                # expand rule: never write what the release before (pre-statefmt) cannot read
                self.assertEqual(s.writes, 0, s.name)
            self.assertLessEqual(s.writes, s.legacy, f"{s.name}: the pre-statefmt release could not read it")

    def test_spec_for_paths(self):
        st, td = "/h/.local/state/signal-worker", "/h/.signal-agent-data/tasks"
        cases = {f"{st}/grants.json": "grants", f"{st}/status.json": "status", "/h/.signal-agent-data/status.json":
                 "status", f"{st}/idle.json": "idle", f"{td}/idle.json": "tasks-idle",
                 f"{st}/retry-queue/T1.json": "retry-entry", f"{td}/queue/T1.json": "task-queued",
                 f"{td}/running/T1.json": "task-running", f"{st}/runs/T1.job.json": "job",
                 f"{st}/runs/T1.claim-hold.json": "claim-marker", f"{st}/runs/T1.created.jsonl": "created",
                 f"{st}/backlogs/B1.json": "backlog", f"{st}/claim-holds/h.json": "claim-hold"}
        for p, name in cases.items():
            self.assertEqual(getattr(statefmt.spec_for(p), "name", None), name, p)
        for p in (f"{st}/runs/T1.settings.json", f"{td}/events/E1.json", f"{st}/claims-last.md",
                  f"{td}/status/x.json", f"{st}/dispatcher-results/r.json"):
            self.assertIsNone(statefmt.spec_for(p), p)

    def test_every_state_file_in_the_code_is_registered(self):
        """Inventory: each JSON file name the worker code joins onto the state dir or the tasks dir is in the
        registry or listed as deliberately unversioned."""
        names = set()
        for f in glob.glob(os.path.join(REPO, "worker", "*.py")):
            with open(f, encoding="utf-8") as fh:
                src = fh.read()
            for m in re.finditer(r'os\.path\.join\((STATE_DIR|state_dir|state|TASKS|AGENT_DATA|tasks_dir|'
                                 r'self\.tasks|home)((?:, [^,()]+)*?), "([^"]+\.jsonl?)"\)', src):
                root, mid, leaf = m.group(1), m.group(2), m.group(3)
                parts = [p.strip().strip('"') for p in mid.split(",") if p.strip()]
                names.add((root, tuple(parts), leaf))
            for m in re.finditer(r'os\.path\.join\((STATE_DIR|state_dir), "runs", tid \+ "([^"]+)"\)', src):
                names.add((m.group(1), ("runs",), "T1" + m.group(2)))
        self.assertGreater(len(names), 20)
        unv = [u.split("/") for u in statefmt.UNVERSIONED]
        missing = []
        for root, parts, leaf in sorted(names):
            base = "/h/data/tasks" if root in ("TASKS", "tasks_dir", "self.tasks") else \
                "/h/data" if root in ("AGENT_DATA", "home") else "/h/state"
            parts = [p if re.match(r"^[a-z-]+$", p) else "X" for p in parts]
            p = "/".join([base, *parts, leaf])
            if statefmt.spec_for(p) is None and not any(
                    len(p.split("/")) >= len(u) and all(
                        fnmatch.fnmatchcase(a, b) for a, b in zip(p.split("/")[-len(u):], u))
                    for u in unv):
                missing.append(p)
        self.assertEqual(missing, [], "state files neither registered nor in statefmt.UNVERSIONED")

    def test_ranges_cli_matches_module(self):
        r = subprocess.run([sys.executable, "-I", STATEFMT, "ranges"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), json.loads(json.dumps(statefmt.ranges())))


class AcceptStamp(unittest.TestCase):
    G = "/s/grants.json"
    S = "/s/status.json"

    def test_version_zero_reads_unchanged(self):
        self.assertEqual(statefmt.accept(self.G, {"a#1": {"pr": 1}}), {"a#1": {"pr": 1}})
        self.assertEqual(statefmt.accept(self.S, {"pid": 3}), {"pid": 3})

    def test_version_one_is_read_and_the_stamp_removed(self):
        self.assertEqual(statefmt.accept(self.G, {"_schema": 1, "a#1": {"pr": 1}}), {"a#1": {"pr": 1}})
        self.assertEqual(statefmt.accept(self.S, {"_schema": 1, "pid": 3}), {"pid": 3})

    def test_unknown_future_version_refused_and_not_a_value_error(self):
        for v in (2, 99):
            with self.assertRaises(statefmt.StateVersionError) as cm:
                statefmt.accept(self.G, {"_schema": v})
            self.assertNotIsInstance(cm.exception, ValueError)
            self.assertIn("grants", str(cm.exception))
        for bad in (True, -1, "1", 1.5):
            with self.assertRaises(statefmt.StateVersionError):
                statefmt.accept(self.S, {"_schema": bad})

    def test_stamp_by_shape(self):
        self.assertEqual(statefmt.stamp(self.S, {"pid": 3}), {"_schema": 1, "pid": 3})
        self.assertEqual(list(statefmt.stamp(self.S, {"pid": 3, "_schema": 0})), ["_schema", "pid"])
        self.assertEqual(statefmt.stamp(self.G, {"a#1": {}}), {"a#1": {}})          # a map: not yet
        self.assertEqual(statefmt.stamp("/d/tasks/queue/T1.json", {"id": "T1"}), {"id": "T1"})
        self.assertEqual(statefmt.stamp("/s/fetch-rate.json", [1.0]), [1.0])
        self.assertEqual(statefmt.stamp("/elsewhere/thing.json", {"x": 1}), {"x": 1})
        self.assertEqual(statefmt.accept("/elsewhere/thing.json", {"_schema": 7}), {"_schema": 7})

    def test_list_shape(self):
        self.assertEqual(statefmt.accept("/s/fetch-rate.json", [1, 2]), [1, 2])
        with self.assertRaises(statefmt.StateVersionError):
            statefmt.accept("/s/fetch-rate.json", {"_schema": 1, "times": []})


class Writers(Tmp):
    def test_heartbeat_files_are_stamped_and_read_back_plain(self):
        p = os.path.join(self.state, "status.json")
        heartbeat.write_json(p, {"pid": 1, "state": "running"})
        self.assertEqual(self.raw(p)["_schema"], 1)
        self.assertEqual(heartbeat.read_json(p), {"pid": 1, "state": "running"})
        rr = os.path.join(self.state, "dispatcher-run.json")
        heartbeat.begin_run(rr, os.getpid())
        heartbeat.end_run(rr, os.getpid(), "exit", "done")
        self.assertEqual(self.raw(rr)["_schema"], 1)
        self.assertEqual(heartbeat.read_json(rr)["state"], "stopped")
        self.put(p, {"_schema": 2, "pid": 1})
        with self.assertRaises(statefmt.StateVersionError):
            heartbeat.read_json(p)

    def test_maps_stay_unstamped_but_read_a_stamped_one(self):
        g = os.path.join(self.state, "grants.json")
        prwork.save_grants(g, {"a#1": {"pr": 1}})
        self.assertNotIn("_schema", self.raw(g))
        self.put(g, {"_schema": 1, "a#1": {"pr": 1}})
        self.assertEqual(prwork.load_grants(g), {"a#1": {"pr": 1}})     # the next release's file
        wn = os.path.join(self.state, "wip-noted.json")
        heartbeat.write_json(wn, {"x": 1})
        self.assertNotIn("_schema", self.raw(wn))
        book = housekeep.RetryBook(os.path.join(self.state, "retries.json"))
        book.save({"T1": {"retry": {}}})
        self.assertNotIn("_schema", self.raw(book.path))

    def test_retry_queue_and_job_records(self):
        q = os.path.join(self.state, "retry-queue")
        housekeep.queue_put(q, "T1", {"tid": "T1", "due": 1})
        self.assertEqual(self.raw(os.path.join(q, "T1.json"))["_schema"], 1)
        self.assertEqual([e for _p, e in housekeep.queue_due(q, 5)], [{"tid": "T1", "due": 1}])
        job = {"tid": "T2", "task": {"id": "T2", "repo": "r"}}
        interrupts.save_job(self.state, job)
        self.assertEqual(self.raw(interrupts.job_path(self.state, "T2"))["_schema"], 1)
        self.assertEqual(interrupts.load_job(self.state, "T2")["task"], {"id": "T2", "repo": "r"})


class Migrations(Tmp):
    """A synthetic real (non-lazy) step backlog v1 -> v2, to exercise the persisted path."""

    def setUp(self):
        super().setUp()
        s = statefmt.BY_NAME["backlog"]
        saved = (s.reads, s.writes, dict(statefmt.MIGRATIONS["backlog"]))

        def restore():
            s.reads, s.writes = saved[0], saved[1]
            statefmt.MIGRATIONS["backlog"] = saved[2]
        self.addCleanup(restore)
        s.reads, s.writes = (0, 2), 2

        def add_kind(o):
            o = dict(o)
            o.setdefault("kind", "train" if o.get("train") else "plain")
            return o
        statefmt.MIGRATIONS["backlog"][1] = (2, add_kind, False)
        self.b1 = self.put(os.path.join(self.state, "backlogs", "B1.json"), {"id": "B1", "train": True})
        self.b2 = self.put(os.path.join(self.state, "backlogs", "B2.json"), {"_schema": 1, "id": "B2"})
        self.ok = self.put(os.path.join(self.state, "status.json"), {"pid": 1})       # lazy only: not planned

    def test_plan_and_dry_run_write_nothing(self):
        before = {p: open(p).read() for p in (self.b1, self.b2, self.ok)}
        todo, bdir = statefmt.migrate(self.state, self.data, dry_run=True)
        self.assertEqual(sorted((os.path.basename(p), a, b) for p, _n, a, b in todo),
                         [("B1.json", 0, 2), ("B2.json", 1, 2)])
        self.assertIsNone(bdir)
        self.assertEqual({p: open(p).read() for p in before}, before)
        self.assertFalse(os.path.exists(os.path.join(self.state, "state-backups")))

    def test_migrate_backs_up_first_and_is_idempotent(self):
        logged = []
        todo, bdir = statefmt.migrate(self.state, self.data, log=lambda ev, **kw: logged.append((ev, kw)),
                                      now=1_800_000_000)
        self.assertEqual(len(todo), 2)
        self.assertEqual(bdir, os.path.join(self.state, "state-backups", "1800000000"))
        self.assertEqual(self.raw(os.path.join(bdir, "state", "backlogs", "B1.json")), {"id": "B1", "train": True})
        self.assertEqual(self.raw(self.b1), {"_schema": 2, "id": "B1", "train": True, "kind": "train"})
        self.assertEqual(self.raw(self.b2), {"_schema": 2, "id": "B2", "kind": "plain"})
        self.assertEqual(self.raw(self.ok), {"pid": 1})
        self.assertEqual([ev for ev, _kw in logged], ["migrate", "migrate"])
        again, bdir2 = statefmt.migrate(self.state, self.data)
        self.assertEqual((again, bdir2), ([], None))
        self.assertEqual(self.raw(self.b1)["kind"], "train")

    def test_lazy_on_read(self):
        o = statefmt.accept(self.b1, self.raw(self.b1))
        self.assertEqual(o, {"id": "B1", "train": True, "kind": "train"})

    def test_refuses_an_unreadable_file_before_touching_anything(self):
        self.put(os.path.join(self.state, "grants.json"), {"_schema": 9})
        before = open(self.b1).read()
        with self.assertRaises(statefmt.StateVersionError):
            statefmt.migrate(self.state, self.data)
        self.assertEqual(open(self.b1).read(), before)
        self.assertFalse(os.path.exists(os.path.join(self.state, "state-backups")))


class CanRead(Tmp):
    def test_legacy_release_reads_what_this_release_writes(self):
        ok, problems = statefmt.can_read("legacy", statefmt.writes_map())
        self.assertTrue(ok, problems)
        ok, _p = statefmt.can_read(None, statefmt.as_written({}))
        self.assertTrue(ok)

    def test_old_range_too_narrow(self):
        old = {"registry": 1, "files": {"status": {"reads": [0, 0]}, "grants": {"reads": [0, 1]}}}
        ok, problems = statefmt.can_read(old, {"status": [0, 1], "grants": 0})
        self.assertFalse(ok)
        self.assertTrue(any("status: version 1" in p for p in problems), problems)
        ok, problems = statefmt.can_read(old["files"], {"grants": [0, 1], "newfile": 3})
        self.assertTrue(ok, problems)
        self.assertTrue(any(p.startswith("note: newfile") for p in problems))
        self.assertFalse(statefmt.can_read(old, {"grants": ["bad"]})[0])

    def test_scan_and_as_written(self):
        self.put(os.path.join(self.state, "status.json"), {"pid": 1})
        self.put(os.path.join(self.state, "grants.json"), {"_schema": 1})
        self.put(os.path.join(self.data, "tasks", "queue", "T1.json"), {"id": "T1"})
        self.put(os.path.join(self.state, "claim-holds", "h.json"), {"_schema": "x"})
        with open(os.path.join(self.state, "ledger.jsonl"), "w") as fh:
            fh.write('{"a": 1}\n')
        found = statefmt.scan(self.state, self.data)
        self.assertEqual(found, {"status": [0], "grants": [1], "task-queued": [0], "claim-hold": ["bad"],
                                 "ledger": [0]})
        self.assertEqual(statefmt.as_written(found)["status"], [0, 1])
        self.assertEqual([n for _p, n, _v in statefmt.unreadable(self.state, self.data)], ["claim-hold"])
        self.assertFalse(statefmt.can_read("legacy", found)[0])

    def test_release_ranges(self):
        self.assertEqual(statefmt.release_ranges(self.d), statefmt.legacy_ranges())
        self.assertEqual(statefmt.release_ranges(REPO), json.loads(json.dumps(statefmt.ranges())))

    def test_cli_can_read(self):
        self.put(os.path.join(self.state, "status.json"), {"pid": 1})
        old = self.put(os.path.join(self.d, "old.json"), {"files": {"status": {"reads": [0, 0]}}})
        run = lambda *a: subprocess.run([sys.executable, "-I", STATEFMT, "can-read", "--state-dir", self.state,
                                         "--data-dir", self.data, *a], capture_output=True, text=True, timeout=60)
        self.assertEqual(run("--old-ranges", "legacy").returncode, 0)
        r = run("--old-ranges", old)
        self.assertEqual(r.returncode, 1, r.stdout)          # this release would write status v1
        self.assertIn("REFUSED", r.stdout)
        self.assertEqual(run("--old-ranges", old, "--on-disk-only").returncode, 0)


class Dispatcher(WorkerHome):
    def setUp(self):
        super().setUp()
        self.render()
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="Please add a CHANGELOG entry.", ts=self.ts))

    def run_once(self):
        return subprocess.run([sys.executable, "-B", DISPATCH, "--once"], env=self.env, capture_output=True,
                              text=True, timeout=120)

    def test_stamped_task_runs_and_state_is_stamped(self):
        t = self.task(self.ts)
        self.queue(dict(t, _schema=1))
        self.dispatch()
        self.assertEqual(self.tasks("done"), [t["id"] + ".json", t["id"] + ".md"])
        with open(os.path.join(self.state, "status.json")) as fh:
            self.assertEqual(json.load(fh)["_schema"], 1)

    def test_future_task_version_is_rejected(self):
        t = self.task(self.ts)
        self.queue(dict(t, _schema=2))
        self.dispatch()
        self.assertEqual(self.tasks("done"), [])
        self.assertIn("schema version 2", self.outcome("rejected", t["id"]))

    def test_refuses_to_start_on_an_unknown_state_version(self):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "grants.json"), "w") as fh:
            json.dump({"_schema": 7, "x#1": {}}, fh)
        self.queue(self.task(self.ts))
        r = self.run_once()
        self.assertEqual(r.returncode, statefmt.EXIT_UNKNOWN_VERSION, r.stdout + r.stderr)
        self.assertIn("refusing to start", r.stdout + r.stderr)
        self.assertEqual(self.tasks("done"), [])
        with open(os.path.join(self.state, "grants.json")) as fh:
            self.assertEqual(json.load(fh)["_schema"], 7)                      # untouched
        evs = glob.glob(os.path.join(self.data, "tasks", "events", "*.json"))
        texts = []
        for p in evs:
            with open(p) as fh:
                texts.append(json.load(fh)["text"])
        self.assertTrue(any("DISPATCHER REFUSED TO START" in t for t in texts), texts)


if __name__ == "__main__":
    unittest.main()
