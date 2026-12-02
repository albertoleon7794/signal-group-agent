"""Deletion guardrail (session/hooks/protect-unpushed.py), guard fixes of 2026-11-29 (the agent's report,
section 4):
  - item 10: a package manager's output (node_modules, .yarn, lockfiles) that npm/pnpm/yarn/bun created in
    the task's own worktree during the task counts as the task's own (ledger records marked as a tree);
    nothing outside the worktree, nothing that existed before, and nothing without the ledger;
  - item 11: brace groups `{ ...; } > file` are read (the `{` is the group keyword, not an expansion);
    a real brace expansion ({a,b}, {1..3}) stays unknown;
  - item 13: a refused chained command names the blocked part and says nothing ran;
  - item 16: inline python that only reads (open("worker.log")) passes; a write mode is still a write."""
import json, os, subprocess, sys

from test_session_fixture import GuardCase, HOOK, sh

FAKE_NPM = """#!/bin/sh
# A stand-in for npm/pnpm/yarn/bun install: a dependency tree and a lockfile in the project dir.
d=.
while [ $# -gt 0 ]; do case "$1" in --prefix|--cwd|-C|--dir) d=$2; shift;; esac; shift; done
mkdir -p "$d/node_modules/left-pad/lib"
echo '{}' > "$d/node_modules/left-pad/package.json"
echo 'module.exports = 1' > "$d/node_modules/left-pad/lib/index.js"
echo '{}' > "$d/package-lock.json"
"""


