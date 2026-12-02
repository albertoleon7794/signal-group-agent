"""Deletion guardrail and temp files: $TMPDIR and the task's scratch folder are free to write and
delete in (resolved, no symlink escape); $TMPDIR / ${TMPDIR} and variables the command itself sets
are expanded only when that is certain; unpushed content elsewhere stays protected."""
import os, unittest

from test_session_fixture import GuardCase


class TempFiles(GuardCase):
    def setUp(self):
        super().setUp()
        self.tmp = os.path.join(self.base, "vartmp", "T1")
        os.makedirs(self.tmp)
        self.write(self.tmp, "old.md", "x\n")
        self.env["TMPDIR"] = self.tmp
        self.env.pop("SAS_TMPDIR", None)
        self.env.pop("SAS_SCRATCH_ROOTS", None)
        self.untracked = self.write(self.repo, "notes.txt", "unpushed\n")

    def test_tmpdir_writes_and_deletes_are_allowed(self):
        for cmd in ('cat > "$TMPDIR/body.md" <<EOF\nPR body\nEOF', 'rm "$TMPDIR/old.md"', "rm ${TMPDIR}/old.md",
                    "echo hi > $TMPDIR/x", 'f=$TMPDIR/body.md; cat > "$f" <<EOF\nx\nEOF', 'rm -f "$TMPDIR"/*.md',
                    'B=$(mktemp); echo hi > "$B"; rm -f "$B"', 'D=$(mktemp -d); rm -rf "$D"',
                    "cd $TMPDIR && rm old.md", f"rm -rf {self.tmp}", 'cp "$TMPDIR/old.md" "$TMPDIR/new.md"'):
            with self.subTest(cmd=cmd):
                self.assertAllowed(cmd)

    def test_write_tool_in_a_scratch_root_inside_a_protected_root(self):
        scratch = os.path.join(self.data, "tmp")
        old = self.write(scratch, "old.md", "".join(f"line {i}\n" for i in range(40)))
        self.assertDenied(f"rm {old}")                                      # protected by default
        self.assertEqual(self.hook("Write", {"file_path": old, "content": "y"})[0], "deny")
        self.env["SAS_SCRATCH_ROOTS"] = scratch
        self.assertAllowed(f"rm {old}")
        self.assertEqual(self.hook("Write", {"file_path": old, "content": "y"})[0], "allow")
        self.env["SAS_SCRATCH_ROOTS"] = ""
        self.env["SAS_TMPDIR"] = scratch                                    # the session's own $TMPDIR
        self.assertAllowed('rm "$TMPDIR/old.md"')

    def test_unpushed_content_elsewhere_stays_protected(self):
        for cmd in (f"rm {self.untracked}", f'f={self.untracked}; rm "$f"',
                    'rm "$TMPDIR/../../work_dir/r/notes.txt"', f"TMPDIR={self.repo}; rm -rf $TMPDIR/notes.txt",
                    f"export TMPDIR={self.repo}; rm $TMPDIR/notes.txt",
                    f"true && f={self.tmp}/x; rm -rf \"$f\"/../../../work_dir",          # conditional assignment
                    f'f={self.tmp}/x rm -rf "$f"', f'rm -rf "$f"; f={self.tmp}/x',  # prefix; use before set
                    f"if true; then f={self.tmp}; fi; rm -rf $f", f"(f={self.tmp}); rm -rf $f",
                    f"f={self.tmp}; bash -c 'rm -rf $f'", f"f={self.tmp}; read f; rm -rf $f",
                    f"HOME={self.repo}; rm -rf ~/notes.txt", f"HOME={self.work_dir}; rm -rf $HOME/r"):
            with self.subTest(cmd=cmd):
                self.assertDenied(cmd)
        self.assertTrue(os.path.exists(self.untracked))

    def test_symlink_out_of_a_free_root_is_not_free(self):
        os.symlink(self.untracked, os.path.join(self.tmp, "link.txt"))
        self.env["SAS_SCRATCH_ROOTS"] = self.tmp
        os.symlink(self.repo, os.path.join(self.tmp, "repo"))
        self.assertDenied("rm -rf $TMPDIR/repo/notes.txt")                  # through a symlinked dir

    def test_unusable_free_roots_are_ignored(self):
        for bad in (self.work_dir, self.base, "/", os.path.join(self.base, "missing"), "relative/dir"):
            with self.subTest(root=bad):
                self.env["SAS_TMPDIR"] = bad
                self.assertDenied(f"rm {self.untracked}")
                self.assertDenied('rm "$TMPDIR/r/notes.txt"')

    def test_unknown_tmpdir_stays_unknown(self):
        self.env.pop("TMPDIR")
        self.assertDenied('rm "$TMPDIR/old.md"')
        self.assertDenied('B=$(mktemp); rm -rf "$B"')
        self.assertAllowed(f'B=$(mktemp -p {self.tmp}); rm -f "$B"')


if __name__ == "__main__":
    unittest.main()
