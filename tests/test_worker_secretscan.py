"""The pre-push secret scan (A-16): the publishing hook refuses a git push while a commit it would
publish (on the pushed ref, on no remote) adds what looks like a secret; the message names file, line
and kind but never the secret (first 4 characters only); already-pushed commits are not scanned again;
an optional gitleaks on PATH adds its findings, and a gitleaks that crashes never blocks.
Every fake secret here is assembled at run time, so this file holds no secret-shaped literal."""
import json, os, subprocess, sys, unittest

from common import REPO
from test_worker_settings import HOOK, hook
from worker_common import WorkerHome

sys.path.insert(0, os.path.join(REPO, "worker", "hooks"))
import secretscan  # noqa: E402

A36 = "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv1Wx2"            # 36 mixed characters
SECRETS = {   # kind: (line added to a file, the secret itself)
    "GitHub token": ("token: " + "gh" + "p_" + A36, "gh" + "p_" + A36),
    "GitHub token (fine-grained)": ("x = '" + "github" + "_pat_" + "11ABCDEFG0" + A36 + "'", "github" + "_pat_11ABCDEFG0" + A36),
    "AWS access key id": ("aws=" + "AK" + "IA" + "IOSFODNN7EXAMPLQ", "AK" + "IAIOSFODNN7EXAMPLQ"),
    "Slack token": ("SLACK=" + "xo" + "xb-" + "123456789012-abcdefABCDEF", "xo" + "xb-123456789012-abcdefABCDEF"),
    "Google API key": ("key: " + "AI" + "za" + "Sy" + A36[:33], "AI" + "zaSy" + A36[:33]),
    "private key block": ("-----BEGIN " + "RSA PRIVATE" + " KEY-----", "-----BEGIN RSA PRIVATE KEY-----"),
    "Anthropic API key": ("ANTHROPIC=" + "sk-" + "ant-" + "api03-" + A36, "sk-" + "ant-api03-" + A36),
    "OpenAI API key": ("OPENAI=" + "sk-" + "proj-" + A36, "sk-" + "proj-" + A36),
    "high-entropy value": ("db_password = \"" + "q8Zr2LmX9vT4kP7wN1yB6cJ3" + "\"", "q8Zr2LmX9vT4kP7wN1yB6cJ3"),
}

FAKE_GITLEAKS = """#!/bin/sh
# A stand-in for gitleaks: records its arguments, then acts on $FAKE_GITLEAKS_MODE.
printf '%s\\n' "$@" > "@DIR@/gitleaks-args"
report=""
while [ $# -gt 0 ]; do [ "$1" = "--report-path" ] && report="$2"; shift; done
case "$(cat @DIR@/gitleaks-mode 2>/dev/null)" in
  hit) printf '[{"RuleID":"generic-api-key","File":"conf.txt","StartLine":3,"Commit":"abc","Secret":"REDACTED"}]' > "$report"; exit 99;;
  crash) echo "fatal: something broke" >&2; exit 1;;
  *) printf '[]' > "$report"; exit 0;;
esac
"""


class Patterns(unittest.TestCase):
    def test_each_pattern_is_found_and_masked(self):
        for kind, (line, secret) in SECRETS.items():
            with self.subTest(kind=kind):
                found = secretscan.scan_line(line)
                self.assertTrue(found, line)
                self.assertTrue(any(k.startswith(kind.split(" (")[0]) for k, _ in found), found)
                for _k, masked in found:
                    self.assertEqual(masked, secret[:4] + "…")
                    self.assertNotIn(secret, masked)

    def test_ordinary_lines_pass(self):
        for line in ("token = os.environ['GITHUB_TOKEN']", "password = get_password(user_name)",
                     "lease_token = 0123456789abcdef0123456789abcdef01234567", "api_key = 'your_api_key_here_xxxx'",
                     "sk-learn is a library", "def check_secret_scan(self):", "import secrets",
                     "API_KEY = ${{ secrets.API_KEY }}", "risk-assessment-and-review-notes"):
            with self.subTest(line=line):
                self.assertEqual(secretscan.scan_line(line), [])

    def test_secret_files(self):
        for f in (".env", "conf/.env.production", "certs/server.pem", "id_rsa", "home/.netrc", "a/b.p12"):
            self.assertTrue(secretscan.secret_file(f), f)
        for f in (".env.example", ".env.sample", "id_rsa.pub", "env.ts", "README.md", "keys.md"):
            self.assertIsNone(secretscan.secret_file(f), f)


