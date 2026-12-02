"""B9.12 (blue/green finish), against test_worker_deploy's fake Host and simulated signal-worker unit: `worker-deploy
--config [<commit>]` (a temp config git repo as the shared source, never a real shared config tree), the per-(release,
config) settings a deploy or rollback needs, `--rollback --restore-state <epoch>`, and the end-to-end cutover
of the design's test plan (bootstrap, deploy, rollback, config-only deploy, relaunch notice) with one leader at
a time. Nothing here runs systemctl, signals a real process or touches ~/.signal-agent*."""
import json, os, signal, subprocess, unittest

from test_worker_deploy import (SRC, Base, FakeHost, World, _git, workerdeploy, release, setUpModule,  # noqa: F401
                             tearDownModule)

import cfgrender  # noqa: E402  (tools/release.py put worker/ on the path)


class B912World(World):
    """World plus: which settings dir each dispatcher started on (as start.sh --from-release picks it), the most
    dispatchers alive at once, and dispatcher-stop reasons."""

    def __init__(self, p):
        super().__init__(p)
        self.conf_of, self.max_alive, self.unreadable = {}, 0, {}

    def start(self, release12=None):
        rel = release12 or release.current(self.p.home)
        super().start(release12)
        if self.main:
            self.conf_of[self.main] = cfgrender.conf_dir(self.p.home, self.p.rel(rel))
        self.max_alive = max(self.max_alive, len(self.procs))


class B912Host(FakeHost):
    """FakeHost plus `statefmt.py scan` (w.unreadable[sha12] is a function of the live state) and a record of the
    settings dir and --config each `dispatch.py --check` got."""

    def run(self, argv, timeout=120, env=None, cwd=None):
        a = list(argv)
        script = next((x for x in a if x.endswith(".py")), "")
        rel = os.path.basename(os.path.dirname(os.path.dirname(script)))
        if script.endswith("statefmt.py") and "scan" in a:
            self.w.calls.append(a)
            bad = self.w.unreadable.get(rel, lambda: [])()
            return subprocess.CompletedProcess(a, 0, json.dumps({"found": {}, "unreadable": bad}), "")
        if script.endswith("dispatch.py") and "--check" in a:
            self.w.checks = getattr(self.w, "checks", []) + [{
                "release": rel, "conf": (env or {}).get("SW_CONF_DIR"),
                "config": a[a.index("--config") + 1] if "--config" in a else None}]
        return super().run(argv, timeout=timeout, env=env, cwd=cwd)


