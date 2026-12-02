"""A-65: the parallel map of a segment brief (scripts/parallelmap.py). The map is read, checked and
warned about; it never refuses a backlog. All names and paths are fake."""
import os, sys, unittest

from common import SCRIPTS

sys.dont_write_bytecode = True
sys.path.insert(0, SCRIPTS)
import parallelmap  # noqa: E402
import workorder  # noqa: E402

MAP = """Tonight: the widget step, contract first.

Parallel map: 9.1 (owner side: ours; area: widgets)
Critical path: 1 > 2 > 3
Gates (not dependencies): lab run L-9 after part 2
| Part | Kind | Lane | Paths | Seams touched | Tier | Depends on | Size |
|---|---|---|---|---|---|---|---|
| 1 | contract | L1 | src/widgets/types.ts, src/widgets/fake.ts | public types (additive) | T1 | none | 120 |
| P2 | body | L1 | `src/widgets/body.ts` | none | T0 | contract 1 | 300 |
| part 3 | wire-up | L2 | app/wiring.ts | wiring | T1 | merged 2, #4321 | 1,040 |

Work order (backlog):
Part 1: example-repo
The contract.
Part 2: example-repo
The body.
Part 3: example-repo
The wire-up.
"""


class Parse(unittest.TestCase):
    def test_rows_lanes_areas_and_deps(self):
        pm = parallelmap.parse(MAP)
        self.assertEqual(pm["area"], "widgets")
        self.assertEqual(pm["critical_path"], "1 > 2 > 3")
        self.assertIn("lab run", pm["gates"])
        self.assertEqual([r["part"] for r in pm["rows"]], [1, 2, 3])
        self.assertEqual([r["lane"] for r in pm["rows"]], ["L1", "L1", "L2"])
        self.assertEqual({r["area"] for r in pm["rows"]}, {"widgets"})
        self.assertEqual(pm["rows"][0]["paths"], ["src/widgets/types.ts", "src/widgets/fake.ts"])
        self.assertEqual(pm["rows"][1]["paths"], ["src/widgets/body.ts"])
        self.assertEqual([r["tier"] for r in pm["rows"]], [1, 0, 1])
        self.assertEqual(pm["rows"][1]["deps"], [("contract", "1")])
        self.assertEqual(pm["rows"][2]["deps"], [("merged", "2"), ("part", "#4321")])
        self.assertEqual(pm["rows"][2]["size"], 1040)
        self.assertEqual(pm["problems"], [])
        self.assertEqual(parallelmap.check(MAP, workorder.parse(MAP)), [])
        self.assertEqual(parallelmap.by_part(MAP)[2], {"lane": "L1", "area": "widgets", "paths":
                                                       ["src/widgets/body.ts"], "tier": 0, "kind": "body"})

    def test_the_work_order_parser_ignores_the_map(self):
        self.assertEqual([p["n"] for p in workorder.parse(MAP)], [1, 2, 3])

    def test_missing_map_is_a_warning(self):
        text = MAP[MAP.index("Work order"):]
        [w] = parallelmap.check(text, workorder.parse(text))
        self.assertIn("no parallel map", w)
        self.assertIsNone(parallelmap.parse(text))
        self.assertEqual(parallelmap.by_part(text), {})

    def test_warnings(self):
        bad = (MAP.replace("| contract 1 |", "| lab run L-9 |").replace("| T1 | none |", "| high | none |")
               .replace("| part 3 | wire-up | L2 |", "| part 3 | wire-up | not a lane! |")
               .replace("| 1 | contract |", "| 1 | body |"))
        bad = bad.replace("Part 3: example-repo\nThe wire-up.\n", "Part 3: example-repo\nThe wire-up.\n"
                          "Part 4: example-repo\nMore.\n")
        w = "\n".join(parallelmap.check(bad, workorder.parse(bad)))
        self.assertIn("part 2: \"lab run L-9\" looks like a gate", w)
        self.assertIn("part 1: the predicted tier is not T0, T1 or T2", w)
        self.assertIn("part 3: lane 'not a lane!' is not a short name", w)
        self.assertIn("part 4 has no row", w)
        self.assertNotIn("contract first", w)                   # body, body, wire-up is in order
        swapped = MAP.replace("| 1 | contract |", "| 1 | wire-up |")
        self.assertIn("contract first", "\n".join(parallelmap.check(swapped, workorder.parse(swapped))))

    def test_missing_columns_and_area(self):
        text = ("Parallel map: x\n| Part | Lane | Paths |\n|---|---|---|\n| 1 | L1 | a.ts |\n\n"
                "Work order (backlog):\nPart 1: example-repo\nDo it.\n")
        w = "\n".join(parallelmap.check(text, workorder.parse(text)))
        self.assertIn("no seams, tier, depends, size column(s)", w)
        self.assertIn("part 1: no area", w)
        area_col = text.replace("| Part | Lane | Paths |", "| Part | Lane | Area | Paths |").replace(
            "|---|---|---|", "|---|---|---|---|").replace("| 1 | L1 | a.ts |", "| 1 | L1 | ui | a.ts |")
        self.assertEqual(parallelmap.by_part(area_col)[1]["area"], "ui")

    def test_garbage_never_raises(self):
        for t in (None, "", "Parallel map:", "Parallel map: x\n| |\n|---|\n| a |", "Parallel map: (area: )\n"):
            parallelmap.parse(t)
            parallelmap.check(t, [])


if __name__ == "__main__":
    unittest.main()
