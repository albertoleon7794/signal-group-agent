"""A-66: the seam tier (scripts/seamtier.py), method R on a diff and method P on planned paths. Every rule has
a case where it fires and one where it does not. The repo is built with git in a temp dir; sides are "ours"
and "partner", paths and symbols are fake."""
import json, os, shutil, subprocess, sys, tempfile, unittest

from common import SCRIPTS

sys.dont_write_bytecode = True
sys.path.insert(0, SCRIPTS)
import seamtier  # noqa: E402
import workercfg  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(SCRIPTS), "worker"))
import tierhost  # noqa: E402
BIN = os.path.join(os.path.dirname(SCRIPTS), "worker", "bin")

AREAS = """# fake areas
areas:
  - path: "src/widgets/**"
    side: ours
    area: widgets
  - path: src/gadgets/
    side: partner
    area: gadgets
  - path: "src/gates/**"
    side: shared
  - path: "src/vectors/**"
    side: shared
  - path: "locales/**"
    side: shared
  - path: docs/plan.md
    side: shared
  - path: "*.json"
    side: shared
"""
REGISTER = """shared-gates:
  - src/gates/release.test.ts
registries:
  - "locales/*.json"
never-t0:
  - "*crypto*"
protocol-vectors:
  - "src/vectors/*"
storage:
  - "*/store.ts"
shared-docs:
  - docs/plan.md
public-entry:
  - src/widgets/index.ts
ci:
  - ".github/**"
import-aliases:
  "@w/": src/widgets/
"""
BASE_FILES = {
    ".github/seams/areas.yml": AREAS,
    ".github/seams/register.yml": REGISTER,
    ".github/workflows/ci.yml": "name: ci\non:\n  pull_request:\njobs:\n  test:\n    runs-on: x\n    steps:\n      - run: echo one\n",
    "src/widgets/index.ts": "export { makeWidget } from './make'\nexport type { Widget } from './types'\n",
    "src/widgets/make.ts": "export function makeWidget(n: number): string {\n  return 'w' + n\n}\n",
    "src/widgets/types.ts": "export interface Widget {\n  id: string\n}\n",
    "src/widgets/helper.ts": "export const spin = (n: number) => n + 1\n\nexport const quiet = 1\n",
    "src/widgets/store.ts": "export interface Saved {\n  id: string\n}\n",
    "src/widgets/crypto.ts": "export const seal = 1\n",
    "src/widgets/loner.ts": "export const alone = 1\n",
    "src/gadgets/use.ts": "import { makeWidget } from '@w/index'\nimport { spin } from '../widgets/helper'\nexport const g = makeWidget(spin(1))\n",
    "src/gadgets/own.ts": "export const gadget = 1\n",
    "src/gadgets/own.test.ts": "test('a', () => {})\n",
    "src/gates/release.test.ts": "test('gate one', () => {})\n",
    "src/vectors/v1.json": "{\"a\": 1}\n",
    "locales/en.json": "{\"hello\": \"Hello\", \"bye\": \"Bye\"}\n",
    "docs/plan.md": "# plan\n",
    "docs/ours.md": "# notes\n",
    "package.json": "{\"name\": \"fake\"}\n",
}


def git(d, *a):
    return subprocess.run(["git", "-C", d, "-c", "user.name=Fake", "-c", "user.email=fake@example.invalid",
                           "-c", "commit.gpgsign=false", *a], check=True, capture_output=True, text=True).stdout


class Repo(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="seamtier-")
        self.addCleanup(shutil.rmtree, self.d, True)
        git(self.d, "init", "-q", "-b", "trunk")
        self.write(BASE_FILES)
        git(self.d, "add", "-A")
        git(self.d, "commit", "-qm", "base")
        git(self.d, "checkout", "-qb", "work")

    def write(self, files):
        for p, t in files.items():
            full = os.path.join(self.d, p)
            if t is None:
                os.remove(full)
                continue
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as fh:
                fh.write(t)

    def change(self, files, msg="change"):
        self.write(files)
        git(self.d, "add", "-A")
        git(self.d, "commit", "-qm", msg)

    def tier(self, **kw):
        return seamtier.compute(self.d, "trunk", "HEAD", **kw)

    def ids(self, r):
        return {x["id"] for x in r["rules"]}