class B912Base(Base):
    def setUp(self):
        super().setUp()
        self.w = B912World(self.p)
        self.host = B912Host(self.w)
        self.w.checks, self.renders = [], []
        self.srv = os.path.join(self.dir, "config", "signal-agent")       # the shared source: a temp git repo
        saved = os.environ.get("SAS_SRV_CONFIG")
        os.environ["SAS_SRV_CONFIG"] = self.srv
        self.addCleanup(lambda: os.environ.pop("SAS_SRV_CONFIG") if saved is None
                        else os.environ.__setitem__("SAS_SRV_CONFIG", saved))
        self.p = workerdeploy.Paths()
        self.w.p = self.p
        os.makedirs(self.srv)
        _git(self.srv, "init", "-q", "-b", "main")
        self.cfg0 = self.commit_config({"account": "+10000000000", "worker": {"max_parallel": 1}})
        self.install(self.cfg0)

    # ---------------------------------------------------------------- the config source and the installed copy
    def commit_config(self, cfg, signoff=True):
        with open(os.path.join(self.srv, "config.json"), "w") as fh:
            json.dump(cfg, fh, indent=1)
            fh.write("\n")
        _git(self.srv, "add", "config.json")
        _git(self.srv, "commit", "-q", *(["-s"] if signoff else []), "-m", "config")
        return _git(self.srv, "rev-parse", "HEAD")

    def install(self, commit):
        """What `install.sh --apply-config` did for the starting config: the copy and config.applied."""
        data = _git(self.srv, "show", f"{commit}:config.json") + "\n"
        with open(self.p.config, "w") as fh:
            fh.write(data)
        with open(self.p.applied, "w") as fh:
            fh.write(f"commit {commit}\nsource {self.srv}\napplied x by t\nsha256 {cfgrender.digest(self.p.config)}\n")

    def installed(self):
        with open(self.p.config) as fh:
            return json.load(fh)

    # ---------------------------------------------------------------- fakes for the build and the render
    def builder(self, repo, sha, home=None, ro=None, env=None, log=None):
        """test_worker_deploy's fake build, plus its own rendered/worker and the config it was built with."""
        d = super().builder(repo, sha, home=home, ro=ro, env=env, log=log)
        os.makedirs(os.path.join(d, "rendered", "worker"), exist_ok=True)
        with open(os.path.join(d, "rendered", "worker", "settings.json"), "w") as fh:
            fh.write("{}\n")
        meta = release.read_release(d)
        meta["config_sha256"] = cfgrender.digest(os.path.join(home or self.p.home, "config.json"))
        with open(os.path.join(d, "RELEASE.json"), "w") as fh:
            json.dump(meta, fh)
        return d

    def renderer(self, rel_dir, config_file, home=None, env=None, commit=None, log=None):
        """release.render_config, faked: the same paths and RENDER.json, no start.sh."""
        self.renders.append((os.path.basename(rel_dir), cfgrender.digest(config_file), home))
        m = cfgrender.matching(home, rel_dir, config_file)
        if m:
            return m
        d = cfgrender.render_dir(home, os.path.basename(rel_dir), cfgrender.digest(config_file))
        os.makedirs(os.path.join(d, "worker"))
        with open(os.path.join(d, "worker", "settings.json"), "w") as fh:
            fh.write('{"rendered": "per config"}\n')
        with open(os.path.join(d, cfgrender.RENDER_FILE), "w") as fh:
            json.dump({"release": os.path.basename(rel_dir), "config_sha256": cfgrender.digest(config_file),
                       "config_commit": commit}, fh)
        return os.path.join(d, "worker")

    def run_tool(self, *argv):
        self.out = []
        rc = workerdeploy.main(list(argv), host=self.host, paths=self.p, builder=self.builder, out=self.out.append,
                            renderer=self.renderer)
        self.text = "\n".join(self.out)
        return rc

    def config(self, *more):
        return self.run_tool("--config", *more, "--execute", "--yes", "--probation", "30")


