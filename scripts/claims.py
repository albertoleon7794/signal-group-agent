"""claims.md: who is working on which part of which repo right now (harness 1130, items C1 to C3).

One shared, pure parser for task.py claims (the agent's read-only check), the worker's push guard
(worker/hooks/block-publish.py) and the dispatcher's start check, hold and release
(worker/claimhold.py). The file (default <notes dir>/claims.md; worker.claims_file) is
written by people and sessions, never by the harness. Strict format, one claim per line:

    # repo | paths | owner | landing | since | review-by
    example-wallet | packages/core/src/hcp/**, **/Hcp*.tsx | dev-session | #1237 feat/example-wiring | 2026-11-30 | 2026-12-14  # why

- six `|`-separated fields; `#` starts a comment: a whole line, or the end of a line after the sixth field
  (the landing field's `#N` is a PR number, not a comment);
- repo: a worker repo name (worker.repos); paths: comma-separated globs relative to the repo root, no
  spaces or prose, `**` matching across directories, `*` and `?` within one, `[...]` a character class, and a
  trailing `/` meaning everything under that directory;
- owner: a token [a-z0-9-]+ (worker.claims_owner, default `worker`, is reserved for the agent's own claims,
  which never hold the worker);
- landing: `#N` and/or a branch name (the PR or branch the claimed work lands through);
- since and review-by: ISO dates (YYYY-MM-DD). A claim past its review-by date is still enforced; it is
  reported once a day as CLAIM STALE.

A line that breaks the format is invalid and fails open (decision D7): it protects nothing until fixed,
and the rest of the file still applies. An unreadable file fails open the same way.

Format header (item 16, harness 1130 fix-ups): a comment line `# claims-format: 1 | ...` (FORMAT_HEADER, printed
by `task.py claims --format`) names the format for whoever edits the file. It is a comment, so the parser
accepts it anywhere; load() reports its version ("format"), and a version other than FORMAT_VERSION is reported
(format_problem) while the claims are still read as version 1 (fail open, as D7)."""
import datetime, difflib, hashlib, json, os, re

DEFAULT_PATH = os.path.join(os.path.expanduser("~/.signal-agent-data"), "notes", "claims.md")
DEFAULT_OWNER = "worker"


def claims_owner():
    """The owner token whose claims never hold the worker: worker.claims_owner, passed on as SW_CLAIMS_OWNER."""
    v = os.environ.get("SW_CLAIMS_OWNER") or ""
    return v if re.fullmatch(r"[a-z0-9-]{1,64}", v) else DEFAULT_OWNER


MAX_BYTES = 256 * 1024
REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
OWNER = re.compile(r"^[a-z0-9-]{1,64}$")
PR_REF = re.compile(r"^#([1-9][0-9]{0,7})$")
BRANCH = re.compile(r"^(?![-/.])(?!.*\.\.)(?!.*//)[A-Za-z0-9._/-]{1,200}(?<![/.])$")
GLOB = re.compile(r"^[A-Za-z0-9._@+=~/*?\[\]!-]{1,300}$")
DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
FORMAT_VERSION = "1"
FORMAT_HEADER = ("# claims-format: 1 | repo | paths: comma-separated globs, ** spans directories, no prose | "
                 "owner: [a-z0-9-]+ | landing: #N and/or a branch | since: YYYY-MM-DD | review-by: YYYY-MM-DD  "
                 "# optional note after the sixth field")
FORMAT_LINE = re.compile(r"^\s*#\s*claims-format:\s*([^\s|#]+)")
HOLD_ID = re.compile(r"^(T[0-9]{14}-[0-9a-f]{6}|B[0-9]{14}-[0-9a-f]{6}:[1-9][0-9]{0,2})$")


class Claim(dict):
    """repo, paths, owner, landing_pr (int or None), landing_branch (str or None), landing (as written),
    since, review_by (datetime.date), line (1-based), comment, key (stable across date edits)."""
    __getattr__ = dict.get


def _segment(seg):
    out, i = "", 0
    while i < len(seg):
        c = seg[i]
        if c == "*":
            out += "[^/]*"
        elif c == "?":
            out += "[^/]"
        elif c == "[":
            j = seg.find("]", i + 2 if seg[i + 1:i + 2] in ("!", "^") else i + 1)
            if j < 0:
                out += re.escape(c)
            else:
                body = seg[i + 1:j]
                neg = body[:1] in ("!", "^")
                body = body[1:] if neg else body
                out += "[" + ("^" if neg else "") + body.replace("\\", "\\\\").replace("/", "") + "]"
                i = j
        else:
            out += re.escape(c)
        i += 1
    return out


