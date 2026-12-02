"""Opt-in and guardrail levels (worker.level): a missing block or level is off, each level enables exactly
what README: Guardrail levels says, and an explicit key beyond its level is a problem. Pure parsing: no
real config, state or output directory is touched."""
import os, sys, unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import workercfg  # noqa: E402

WORK_DIR = "/tmp/work_dir-fixture"
REPO = {"wallet": WORK_DIR + "/wallet"}
RULE = {"reviewers": ["example-reviewer"], "verdict": "CLEARED"}


def parse(**worker):
    return workercfg.parse({"worker": worker}, WORK_DIR)


class Off(unittest.TestCase):
    def closed(self, w):
        self.assertFalse(w["enabled"])
        self.assertEqual(w["level"], "off")
        self.assertEqual(w["repos"], {})
        for k in ("allow_push", "fork_fallback", "auto_enqueue", "cleanup_merged", "auto_review_passes"):
            self.assertFalse(w[k], k)
        self.assertEqual((w["ci_rerun_max"], w["merge_repos"], w["rerun_repos"]), (0, [], []))

    def test_no_block_is_off(self):
        w, problems = workercfg.parse({}, WORK_DIR)
        self.assertEqual(problems, [])
        self.closed(w)
        self.closed(workercfg.parse({"worker": None}, WORK_DIR)[0])

    def test_empty_block_and_missing_level_are_off(self):
        for blk in ({}, {"max_parallel": 2}, {"repos": {}}):
            w, problems = workercfg.parse({"worker": blk}, WORK_DIR)
            self.assertEqual(problems, [])
            self.closed(w)

    def test_explicit_off_with_repos_is_refused_and_stays_closed(self):
        w, problems = parse(level="off", repos=REPO)
        self.assertTrue(any("worker.repos" in p and "level local" in p for p in problems))
        self.closed(w)

    def test_bad_level_fails_closed(self):
        w, problems = parse(level="yes", repos=REPO)
        self.assertTrue(any("worker.level" in p for p in problems))
        self.closed(w)

    def test_a_malformed_block_fails_closed(self):
        w, problems = workercfg.parse({"worker": "on"}, WORK_DIR)
        self.assertTrue(problems)
        self.closed(w)

    def test_allow_push_defaults_to_false(self):
        self.assertIs(workercfg.DEFAULTS["allow_push"], False)
        self.assertIs(workercfg.parse({}, WORK_DIR)[0]["allow_push"], False)
        self.assertIs(parse(level="local", repos=REPO)[0]["allow_push"], False)

    def test_auto_repos_must_be_explicit(self):
        self.assertEqual(parse(level="pr")[0]["repos"], {})
        self.assertEqual(parse(level="pr")[1], [])          # no repos: task.py submit then refuses

    def test_neutral_defaults(self):
        w = workercfg.parse({}, WORK_DIR)[0]
        self.assertIsNone(w["builder_host"])
        self.assertIsNone(w["claims_file"])                 # advisory: off unless a file is named
        self.assertIsNone(w["fetch_dir"])
        self.assertNotIn("/srv" + "/dev", w["repos_root"])


