"""The deterministic sign-off check before rework, and the host-side repair (A-49, A-50): worker/signoff.py
on throwaway git repos (a real ssh signing key, the worker's allowed_signers), and the dispatcher using it
before every pass type, at the end of a run, and in the upkeep poll. GitHub is a fake gh, origin a local
bare repo; nothing touches the real HOME, GitHub or the network."""
import json, os, shutil, subprocess, sys, tempfile, time, unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "worker"))
import signoff  # noqa: E402

from test_worker_review_pass import CHECKS, PRWork, REVIEW, TID2  # noqa: E402
from test_worker_stage_a import PR_BRANCH, TID  # noqa: E402
from test_worker_upkeep import HEAD, Poll  # noqa: E402

WORKER = "Test Worker <worker@example.org>"
HAVE_KEYGEN = bool(shutil.which("ssh-keygen"))


def make_key(d):
    key = os.path.join(d, "signing_key")
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "worker", "-f", key], check=True,
                   capture_output=True, timeout=60)
    with open(key + ".pub") as fh:
        pub = fh.read().split()
    signers = os.path.join(d, "allowed_signers")
    with open(signers, "w") as fh:
        fh.write(f'worker@example.org namespaces="git" {pub[0]} {pub[1]}\n')
    return key, signers


class Repo:
    """A throwaway repo with git run under a temp HOME (no global config)."""
    def __init__(self, d, key=None, signers=None):
        self.d, self.key, self.signers = d, key, signers
        self.home = os.path.join(d, "home")
        os.makedirs(self.home, exist_ok=True)
        self.path = os.path.join(d, "repo")
        self.git("init", "-q", "-b", "main", self.path)

    def git(self, *args, who=WORKER, committer=None, check=True, cwd=None):
        name, email = who[:who.index("<")].strip(), who[who.index("<") + 1:-1]
        cname, cemail = (committer or (name, email))
        env = dict(os.environ, HOME=self.home, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
                   GIT_COMMITTER_NAME=cname, GIT_COMMITTER_EMAIL=cemail)
        for k in [k for k in env if k.startswith("GIT_CONFIG_") and k != "GIT_CONFIG_NOSYSTEM"]:
            env.pop(k)
        pre = ["-c", "gpg.format=ssh"] + (["-c", "user.signingkey=" + self.key] if self.key else []) + \
              (["-c", "gpg.ssh.allowedSignersFile=" + self.signers] if self.signers else [])
        r = subprocess.run(["git", *pre, *(["-C", cwd or self.path] if args[0] != "init" else []), *args], env=env,
                           capture_output=True, text=True, timeout=60)
        if check and r.returncode != 0:
            raise AssertionError(f"git {' '.join(args)}: {r.stderr}")
        return r

    def commit(self, fname, text, msg, s=True, S=True, **kw):
        with open(os.path.join(self.path, fname), "w") as fh:
            fh.write(text)
        self.git("add", fname)
        self.git("commit", "-q", *(["-s"] if s else []), *(["-S"] if S and self.key else ["--no-gpg-sign"]), "-m", msg,
                 **kw)
        return self.sha("HEAD")

    def sha(self, ref):
        return self.git("rev-parse", ref).stdout.strip()

    def run(self, *args, cwd=None, check=True, env=None):
        """signoff.repair()'s git runner."""
        e = dict(os.environ, HOME=self.home, GIT_CONFIG_NOSYSTEM="1", **(env or {}))
        r = subprocess.run(["git", "-C", cwd or self.path, *args], env=e, capture_output=True, text=True, timeout=60)
        if check and r.returncode != 0:
            raise AssertionError(f"git {' '.join(args)}: {r.stderr}")
        return r

    def out(self, *args):
        return self.run("-c", "gpg.ssh.allowedSignersFile=" + (self.signers or "/dev/null"), *args).stdout


