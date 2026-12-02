"""The release layout (blue/green B9.5, tools/release.py, install.sh --release, start.sh --from-release):
immutable releases/<sha12> built from git archive, per-release rendered settings and read-only code, the
current/previous flip, the pointer layer (bin/dispatcher, linked scripts, the persistent unit), a task
keeping its release's hooks, bins and git hooks after a flip, and realpath in every entry point.
Everything runs in a temp HOME against a temp git repo holding this tree; nothing touches the real
~/.signal-agent, ~/.signal-worker-ro or the user's systemd manager (systemctl and systemd-run are fakes)."""
import glob, json, os, re, shutil, stat, subprocess, sys, tempfile, unittest

from common import REPO
from worker_common import WorkerHome

sys.path.insert(0, os.path.join(REPO, "tools"))
import release  # noqa: E402

SRC = {}          # the source repo: {"dir", "old", "a", "b"} (commits), built once for the module
B_MARK = "# release B marker"


def _git(repo, *args):
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@x",
               GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@x", HOME=SRC.get("home", os.environ.get("HOME", "/")))
    for k in [k for k in env if k.startswith("GIT_CONFIG_") and k != "GIT_CONFIG_NOSYSTEM"]:
        env.pop(k)
    r = subprocess.run(["git", "-C", repo, *args], env=env, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout.strip()


def setUpModule():
    """A git repo with this working tree as commits: `old` (no worker/render.py: before the release layout),
    `a` (the tree as it is) and `b` (a with a changed publishing hook, wk-heavy and send.py)."""
    base = tempfile.mkdtemp(prefix="sga-rel-src-")
    SRC.update(base=base, dir=os.path.join(base, "harness"), home=os.path.join(base, "home"))
    os.makedirs(SRC["home"])
    files = subprocess.run(["git", "-C", REPO, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                           capture_output=True, check=True).stdout.decode().split("\0")
    for f in filter(None, files):
        src = os.path.join(REPO, f)
        if not os.path.lexists(src) or "__pycache__" in f or f == "remote-check.pin":
            continue                # the pin (B9.11) names the real remote-check repo: test_remote_check_pin
        dst = os.path.join(SRC["dir"], f)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst, follow_symlinks=False)
    d = SRC["dir"]
    _git(base, "init", "-q", "-b", "main", d)
    os.rename(os.path.join(d, "worker", "render.py"), os.path.join(base, "render.py"))
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "old layout")
    SRC["old"] = _git(d, "rev-parse", "HEAD")
    os.rename(os.path.join(base, "render.py"), os.path.join(d, "worker", "render.py"))
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "release A")
    SRC["a"] = _git(d, "rev-parse", "HEAD")
    for f in ("worker/hooks/block-publish.py", "worker/bin/wk-heavy", "scripts/send.py"):
        with open(os.path.join(d, f), "a") as fh:
            fh.write("\n" + B_MARK + "\n")
    _git(d, "commit", "-q", "-am", "release B")
    SRC["b"] = _git(d, "rev-parse", "HEAD")


def tearDownModule():
    shutil.rmtree(SRC["base"], True)


class ReleaseBase(WorkerHome):
    def setUp(self):
        super().setUp()
        self.ro = os.path.join(self.home, ".signal-worker-ro")
        self.env["SW_RO_DIR"] = self.ro
        self.log = []

    def build(self, which="a"):
        return release.build(SRC["dir"], SRC[which], home=self.dir, ro=self.ro, env=self.env, log=self.log.append)

    def sha12(self, which):
        return SRC[which][:12]

    def settings_of(self, rel):
        with open(os.path.join(rel, "rendered", "worker", "settings.json")) as fh:
            return json.load(fh)


def git_config(env):
    n = int(env.get("GIT_CONFIG_COUNT") or 0)
    return [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(n)]


def hook_commands(s):
    return [h["command"] for ms in s["hooks"].values() for m in ms for h in m["hooks"]]


