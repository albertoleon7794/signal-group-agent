#!/usr/bin/env python3
"""The seam tier of a change (plan A-66): T0, T1 or T2, computed from ownership plus reach, never from labels,
the title or the body. Method R for a diff and method P for a plan (paths only), as specified in the tiering
method note (2026-11-30) section 3.2 and back-tested by the prototype it describes.

Report only. Nothing here posts, labels or blocks: the worker puts the summary in its PR body and report
(wk-tier), the dispatcher adds a "seam tier" line to the result (worker.seam_tier, off by default), and
task.py tier answers the agent while it cuts slices. Stdlib only; git plumbing only (no TypeScript compiler, so
the export surface and the import graph are regex-level approximations, A-plan-5).

Inputs
  areas file (default .github/seams/areas.yml): ordered globs, first match wins, each with a side ("ours", the
    other side's name such as "partner", or "shared") and an optional area id. A path matching none is shared.
      areas:
        - path: "src/widgets/**"
          side: ours
          area: widgets
  register file (default .github/seams/register.yml): lists of globs under shared-gates, registries, never-t0,
    protocol-vectors, storage, shared-docs, public-entry, ci and (optional) deps; optional import-aliases
    {"@app/": "src/"} and import-roots ["packages/core/src/"] (bare specifiers resolved under a root).
  Both are a small YAML subset (mappings, lists, scalars, comments, quotes) or JSON. A relative path is read
  from the repo at the merge base (git show), an absolute one from the host. A missing file is an empty one
  plus a note (a missing areas file makes every path shared, so T1).

Rules (the tier is the highest that fires; diff mode):
  S2 T2  a protocol vector modified or removed; an export of a storage file removed or changed in shape
  R2 T2  a public-entry export the other side imports removed or changed in signature
  Z1 T2  already T1 and more than 600 changed lines in files that fired a rule
  C1 T2  seam lines of the same brief's PRs in the last 24 h plus this one's above 600 (prior lines given)
  R1 T1  an export the other side imports removed, re-signed or with a changed body (outside public-entry)
  O1 T1  edits, renames or deletes a file the other side owns (a test with additions only is T0); any file in
         a shared or unmapped area that no register list covers
  K1 T1  a registry key changed or removed (JSON key diff); additions alone are T0
  G1 T1  a shared gate with changed or deleted lines; additions alone are T0
  S1 T1  a never-t0 or storage path (not a test), on either side
  V1 T1  a new protocol vector file
  D1 T1  a shared-docs file
  D2 T1  a CI change touching job names, triggers or required contexts; a package manifest or lockfile
  L1 T1  shares a file (registries aside) with an open PR of the other side (given by the caller)
  B1 --  stacked on an unmerged base: the base chain's tier is inherited
  F1 T1  any parse, git or graph error (fail closed)
  H1 --  a tier:T1 or tier:T2 label above the computed tier raises it (labels never lower it)

Plan mode (P): paths only. T2 for protocol vectors; T1 for never-t0/storage, other-owned or shared paths,
gates, registries, shared docs, CI, deps, and an existing module the other side imports; a planned size above
600 on a T1 makes it T2.

CLI:
  seamtier.py diff --repo-dir D --base REF [--head HEAD] [--trunk REF] [--side ours] [--areas F]
                   [--register F] [--label L ...] [--live-json F] [--prior-lines N] [--json]
  seamtier.py plan --repo-dir D --rev REF --paths a,b [--size N] [--side ours] [--areas F] [--register F]
"""
import argparse, fnmatch, json, os, re, subprocess, sys

AREAS_FILE = ".github/seams/areas.yml"
REGISTER_FILE = ".github/seams/register.yml"
SEAM_LIMIT = 600                                      # Z1, C1 and the plan-mode size rule
REASONS_PER_RULE = 3
LISTS = ("shared-gates", "registries", "never-t0", "protocol-vectors", "storage", "shared-docs", "public-entry",
         "ci", "deps")
DEFAULT_DEPS = ["package.json", "*/package.json", "yarn.lock", "*/yarn.lock", "package-lock.json",
                "pnpm-lock.yaml", ".yarnrc.yml"]
SIDE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
LABEL = re.compile(r"^tier:T([012])$", re.I)
TS_EXT = (".ts", ".tsx", ".js", ".mjs", ".jsx", ".cjs")


class Problem(Exception):
    """A configuration or input error (F1 when it happens during a computation)."""


# ----------------------------------------------------------------------------- a small YAML subset

def _strip_comment(line):
    q = None
    for i, ch in enumerate(line):
        if q:
            if ch == q:
                q = None
        elif ch in "\"'":
            q = ch
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
    return line.rstrip()


def _scalar(s):
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return s[1:-1]
    if s in ("true", "false"):
        return s == "true"
    if s in ("", "~", "null"):
        return None
    if s.startswith("[") and s.endswith("]"):
        return [_scalar(x) for x in s[1:-1].split(",") if x.strip()]
    if s == "{}":
        return {}
    if re.fullmatch(r"-?[0-9]+", s):
        return int(s)
    return s