class DiffRules(Repo):
    def test_own_side_only_change_is_t0(self):
        self.change({"src/widgets/loner.ts": "export const alone = 2\n", "src/widgets/new.ts": "export const n = 1\n",
                     "docs/ours.md": "# notes, more\n"})
        r = self.tier(live=[])
        self.assertEqual(r["tier"], "T0", r)
        self.assertTrue(seamtier.summary(r).startswith("TIER T0 at "))

    def test_o1_edit_of_an_other_side_file(self):
        self.change({"src/gadgets/own.ts": "export const gadget = 2\n"})
        r = self.tier()
        self.assertEqual(r["tier"], "T1")
        self.assertEqual([x["owner"] for x in r["rules"] if x["id"] == "O1"], ["partner"])

    def test_o1_test_additions_only_are_t0_but_deletions_are_t1(self):
        self.change({"src/gadgets/own.test.ts": "test('a', () => {})\ntest('b', () => {})\n"})
        r = self.tier()
        self.assertEqual(r["tier"], "T0", r)
        self.assertTrue(any("adds only to test" in x for x in r["digest"]))
        self.change({"src/gadgets/own.test.ts": "test('b', () => {})\n"})
        self.assertEqual(self.tier()["tier"], "T1")

    def test_o1_unmapped_path_is_shared(self):
        self.change({"tools/extra.ts": "export const x = 1\n"})
        r = self.tier()
        self.assertEqual(r["tier"], "T1")
        self.assertEqual([x["owner"] for x in r["rules"] if x["id"] == "O1"], ["shared"])

    def test_r1_body_change_of_an_export_the_other_side_imports(self):
        self.change({"src/widgets/helper.ts": "export const spin = (n: number) => n + 2\n\nexport const quiet = 1\n"})
        r = self.tier()
        self.assertEqual(r["tier"], "T1", r)
        rule = [x for x in r["rules"] if x["id"] == "R1"][0]
        self.assertEqual((rule["symbol"], rule["importer"], rule["owner"]), ("spin", "src/gadgets/use.ts", "partner"))

    def test_r1_not_for_an_export_nobody_on_the_other_side_imports(self):
        self.change({"src/widgets/helper.ts": "export const spin = (n: number) => n + 1\n\nexport const quiet = 2\n"})
        self.assertEqual(self.tier()["tier"], "T0")

    def test_r2_public_entry_signature_change_through_the_alias(self):
        self.change({"src/widgets/index.ts": "export { makeWidget as makeWidget } from './make2'\n"
                                             "export type { Widget } from './types'\n"})
        r = self.tier()
        self.assertEqual(r["tier"], "T2", r)
        self.assertIn("R2", self.ids(r))

    def test_r2_not_for_an_additive_public_entry_change(self):
        self.change({"src/widgets/index.ts": BASE_FILES["src/widgets/index.ts"] + "export const extra = 1\n"})
        self.assertNotIn("R2", self.ids(self.tier()))

    def test_r1_one_hop_through_a_barrel(self):
        self.change({"src/widgets/make.ts": "export function makeWidget(n: number): string {\n  return 'x' + n\n}\n"})
        r = self.tier()
        self.assertIn("R1", self.ids(r))
        self.assertEqual([x["importer"] for x in r["rules"] if x["id"] == "R1"], ["src/gadgets/use.ts"])

    def test_s2_changed_vector_and_v1_new_vector(self):
        self.change({"src/vectors/v2.json": "{\"b\": 2}\n"})
        r = self.tier()
        self.assertEqual((r["tier"], self.ids(r) & {"S2", "V1"}), ("T1", {"V1"}))
        self.change({"src/vectors/v1.json": "{\"a\": 2}\n"})
        r = self.tier()
        self.assertEqual(r["tier"], "T2")
        self.assertIn("S2", self.ids(r))

    def test_s2_storage_shape_change_and_s1_for_a_storage_path(self):
        self.change({"src/widgets/store.ts": "export interface Saved {\n  id: string\n}\n// a comment\n"})
        r = self.tier()
        self.assertEqual((r["tier"], self.ids(r)), ("T1", {"S1"}))
        self.change({"src/widgets/store.ts": "export interface Saved {\n  id: number\n}\n"})
        r = self.tier()
        self.assertEqual(r["tier"], "T2")
        self.assertIn("S2", self.ids(r))

    def test_s1_never_t0_on_our_own_side(self):
        self.change({"src/widgets/crypto.ts": "export const seal = 2\n"})
        self.assertIn("S1", self.ids(self.tier()))

    def test_k1_registry_additions_are_t0_and_changes_t1(self):
        self.change({"locales/en.json": "{\"hello\": \"Hello\", \"bye\": \"Bye\", \"new\": \"New\"}\n"})
        r = self.tier()
        self.assertEqual(r["tier"], "T0", r)
        self.assertTrue(any(x.startswith("K1 registry en.json: 1 key") for x in r["digest"]))
        self.change({"locales/en.json": "{\"hello\": \"Hi\"}\n"})
        self.assertIn("K1", self.ids(self.tier()))

    def test_g1_gate_additions_are_t0_and_changes_t1(self):
        self.change({"src/gates/release.test.ts": "test('gate one', () => {})\ntest('gate two', () => {})\n"})
        self.assertEqual(self.tier()["tier"], "T0")
        self.change({"src/gates/release.test.ts": "test('gate 1', () => {})\n"})
        self.assertIn("G1", self.ids(self.tier()))

    def test_d1_shared_doc(self):
        self.change({"docs/plan.md": "# plan\nmore\n"})
        self.assertIn("D1", self.ids(self.tier()))

    def test_d2_ci_names_and_deps(self):
        self.change({".github/workflows/ci.yml": BASE_FILES[".github/workflows/ci.yml"].replace("echo one", "echo two")})
        r = self.tier()
        self.assertEqual(r["tier"], "T0", r)
        self.change({".github/workflows/ci.yml": BASE_FILES[".github/workflows/ci.yml"].replace("  test:", "  check:")})
        self.assertIn("D2", self.ids(self.tier()))
        git(self.d, "reset", "-q", "--hard", "trunk")
        self.change({"package.json": "{\"name\": \"fake\", \"x\": 1}\n"})
        self.assertIn("D2", self.ids(self.tier()))

    def test_l1_live_overlap_with_the_other_side(self):
        self.change({"src/widgets/loner.ts": "export const alone = 3\n", "locales/en.json":
                     "{\"hello\": \"Hello\", \"bye\": \"Bye\", \"z\": \"Z\"}\n"})
        r = self.tier(live=[{"number": 4321, "files": ["src/widgets/loner.ts"]}])
        self.assertEqual(r["tier"], "T1")
        self.assertEqual([x["pr"] for x in r["rules"] if x["id"] == "L1"], [4321])
        r = self.tier(live=[{"number": 4322, "files": ["locales/en.json", "src/other.ts"]}])
        self.assertEqual(r["tier"], "T0", "registries never count for L1")
        self.assertTrue(any("not checked" in n for n in self.tier()["notes"]))

    def test_z1_large_seam_change(self):
        big = "".join(f"test('a{i}', () => {{}})\n" for i in range(700))
        self.change({"src/gadgets/own.test.ts": big})
        self.change({"src/gadgets/own.test.ts": big.replace("a1", "b1")})
        r = self.tier()
        self.assertEqual(r["tier"], "T2", r)
        self.assertIn("Z1", self.ids(r))
        git(self.d, "reset", "-q", "--hard", "trunk")
        self.change({"src/gadgets/own.ts": "export const gadget = 3\n"})
        self.assertNotIn("Z1", self.ids(self.tier()))

    def test_c1_prior_seam_lines_of_the_same_brief(self):
        self.change({"src/gadgets/own.ts": "export const gadget = 3\n"})
        self.assertEqual(self.tier(prior_lines=599)["tier"], "T2")
        self.assertEqual(self.tier(prior_lines=10)["tier"], "T1")

    def test_b1_inherits_the_base_chain(self):
        self.change({"src/gadgets/own.ts": "export const gadget = 3\n"})
        git(self.d, "checkout", "-qb", "upper")
        self.change({"src/widgets/loner.ts": "export const alone = 4\n"})
        r = seamtier.compute(self.d, "work", "HEAD", trunk="trunk")
        self.assertEqual((r["computed"], r["base_chain"], r["tier"]), ("T0", "T1", "T1"))
        r = seamtier.compute(self.d, "trunk", "HEAD", trunk="trunk")
        self.assertIsNone(r["base_chain"])

    def test_h1_label_raises_and_never_lowers(self):
        self.change({"src/widgets/loner.ts": "export const alone = 5\n"})
        r = self.tier(labels=["tier:T2"])
        self.assertEqual((r["tier"], r["computed"], r["floor"]), ("T2", "T0", "T2"))
        self.assertIn("H1", self.ids(r))
        self.change({"src/gadgets/own.ts": "export const gadget = 3\n"})
        r = self.tier(labels=["tier:T0", "seam:ui"])
        self.assertEqual(r["tier"], "T1")
        self.assertNotIn("H1", self.ids(r))

    def test_f1_fails_closed(self):
        r = seamtier.compute(self.d, "no-such-base", "HEAD")
        self.assertEqual(r["tier"], "T1")
        self.assertIn("F1", self.ids(r))
        self.change({".github/seams/areas.yml": "areas:\n  - path: x\n    side: 'not a side'\n",
                     "src/widgets/loner.ts": "export const alone = 9\n"})
        # The config is read at the merge base, so a broken areas file on the branch does not apply yet.
        self.assertEqual(self.tier()["tier"], "T0")
        r = seamtier.compute(self.d, "trunk", "HEAD", spec={"areas": {"areas": [{"path": "x", "side": "not a side"}]}})
        self.assertIn("F1", self.ids(r))

    def test_missing_config_makes_every_path_shared(self):
        self.change({"src/widgets/loner.ts": "export const alone = 6\n"})
        r = seamtier.compute(self.d, "trunk", "HEAD", areas_file="none.yml", register_file="none.yml")
        self.assertEqual(r["tier"], "T1")
        self.assertTrue(any("not found" in n for n in r["notes"]))

    def test_reasons_are_capped_per_rule(self):
        self.change({f"src/gadgets/n{i}.ts": "export const a = 1\n" for i in range(5)})
        self.change({f"src/gadgets/n{i}.ts": "export const a = 2\n" for i in range(5)})
        git(self.d, "branch", "-q", "-f", "mid", "HEAD~1")
        r = seamtier.compute(self.d, "mid", "HEAD")
        out = seamtier.reasons(r)
        self.assertEqual(len([x for x in out if x.startswith("O1 T1")]), 3)
        self.assertIn("O1 +2 more", out)

    def test_cli_json(self):
        self.change({"src/gadgets/own.ts": "export const gadget = 3\n"})
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "seamtier.py"), "diff", "--repo-dir", self.d,
                            "--base", "trunk", "--json"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["tier"], "T1")