class Levels(unittest.TestCase):
    def test_each_level_enables_exactly_its_table_row(self):
        want = {                       # level: (allow_push, ci_rerun_max, cleanup_merged, auto_review_passes, auto_enqueue)
            "local": (False, 0, False, False, False),
            "pr": (True, 0, False, False, False),
            "upkeep": (True, 2, True, True, False),
            "merge": (True, 2, True, True, False),
            "merge-auto": (True, 2, True, True, True)}
        for level, row in want.items():
            kw = dict(level=level, repos=REPO)
            if level in ("merge", "merge-auto"):
                kw.update(merge_repos=["wallet"], merge_clearance={"wallet": RULE})
            w, problems = parse(**kw)
            self.assertEqual(problems, [], level)
            self.assertTrue(w["enabled"])
            self.assertEqual(tuple(w[k] for k in ("allow_push", "ci_rerun_max", "cleanup_merged",
                                                  "auto_review_passes", "auto_enqueue")), row, level)
            self.assertEqual(w["merge_repos"], ["wallet"] if level in ("merge", "merge-auto") else [], level)

    def test_level_order(self):
        self.assertEqual(workercfg.LEVELS, ("off", "local", "pr", "upkeep", "merge", "merge-auto"))
        w = parse(level="pr", repos=REPO)[0]
        self.assertTrue(workercfg.level_at_least(w, "pr"))
        self.assertFalse(workercfg.level_at_least(w, "upkeep"))

    def test_a_key_beyond_the_level_is_rejected_and_not_applied(self):
        cases = [("local", {"allow_push": True}, "allow_push", False),
                 ("local", {"fork_fallback": ["wallet"]}, "fork_fallback", False),
                 ("local", {"ci_rerun_max": 1}, "ci_rerun_max", 0),
                 ("local", {"auto_review_passes": True}, "auto_review_passes", False),
                 ("pr", {"rerun_repos": ["wallet"]}, "rerun_repos", []),
                 ("pr", {"cleanup_merged": True}, "cleanup_merged", False),
                 ("upkeep", {"merge_repos": ["wallet"], "merge_clearance": {"wallet": RULE}}, "merge_repos", []),
                 ("merge", {"auto_enqueue": True}, "auto_enqueue", False)]
        for level, extra, key, closed in cases:
            w, problems = parse(level=level, repos=REPO, **extra)
            self.assertTrue(any(f"worker.{key}" in p for p in problems), (level, key, problems))
            self.assertEqual(w[key], closed, (level, key))

    def test_explicit_keys_may_narrow_a_level(self):
        w, problems = parse(level="merge-auto", repos=REPO, allow_push=False, auto_enqueue=False,
                            ci_rerun_max=1, cleanup_merged=False, auto_review_passes=False)
        self.assertEqual(problems, [])
        self.assertEqual((w["allow_push"], w["auto_enqueue"], w["ci_rerun_max"], w["cleanup_merged"]),
                         (False, False, 1, False))

    def test_pr_may_name_a_fork_and_a_ci_rerun_cap(self):
        w, problems = parse(level="pr", repos=REPO, fork_fallback=["wallet"], ci_rerun_max=2, auto_review_passes=True)
        self.assertEqual(problems, [])
        self.assertEqual((w["fork_fallback"], w["ci_rerun_max"], w["auto_review_passes"]), (["wallet"], 2, True))


class MergeNeedsClearance(unittest.TestCase):
    def test_merge_repo_without_a_rule_is_rejected(self):
        w, problems = parse(level="merge", repos=REPO, merge_repos=["wallet"])
        self.assertTrue(any("worker.merge_repos.wallet" in p and "merge_clearance" in p for p in problems))
        self.assertEqual(w["merge_repos"], [])

    def test_merge_repo_with_a_rule_is_kept(self):
        w, problems = parse(level="merge", repos=REPO, merge_repos=["wallet"], merge_clearance={"wallet": RULE})
        self.assertEqual(problems, [])
        self.assertEqual(w["merge_repos"], ["wallet"])


if __name__ == "__main__":
    unittest.main()


class DeployDefaultsAreNotPersonal(unittest.TestCase):
    """Deploy authority: nobody by default, no personal user, directory or host names in the defaults."""

    def test_request_users_default_to_nobody_and_come_from_config(self):
        import tempfile, json, shutil
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "worker"))
        import deployreq

        class P:                                     # the few supervisor paths Paths reads
            home = tempfile.mkdtemp(prefix="sga-dep-")
            data, state, tasks = home + "-data", home + "-state", home + "-tasks"
            systemctl = "systemctl"

        self.addCleanup(shutil.rmtree, P.home, True)
        env = {}
        self.assertEqual(deployreq.Paths(P, env).users, [])
        self.assertNotIn("/srv" + "/dev", deployreq.Paths(P, env).user_dir)
        with open(os.path.join(P.home, "config.json"), "w") as fh:
            json.dump({"deploy": {"request_users": ["someone"], "requests_dir": "/tmp/requests-fixture"}}, fh)
        paths = deployreq.Paths(P, env)
        self.assertEqual((paths.users, paths.user_dir), (["someone"], "/tmp/requests-fixture"))
        self.assertEqual(deployreq.Paths(P, {"SW_DEPLOY_REQUEST_USERS": "a,b"}).users, ["a", "b"])