class Build(ReleaseBase):
    def test_build_is_immutable_rendered_and_reused(self):
        rel = self.build("a")
        a12 = self.sha12("a")
        self.assertEqual(rel, os.path.join(self.dir, "releases", a12))
        meta = release.read_release(rel)
        self.assertEqual(meta["sha"], SRC["a"])
        self.assertEqual(meta["ro_code"], os.path.join(self.ro, "releases", a12))
        self.assertEqual(meta["config_sha256"], release._sha256(self.path("config.json")))
        # Read-only throughout: dirs 0555, files 0444 or 0555.
        for d, dirs, files in os.walk(rel):
            self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o555, d)
            for f in files:
                p = os.path.join(d, f)
                if not os.path.islink(p):
                    self.assertIn(stat.S_IMODE(os.stat(p).st_mode), (0o444, 0o555), p)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(rel, "worker", "start.sh")).st_mode), 0o555)
        # Settings name THIS release's hooks and its read-only code, never the checkout or the flat ro dir.
        s = self.settings_of(rel)
        cmds = hook_commands(s)
        self.assertTrue(cmds)
        for c in cmds:
            self.assertIn(rel + "/", c)
            self.assertNotIn(REPO + "/", c)
            self.assertNotIn(SRC["dir"] + "/", c)
        code = meta["ro_code"]
        self.assertEqual(s["env"]["PATH"].split(":")[0], os.path.join(code, "bin"))
        self.assertEqual(s["env"]["BASH_ENV"], os.path.join(code, "bin", "wk-env.sh"))
        self.assertIn(("core.hooksPath", os.path.join(code, "git-hooks")), git_config(s["env"]))
        for f in ("bin/wk-heavy", "bin/wk-build", "bin/wk-env.sh", "git-hooks/commit-msg", "git-hooks/msgcheck.py"):
            self.assertTrue(os.path.isfile(os.path.join(code, f)), f)
        self.assertEqual(stat.S_IMODE(os.stat(code).st_mode), 0o555)
        self.assertFalse(os.path.exists(os.path.join(self.ro, "bin")))    # the flat ro code is not touched
        with open(os.path.join(rel, "rendered", "probe.sh")) as fh:
            self.assertIn(f'SESSION_DIR="{rel}/session"', fh.read())
        self.assertEqual(sorted(os.listdir(os.path.join(self.dir, "releases"))), [".build.lock", a12])
        # Building it again reuses it untouched.
        before = os.stat(os.path.join(rel, "RELEASE.json")).st_mtime_ns
        self.assertEqual(self.build("a"), rel)
        self.assertEqual(os.stat(os.path.join(rel, "RELEASE.json")).st_mtime_ns, before)

    def test_failed_build_leaves_nothing_and_a_stale_tmp_is_cleaned(self):
        os.makedirs(os.path.join(self.dir, "releases", "0123456789ab.tmp", "x"))
        with self.assertRaises(release.ReleaseError) as cm:
            self.build("old")
        self.assertIn("worker/render.py", str(cm.exception))
        self.assertEqual(os.listdir(os.path.join(self.dir, "releases")), [".build.lock"])
        self.assertIsNone(release.current(self.dir))

    def test_bad_ref_is_refused(self):
        for ref in ("no-such-branch", "--upload-pack=x", ""):
            with self.assertRaises(release.ReleaseError):
                release.build(SRC["dir"], ref, home=self.dir, ro=self.ro, env=self.env, log=self.log.append)

    def test_an_unfinished_release_dir_is_rebuilt(self):
        d = os.path.join(self.dir, "releases", self.sha12("a"))
        os.makedirs(d)                                  # no RELEASE.json: never finished
        self.assertEqual(self.build("a"), d)
        self.assertIsNotNone(release.read_release(d))