@unittest.skipUnless(HAVE_KEYGEN, "needs ssh-keygen")
class CheckAndRepair(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="signoff-check-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.key, self.signers = make_key(self.tmp)
        self.r = Repo(self.tmp, self.key, self.signers)
        self.base = self.r.commit("a.txt", "a\n", "base")
        self.r.git("switch", "-q", "-c", "worker/x")

    def check(self, head="HEAD"):
        return signoff.check(self.r.out, "main", head, "worker@example.org")

    def repair(self, head="HEAD"):
        return signoff.repair(self.r.run, "main", self.r.sha(head), WORKER, self.key, self.signers,
                              tmp_parent=self.tmp)

    def test_classification(self):
        ok = self.r.commit("b.txt", "b\n", "signed and signed off")
        bare = self.r.commit("c.txt", "c\n", "no trailer", s=False)
        unsigned = self.r.commit("d.txt", "d\n", "unsigned", S=False)
        web = self.r.commit("e.txt", "e\n", "GitHub rebased it and lost the trailer", s=False, S=False,
                            committer=("GitHub", "noreply@github.com"))
        web_ok = self.r.commit("f.txt", "f\n", "GitHub rebased, trailer kept\n\nSigned-off-by: " + WORKER, s=False, S=False,
                               committer=("GitHub", "noreply@github.com"))
        alice = self.r.commit("g.txt", "g\n", "a suggestion", s=False, S=False, who="Alice <alice@example.org>",
                              committer=("GitHub", "noreply@github.com"))
        res = self.check()
        self.assertEqual([s for s, _ in res["own_ok"]], [web_ok, ok])      # newest first
        bad = dict(res["own_bad"])
        self.assertEqual(set(bad), {bare, unsigned, web})
        self.assertIn("no Signed-off-by", bad[bare])
        self.assertEqual(bad[unsigned], "unsigned")
        self.assertNotIn("unsigned", bad[web])                             # GitHub signs web-flow commits
        self.assertEqual([s for s, _ in res["foreign"]], [alice])
        self.assertTrue(signoff.failed(res))
        self.assertNotIn(self.base, signoff.report(res))                   # already on the base: never checked

    def test_dco_only_classification(self):
        self.r.commit("b.txt", "b\n", "no trailer", s=False)
        res = self.check()
        self.assertEqual(signoff.dco_only(res, []), (True, "DCO-only"))                          # CI green
        self.assertTrue(signoff.dco_only(res, [{"name": "DCO", "bucket": "fail"},
                                               {"name": "verify-signatures", "bucket": "fail"},
                                               {"name": "unit", "bucket": "pass"}])[0])
        only, why = signoff.dco_only(res, [{"name": "DCO", "bucket": "fail"}, {"name": "lint", "bucket": "fail"}])
        self.assertFalse(only)
        self.assertIn("lint", why)
        self.assertFalse(signoff.dco_only(res, [], unresolved=2)[0])
        self.assertFalse(signoff.dco_only(res, [], other_reasons=["changes requested by alice"])[0])
        self.r.git("commit", "-q", "--amend", "-s", "-S", "--no-edit")
        self.assertEqual(signoff.dco_only(self.check(), []), (False, "the sign-off check passes"))

    def test_repair_keeps_the_tree_and_merges(self):
        self.r.commit("b.txt", "b\n", "no trailer", s=False)
        self.r.git("switch", "-q", "main")
        self.r.commit("m.txt", "m\n", "base moved")
        self.r.git("switch", "-q", "worker/x")
        self.r.git("merge", "-q", "--no-ff", "--no-gpg-sign", "-m", "merge main (unsigned, no trailer)", "main")
        self.r.commit("c.txt", "c\n", "unsigned", S=False)
        old = self.r.sha("HEAD")
        new = self.repair()
        self.assertNotEqual(new, old)
        self.assertEqual(self.r.sha(new + "^{tree}"), self.r.sha(old + "^{tree}"))
        self.assertFalse(signoff.failed(self.check(new)))
        self.assertEqual(len(self.check(new)["own_ok"]), 3)
        self.assertEqual(len(self.r.out("log", "--format=%P", "-1", new + "~1").split()), 2)   # the merge is kept
        self.assertEqual(self.r.out("log", "--format=%(trailers:key=Signed-off-by,valueonly)", "-1", new).strip(),
                         WORKER)                                                               # no duplicate
        self.assertEqual(self.r.sha("HEAD"), old)                       # the checkout is untouched
        self.assertNotIn(".signoff-repair-", self.r.run("worktree", "list").stdout)

    def test_evil_merge_keeps_its_tree(self):
        """commit-tree reuses every commit's own tree (B2), so a merge with an extra change keeps it exactly
        (the rebase this replaced lost it, and was refused on the tree check)."""
        self.r.commit("b.txt", "b\n", "work", s=False)
        self.r.git("switch", "-q", "main")
        self.r.commit("m.txt", "m\n", "base moved")
        self.r.git("switch", "-q", "worker/x")
        self.r.git("merge", "-q", "--no-ff", "--no-commit", "main")
        with open(os.path.join(self.r.path, "evil.txt"), "w") as fh:
            fh.write("x\n")
        self.r.git("add", "evil.txt")
        self.r.git("commit", "-q", "-s", "-S", "-m", "merge with an extra file")
        old = self.r.sha("HEAD")
        new = self.repair()
        self.assertEqual(self.r.sha(new + "^{tree}"), self.r.sha(old + "^{tree}"))
        self.assertEqual(self.r.sha(new + "^2"), self.r.sha("main"))
        self.assertFalse(signoff.failed(self.check(new)))

    def test_conflicted_merge_is_repaired_with_its_tree_and_parents(self):
        """A conflicted merge committed with -s --no-edit keeps git's Conflicts block after the sign-off
        (finding 14d): the check fails on the message, and the repair rewrites it with the same tree and
        parents (the rebase this replaced stopped on the conflict)."""
        self.r.commit("a.txt", "branch\n", "branch side")
        self.r.git("switch", "-q", "main")
        self.r.commit("a.txt", "main\n", "main side")
        self.r.git("switch", "-q", "worker/x")
        self.r.git("merge", "-q", "-S", "--signoff", "main", check=False)    # conflicts
        with open(os.path.join(self.r.path, "a.txt"), "w") as fh:
            fh.write("resolved\n")
        self.r.git("add", "a.txt")
        self.r.git("commit", "-q", "-s", "-S", "--no-edit")
        old = self.r.sha("HEAD")
        self.assertIn("# Conflicts:", self.r.out("log", "-1", "--format=%B", old))
        res = self.check()
        self.assertEqual([s for s, _ in res["own_bad"]], [old])
        self.assertIn("Conflicts", dict(res["own_bad"])[old])
        self.assertTrue(signoff.message_faults(res))
        new = self.repair()
        self.assertNotEqual(new, old)
        self.assertEqual(self.r.sha(new + "^{tree}"), self.r.sha(old + "^{tree}"))
        self.assertEqual(self.r.out("log", "-1", "--format=%P", new).split(),
                         self.r.out("log", "-1", "--format=%P", old).split())     # the branch commit was fine
        msg = self.r.out("log", "-1", "--format=%B", new)
        self.assertNotIn("#", msg)
        self.assertEqual(msg.strip().splitlines()[-1], "Signed-off-by: " + WORKER)
        self.assertEqual(self.r.out("log", "-1", "--format=%G?", new).strip(), "G")
        self.assertFalse(signoff.failed(self.check(new)))
        self.assertEqual(self.r.sha("HEAD"), old)                       # the checkout is untouched

    def test_foreign_and_web_flow_merges_are_never_rewritten(self):
        self.r.commit("b.txt", "b\n", "no trailer", s=False)
        self.r.commit("c.txt", "c\n", "alice's", who="Alice <alice@example.org>")
        with self.assertRaisesRegex(signoff.Refused, "did not make"):
            self.repair()

    def test_no_key_or_identity_is_refused(self):
        self.r.commit("b.txt", "b\n", "no trailer", s=False)
        with self.assertRaisesRegex(signoff.Refused, "signing key"):
            signoff.repair(self.r.run, "main", self.r.sha("HEAD"), WORKER, os.path.join(self.tmp, "none"),
                           self.signers)
        with self.assertRaisesRegex(signoff.Refused, "identity"):
            signoff.repair(self.r.run, "main", self.r.sha("HEAD"), "nobody", self.key, self.signers)


# ------------------------------------------------------------------ the dispatcher, end to end

@unittest.skipUnless(HAVE_KEYGEN, "needs ssh-keygen")
class BeforeEveryPass(PRWork):
    """Fixture commits on the PR (PR_BRANCH, made by T <t@x>) are the worker's here: unsigned, no trailer."""
    def setUp(self):
        super().setUp()
        keydir = os.path.join(os.path.dirname(self.work_dir), "worker-key")
        os.makedirs(keydir)
        key, signers = make_key(keydir)
        with open(signers) as fh:
            line = fh.read()
        with open(signers, "a") as fh:                         # the fixture identity is the worker here
            fh.write(line.replace("worker@example.org", "t@x"))
        self.env.update(SW_SIGNOFF_CHECK="1", SW_WORKER_IDENT="T <t@x>", SW_SIGNING_KEY=key,
                        SW_ALLOWED_SIGNERS=signers)

    def write_grant(self):
        exp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 86400))
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "grants.json"), "w") as fh:
            json.dump({"wallet#7": {"repo": "wallet", "upstream": "acme/wallet", "pr": 7, "branch": PR_BRANCH,
                                    "granted_at": "x", "expires_at": exp, "passes_left": 3, "used": [],
                                    "revoked": None}}, fh)

    def info(self, author):
        return ("pr view 7 --repo acme/wallet --json author", {
            "author": {"login": author}, "baseRefName": "main", "headRefName": PR_BRANCH, "headRefOid": self.pr_head,
            "isCrossRepository": False}, 0)

    def origin_head(self):
        return self.git("-C", self.origin, "rev-parse", PR_BRANCH)

    def ran(self):
        return os.path.exists(os.path.join(self.claude_log, "prompt"))

    def jobs(self):
        return [("review_pass", {"review_pass": True}), ("merge_pass", {"merge_pass": True}),
                ("restack_pass", {"restack_pass": True}), ("task", {"owner_ts": self.ts})]

    def test_refused_when_not_ours_for_every_pass_type(self):
        for kind, extra in self.jobs():
            with self.subTest(kind=kind):
                for f in ("prompt",):
                    if os.path.exists(os.path.join(self.claude_log, f)):
                        os.remove(os.path.join(self.claude_log, f))
                self.write_grant()
                self.github(pr=self.pr(), extra=[self.info("someone-else"),
                                                 ("pr view 7 --repo acme/wallet --json baseRefName",
                                                  {"baseRefName": "main"}, 0),
                                                 ("api graphql", REVIEW, 0),
                                                 ("api repos/acme/wallet/collaborators/alice/permission",
                                                  {"permission": "write", "role_name": "write"}, 0)])
                tid = f"T2026112613000{len(kind) % 10}-{kind[:3].encode().hex()}"
                self.queue(dict({"id": tid, "repo": "wallet", "pr": 7}, **extra))
                self.dispatch()
                self.assertFalse(self.ran())                                    # nothing launched
                self.assertIn("repair was refused", self.outcome("rejected", tid))
                self.assertIn("not the worker's account", self.outcome("rejected", tid))
                self.assertEqual(self.origin_head(), self.pr_head)               # never rewritten
                os.remove(os.path.join(self.state, "signoff-repairs.json"))       # the next kind checks afresh

    def test_mixed_reasons_repair_first_then_the_pass_runs_on_the_repaired_head(self):
        self.write_grant()
        self.github_full(extra=[self.info("workeracct")])
        self.queue_review()
        new = self.origin_head()
        self.assertNotEqual(new, self.pr_head)
        self.assertEqual(self.git("-C", self.origin, "rev-parse", new + "^{tree}"),
                         self.git("-C", self.origin, "rev-parse", self.pr_head + "^{tree}"))
        self.assertIn("Signed-off-by: T <t@x>", self.git("-C", self.origin, "log", "-1", "--format=%B", new))
        self.assertTrue(self.ran())
        md = self.outcome("done", TID2)
        self.assertIn("- status: done", md)
        self.assertIn(f"- sign-off check: passed at {new[:12]}", md)         # the end-of-run check
        with open(os.path.join(self.state, "signoff-repairs.json")) as fh:
            self.assertEqual(json.load(fh)["wallet#7"][self.pr_head]["to"], new)
        ev = []
        for n in sorted(os.listdir(os.path.join(self.data, "tasks", "events"))):
            with open(os.path.join(self.data, "tasks", "events", n)) as fh:
                ev.append(json.load(fh)["text"])
        self.assertTrue(any(t.startswith(f"SIGNOFF REPAIRED: wallet PR #7 {self.pr_head[:12]} → {new[:12]}")
                            for t in ev))

    def test_end_of_run_check_fails_a_run_that_leaves_bad_commits(self):
        self.write_grant()
        self.github_full(extra=[self.info("someone-else")])
        # The fake worker commits as W <w@x> with no -s and no signature, and pushes; W is the worker here,
        # so the fixture's own commit (T) is another author's: reported, and the start check passes.
        self.env["SW_WORKER_IDENT"] = "W <w@x>"
        self.mode("commit", "push")
        self.queue({"id": TID, "approved_msg": self.approve(), "repo": "wallet", "pr": 7})
        self.dispatch()
        md = self.outcome("done", TID)
        self.assertIn("- status: failed", md)
        self.assertIn("## Sign-off check failed", md)
        self.assertIn("not the worker's account", md)