class ConfigDeploy(B912Base):
    def setUp(self):
        super().setUp()
        self.a12 = SRC["A"][:12]
        self.pid = self.blue(tasks=["t1"])
        self.cfg1 = self.commit_config({"account": "+10000000000", "worker": {"max_parallel": 2}})
        self.dg1 = cfgrender.digest(os.path.join(self.srv, "config.json"))

    def test_dry_run_installs_renders_and_signals_nothing(self):
        before = self.snapshot()
        self.assertEqual(self.run_tool("--config"), 0, self.text)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.w.signals, [])
        self.assertIn(f"HEAD = {self.cfg1[:12]}", self.text)
        self.assertIn("changed top-level keys: worker", self.text)
        self.assertIn("(dry run: a temp dir)", self.text)
        self.assertIn("dry run: nothing installed", self.text)
        self.assertEqual(self.w.checks[-1]["config"].rsplit("/", 1)[-1], f"config-{self.cfg1[:12]}.json")
        self.assertFalse(os.path.isdir(os.path.join(self.p.home, "rendered")))
        self.assertEqual(os.listdir(os.path.join(self.dir, "tmp")), [])

    def test_execute_renders_installs_and_hands_over_to_the_same_release(self):
        rc = self.config()
        self.assertEqual(rc, 0, self.text)
        self.assertEqual(self.w.signals, [(self.pid, signal.SIGUSR1)])
        self.assertEqual(self.installed()["worker"]["max_parallel"], 2)
        applied = workerdeploy.Deploy(workerdeploy.parse(["--status"]), self.host, self.p).applied()
        self.assertEqual((applied["commit"], applied["sha256"]), (self.cfg1, cfgrender.digest(self.p.config)))
        want = os.path.join(cfgrender.render_dir(self.p.home, self.a12, self.dg1), "worker")
        self.assertEqual(self.renders, [(self.a12, self.dg1, self.p.home)])
        self.assertEqual(self.w.checks[-1]["conf"], want)                   # G2 on the new settings
        ld = self.w.leader()
        self.assertEqual((ld["epoch"], ld["release"]), (2, self.a12))      # the same release, the next epoch
        self.assertEqual(self.w.conf_of[self.w.main], want)                # restarted on the new render
        self.assertEqual(release.current(self.p.home), self.a12)
        self.assertIn("1 task(s) handed over", self.text)
        d = self.deploys()[-1]
        self.assertEqual((d["kind"], d["result"], d["config"], d["release"], d["to"], d["from"]),
                         ("config", "ok", self.cfg1, self.a12, self.cfg1[:12], self.cfg0[:12]))
        self.assertTrue(self.events()[-1]["text"].startswith("DEPLOY ok: config"), self.events()[-1])
        with open(self.p.config + ".previous") as fh:
            self.assertEqual(json.load(fh)["worker"]["max_parallel"], 1)
        with open(os.path.join(self.dir, "scratch", os.listdir(os.path.join(self.dir, "scratch"))[0])) as fh:
            self.assertNotIn("+10000000000", fh.read())                    # no config values in the log

    def test_an_explicit_older_commit_and_the_unchanged_case(self):
        self.assertEqual(self.config(), 0, self.text)
        self.assertEqual(self.config(self.cfg0), 0, self.text)             # back to the first one
        self.assertEqual(self.installed()["worker"]["max_parallel"], 1)
        # A (built with cfg0) runs on its own build-time settings again: no new render for cfg0
        self.assertEqual(self.w.conf_of[self.w.main], os.path.join(self.p.rel(self.a12), "rendered", "worker"))
        n = len(self.w.signals)
        self.assertEqual(self.config(self.cfg0), 0, self.text)
        self.assertIn("nothing to hand over", self.text)
        self.assertEqual(len(self.w.signals), n)

    def test_refused_handover_puts_the_old_config_back(self):
        self.w.behaviour[self.a12] = "refuse-handover"
        self.assertEqual(self.config(), 3, self.text)
        self.assertEqual(self.installed()["worker"]["max_parallel"], 1)
        self.assertEqual(workerdeploy.Deploy(workerdeploy.parse(["--status"]), self.host, self.p).applied()["commit"],
                         self.cfg0)
        self.assertIn("keeps running on the old config", self.text)
        self.assertEqual(self.deploys()[-1]["result"], "rolled-back")

    def test_probation_failure_restores_the_config_and_hands_back(self):
        self.w.behaviour[self.a12] = "die-later"
        self.assertEqual(self.config(), 3, self.text)
        self.assertEqual(self.installed()["worker"]["max_parallel"], 1)
        self.assertIn("previous config.json and config.applied are back", self.text)
        self.assertEqual(self.w.leader()["release"], self.a12)

    def test_check_failure_installs_nothing(self):
        self.w.check_ok = False
        self.assertEqual(self.config(), 1)
        self.assertIn("[5/12] G2 dispatch.py --check FAIL", self.text)
        self.assertEqual(self.installed()["worker"]["max_parallel"], 1)
        self.assertEqual(self.w.signals, [])

    def test_dirty_source_missing_signoff_and_bad_commit_refuse(self):
        with open(os.path.join(self.srv, "config.json"), "a") as fh:
            fh.write(" ")
        self.assertEqual(self.config(), 1)
        self.assertIn("uncommitted changes", self.text)
        _git(self.srv, "checkout", "--", "config.json")
        self.commit_config({"account": "+10000000000", "worker": {"max_parallel": 3}}, signoff=False)
        self.assertEqual(self.config(), 1)
        self.assertIn("without a Signed-off-by", self.text)
        self.assertEqual(self.config("0" * 40), 1)
        self.assertIn("does not name a commit", self.text)
        self.assertEqual(self.installed()["worker"]["max_parallel"], 1)
        self.assertEqual(self.w.signals, [])

    def test_a_config_that_changes_the_first_prompt_is_reported_after_the_install(self):
        self.w.unapproved.add(self.a12)
        self.w.settings[self.a12] = "s-new"
        self.assertEqual(self.config(), 0, self.text)
        self.assertIn("session: session relaunch needed", self.text)
        self.assertIn("--approve-prompt --keep-previous`", self.text)
        self.assertTrue(self.deploys()[-1]["relaunch"])

    def test_not_for_the_bot_nor_by_request_nor_with_a_ref(self):
        for argv in (["--config", "--from-bot"], [SRC["B"], "--config"], ["--restore-state", "1"],
                     ["--rollback", "--restore-state", "1", "--from-bot"]):
            with self.assertRaises(SystemExit, msg=argv):
                workerdeploy.parse(argv)
        out = []
        for argv in (["--config", "--execute"], ["--rollback", "--restore-state", "1", "--execute"]):
            self.assertEqual(workerdeploy.file_request(workerdeploy.parse(argv), out.append), workerdeploy.USAGE)
        self.assertIn(f"run as {workerdeploy.owner()} only", out[-1])

    def test_source_turned_off_refuses(self):
        os.environ["SAS_SRV_CONFIG"] = "none"
        self.p = workerdeploy.Paths()
        self.assertEqual(self.config(), 1)
        self.assertIn("turned off", self.text)