class Switch(ReleaseBase):
    def test_flip_is_relative_and_keeps_previous(self):
        a, b = self.build("a"), self.build("b")
        a12, b12 = self.sha12("a"), self.sha12("b")
        self.assertEqual(release.switch(a12, home=self.dir, log=self.log.append), (None, a12))
        self.assertEqual(os.readlink(self.path("current")), "releases/" + a12)
        self.assertFalse(os.path.lexists(self.path("previous")))
        self.assertEqual(release.switch(b12, home=self.dir, log=self.log.append), (a12, b12))
        self.assertEqual(os.readlink(self.path("current")), "releases/" + b12)
        self.assertEqual(os.readlink(self.path("previous")), "releases/" + a12)
        self.assertEqual(os.path.realpath(self.path("current")), b)
        self.assertEqual(release.switch("previous", home=self.dir, log=self.log.append), (b12, a12))
        self.assertEqual(os.path.realpath(self.path("current")), a)
        self.assertEqual(os.path.realpath(self.path("previous")), b)
        self.assertEqual([n for n in os.listdir(self.dir) if ".new." in n], [])   # no leftover temp links
        st = release.status(self.dir)
        self.assertEqual((st["current"], st["previous"]), (a12, b12))
        self.assertEqual({r["sha12"] for r in st["releases"] if r["complete"]}, {a12, b12})

    def test_refuses_what_is_not_a_complete_release(self):
        with self.assertRaises(release.ReleaseError):
            release.switch("previous", home=self.dir, log=self.log.append)
        with self.assertRaises(release.ReleaseError):
            release.switch("../../etc", home=self.dir, log=self.log.append)
        os.makedirs(os.path.join(self.dir, "releases", "0123456789ab"))
        with self.assertRaises(release.ReleaseError):
            release.switch("0123456789ab", home=self.dir, log=self.log.append)
        self.assertFalse(os.path.lexists(self.path("current")))


TASK_PROBE = r"""
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("dispatch_in_release", sys.argv[1])
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)
p = d.task_settings("T20261130120000-abcdef", "wallet", sys.argv[2], [], {}, repo_dir=sys.argv[3])
print(json.dumps({"repo_dir": d.REPO_DIR, "settings": p, "conf": d.CONF_DIR,
                  "mods": {m: sys.modules[m].__file__ for m in ("workercfg", "broker", "tasklog", "msgcheck",
                                                                "respolicy")}}))
"""


class TaskPinning(ReleaseBase):
    def test_a_task_keeps_its_hooks_bins_and_git_hooks_after_a_flip(self):
        a, b = self.build("a"), self.build("b")
        a12, b12 = self.sha12("a"), self.sha12("b")
        release.switch(a12, home=self.dir, log=self.log.append)
        tmp = os.path.join(self.home, "task-tmp")
        os.makedirs(tmp)
        # The dispatcher of release A, started the way start.sh --from-release starts it: through the path
        # via `current` (as bin/dispatcher resolves it), with A's rendered settings.
        env = dict(self.env, SW_CONF_DIR=os.path.join(a, "rendered", "worker"), SW_RELEASE=a12)
        r = subprocess.run([sys.executable, "-I", "-B", "-c", TASK_PROBE,
                            os.path.join(self.dir, "current", "worker", "dispatch.py"), tmp, self.repo],
                           env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["repo_dir"], a)                      # realpath: the release, not current/
        for m, f in out["mods"].items():
            self.assertTrue(f.startswith(a + "/"), (m, f))
        release.switch(b12, home=self.dir, log=self.log.append)    # the flip, while the task runs
        with open(out["settings"]) as fh:
            s = json.load(fh)
        for c in hook_commands(s):
            self.assertIn(a + "/", c)
            self.assertNotIn(b + "/", c)
            self.assertNotIn("/current/", c)
        hook = re.search(r"(\S+/block-publish\.py)", " ".join(hook_commands(s))).group(1)
        with open(hook) as fh:
            self.assertNotIn(B_MARK, fh.read())
        code_a = os.path.join(self.ro, "releases", a12)
        self.assertEqual(s["env"]["PATH"].split(":")[0], os.path.join(code_a, "bin"))
        with open(os.path.join(code_a, "bin", "wk-heavy")) as fh:
            self.assertNotIn(B_MARK, fh.read())
        with open(os.path.join(self.ro, "releases", b12, "bin", "wk-heavy")) as fh:
            self.assertIn(B_MARK, fh.read())                         # B has its own copy
        cfg = git_config(s["env"])
        self.assertIn(("core.hooksPath", os.path.join(code_a, "git-hooks")), cfg)
        self.assertEqual(s["env"]["TMPDIR"], tmp)                   # the task's own additions are there too


