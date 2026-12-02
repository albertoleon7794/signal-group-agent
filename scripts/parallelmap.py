"""The parallel map of a segment brief (plan A-65): one table in a backlog work order, before its
"Work order (backlog):" line, with one row per slice (backlog part). The agent writes it; task.py and the
dispatcher read it. Format:

  Parallel map: <segment or step id> (area: <area id>)
  Critical path: 1 > 2 > 4
  Gates (not dependencies): <lab runs, demos, tier exits; never in Depends on>
  | Part | Kind | Lane | Area | Paths | Seams touched | Tier | Depends on | Size |
  |---|---|---|---|---|---|---|---|---|
  | 1 | contract | L1 | ca-creds | src/creds/types.ts, src/creds/fake.ts | public types (additive) | T1 | none | 120 |
  | 2 | body | L1 | ca-creds | src/creds/reconcile.ts | none | T0 | contract 1 | 300 |
  | 3 | wire-up | L2 | ca-creds | app/container-imp.ts | wiring | T1 | merged 2 | 60 |

Columns: Part (the backlog part number; "P1", "part 1" and "1" all work), Lane, Paths (comma- or
space-separated paths or globs), Seams touched, Tier (predicted: T0, T1 or T2; `task.py tier --paths` gives
it), Depends on (`none`, `merged <part or #PR>`, `contract <part>`, `part <n>`), Size (planned changed lines).
Kind (contract, body or wire-up) and Area are optional; without an Area column the header's `(area: X)`
applies to every row. Slices are cut contract first, then body, then wire-up.

Missing or imperfect maps never refuse a backlog: check() returns warnings (A-plan-1). The dispatcher reads
lane, area, paths and predicted tier per part for the lane and area WIP caps (A-67, worker/lanes.py).
Pure parsing; no I/O."""
import re

HEADER = re.compile(r"^\s*(?:#+\s*)?parallel map\s*:\s*(.*?)\s*$", re.I)
AREA_IN_HEADER = re.compile(r"\(\s*(?:[^)]*;\s*)?area\s*:\s*([A-Za-z0-9][A-Za-z0-9._/-]{0,63})\s*[;)]", re.I)
CRIT = re.compile(r"^\s*critical path\s*:\s*(.*?)\s*$", re.I)
GATES = re.compile(r"^\s*gates(?:\s*\(not dependencies\))?\s*:\s*(.*?)\s*$", re.I)
WO_HEADER = re.compile(r"^\s*work order \((backlog|track)\)\s*:\s*$", re.I)
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}$")
PART = re.compile(r"^(?:p(?:art)?\s*)?#?([0-9]{1,3})$", re.I)
TIER = re.compile(r"^T([012])$", re.I)
KINDS = ("contract", "body", "wire-up")
# A dependency cell: none, or a comma-separated list of "merged <part|#PR>", "contract <part>", "part <n>".
DEP = re.compile(r"^(merged|contract|part)?\s*(#?[0-9]{1,7}|p(?:art)?\s*[0-9]{1,3})$", re.I)
GATE_WORDS = re.compile(r"\b(lab|demo|gate|measure|measurement|sign-?off|exit)\b", re.I)
COLS = {"part": "part", "slice": "part", "kind": "kind", "lane": "lane", "area": "area", "paths": "paths",
        "paths (globs)": "paths", "seams touched": "seams", "seams": "seams", "tier": "tier",
        "tier (predicted)": "tier", "predicted tier": "tier", "depends on": "depends", "size": "size"}
REQUIRED = ("part", "lane", "paths", "seams", "tier", "depends", "size")
MAX_ROWS = 40
MAX_PATHS = 60


def _cells(line):
    s = line.strip()
    if not (s.startswith("|") and s.endswith("|") and len(s) > 1):
        return None
    return [c.strip().strip("`").strip() for c in s[1:-1].split("|")]


def _is_rule(cells):
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c) for c in cells)


def _part_no(v):
    m = PART.match(v.strip())
    return int(m.group(1)) if m else None


def split_paths(v):
    return [p.strip().strip("`") for p in re.split(r"[,\s]+", v or "") if p.strip().strip("`")][:MAX_PATHS]


def parse_deps(v):
    """[("merged"|"contract"|"part", "<n>" or "#<pr>")], or None when the cell is not a dependency list."""
    v = (v or "").strip()
    if not v or v.lower() in ("none", "-", "n/a"):
        return []
    out = []
    for item in [x.strip() for x in v.split(",") if x.strip()]:
        m = DEP.match(item)
        if not m:
            return None
        kind = (m.group(1) or "part").lower()
        ref = m.group(2).replace(" ", "")
        n = _part_no(ref)
        out.append((kind, f"#{ref.lstrip('#')}" if ref.startswith("#") or n is None else str(n)))
    return out