class PlanRules(Repo):
    def plan(self, paths, size=None):
        return seamtier.plan(self.d, "trunk", paths, size)

    def test_own_new_paths_are_t0(self):
        r = self.plan(["src/widgets/fresh.ts", "src/widgets/loner.ts"], 100)
        self.assertEqual(r["tier"], "T0", r)

    def test_other_owned_shared_gate_registry_vector_never_t0(self):
        self.assertEqual(self.plan(["src/gadgets/own.ts"])["tier"], "T1")
        self.assertEqual(self.plan(["src/gates/release.test.ts"])["tier"], "T1")
        self.assertEqual(self.plan(["locales/*.json"])["tier"], "T1")
        self.assertEqual(self.plan(["src/vectors/v9.json"])["tier"], "T2")
        self.assertEqual(self.plan(["src/widgets/crypto.ts"])["tier"], "T1")
        self.assertEqual(self.plan(["tools/x.ts"])["tier"], "T1")

    def test_module_the_other_side_imports(self):
        r = self.plan(["src/widgets/helper.ts"])
        self.assertEqual(r["tier"], "T1")
        self.assertIn("R1", {x["id"] for x in r["rules"]})
        self.assertEqual(self.plan(["src/widgets/types.ts"])["tier"], "T1", "re-exported by the barrel it imports")
        self.assertEqual(self.plan(["src/widgets/loner.ts"])["tier"], "T0")

    def test_planned_size_over_600_on_a_t1(self):
        self.assertEqual(self.plan(["src/gadgets/own.ts"], 601)["tier"], "T2")
        self.assertEqual(self.plan(["src/widgets/fresh.ts"], 5000)["tier"], "T0")
        self.assertTrue(seamtier.summary(self.plan(["src/widgets/fresh.ts"])).startswith("TIER T0 predicted"))