class RenderForInstalledConfig(B912Base):
    """A deploy or rollback to a release built against another config gets settings for the installed one first."""

    def test_rollback_to_a_release_built_with_an_older_config_renders_it(self):
        self.blue()                                       # A, built with cfg0
        self.assertEqual(self.deploy(), 0, self.text)    # B, built with cfg0 too
        cfg1 = self.commit_config({"account": "+10000000000", "worker": {"max_parallel": 4}})
        self.assertEqual(self.config(cfg1), 0, self.text)   # B renders for cfg1
        rc = self.run_tool("--rollback", "--execute", "--yes", "--probation", "30")
        self.assertEqual(rc, 0, self.text)
        a12, dg = SRC["A"][:12], cfgrender.digest(self.p.config)
        want = os.path.join(cfgrender.render_dir(self.p.home, a12, dg), "worker")
        self.assertIn((a12, dg, self.p.home), self.renders)
        self.assertEqual(self.w.conf_of[self.w.main], want)
        self.assertIn("re-rendered for the installed config", self.text)

    def test_gc_removes_a_release_with_its_config_renders(self):
        os.environ["SW_DEPLOY_KEEP"] = "1"
        self.addCleanup(os.environ.pop, "SW_DEPLOY_KEEP", None)
        self.blue()
        cfg1 = self.commit_config({"account": "+10000000000", "worker": {"max_parallel": 4}})
        self.assertEqual(self.config(cfg1), 0, self.text)
        a12 = SRC["A"][:12]
        self.assertTrue(release.config_renders(a12, self.p.home))
        self.assertEqual(self.deploy(), 0, self.text)      # B; A is `previous`, so kept
        self.assertTrue(release.config_renders(a12, self.p.home))
        self.assertEqual(self.deploy(SRC["C"], "--allow-non-ff"), 0, self.text)   # now A is neither
        self.assertFalse(os.path.isdir(self.p.rel(a12)))
        self.assertEqual(release.config_renders(a12, self.p.home), [])


