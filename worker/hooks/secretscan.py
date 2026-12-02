"""Secret scan of outgoing commits, shared by the publishing hook (block-publish.py, before a worker's
git push) and the dispatcher (before it pushes a keep/ ref). Stdlib only, no side effects.

It reads the added lines of every commit a push would publish (`git log -p <src> --not --remotes`: on
the pushed ref, on no remote yet) and reports:
  - well-known token shapes: GitHub (ghp_/gho_/ghu_/ghs_/ghr_, github_pat_), AWS access key ids
    (AKIA/ASIA), Slack (xox[baprs]-), Google API keys (AIza), private key blocks, Anthropic (sk-ant-)
    and OpenAI (sk-) keys;
  - a high-entropy value assigned to a name like token, secret, password or api_key (conservative:
    20+ characters, letters and digits, more than 4.2 bits of entropy per character, so hex shas and
    ordinary words never count);
  - an added (or renamed-to) file that usually holds a secret: .env (not .env.example and similar),
    *.pem, *.key, *.p12, *.pfx, *.ppk, id_rsa/id_dsa/id_ecdsa/id_ed25519, .netrc, .pgpass,
    credentials.json.
A finding never carries the secret itself: only its first 4 characters and an ellipsis (mask()).

drop_on_remotes() then removes findings whose content a remote-tracking ref already has (the dispatcher's
keep/ backups, finding 29: a snapshot of a worktree stopped mid-merge holds the base branch's files).

Reviewed allowlist for test fixtures (harness 1130 fix-ups, the agent's report item 9; worker.secret_allowlist,
passed to the push guard as SW_SECRET_ALLOWLIST): a list of rules {"name", "paths": [globs], "pattern": regex,
"why"}. A finding is allowed only when (1) its kind is a high-entropy assignment (the heuristic): a well-known
token shape (GitHub, AWS, Slack, Google, Anthropic, OpenAI), a private key block or a secret file is NEVER
allowed, (2) its path matches one of the rule's globs (`**` spans directories, `*` and `?` stay within one), and
(3) the added line itself matches the rule's pattern (for example a variable named like a per-run generated test
key). Anything else still blocks, and every refusal names path:line, the scanner rule that fired (rule_id()) and,
when an allowlist rule covers the path but not the line, which rule and pattern, so the fix takes one round.
Allowed findings are returned separately for the audit log; they are never silent.

Optional: when a `gitleaks` binary is on PATH, gitleaks() also runs it over exactly the same range
(--redact). A hit from either scanner blocks; a gitleaks that fails to run is logged and ignored, and
the stdlib result stands alone.
"""
import json, math, os, re, shutil, subprocess, tempfile
from collections import Counter

MAX_COMMITS = 500
TIMEOUT = 20

