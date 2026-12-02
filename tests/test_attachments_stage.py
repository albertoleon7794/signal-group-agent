"""Attachment staging (attstage.py, called by scope-filter.py) and the read-only lister
(attachments.py). Runs in a throwaway HOME: the store is <tmp>/home/.local/share/signal-cli/attachments."""
import json, os, stat, subprocess, sys, unittest

from common import (AGENT, OWNER, STRANGER, GROUP, OTHER_GROUP, AgentHome, config, direct_msg,
                    env_line, group_msg)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
PDF = b"%PDF-1.4\n%fake\n"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 40


def with_atts(env, *atts):
    env["dataMessage"]["attachments"] = [dict({"size": 10}, **a) for a in atts]
    return env


class StoreHome(AgentHome):
    def setUp(self):
        super().setUp()
        self.store = os.path.join(self.home, ".local", "share", "signal-cli", "attachments")
        os.makedirs(self.store)
        self.staged_dir = self.path("attachments")
        self.put("img1.png", PNG)
        self.put("doc1.pdf", PDF)
        self.put("photo1", JPEG)
        self.put("notes1.txt", b"plain notes\n")
        self.put("private1.png", PNG)
        with open(os.path.join(self.home, "secret"), "wb") as fh:
            fh.write(b"not an attachment")

    def put(self, name, data):
        with open(os.path.join(self.store, name), "wb") as fh:
            fh.write(data)

    def run_filter(self, data):
        r = subprocess.run([sys.executable, self.path("scope-filter.py")], input=data, env=self.env,
                           capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def staged(self):
        """{staged file name: meta} (sidecars only, which name their file)."""
        if not os.path.isdir(self.staged_dir):
            return {}
        out = {}
        for n in os.listdir(self.staged_dir):
            if n.endswith(".meta.json"):
                with open(os.path.join(self.staged_dir, n)) as fh:
                    out[n[: -len(".meta.json")]] = json.load(fh)
        return out

    def refused(self):
        p = os.path.join(self.staged_dir, "refused.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(l) for l in fh]

    def stage_direct(self, *atts, src=OWNER, ts=2000, **limits):
        """Call attstage directly for one owner DM carrying `atts`."""
        st = self.load("attstage")
        sf = self.load("scope_filter", "scope-filter.py")
        cfg = config(attachments=limits) if limits else config()
        env = with_atts(direct_msg(src, ts=ts), *atts)
        return st.stage_line(env_line(env), sf.parse_scope(cfg), self.dir)



class Stage(StoreHome):
    # -- end to end through scope-filter.py ---------------------------------------------------

    def test_in_scope_group_and_dm_staged_with_metadata(self):
        g = env_line(with_atts(group_msg(GROUP, src=STRANGER, text="screenshot", ts=1000),
                               {"id": "img1.png", "contentType": "image/png", "filename": "Screen Shot.png"}))
        d = env_line(with_atts(direct_msg(OWNER, text="the doc", ts=2000),
                               {"id": "doc1.pdf", "contentType": "application/pdf", "filename": "spec.pdf"},
                               {"id": "photo1", "contentType": "image/jpeg"}), "rpc")
        self.run_filter(g + d)
        self.assertEqual(self.read("messages.jsonl"), g + d)
        got = self.staged()
        self.assertEqual(sorted(got), ["1000-0-Screen_Shot.png", "2000-0-spec.pdf", "2000-1-photo1.jpg"])
        m = got["1000-0-Screen_Shot.png"]
        self.assertEqual((m["sender_uuid"], m["msg_ts"], m["chat"], m["sender_is_owner"]),
                         (STRANGER, 1000, "group:main", False))
        self.assertEqual((m["content_type"], m["size"]), ("image/png", len(PNG)))
        import hashlib
        self.assertEqual(m["sha256"], hashlib.sha256(PNG).hexdigest())
        m = got["2000-0-spec.pdf"]
        self.assertEqual((m["sender_uuid"], m["msg_ts"], m["chat"], m["sender_is_owner"]),
                         (OWNER, 2000, "direct:owner", True))
        with open(os.path.join(self.staged_dir, "2000-0-spec.pdf"), "rb") as fh:
            self.assertEqual(fh.read(), PDF)
        # Staged copies and sidecars are read-only and never executable; the folder is private.
        for n in os.listdir(self.staged_dir):
            mode = stat.S_IMODE(os.stat(os.path.join(self.staged_dir, n)).st_mode)
            self.assertEqual(mode & 0o111, 0, n)
            if n != "refused.jsonl":
                self.assertEqual(mode, 0o444, n)
        self.assertEqual(stat.S_IMODE(os.stat(self.staged_dir).st_mode), 0o750)
        # Seen again (a replay): nothing changes, no error.
        self.run_filter(g)
        self.assertEqual(len(self.staged()), 3)

    def test_out_of_scope_never_staged(self):
        o1 = env_line(with_atts(group_msg(OTHER_GROUP, src=OWNER, ts=3000),
                                {"id": "private1.png", "contentType": "image/png"}))
        o2 = env_line(with_atts(direct_msg(STRANGER, ts=3001), {"id": "private1.png", "contentType": "image/png"}))
        self.run_filter(o1 + o2)
        self.assertEqual(self.read("out-of-scope.jsonl"), o1 + o2)
        self.assertFalse(os.path.exists(self.staged_dir))

    def test_staging_failure_keeps_the_line(self):
        with open(self.staged_dir, "w") as fh:                 # a file where the folder should be
            fh.write("x")
        g = env_line(with_atts(group_msg(GROUP, ts=1000), {"id": "img1.png", "contentType": "image/png"}))
        d = env_line(direct_msg(OWNER, text="after", ts=1001))
        r = self.run_filter(g + d)
        self.assertEqual(self.read("messages.jsonl"), g + d)
        self.assertIn(b"attachment staging failed", r.stderr)

    def test_stager_missing_keeps_capture(self):
        os.remove(self.path("attstage.py"))
        g = env_line(with_atts(group_msg(GROUP, ts=1000), {"id": "img1.png", "contentType": "image/png"}))
        r = self.run_filter(g)
        self.assertEqual(self.read("messages.jsonl"), g)
        self.assertIn(b"attachment staging off", r.stderr)
        self.assertFalse(os.path.exists(self.staged_dir))

    def test_disabled_in_config(self):
        self.write_config(config(attachments={"enabled": False}))
        self.run_filter(env_line(with_atts(group_msg(GROUP, ts=1000), {"id": "img1.png", "contentType": "image/png"})))
        self.assertEqual(self.staged(), {})

    # -- the checks -------------------------------------------------------------------------

    def assertRefused(self, results, fragment):
        self.assertEqual([s for s, _ in results], ["refused"], results)
        self.assertIn(fragment, results[0][1])
        self.assertEqual(self.staged(), {})
        self.assertIn(fragment, self.refused()[-1]["refused"])
        self.assertEqual(self.refused()[-1]["sender_uuid"], OWNER)

    def test_oversize_refused_by_real_size(self):
        self.put("big.png", PNG + b"\x00" * 2000)
        r = self.stage_direct({"id": "big.png", "contentType": "image/png", "size": 10}, max_bytes=1024)
        self.assertRefused(r, "too large")

    def test_oversize_refused_by_claimed_size(self):
        r = self.stage_direct({"id": "img1.png", "contentType": "image/png", "size": 11 * 1024 * 1024})
        self.assertRefused(r, "too large")

    def test_bad_content_types_refused(self):
        for ctype in ("video/mp4", "application/zip", "image/heic", "application/x-sh",
                      "application/octet-stream", "", "text/html"):
            with self.subTest(ctype=ctype):
                r = self.stage_direct({"id": "img1.png", "contentType": ctype})
                self.assertEqual(r[0][0], "refused")
                self.assertIn("not allowed", r[0][1])
        self.assertEqual(self.staged(), {})

    def test_executable_extension_refused(self):
        self.put("run.sh", b"echo hi\n")
        for fname in ("install.sh", "x.EXE", "report.pdf.exe", "tool.py", "app.apk", "a.js", "b.jar",
                      "c.bat", "d.cmd", "e.ps1", "f.bin"):
            with self.subTest(fname=fname):
                r = self.stage_direct({"id": "notes1.txt", "contentType": "text/plain", "filename": fname})
                self.assertEqual(r[0][0], "refused")
                self.assertIn("disallowed extension", r[0][1])
        r = self.stage_direct({"id": "run.sh", "contentType": "text/plain"})        # by the store id too
        self.assertIn("disallowed extension", r[0][1])
        self.assertEqual(self.staged(), {})

    def test_content_must_match_type(self):
        self.put("fake.png", b"MZ\x90\x00 not a png")
        self.put("bin.txt", b"text\x00with nul")
        self.put("bad.json", b"{not json")
        for aid, ctype in (("fake.png", "image/png"), ("doc1.pdf", "image/png"), ("img1.png", "application/pdf"),
                           ("bin.txt", "text/plain"), ("bad.json", "application/json")):
            with self.subTest(aid=aid):
                r = self.stage_direct({"id": aid, "contentType": ctype})
                self.assertEqual(r[0][0], "refused")
                self.assertIn("does not match", r[0][1])
        self.assertEqual(self.staged(), {})

    def test_hostile_file_names_give_safe_names(self):
        names = ["../../x", "/etc/passwd", ".hidden", "a\x00b", "line\nbreak", "..", "....",
                 "C:\\Windows\\evil", "x" * 500, "ü名前", "", None]
        for i, fname in enumerate(names):
            att = {"id": "notes1.txt", "contentType": "text/plain"}
            if fname is not None:
                att["filename"] = fname
            with self.subTest(fname=fname):
                r = self.stage_direct(att, ts=5000 + i)
                self.assertEqual(r[0][0], "staged", r)
                name = r[0][1]
                self.assertRegex(name, r"\A[0-9]+-[0-9]+-[A-Za-z0-9_-]{1,60}\.txt\Z")
                self.assertTrue(os.path.isfile(os.path.join(self.staged_dir, name)))
        # Nothing was written outside the folder.
        self.assertEqual(sorted(os.listdir(self.dir)).count("x"), 0)
        self.assertFalse(os.path.exists(os.path.join(self.home, "x")))
        self.assertEqual(len(self.staged()), len(names))

    def test_bad_attachment_ids_refused(self):
        for aid in ("../../secret", "../secret", "/etc/passwd", "a/b", "..", ".hidden", "x\x00y", "", None, 5):
            with self.subTest(aid=aid):
                r = self.stage_direct({"id": aid, "contentType": "text/plain"})
                self.assertEqual(r[0][0], "refused")
                self.assertIn("plain file name", r[0][1])
        self.assertEqual(self.staged(), {})

    def test_symlink_and_non_regular_in_store_refused(self):
        os.symlink(os.path.join(self.home, "secret"), os.path.join(self.store, "link.txt"))
        os.mkdir(os.path.join(self.store, "adir"))
        r = self.stage_direct({"id": "link.txt", "contentType": "text/plain"})
        self.assertEqual(r[0][0], "refused")
        self.assertIn("symlink", r[0][1])
        r = self.stage_direct({"id": "adir", "contentType": "text/plain"})
        self.assertEqual(r[0][0], "refused")
        r = self.stage_direct({"id": "never-downloaded", "contentType": "text/plain"})
        self.assertIn("not in the store", r[0][1])
        self.assertEqual(self.staged(), {})

    def test_prune_keeps_the_newest(self):
        for i in range(5):
            r = self.stage_direct({"id": "img1.png", "contentType": "image/png"}, ts=1000 + i, max_files=3)
            self.assertEqual(r[0][0], "staged")
        got = self.staged()
        self.assertEqual(sorted(got), ["1002-0-img1.png", "1003-0-img1.png", "1004-0-img1.png"])
        files = [n for n in os.listdir(self.staged_dir) if not n.endswith(".meta.json")]
        self.assertEqual(len(files), 3)                         # pruned files go with their sidecars

    def test_limits_clamped_and_defaulted(self):
        st = self.load("attstage")
        self.assertEqual(st.limits({})["max_bytes"], 10 * 1024 * 1024)
        self.assertEqual(st.limits({"attachments": {"max_bytes": 10 ** 12}})["max_bytes"], st.CEILINGS["max_bytes"])
        self.assertEqual(st.limits({"attachments": {"max_bytes": -1, "max_files": "9"}}), st.DEFAULTS)


class Lister(StoreHome):
    def list(self, *args):
        r = subprocess.run([sys.executable, self.path("attachments.py"), *args], env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_nothing_yet(self):
        self.assertIn("no staged attachments", self.list())
        self.assertIn("no attachments refused", self.list("--refused"))

    def test_lists_staged_and_refused_without_writing(self):
        self.run_filter(env_line(with_atts(group_msg(GROUP, src=STRANGER, ts=1000),
                                           {"id": "img1.png", "contentType": "image/png"},
                                           {"id": "photo1", "contentType": "video/mp4"}))
                        + env_line(with_atts(direct_msg(OWNER, ts=2000),
                                             {"id": "doc1.pdf", "contentType": "application/pdf"})))
        before = sorted(os.listdir(self.staged_dir))
        out = self.list()
        self.assertIn(f"[IMAGE] {self.staged_dir}/1000-0-img1.png", out)
        self.assertIn("not the owner: information only", out)
        self.assertIn(f"[application/pdf] {self.staged_dir}/2000-0-doc1.pdf", out)
        self.assertIn("(OWNER)", out)
        self.assertLess(out.index("1000-0-img1.png"), out.index("2000-0-doc1.pdf"))
        self.assertEqual(self.list("--limit", "1").count("bytes"), 1)
        ref = self.list("--refused")
        self.assertIn("REFUSED video/mp4 in group:main", ref)
        self.assertEqual(sorted(os.listdir(self.staged_dir)), before)


if __name__ == "__main__":
    unittest.main()
