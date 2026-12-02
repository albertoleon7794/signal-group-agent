"""Deletion guardrail, own-created files (SAS_CREATED_LEDGER): the worker may delete or overwrite
again a file it created in the same task (recorded before the tool runs, confirmed by device and
inode after it ran, PostToolUse), and nothing else. Without the ledger nothing changes."""
import json, os, subprocess, sys, unittest

from test_session_fixture import GuardCase, HOOK


class OwnCreated(GuardCase):
    def setUp(self):
        super().setUp()
        self.ledger = os.path.join(self.state, "runs", "T1.created.jsonl")
        os.makedirs(os.path.dirname(self.ledger))
        self.env["SAS_CREATED_LEDGER"] = self.ledger
        self.n = 0

    def call(self, tool, tool_input, phase="PreToolUse", tool_use_id=None):
        data = {"session_id": "t", "hook_event_name": phase, "tool_name": tool, "tool_input": tool_input,
                "cwd": self.repo, "tool_use_id": tool_use_id}
        r = subprocess.run([sys.executable, "-I", "-B", HOOK], input=json.dumps(data), capture_output=True,
                           text=True, env=self.env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        if phase == "PostToolUse":
            self.assertEqual(r.stdout.strip(), "")            # PostToolUse never decides anything
            return None
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout.strip() else "allow"

    def create_with_write(self, path, text="draft\n"):
        """What Claude Code does: PreToolUse, the Write itself, PostToolUse (same tool_use_id)."""
        self.n += 1
        tid = f"toolu_{self.n}"
        ti = {"file_path": path, "content": text}
        self.assertEqual(self.call("Write", ti, tool_use_id=tid), "allow")
        with open(path, "w") as fh:
            fh.write(text)
        self.call("Write", ti, "PostToolUse", tool_use_id=tid)

    def run_bash(self, cmd, cwd=None):
        self.n += 1
        tid = f"toolu_{self.n}"
        self.assertEqual(self.call("Bash", {"command": cmd}, tool_use_id=tid), "allow")
        subprocess.run(["bash", "-c", cmd], cwd=cwd or self.repo, check=True)
        self.call("Bash", {"command": cmd}, "PostToolUse", tool_use_id=tid)

    def records(self):
        if not os.path.exists(self.ledger):
            return []
        with open(self.ledger) as fh:
            return [json.loads(l) for l in fh if l.strip()]

    def test_own_written_file_may_be_deleted(self):
        p = os.path.join(self.repo, "pr-body.md")
        self.assertDenied(f"rm {self.write(self.repo, 'other.md', 'x')}")
        self.create_with_write(p)
        self.assertTrue(any(r.get("confirmed") and r["path"] == p for r in self.records()))
        self.assertAllowed(f"rm {p}")
        self.assertAllowed(f"rm -f {p} && true")

    def test_own_file_in_the_bot_folder_outside_any_repo(self):
        bot = os.path.join(self.data, "notes")
        os.makedirs(bot)
        p = os.path.join(bot, "T1-pr-body.md")
        self.create_with_write(p)
        self.assertAllowed(f"rm {p}")
        self.assertEqual(self.call("Write", {"file_path": p, "content": ""}), "allow")   # overwrite own file

    def test_redirect_and_touch_and_mkdir_are_tracked(self):
        f = os.path.join(self.repo, "out.log")
        self.run_bash(f"echo hi > {f}")
        self.assertAllowed(f"rm {f}")
        t = os.path.join(self.repo, "t.txt")
        self.run_bash(f"touch {t}")
        self.assertAllowed(f"rm {t}")
        d = os.path.join(self.repo, "drafts")
        self.run_bash(f"mkdir {d} && echo x > {d}/a.md")
        self.assertAllowed(f"rm -rf {d}")

    def test_files_it_did_not_create_stay_protected(self):
        pre = self.write(self.repo, "notes.txt", "unpushed\n")                 # existed before: never "created"
        self.run_bash(f"echo more >> {pre}")
        self.assertDenied(f"rm {pre}")
        self.assertFalse(any(r.get("confirmed") and r["path"] == pre for r in self.records()))
        tracked = os.path.join(self.repo, "a.txt")
        with open(tracked, "a") as fh:
            fh.write("change\n")
        self.assertDenied(f"rm {tracked}")

    def test_own_dir_with_a_foreign_file_inside_is_protected(self):
        d = os.path.join(self.repo, "drafts")
        self.run_bash(f"mkdir {d}")
        self.write(d, "owners.md", "his\n")                                   # not created through the worker
        self.assertDenied(f"rm -rf {d}")

    def test_same_path_new_inode_is_not_own(self):
        p = os.path.join(self.repo, "body.md")
        self.create_with_write(p)
        # Keep the old inode alive outside the repo: on ext4 (a TMPDIR under /var/tmp) an unlinked
        # inode number is reused at once, which would make the new file look like the recorded one.
        os.rename(p, os.path.join(self.base, "body.md.old"))
        self.write(self.repo, "body.md", "someone else's\n")                    # a new file at the same path
        self.assertDenied(f"rm {p}")

    def test_pending_without_confirmation_does_not_count(self):
        p = os.path.join(self.repo, "never.md")
        self.assertEqual(self.call("Write", {"file_path": p, "content": "x"}, tool_use_id="toolu_x"), "allow")
        self.write(self.repo, "never.md", "made by someone else, no PostToolUse\n")
        self.assertDenied(f"rm {p}")

    def test_post_for_another_call_does_not_confirm(self):
        p = os.path.join(self.repo, "b.md")
        self.call("Write", {"file_path": p, "content": "x"}, tool_use_id="toolu_a")
        self.write(self.repo, "b.md", "x")
        self.call("Write", {"file_path": p, "content": "x"}, "PostToolUse", tool_use_id="toolu_other")
        self.assertDenied(f"rm {p}")

    def test_without_a_ledger_nothing_changes(self):
        p = os.path.join(self.repo, "pr-body.md")
        self.create_with_write(p)
        self.env.pop("SAS_CREATED_LEDGER")
        self.assertDenied(f"rm {p}")

    def test_forged_ledger_lines_need_the_real_inode(self):
        p = self.write(self.repo, "victim.md", "his\n")
        with open(self.ledger, "a") as fh:
            fh.write(json.dumps({"confirmed": True, "path": p, "dev": 1, "ino": 1}) + "\n")
        self.assertDenied(f"rm {p}")


if __name__ == "__main__":
    unittest.main()