class RestoreState(B912Base):
    """--rollback --restore-state <epoch>: B wrote a state version A cannot read; the backup is the file before."""

    def setUp(self):
        super().setUp()
        self.a12, self.b12 = SRC["A"][:12], SRC["B"][:12]
        self.blue()
        self.assertEqual(self.deploy(), 0, self.text)
        self.flow = os.path.join(self.p.state, "flow.json")
        self.w.write(self.flow, {"_schema": 2, "x": 1})
        self.bdir = os.path.join(self.p.backups, "1800000000")
        self.w.write(os.path.join(self.bdir, "state", "flow.json"), {"_schema": 1, "x": 0})
        self.w.write(os.path.join(self.bdir, "data", "tasks", "backlogs", "b1.json"), {"_schema": 1})
        self.w.unreadable[self.a12] = lambda: ([["flow", self.flow, 2]] if (workerdeploy.read_json(self.flow) or {})
                                                .get("_schema") == 2 else [])
        self.w.canread_rc[self.a12] = 1                  # G4 of a plain rollback refuses
        self.w.signals.clear()

    def restore(self, *more):
        return self.run_tool("--rollback", "--restore-state", "1800000000", *more)

    def test_a_plain_rollback_refuses_and_the_dry_run_lists_the_files(self):
        self.assertEqual(self.run_tool("--rollback"), 1)
        self.assertIn("G4 statefmt can-read both ways FAIL: rollback", self.text)
        before = self.snapshot()
        self.assertEqual(self.restore(), 0, self.text)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("restore state/flow.json", self.text)
        self.assertIn("restore data/tasks/backlogs/b1.json", self.text)
        self.assertIn("now: 1 file(s) it cannot read", self.text)
        self.assertEqual(self.w.signals, [])

    def test_execute_stops_restores_keeps_the_live_files_and_starts_the_previous_release(self):
        epoch = self.w.leader()["epoch"]
        rc = self.restore("--execute", "--yes", "--probation", "30")
        self.assertEqual(rc, 0, self.text)
        self.assertIn(["systemctl", "stop", workerdeploy.UNIT], self.w.calls)
        self.assertEqual(self.w.signals, [])                               # stopped, never signalled
        self.assertEqual(workerdeploy.read_json(self.flow), {"_schema": 1, "x": 0})
        self.assertTrue(os.path.isfile(os.path.join(self.p.data, "tasks", "backlogs", "b1.json")))
        kept = [n for n in os.listdir(self.p.backups) if n.startswith("pre-restore-")]
        self.assertEqual(len(kept), 1)
        self.assertEqual(workerdeploy.read_json(os.path.join(self.p.backups, kept[0], "state", "flow.json")),
                         {"_schema": 2, "x": 1})
        self.assertEqual(release.current(self.p.home), self.a12)
        self.assertEqual((self.w.leader()["release"], self.w.leader()["epoch"]), (self.a12, epoch + 1))
        d = self.deploys()[-1]
        self.assertEqual((d["kind"], d["result"], d["backup"]), ("restore-state", "ok", "1800000000"))

    def test_a_restore_that_does_not_help_puts_the_live_files_back(self):
        self.w.unreadable[self.a12] = lambda: [["flow", self.flow, 9]]
        rc = self.restore("--execute", "--yes", "--probation", "30")
        self.assertEqual(rc, 3, self.text)
        self.assertEqual(workerdeploy.read_json(self.flow), {"_schema": 2, "x": 1})
        self.assertFalse(os.path.exists(os.path.join(self.p.data, "tasks", "backlogs", "b1.json")))
        self.assertEqual(release.current(self.p.home), self.b12)
        self.assertEqual(self.w.leader()["release"], self.b12)
        self.assertIn("the live files are back", self.text)

    def test_refused_while_tasks_run_and_for_an_unknown_epoch(self):
        os.makedirs(self.p.running)
        open(os.path.join(self.p.running, "t1.json"), "w").close()
        self.assertEqual(self.restore("--execute", "--yes"), 1)
        self.assertIn("idle moment", self.text)
        os.remove(os.path.join(self.p.running, "t1.json"))
        self.assertEqual(self.run_tool("--rollback", "--restore-state", "123"), 1)
        self.assertIn("no backup", self.text)
        self.assertIn("1800000000", self.text)
        self.assertEqual(self.w.calls.count(["systemctl", "stop", workerdeploy.UNIT]), 0)


