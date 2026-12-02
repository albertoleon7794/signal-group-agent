#!/usr/bin/env python3
"""Seed a first .github/seams/areas.yml (plan A-66): each file's side is the side of the commit that first
added it since --since (the two-team era), split-file globs override that, and directories whose files all
share a side collapse to one glob. Prints YAML to stdout; writes nothing (a dry run by design: the file is
reviewed and lands by a PR on the repo, cleared by both sides).

  tools/seed-areas.py --repo-dir D --since 2026-11-20 --ours-author REGEX [--split split.yml] [--rev REF]

--ours-author matches the commit's author name or email ("Name <email>"); every other author is --other
(default other). Files added before --since, or never added in the range, are left out (they stay
shared until someone maps them). The split file is a list of {path, side[, area]} like areas.yml itself; its
entries come first in the output, in their order."""
import argparse, os, re, subprocess, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "scripts"))
import seamtier  # noqa: E402


def first_adders(repo, since, rev):
    """{path: "Name <email>"} of the commit that first added each file in the range (oldest first)."""
    out = subprocess.run(["git", "-C", repo, "log", "--reverse", "--diff-filter=A", "--name-only", "--no-renames",
                          f"--since={since}", "--format=C %an <%ae>", rev], capture_output=True, text=True,
                         check=True).stdout
    who, res = None, {}
    for ln in out.split("\n"):
        if ln.startswith("C "):
            who = ln[2:]
        elif ln.strip() and who is not None:
            res.setdefault(ln.strip(), who)
    return res


def collapse(sides):
    """[(glob, side)]: a directory whose files (at any depth) all have one side becomes "dir/**"; the
    shallowest such directory wins. Other files are listed one by one."""
    out, done = [], set()
    dirs = sorted({os.path.dirname(p) for p in sides if os.path.dirname(p)}, key=lambda d: (d.count("/"), d))
    for d in dirs:
        if any(d == x or d.startswith(x + "/") for x in done):
            continue
        under = {s for p, s in sides.items() if p.startswith(d + "/")}
        if len(under) == 1:
            out.append((d + "/**", under.pop()))
            done.add(d)
    for p, s in sorted(sides.items()):
        if not any(p.startswith(x + "/") for x in done):
            out.append((p, s))
    return out


def q(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def main(argv=None):
    ap = argparse.ArgumentParser(prog="seed-areas.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo-dir", required=True)
    ap.add_argument("--since", required=True, help="the two-team era start, e.g. 2026-11-20")
    ap.add_argument("--ours-author", required=True, help="regex on 'Name <email>' of our side's commits")
    ap.add_argument("--ours", default="ours")
    ap.add_argument("--other", default="other")
    ap.add_argument("--split", help="a YAML/JSON list of {path, side[, area]} that overrides history")
    ap.add_argument("--rev", default="HEAD")
    a = ap.parse_args(argv)
    ours = re.compile(a.ours_author)
    split = []
    if a.split:
        with open(a.split, encoding="utf-8") as fh:
            split = seamtier.parse_areas(seamtier.load_yaml(fh.read()))
    tree = set(subprocess.run(["git", "-C", a.repo_dir, "ls-tree", "-r", "--name-only", a.rev], capture_output=True,
                              text=True, check=True).stdout.split("\n"))
    sides = {p: (a.ours if ours.search(who) else a.other) for p, who in first_adders(a.repo_dir, a.since, a.rev).items()
             if p in tree and not any(seamtier.match(p, g) for g, _s, _a in split)}
    print(f"# Seeded by tools/seed-areas.py from {a.rev} since {a.since}: review before landing (T2: both sides).")
    print("# First match wins; a path matching nothing is shared.")
    print("areas:")
    for g, s, area in split:
        print(f"  - path: {q(g)}\n    side: {s}" + (f"\n    area: {area}" if area else ""))
    for g, s in collapse(sides):
        print(f"  - path: {q(g)}\n    side: {s}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
