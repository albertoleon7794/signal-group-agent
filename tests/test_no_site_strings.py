"""Regression guard: nothing site-specific (a person, a machine layout, a company's names, a tool credit line) may
sit in a tracked file. Every pattern is built from fragments so this file does not contain the strings it
forbids and does not trip itself. Fast: one `git ls-files` and a read of each text file.

To allow a hit, add it to ALLOW (a path and a regex for the line) with the reason; keep that list short.
"""
import os, re, subprocess, unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _j(*parts):
    return "".join(parts)


# (name, compiled pattern). Case-insensitive unless the pattern says otherwise.
DENY = [
    ("owner's first name", re.compile(_j("bren", "dan"), re.I)),
    ("shared tree path", re.compile(_j("/srv", "/dev"))),
    ("service user's home", re.compile(_j("/home", "/dev", r"\b"))),
    ("shared unix group", re.compile(_j("dev", "share"), re.I)),
    ("the owner's initials", re.compile(_j(r"(?<![a-z])b", "am", r"(?![a-z])|b", "am", r"(?=deploy|bot)"), re.I)),
    ("the original agent's name", re.compile(_j("B", "AM", r"[ _-]?", "Bot"), re.I)),
    ("the original organisation", re.compile(_j(r"\bb", "am", "-", "asml", r"\b|\b", "asml", r"\b"), re.I)),
    ("the old worker abbreviation and branch prefix",
     re.compile(_j(r"(?<![A-Za-z0-9])b", "b", r"(?![A-Za-z0-9])|(?<![A-Za-z0-9])b", "b", "(?=run|build|task|worker|heavy)|",
                   r"(?<![A-Za-z0-9])B", "B_"))),
    ("a time zone abbreviation", re.compile(_j(r"\bP", "ST", r"\b|\bP", "T", r"\b"))),
    ("the original working-tree name", re.compile(_j(r"\bse", r"as\b"), re.I)),
    ("a product name", re.compile(_j("key", "ring"), re.I)),
    ("a personal GitHub account", re.compile(_j("albert", "oleon"), re.I)),
    ("a tool credit line",
     re.compile(_j(r"co-authored-by:[^\n]*(cl", "aude|anthr", "opic)|generated (with|by)\\s+\\[?(cl", "aude|anthr", "opic)|noreply@anthr", "opic"), re.I)),
]

# (path, regex the line must match, why). Anything else that matches DENY fails the test.
ALLOW = [
    ("README.md", re.compile(_j("git clone https://github.com/", "albert", "oleon", r"\d+/signal-group-agent\.git")),
     "the real upstream the quick start clones"),
    ("worker/hooks/block-publish.py", re.compile(r"CREDIT|noreply@|co-authored|generated \(with", re.I),
     "the publish hook's own rule that refuses tool credit lines"),
    ("worker/dispatch.py", re.compile(r"Generated with.*refuses them"),
     "the worker prompt's description of that rule"),
    ("tests/test_no_site_strings.py", re.compile(r"."), "this guard and its fragments"),
]
# Attribution-rule test fixtures: the lines that feed a credit line to the refusal rules and check them.
ALLOW_FIXTURE_DIRS = ("tests/",)
FIXTURE_LINE = re.compile(_j(r"co-authored-by|generated (with|by)|noreply@anthr", "opic"), re.I)


def tracked_files():
    out = subprocess.run(["git", "-C", REPO, "ls-files", "-z"], capture_output=True, check=True).stdout
    return [p for p in out.decode().split("\0") if p]


def read_text(path):
    try:
        with open(os.path.join(REPO, path), encoding="utf-8") as fh:
            return fh.read()
    except (UnicodeDecodeError, OSError):
        return None          # binary or unreadable (a deleted tracked file): nothing to scan


def allowed(path, line, name):
    for apath, rx, _why in ALLOW:
        if apath == path and rx.search(line):
            return True
    return name == "a tool credit line" and path.startswith(ALLOW_FIXTURE_DIRS) and bool(FIXTURE_LINE.search(line))


def scan_text(path, text):
    """[(path, line number, rule name, line)] for every denied pattern not allowed."""
    hits = []
    for n, line in enumerate(text.split("\n"), 1):
        for name, rx in DENY:
            if rx.search(line) and not allowed(path, line, name):
                hits.append((path, n, name, line.strip()[:120]))
    return hits


class NoSiteStrings(unittest.TestCase):
    def test_tracked_files_carry_no_site_specific_strings(self):
        hits = []
        for p in tracked_files():
            hits += [(p, 0, name, "(the file name)") for name, rx in DENY if rx.search(p)]
            t = read_text(p)
            if t is not None:
                hits += scan_text(p, t)
        self.assertEqual(hits, [], "site-specific strings in tracked files (make them generic, or allow them in "
                                   "tests/test_no_site_strings.py with a reason):\n" + "\n".join(
                                       f"  {p}:{n}: {name}: {line}" for p, n, name, line in hits[:40]))

    def test_guard_catches_each_rule(self):
        samples = {
            "owner's first name": _j("the ", "Bren", "dan", " repo"),
            "shared tree path": _j("cd /srv", "/dev/code"),
            "service user's home": _j("/home", "/dev/.local"),
            "shared unix group": _j("group dev", "share"),
            "the owner's initials": _j("the B", "am", " tree"),
            "the original agent's name": _j("B", "AM", " Bot"),
            "the original organisation": _j("b", "am-", "asml"),
            "the old worker abbreviation and branch prefix": _j("git switch b", "b/T1-x"),
            "a time zone abbreviation": _j("09:00 P", "ST"),
            "the original working-tree name": _j("under se", "as"),
            "a product name": _j("the Key", "ring wallet"),
            "a personal GitHub account": _j("github.com/Albert", "oleon1"),
            "a tool credit line": _j("Co-Authored-By: Cl", "aude"),
        }
        self.assertEqual(set(samples), {n for n, _ in DENY} | set(), "every rule needs a sample here")
        for name, text in samples.items():
            got = {h[2] for h in scan_text("some/file.py", text)}
            self.assertIn(name, got, text)

    def test_guard_leaves_ordinary_text_alone(self):
        for name, text in (("the owner's initials", _j("B", "am", "-deploy")), ("the owner's initials", _j("b", "am", "deploy.py")),
                           ("the old worker abbreviation and branch prefix", _j("b", "brun")),
                           ("the old worker abbreviation and branch prefix", _j("B", "B_BUILD_JOBS"))):
            self.assertIn(name, {h[2] for h in scan_text("some/file.py", text)}, text)
        for text in ("an abbreviation, stubbed", "a rubber band", "the wk-build tool", "worker/T1-x", "mac 02:00:00:00:00:01", "PT_BR locale", "the sea and a season", "a mon" + "key ring", "dev server on localhost",
                     "git@github.com:org/repo", "Run claude -p for the task"):
            self.assertEqual(scan_text("some/file.py", text), [], text)

    def test_allowlist_is_small_and_explicit(self):
        self.assertLessEqual(len(ALLOW), 4)
        line = _j("git clone https://github.com/", "albert", "oleon7794/signal-group-agent.git")
        self.assertEqual(scan_text("README.md", line), [])
        self.assertNotEqual(scan_text("docs/OPERATING.md", line), [])      # only the README may carry it
        self.assertNotEqual(scan_text("README.md", _j("github.com/", "albert", "oleon7794/other")), [])


if __name__ == "__main__":
    unittest.main()