DISPATCH_RE = re.compile(r"(\S+)/worker/dispatch\.py")


class Dispatcher(ReleaseBase):
    def run_dispatcher(self, *args, env=None):
        return subprocess.run(["bash", os.path.join(self.dir, "bin", "dispatcher"), *args], env=env or self.env,
                              capture_output=True, text=True, timeout=60)

    def test_wrapper_resolves_current_once_per_start(self):
        a, b = self.build("a"), self.build("b")
        release.write_dispatcher(home=self.dir, log=self.log.append)
        r = self.run_dispatcher("--dry-run")
        self.assertEqual(r.returncode, 78, r.stderr)                # no current yet
        self.assertIn("does not point at a release", r.stderr)
        release.switch(self.sha12("a"), home=self.dir, log=self.log.append)
        r = self.run_dispatcher("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(DISPATCH_RE.search(r.stdout).group(1), a)
        release.switch(self.sha12("b"), home=self.dir, log=self.log.append)
        r = self.run_dispatcher("--dry-run", "--once")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(DISPATCH_RE.search(r.stdout).group(1), b)
        self.assertIn("--once", r.stdout)
        self.assertFalse(os.path.exists(self.conf))                 # nothing rendered into the flat conf dir

    def test_from_release_refuses_rendering_and_transient_units(self):
        rel = self.build("a")
        start = os.path.join(rel, "worker", "start.sh")
        for opt in ("--render-only", "--systemd"):
            r = subprocess.run(["bash", start, "--from-release", opt], env=self.env, capture_output=True,
                               text=True, timeout=60)
            self.assertEqual(r.returncode, 2, opt + r.stderr)
        r = subprocess.run(["bash", os.path.join(REPO, "worker", "start.sh"), "--from-release", "--dry-run"],
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 78)                          # the checkout is not a release
        self.assertIn("RELEASE.json", r.stderr)

    @unittest.skipUnless(all(shutil.which(b) for b in ("bwrap", "socat", "git")), "needs bwrap, socat and git")
    def test_from_release_once_runs_the_release_with_its_settings(self):
        a = self.build("a")
        release.switch(self.sha12("a"), home=self.dir, log=self.log.append)
        release.write_dispatcher(home=self.dir, log=self.log.append)
        env = dict(self.env, PATH=self.bindir + ":" + self.env["PATH"])
        r = self.run_dispatcher("--once", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"release {self.sha12('a')}: settings {a}/rendered/worker/settings.json", r.stdout)
        self.assertFalse(os.path.exists(self.conf))
        self.assertFalse(os.path.exists(os.path.join(self.ro, "bin")))   # flat ro code untouched
        self.assertTrue(os.path.isdir(os.path.join(self.ro, "tasks")))

    def test_flat_systemd_start_refuses_when_the_persistent_unit_exists(self):
        udir = os.path.join(self.home, "units")
        os.makedirs(udir)
        with open(os.path.join(udir, "signal-worker.service"), "w") as fh:
            fh.write("[Service]\n")
        calls = os.path.join(self.home, "systemd-run.calls")
        with open(os.path.join(self.bindir, "systemd-run"), "w") as fh:   # never the real one
            fh.write(f"#!/bin/sh\necho \"$@\" >> {calls}\n")
        os.chmod(os.path.join(self.bindir, "systemd-run"), 0o755)
        env = dict(self.env, PATH=self.bindir + ":" + self.env["PATH"], SAS_SYSTEMD_USER_DIR=udir)
        r = subprocess.run(["bash", os.path.join(REPO, "worker", "start.sh"), "--systemd"], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("systemctl --user start signal-worker", r.stderr)
        self.assertIn("worker-deploy <ref>", r.stderr)                 # B9.12: the pointer, before anything is rendered
        self.assertFalse(os.path.exists(calls))
        self.assertFalse(os.path.exists(self.conf))


class ConfigRender(Dispatcher):
    """B9.12: a release's settings against another config (release.render_config, start.sh --render-config) into
    <agent home>/rendered/<sha12>-<cfg12>/, picked by start.sh --from-release, and dispatch.py's ConfigStale handover."""

    def new_config(self, cfg_path, **extra):
        with open(self.path("config.json")) as fh:
            cfg = json.load(fh)
        cfg.update(extra)
        with open(cfg_path, "w") as fh:
            json.dump(cfg, fh, indent=1)
        return cfg_path

    def test_render_config_is_read_only_reused_and_picked_by_the_start(self):
        a = self.build("a")
        a12 = self.sha12("a")
        release.switch(a12, home=self.dir, log=self.log.append)
        release.write_dispatcher(home=self.dir, log=self.log.append)
        # With the build-time config the release's own settings are used, and render_config says so.
        self.assertEqual(release.render_config(a, self.path("config.json"), home=self.dir, env=self.env,
                                               log=self.log.append), os.path.join(a, "rendered", "worker"))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "rendered")))
        cand = self.new_config(os.path.join(self.home, "cand.json"), b912_note="changed")
        conf = release.render_config(a, cand, home=self.dir, env=self.env, commit="c" * 40, log=self.log.append)
        dg = release.cfgrender.digest(cand)
        want = os.path.join(self.dir, "rendered", f"{a12}-{dg[:12]}")
        self.assertEqual(conf, os.path.join(want, "worker"))
        with open(os.path.join(want, "RENDER.json")) as fh:
            meta = json.load(fh)
        self.assertEqual((meta["release"], meta["config_sha256"], meta["config_commit"]), (a12, dg, "c" * 40))
        for d, dirs, files in os.walk(want):
            self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o555, d)
        with open(os.path.join(conf, "settings.json")) as fh:
            s = json.load(fh)
        for c in hook_commands(s):                                  # still this release's hooks
            self.assertIn(a + "/", c)
        self.assertEqual(release.config_renders(a12, self.dir), [want])
        before = os.stat(os.path.join(want, "RENDER.json")).st_mtime_ns
        self.assertEqual(release.render_config(a, cand, home=self.dir, env=self.env, log=self.log.append), conf)
        self.assertEqual(os.stat(os.path.join(want, "RENDER.json")).st_mtime_ns, before)
        # The start picks the per-config dir only while that config is the installed one.
        r = self.run_dispatcher("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"settings {a}/rendered/worker/settings.json", r.stderr)
        shutil.copy(cand, self.path("config.json"))
        r = self.run_dispatcher("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"settings {conf}/settings.json", r.stderr)

    def test_a_release_without_render_config_is_refused(self):
        a = self.build("a")
        start = os.path.join(a, "worker", "start.sh")
        os.chmod(os.path.dirname(start), 0o755)
        os.chmod(start, 0o644)
        with open(start) as fh:
            body = fh.read().replace("--render-config)", "--render-cfg-removed)")
        with open(start, "w") as fh:
            fh.write(body)
        cand = self.new_config(os.path.join(self.home, "cand.json"), b912_note="x")
        with self.assertRaises(release.ReleaseError) as cm:
            release.render_config(a, cand, home=self.dir, env=self.env, log=self.log.append)
        self.assertIn("predates per-config rendering", str(cm.exception))
        self.assertEqual(os.listdir(os.path.join(self.dir, "rendered")) if os.path.isdir(
            os.path.join(self.dir, "rendered")) else [], [])

    def test_dispatch_hands_over_on_config_stale_only_when_the_render_exists(self):
        a = self.build("a")
        a12 = self.sha12("a")
        own = os.path.join(a, "rendered", "worker")
        env = {"SW_RELEASE": a12, "SW_RELEASE_DIR": a, "SW_CONF_DIR": own, "SIGNAL_AGENT_HOME": self.dir,
               "HOME": self.home}
        from unittest import mock
        import importlib.util
        with mock.patch.dict(os.environ, env):
            spec = importlib.util.spec_from_file_location(f"dispatch_b912_{os.getpid()}",
                                                          os.path.join(REPO, "worker", "dispatch.py"))
            d = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(d)
            self.assertFalse(d.config_handover_ready())             # the installed config is the build-time one
            cand = self.new_config(os.path.join(self.home, "cand.json"), b912_note="y")
            shutil.copy(cand, self.path("config.json"))
            self.assertFalse(d.config_handover_ready())             # changed, but nothing rendered for it: drain
            release.render_config(a, cand, home=self.dir, env=self.env, log=self.log.append)
            self.assertTrue(d.config_handover_ready())              # rendered: hand over to restart on it
            d.CONF_DIR = release.cfgrender.conf_dir(self.dir, a)
            self.assertFalse(d.config_handover_ready())             # already on it: not a handover loop
            d.RELEASE = None
            d.CONF_DIR = own
            self.assertFalse(d.config_handover_ready())             # a flat start never hands over


class PointerLayer(ReleaseBase):
    def test_link_scripts_late_binds_and_the_flat_install_reverts(self):
        a, b = self.build("a"), self.build("b")
        release.switch(self.sha12("a"), home=self.dir, log=self.log.append)
        with open(self.path("send.py"), "rb") as fh:
            flat = fh.read()
        names = release.link_scripts(home=self.dir, log=self.log.append)
        self.assertIn("send.py", names)
        self.assertIn("probe.sh", names)
        for n in names:
            self.assertTrue(os.path.islink(self.path(n)), n)
        self.assertEqual(os.readlink(self.path("send.py")), "current/scripts/send.py")
        self.assertEqual(os.path.realpath(self.path("send.py")), os.path.join(a, "scripts", "send.py"))
        self.assertEqual(os.path.realpath(self.path("probe.sh")), os.path.join(a, "rendered", "probe.sh"))
        aside = glob.glob(os.path.join(self.dir, "pre-releases", "*", "send.py"))
        self.assertEqual(len(aside), 1)
        with open(aside[0], "rb") as fh:
            self.assertEqual(fh.read(), flat)
        self.assertTrue(os.path.isfile(self.path("config.json")) and not os.path.islink(self.path("config.json")))
        # A script run through the link imports from the release it resolved to (realpath), not the home.
        probe = ("import os, sys; sys.argv=[sys.argv[1]]; p=os.path.dirname(os.path.realpath(sys.argv[0])); "
                 "print(p)")
        r = subprocess.run([sys.executable, "-I", "-c", probe, self.path("send.py")], capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), os.path.join(a, "scripts"))
        release.switch(self.sha12("b"), home=self.dir, log=self.log.append)
        with open(self.path("send.py")) as fh:
            self.assertIn(B_MARK, fh.read())                          # resolved per call: now B
        # The flat install replaces the links with copies again (never writing through them).
        r = subprocess.run(["bash", os.path.join(REPO, "install.sh")], env=self.env, capture_output=True, text=True,
                           timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for n in ("send.py", "task.py", "probe.sh"):
            self.assertFalse(os.path.islink(self.path(n)), n)
        with open(os.path.join(b, "scripts", "send.py")) as fh:
            self.assertIn(B_MARK, fh.read())                          # the release is untouched

    def test_unit_points_through_current_and_never_starts(self):
        body = release.render_unit(home=self.dir, path_env="/opt/50%/bin:/usr/bin", claude="/opt/claude",
                                   data=self.data)
        self.assertIn(f'ExecStart="{self.dir}/bin/dispatcher"', body)
        self.assertIn(f'Environment="SW_RELEASE_LINK={self.dir}/current"', body)
        self.assertIn('Environment="PATH=/opt/50%%/bin:/usr/bin"', body)
        for line in ("Restart=always", "KillMode=mixed", "RestartPreventExitStatus=78", "UMask=0002"):
            self.assertIn(line + "\n", body)
        self.assertNotRegex(body, r"@[A-Z_]+@")

    def test_install_release_end_to_end_with_a_fake_systemctl(self):
        udir = os.path.join(self.home, "units")
        calls = os.path.join(self.home, "systemctl.calls")
        fake = os.path.join(self.bindir, "fake-systemctl")
        with open(fake, "w") as fh:
            fh.write(f"#!/bin/sh\necho \"$@\" >> {calls}\n")
        os.chmod(fake, 0o755)
        env = dict(self.env, SAS_SYSTEMCTL=fake, SAS_SYSTEMD_USER_DIR=udir)
        inst = os.path.join(SRC["dir"], "install.sh")
        r = subprocess.run(["bash", inst, "--release", SRC["a"], "--units"], env=env, capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        a12, b12 = self.sha12("a"), self.sha12("b")
        self.assertEqual(release.current(self.dir), a12)
        self.assertTrue(os.access(os.path.join(self.dir, "bin", "dispatcher"), os.X_OK))
        self.assertTrue(os.path.isfile(os.path.join(udir, "signal-worker.service")))
        with open(calls) as fh:
            self.assertEqual(fh.read().split("\n")[:-1], ["--user daemon-reload"])   # never enable or start
        self.assertFalse(os.path.islink(self.path("send.py")))           # scripts linked only on request
        r = subprocess.run(["bash", inst, "--release", "main", "--no-switch"], env=env, capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(release.current(self.dir), a12)
        r = subprocess.run(["bash", inst, "--switch", b12], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((release.current(self.dir), release.previous(self.dir)), (b12, a12))
        r = subprocess.run(["bash", inst, "--release", "main", "--link-scripts"], env=env, capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(os.path.islink(self.path("send.py")))


class Realpath(unittest.TestCase):
    """No entry point finds its own dir through abspath: under a `current` symlink that names whatever
    `current` points at NOW, so imports after a flip could come from another release."""
    def test_python_entry_points_use_realpath(self):
        bad = []
        for f in glob.glob(os.path.join(REPO, "**", "*.py"), recursive=True) + \
                glob.glob(os.path.join(REPO, "worker", "bin", "*")):
            rel = os.path.relpath(f, REPO)
            if rel.startswith(("tests" + os.sep, ".")) or not os.path.isfile(f):
                continue
            with open(f, encoding="utf-8", errors="replace") as fh:
                src = fh.read()
            if re.search(r"dirname\(\s*os\.path\.abspath\(\s*__file__", src):
                bad.append(rel)
        self.assertEqual(bad, [])

    def test_shell_entry_points_resolve_physically(self):
        bad = []
        for f in glob.glob(os.path.join(REPO, "**", "*.sh"), recursive=True) + \
                [os.path.join(REPO, "worker", "githooks", "hook")]:
            rel = os.path.relpath(f, REPO)
            if rel.startswith(("tests" + os.sep, ".")):
                continue
            with open(f, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if re.search(r'cd "\$\(dirname [^)]*\)[^"]*" && pwd(?! -P)', line):
                        bad.append(f"{rel}: {line.strip()}")
        self.assertEqual(bad, [])


class FlatRender(WorkerHome):
    def test_flat_render_still_uses_the_shared_ro_dir(self):
        self.render()
        s = self.settings()
        ro = os.path.join(self.home, ".signal-worker-ro")
        self.assertEqual(s["env"]["PATH"].split(":")[0], os.path.join(ro, "bin"))
        self.assertEqual(s["env"]["BASH_ENV"], os.path.join(ro, "bin", "wk-env.sh"))
        self.assertIn(("core.hooksPath", os.path.join(ro, "git-hooks")), git_config(s["env"]))
        for c in hook_commands(s):
            self.assertIn(REPO + "/", c)
        self.assertTrue(os.path.isfile(os.path.join(ro, "git-hooks", "commit-msg")))
        self.assertTrue(os.path.isfile(os.path.join(ro, "bin", "wk-heavy")))


if __name__ == "__main__":
    unittest.main()
