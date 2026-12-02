"""Commit-message hygiene (harness 1130, batch B2; findings 14d, 16, 16b, 24, 31, 32), shared by the worker's
commit-msg hook (worker/githooks/hook runs this file as a script), the publishing hook (block-publish.py,
before a git push and on gh pr create/edit), and the dispatcher (worker/signoff.py: the check before every
pass, before any host-side merge or enqueue, and the same-tree message repair). Stdlib only, no side effects.

A commit message the worker publishes must have:
  - no git comment lines: a line that starts with `#` followed by a space, a tab or nothing, the shape git
    writes its own comments in. That covers the `# Conflicts:` block a conflicted merge leaves when it is
    committed with --no-edit (git keeps comment lines unless the message is cleaned with --cleanup=strip).
    An uncommented `Conflicts:` block (older git) is refused too. `#1234` or `## Heading` are not comment
    shaped and pass (assumption A-B2-1);
  - no line that starts with a git commit header word and a space (tree, parent, author, committer, gpgsig,
    encoding, mergetag): GitHub's merge-queue squash commit is then signed wrongly and the queue ejects the
    pull request (finding 31). The same rule applies to a PR's title and body, which the squash is built
    from;
  - a Signed-off-by: for the committer (the worker) in its final trailer block (the last paragraph, every
    line of which is a trailer), so nothing (a Conflicts block, a note) follows the sign-off (finding 14d);
  - no Signed-off-by: for anyone but the commit's author or committer (finding 32: a hand-typed trailer
    with another address of the owner's; the worker's identity is the only one it may sign off as).

repair_message() is the dispatcher's same-tree message repair (D3): it drops the comment lines and any
Conflicts block, indents a header-word line by two spaces (so it no longer starts with the word; nothing
is deleted), drops Signed-off-by: lines for other identities and the worker's own wherever they are, and
ends the message with one Signed-off-by: line for the worker in the final trailer block.

Run as a script, it is the commit-msg hook's check (see main())."""
import os, re, sys

HEADER_WORDS = ("tree", "parent", "author", "committer", "gpgsig", "encoding", "mergetag")
HEADER_LINE = re.compile(r"^(?:%s) " % "|".join(HEADER_WORDS))
COMMENT_LINE = re.compile(r"^#(?:[ \t]|$)")
CONFLICTS_LINE = re.compile(r"^#?[ \t]*Conflicts:[ \t]*$")
SIGNOFF_LINE = re.compile(r"^Signed-off-by:[ \t]*(.*?)[ \t]*$", re.I)
TRAILER_LINE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*:[ \t]*\S")
CHERRY_LINE = re.compile(r"^\(cherry picked from commit [0-9a-f]{7,64}\)$")
SCISSORS = re.compile(r"^# -+ >8 -+$")
# The template git adds when it opens an editor (LANG=C): it says which cleanup the commit will use.
TEMPLATE_STRIP = "with '#' will be ignored"
TEMPLATE_KEPT = "with '#' will be kept"


def email_of(ident):
    m = re.search(r"<([^<>\s]+@[^<>\s]+)>\s*$", ident or "")
    return m.group(1).lower() if m else ""


def _lines(text):
    return (text or "").replace("\r\n", "\n").split("\n")


def whitespace(text):
    """git's whitespace cleanup: trailing spaces off every line, runs of blank lines collapsed to one, no
    leading or trailing blank lines; '' or text ending in one newline."""
    out = []
    for line in _lines(text):
        line = line.rstrip()
        if not line and (not out or not out[-1]):
            continue
        out.append(line)
    while out and not out[-1]:
        out.pop()
    return "\n".join(out) + "\n" if out else ""


def strip(text):
    """git's strip cleanup: lines starting with '#' dropped, then the whitespace cleanup."""
    return whitespace("\n".join(line for line in _lines(text) if not line.startswith("#")))


def scissors(text):
    """git's scissors cleanup (when the message is edited): everything from the scissors line on is cut."""
    keep = []
    for line in _lines(text):
        if SCISSORS.match(line):
            break
        keep.append(line)
    return whitespace("\n".join(keep))


def cleanup_mode(argv, config_value, raw):
    """The cleanup git will apply to `raw` (the commit-msg hook sees the message before it): the last
    --cleanup on the committing git's command line, else commit.cleanup, else git's default (strip when an
    editor was opened, which the template it adds says, else whitespace)."""
    mode = ""
    args = list(argv or [])
    for i, a in enumerate(args):
        if a.startswith("--cleanup="):
            mode = a.split("=", 1)[1]
        elif a == "--cleanup" and i + 1 < len(args):
            mode = args[i + 1]
    mode = (mode or config_value or "default").strip().lower()
    if mode in ("strip", "whitespace", "verbatim", "scissors"):
        return mode
    if TEMPLATE_STRIP in (raw or ""):
        return "strip"
    if any(SCISSORS.match(line) for line in _lines(raw)):
        return "scissors"
    return "whitespace"


def cleaned(raw, mode):
    return {"strip": strip, "scissors": scissors, "verbatim": lambda t: t or ""}.get(mode, whitespace)(raw)


def paragraphs(text):
    paras, cur = [], []
    for line in _lines(text):
        if line.strip():
            cur.append(line)
        elif cur:
            paras.append(cur)
            cur = []
    if cur:
        paras.append(cur)
    return paras


def is_trailer_block(lines):
    """Every line a trailer (`Token: value`), a continuation (leading whitespace) or git's cherry-pick
    note, and the first one a trailer."""
    if not lines or not TRAILER_LINE.match(lines[0]):
        return False
    return all(TRAILER_LINE.match(x) or x[:1] in (" ", "\t") or CHERRY_LINE.match(x) for x in lines)