def parse(text):
    """The map in a work order, or None when it has none: {"title", "area", "critical_path", "gates",
    "rows": [{"part", "kind", "lane", "area", "paths", "seams", "tier", "depends", "deps", "size"}],
    "problems": [...]} (problems: rows or cells it could not read; never raises)."""
    if not isinstance(text, str):
        return None
    lines = text.splitlines()
    start = next((i for i, l in enumerate(lines) if HEADER.match(l)), None)
    if start is None:
        return None
    title = HEADER.match(lines[start]).group(1)
    m = AREA_IN_HEADER.search(title + ")") if "(" in title else None
    out = {"title": title[:200], "area": m.group(1) if m else None, "critical_path": None, "gates": None,
           "rows": [], "problems": []}
    cols = None
    for line in lines[start + 1:]:
        if WO_HEADER.match(line) or HEADER.match(line):
            break
        mc, mg = CRIT.match(line), GATES.match(line)
        if mc:
            out["critical_path"] = mc.group(1)[:300]
            continue
        if mg:
            out["gates"] = mg.group(1)[:300]
            continue
        cells = _cells(line)
        if cells is None:
            if cols is not None and line.strip():
                break                                  # the table ended
            continue
        if cols is None:
            cols = [COLS.get(c.lower()) for c in cells]
            missing = [c for c in REQUIRED if c not in cols]
            if missing:
                out["problems"].append("the table has no " + ", ".join(missing) + " column(s)")
            continue
        if _is_rule(cells):
            continue
        if len(out["rows"]) >= MAX_ROWS:
            out["problems"].append(f"more than {MAX_ROWS} rows: the rest are not read")
            break
        row = {k: cells[i] if i < len(cells) else "" for i, k in enumerate(cols) if k}
        r = {"part": _part_no(row.get("part", "")), "kind": (row.get("kind") or "").lower() or None,
             "lane": row.get("lane") or None, "area": row.get("area") or out["area"],
             "paths": split_paths(row.get("paths")), "seams": row.get("seams") or "",
             "tier": None, "depends": row.get("depends") or "", "deps": None, "size": None}
        if r["part"] is None:
            out["problems"].append(f"row {row.get('part', '')[:20]!r}: the Part cell is not a part number")
            continue
        t = TIER.match((row.get("tier") or "").strip())
        r["tier"] = int(t.group(1)) if t else None
        r["deps"] = parse_deps(r["depends"])
        sz = (row.get("size") or "").replace(",", "").strip()
        r["size"] = int(sz) if sz.isdigit() else None
        for k in ("lane", "area"):
            if r[k] and not NAME.match(r[k]):
                out["problems"].append(f"part {r['part']}: {k} {r[k][:40]!r} is not a short name")
                r[k] = None
        out["rows"].append(r)
    if cols is None:
        out["problems"].append("the parallel map has no table")
    return out


def check(text, parts):
    """Warnings (strings) about the map of a work order whose parts (workorder.parse) are `parts`. An empty
    list means the map is complete. Never raises; never refuses."""
    pm = parse(text)
    if pm is None:
        return ["no parallel map: add a \"Parallel map:\" table before the \"Work order (backlog):\" line "
                "(one row per part: lane, paths, seams touched, predicted tier, depends on, size). Without it "
                "the lane and area WIP caps cannot apply to these parts"]
    w = list(pm["problems"])
    nums = {p["n"] for p in parts or []}
    seen = {}
    for r in pm["rows"]:
        n = r["part"]
        if n in seen:
            w.append(f"part {n} has more than one row")
            continue
        seen[n] = r
        if nums and n not in nums:
            w.append(f"row for part {n}: the work order has no part {n}")
        if not r["lane"]:
            w.append(f"part {n}: no lane")
        if not r["area"]:
            w.append(f"part {n}: no area (an Area column, or \"(area: X)\" in the map's header)")
        if not r["paths"]:
            w.append(f"part {n}: no paths")
        if r["tier"] is None:
            w.append(f"part {n}: the predicted tier is not T0, T1 or T2 (task.py tier --repo R --paths ...)")
        if r["deps"] is None:
            if GATE_WORDS.search(r["depends"]):
                w.append(f"part {n}: \"{r['depends'][:60]}\" looks like a gate: list lab runs and demos on the "
                         "Gates line, not in Depends on (a gate never holds the next slice)")
            else:
                w.append(f"part {n}: Depends on {r['depends'][:60]!r} is not none, merged <part or #PR>, contract "
                         "<part> or part <n>")
        if r["size"] is None:
            w.append(f"part {n}: Size is not a number of lines")
        if r["kind"] and r["kind"] not in KINDS:
            w.append(f"part {n}: Kind {r['kind'][:20]!r} is not contract, body or wire-up")
    for n in sorted(nums - set(seen)):
        w.append(f"part {n} has no row in the parallel map")
    kinds = [r["kind"] for r in pm["rows"] if r["kind"] in KINDS]
    order = [KINDS.index(k) for k in kinds]
    if order and order != sorted(order):
        w.append("slices are not cut contract first, then body, then wire-up: put the contract row first and "
                 "the wire-up row last")
    elif not kinds and len(pm["rows"]) > 1:
        w.append("no Kind column: mark the contract slice (first), the body slices and the wire-up slice (last)")
    return w


def by_part(text):
    """{part number: {"lane", "area", "paths", "tier", "kind"}} from the map (only readable rows), {} without
    one. What the dispatcher stores on each backlog part."""
    pm = parse(text)
    out = {}
    for r in (pm or {}).get("rows") or []:
        if r["part"] in out:
            continue
        out[r["part"]] = {k: r[k] for k in ("lane", "area", "paths", "tier", "kind") if r[k] not in (None, [], "")}
    return out