def glob_regex(g):
    """A compiled regex for glob `g` (fullmatch against a repo-relative posix path). `**` as a whole segment
    matches zero or more directories (the last one: anything below); a trailing `/` means `/**`. This is
    PurePosixPath.full_match (Python 3.13+) for these globs, written out so Python 3.11 reads it the same."""
    g = g.strip()
    if g.endswith("/"):
        g += "**"
    parts = g.split("/")
    rx = ""
    for k, p in enumerate(parts):
        last = k == len(parts) - 1
        if p == "**":
            rx += ".*" if last else "(?:[^/]+/)*"
        else:
            rx += _segment(p) + ("" if last else "/")
    return re.compile(rx, re.S)


def glob_problem(g):
    """Why `g` is not a valid paths glob, or None."""
    if not g:
        return "an empty glob (two commas, or a trailing comma)"
    if not GLOB.match(g):
        return f"{g[:60]!r} is not a path glob (letters, digits, . _ - / * ? [ ] ! @ + = ~ only; no spaces or prose)"
    if g.startswith("/"):
        return f"{g[:60]!r} is absolute: globs are relative to the repo root"
    segs = g.rstrip("/").split("/")
    if any(s in ("", ".", "..") for s in segs):
        return f"{g[:60]!r} has an empty, '.' or '..' segment"
    try:
        glob_regex(g)
    except re.error as e:
        return f"{g[:60]!r} does not compile ({e})"
    return None


def _date(s):
    if not DATE.match(s):
        return None
    try:
        return datetime.date.fromisoformat(s)
    except ValueError:
        return None


def claim_key(repo, owner, landing, paths):
    """A claim's identity: repo, owner, landing and paths (not the dates or the comment), so extending the
    review-by date keeps a hold on it, and removing or re-scoping the claim releases it."""
    raw = "\x1f".join([repo, owner, " ".join(landing.split()), ",".join(sorted(paths))])
    return f"{repo}:{owner}:" + hashlib.sha256(raw.encode()).hexdigest()[:10]


def parse_line(raw, repos=None):
    """(Claim, None) for a claim line, (None, None) for a blank or comment line, (None, why) when invalid."""
    s = raw.strip()
    if not s or s.startswith("#"):
        return None, None
    fields = s.split("|", 5)
    if len(fields) != 6:
        return None, f"{len(fields)} field(s), not 6 (repo | paths | owner | landing | since | review-by)"
    last, _h, comment = fields[5].partition("#")
    repo, paths_f, owner, landing, since_s, review_s = [f.strip() for f in fields[:5]] + [last.strip()]
    if not REPO.match(repo):
        return None, f"repo {repo[:60]!r} is not a repo name"
    if repos is not None and repo not in repos:
        return None, f"repo {repo!r} is not one of the worker's repos ({', '.join(sorted(repos)) or 'none'})"
    paths = [p.strip() for p in paths_f.split(",")]
    for p in paths:
        why = glob_problem(p)
        if why:
            return None, "paths: " + why
    if not OWNER.match(owner):
        return None, f"owner {owner[:60]!r} is not a token ([a-z0-9-]+, e.g. dev-session)"
    pr, branch = None, None
    toks = landing.split()
    if not toks or len(toks) > 2:
        return None, "landing must be #N and/or a branch name"
    for t in toks:
        m = PR_REF.match(t)
        if m and pr is None:
            pr = int(m.group(1))
        elif not m and branch is None and BRANCH.match(t):
            branch = t
        else:
            return None, f"landing {landing[:80]!r} must be #N and/or one branch name"
    since, review_by = _date(since_s), _date(review_s)
    if since is None:
        return None, f"since {since_s[:40]!r} is not an ISO date (YYYY-MM-DD)"
    if review_by is None:
        return None, f"review-by {review_s[:40]!r} is not an ISO date (YYYY-MM-DD)"
    if review_by < since:
        return None, "review-by is before since"
    return Claim(repo=repo, paths=paths, owner=owner, landing=" ".join(toks), landing_pr=pr, landing_branch=branch,
                 since=since, review_by=review_by, comment=comment.strip(),
                 key=claim_key(repo, owner, landing, paths)), None


def parse(text, repos=None):
    """(claims, invalid): the valid claims, and [(line number, raw line, why)] for each invalid one."""
    claims, invalid = [], []
    for n, raw in enumerate((text or "").splitlines(), 1):
        c, why = parse_line(raw, repos)
        if c is not None:
            c["line"] = n
            claims.append(c)
        elif why:
            invalid.append((n, raw.rstrip()[:300], why))
    return claims, invalid