class Config(unittest.TestCase):
    def test_yaml_subset_and_json(self):
        self.assertEqual(seamtier.load_yaml(AREAS)["areas"][1], {"path": "src/gadgets/", "side": "partner",
                                                                 "area": "gadgets"})
        reg = seamtier.parse_register(seamtier.load_yaml(REGISTER))
        self.assertEqual(reg["import-aliases"], {"@w/": "src/widgets/"})
        self.assertIn("yarn.lock", reg["deps"])
        self.assertEqual(seamtier.load_yaml('{"areas": []}'), {"areas": []})

    def test_bad_config_is_a_problem(self):
        for bad in ("areas:\n\t- x\n", "areas: [1, 2]\n"):
            with self.assertRaises(seamtier.Problem):
                seamtier.parse_areas(seamtier.load_yaml(bad))
        with self.assertRaises(seamtier.Problem):
            seamtier.parse_register({"made-up": []})

    def test_side_and_area(self):
        cfg = seamtier.Config(seamtier.parse_areas(seamtier.load_yaml(AREAS)), seamtier.parse_register(None))
        self.assertEqual((cfg.side_of("src/gadgets/a/b.ts"), cfg.area_of("src/gadgets/a/b.ts")), ("partner", "gadgets"))
        self.assertEqual(cfg.side_of("elsewhere/x.ts"), "shared")
        self.assertTrue(cfg.other("partner"))
        self.assertFalse(cfg.other("shared"))


