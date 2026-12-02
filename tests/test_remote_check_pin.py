"""The remote-check pin (blue/green B9.11): remote-check.pin names a commit of the remote-check repo;
tools/release.py archives it into releases/<sha12>/tools/remote-check/ (read-only, recorded in RELEASE.json),
refuses a pin that is malformed or names no commit there, and builds a commit without a pin as before. A
release start points SW_REMOTE_CHECK at that copy (start.sh --from-release, broker.default_remote_check,
dispatch.REMOTE_CHECK) unless it is already set (shadow's stub). The harness source and the remote-check repo
are temp git repos (test_release_layout's); no real remote-check clone is ever read."""
import os, shutil, stat, subprocess, sys, unittest

from common import REPO
import test_release_layout as trl

sys.path.insert(0, os.path.join(REPO, "worker"))
import broker  # noqa: E402

release = trl.release
SRC = trl.SRC
RC = {}           # the temp remote-check repo: {"dir", "sha"}


def setUpModule():
    """test_release_layout's source repo (commits old, a, b; none with a pin), a temp remote-check repo, and
    three more harness commits on top of b: `pinned` (a pin to that repo's commit), `badpin` (a 40-hex sha
    that is no commit there) and `malformed` (not a sha)."""
    trl.setUpModule()
    rc = os.path.join(SRC["base"], "remote-check-git")
    trl._git(SRC["base"], "init", "-q", "-b", "main", rc)
    os.makedirs(os.path.join(rc, "src"))
    with open(os.path.join(rc, "src", "cli.ts"), "w") as fh:
        fh.write("// fake remote-check cli\nconsole.log('remote-check');\n")
    with open(os.path.join(rc, "package.json"), "w") as fh:
        fh.write('{"name": "remote-check", "private": true, "type": "module"}\n')
    trl._git(rc, "add", "-A")
    trl._git(rc, "commit", "-q", "-m", "remote-check")
    RC.update(dir=rc, sha=trl._git(rc, "rev-parse", "HEAD"))
    d = SRC["dir"]
    for name, body in (("pinned", f"# a comment\n\n{RC['sha']}  trailing words are ignored\n"),
                       ("badpin", "0123456789abcdef0123456789abcdef01234567\n"),
                       ("malformed", "# only a comment, then\nd762673\n")):
        with open(os.path.join(d, release.PIN_FILE), "w") as fh:
            fh.write(body)
        trl._git(d, "add", "-A")
        trl._git(d, "commit", "-q", "-m", name)
        SRC[name] = trl._git(d, "rev-parse", "HEAD")


def tearDownModule():
    trl.tearDownModule()


class Pin(trl.ReleaseBase):
    def setUp(self):
        super().setUp()
        self.env["SW_REMOTE_CHECK_REPO"] = RC["dir"]
        self.env.pop("SW_REMOTE_CHECK", None)
        self.env.pop("SW_RELEASE_DIR", None)

    def assert_nothing_built(self):
        self.assertEqual(os.listdir(os.path.join(self.dir, "releases")), [".build.lock"])

    def test_pinned_remote_check_is_archived_read_only_and_recorded(self):
        rel = self.build("pinned")
        cli = os.path.join(rel, "tools", "remote-check", "src", "cli.ts")
        with open(cli) as fh:
            self.assertIn("fake remote-check cli", fh.read())
        self.assertEqual(stat.S_IMODE(os.stat(cli).st_mode), 0o444)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(cli)).st_mode), 0o555)
        self.assertTrue(os.path.isfile(os.path.join(rel, "tools", "remote-check", "package.json")))
        meta = release.read_release(rel)
        self.assertEqual(meta["remote_check"], RC["sha"])
        self.assertEqual(meta["remote_check_source"], os.path.realpath(RC["dir"]))
        self.assertEqual(release.read_pin(os.path.join(rel, release.PIN_FILE)), RC["sha"])

    def test_a_pin_naming_no_commit_refuses_the_build(self):
        with self.assertRaises(release.ReleaseError) as cm:
            self.build("badpin")
        self.assertIn("is not a commit in", str(cm.exception))
        self.assert_nothing_built()

    def test_a_malformed_pin_refuses_the_build(self):
        with self.assertRaises(release.ReleaseError) as cm:
            self.build("malformed")
        self.assertIn("not a full 40-hex commit sha", str(cm.exception))
        self.assert_nothing_built()

    def test_a_missing_remote_check_repo_refuses_the_build(self):
        self.env["SW_REMOTE_CHECK_REPO"] = os.path.join(self.home, "no-such-repo")
        with self.assertRaises(release.ReleaseError) as cm:
            self.build("pinned")
        self.assertIn("no remote-check repo", str(cm.exception))
        self.assert_nothing_built()

    def test_a_commit_without_a_pin_builds_without_remote_check(self):
        rel = self.build("a")
        self.assertFalse(os.path.lexists(os.path.join(rel, "tools", "remote-check")))
        self.assertNotIn("remote_check", release.read_release(rel))

    def test_read_pin(self):
        p = os.path.join(self.home, "pin")
        self.assertIsNone(release.read_pin(p))
        for body in ("", "# nothing\n\n", "D7626739299C41739ADBC539212A5AF0461B2C0C\n"):
            with open(p, "w") as fh:
                fh.write(body)
            with self.assertRaises(release.ReleaseError):
                release.read_pin(p)