_KEY = re.compile(r"""^("[^"]*"|'[^']*'|[^\s"'#][^:]*?)\s*:(?:\s+(.*)|$)""")


def load_yaml(text):
    """Mappings, lists (of scalars or of mappings), quoted or bare scalars, inline [a, b] lists and comments.
    Anything else raises Problem. JSON (text starting with { or [) is read as JSON."""
    t = text.lstrip()
    if t.startswith(("{", "[")):
        try:
            return json.loads(text)
        except ValueError as e:
            raise Problem(f"not valid JSON: {e}")
    lines = []
    for n, raw in enumerate(text.splitlines(), 1):
        if "\t" in raw[:len(raw) - len(raw.lstrip())]:
            raise Problem(f"line {n}: tab indentation")
        s = _strip_comment(raw)
        if s.strip() and s.strip() != "---":
            lines.append([len(s) - len(s.lstrip()), s.strip(), n])
    if not lines:
        return None
    val, i = _block(lines, 0, lines[0][0])
    if i != len(lines):
        raise Problem(f"line {lines[i][2]}: unexpected indentation")
    return val


def _block(lines, i, ind):
    if lines[i][1].startswith("- ") or lines[i][1] == "-":
        out = []
        while i < len(lines) and lines[i][0] == ind and (lines[i][1].startswith("- ") or lines[i][1] == "-"):
            rest = lines[i][1][1:].strip()
            if not rest:
                if i + 1 < len(lines) and lines[i + 1][0] > ind:
                    v, i = _block(lines, i + 1, lines[i + 1][0])
                else:
                    v, i = None, i + 1
            elif _KEY.match(rest):                  # "- key: value": a mapping item
                sub = ind + (len(lines[i][1]) - len(rest))
                lines[i] = [sub, rest, lines[i][2]]
                v, i = _block(lines, i, sub)
            else:
                v, i = _scalar(rest), i + 1
            out.append(v)
        return out, i
    out = {}
    while i < len(lines) and lines[i][0] == ind and not (lines[i][1].startswith("- ") or lines[i][1] == "-"):
        m = _KEY.match(lines[i][1])
        if not m:
            raise Problem(f"line {lines[i][2]}: expected 'key: value'")
        k = _scalar(m.group(1))
        if m.group(2) is not None and m.group(2).strip():
            out[k], i = _scalar(m.group(2)), i + 1
        elif i + 1 < len(lines) and (lines[i + 1][0] > ind or (lines[i + 1][0] == ind and lines[i + 1][1].startswith("-"))):
            out[k], i = _block(lines, i + 1, lines[i + 1][0])
        else:
            out[k], i = None, i + 1
    return out, i


# ----------------------------------------------------------------------------- configuration

def match(path, pat):
    """A glob in the areas or register file: fnmatch, where * also crosses '/', '**/' may match no directory,
    and a pattern ending in '/' matches everything under it."""
    if not path or not pat:
        return False
    if pat.endswith("/"):
        return path.startswith(pat)
    if fnmatch.fnmatchcase(path, pat):
        return True
    return "**/" in pat and fnmatch.fnmatchcase(path, pat.replace("**/", ""))