class WorkerConfig(unittest.TestCase):
    def test_off_by_default_and_report_only(self):
        w, probs = workercfg.parse({})
        self.assertEqual(probs, [])
        self.assertFalse(w["seam_tier"]["enabled"])
        self.assertFalse(workercfg.seam_tier_on(w, "example-repo"))
        w, probs = workercfg.parse({"worker": {"seam_tier": {"enabled": True, "repos": ["example-repo"],
                                                             "areas_file": "/srv/fake/areas.yml"}}})
        self.assertEqual(probs, [])
        self.assertTrue(workercfg.seam_tier_on(w, "example-repo"))
        self.assertFalse(workercfg.seam_tier_on(w, "other-repo"))
        self.assertEqual(w["seam_tier"]["register_file"], ".github/seams/register.yml")

    def test_invalid_entries_are_dropped_and_reported(self):
        for bad, why in (({"enabled": "yes"}, "enabled"), ({"mode": "gate"}, "mode"), ({"areas_file": "../x"}, "areas_file"),
                         ({"repos": "all"}, "repos"), ({"side": "shared"}, "side"), ({"colour": 1}, "unknown key"),
                         ("on", "must be an object")):
            w, probs = workercfg.parse({"worker": {"seam_tier": bad}})
            self.assertTrue(any(why in p for p in probs), (bad, probs))
            self.assertFalse(w["seam_tier"]["enabled"])