class EndToEnd(B912Base):
    """The design's test plan, end to end with the fakes: the bootstrap from a pre-B9 dispatcher, a deploy while a
    task runs, a rollback while a second one runs, a config-only deploy, and the relaunch notice. Every dispatcher
    exit after the bootstrap is a handover, every handed-over task is adopted, the epochs go up by one, and never
    more than one dispatcher is alive."""

    def test_bootstrap_deploy_rollback_config_relaunch(self):
        a12, b12 = SRC["A"][:12], SRC["B"][:12]
        # pre-B9: a dispatcher from the transient unit; the owner's last drain; then the bootstrap on A
        self.w.pre_b9 = True
        self.w.procs[3000], self.w.main, self.w.active = 77, 3000, "active"
        self.w.write(self.p.status, {"pid": 3000, "proc_start": 77, "harness_commit": SRC["A"]})
        self.host.systemctl("stop", "signal-worker")
        self.w.pre_b9 = False
        os.remove(self.p.unit_file)
        rc = self.run_tool("--bootstrap", SRC["A"], "--repo", SRC["repo"], "--skip-tests", "--execute", "--yes",
                           "--probation", "10")
        self.assertEqual(rc, 0, self.text)
        self.assertEqual(self.w.leader()["epoch"], 1)
        self.session_launched(a12)
        # deploy B while t1 runs: handed over and adopted, never interrupted
        self.w.tasks = ["t1"]
        self.assertEqual(self.deploy(), 0, self.text)
        self.assertEqual(self.deploys()[-1]["adopted"], ["t1"])
        # rollback while a second task runs: A adopts both
        self.w.tasks = ["t1", "t2"]
        self.assertEqual(self.run_tool("--rollback", "--execute", "--yes", "--probation", "30"), 0, self.text)
        self.assertEqual(self.deploys()[-1]["adopted"], ["t1", "t2"])
        self.assertEqual(release.current(self.p.home), a12)
        # a config-only deploy: the same release, new settings, the tasks still adopted
        cfg1 = self.commit_config({"account": "+10000000000", "worker": {"max_parallel": 3}})
        self.w.settings[a12] = "s-cfg1"                     # the session renders differently with it
        self.assertEqual(self.config(cfg1), 0, self.text)
        self.assertEqual(self.deploys()[-1]["adopted"], ["t1", "t2"])
        self.assertTrue(self.deploys()[-1]["relaunch"])
        self.assertEqual(self.w.conf_of[self.w.main],
                         os.path.join(cfgrender.render_dir(self.p.home, a12, cfgrender.digest(self.p.config)), "worker"))
        # the relaunch notice
        os.environ.update(SW_RELAUNCH_READY_SECONDS="60", SW_RELAUNCH_POLL_SECONDS="5")
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("SW_RELAUNCH_READY_SECONDS",
                                                                   "SW_RELAUNCH_POLL_SECONDS")])
        ready = os.path.join(self.p.data, "relaunch-ready")
        self.w.at(15, lambda: open(ready, "w").close())
        self.assertEqual(self.run_tool("--relaunch", "--execute"), 0, self.text)
        self.assertIn("kill -TERM 999", self.text)
        # the record: four handovers, nothing else stopped a dispatcher, one leader at a time
        kinds = [(d["kind"], d["result"]) for d in self.deploys()]
        self.assertEqual(kinds, [("bootstrap", "ok"), ("deploy", "ok"), ("rollback", "ok"), ("config", "ok")])
        self.assertEqual(self.w.leader()["epoch"], 4)
        with open(self.p.worker_log) as fh:
            log = fh.read().splitlines()
        stops = [json.loads(ln) for ln in log if '"dispatcher-stop"' in ln]
        self.assertEqual([s["reason"] for s in stops], ["signal"] + ["handover"] * 3)   # the pre-B9 drain, then handovers
        self.assertFalse([ln for ln in log if "not-adopted" in ln or "interrupted" in ln])
        self.assertEqual(self.w.max_alive, 1)
        texts = [e["text"] for e in self.events()]          # ids are per second: compare, not order
        self.assertEqual(sorted(t.split(":")[0] for t in texts), ["DEPLOY ok"] * 4 + ["RELAUNCH"])
        self.assertTrue([t for t in texts if t.startswith(f"DEPLOY ok: config {self.cfg0[:12]} -> {cfg1[:12]} on "
                                                          f"{a12}")], texts)


if __name__ == "__main__":
    unittest.main()