TOKENS = [   # (kind, pattern); the first pattern that matches at a position wins
    ("Anthropic API key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("OpenAI API key", re.compile(r"(?<![A-Za-z0-9_\-])sk-(?!ant-)(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}")),
    ("GitHub token", re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("AWS access key id", re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Z0-9])")),
    ("Slack token", re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("Google API key", re.compile(r"(?<![A-Za-z0-9_\-])AIza[0-9A-Za-z_\-]{35}")),
    ("private key block", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")),
]
ASSIGN = re.compile(r"(?i)(?<![A-Za-z0-9])([A-Za-z0-9_.\-]*(?:token|secret|passw(?:or)?d|api[_\-]?key|"
                    r"access[_\-]?key|private[_\-]?key)[A-Za-z0-9_.\-]*)[\"']?\s*(?::=|=>|[:=])\s*"
                    r"[\"'`]?([A-Za-z0-9+/_\-.=]{20,})[\"'`]?")
PLACEHOLDER = re.compile(r"(?i)x{4,}|example|placeholder|changeme|your[_\-]|dummy|redacted|<|\*{3,}")
SECRET_FILES = {".env", ".netrc", ".pgpass", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "credentials.json"}
SECRET_EXT = (".pem", ".key", ".p12", ".pfx", ".ppk")
ENV_OK = (".example", ".sample", ".template", ".dist", ".defaults")


ALLOWABLE_PREFIX = "high-entropy value for "   # the only finding kind an allowlist rule may cover
TOKEN_KINDS = {kind for kind, _rx in TOKENS}
RULES_MAX = 20


def rule_id(kind):
    """The scanner rule behind a finding kind, for refusals: token:<shape>, assign-entropy, secret-file, gitleaks."""
    kind = str(kind or "")
    if kind in TOKEN_KINDS:
        return "token:" + re.sub(r"[^a-z0-9]+", "-", kind.lower()).strip("-")
    if kind.startswith(ALLOWABLE_PREFIX):
        return "assign-entropy"
    if kind.startswith("added "):
        return "secret-file"
    if kind.startswith("gitleaks"):
        return "gitleaks"
    return "other"


def glob_rx(g):
    """A path glob as a regex: `**/` any directories (or none), `**` anything, `*` and `?` within one name."""
    out, i = "", 0
    while i < len(g):
        if g.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif g.startswith("**", i):
            out, i = out + ".*", i + 2
        elif g[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif g[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(g[i]), i + 1
    return re.compile(r"\A" + out + r"\Z")


def rule_problem(r):
    """None when `r` is a usable allowlist rule, else why not (workercfg rejects the config entry with it)."""
    if not isinstance(r, dict) or set(r) - {"name", "paths", "pattern", "why"}:
        return "a rule is {\"name\", \"paths\": [globs], \"pattern\": regex, \"why\"} and nothing else"
    if not (isinstance(r.get("name"), str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", r["name"])):
        return "name: a short token [a-z0-9-]"
    if not (isinstance(r.get("why"), str) and r["why"].strip()):
        return f"{r['name']}: why: the reviewed reason is required"
    paths = r.get("paths")
    if not (isinstance(paths, list) and 1 <= len(paths) <= 20):
        return f"{r['name']}: paths: a list of 1 to 20 globs"
    for g in paths:
        if not (isinstance(g, str) and re.fullmatch(r"[A-Za-z0-9._@+=~/*?-]{1,200}", g)) or g.startswith("/") \
                or ".." in g.split("/"):
            return f"{r['name']}: path glob {str(g)[:60]!r} is not a repo-relative glob"
        if not re.search(r"[A-Za-z0-9]", g.replace("**", "").replace("*", "")):
            return f"{r['name']}: path glob {g!r} matches everything; name the test directories or file patterns"
    pat = r.get("pattern")
    if not (isinstance(pat, str) and 0 < len(pat) <= 300):
        return f"{r['name']}: pattern: a regex of at most 300 characters"
    try:
        rx = re.compile(pat)
    except re.error as e:
        return f"{r['name']}: pattern does not compile ({e})"
    if rx.search("") or rx.search("token = abcdefghijklmnopqrstuvwxyz0123456789"):
        return f"{r['name']}: pattern is too broad (it matches an empty line or a plain token assignment)"
    return None


def compile_rules(rules):
    """[(name, [glob regexes], pattern regex)] for the usable rules in `rules` (others are dropped)."""
    out = []
    for r in (rules or [])[:RULES_MAX] if isinstance(rules, list) else []:
        if rule_problem(r) is None:
            out.append((r["name"], [glob_rx(g) for g in r["paths"]], re.compile(r["pattern"])))
    return out


def rules_from_env(env=None):
    """The compiled rules from SW_SECRET_ALLOWLIST (JSON; unset or unreadable = none)."""
    raw = (os.environ if env is None else env).get("SW_SECRET_ALLOWLIST") or ""
    try:
        return compile_rules(json.loads(raw)) if raw else []
    except ValueError:
        return []


def allowed_by(rules, path, kind, line_text):
    """The name of the rule that allows this finding, or None (never for a non-allowable kind)."""
    if not rules or not str(kind).startswith(ALLOWABLE_PREFIX) or line_text is None:
        return None
    for name, globs, rx in rules:
        if any(g.match(path or "") for g in globs) and rx.search(line_text):
            return name
    return None


def allow_hints(rules, findings, raw_rules=None):
    """One line per refused finding an allowlist rule could have covered: which rule covers its path and the
    pattern the line must match, or that no rule covers that path. Empty when no rules are configured."""
    if not rules:
        return []
    pats = {r.get("name"): r.get("pattern") for r in raw_rules or [] if isinstance(r, dict)}
    out = []
    for _c, path, line, kind, _m in findings:
        where = f"{path}:{line}" if line else path
        if not str(kind).startswith(ALLOWABLE_PREFIX):
            out.append(f"{where}: rule {rule_id(kind)} is never allowlisted (a real-looking secret shape)")
            continue
        names = [n for n, globs, _rx in rules if any(g.match(path or "") for g in globs)]
        if names:
            out.append(f"{where}: allowlist rule {names[0]} covers this path, but the line does not match its "
                       f"pattern" + (f" {pats[names[0]]}" if pats.get(names[0]) else "")
                       + "; rename the value per that convention, or move it to a fixture")
        else:
            out.append(f"{where}: no allowlist rule covers this path (worker.secret_allowlist lists the test paths)")
    return out


def mask(s):
    return s[:4] + "…"


def entropy(s):
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values()) if n else 0.0


def secret_file(path):
    """The kind of file `path` names when it usually holds a secret, else None."""
    b = os.path.basename(path)
    if b == ".env" or (b.startswith(".env.") and not b.endswith(ENV_OK)):
        return "environment file"
    if b in SECRET_FILES:
        return "credentials file"
    if b.lower().endswith(SECRET_EXT):
        return "key or certificate file"
    return None


def scan_line(text):
    """[(kind, masked)] for one added line."""
    found, taken = [], []
    for kind, rx in TOKENS:
        for m in rx.finditer(text):
            if any(a < m.end() and m.start() < b for a, b in taken):
                continue
            taken.append((m.start(), m.end()))
            found.append((kind, mask(m.group(0))))
    for m in ASSIGN.finditer(text):
        v = m.group(2)
        if any(a < m.end(2) and m.start(2) < b for a, b in taken) or PLACEHOLDER.search(v):
            continue
        if re.search(r"[A-Za-z]", v) and re.search(r"[0-9]", v) and entropy(v) > 4.2:
            found.append((f"high-entropy value for {m.group(1)[:40]}", mask(v)))
    return found


def _path(rest):
    """The b/ side of a `diff --git a/X b/Y` line, or of `+++ b/Y`."""
    if rest.startswith('"'):
        rest = rest.strip('"')
    return rest[2:] if rest[:2] == "b/" else rest


def scan_patch(text, allow=None, allowed=None):
    """Findings [(commit, path, line or None, kind, masked)] in `git log -p` output made with
    --format=commit %H. With compiled allowlist rules `allow`, a finding a rule allows goes to the list
    `allowed` (as (finding, rule name)) instead."""
    out, commit, path, line = [], "", "", 0
    for raw in text.split("\n"):
        if raw.startswith("commit ") and len(raw) >= 47 and re.fullmatch(r"commit [0-9a-f]{40,64}", raw):
            commit, path = raw[7:], ""
            continue
        if raw.startswith("diff --git "):
            m = re.search(r' "?(b/.*?)"?$', raw)
            path = _path(m.group(1)) if m else ""
            continue
        if raw.startswith(("new file mode", "rename to ")):
            if raw.startswith("rename to "):
                path = raw[len("rename to "):].strip('"')
            kind = secret_file(path)
            if kind:
                out.append((commit, path, None, f"added {kind}", None))
            continue
        if raw.startswith("+++ "):
            if raw[4:] != "/dev/null":
                path = _path(raw[4:])
            continue
        if raw.startswith("@@"):
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", raw)
            line = int(m.group(1)) if m else 0
            continue
        if raw.startswith("+"):
            for kind, masked in scan_line(raw[1:]):
                f = (commit, path, line, kind, masked)
                name = allowed_by(allow, path, kind, raw[1:]) if allow else None
                if name and allowed is not None:
                    allowed.append((f, name))
                elif not name:
                    out.append(f)
            line += 1
        elif raw.startswith(" "):
            line += 1
    return out


def scan(cwd, srcs, exclude=("--remotes",), git_args=(), allow=None, allowed=None):
    """Findings for the commits on `srcs` and not on `exclude` (default: on no remote-tracking ref).
    `git_args` go before the subcommand (the dispatcher's safe.directory settings). `allow`/`allowed`: the
    compiled allowlist and the list that collects what it allowed (scan_patch). Raises OSError /
    RuntimeError when git cannot list them (callers fail closed)."""
    found = []
    for src in srcs:
        r = subprocess.run(["git", *git_args, "-C", cwd, "-c", "core.quotepath=false", "log", "-n", str(MAX_COMMITS), "-p",
                            "--no-color", "--no-ext-diff", "--no-textconv", "--format=commit %H", src,
                            "--not", *exclude, "--"], capture_output=True, text=True, errors="replace",
                           timeout=TIMEOUT, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            raise RuntimeError(f"git log -p {src} --not {' '.join(exclude)}: {(r.stderr or '').strip()[:200]}")
        found += scan_patch(r.stdout, allow, allowed)
    seen, uniq = set(), []
    for f in found:
        if f not in seen:
            seen.add(f)
            uniq.append(f)
    return uniq


MAX_REFS = 400          # remote-tracking refs compared in drop_on_remotes()
MAX_BLOBS = 40          # distinct remote file versions read there for a line comparison
MAX_BLOB_BYTES = 4 << 20


def _git(cwd, git_args, args, inp=None):
    r = subprocess.run(["git", *git_args, "-C", cwd, *args], input=inp, capture_output=True, timeout=TIMEOUT,
                       stdin=None if inp is not None else subprocess.DEVNULL)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])}: {r.stderr.decode(errors='replace').strip()[:200]}")
    return r.stdout


def _blob_ids(cwd, git_args, specs):
    """{spec: blob sha or None} for `<rev>:<path>` specs, in one git cat-file --batch-check."""
    if not specs:
        return {}
    out = _git(cwd, git_args, ["cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
               inp="".join(s + "\n" for s in specs).encode()).decode(errors="replace").split("\n")
    res = {}
    for spec, line in zip(specs, out):
        parts = line.split()
        res[spec] = parts[0] if len(parts) == 3 and parts[1] == "blob" and int(parts[2]) <= MAX_BLOB_BYTES else None
    return res


def drop_on_remotes(cwd, findings, git_args=()):
    """(kept, dropped): findings whose content is already on a remote-tracking ref are dropped, because a
    push cannot leak what the remote already has (finding 29: a kept worktree's snapshot staged the base
    branch's test fixture). A finding is dropped when the same path on some remote-tracking ref has the
    identical file, or (for a line finding) a file with that exact line. Findings without a commit and path
    (a gitleaks report it could not read) are always kept. Raises RuntimeError / OSError when git cannot
    answer (callers then keep every finding)."""
    if not findings:
        return list(findings), []
    refs = [r for r in _git(cwd, git_args, ["for-each-ref", "--format=%(objectname)", "refs/remotes"])
            .decode().split() if r]
    refs = list(dict.fromkeys(refs))[:MAX_REFS]
    todo = [f for f in findings if f[0] and f[1] and not f[1].startswith("(")]
    paths = sorted({f[1] for f in todo})
    specs = [f"{f[0]}:{f[1]}" for f in todo] + [f"{r}:{p}" for p in paths for r in refs]
    ids = _blob_ids(cwd, git_args, list(dict.fromkeys(specs)))
    texts = {}

    def lines_of(blob):
        if blob not in texts:
            texts[blob] = _git(cwd, git_args, ["cat-file", "blob", blob]).decode(errors="replace").split("\n") \
                if len(texts) < MAX_BLOBS else None
        return texts[blob]

    kept, dropped = [], []
    for f in findings:
        commit, path, line = f[0], f[1], f[2]
        ours = ids.get(f"{commit}:{path}") if f in todo else None
        theirs = {ids.get(f"{r}:{path}") for r in refs} - {None}
        known = bool(ours) and ours in theirs
        if not known and ours and isinstance(line, int) and line > 0 and theirs:
            mine = lines_of(ours)
            text = mine[line - 1] if mine and line <= len(mine) else None
            if text and text.strip():
                known = any(text in (lines_of(b) or ()) for b in sorted(theirs))
        (dropped if known else kept).append(f)
    return kept, dropped


def drop_allowed_gitleaks(extra, allowed):
    """gitleaks findings at the same commit, path and line as a stdlib finding the allowlist allowed are the
    same value seen twice: drop them (gitleaks redacts the line, so it cannot be checked on its own)."""
    spots = {(f[0], f[1], f[2]) for f, _n in allowed or []}
    return [f for f in extra if (f[0], f[1], f[2]) not in spots]


def describe(findings, limit=10):
    """One line per finding, never the secret: path:line (kind, first 4 characters…) in commit abc123."""
    lines = []
    for commit, path, line, kind, masked in findings[:limit]:
        where = f"{path}:{line}" if line else path
        lines.append(f"{where} ({kind}{', ' + masked if masked else ''}; rule {rule_id(kind)})"
                     + (f" in commit {commit[:12]}" if commit else ""))
    if len(findings) > limit:
        lines.append(f"... and {len(findings) - limit} more")
    return "; ".join(lines)


GITLEAKS_HIT = 99        # --exit-code for "leaks found", so a crash (gitleaks exits 1 on a fatal error) is not one


def gitleaks(cwd, srcs, exclude=("--remotes",), binary=None):
    """Optional second scanner: gitleaks (MIT, local, no network), when it is on PATH, over exactly the
    outgoing range (`gitleaks git <cwd> --log-opts "<src> --not --remotes" --redact`). Returns
    (findings, error): findings as scan() gives them, without the secret (gitleaks redacts it and only
    its rule id is kept); error is a line to log when gitleaks is missing or could not run, and then
    the stdlib result stands alone. A crash never blocks."""
    exe = binary or shutil.which("gitleaks")
    if not exe:
        return [], None
    found = []
    for src in srcs:
        fd, report = tempfile.mkstemp(prefix="gitleaks-", suffix=".json")
        os.close(fd)
        try:
            try:
                r = subprocess.run([exe, "git", cwd, "--log-opts", " ".join([src, "--not", *exclude]), "--redact",
                                    "--no-banner", "--exit-code", str(GITLEAKS_HIT), "--report-format", "json",
                                    "--report-path", report], capture_output=True, text=True, errors="replace",
                                   timeout=TIMEOUT * 3, stdin=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError) as e:
                return found, f"gitleaks did not run ({e})"
            if r.returncode == 0:
                continue
            if r.returncode != GITLEAKS_HIT:
                return found, f"gitleaks exited {r.returncode}: {(r.stderr or r.stdout).strip()[-200:]}"
            try:
                with open(report, encoding="utf-8") as fh:
                    items = json.load(fh)
            except (OSError, ValueError):
                items = None
            if not isinstance(items, list) or not items:
                found.append(("", "(gitleaks report unreadable)", None, "gitleaks finding", None))
                continue
            for it in items:
                if isinstance(it, dict):
                    found.append((str(it.get("Commit") or ""), str(it.get("File") or "?"),
                                  it.get("StartLine") if isinstance(it.get("StartLine"), int) else None,
                                  f"gitleaks {str(it.get('RuleID') or 'finding')[:60]}", None))
        finally:
            try:
                os.unlink(report)
            except OSError:
                pass
    return found, None