class Host(Repo):
    def test_live_prs_skip_our_own_logins(self):
        prs = [{"number": 1, "author": {"login": "fake-worker"}, "files": [{"path": "a.ts"}]},
               {"number": 2, "author": {"login": "fake-owner"}, "files": [{"path": "b.ts"}]},
               {"number": 3, "author": {"login": "fake-partner"}, "files": [{"path": "c.ts"}]}]
        gh = lambda token, *a: (0, json.dumps(prs))
        self.assertEqual(tierhost.live_prs(gh, "t", "o/r", ["fake-worker", "fake-owner"]),
                         [{"number": 3, "files": ["c.ts"]}])
        self.assertIsNone(tierhost.live_prs(lambda token, *a: (1, "boom"), "t", "o/r", []))

    def test_prior_lines_are_the_last_24_hours_of_other_parts(self):
        now = 1_800_000_000
        b = {"parts": [{"seam_tier": {"seam_lines": 300, "at": now - 3600}},
                       {"seam_tier": {"seam_lines": 999, "at": now - 90000}},
                       {"seam_tier": {"seam_lines": 50, "at": now}}, {}]}
        self.assertEqual(tierhost.prior_lines(b, 2, now), 300)
        self.assertEqual(tierhost.prior_lines(None, 0, now), 0)

    def test_spec_reads_absolute_files_on_the_host(self):
        p = os.path.join(self.d, "host-areas.yml")
        with open(p, "w") as fh:
            fh.write(AREAS)
        sp = tierhost.spec({"seam_tier": {"areas_file": p, "register_file": ".github/seams/register.yml"}})
        self.assertEqual(sp["areas"]["areas"][0]["side"], "ours")
        self.assertEqual(sp["register_file"], ".github/seams/register.yml")
        with open(p, "w") as fh:
            fh.write("areas:\n  - path: x\n    side: 'no such side'\n")
        r = tierhost.after_run(self.d, "HEAD", "trunk", {"seam_tier": {"areas_file": p}}, [], 0)
        self.assertIn("F1", self.ids(r))

    def test_after_run_and_short_line(self):
        self.change({"src/gadgets/own.ts": "export const gadget = 7\n"})
        r = tierhost.after_run(self.d, "work", "trunk", {"seam_tier": {}}, [], 0)
        line = tierhost.short(r)
        self.assertTrue(line.startswith("TIER T1 at "), line)
        self.assertIn("O1 T1 edits own.ts (owner: partner)", line)
        self.assertTrue(line.endswith("(report only)"))

    def test_wk_tier_uses_the_dispatcher_spec(self):
        self.change({"src/gadgets/own.ts": "export const gadget = 8\n"})
        sp = os.path.join(self.d, "spec.json")
        with open(sp, "w") as fh:
            json.dump({"areas": {"areas": [{"path": "**", "side": "ours"}]}}, fh)
        env = dict(os.environ, WK_SEAM_TIER=sp)
        out = subprocess.run([sys.executable, "-B", os.path.join(BIN, "wk-tier"), "--base", "trunk"], cwd=self.d,
                             env=env, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(out.stdout.startswith("TIER T0 at "), out.stdout)
        env.pop("WK_SEAM_TIER")
        out = subprocess.run([sys.executable, "-B", os.path.join(BIN, "wk-tier"), "--base", "trunk"], cwd=self.d,
                             env=env, capture_output=True, text=True)
        self.assertTrue(out.stdout.startswith("TIER T1 at "), out.stdout)

    def test_seed_areas_prints_yaml_from_history(self):
        git(self.d, "checkout", "-q", "trunk")
        subprocess.run(["git", "-C", self.d, "-c", "user.name=Partner", "-c", "user.email=partner@example.invalid",
                        "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "noop"], check=True)
        self.write({"src/late/a.ts": "export const a = 1\n", "src/late/b.ts": "export const b = 1\n"})
        git(self.d, "add", "-A")
        git(self.d, "commit", "-qm", "ours")
        self.write({"src/mixed/c.ts": "export const c = 1\n"})
        git(self.d, "add", "-A")
        subprocess.run(["git", "-C", self.d, "-c", "user.name=Partner", "-c", "user.email=partner@example.invalid",
                        "-c", "commit.gpgsign=false", "commit", "-qm", "theirs"], check=True)
        out = subprocess.run([sys.executable, "-B", os.path.join(os.path.dirname(SCRIPTS), "tools", "seed-areas.py"),
                              "--repo-dir", self.d, "--since", "2000-01-01", "--ours-author", "^Fake "],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        areas = seamtier.parse_areas(seamtier.load_yaml(out.stdout))
        cfg = seamtier.Config(areas, seamtier.parse_register(None))
        self.assertEqual(cfg.side_of("src/late/a.ts"), "ours")
        self.assertEqual(cfg.side_of("src/mixed/c.ts"), "other")
        self.assertIn(("src/late/**", "ours", None), areas)


class Prompt(unittest.TestCase):
    def test_push_section_names_wk_tier_only_when_enabled(self):
        from test_worker_housekeeping import load_dispatch
        d = load_dispatch()
        args = ("T1", "example-repo", "/w", "Do the widget", 1795000000000, None, True, "worker/T1-x")
        on = d.build_prompt(*args, nonce="n", ctx={"pr": None, "seam_tier": "trunk"})
        off = d.build_prompt(*args, nonce="n", ctx={"pr": None})
        self.assertIn("`wk-tier --base origin/trunk`", on)
        self.assertIn("Seam tier (report only)", on)
        self.assertNotIn("wk-tier", off)


class TaskFileTier(unittest.TestCase):
    """The task file's optional `tier` field (A-66): T0, T1 or T2, written by the dispatcher after a run."""

    def setUp(self):
        from test_worker_housekeeping import load_dispatch
        self.d = load_dispatch()
        self.tmp = tempfile.mkdtemp(prefix="seamtier-task-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def parse(self, **extra):
        tid = "T20261130120000-abc123"
        raw = json.dumps(dict({"id": tid, "repo": "example-repo", "owner_ts": 1}, **extra)).encode()
        try:
            self.d.parse_task(raw, tid, {"repos": {"example-repo": self.tmp}})
        except self.d.Reject as e:
            return str(e)
        return None

    def test_valid_tiers_are_accepted_and_others_refused(self):
        self.assertIn("tier", workercfg.TASK_KEYS)
        for t in ("T0", "T1", "T2"):
            why = self.parse(tier=t) or ""
            self.assertNotIn("tier", why)
            self.assertNotIn("unexpected fields", why)
        for bad in ("T3", "t1", 1, None, ["T1"]):
            self.assertEqual(self.parse(tier=bad), "tier is the seam tier, T0, T1 or T2", bad)
        self.assertNotIn("tier", self.parse(review_pass=True, pr=7, tier="T1") or "")

    def test_record_task_tier_rewrites_the_running_file(self):
        pth = os.path.join(self.tmp, "T1.json")
        with open(pth, "w") as fh:
            json.dump({"id": "T1", "repo": "example-repo", "owner_ts": 1}, fh)
        os.chmod(pth, 0o640)
        task = {"id": "T1"}
        self.d.record_task_tier(pth, task, "T2")
        with open(pth) as fh:
            self.assertEqual(json.load(fh)["tier"], "T2")
        self.assertEqual(task["tier"], "T2")
        self.assertEqual(os.stat(pth).st_mode & 0o777, 0o640)
        self.d.record_task_tier(pth, task, "T9")
        with open(pth) as fh:
            self.assertEqual(json.load(fh)["tier"], "T2")


if __name__ == "__main__":
    unittest.main()
