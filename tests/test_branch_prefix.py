"""The worker branch prefix: defined once (scripts/branchprefix.py, config key worker.branch_prefix, default
"worker/"), read by every check that decides whether a branch is the worker's own. A branch that is not the
worker's own is still refused, and a changed prefix is honoured by all of them together."""
import importlib.util, json, os, subprocess, sys, unittest
from unittest import mock

from common import REPO, SCRIPTS
from test_worker_settings import hook
from worker_common import WorkerHome
import test_worker_dispatch as twd

sys.path.insert(0, SCRIPTS)
sys.path.insert(0, os.path.join(REPO, "worker"))
import branchprefix, flow, merging, pollwork, workercfg  # noqa: E402

CUSTOM = "agent-x/"
# Not the worker's own under either prefix: the default branch, another person's, a look-alike, the retired prefix.
FOREIGN = ["main", "master", "feature/x", "workers/x", "worker-x", "wor/x", "release/1", "agent-x", "xworker/x",
           "b" + "b/T1-x", "agent-xy/T1-x"]


def env_prefix(value):
    return mock.patch.dict(os.environ, {branchprefix.ENV: value} if value is not None else {}, clear=False)


class Definition(unittest.TestCase):
    def test_default_is_worker_slash_and_config_default_follows(self):
        self.assertEqual(branchprefix.DEFAULT_PREFIX, "worker/")
        self.assertEqual(workercfg.DEFAULTS["branch_prefix"], branchprefix.DEFAULT_PREFIX)
        w, probs = workercfg.parse({"worker": {"repos": {}}})
        self.assertEqual((w["branch_prefix"], probs), ("worker/", []))
        os.environ.pop(branchprefix.ENV, None)
        self.assertEqual(branchprefix.current(), "worker/")

    def test_only_one_word_and_a_slash_is_a_prefix(self):
        for ok in ("worker/", "agent-x/", "a1/", "w" * 24 + "/"):
            self.assertTrue(branchprefix.valid(ok), ok)
        for bad in ("", "/", "worker", "Worker/", "a/b/", "-a/", "1a/", "a b/", "a//", "w" * 25 + "/", "../", "a.b/", None, 3, ["a/"]):
            self.assertFalse(branchprefix.valid(bad), repr(bad))

    def test_config_accepts_a_valid_prefix_and_reports_an_invalid_one(self):
        w, probs = workercfg.parse({"worker": {"repos": {}, "branch_prefix": CUSTOM}})
        self.assertEqual((w["branch_prefix"], probs), (CUSTOM, []))
        for bad in ("", "main", "/", "a/b/", "Agent/", 5):
            w, probs = workercfg.parse({"worker": {"repos": {}, "branch_prefix": bad}})
            self.assertTrue(any("worker.branch_prefix" in p for p in probs), repr(bad))
            self.assertEqual(w["branch_prefix"], "worker/")

    def test_an_invalid_environment_value_reads_as_the_default_never_as_something_broader(self):
        for bad in ("", "/", "a", "A/", "../", "x/y/"):
            with env_prefix(bad):
                self.assertEqual(branchprefix.current(), "worker/", repr(bad))
                self.assertFalse(branchprefix.is_ours("feature/x"))
        with env_prefix(None):
            self.assertEqual(branchprefix.configure("bad"), "worker/")

    def test_configure_sets_the_value_children_inherit(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(branchprefix.ENV, None)
            self.assertEqual(branchprefix.configure(CUSTOM), CUSTOM)
            self.assertEqual(os.environ[branchprefix.ENV], CUSTOM)


class Matchers(unittest.TestCase):
    """Every pure matcher: ours under the prefix in force, never anything else."""

    def check(self, prefix):
        with env_prefix(prefix):
            mine = prefix + "T1-x"
            self.assertTrue(branchprefix.is_ours(mine))
            self.assertTrue(workercfg.valid_branch(mine))
            self.assertTrue(workercfg.valid_branch(prefix + "a/b"))
            view = {"number": 7, "headRefName": mine, "author": {"login": "w"}}
            self.assertIsNone(merging.ours(view, "w", "acme/wallet") if "isCrossRepository" not in view else None)
            self.assertEqual(flow.open_wk_heads([{"headRefName": mine, "author": {"login": "w"}}], "w"), {mine})
            self.assertTrue(pollwork.base_allowed(mine, "trunk"))
            for other in FOREIGN + [("worker/" if prefix != "worker/" else CUSTOM) + "T1-x"]:
                self.assertFalse(branchprefix.is_ours(other), other)
                self.assertFalse(workercfg.valid_branch(other), other)
                self.assertIsNotNone(merging.ours({"number": 7, "headRefName": other, "author": {"login": "w"}}, "w", "acme/wallet"), other)
                self.assertEqual(flow.open_wk_heads([{"headRefName": other, "author": {"login": "w"}}], "w"), set(), other)
                self.assertFalse(pollwork.base_allowed(other, "trunk"), other)
            self.assertFalse(workercfg.valid_branch(prefix + ".."))
            self.assertFalse(workercfg.valid_branch(prefix + "a..b"))

    def test_default_prefix(self):
        self.check("worker/")

    def test_changed_prefix(self):
        self.check(CUSTOM)

    def test_the_default_branch_is_never_a_worker_branch_whatever_the_prefix(self):
        for p in ("worker/", CUSTOM, "release/"):
            with env_prefix(p):
                self.assertFalse(branchprefix.is_ours("main"))
                self.assertFalse(pollwork.base_allowed("main", "other-default"))


class Hooks(WorkerHome):
    """block-publish.py (the worker's publish hook) and protect-unpushed.py (the session guard)."""

    def setUp(self):
        super().setUp()
        self.wts = {}
        for br in ("worker/T1-x", CUSTOM + "T1-x"):
            wt = os.path.join(self.work_dir, ".wk-worktrees", "wallet", br.replace("/", "_"))
            self.git("-C", self.repo, "worktree", "add", "-q", "-b", br, wt)
            self.wts[br] = wt

    def push(self, branch, prefix, **task):
        with env_prefix(prefix):
            return hook(f"git push origin {branch}", cwd=self.wts[branch], allow_push=True, **task)

    def test_default_prefix_pushes_its_own_branch_only(self):
        self.assertIsNone(self.push("worker/T1-x", None))
        self.assertIsNotNone(self.push(CUSTOM + "T1-x", None))
        for other in ("feature/x", "main", "b" + "b/T1-x", "workers/x"):
            with self.subTest(other=other):
                self.assertIsNotNone(hook(f"git push origin {other}", cwd=self.wts["worker/T1-x"], allow_push=True))

    def test_changed_prefix_is_honoured_by_the_push_rule(self):
        self.assertIsNone(self.push(CUSTOM + "T1-x", CUSTOM))
        self.assertIsNotNone(self.push("worker/T1-x", CUSTOM))
        for other in ("feature/x", "main", "agent-xy/T1", "workers/x"):
            with self.subTest(other=other), env_prefix(CUSTOM):
                self.assertIsNotNone(hook(f"git push origin {other}", cwd=self.wts[CUSTOM + "T1-x"], allow_push=True))

    def test_an_invalid_prefix_in_the_hook_environment_falls_back_to_the_default(self):
        self.assertIsNotNone(self.push(CUSTOM + "T1-x", "/"))
        self.assertIsNone(self.push("worker/T1-x", "/"))

    def test_task_worktree_rule_of_the_session_guard(self):
        path = os.path.join(REPO, "session", "hooks", "protect-unpushed.py")

        def task_worktree(prefix, branch):
            wt = self.wts[branch]
            env = {"SAS_TASK_WORKTREE": wt, "SAS_TASK_BRANCH": branch}
            if prefix:
                env[branchprefix.ENV] = prefix
            code = ("import importlib.util,sys\n"
                    f"s=importlib.util.spec_from_file_location('pu', {path!r}); m=importlib.util.module_from_spec(s)\n"
                    "s.loader.exec_module(m)\n"
                    f"print(m.task_worktree({wt!r}))\n")
            r = subprocess.run([sys.executable, "-B", "-c", code], env=dict(os.environ, HOME=self.home, SAS_GIT_SANDBOX="0", **env),
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip() == "True"

        self.assertTrue(task_worktree(None, "worker/T1-x"))
        self.assertFalse(task_worktree(None, CUSTOM + "T1-x"))
        self.assertTrue(task_worktree(CUSTOM, CUSTOM + "T1-x"))
        self.assertFalse(task_worktree(CUSTOM, "worker/T1-x"))


class Dispatcher(twd.Worktrees):
    """End to end with the fake claude: the branch the dispatcher makes, and the env its hooks get."""


    def run_with(self, **over):
        self.set_worker(allow_push=True, **over)
        self.render()
        self.queue(self.task(self.ts, tid=self.TID))
        self.dispatch()
        with open(os.path.join(self.claude_log, "branch")) as fh:
            branch = fh.read().strip()
        with open(os.path.join(self.state, "runs", self.TID + ".settings.json")) as fh:
            cmds = [h["command"] for m in json.load(fh)["hooks"]["PreToolUse"] for h in m["hooks"]]
        return branch, [c for c in cmds if "block-publish.py" in c or "protect-unpushed.py" in c]

    def test_default_prefix_names_the_branch_and_the_hook_env(self):
        branch, env = self.run_with()
        self.assertTrue(branch.startswith("worker/" + self.TID), branch)
        self.assertEqual(len(env), 2)                       # the publish hook and the session guard both get it
        for c in env:
            self.assertIn("SW_BRANCH_PREFIX=worker/ ", c)

    def test_changed_prefix_names_the_branch_and_the_hook_env(self):
        branch, env = self.run_with(branch_prefix=CUSTOM)
        self.assertTrue(branch.startswith(CUSTOM + self.TID), branch)
        self.assertEqual(len(env), 2)
        for c in env:
            self.assertIn(f"SW_BRANCH_PREFIX={CUSTOM} ", c)
        self.assertEqual(self.git("-C", self.repo, "branch", "--list", "worker/*"), "")

    def test_an_invalid_prefix_stops_the_dispatcher_before_it_starts_anything(self):
        self.set_worker(allow_push=True, branch_prefix="Main")
        self.queue(self.task(self.ts, tid=self.TID))
        r = subprocess.run([sys.executable, "-B", twd.DISPATCH, "--once"], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("branch_prefix", r.stdout + r.stderr)
        self.assertEqual(self.git("-C", self.repo, "branch", "--list", "Main*"), "")


for _n in [n for n in dir(twd.Worktrees) if n.startswith("test")]:
    setattr(Dispatcher, _n, None)             # only this class's own tests: not the ones it inherits its fixture from


if __name__ == "__main__":
    unittest.main()