class UpkeepRepair(Poll):
    """The poll's sign-off upkeep: inspect and fix are stubbed here (the git side is covered above)."""
    def setUp(self):
        super().setUp()
        os.environ["SW_SIGNOFF_CHECK"] = "1"
        self.addCleanup(os.environ.__setitem__, "SW_SIGNOFF_CHECK", "0")
        d = self.d
        self.fixes, self.inspected = [], []
        res = {"own_ok": [], "own_bad": [("c" * 40, "no Signed-off-by: for the worker")], "skipped": [], "foreign": []}
        d.repo_path = lambda repo, w: self.repo

        def inspect(path, token, up, pr):
            self.inspected.append(pr)
            return {"res": res, "head": HEAD, "pr": pr}
        d.signoff_inspect = inspect

        def fix(repo, ctx, me, where):
            self.fixes.append(where)
            return "e" * 40
        d.signoff_fix = fix

    def test_dco_only_is_repaired_with_no_pass(self):
        self.grant()
        self.answers["pr checks 7"] = (1, [{"name": "DCO", "bucket": "fail"}, {"name": "unit", "bucket": "pass"}])
        self.poll(self.pr(isDraft=False))
        self.assertEqual(self.fixes, ["upkeep, DCO-only: no model pass"])
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.left(), 2)                                     # one upkeep action
        self.poll(self.pr(isDraft=False, headRefOid="e" * 40))              # the repaired head: not again
        self.assertEqual(self.inspected, [7])

    def test_other_ci_failure_is_not_dco_only_but_still_repaired_first(self):
        self.grant()
        self.answers["pr checks 7"] = (1, [{"name": "DCO", "bucket": "fail"}, {"name": "lint", "bucket": "fail"}])
        self.poll(self.pr(isDraft=False))
        self.assertEqual(len(self.fixes), 1)
        self.assertIn("not DCO-only (CI check(s) other than DCO/signature fail: lint)", self.fixes[0])
        self.assertEqual(self.queued(), [])                                  # no model pass for the sign-off

    def test_off_switch_and_no_grant(self):
        os.environ["SW_SIGNOFF_CHECK"] = "0"
        self.grant()
        self.poll(self.pr(isDraft=False))
        self.assertEqual((self.inspected, self.fixes), ([], []))