DISPATCH_PROBE = r"""
import importlib.util, sys
spec = importlib.util.spec_from_file_location("dispatch_in_release", sys.argv[1])
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)
print(d.REMOTE_CHECK)
"""


class ReleaseStart(trl.ReleaseBase):
    def setUp(self):
        super().setUp()
        self.env["SW_REMOTE_CHECK_REPO"] = RC["dir"]
        self.env.pop("SW_REMOTE_CHECK", None)
        self.env.pop("SW_RELEASE_DIR", None)

    def test_broker_default(self):
        rel = self.build("pinned")
        copy = os.path.join(rel, "tools", "remote-check", "src", "cli.ts")
        self.assertEqual(broker.default_remote_check({"SW_RELEASE_DIR": rel}), copy)
        self.assertEqual(broker.default_remote_check({"SW_RELEASE_DIR": rel, "SW_REMOTE_CHECK": "stub"}), "stub")
        self.assertEqual(broker.default_remote_check({}), broker.FLAT_REMOTE_CHECK)
        old = self.build("a")                                   # a release without a pin: the flat tree
        self.assertEqual(broker.default_remote_check({"SW_RELEASE_DIR": old}), broker.FLAT_REMOTE_CHECK)

    def dispatch_remote_check(self, rel, **extra):
        env = dict(self.env, SW_CONF_DIR=os.path.join(rel, "rendered", "worker"), SW_RELEASE=os.path.basename(rel),
                   SW_RELEASE_DIR=rel, **extra)
        r = subprocess.run([sys.executable, "-I", "-B", "-c", DISPATCH_PROBE, os.path.join(rel, "worker", "dispatch.py")],
                           env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip().splitlines()[-1]

    def test_the_release_dispatcher_uses_its_own_copy(self):
        rel = self.build("pinned")
        self.assertEqual(self.dispatch_remote_check(rel), os.path.join(rel, "tools", "remote-check", "src", "cli.ts"))
        self.assertEqual(self.dispatch_remote_check(rel, SW_REMOTE_CHECK="/stub/remote-check"), "/stub/remote-check")

    @unittest.skipUnless(all(shutil.which(b) for b in ("bwrap", "socat", "git")), "needs bwrap, socat and git")
    def test_start_from_release_exports_the_release_copy(self):
        rel = self.build("pinned")
        release.switch(os.path.basename(rel), home=self.dir, log=self.log.append)
        release.write_dispatcher(home=self.dir, log=self.log.append)
        # A python that reports SW_REMOTE_CHECK instead of running the dispatcher; anything else runs as usual.
        fake = os.path.join(self.home, "python-probe")
        with open(fake, "w") as fh:
            fh.write('#!/bin/sh\ncase "$*" in *worker/dispatch.py*) echo "RC=${SW_REMOTE_CHECK:-}"; exit 0 ;; esac\n'
                     f'exec {sys.executable} "$@"\n')
        os.chmod(fake, 0o755)
        env = dict(self.env, PATH=self.bindir + ":" + self.env["PATH"], SAS_PYTHON=fake)
        for extra, want in (({}, os.path.join(rel, "tools", "remote-check", "src", "cli.ts")),
                            ({"SW_REMOTE_CHECK": "/stub/remote-check"}, "/stub/remote-check")):
            r = subprocess.run(["bash", os.path.join(self.dir, "bin", "dispatcher"), "--once"], env=dict(env, **extra),
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn(f"RC={want}\n", r.stdout)


if __name__ == "__main__":
    unittest.main()