class SecretGuard(WorkerHome):
    def setUp(self):
        super().setUp()
        self.origin = os.path.join(os.path.dirname(self.work_dir), "origin.git")
        self.git("init", "-q", "--bare", "-b", "main", self.origin)
        self.git("-C", self.repo, "remote", "add", "origin", self.origin)
        self.git("-C", self.repo, "push", "-q", "origin", "main")
        self.wt = os.path.join(self.work_dir, ".wk-worktrees", "wallet", "T1")
        self.git("-C", self.repo, "worktree", "add", "-q", "-b", "worker/T1-x", self.wt)
        self.gh = os.path.join(self.bindir, "gh")
        self.gh_responses(("pr list --head worker/T1-x --state open", "0", 0))
        self.log = os.path.join(os.path.dirname(self.work_dir), "hook.log")

    def h(self, cmd="git push"):
        """Like test_worker_settings.hook, with the audit log (SW_HOOK_LOG) on."""
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SW_TASK_", "SW_HOOK_LOG"))}
        env.update(SW_ALLOW_PUSH="1", SW_WORK_DIR=os.environ.get("SAS_WORK_DIR", ""), SW_TASK_BRANCH="worker/T1-x",
                   SW_TASK_REMOTE="origin", SW_GH=self.gh, SW_TASK_REPO="acme/wallet", SW_HOOK_LOG=self.log,
                   SW_REQUIRE_SIGNED="0")                    # unsigned fixture commits (test_worker_signing)
        r = subprocess.run([sys.executable, "-B", HOOK], input=json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": self.wt}), env=env, capture_output=True,
            text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"] if r.stdout.strip() else None

    def commit(self, text, name="conf.txt", msg="Change"):
        p = os.path.join(self.wt, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a") as fh:
            fh.write(text + "\n")
        self.git("-C", self.wt, "add", name)
        self.git("-C", self.wt, "commit", "-q", "-s", "-m", msg)

    def test_each_kind_blocks_the_push_without_echoing_it(self):
        for i, (kind, (line, secret)) in enumerate(SECRETS.items()):
            with self.subTest(kind=kind):
                self.git("-C", self.wt, "reset", "-q", "--hard", "origin/main")
                self.commit("one\ntwo\n" + line, name=f"f{i}.txt")
                why = self.h() or ""
                self.assertIn("add what looks like a secret", why)
                self.assertIn(f"f{i}.txt:3", why)                     # file and line
                self.assertIn(secret[:4] + "…", why)
                self.assertNotIn(secret, why)
                self.assertNotIn(secret[:8], why)
                self.assertIn("git commit --amend", why)
                with open(self.log) as fh:
                    self.assertNotIn(secret, fh.read())               # nor in the audit log

    def test_a_clean_push_passes(self):
        self.commit("nothing secret here\ntoken = os.environ['TOKEN']")
        self.assertIsNone(self.h())
        self.assertIsNone(self.h("git push origin worker/T1-x"))

    def test_added_secret_files_block(self):
        for name in (".env", "certs/dev.pem", "id_rsa"):
            with self.subTest(name=name):
                self.git("-C", self.wt, "reset", "-q", "--hard", "origin/main")
                self.commit("PLAIN=1", name=name)
                why = self.h() or ""
                self.assertIn(name, why)
                self.assertIn("added", why)

    def test_only_unpushed_commits_are_scanned(self):
        self.commit(SECRETS["GitHub token"][0], msg="Old, already on the remote")
        self.git("-C", self.wt, "push", "-q", "origin", "worker/T1-x")
        self.commit("harmless", name="other.txt", msg="New")
        self.assertIsNone(self.h())

    def test_removing_it_from_the_unpushed_commit_unblocks(self):
        self.commit(SECRETS["Slack token"][0])
        self.assertIsNotNone(self.h())
        with open(os.path.join(self.wt, "conf.txt"), "w") as fh:
            fh.write("SLACK=${SLACK_TOKEN}\n")
        self.git("-C", self.wt, "commit", "-q", "-a", "--amend", "--no-edit", "-s")
        self.assertIsNone(self.h())

    # -- optional gitleaks
    def fake_gitleaks(self, mode):
        d = os.path.join(os.path.dirname(self.work_dir), "gl")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "gitleaks"), "w") as fh:
            fh.write(FAKE_GITLEAKS.replace("@DIR@", d))
        os.chmod(os.path.join(d, "gitleaks"), 0o755)
        with open(os.path.join(d, "gitleaks-mode"), "w") as fh:
            fh.write(mode)
        old = os.environ["PATH"]
        os.environ["PATH"] = d + os.pathsep + old
        self.addCleanup(os.environ.__setitem__, "PATH", old)
        return d

    def test_a_gitleaks_hit_blocks_even_when_the_stdlib_scan_is_clean(self):
        d = self.fake_gitleaks("hit")
        self.commit("harmless")
        why = self.h() or ""
        self.assertIn("gitleaks generic-api-key", why)
        self.assertIn("conf.txt:3", why)
        with open(os.path.join(d, "gitleaks-args")) as fh:
            args = fh.read().split("\n")
        self.assertEqual(args[0], "git")
        self.assertIn("--redact", args)
        self.assertIn("HEAD --not --remotes", args)                 # exactly the outgoing range

    def test_a_crashing_gitleaks_never_blocks_and_is_logged(self):
        self.fake_gitleaks("crash")
        self.commit("harmless")
        self.assertIsNone(self.h())
        with open(self.log) as fh:
            entries = [json.loads(x) for x in fh if x.strip()]
        self.assertTrue(any(e.get("event") == "gitleaks-error" and "exited 1" in e.get("error", "") for e in entries))

    def test_a_crashing_gitleaks_does_not_hide_a_stdlib_hit(self):
        self.fake_gitleaks("crash")
        self.commit(SECRETS["AWS access key id"][0])
        self.assertIn("AWS access key id", self.h() or "")

    def test_a_clean_gitleaks_passes(self):
        self.fake_gitleaks("clean")
        self.commit("harmless")
        self.assertIsNone(self.h())


class KeepRefs(WorkerHome):
    def test_the_worker_never_pushes_keep_refs(self):
        wt = os.path.join(self.work_dir, ".wk-worktrees", "wallet", "T1")
        self.git("-C", self.repo, "worktree", "add", "-q", "-b", "worker/T1-x", wt)
        for cmd in ("git push origin HEAD:keep/worker/T1-x-abc", "git push origin HEAD:refs/heads/keep/worker/T1-x-abc",
                    "git push origin worker/T1-x:keep/x"):
            with self.subTest(cmd=cmd):
                why = hook(cmd, cwd=wt, allow_push=True, branch="worker/T1-x", remote="origin") or ""
                self.assertIn("keep/ refs are pushed only by the dispatcher", why)


if __name__ == "__main__":
    unittest.main()