def format_header(text):
    """(version, line number) of the first `# claims-format: <v>` comment line, or (None, None)."""
    for n, raw in enumerate((text or "").splitlines(), 1):
        m = FORMAT_LINE.match(raw)
        if m:
            return m.group(1), n
    return None, None


def format_problem(version):
    """None when the header is absent or names FORMAT_VERSION, else why (the claims are still read)."""
    if version is None or version == FORMAT_VERSION:
        return None
    return (f"the format header names version {version[:20]!r}; this parser reads version {FORMAT_VERSION} "
            "(the lines are still read as that, failing open per line)")


def load(path, repos=None):
    """{"claims", "invalid", "error", "text", "format", "format_line"}. error: None, or why the file could
    not be read (a missing file too). format: the format header's version, or None. Never raises."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError(f"larger than {MAX_BYTES} bytes")
        text = data.decode("utf-8")
    except (OSError, ValueError) as e:
        return {"claims": [], "invalid": [], "error": f"{path}: {e}"[:300], "text": None, "format": None,
                "format_line": None}
    claims, invalid = parse(text, repos)
    version, line = format_header(text)
    return {"claims": claims, "invalid": invalid, "error": None, "text": text, "format": version,
            "format_line": line}


def matches(claim, path):
    p = path.lstrip("/")
    return any(glob_regex(g).fullmatch(p) for g in claim["paths"])


def matching(claims, repo, files):
    """[(claim, [files it covers])] for the claims in `repo` covering any of `files`."""
    out = []
    for c in claims:
        if c["repo"] != repo:
            continue
        hit = sorted({f for f in files if f and matches(c, f)})
        if hit:
            out.append((c, hit))
    return out


def exempt(claim, base=None, prs=(), self_owner=None):
    """Why `claim` does not hold this work, or None: the agent's own claim, or work based on the claim's
    landing branch or PR (it builds on the claimed work rather than beside it)."""
    self_owner = self_owner or claims_owner()
    if claim["owner"] == self_owner:
        return f"owner {self_owner}"
    if base and claim.get("landing_branch") and base == claim["landing_branch"]:
        return f"based on the landing branch {base}"
    if claim.get("landing_pr") and claim["landing_pr"] in {int(p) for p in prs if p}:
        return f"on or based on the landing PR #{claim['landing_pr']}"
    return None


def blocking(claims, repo, files, base=None, prs=(), self_owner=None):
    """matching() minus the exempt claims."""
    return [(c, hit) for c, hit in matching(claims, repo, files) if not exempt(c, base, prs, self_owner)]


def stale(claim, today=None):
    today = today or datetime.date.today()
    return claim["review_by"] < today


def describe(c):
    return (f"{c['repo']} | {', '.join(c['paths'])} | {c['owner']} | {c['landing']} | {c['since'].isoformat()} | "
            f"{c['review_by'].isoformat()}")


def changes(old, new):
    """What changed between two copies of the file: {"diff": unified diff text (bounded), "removed": removed
    or rewritten claim lines, "others": those not owned by the claims owner (decision D8: the agent edits only its own)}."""
    a, b = (old or "").splitlines(), (new or "").splitlines()
    diff = "\n".join(difflib.unified_diff(a, b, "before", "after", lineterm="", n=0))
    gone = [l for l in a if l.strip() and not l.strip().startswith("#") and l not in set(b)]
    others = []
    for l in gone:
        c, _why = parse_line(l)
        owner = c["owner"] if c else (l.split("|")[2].strip() if l.count("|") >= 2 else "")
        if owner != claims_owner():
            others.append(l)
    return {"diff": diff[:3000], "removed": gone, "others": others}


def open_pr_overlaps(snapshot, files, skip_prs=(), skip_heads=()):
    """C3: [(pr record, [files])] for the open PRs in `snapshot` ([{"number", "author", "head", "files"}]) whose
    changed files meet `files`, leaving out the task's own PR, its base PR and branches it builds on."""
    fs = {f for f in files if f}
    skip = {int(p) for p in skip_prs if p}
    out = []
    for pr in snapshot or []:
        if not isinstance(pr, dict) or pr.get("number") in skip or pr.get("head") in set(skip_heads):
            continue
        hit = sorted(fs & set(pr.get("files") or []))
        if hit:
            out.append((pr, hit))
    return out


def load_snapshot(path):
    """The C3 open-PR snapshot the dispatcher wrote (None when absent or unreadable)."""
    try:
        with open(path, encoding="utf-8") as fh:
            o = json.load(fh)
    except (OSError, ValueError):
        return None
    return o.get("prs") if isinstance(o, dict) and isinstance(o.get("prs"), list) else None


def path_from_env(default=DEFAULT_PATH):
    return os.environ.get("SW_CLAIMS_FILE") or default