class PackageManagerOutput(GuardCase):
    def setUp(self):
        super().setUp()
        self.wt = os.path.join(self.work_dir, ".wk-worktrees", "r", "T1")
        sh("git", "-C", self.repo, "worktree", "add", "-q", "-b", "worker/T1-x", self.wt)
        self.ledger = os.path.join(self.state, "runs", "T1.created.jsonl")
        os.makedirs(os.path.dirname(self.ledger))
        self.env.update(SAS_CREATED_LEDGER=self.ledger, SAS_TASK_WORKTREE=self.wt, SAS_TASK_BRANCH="worker/T1-x")
        self.bin = os.path.join(self.base, "bin")
        os.makedirs(self.bin)
        for name in ("npm", "pnpm", "yarn", "bun"):
            p = os.path.join(self.bin, name)
            with open(p, "w") as fh:
                fh.write(FAKE_NPM)
            os.chmod(p, 0o755)
        self.n = 0

    def call(self, cmd, phase, tid, cwd):
        data = {"session_id": "t", "hook_event_name": phase, "tool_name": "Bash", "tool_input": {"command": cmd},
                "cwd": cwd, "tool_use_id": tid}
        r = subprocess.run([sys.executable, "-I", "-B", HOOK], input=json.dumps(data), capture_output=True,
                           text=True, env=self.env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout.strip() else "allow"

    def run_bash(self, cmd, cwd=None):
        """PreToolUse, the command itself (with the fake package managers on PATH), PostToolUse."""
        cwd = cwd or self.wt
        self.n += 1
        tid = f"toolu_{self.n}"
        self.assertEqual(self.call(cmd, "PreToolUse", tid, cwd), "allow")
        subprocess.run(["bash", "-c", cmd], cwd=cwd, check=True,
                       env=dict(os.environ, PATH=self.bin + ":" + os.environ["PATH"]))
        self.call(cmd, "PostToolUse", tid, cwd)

    def test_node_modules_npm_created_in_the_task_is_its_own(self):
        self.run_bash("npm install")
        nm = os.path.join(self.wt, "node_modules")
        self.assertTrue(os.path.isdir(nm))
        self.assertAllowed("rm -rf node_modules", cwd=self.wt)
        self.assertAllowed(f"rm -rf {nm}/left-pad/lib", cwd=self.wt)                     # inside the tree too
        self.assertAllowed("rm package-lock.json", cwd=self.wt)
        self.assertAllowed(f"rm -rf {nm} {self.wt}/package-lock.json", cwd=self.wt)
        with open(self.ledger) as fh:
            recs = [json.loads(l) for l in fh if l.strip()]
        self.assertTrue(any(r.get("confirmed") and r.get("tree") and r["path"] == nm for r in recs), recs)

    def test_each_package_manager_and_its_directory_flag(self):
        for cmd, sub in (("pnpm -C web install", "web"), ("yarn --cwd=app install", "app"),
                         ("bun install --cwd pkg", "pkg"), ("npm --prefix tools ci", "tools")):
            with self.subTest(cmd=cmd):
                os.makedirs(os.path.join(self.wt, sub))
                self.run_bash(cmd)
                self.assertAllowed(f"rm -rf {sub}/node_modules", cwd=self.wt)
        self.run_bash("mkdir lib2 && cd lib2 && npm i")
        self.assertAllowed("rm -rf lib2", cwd=self.wt)                                  # mkdir'd + npm's output

    def test_a_tree_that_existed_before_is_not_own(self):
        self.write(self.wt, "node_modules/hand-made/index.js", "owner's patch\n")
        self.run_bash("npm install")                                                     # adds to it
        self.assertDenied("rm -rf node_modules", cwd=self.wt)
        self.assertDenied("rm node_modules/hand-made/index.js", cwd=self.wt)

    def test_never_outside_the_task_worktree(self):
        self.run_bash("npm install", cwd=self.repo)                                      # the owner's checkout
        self.assertDenied("rm -rf node_modules", cwd=self.repo)
        self.env["SAS_TASK_WORKTREE"] = ""
        self.run_bash("npm install --prefix sub2 || true; mkdir -p sub2 && npm --prefix sub2 install")
        self.assertDenied("rm -rf sub2/node_modules", cwd=self.wt)

    def test_a_tree_replaced_after_the_task_made_it_is_not_own(self):
        self.run_bash("npm install")
        nm = os.path.join(self.wt, "node_modules")
        os.rename(nm, os.path.join(self.base, "nm.old"))                                 # keep the inode alive
        self.write(self.wt, "node_modules/other/x.js", "someone else's\n")
        self.assertDenied("rm -rf node_modules", cwd=self.wt)

    def test_without_a_ledger_nothing_changes(self):
        self.run_bash("npm install")
        self.env.pop("SAS_CREATED_LEDGER")
        self.assertDenied("rm -rf node_modules", cwd=self.wt)


class BraceGroups(GuardCase):
    def test_brace_group_redirect_to_an_allowed_target(self):
        out = os.path.join(self.repo, "build", "report.txt")                            # ignored: not unpushed
        for cmd in (f"{{ echo a, b; echo c; }} > {out}", f"{{ printf '%s,%s\\n' x y; date; }} >> {out}",
                    f"{{ git status --short; git log -1 --oneline; }} > {out} 2>&1",
                    f"( echo a, b; echo c ) > {out}"):
            with self.subTest(cmd=cmd):
                self.assertAllowed(cmd)

    def test_brace_group_inner_commands_and_target_are_still_checked(self):
        mine = self.write(self.repo, "notes.md", "unpushed\n")
        self.assertDenied(f"{{ echo a, b; echo c; }} > {mine}")                         # truncates unpushed work
        self.assertDenied(f"{{ echo x, y; rm {mine}; }} > /dev/null")
        self.assertDenied(f"( echo x; rm {mine} )")

    def test_brace_expansion_stays_unknown(self):
        self.write(self.repo, "src1.txt", "unpushed\n")
        for cmd in ("rm -f src{1,2}.txt", "rm -f src{1..2}.txt", "rm -rf {build,src1.txt}"):
            with self.subTest(cmd=cmd):
                self.assertDenied(cmd, contains="brace expansion")


class ChainedRefusal(GuardCase):
    def test_the_message_names_the_blocked_part(self):
        mine = self.write(self.repo, "notes.md", "unpushed\n")
        why = self.assertDenied(f"git status && rm {mine} && echo done")
        self.assertIn(f"`rm {mine}`", why)
        self.assertIn("Nothing in the command ran", why)
        why = self.assertDenied("ls; rm $X; echo done")                                 # unknown: fails closed
        self.assertIn("`rm <...>`", why)
        why = self.assertDenied(f"rm {mine}")                                            # one part: no note
        self.assertNotIn("chained command", why)


class InlinePythonReads(GuardCase):
    def test_reading_a_file_whose_name_starts_with_w(self):
        log = self.write(self.repo, "worker.log", "{}\n")
        for code in (f'print(open("{log}").read())', f"import json; json.load(open('{log}'))",
                     f'open("{log}", "r").read()', f'open("{log}", encoding="utf-8").read()',
                     'from pathlib import Path; Path("w.txt").exists()'):
            with self.subTest(code=code):
                self.assertAllowed(f"python3 -c '{code}'")

    def test_write_modes_are_still_writes(self):
        for code in ('open("x", "w")', 'open(p, "wb")', 'open("x", mode="a")', 'open(file="x", mode="r+")',
                     'open(os.path.join(d, "f.txt"), "w")', 'Path("x").open("w")', 'io.open("x", "x")',
                     'os.open("x", os.O_WRONLY)'):
            with self.subTest(code=code):
                self.assertDenied(f"python3 -c '{code}'", contains="file or process operations")