def parse_areas(obj):
    """[(glob, side, area id or None)] from the loaded areas file (a list, or {"areas": [...]})."""
    if obj is None:
        return []
    if isinstance(obj, dict):
        obj = obj.get("areas")
    if not isinstance(obj, list):
        raise Problem("areas: must be a list of {path, side[, area]} entries (or {areas: [...]})")
    out = []
    for n, e in enumerate(obj, 1):
        if not isinstance(e, dict) or not isinstance(e.get("path"), str) or not e["path"].strip():
            raise Problem(f"areas entry {n}: needs a path glob")
        side, area = e.get("side"), e.get("area")
        if not isinstance(side, str) or not SIDE.match(side):
            raise Problem(f"areas entry {n} ({e['path']}): side must be a name such as ours, partner or shared")
        if area is not None and not (isinstance(area, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,63}", area)):
            raise Problem(f"areas entry {n} ({e['path']}): area must be an id such as ca-creds")
        out.append((e["path"].strip(), side, area))
    return out


def parse_register(obj):
    reg = {k: [] for k in LISTS}
    reg.update({"deps": list(DEFAULT_DEPS), "import-aliases": {}, "import-roots": []})
    if obj is None:
        return reg
    if not isinstance(obj, dict):
        raise Problem("register: must be a mapping of list names to glob lists")
    for k, v in obj.items():
        if k == "import-aliases":
            if not isinstance(v, dict) or not all(isinstance(a, str) and isinstance(b, str) for a, b in v.items()):
                raise Problem("register import-aliases: must map a specifier prefix to a directory")
            reg[k] = dict(v)
        elif k in LISTS or k == "import-roots":
            if v is None:
                v = []
            if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
                raise Problem(f"register {k}: must be a list of globs")
            reg[k] = [x.strip() for x in v]
        elif not str(k).startswith("_"):
            raise Problem(f"register: unknown list {k!r} (known: {', '.join(LISTS)}, import-aliases, import-roots)")
    return reg


class Config:
    def __init__(self, areas, register, side="ours", notes=()):
        if not SIDE.match(side or "") or side == "shared":
            raise Problem(f"side {side!r}: must be the side this change belongs to, such as ours")
        self.areas, self.reg, self.side, self.notes = areas, register, side, list(notes)

    def side_of(self, path):
        for pat, side, _ in self.areas:
            if match(path, pat):
                return side
        return "shared"

    def area_of(self, path):
        for pat, _, area in self.areas:
            if match(path, pat):
                return area
        return None

    def other(self, side):
        return side not in (self.side, "shared")

    def lists(self, path):
        return {k for k in LISTS if any(match(path, p) for p in self.reg.get(k) or [])}


def load_config(g=None, rev=None, areas_file=AREAS_FILE, register_file=REGISTER_FILE, side="ours", spec=None):
    """A Config from the areas and register files. `spec` (the JSON the dispatcher hands the worker) may carry
    the already-parsed "areas" and "register" objects instead of file paths."""
    spec = spec or {}
    notes, objs = [], {}
    for what, path in (("areas", spec.get("areas_file", areas_file)), ("register", spec.get("register_file", register_file))):
        if what in spec:
            objs[what] = spec[what]
            continue
        text = None
        if path and os.path.isabs(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    text = fh.read(1_000_000)
            except OSError:
                text = None
        elif path and g is not None:
            text = g.show(rev, path)
        if text is None:
            notes.append(f"{what} file {path or '(none)'} not found: treated as empty"
                         + ("; every path is shared (T1)" if what == "areas" else ""))
            objs[what] = None
        else:
            try:
                objs[what] = load_yaml(text)
            except Problem as e:
                raise Problem(f"{what} file {path}: {e}")
    return Config(parse_areas(objs["areas"]), parse_register(objs["register"]), spec.get("side", side), notes)


# ----------------------------------------------------------------------------- git

class Git:
    """`pre`: git options before -C (the dispatcher passes its safe.directory entries for a repo it does not
    own)."""
    def __init__(self, d, pre=()):
        self.d, self.pre, self._cat, self._cache = d, list(pre or ()), None, {}

    def run(self, *a, ok=(0,)):
        p = subprocess.run(["git", *self.pre, "-C", self.d, *a], stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
        if p.returncode not in ok:
            raise Problem(f"git {' '.join(a[:3])}: {(p.stderr or p.stdout).strip()[:300]}")
        return p.stdout

    def rev(self, ref):
        return self.run("rev-parse", "--verify", "--quiet", ref + "^{commit}").strip()

    def show(self, rev, path):
        """The file at rev:path, or None when it does not exist there."""
        k = f"{rev}:{path}"
        if k in self._cache:
            return self._cache[k]
        if self._cat is None:
            self._cat = subprocess.Popen(["git", *self.pre, "-C", self.d, "cat-file", "--batch"], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self._cat.stdin.write((k + "\n").encode())
        self._cat.stdin.flush()
        hdr = self._cat.stdout.readline().decode(errors="replace")
        if not hdr or hdr.rstrip().endswith(("missing", "ambiguous")) or len(hdr.split()) < 3:
            self._cache[k] = None
            return None
        n = int(hdr.split()[2])
        data = self._cat.stdout.read(n)
        self._cat.stdout.read(1)
        s = None if hdr.split()[1] != "blob" else data.decode("utf-8", "replace")
        self._cache[k] = s
        return s

    def is_ancestor(self, a, b):
        p = subprocess.run(["git", *self.pre, "-C", self.d, "merge-base", "--is-ancestor", a, b], capture_output=True,
                           stdin=subprocess.DEVNULL)
        if p.returncode not in (0, 1):
            raise Problem(f"git merge-base --is-ancestor {a} {b}: {p.stderr.decode(errors='replace').strip()[:200]}")
        return p.returncode == 0

    def files(self, rev):
        return [f for f in self.run("ls-tree", "-r", "-z", "--name-only", rev).split("\0") if f]

    def close(self):
        if self._cat:
            try:
                self._cat.stdin.close()
                self._cat.wait(timeout=5)
                self._cat.stdout.close()
            except (OSError, subprocess.TimeoutExpired):
                self._cat.kill()
            self._cat = None


def changed(g, base, head):
    """[{path, prev, st, adds, dels}] for merge-base..head (renames detected)."""
    ns = g.run("diff", "--name-status", "-M", "-z", base, head).split("\0")
    out, i = [], 0
    while i < len(ns) and ns[i]:
        st = ns[i][0]
        if st in "RC":
            out.append({"st": st, "prev": ns[i + 1], "path": ns[i + 2]})
            i += 3
        else:
            out.append({"st": st, "prev": None, "path": ns[i + 1]})
            i += 2
    num = g.run("diff", "--numstat", "-M", "-z", base, head).split("\0")
    counts, i = {}, 0
    while i < len(num) and num[i]:
        parts = num[i].split("\t")
        a, d = (int(x) if x.isdigit() else 0 for x in parts[:2])
        if len(parts) >= 3 and parts[2]:
            counts[parts[2]] = (a, d)
            i += 1
        else:
            counts[num[i + 2]] = (a, d)
            i += 3
    for c in out:
        c["adds"], c["dels"] = counts.get(c["path"], (0, 0))
    return out


# ----------------------------------------------------------------------------- TS surface and imports

def is_ts(f):
    return f.endswith(TS_EXT) and not f.endswith(".d.ts") and "node_modules/" not in f


def is_test(f):
    return bool(re.search(r"(__tests__/|\.(test|spec)\.(ts|tsx|js|mjs|jsx)$|/fixtures/|__mocks__/)", f))


def is_doc(f):
    return f.endswith(".md") and not f.endswith("CLAUDE.md") and "/.claude/" not in f and not f.startswith(".github/")


EXP_RE = re.compile(r"^export\s+(?:declare\s+)?(?:default\s+)?(?:async\s+)?(?:abstract\s+)?"
                    r"(function\*?|const|let|var|class|interface|type|enum)\s+([A-Za-z0-9_$]+)")
REEXP_RE = re.compile(r"""^export\s+(type\s+)?\{([^}]*)\}\s*(from\s+['"]([^'"]+)['"])?""", re.S)
STAR_RE = re.compile(r"""^export\s+\*\s+(?:as\s+\w+\s+)?from\s+['"]([^'"]+)['"]""")


def _statements(src):
    stmts, cur = [], []
    for ln in src.split("\n"):
        if ln and not ln[0].isspace() and not ln.startswith(("}", ")", "]", "//", "/*", "*", "|", "&")) and cur:
            stmts.append("\n".join(cur))
            cur = []
        cur.append(ln)
    if cur:
        stmts.append("\n".join(cur))
    return stmts


def _ws(s):
    return re.sub(r"\s+", " ", s).strip()


def _signature(kind, text):
    if kind in ("interface", "type", "enum"):
        return _ws(re.sub(r"//.*", "", text))
    if kind.startswith("function"):
        m = re.search(r"\)\s*(:\s*[^{]+)?\{", text, re.S)
        cut = m.end() - 1 if m else (text.find("{") if "{" in text else len(text))
        return _ws(text[:cut])
    if kind == "class":
        sig = [ln.strip() for ln in text.split("\n") if re.match(r"^  [A-Za-z_]", ln) and not re.match(r"^  (private|#)", ln)]
        return " ".join(re.sub(r"\{.*$", "", s) for s in sig)
    m = re.match(r"[^=]*?=\s*(async\s*)?(\([^)]*\)(\s*:\s*[^=]+)?)\s*=>", text, re.S)
    if m:
        return _ws(text[:m.end()])
    m = re.match(r"([^=]*):\s*([^=]+)=", text)
    if m:
        return _ws(m.group(0))
    return "const " + _ws(text.split("=")[0])


def export_surface(src):
    """{name: (signature, body)}: what a .d.ts would carry, approximately, plus the body text."""
    out = {}
    for st in _statements(src or ""):
        m = EXP_RE.match(st)
        if m:
            out[m.group(2)] = (_signature(m.group(1), st[m.start(1):]), _ws(st))
            continue
        if STAR_RE.match(st):
            continue
        m = REEXP_RE.match(st)
        if m:
            for n in m.group(2).split(","):
                n = n.strip().split(" as ")[-1].replace("type ", "").strip()
                if n:
                    out[n] = ("reexport " + _ws(st), "")
    return out


def export_diff(before, after):
    a, b = export_surface(before), export_surface(after)
    both = set(a) & set(b)
    return {"removed": sorted(set(a) - set(b)), "sig": sorted(n for n in both if a[n][0] != b[n][0]),
            "body": sorted(n for n in both if a[n][0] == b[n][0] and a[n][1] != b[n][1])}


IMP_RE = re.compile(r"""(?:import|export)\s+(type\s+)?([\s\S]*?)\s*from\s*['"]([^'"]+)['"]|"""
                    r"""require\(\s*['"]([^'"]+)['"]\s*\)|import\(\s*['"]([^'"]+)['"]\s*\)|"""
                    r"""jest\.mock\(\s*['"]([^'"]+)['"]""")
EXTS = ("", ".ts", ".tsx", ".js", ".mjs", ".jsx", "/index.ts", "/index.tsx", "/index.js")


def parse_imports(src):
    """[(specifier, names or None)]: None means every name (namespace import, require, side effect)."""
    out = []
    for m in IMP_RE.finditer(src or ""):
        spec = m.group(3) or m.group(4) or m.group(5) or m.group(6)
        names = None
        if m.group(3):
            clause = m.group(2).strip()
            if not clause.startswith("*"):
                names = set()
                br = re.search(r"\{([^}]*)\}", clause)
                if br:
                    for n in br.group(1).split(","):
                        n = n.strip().replace("type ", "")
                        if n:
                            names.add(n.split(" as ")[0].strip())
                if re.match(r"^[A-Za-z_$][\w$]*", clause) and not clause.startswith("{"):
                    names.add("default")
        out.append((spec, names))
    return out


def resolve(frm, spec, files, reg):
    if spec.startswith("."):
        base = os.path.normpath(os.path.join(os.path.dirname(frm), spec))
    else:
        base = None
        for pre, d in sorted((reg.get("import-aliases") or {}).items(), key=lambda x: -len(x[0])):
            if spec.startswith(pre):
                base = d.rstrip("/") + "/" + spec[len(pre):].lstrip("/") if spec[len(pre):] else d.rstrip("/")
                break
        if base is None:
            for root in reg.get("import-roots") or []:
                if frm.startswith(root) and not spec.startswith("@"):
                    base = root.rstrip("/") + "/" + spec
                    break
        if base is None:
            return None
    for e in EXTS:
        if base + e in files:
            return base + e
    return None


class Graph:
    """Who imports what at one tree, restricted to the files that matter for the other side's reach: the
    other side's TS sources plus every barrel (index.ts) for the one-hop rule."""

    def __init__(self, g, rev, cfg):
        self.files = set(g.files(rev))
        self.cfg = cfg
        self.rev_ = {}
        for f in self.files:
            if not is_ts(f):
                continue
            barrel = bool(re.search(r"(^|/)index\.(ts|tsx|js)$", f))
            if not (barrel or cfg.other(cfg.side_of(f))):
                continue
            for spec, names in parse_imports(g.show(rev, f)):
                t = resolve(f, spec, self.files, cfg.reg)
                if not t:
                    continue
                prev = self.rev_.setdefault(t, {}).get(f, set())
                self.rev_[t][f] = None if names is None or prev is None else prev | names

    def importers(self, f):
        """{importer on the other side: names or None}, direct or through one barrel."""
        out = {}
        for imp, n in (self.rev_.get(f) or {}).items():
            if self.cfg.other(self.cfg.side_of(imp)):
                out.setdefault(imp, n)
            if re.search(r"(^|/)index\.(ts|tsx|js)$", imp):
                for imp2, n2 in (self.rev_.get(imp) or {}).items():
                    if self.cfg.other(self.cfg.side_of(imp2)):
                        out.setdefault(imp2, n if n2 is None else n2)
        return out


# ----------------------------------------------------------------------------- the rules

def _flat(d, pre=""):
    out = {}
    if isinstance(d, dict):
        for k, v in d.items():
            out.update(_flat(v, f"{pre}.{k}" if pre else str(k)))
    elif isinstance(d, list):
        out[pre] = json.dumps(d, sort_keys=True)
    else:
        out[pre] = d
    return out


def json_key_diff(before, after):
    """{added, removed, changed} key counts, or None when either side is not JSON."""
    try:
        a = _flat(json.loads(before)) if before else {}
        b = _flat(json.loads(after)) if after else {}
    except ValueError:
        return None
    return {"added": len(set(b) - set(a)), "removed": len(set(a) - set(b)),
            "changed": sum(1 for k in set(a) & set(b) if a[k] != b[k])}


CI_STRUCT = re.compile(r"^[-+]\s{0,4}(name:|on:|  (pull_request|pull_request_target|merge_group|push|workflow_dispatch|"
                       r"schedule)\b|    types:|[a-z0-9_-]+:\s*$|\s*(required|contexts|checks):)")


class Result:
    def __init__(self, mode, sha=None):
        self.mode, self.sha, self.rules, self.notes, self.digest = mode, sha, [], [], []
        self.seam_files = {}
        self.floor = None
        self.base_chain = None

    def fire(self, rid, tier, file=None, why="", lines=0, **kw):
        r = {"id": rid, "tier": tier, "file": file, "why": why}
        r.update({k: v for k, v in kw.items() if v is not None})
        self.rules.append(r)
        if tier >= 1 and file:
            self.seam_files[file] = max(self.seam_files.get(file, 0), lines)

    @property
    def seam_lines(self):
        return sum(self.seam_files.values())

    def computed(self):
        return max([r["tier"] for r in self.rules if r["id"] not in ("B1", "H1")] or [0])

    def tier(self):
        return max(self.computed(), self.base_chain or 0, self.floor or 0)

    def as_json(self):
        return {"tier": f"T{self.tier()}", "computed": f"T{self.computed()}",
                "floor": f"T{self.floor}" if self.floor is not None else None,
                "base_chain": f"T{self.base_chain}" if self.base_chain is not None else None,
                "mode": self.mode, "sha": self.sha, "seam_lines": self.seam_lines, "rules": self.rules,
                "digest": self.digest, "notes": self.notes}


def _short(f):
    return f.rsplit("/", 1)[-1] if f else ""


def diff_rules(g, base, head, cfg, live=None, prior_lines=0, res=None):
    """Method R on merge-base(base, head)..head. Raises on any error (the caller turns that into F1)."""
    mb = g.run("merge-base", base, head).strip()
    if not mb:
        raise Problem(f"no merge base between {base} and {head}")
    res = res or Result("diff", g.rev(head))
    files = changed(g, mb, head)
    graph = None
    for c in files:
        f, prev, st = c["path"], c["prev"], c["st"]
        src = prev or f
        lines = c["adds"] + c["dels"]
        cats = cfg.lists(f) | (cfg.lists(prev) if prev else set())
        sides = {cfg.side_of(src), cfg.side_of(f)}
        test = is_test(f)
        if "shared-gates" in cats:
            if c["dels"] or st == "D":
                res.fire("G1", 1, f, f"shared gate {_short(f)}: {c['dels']} line(s) changed or deleted", lines)
            else:
                res.digest.append(f"G1 adds only to shared gate {_short(f)} (T0)")
        if "shared-docs" in cats:
            res.fire("D1", 1, f, f"shared doc {_short(f)}", lines)
        if "ci" in cats:
            d = g.run("diff", mb, head, "--", f)
            struct = [ln for ln in d.split("\n") if CI_STRUCT.match(ln) and not ln.startswith(("+++", "---"))]
            if struct or st in "DR" or not f.endswith((".yml", ".yaml")):
                res.fire("D2", 1, f, f"CI change {_short(f)}" + (f": {_ws(struct[0][1:])[:60]}" if struct else ""), lines)
            else:
                res.digest.append(f"D2 CI change keeps job names and triggers ({_short(f)}, T0)")
        if "deps" in cats:
            res.fire("D2", 1, f, f"dependency manifest or lockfile {_short(f)}", lines)
        if "protocol-vectors" in cats and not test:
            if st == "A":
                res.fire("V1", 1, f, f"new protocol vector {_short(f)}", lines)
            else:
                res.fire("S2", 2, f, f"protocol vector {'removed' if st == 'D' else 'changed'}: {_short(f)}", lines)
        if cats & {"never-t0", "storage"} and not test:
            res.fire("S1", 1, f, f"never T0: {'storage' if 'storage' in cats else 'never-t0'} path {_short(f)}", lines)
        if "registries" in cats:
            kd = json_key_diff(g.show(mb, src), g.show(head, f) if st != "D" else None)
            if kd is None or kd["removed"] or kd["changed"]:
                res.fire("K1", 1, f, f"registry {_short(f)}: " + ("key diff unavailable" if kd is None else
                         f"{kd['removed']} key(s) removed, {kd['changed']} changed"), lines)
            else:
                res.digest.append(f"K1 registry {_short(f)}: {kd['added']} key(s) added (T0)")
        other = sorted(s for s in sides if cfg.other(s))
        covered = cats & {"shared-gates", "registries", "shared-docs", "ci", "deps", "protocol-vectors", "never-t0",
                          "storage"}
        if other and st != "A" and not covered and not is_doc(f):
            if test and not c["dels"] and st == "M":
                res.digest.append(f"O1 adds only to test {_short(f)} (owner: {other[0]}, T0)")
            else:
                verb = {"D": "deletes", "R": "renames"}.get(st, "edits")
                res.fire("O1", 1, f, f"{verb} {_short(f)} (owner: {other[0]})", lines, owner=other[0])
        elif "shared" in sides and not other and not covered and not is_doc(f):
            res.fire("O1", 1, f, f"{_short(f)} is in a shared or unmapped area", lines, owner="shared")
        if is_ts(src) and not test and st in "MRD":
            ed = export_diff(g.show(mb, src), g.show(head, f) if st != "D" else "")
            if "storage" in cats and (ed["removed"] or ed["sig"]):
                res.fire("S2", 2, f, f"storage shape changed: {_short(f)} ({', '.join((ed['removed'] + ed['sig'])[:2])})",
                         lines, symbol=(ed["removed"] + ed["sig"])[0])
            if ed["removed"] or ed["sig"] or ed["body"]:
                if graph is None:
                    graph = Graph(g, mb, cfg)
                for imp, names in sorted(graph.importers(src).items()):
                    used = (lambda xs, names=names: list(xs) if names is None else [x for x in xs if x in names])
                    hs, hb = used(ed["removed"] + ed["sig"]), used(ed["body"])
                    owner = cfg.side_of(imp)
                    if hs and "public-entry" in cats:
                        res.fire("R2", 2, f, f"public entry {_short(f)} changes {', '.join(hs[:2])}, imported by "
                                 f"{_short(imp)} ({owner})", lines, symbol=hs[0], importer=imp, owner=owner)
                    elif hs or hb:
                        res.fire("R1", 1, f, f"{_short(f)} changes {'the body of ' if not hs else ''}"
                                 f"{', '.join((hs or hb)[:2])}, imported by {_short(imp)} ({owner})", lines,
                                 symbol=(hs or hb)[0], importer=imp, owner=owner)
    if live is None:
        res.notes.append("live overlap (L1) not checked: no open-PR list was given")
    else:
        mine = {c["path"] for c in files if "registries" not in cfg.lists(c["path"])}
        lines_of = {c["path"]: c["adds"] + c["dels"] for c in files}
        for pr in live:
            com = sorted(mine & set(pr.get("files") or []))
            if com:
                res.fire("L1", 1, com[0], f"shares {_short(com[0])}" + (f" and {len(com) - 1} more" if len(com) > 1 else "")
                         + f" with open PR #{pr.get('number')} of the other side", lines_of.get(com[0], 0),
                         pr=pr.get("number"))
    if res.computed() >= 1 and res.seam_lines > SEAM_LIMIT:
        res.fire("Z1", 2, None, f"{res.seam_lines} changed lines on seam files > {SEAM_LIMIT}")
    if prior_lines and res.computed() >= 1 and prior_lines + res.seam_lines > SEAM_LIMIT:
        res.fire("C1", 2, None, f"seam lines of the same brief in 24 h: {prior_lines} + {res.seam_lines} > {SEAM_LIMIT}")
    return res


def compute(repo_dir, base, head="HEAD", cfg=None, live=None, labels=(), prior_lines=0, trunk=None, spec=None,
            areas_file=AREAS_FILE, register_file=REGISTER_FILE, side="ours", git_pre=()):
    """Method R for `head` against `base` (plus B1 against `trunk` when base is not the trunk). Never raises:
    any error is F1 (T1, fail closed). Returns the JSON-able result dict."""
    g = Git(repo_dir, git_pre)
    res = Result("diff")
    try:
        res.sha = g.rev(head) or None
        if cfg is None:
            mb = g.run("merge-base", base, head).strip()
            cfg = load_config(g, mb, areas_file, register_file, side, spec)
        res.notes += cfg.notes
        diff_rules(g, base, head, cfg, live, prior_lines, res)
        if trunk and g.rev(trunk) and g.rev(base) != g.rev(trunk) and not g.is_ancestor(base, trunk):
            chain = Result("diff")
            diff_rules(g, trunk, base, cfg, None, 0, chain)
            res.base_chain = chain.computed()
            res.fire("B1", res.base_chain, None, f"stacked on {base}: its tier against {trunk} is T{res.base_chain}")
    except Exception as e:                            # F1: any parse, git or graph error fails closed at T1
        res.fire("F1", 1, None, f"could not compute: {str(e)[:200]}")
    finally:
        g.close()
    apply_labels(res, labels)
    return res.as_json()


def apply_labels(res, labels):
    floor = max([int(m.group(1)) for m in (LABEL.match(str(x).strip()) for x in labels or ()) if m] or [0])
    if floor:
        res.floor = floor
        if floor > max(res.computed(), res.base_chain or 0):
            res.fire("H1", floor, None, f"label tier:T{floor} raises the computed tier")


def plan(repo_dir, rev, paths, size=None, cfg=None, spec=None, areas_file=AREAS_FILE, register_file=REGISTER_FILE,
         side="ours", git_pre=()):
    """Method P: a slice's planned paths (files or globs) and optional planned size. Never raises (F1)."""
    g = Git(repo_dir, git_pre)
    res = Result("plan")
    try:
        res.sha = g.rev(rev) or None
        if not res.sha:
            raise Problem(f"{rev} is not a commit in {repo_dir}")
        if cfg is None:
            cfg = load_config(g, res.sha, areas_file, register_file, side, spec)
        res.notes += cfg.notes
        graph = None
        tree = g.files(res.sha)
        for p in paths:
            hits = [f for f in tree if match(f, p)] if any(ch in p for ch in "*?[") or p.endswith("/") else \
                   ([p] if p in tree else [])
            for x in sorted(set(hits) | {p}):
                cats, s = cfg.lists(x), cfg.side_of(x)
                if "protocol-vectors" in cats and not is_test(x):
                    res.fire("S2", 2, x, f"protocol vectors in the slice ({_short(x)})")
                if cats & {"never-t0", "storage"} and not is_test(x):
                    res.fire("S1", 1, x, f"never T0 path {_short(x)}")
                if cats & {"shared-gates", "registries"}:
                    res.fire("G1" if "shared-gates" in cats else "K1", 1, x, f"shared gate or registry {_short(x)}")
                if cats & {"shared-docs", "ci", "deps"}:
                    res.fire("D1" if "shared-docs" in cats else "D2", 1, x, f"shared surface {_short(x)}")
                if cfg.other(s):
                    res.fire("O1", 1, x, f"{_short(x)} is owned by {s}", owner=s)
                elif s == "shared" and not cats and not is_doc(x):
                    res.fire("O1", 1, x, f"{_short(x)} is in a shared or unmapped area", owner="shared")
                if x in tree and is_ts(x) and not is_test(x) and not cfg.other(s):
                    if graph is None:
                        graph = Graph(g, res.sha, cfg)
                    imps = graph.importers(x)
                    if imps:
                        imp = sorted(imps)[0]
                        res.fire("R1", 1, x, f"modifies {_short(x)}, which the other side imports "
                                 f"({_short(imp)}{' and ' + str(len(imps) - 1) + ' more' if len(imps) > 1 else ''})",
                                 importer=imp, owner=cfg.side_of(imp))
        if size is not None:
            res.seam_files = {"(planned)": int(size)} if res.computed() >= 1 else {}
            if res.computed() >= 1 and int(size) > SEAM_LIMIT:
                res.fire("Z1", 2, None, f"planned size {size} on a T1 slice > {SEAM_LIMIT}")
    except Exception as e:
        res.fire("F1", 1, None, f"could not compute: {str(e)[:200]}")
    finally:
        g.close()
    return res.as_json()


# ----------------------------------------------------------------------------- output

def summary(r):
    """The machine-read first line."""
    if r.get("mode") == "plan":
        return f"TIER {r['tier']} predicted at {(r.get('sha') or '?')[:12]} (plan rules P)"
    return (f"TIER {r['tier']} at {(r.get('sha') or '?')[:12]} (computed {r['computed']}; floor {r.get('floor') or 'none'}; "
            f"base chain {r.get('base_chain') or 'T0'})")


def reasons(r, per_rule=REASONS_PER_RULE):
    """Reason lines, highest tier first, at most `per_rule` per rule then "+N more"."""
    by = {}
    for x in r.get("rules") or []:
        by.setdefault(x["id"], []).append(x)
    out = []
    for rid, xs in sorted(by.items(), key=lambda kv: (-max(x["tier"] for x in kv[1]), kv[0])):
        for x in xs[:per_rule]:
            out.append(f"{rid} T{x['tier']} {x['why']}")
        if len(xs) > per_rule:
            out.append(f"{rid} +{len(xs) - per_rule} more")
    return out


def text(r):
    lines = [summary(r)] + ["  " + x for x in reasons(r)]
    lines += ["  digest: " + x for x in (r.get("digest") or [])[:10]]
    lines += ["  note: " + x for x in r.get("notes") or []]
    if r.get("mode") == "diff":
        lines.append(f"  seam lines: {r.get('seam_lines', 0)}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="seamtier.py", description="Seam tier of a change (report only; A-66).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("diff", "plan"):
        s = sub.add_parser(name)
        s.add_argument("--repo-dir", default=".")
        s.add_argument("--areas", default=AREAS_FILE)
        s.add_argument("--register", default=REGISTER_FILE)
        s.add_argument("--side", default="ours")
        s.add_argument("--spec", help="a JSON file with areas/register (parsed or as file paths) and side")
        s.add_argument("--json", action="store_true")
        if name == "diff":
            s.add_argument("--base", required=True)
            s.add_argument("--head", default="HEAD")
            s.add_argument("--trunk")
            s.add_argument("--label", action="append", default=[])
            s.add_argument("--live-json", help='a JSON file: [{"number": N, "files": [...]}] of the other side')
            s.add_argument("--prior-lines", type=int, default=0)
        else:
            s.add_argument("--rev", required=True)
            s.add_argument("--paths", required=True, help="comma-separated files or globs")
            s.add_argument("--size", type=int)
    a = ap.parse_args(argv)
    spec = None
    if a.spec:
        with open(a.spec, encoding="utf-8") as fh:
            spec = json.load(fh)
    if a.cmd == "diff":
        live = None
        if a.live_json:
            with open(a.live_json, encoding="utf-8") as fh:
                live = json.load(fh)
        r = compute(a.repo_dir, a.base, a.head, live=live, labels=a.label, prior_lines=a.prior_lines,
                    trunk=a.trunk, spec=spec, areas_file=a.areas, register_file=a.register, side=a.side)
    else:
        paths = [p.strip() for p in a.paths.split(",") if p.strip()]
        r = plan(a.repo_dir, a.rev, paths, a.size, spec=spec, areas_file=a.areas, register_file=a.register,
                 side=a.side)
    print(json.dumps(r, indent=1) if a.json else text(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