def final_trailers(text):
    """The final trailer block's lines, or [] when the last paragraph is not one (or is the subject)."""
    paras = paragraphs(text)
    if len(paras) < 2 or not is_trailer_block(paras[-1]):
        return []
    return paras[-1]


def signoffs(text):
    """The Signed-off-by: values anywhere in the message."""
    return [m.group(1) for m in (SIGNOFF_LINE.match(x) for x in _lines(text)) if m]


def header_lines(text):
    return [x for x in _lines(text) if HEADER_LINE.match(x)]


def problems(text, own_email, allowed_emails=()):
    """What is wrong with a final commit message, as short phrases ([] when it is fine). The missing
    Signed-off-by: itself is the sign-off check's (signoff.has_signoff, the hook's own line); this reports
    a sign-off that is present but not in the final trailer block."""
    own = (own_email or "").lower()
    allowed = {e.lower() for e in allowed_emails if e} | ({own} if own else set())
    out = []
    lines = _lines(text)
    if any(CONFLICTS_LINE.match(x) for x in lines):
        out.append("a 'Conflicts:' block (git's note from a conflicted merge, kept by --no-edit)")
    comments = [x for x in lines if COMMENT_LINE.match(x) and not CONFLICTS_LINE.match(x)]
    if comments:
        out.append(f"{len(comments)} line(s) starting with '#' (git comment lines), e.g. {comments[0][:60]!r}")
    heads = header_lines(text)
    if heads:
        out.append(f"a line starting with a git header word ({heads[0][:60]!r}): GitHub's merge-queue squash "
                   "is then signed wrongly and the queue ejects the pull request")
    sos = signoffs(text)
    others = sorted({email_of(v) or v.strip().lower() for v in sos} - allowed - {""})
    if others:
        out.append("a Signed-off-by: for " + ", ".join(others) + ", not the commit's author or committer "
                   "(the worker signs off only as itself: git commit -s, never a typed trailer)")
    if own and any(email_of(v) == own for v in sos) and \
            not any(email_of(m.group(1)) == own for m in (SIGNOFF_LINE.match(x) for x in final_trailers(text)) if m):
        out.append("its Signed-off-by: is not in the final trailer block (something follows it)")
    return out


def text_problems(text):
    """A PR title or body: only the header-word rule applies (the squash commit is built from them)."""
    heads = header_lines(text)
    return [f"a line starting with a git header word ({heads[0][:60]!r})"] if heads else []


def repair_message(text, ident, allowed_emails=()):
    """The message with every fault problems() reports fixed, for the same-tree repair: comment lines and
    Conflicts blocks dropped, header-word lines indented by two spaces, foreign and misplaced sign-offs
    dropped, and `Signed-off-by: <ident>` as the last line of the final trailer block."""
    own = email_of(ident)
    allowed = {e.lower() for e in allowed_emails if e} - {own}
    out, in_conflicts = [], False
    for line in _lines(text):
        if CONFLICTS_LINE.match(line):
            in_conflicts = True
            continue
        if in_conflicts and (line[:1] in ("\t", " ") or COMMENT_LINE.match(line)):
            continue
        in_conflicts = False
        if COMMENT_LINE.match(line):
            continue
        m = SIGNOFF_LINE.match(line)
        if m and email_of(m.group(1)) not in allowed:
            continue                                    # the worker's own is re-added at the end
        if HEADER_LINE.match(line):
            line = "  " + line
        out.append(line)
    body = whitespace("\n".join(out)).rstrip("\n")
    sign = f"Signed-off-by: {ident.strip()}"
    if not body:
        return sign + "\n"
    paras = paragraphs(body)
    if len(paras) >= 2 and is_trailer_block(paras[-1]):
        return body + "\n" + sign + "\n"
    return body + "\n\n" + sign + "\n"


def _parent_argv(ppid):
    try:
        with open(f"/proc/{int(ppid)}/cmdline", "rb") as fh:
            return [a.decode("utf-8", "replace") for a in fh.read().split(b"\0") if a]
    except (OSError, ValueError):
        return []


def main(argv):
    """commit-msg <message file> <want ident> <git's pid> <commit.cleanup>: exit 1 (and say why) when the
    message git is about to record (after the cleanup it will apply) has a fault problems() reports."""
    if len(argv) < 3 or argv[0] != "commit-msg":
        print("usage: msgcheck.py commit-msg <file> <ident> [<git pid>] [<commit.cleanup>]", file=sys.stderr)
        return 2
    path, want = argv[1], argv[2]
    ppid = argv[3] if len(argv) > 3 else ""
    cfg = argv[4] if len(argv) > 4 else ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except OSError as e:
        print(f"commit refused (worker commit-msg hook): cannot read the message ({e})", file=sys.stderr)
        return 1
    mode = cleanup_mode(_parent_argv(ppid) if ppid else [], cfg, raw)
    final = cleaned(raw, mode)
    author = os.environ.get("GIT_AUTHOR_EMAIL") or ""
    found = problems(final, email_of(want), [author])
    if not found:
        return 0
    print("commit refused (worker commit-msg hook): the message git would record has "
          + "; ".join(found) + ".\n"
          "Write the message to a file without '#' lines and commit it cleaned, with your own sign-off last:\n"
          "  git commit -S -s -F \"$TMPDIR/msg\" --cleanup=strip      (a conflicted merge too: never --no-edit)\n"
          "Never type a Signed-off-by: line yourself (-s writes the right one), and never start a line with "
          + ", ".join(HEADER_WORDS) + " followed by a space.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