@unittest.skipUnless(HAVE_KEYGEN, "needs ssh-keygen")
class OncePerSha(Poll):
    """signoff_fix() on a real repo and origin: one repair per head sha, a refusal reported once."""
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="signoff-once-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        key, signers = make_key(self.tmp)
        for k, v in (("SW_SIGNING_KEY", key), ("SW_ALLOWED_SIGNERS", signers)):
            os.environ[k] = v
            self.addCleanup(os.environ.pop, k, None)
        self.r = Repo(self.tmp, key, signers)
        self.r.commit("a.txt", "a\n", "base")
        self.r.git("switch", "-q", "-c", "worker/x")
        self.head = self.r.commit("b.txt", "b\n", "no trailer", s=False, who=WORKER)
        self.origin = os.path.join(self.tmp, "origin.git")
        self.r.git("init", "-q", "--bare", self.origin)
        self.r.git("push", "-q", self.origin, "main", "worker/x")
        self.r.git("update-ref", "refs/remotes/origin/main", "main")
        self.d.SIGNOFF_STATE = os.path.join(self.state, "signoff-repairs.json")
        self.d.worktrees_root = lambda work_dir=None: os.path.join(self.tmp, "wts")

    def ctx(self, author="workeracct", branch="worker/x"):
        res = signoff.check(self.r.out, "main", self.head, "worker@example.org")
        return {"path": self.r.path, "token": None, "up": "o/wallet", "pr": 7, "base": "main",
                "base_ref": "refs/remotes/origin/main", "branch": branch, "head": self.head, "push_url": self.origin,
                "author": author, "res": res, "require": True}

    def test_one_repair_per_head(self):
        new = self.d.signoff_fix("wallet", self.ctx(), "workeracct", "test")
        self.assertEqual(self.r.git("--git-dir", self.origin, "rev-parse", "worker/x").stdout.strip(), new)
        self.assertEqual(self.d.signoff_fix("wallet", self.ctx(), "workeracct", "test"), new)   # recorded: no second
        self.assertEqual(len(self.events("upkeep")), 1)
        self.assertIn("SIGNOFF REPAIRED", self.events("upkeep")[0]["text"])

    def test_not_ours_refused_once(self):
        for ctx, why in ((self.ctx(author="alice"), "not the worker's account"),
                         (self.ctx(branch="feature/x"), "not a worker/ branch")):
            with self.subTest(why=why):
                if os.path.exists(self.d.SIGNOFF_STATE):
                    os.remove(self.d.SIGNOFF_STATE)
                n = len(self.events("upkeep"))
                with self.assertRaisesRegex(self.d.SignoffRefused, why):
                    self.d.signoff_fix("wallet", ctx, "workeracct", "test")
                with self.assertRaises(self.d.SignoffRefused) as again:
                    self.d.signoff_fix("wallet", ctx, "workeracct", "test")
                self.assertTrue(again.exception.repeat)
                self.assertEqual(len(self.events("upkeep")), n + 1)            # reported once
                self.assertIn("SIGNOFF REFUSED", self.events("upkeep")[-1]["text"])
        self.assertEqual(self.r.git("--git-dir", self.origin, "rev-parse", "worker/x").stdout.strip(), self.head)


if __name__ == "__main__":
    unittest.main()
