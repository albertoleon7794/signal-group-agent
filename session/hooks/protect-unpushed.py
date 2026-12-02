#!/usr/bin/env python3
"""Deletion guardrail: a Claude Code PreToolUse hook (Bash, Monitor, Write, Edit, NotebookEdit).

Policy: the agent must not delete or destroy substantive content under the protected roots
that has not been pushed to a remote, without the owner's approval.

Substantive (unpushed) content, per git repository found under a protected root:
  untracked non-ignored files; tracked files with staged or unstaged changes; commits no
  remote-tracking branch contains; stashes; local branches with no upstream or ahead of it.
Every file under a protected root that is not inside a git repository is substantive.
Gitignored content (build output, node_modules, caches) is not.

The hook is deterministic and fails closed: when it cannot work out what a destructive
command would touch (variables, unmatched constructs, xargs, inline interpreter code that
does file operations), it denies and says how to ask the owner. Commands that destroy
nothing (no rm/mv/cp/git-history/overwrite and no interpreter file operations) pass.

Decision output follows the hook contract: on deny it prints
{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
"permissionDecisionReason": ...}} and exits 0; on allow it prints nothing, so the normal
permission rules still apply (a hook "allow" would not bypass deny rules anyway, and staying
silent avoids auto-approving anything). Every decision is appended to guard.log.

Environment (all optional, for tests and second installs):
  SIGNAL_AGENT_HOME      agent home with config.json and messages.jsonl (~/.signal-agent)
  SIGNAL_AGENT_DATA      the agent's writable data dir, a sibling of the home ($SIGNAL_AGENT_HOME-data)
  SAS_PROTECT_ROOTS      colon-separated protected roots (<work dir>:$SIGNAL_AGENT_HOME:<data dir>)
  SAS_HIDE_ROOTS         colon-separated folders hidden from git run by the guard (config.json hide_paths; default none)
  SAS_WRITABLE_ROOTS     roots whose scripts are scanned before running (work_dir, <data dir>)
  SAS_STATE_DIR          trusted state + guard.log (~/.local/state/signal-agent-session)
  SAS_REQUEST_DIR        untrusted request files (<data dir>/approval-requests)
  SAS_APPROVAL_TTL_HOURS approval lifetime after the ask (24)
  SAS_GIT_SANDBOX        1 (default): run git under bwrap read-only, no network, $HOME hidden
  SAS_GIT_SAFE_DIRS      colon-separated repos git may treat as safe.directory although another
                         user owns them (the development worker's configured repos)
  SAS_TMPDIR             the session's $TMPDIR as its shell sees it (default: this hook's own TMPDIR)
  SAS_SCRATCH_ROOTS      colon-separated scratch folders of the task, free to write and delete in.
                         Free roots ($TMPDIR and the scratch roots) must be existing directories that
                         neither are nor contain a protected root, $HOME or /. Writes and deletes whose
                         target, fully resolved (no symlink escape), lies inside one are never blocked.
                         `$TMPDIR`, `${TMPDIR}` and `$HOME` are expanded when the command does not
                         set them, as are variables the command itself sets earlier, at top level and
                         standalone, to a static path or to `$(mktemp ...)`; a `..` after any expanded
                         variable makes the word unknown.
  SAS_TASK_WORKTREE, SAS_TASK_BRANCH
                         the development worker's own task: its worktree (under <work_dir>/.wk-worktrees/)
                         and its worker/ branch. Only there, and only while that branch is checked out,
                         may the worker tidy its own unpushed history without the owner: git commit
                         --amend, git reset --soft, a non-interactive git rebase (or -i with
                         GIT_SEQUENCE_EDITOR=true / :, for --autosquash; never --exec), and git push
                         --force-with-lease. The reflog keeps the old commits. Everywhere else, and
                         for every other command, the rules are unchanged.

  SAS_CREATED_LEDGER     the development worker's per-task ledger of the files it created (a JSON-lines
                         file in the dispatcher's state dir, which the worker cannot read or write). When
                         set, this hook records, before a tool runs, the files a Write, a NotebookEdit or a
                         shell command (a `>`/`>>` redirection, touch, mkdir, tee, cp/mv/install/ln's
                         destination) would create that do not exist yet ("pending"); run again as a
                         PostToolUse hook, it confirms each one that now exists, is owned by this user and
                         is new, by its device and inode. Deleting or overwriting a confirmed file at the
                         same path, with the same inode, is then never blocked: the worker may tidy up what
                         it made in this task, and nothing else. A directory it created is deletable only
                         when everything inside is too. Unset (the agent's own session), nothing changes.
                         Package managers (2026-11-29): npm, pnpm, yarn or bun run in the task's own worktree
                         (SAS_TASK_WORKTREE) record node_modules, .yarn and the lockfiles they may create
                         there; a confirmed node_modules or .yarn is a "tree": it, and anything inside it,
                         is the task's own to delete (it was created by this task, so everything in it came
                         after). Never outside the task's worktree, never a tree that existed before.

Scripts run with an interpreter are inspected only when the agent could have written them: a file
under a writable root that is not installed dependency code (inside node_modules/) and not a
tracked, unmodified file whose last change is on a remote (the repository's own scripts, already
reviewed upstream). JavaScript and TypeScript are read with their own rules: template literals,
`delete` and `.remove(` are ordinary code there, while fs writes and deletes, child processes,
eval and the like still count.
"""
import fnmatch, glob, hashlib, json, os, re, shlex, shutil, subprocess, sys, time
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))   # not agent-writable
import approval  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), "scripts"))   # the deployed checkout's scripts/ (not agent-writable)
import branchprefix  # noqa: E402

HOME = os.path.expanduser("~")
AGENT_HOME = approval.agent_home()
STATE_DIR = os.path.expanduser(os.environ.get("SAS_STATE_DIR", "~/.local/state/signal-agent-session"))
WORK_DIR_DEFAULT = os.path.expanduser("~/signal-agent-work")


def _roots(var, default):
    raw = os.environ.get(var)
    parts = raw.split(":") if raw else default
    return [os.path.realpath(os.path.expanduser(p)) for p in parts if p]


PROTECT_ROOTS = _roots("SAS_PROTECT_ROOTS", [WORK_DIR_DEFAULT, AGENT_HOME, approval.agent_data()])
WRITABLE_ROOTS = _roots("SAS_WRITABLE_ROOTS", [WORK_DIR_DEFAULT, approval.agent_data(), approval.request_dir()])

# Thresholds for Write/Edit/NotebookEdit on files that hold unpushed content.
EDIT_MAX_DROPPED = 8          # Edit: more than 8 non-blank lines of old_string missing from new_string
WRITE_MIN_LOST = 3            # Write: at least 3 non-blank lines lost ...
WRITE_LOST_FRAC = 0.5         # ... and at least half of the file's non-blank lines
WRITE_MAX_LOST = 20           # Write: or more than 20 non-blank lines lost, whatever the fraction
WALK_BUDGET = 50000           # directory entries inspected per decision before giving up (deny)
GIT_TIMEOUT = 20
TASK_WORKTREE = os.environ.get("SAS_TASK_WORKTREE") or ""


def _under(p, root):
    return p == root or p.startswith(root.rstrip("/") + "/")


def _free_root(d):
    """The real path of a usable free root, or None."""
    if not d or not os.path.isabs(d):
        return None
    r = os.path.realpath(d)
    if r == "/" or not os.path.isdir(r) or r.count("/") < 2:
        return None
    if _under(os.path.realpath(HOME), r) or any(_under(pr, r) for pr in PROTECT_ROOTS):
        return None
    return r


TMPDIR_RAW = os.environ.get("SAS_TMPDIR") or os.environ.get("TMPDIR") or ""
TMPDIR_REAL = _free_root(TMPDIR_RAW)
FREE_ROOTS = [r for r in [TMPDIR_REAL] + [_free_root(x) for x in (os.environ.get("SAS_SCRATCH_ROOTS") or "").split(":")]
              if r]


CREATED_LEDGER = os.environ.get("SAS_CREATED_LEDGER") or ""
CREATED_MAX = 20000                       # records read from the ledger; more is ignored (fails closed)
_CREATED = None
_TREES = set()                            # confirmed paths recorded as a package manager's output tree


def _created():
    """{path: (dev, ino)} of the files confirmed as created in this task (cached per decision)."""
    global _CREATED
    if _CREATED is not None:
        return _CREATED
    _CREATED = {}
    if not (CREATED_LEDGER and os.path.isabs(CREATED_LEDGER)):
        return _CREATED
    try:
        with open(CREATED_LEDGER, encoding="utf-8") as fh:
            for i, line in enumerate(fh):
                if i >= CREATED_MAX:
                    break
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("confirmed") and isinstance(r.get("path"), str) \
                        and isinstance(r.get("dev"), int) and isinstance(r.get("ino"), int):
                    _CREATED[r["path"]] = (r["dev"], r["ino"])
                    if r.get("tree") is True:
                        _TREES.add(r["path"])
    except OSError:
        pass
    return _CREATED


def own_created(path):
    """True when `path` is a file or directory this task created (confirmed in the ledger, same inode,
    owned by this user). Never true without SAS_CREATED_LEDGER."""
    if not CREATED_LEDGER:
        return False
    rec = _created().get(path)
    if not rec:
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return st.st_uid == os.getuid() and (st.st_dev, st.st_ino) == rec


def _in_task_worktree(path):
    wt = os.path.realpath(TASK_WORKTREE) if TASK_WORKTREE else ""
    return bool(wt) and "/.wk-worktrees/" in wt + "/" and _under(path, wt) and path != wt


def own_tree(path):
    """True when `path` is, or lies inside, a directory a package manager created in this task (npm, pnpm,
    yarn or bun's node_modules, .yarn): a confirmed ledger record marked as a tree, same inode, owned by this
    user, inside the task's own worktree (SAS_TASK_WORKTREE). Everything in such a directory was put there
    after this task created it, so the whole tree is the task's own to delete. Never true without the ledger
    and a task worktree."""
    if not (CREATED_LEDGER and TASK_WORKTREE) or not _in_task_worktree(path):
        return False
    _created()
    p = path
    while _in_task_worktree(p):
        if p in _TREES and own_created(p) and os.path.isdir(p) and not os.path.islink(p):
            return True
        p = os.path.dirname(p)
    return False


# What a package manager may create in the project directory it runs in: its dependency tree (a directory)
# and its lockfile and loader files. Recorded as pending before an install-like command runs, confirmed
# afterwards like any other new path (it must not exist before, and must exist, new, after).
PM_TREES = ("node_modules", ".yarn")
PM_FILES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb", ".pnp.cjs",
            ".pnp.loader.mjs")
PM_DIR_FLAGS = {"npm": ("--prefix",), "pnpm": ("-C", "--dir"), "yarn": ("--cwd",), "bun": ("--cwd",)}


def _ledger_write(recs):
    if not (CREATED_LEDGER and os.path.isabs(CREATED_LEDGER) and recs):
        return
    try:
        fd = os.open(CREATED_LEDGER, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o640)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs))
    except OSError:
        pass


def tool_key(data):
    """The id linking a PreToolUse call to its PostToolUse call."""
    tid = data.get("tool_use_id")
    if isinstance(tid, str) and tid:
        return tid
    body = json.dumps([data.get("tool_name"), data.get("tool_input")], sort_keys=True, default=str)
    return "h:" + hashlib.sha256(body.encode()).hexdigest()[:32]


def record_pending(data, paths, trees=()):
    """Before the tool runs: the new files it may create (none exist yet). `trees` are the ones a
    package manager may create as a whole directory tree (own_tree)."""
    now = time.time()
    key = tool_key(data)
    _ledger_write([dict({"pending": key, "path": p, "at": now}, **({"tree": True} if p in trees else {}))
                   for p in dict.fromkeys(paths)])


def confirm_created(data):
    """After the tool ran (PostToolUse): confirm each pending path of this call that now exists, is
    owned by this user, and changed status after it was recorded, by device and inode."""
    if not (CREATED_LEDGER and os.path.isabs(CREATED_LEDGER)):
        return 0
    key = tool_key(data)
    pend = []
    try:
        with open(CREATED_LEDGER, encoding="utf-8") as fh:
            for i, line in enumerate(fh):
                if i >= CREATED_MAX:
                    break
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("pending") == key and isinstance(r.get("path"), str):
                    pend.append(r)
    except OSError:
        return 0
    out = []
    for r in pend:
        try:
            st = os.lstat(r["path"])
        except OSError:
            continue
        if st.st_uid != os.getuid() or st.st_ctime < float(r.get("at") or 0) - 2:
            continue
        rec = {"confirmed": True, "path": r["path"], "dev": st.st_dev, "ino": st.st_ino, "at": time.time()}
        if r.get("tree") is True and _in_task_worktree(r["path"]) and os.path.isdir(r["path"]) \
                and not os.path.islink(r["path"]):
            rec["tree"] = True
        out.append(rec)
    _ledger_write(out)
    return len(out)


def in_free(path):
    """A target inside $TMPDIR or the task's scratch folder, by its own path and fully resolved."""
    if not FREE_ROOTS:
        return False
    real = os.path.realpath(path)
    return any(_under(path, r) for r in FREE_ROOTS) and any(_under(real, r) for r in FREE_ROOTS)
TASK_BRANCH = os.environ.get("SAS_TASK_BRANCH") or ""


def _inplace_root(d):
    """The real path of a usable in-place root, or None: an existing directory, never /, $HOME or a
    directory that contains a protected root (it must be a leaf folder such as the notes folder)."""
    if not d or not os.path.isabs(d):
        return None
    r = os.path.realpath(d)
    if r == "/" or not os.path.isdir(r) or r.count("/") < 2 or _under(os.path.realpath(HOME), r):
        return None
    if any(_under(pr, r) and os.path.realpath(pr) != r for pr in PROTECT_ROOTS):
        return None
    return r


# Folders where Write/Edit/NotebookEdit may change a file in place without the lost-lines check (the agent's
# own notes folder). Only edits through those tools: rm, mv, cp and redirections
# there are guarded as before.
INPLACE_ROOTS = [r for r in (_inplace_root(x) for x in (os.environ.get("SAS_INPLACE_ROOTS") or "").split(":")) if r]


def in_inplace(path):
    """A file inside an in-place root, by its own path and fully resolved (a symlink out does not count)."""
    if not INPLACE_ROOTS:
        return False
    real = os.path.realpath(path)
    return any(_under(path, r) for r in INPLACE_ROOTS) and any(_under(real, r) for r in INPLACE_ROOTS)


# The agent's session (SAS_GIT_READONLY=1): git may only read. Any git command that writes (a ref, the index,
# the work tree, config, a file through --output, the network) or that could run another program (a pager
# or diff tool named on the command line, grep -O) is refused, wherever it runs.
GIT_READONLY = os.environ.get("SAS_GIT_READONLY") == "1"
GIT_READ_SUBS = {
    "grep", "show", "log", "ls-tree", "diff", "blame", "annotate", "status", "rev-parse", "ls-files", "describe",
    "shortlog", "cat-file", "rev-list", "merge-base", "for-each-ref", "show-ref", "show-branch", "name-rev",
    "diff-tree", "diff-files", "diff-index", "whatchanged", "version", "help", "var", "check-ignore",
    "check-attr", "count-objects", "verify-commit", "verify-tag", "cherry", "range-diff",
}
GIT_SAFE_CONFIG = re.compile(r"^(color\.[\w.-]+|core\.quotepath|log\.[\w.-]+|grep\.[\w.-]+|diff\.renames|"
                             r"diff\.algorithm|safe\.directory)$", re.I)
GIT_UNSAFE_ENV = re.compile(r"^(GIT_PAGER|PAGER|GIT_EXTERNAL_DIFF|GIT_EDITOR|EDITOR|VISUAL|GIT_SSH|GIT_SSH_COMMAND|"
                            r"GIT_CONFIG.*|GIT_EXEC_PATH|GIT_ASKPASS|SSH_ASKPASS)$")


def git_readonly_problem(sub, texts, cfg_keys, top_flags, env):
    """Why this git command is not read-only, or None (SAS_GIT_READONLY mode)."""
    bad_env = sorted(k for k in (env or {}) if GIT_UNSAFE_ENV.match(k))
    if bad_env:
        return f"{', '.join(bad_env)} can run another program"
    if top_flags:
        return f"{top_flags[0]} can run another program or read config from elsewhere"
    for k in cfg_keys:
        if not GIT_SAFE_CONFIG.match(k):
            return f"-c {k} is not a display setting (it could name a program)"
    for t in texts:
        if t == "--output" or t.startswith("--output=") or t == "--ext-diff":
            return f"{t.split('=', 1)[0]} writes a file or runs a diff program"
        if sub == "grep" and (t.startswith("-O") or t.startswith("--open-files-in-pager")):
            return "grep -O opens a program"
    if sub in GIT_READ_SUBS:
        return None
    first = texts[0] if texts else ""
    pos = [t for t in texts if not t.startswith("-")]
    if sub == "branch":
        writes = {"-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy", "-f", "--force", "-u",
                  "--set-upstream-to", "--unset-upstream", "--edit-description", "--track", "--no-track"}
        listing = {"-l", "--list", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at"}
        if any(t.split("=", 1)[0] in writes or (re.match(r"^-[a-zA-Z]+$", t) and set(t[1:]) & set("dDmMcCfu"))
               for t in texts):
            return "git branch with a flag that changes branches"
        if pos and not any(t.split("=", 1)[0] in listing for t in texts):
            return "git branch <name> creates a branch"
        return None
    if sub == "tag":
        if any(t in ("-d", "--delete", "-a", "--annotate", "-s", "--sign", "-f", "--force", "-m", "-F", "-u",
                     "--message", "--file") or t.startswith(("--message=", "--file=", "--local-user=")) for t in texts):
            return "git tag with a flag that creates or deletes a tag"
        if pos and not any(t.split("=", 1)[0] in ("-l", "--list", "--contains", "--points-at", "--merged",
                                                   "--no-merged", "-n") for t in texts):
            return "git tag <name> creates a tag"
        return None
    if sub == "stash":
        return None if first in ("list", "show") else "git stash changes the stash or the work tree"
    if sub == "remote":
        return None if not texts or first in ("-v", "--verbose", "get-url") else \
            "git remote " + first + " changes remotes or uses the network"
    if sub == "config":
        reads = {"--get", "--get-all", "--get-regexp", "--list", "-l", "--get-urlmatch", "get", "list",
                 "--show-origin", "--show-scope", "--name-only", "--null", "-z", "--global", "--local", "--system",
                 "--worktree", "--includes", "--no-includes", "--type", "--bool", "--int", "--path"}
        if any(t.split("=", 1)[0] in ("--get", "--get-all", "--get-regexp", "--list", "-l", "--get-urlmatch")
               for t in texts) or first in ("get", "list"):
            if all(not t.startswith("-") or t.split("=", 1)[0] in reads for t in texts):
                return None
        return "git config that sets or edits config"
    if sub == "worktree":
        return None if first == "list" else "git worktree " + first + " changes worktrees"
    if sub == "reflog":
        return None if first not in ("expire", "delete", "write") else "git reflog " + first + " changes the reflog"
    if sub == "notes":
        return None if first in ("list", "show") else "git notes " + first + " changes notes"
    return f"git {sub} writes (a ref, the index, the work tree or the network)"


class Uncertain(Exception):
    """The hook cannot tell what the command would touch: fail closed."""


class ParseError(Uncertain):
    pass


# =================================================================== shell lexer

OPS = sorted(["&&", "||", ";;", "|&", "&>>", "&>", ">>", ">|", ">&", "<&", "<<<", "<<-", "<<", "<>", ";", "|",
              "&", "(", ")", ">", "<", "\n"], key=len, reverse=True)


class Word:
    __slots__ = ("text", "dynamic", "glob")

    def __init__(self, text, dynamic=False, glob_=False):
        self.text, self.dynamic, self.glob = text, dynamic, glob_

    def __repr__(self):
        return f"W({self.text!r}{',dyn' if self.dynamic else ''}{',glob' if self.glob else ''})"


def _balanced(s, i, open_="(", close=")"):
    """Index just past the `close` matching the `open_` before i (quotes respected)."""
    depth, n = 1, len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise ParseError("unterminated quote in command substitution")
            i = j + 1
            continue
        if c == '"':
            i += 1
            while i < n and s[i] != '"':
                i += 2 if s[i] == "\\" else 1
            i += 1
            continue
        if c == open_:
            depth += 1
        elif c == close:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ParseError("unbalanced parentheses")


# Variables the lexer may expand: $HOME, $TMPDIR (when known), and those the script itself sets at top
# level, standalone, before their use, to a static path or $(mktemp). Each lex() call (a script, a
# substitution, a `bash -c` body) has its own scope; a name the script mentions any other way stays
# unknown, as does every assigned name in a script with compound commands or variable builtins.
_SCOPE = {"vars": {}, "pending": None, "plain": True}
COMPOUND = re.compile(r"(?<![\w-])(if|then|else|elif|fi|case|esac|while|until|for|do|done|select|function|"
                      r"eval|source|exec|set|declare|typeset|local|export|readonly|read|mapfile|readarray|unset|"
                      r"shift|getopts|printf|let)(?![\w-])|[{}]")
NAME_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
MKTEMP = re.compile(r"\$\(\s*mktemp((?:\s+(?:-[dqu]+|-p\s+[\w./-]+|--tmpdir=[\w./-]+|--directory|--quiet|"
                    r"[\w.-]*X{3,}[\w.-]*))*)\s*\)")


def _mentions(s, name):
    return len(re.findall(r"(?<![A-Za-z0-9_])" + name + r"(?![A-Za-z0-9_])", s))


def _refs(s, name):
    return len(re.findall(r"\$" + name + r"(?![A-Za-z0-9_])|\$\{" + name + r"\}", s))


def _scope_for(s):
    """The variables a script may expand before its own assignments: $HOME and a known $TMPDIR,
    unless the script mentions them other than as $NAME / ${NAME} (sets them, say)."""
    base = {"HOME": HOME}
    if TMPDIR_REAL:
        base["TMPDIR"] = TMPDIR_RAW
    return {k: v for k, v in base.items() if _mentions(s, k) == _refs(s, k)}


def _assignable(s, name):
    if name in ("HOME", "TMPDIR", "PATH", "IFS", "PWD", "OLDPWD", "CDPATH", "BASH_ENV", "ENV") or COMPOUND.search(s):
        return False
    sets = len(re.findall(r"(?<![A-Za-z0-9_$])" + name + r"=", s))
    return _mentions(s, name) == _refs(s, name) + sets


def _settle(tok, s):
    """Called with each token after a NAME=VALUE word at a command start: a standalone top-level
    assignment (followed by ; or a newline, with only ; and newlines before it) takes effect;
    anything else (a prefix assignment, one after && or |) makes the name unknown."""
    pend = _SCOPE["pending"]
    if pend is None:
        return
    _SCOPE["pending"] = None
    name, value = pend
    if tok in (("OP", ";"), ("OP", "\n")) and _SCOPE["plain"] and value is not None and _assignable(s, name):
        _SCOPE["vars"][name] = value
    else:
        _SCOPE["vars"].pop(name, None)


def _mktemp_value(args):
    """Where `mktemp args` makes its file: a fresh name in -p DIR / --tmpdir=DIR, else in the known
    $TMPDIR; None when that is not known."""
    m = re.search(r"(?:-p\s+|--tmpdir=)([\w./-]+)", args)
    base = m.group(1) if m else TMPDIR_RAW if TMPDIR_REAL else None
    if not base or not os.path.isabs(base) or ".." in base.split("/"):
        return None
    return os.path.join(base, "tmp.mktemp-" + "X" * 10)


def lex(s, subs):
    saved = dict(_SCOPE)
    _SCOPE.update(vars=_scope_for(s), pending=None, plain=True)
    try:
        return _lex(s, subs)
    finally:
        _SCOPE.clear()
        _SCOPE.update(saved)


def _lex(s, subs):
    """Tokens: Word or ("OP", op) or ("HEREDOC", body). Command substitutions found anywhere
    except inside single quotes are appended to `subs` for separate analysis."""
    toks, i, n = [], 0, len(s)
    pending_heredocs = []
    while i < n:
        c = s[i]
        if c in " \t":
            i += 1
            continue
        if c == "\\" and i + 1 < n and s[i + 1] == "\n":
            i += 2
            continue
        if c == "#" and (not toks or isinstance(toks[-1], tuple)):
            while i < n and s[i] != "\n":
                i += 1
            continue
        if c == "\n" and pending_heredocs:
            toks.append(("OP", "\n"))
            i += 1
            for delim, strip in pending_heredocs:
                body = []
                while True:
                    if i >= n:
                        raise ParseError(f"unterminated here-document {delim!r}")
                    j = s.find("\n", i)
                    line = s[i:] if j < 0 else s[i:j]
                    i = n if j < 0 else j + 1
                    if (line.lstrip("\t") if strip else line) == delim:
                        break
                    body.append(line)
                toks.append(("HEREDOC", "\n".join(body)))
            pending_heredocs = []
            continue
        op = next((o for o in OPS if s.startswith(o, i)), None)
        if op:
            # fd-numbered redirections like 2> are handled by the word lexer below.
            _settle(("OP", op), s)
            if op not in (";", "\n", ">", ">>", "<", "<<", "<<-", "<<<", ">|", "&>", "&>>", ">&", "<&", "<>"):
                _SCOPE["plain"] = False                 # after && || | & ( ): later assignments may not run
            toks.append(("OP", op))
            i += len(op)
            if op in ("<<", "<<-"):
                while i < n and s[i] in " \t":
                    i += 1
                w, i = _word(s, i, subs)
                if w is None:
                    raise ParseError("here-document without delimiter")
                pending_heredocs.append((w.text, op == "<<-"))
                toks.append(w)
            continue
        at_start = not toks or toks[-1] in (("OP", ";"), ("OP", "\n"))
        m = NAME_RE.match(s[i:i + 200]) if at_start else None
        mk = MKTEMP.match(s, i + len(m.group(1)) + 1) if m else None
        if mk and (mk.end() == n or s[mk.end()] in " \t;\n"):
            w, i = Word(m.group(1) + "=" + (_mktemp_value(mk.group(1)) or "")), mk.end()
            w.dynamic = _mktemp_value(mk.group(1)) is None
        else:
            w, i = _word(s, i, subs)
        if w is None:
            raise ParseError(f"cannot parse near {s[i:i + 20]!r}")
        # `2>file`, `2>&1`: a bare fd number glued to a redirection operator.
        if w.text.isdigit() and i < n and s[i] in "<>":
            continue
        _settle(w, s)
        m = NAME_RE.match(w.text) if at_start else None
        if m:
            ok = not w.glob and not w.dynamic and "\n" not in m.group(2)
            _SCOPE["pending"] = (m.group(1), m.group(2) if ok else None)
        toks.append(w)
    if pending_heredocs:
        raise ParseError("unterminated here-document")
    _settle(None, s)
    return toks


def _word(s, i, subs):
    w, j = _word1(s, i, subs)
    if w is not None and _SCOPE.pop("expanded", False) and ".." in w.text.split("/"):
        w.dynamic = True                                       # $TMPDIR/../x: refuse to guess
    return w, j


def _word1(s, i, subs):
    _SCOPE["expanded"] = False
    n, buf, dyn, gl, start = len(s), [], False, False, i
    while i < n:
        c = s[i]
        if c in " \t\n;&|()<>":
            break
        if c == "\\":
            if i + 1 < n:
                buf.append(s[i + 1])
            i += 2
            continue
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise ParseError("unterminated single quote")
            buf.append(s[i + 1:j])
            i = j + 1
            continue
        if c == '"':
            i += 1
            while True:
                if i >= n:
                    raise ParseError("unterminated double quote")
                d = s[i]
                if d == '"':
                    i += 1
                    break
                if d == "\\" and i + 1 < n:
                    buf.append(s[i + 1] if s[i + 1] in '"\\$`\n' else "\\" + s[i + 1])
                    i += 2
                    continue
                if d == "$" or d == "`":
                    i, dd = _dollar(s, i, subs, buf)
                    dyn = dyn or dd
                    continue
                buf.append(d)
                i += 1
            continue
        if c == "$" or c == "`":
            i, dd = _dollar(s, i, subs, buf)
            dyn = dyn or dd
            continue
        if c in "*?[":
            gl = True
        if c == "{" and _brace_expansion(s, i, start):
            dyn = True                                         # brace expansion
        if c == "~" and i == start:
            j = i + 1
            while j < n and (s[j].isalnum() or s[j] in "_-."):
                j += 1
            if j > i + 1 or "HOME" not in _SCOPE["vars"]:
                dyn = True                                     # ~otheruser, or $HOME set by the script
            else:
                buf.append(HOME)
                i += 1
                continue
        buf.append(c)
        i += 1
    if i == start:
        return None, i
    return Word("".join(buf), dyn, gl), i


def _brace_expansion(s, i, start):
    """Whether the `{` at s[i] may start a brace expansion ({a,b} or {1..3}). A `{` that is a word of its
    own (followed by a blank, `;` or the end) is the group keyword of `{ cmd; } > file`, never an
    expansion: bash expands only a `{...}` inside one word."""
    if i == start and (i + 1 >= len(s) or s[i + 1] in " \t\n;&|()<>"):
        return False
    j = s.find("}", i)
    return j > i and ("," in s[i:j] or ".." in s[i:j])


def _dollar(s, i, subs, buf):
    """Handle $... or `...` at s[i]. Returns (new index, dynamic?)."""
    n = len(s)
    if s[i] == "`":
        j = i + 1
        while j < n and s[j] != "`":
            j += 2 if s[j] == "\\" else 1
        if j >= n:
            raise ParseError("unterminated backquote")
        subs.append(s[i + 1:j])
        return j + 1, True
    if s.startswith("$((", i):
        end = _balanced(s, i + 3)
        subs.append(s[i + 3:end - 1])
        if end < n and s[end] == ")":
            end += 1
        return end, True
    if s.startswith("$(", i):
        end = _balanced(s, i + 2)
        subs.append(s[i + 2:end - 1])
        return end, True
    if s.startswith("${", i):
        j = s.find("}", i)
        if j < 0:
            raise ParseError("unterminated ${")
        name = s[i + 2:j]
        if name in _SCOPE["vars"]:
            buf.append(_SCOPE["vars"][name])
            _SCOPE["expanded"] = True
            return j + 1, False
        return j + 1, True
    m = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*|[0-9#?@*$!-])", s[i:])
    if m:
        if m.group(1) in _SCOPE["vars"]:
            buf.append(_SCOPE["vars"][m.group(1)])
            _SCOPE["expanded"] = True
            return i + len(m.group(0)), False
        return i + len(m.group(0)), True
    if s.startswith("$'", i) or s.startswith('$"', i):
        return i + 1, True
    buf.append("$")
    return i + 1, False


class Simple:
    """One simple command: words, redirections, here-doc bodies."""

    def __init__(self):
        self.words, self.redirs, self.heredocs, self.piped_in = [], [], [], False
        self.env = {}                                           # VAR=value prefixes

    def __repr__(self):
        return f"Simple({self.words}, redirs={self.redirs})"


SEPARATORS = {"&&", "||", ";", ";;", "|", "|&", "&", "(", ")", "\n"}
KEYWORDS = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "!", "{", "}",
            "esac", "in", "function", "select", "coproc"}
REDIR_OPS = {">", ">>", ">|", "&>", "&>>", "<", "<>", "<<<", ">&", "<&"}


def split_commands(toks):
    cmds, cur = [], Simple()
    prev_pipe = False
    i = 0
    while i < len(toks):
        t = toks[i]
        if isinstance(t, tuple) and t[0] == "HEREDOC":
            # belongs to the last command that had a << redirection
            target = next((c for c in reversed(cmds + [cur]) if c.redirs and any(r[0] in ("<<", "<<-") for r in c.redirs)), cur)
            target.heredocs.append(t[1])
            i += 1
            continue
        if isinstance(t, tuple):
            op = t[1]
            if op in SEPARATORS:
                if cur.words or cur.redirs:
                    cmds.append(cur)
                cur = Simple()
                cur.piped_in = op in ("|", "|&")
                i += 1
                continue
            if op in REDIR_OPS or op in ("<<", "<<-"):
                if i + 1 >= len(toks) or not isinstance(toks[i + 1], Word):
                    raise ParseError(f"redirection {op} without a target")
                cur.redirs.append((op, toks[i + 1]))
                i += 2
                continue
            raise ParseError(f"unexpected {op!r}")
        if not cur.words and t.text in KEYWORDS and not t.dynamic:
            i += 1
            continue
        if not cur.words and t.text in ("for", "case") and not t.dynamic:
            # `for x in a b c` / `case w in`: skip to the body
            while i < len(toks) and not (isinstance(toks[i], tuple) and toks[i][1] in (";", "\n")) \
                    and not (isinstance(toks[i], Word) and toks[i].text in ("do", "in") and t.text == "case"):
                i += 1
            i += 1
            continue
        if not cur.words and "=" in t.text and re.match(r"^[A-Za-z_][A-Za-z0-9_]*\+?=", t.text):
            k, _, v = t.text.partition("=")
            cur.env[k] = None if t.dynamic else v
            i += 1                                             # VAR=value prefix
            continue
        cur.words.append(t)
        i += 1
    if cur.words or cur.redirs:
        cmds.append(cur)
    return cmds


# =================================================================== git helpers

def _git_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
               GIT_TERMINAL_PROMPT="0", GIT_ATTR_NOSYSTEM="1", LC_ALL="C", GIT_PAGER="cat")
    return env


_SAFE_GIT = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.untrackedCache=false",
             "-c", "protocol.allow=never", "-c", "diff.external=", "-c", "core.pager=cat",
             "-c", "submodule.recurse=false"]


def _bwrap_prefix(repo):
    if os.environ.get("SAS_GIT_SANDBOX", "1") == "0":
        return []
    bw = shutil.which("bwrap")
    if not bw:
        raise Uncertain("bwrap is not installed; refusing to run git on agent-controlled repos unsandboxed")
    p = [bw, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    if os.path.isdir(HOME) and HOME != "/":
        p += ["--tmpfs", HOME]
    for hidden in (h for h in os.environ.get("SAS_HIDE_ROOTS", "").split(":") if h):   # config "hide_paths"
        if os.path.isdir(hidden):
            p += ["--tmpfs", hidden]
    binds = set(PROTECT_ROOTS) | {repo}
    for b in sorted(binds, key=len):
        if os.path.isdir(b):
            p += ["--ro-bind", b, b]
    return p + ["--unshare-net", "--unshare-ipc", "--die-with-parent", "--new-session", "--chdir", repo]


def git(repo, *args, ok_codes=(0,)):
    """Run read-only git in `repo`. Repo config can name programs (fsmonitor, filters), so git
    runs with those disabled and, by default, inside a read-only bwrap with no network and
    $HOME hidden: the hook itself runs outside Claude Code's sandbox."""
    safe = []
    for d in (os.environ.get("SAS_GIT_SAFE_DIRS") or "").split(":"):
        if d and os.path.isabs(d):
            safe += ["-c", "safe.directory=" + d]
    cmd = _bwrap_prefix(repo) + ["git", "-C", repo] + _SAFE_GIT + safe + list(args)
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=GIT_TIMEOUT, env=_git_env())
    except subprocess.TimeoutExpired:
        raise Uncertain(f"git {' '.join(args[:2])} timed out")
    if r.returncode not in ok_codes:
        raise Uncertain(f"git {' '.join(args[:3])} failed in {repo}: {r.stderr.decode(errors='replace').strip()[:200]}")
    return r.stdout.decode("utf-8", "surrogateescape")


def find_repo(path):
    """Top of the git work tree containing `path` (searching no higher than its protected
    root), or None."""
    root = protect_root(path)
    d = path if os.path.isdir(path) and not os.path.islink(path) else os.path.dirname(path)
    while True:
        if os.path.lexists(os.path.join(d, ".git")):
            return d
        if not root or d == root or d == os.path.dirname(d):
            return None
        d = os.path.dirname(d)


def status_entries(repo, paths=None, untracked=True):
    args = ["status", "--porcelain=v1", "-z", "--ignore-submodules=none",
            "--untracked-files=" + ("all" if untracked else "no")]
    if paths:
        args += ["--"] + [os.path.relpath(p, repo) for p in paths]
    out = git(repo, *args)
    ents, parts, i = [], out.split("\0"), 0
    while i < len(parts):
        e = parts[i]
        i += 1
        if len(e) < 4:
            continue
        ents.append(e)
        if e[0] in "RC":
            i += 1
    return ents


def unpushed_commits(repo, rev="HEAD", base=None):
    args = ["rev-list", "-n", "1", rev]
    if base:
        args += ["^" + base]
    out = git(repo, *args, "--not", "--remotes", ok_codes=(0, 128))
    return out.strip()


def repo_level_problems(repo):
    probs = []
    ents = status_entries(repo)
    if ents:
        probs.append(f"{repo}: {len(ents)} uncommitted/untracked path(s), e.g. {ents[0][3:]}")
    if git(repo, "rev-list", "-n", "1", "--branches", "--not", "--remotes").strip():
        probs.append(f"{repo}: commits not on any remote")
    out = git(repo, "for-each-ref", "refs/heads", "--format=%(refname:short)%00%(upstream)%00%(upstream:track)")
    for line in out.splitlines():
        name, up, track = (line.split("\0") + ["", ""])[:3]
        if not up:
            probs.append(f"{repo}: local branch {name} has no upstream")
        elif "ahead" in track:
            probs.append(f"{repo}: branch {name} is {track.strip('[]')}")
    if git(repo, "rev-parse", "-q", "--verify", "refs/stash", ok_codes=(0, 1)).strip():
        probs.append(f"{repo}: has stashes")
    if git(repo, "rev-parse", "-q", "--verify", "HEAD", ok_codes=(0, 1)).strip() and unpushed_commits(repo):
        probs.append(f"{repo}: HEAD has commits not on any remote")
    return probs


# =================================================================== target checks

def protect_root(path):
    for r in PROTECT_ROOTS:
        if path == r or path.startswith(r.rstrip("/") + "/"):
            return r
    return None


def normpath(p, cwd):
    if not os.path.isabs(p):
        if cwd is None:
            raise Uncertain(f"relative path {p!r} after a `cd` the hook could not follow")
        p = os.path.join(cwd, p)
    p = os.path.normpath(p)
    parent = os.path.realpath(os.path.dirname(p)) if p != "/" else "/"
    return os.path.join(parent, os.path.basename(p)) if p != "/" else "/"


def resolve(word, cwd):
    """Paths a word stands for. Raises Uncertain for anything not statically known."""
    if word.dynamic:
        raise Uncertain(f"{word.text!r} uses a variable, substitution or brace expansion")
    if word.glob:
        pat = word.text if os.path.isabs(word.text) else os.path.join(cwd or "/", word.text)
        if cwd is None and not os.path.isabs(word.text):
            raise Uncertain(f"glob {word.text!r} after an unknown `cd`")
        hits = glob.glob(pat)
        return [normpath(h, cwd) for h in hits] if hits else [normpath(word.text, cwd)]
    return [normpath(word.text, cwd)]


class Budget:
    def __init__(self):
        self.n = 0

    def tick(self, k=1):
        self.n += k
        if self.n > WALK_BUDGET:
            raise Uncertain("too many files to inspect")


def subtree_problems(path, budget, mode="delete"):
    """Why destroying `path` (a file, or a whole tree for mode=delete) would lose unpushed
    content. Empty list = safe."""
    if not os.path.lexists(path):
        return []
    # A protected root inside the target: the whole root is at stake.
    inner = [r for r in PROTECT_ROOTS if r != path and r.startswith(path.rstrip("/") + "/")]
    if inner:
        probs = []
        for r in inner:
            probs += subtree_problems(r, budget)
        return probs
    if not protect_root(path) or in_free(path):
        return []
    budget.tick()
    if own_tree(path):
        return []                                               # a package manager's output from this task
    isdir = os.path.isdir(path) and not os.path.islink(path)
    if own_created(path):
        if not isdir:
            return []                                           # a file this task made: its own to delete
        probs = []                                              # a dir it made: only if all inside is too
        for e in os.scandir(path):
            budget.tick()
            probs += subtree_problems(e.path, budget, mode)
            if len(probs) > 20:
                break
        return probs
    repo = find_repo(path)
    if repo is None:
        if not isdir:
            return [f"{path} is not in a git repository (counts as unpushed)"]
        probs = []
        for e in os.scandir(path):
            budget.tick()
            probs += subtree_problems(e.path, budget)
            if len(probs) > 20:
                break
        return probs
    gitdir = os.path.join(repo, ".git")
    if path == repo or path == gitdir or path.startswith(gitdir + "/"):
        probs = repo_level_problems(repo)
        if path == repo:
            probs += _nested_repo_problems(repo, budget, skip=repo)
        return probs
    probs = [f"{path}: {e[:2].strip() or '?'} {e[3:]} (unpushed)" for e in status_entries(repo, [path])
             if not (e.startswith("??") and (own_created(os.path.join(repo, e[3:].rstrip("/")))
                                             or own_tree(os.path.join(repo, e[3:].rstrip("/")))))][:20]
    if isdir:
        probs += _nested_repo_problems(path, budget, skip=repo)
    return probs


def _nested_repo_problems(top, budget, skip):
    probs = []
    for d, dirs, files in os.walk(top):
        budget.tick(len(dirs) + len(files))
        if d != skip and (".git" in dirs or ".git" in files):
            probs += repo_level_problems(d)
        dirs[:] = [x for x in dirs if x not in (".git", "node_modules")]
    return probs


# =================================================================== command analysis

READ_ONLY = {"ls", "cat", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "ag", "wc",
             "stat", "file", "echo", "printf", "pwd", "which", "type", "whoami", "id", "date", "uname",
             "jq", "sort", "uniq", "cut", "tr", "diff", "cmp", "tree", "du", "df", "true", "false",
             "test", "[", "[[", "basename", "dirname", "realpath", "readlink", "sleep", "column",
             "md5sum", "sha256sum", "sha1sum", "hexdump", "xxd", "od", "nl", "fold", "comm", "join",
             "paste", "expand", "seq", "yes", "printenv", "hostname", "uptime", "free", "ps", "pgrep",
             "awk", "gawk", "mawk", "cd", "pushd", "popd", "exit", "return", "read", "export", "set",
             "unset", "local", "declare", "shift", "wait", "trap", "ulimit", "umask", "alias", "hash"}
WRAPPERS = {"sudo", "doas", "nice", "nohup", "time", "command", "builtin", "exec", "timeout", "stdbuf",
            "ionice", "setsid", "chronic", "unbuffer", "env", "flock", "watch", "strace", "ltrace"}
WRAPPER_ARGS = {"sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U"}, "doas": {"-u", "-C"},
                "stdbuf": {"-i", "-o", "-e"}, "watch": {"-n", "-d"}, "strace": {"-o", "-e", "-p", "-s"},
                "ltrace": {"-o", "-e", "-p", "-s"}, "exec": {"-a"}, "flock": {"-w", "-E"}}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "mksh", "fish", "busybox"}
INTERP_RE = re.compile(r"^(python[0-9.]*|pypy[0-9.]*|perl[0-9.]*|ruby[0-9.]*|node(js)?|bun|deno|php[0-9.]*|"
                       r"lua[0-9.]*|luajit|tclsh|Rscript|osascript|jshell|groovy|julia|ts-node|tsx|npx|bunx)$")
FILEOP_RE = re.compile(
    r"\bos\.(remove|unlink|rmdir|removedirs|rename|renames|replace|truncate|ftruncate|system|popen|exec\w*|spawn\w*|"
    r"posix_spawn\w*)\b|\bshutil\.|\.(unlink|rmdir|rename|write_text|write_bytes|truncate)\s*\(|\bsubprocess\b|"
    r"\bpty\.|\bctypes\b|__import__|\bimportlib\b|\bexec\s*\(|\beval\s*\(|\bcompile\s*\(|"
    # open() with a write mode: the mode is a later argument (or mode=), never the file name's first
    # letter (open("worker.log") only reads); pathlib's .open() takes the mode first.
    r"\bopen\s*\((?:[^()]|\([^()]*\))*?(?:,\s*(?:mode\s*=\s*)?|\bmode\s*=\s*)[bB]?['\"][rbtU]*[wax+][rbtwaxU+]*['\"]|"
    r"\.open\s*\(\s*(?:mode\s*=\s*)?['\"][rbtU]*[wax+][rbtwaxU+]*['\"]|\bos\.(open|fdopen)\b|"
    r"\b(unlink|rmdir|rename|truncate|system|qx|remove_tree|rmtree|unlinkSync|rmSync|rmdirSync|renameSync|"
    r"writeFile|writeFileSync|truncateSync|createWriteStream|copyFile|copyFileSync|cpSync|execSync|execFile|"
    r"spawnSync|spawn|child_process|FileUtils|delete|remove|popen|proc_open|shell_exec|passthru)\b|"
    r"\bFile\.(delete|write|open|rename)|\bDeno\.|\bBun\.(write|spawn|\$)|`|\bopen\s*\(?\s*[A-Za-z_$]*\s*,?\s*['\"]?\s*[+>]")


# JavaScript/TypeScript (node, tsx, bun, deno and .js/.ts files): file writes and deletes through fs
# (and fs-extra, rimraf), child processes, zx/Bun shell templates and eval. Not template literals,
# `delete obj.x` or a store's `.remove()`, which are ordinary code.
JS_FILEOP_RE = re.compile(
    # names only file APIs use: a call anywhere (fs.rmSync(, rmSync(, fsp.writeFile()
    r"\b(unlink|unlinkSync|rmSync|rmdir|rmdirSync|renameSync|writeFile|writeFileSync|"
    r"truncateSync|ftruncate|ftruncateSync|copyFile|copyFileSync|cpSync|appendFile|appendFileSync|"
    r"createWriteStream|openSync|symlinkSync|linkSync|removeSync|emptyDir|emptyDirSync|"
    r"outputFile|outputFileSync|outputJson|outputJsonSync|moveSync|writeJson|writeJsonSync|rimraf|"
    r"rimrafSync|deleteSync|deleteAsync)\s*\(|"
    # names objects use too (store.remove(), list.move()): a bare call (imported from fs) or on fs
    r"(?<![.\w$])(rm|rename|truncate|cp|symlink|link|remove|move|del)\s*\(|"
    r"\b(fs|fsp|fse|fsExtra|promises)\s*\.\s*(open|rm|rename|truncate|cp|symlink|link|remove|move)\s*\(|"
    r"\bchild_process\b|\bexecSync\b|\bexecFile\w*|\bspawn\w*|\bfork\s*\(|\bexeca\b|\bshelljs\b|"
    r"\$`|\bBun\.(write|spawn|\$)|\bDeno\.|\beval\s*\(|\bnew\s+Function\b|\bprocess\.binding\b|"
    r"\b(require|import)\s*\(\s*[^'\"`\s)]")
JS_INTERP = re.compile(r"^(node(js)?|bun|bunx|deno|ts-node|tsx|npx)$")
JS_EXT = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx")


def fileop_re(interp, path=None):
    if (interp and JS_INTERP.match(interp)) or (path and path.endswith(JS_EXT)):
        return JS_FILEOP_RE
    return FILEOP_RE


class Ctx:
    def __init__(self, cwd):
        self.cwd = cwd
        self.problems = []
        self.budget = Budget()
        self.depth = 0
        self.git_aliases = {}
        self.creates = []
        self.trees = set()
        self.parts, self.blocked_parts, self.blocked_uncertain = 0, [], None

    def note_create(self, word_or_path):
        """A path this command may create (recorded only with SAS_CREATED_LEDGER, and only when it
        is static, inside a protected root and does not exist yet)."""
        if not CREATED_LEDGER:
            return
        try:
            if isinstance(word_or_path, str):
                ps = [word_or_path]
            else:
                if word_or_path.dynamic or word_or_path.glob:
                    return
                ps = [normpath(word_or_path.text, self.cwd)]
        except Uncertain:
            return
        for p in ps:
            if protect_root(p) and not os.path.lexists(p) and not in_free(p):
                self.creates.append(p)

    def note_package_manager(self, name, argv):
        """npm/pnpm/yarn/bun in a project directory of the task's worktree: the dependency tree, lockfile and
        loader files it may create there (recorded only with SAS_CREATED_LEDGER and SAS_TASK_WORKTREE)."""
        if not (CREATED_LEDGER and TASK_WORKTREE):
            return
        d, flags = self.cwd, PM_DIR_FLAGS.get(name, ())
        for i, w in enumerate(argv):
            val = None
            if w.text in flags and i + 1 < len(argv):
                val = argv[i + 1]
            elif any(w.text.startswith(f + "=") for f in flags if f.startswith("--")):
                val = Word(w.text.split("=", 1)[1], w.dynamic, w.glob)
            if val is not None:
                if val.dynamic or val.glob:
                    return
                try:
                    d = normpath(val.text, self.cwd)
                except Uncertain:
                    return
        if not d or not (_in_task_worktree(d) or os.path.realpath(d) == os.path.realpath(TASK_WORKTREE)):
            return
        for n in PM_TREES + PM_FILES:
            p = os.path.join(d, n)
            before = len(self.creates)
            self.note_create(p)
            if n in PM_TREES and len(self.creates) > before:
                self.trees.add(p)

    def target(self, word, mode="delete"):
        for p in resolve(word, self.cwd):
            for prob in subtree_problems(p, self.budget, mode):
                self.problems.append(prob)

    def path_target(self, p, mode="delete"):
        self.problems += subtree_problems(p, self.budget, mode)


def analyze_script(text, ctx):
    if ctx.depth > 8:
        raise Uncertain("nested shell commands too deep")
    ctx.depth += 1
    try:
        subs = []
        cmds = split_commands(lex(text, subs))
        for s in subs:
            sub = Ctx(ctx.cwd)
            sub.depth, sub.budget = ctx.depth, ctx.budget
            analyze_script(s, sub)
            ctx.problems += sub.problems
            ctx.creates += sub.creates
            ctx.trees |= sub.trees
        top = ctx.depth == 1
        if top:
            ctx.parts = len(cmds)
        for c in cmds:
            before = len(ctx.problems)
            try:
                analyze_simple(c, ctx)
            except Uncertain:
                if top:
                    ctx.blocked_uncertain = part_text(c)
                raise
            if top and len(ctx.problems) > before:
                ctx.blocked_parts.append(part_text(c))
    finally:
        ctx.depth -= 1


def part_text(c):
    """One simple command, as text for a refusal message."""
    def show(w):
        return w.text if not w.dynamic else (w.text + "<...>" if w.text else "<...>")
    t = " ".join([show(w) for w in c.words] + [f"{op} {show(w)}" for op, w in c.redirs])
    return t if len(t) <= 160 else t[:157] + "..."


def _strip_wrappers(words):
    i = 0
    while i < len(words) and not words[i].dynamic and os.path.basename(words[i].text) in WRAPPERS:
        name = os.path.basename(words[i].text)
        i += 1
        while i < len(words):
            t = words[i].text
            if name == "env" and (t.startswith("-") or "=" in t):
                i += 2 if t in ("-u", "-C", "-S", "--unset", "--chdir") else 1
                continue
            if name in ("nice", "ionice") and t.startswith("-"):
                i += 2 if t in ("-n", "-c", "-p", "--adjustment") else 1
                continue
            if name == "timeout":
                if t.startswith("-"):
                    i += 2 if t in ("-s", "-k", "--signal", "--kill-after") else 1
                    continue
                i += 1                                          # the duration
                break
            if t.startswith("-") and name != "env":
                i += 2 if t in WRAPPER_ARGS.get(name, ()) else 1
                continue
            if name == "flock":
                i += 1                                          # the lock file
            break
    return words[i:]


def _opts_and_args(words, takes_arg=()):
    """Split argv into (set of short/long flags seen, positional args)."""
    flags, args, i, end = set(), [], 0, False
    while i < len(words):
        w = words[i]
        t = w.text
        if end or w.dynamic or not t.startswith("-") or t == "-":
            args.append(w)
        elif t == "--":
            end = True
        elif t.startswith("--"):
            k = t.split("=", 1)[0]
            flags.add(k)
            if k in takes_arg and "=" not in t:
                i += 1
        else:
            for j, ch in enumerate(t[1:]):
                flags.add("-" + ch)
                if "-" + ch in takes_arg:
                    if j == len(t) - 2:
                        i += 1
                    break
        i += 1
    return flags, args


def analyze_simple(c, ctx, unknown_args=False):
    # Redirections that truncate a file.
    for op, w in c.redirs:
        if op in (">", ">|", "&>", ">>", "&>>"):
            if (w.text.startswith("/dev/") or w.text == "-") and not w.dynamic:
                continue
            ctx.note_create(w)
            if op in (">>", "&>>"):
                continue
            ctx.target(w, "overwrite")
    words = _strip_wrappers(c.words)
    if not words:
        return
    head = words[0]
    if head.dynamic:
        raise Uncertain(f"the command name {head.text!r} is not static")
    name = os.path.basename(head.text)
    argv = words[1:]

    if name in ("touch", "mkdir"):
        for a in _opts_and_args(argv, takes_arg={"-m", "--mode", "-d", "--date", "-r", "--reference", "-t"})[1]:
            ctx.note_create(a)
        return
    if name in PM_DIR_FLAGS:
        ctx.note_package_manager(name, argv)                   # then analysed as before (bun runs code)
    if name in READ_ONLY:
        if name in ("cd", "pushd"):
            tgt = argv[0] if argv else None
            if tgt is None:
                ctx.cwd = HOME
            elif tgt.dynamic or tgt.text == "-":
                ctx.cwd = None
            else:
                ctx.cwd = normpath(tgt.text, ctx.cwd) if ctx.cwd or os.path.isabs(tgt.text) else None
        elif name == "awk" or name in ("gawk", "mawk"):
            prog = " ".join(w.text for w in argv)
            if re.search(r"system\s*\(|\|\s*\"|>\s*\"|print[^;]*>", prog):
                raise Uncertain("awk program runs commands or writes files")
        return

    def destructive(desc):
        if unknown_args:
            raise Uncertain(f"{desc} gets its targets from input the hook cannot see (xargs / find -exec)")

    if name in ("rm", "rmdir", "unlink", "shred", "srm"):
        destructive(name)
        flags, args = _opts_and_args(argv, takes_arg={"-n", "-s", "--iterations", "--size"})
        if name == "shred" and not ({"-u", "--remove"} & flags):
            for a in args:
                ctx.target(a, "overwrite")
            return
        for a in args:
            ctx.target(a, "delete")
        return
    if name == "truncate":
        destructive(name)
        flags, args = _opts_and_args(argv, takes_arg={"-s", "-r", "--size", "--reference"})
        for a in args:
            ctx.target(a, "overwrite")
        return
    if name in ("mv", "cp", "ln", "install", "rsync", "git-mv"):
        destructive(name)
        _copy_like(name, argv, ctx)
        return
    if name == "dd":
        for w in argv:
            if w.text.startswith("of="):
                ctx.target(Word(w.text[3:], w.dynamic, w.glob), "overwrite")
        return
    if name == "tee":
        flags, args = _opts_and_args(argv)
        for a in args:
            ctx.note_create(a)
        if not ({"-a", "--append"} & flags):
            for a in args:
                ctx.target(a, "overwrite")
        return
    if name == "sed":
        flags, args = _opts_and_args(argv, takes_arg={"-e", "-f", "--expression", "--file", "-l", "--line-length"})
        if "-i" in flags or "--in-place" in flags:
            destructive("sed -i")
            files = args if ({"-e", "-f", "--expression", "--file"} & flags) else args[1:]
            for a in files:
                ctx.target(a, "overwrite")
        return
    if name == "find":
        _find(argv, ctx)
        return
    if name == "xargs":
        flags, rest = _xargs_split(argv)
        if rest:
            sub = Simple()
            sub.words = rest
            analyze_simple(sub, ctx, unknown_args=True)
        return
    if name in SHELLS:
        _shell(name, argv, c, ctx)
        return
    if name in ("eval",):
        analyze_script(" ".join(w.text for w in argv), ctx)
        return
    if name in ("source", "."):
        if argv:
            _scan_file(argv[0], ctx, as_shell=True)
        return
    if name == "git":
        _git(argv, ctx, env=c.env)
        return
    if INTERP_RE.match(name):
        _interpreter(name, argv, c, ctx, unknown_args)
        return
    if "/" in head.text:
        # Running a file by path: if the agent could have written it, look inside.
        _scan_file(head, ctx, as_shell=None)
        return
    if name == "make" and any(re.match(r"^(dist)?clean$", w.text) for w in argv):
        raise Uncertain("make clean runs recipe commands the hook cannot see")
    # Any other program: not a known destructive command.


def _copy_like(name, argv, ctx):
    takes = {"-t", "--target-directory", "-S", "--suffix"}
    if name == "install":
        takes |= {"-m", "--mode", "-o", "--owner", "-g", "--group"}
    if name == "rsync":
        takes = {"-e", "--rsh", "--exclude", "--include", "--filter", "-f", "--backup-dir", "--chmod"}
    flags, args = _opts_and_args(argv, takes_arg=takes)
    if name == "ln" and not ({"-f", "--force"} & flags):
        return
    if {"-n", "--no-clobber"} & flags and name in ("mv", "cp"):
        return
    tdir = None
    for i, w in enumerate(argv):
        if w.text in ("-t", "--target-directory") and i + 1 < len(argv):
            tdir = argv[i + 1]
        elif w.text.startswith("--target-directory="):
            tdir = Word(w.text.split("=", 1)[1], w.dynamic, w.glob)
    if tdir is not None:
        srcs, dest = args, tdir
    else:
        if len(args) < 2:
            return
        srcs, dest = args[:-1], args[-1]
    dpaths = resolve(dest, ctx.cwd)
    if len(dpaths) != 1:
        raise Uncertain(f"{name}: destination {dest.text!r} is ambiguous")
    d = dpaths[0]
    if name == "rsync":
        if any(f.startswith("--delete") or f in ("--remove-source-files",) for f in flags):
            ctx.path_target(d, "delete")
            if "--remove-source-files" in flags:
                for s in srcs:
                    ctx.target(s, "delete")
            return
    into_dir = os.path.isdir(d) and not ({"-T", "--no-target-directory"} & flags)
    for s in srcs:
        for sp in resolve(s, ctx.cwd):
            tgt = os.path.join(d, os.path.basename(sp.rstrip("/"))) if into_dir else d
            ctx.note_create(tgt)
            ctx.path_target(tgt, "overwrite")
            if name == "mv" and not protect_root(tgt):
                # moving content out of the protected tree (e.g. to /tmp) loses it from there
                ctx.path_target(sp, "delete")


def _xargs_split(argv):
    takes = {"-n", "-I", "-i", "-P", "-d", "-L", "-l", "-a", "-E", "-e", "-s", "--max-args", "--replace",
             "--max-procs", "--delimiter", "--max-lines", "--arg-file", "--eof", "--max-chars"}
    i = 0
    while i < len(argv) and argv[i].text.startswith("-"):
        t = argv[i].text
        i += 2 if (t in takes and "=" not in t) else 1
    return set(), argv[i:]


def _find(argv, ctx):
    roots, i = [], 0
    while i < len(argv) and not (argv[i].text.startswith("-") or argv[i].text in ("(", "!", ")")):
        roots.append(argv[i])
        i += 1
    if not roots:
        roots = [Word(".")]
    expr = argv[i:]
    texts = [w.text for w in expr]
    danger = "-delete" in texts
    for j, t in enumerate(texts):
        if t in ("-fprint", "-fprint0", "-fprintf", "-fls") and j + 1 < len(expr):
            ctx.target(expr[j + 1], "overwrite")
        if t in ("-exec", "-execdir", "-ok", "-okdir"):
            k = j + 1
            sub = []
            while k < len(expr) and expr[k].text not in (";", "+"):
                sub.append(expr[k])
                k += 1
            sub = [w for w in sub if w.text != "{}"]
            sc = Simple()
            sc.words = sub
            try:
                probe = Ctx(ctx.cwd)
                probe.budget = ctx.budget
                analyze_simple(sc, probe, unknown_args=True)
            except Uncertain:
                danger = True
            ctx.problems += probe.problems if not danger else []
    if danger:
        for r in roots:
            ctx.target(r, "delete")


def _shell(name, argv, c, ctx):
    i = 0
    while i < len(argv):
        t = argv[i].text
        if t == "-c" or (t.startswith("-") and not t.startswith("--") and "c" in t[1:]):
            if i + 1 >= len(argv):
                raise ParseError(f"{name} -c without a command")
            if argv[i + 1].dynamic:
                raise Uncertain(f"{name} -c with a non-static command string")
            analyze_script(argv[i + 1].text, ctx)
            return
        if t.startswith("-") or t.startswith("+"):
            i += 2 if t in ("-o", "+o", "-O", "+O") else 1
            continue
        _scan_file(argv[i], ctx, as_shell=True)
        return
    for body in c.heredocs:
        analyze_script(body, ctx)
    if c.piped_in and not c.heredocs:
        raise Uncertain(f"{name} reads commands from a pipe the hook cannot see")


def _interpreter(name, argv, c, ctx, unknown_args):
    py = name.startswith(("python", "pypy"))
    code_flags = {"-c"} if py else {"-e", "-E", "--eval", "-p", "--print", "-r", "--run"}
    code, script, i = [], None, 0
    while i < len(argv):
        t = argv[i].text
        if t in code_flags or (not py and re.match(r"^-[a-zA-Z]*[eE]$", t)) or (py and re.match(r"^-[a-zA-Z]*c$", t)):
            if i + 1 >= len(argv):
                raise ParseError(f"{name} {t} without code")
            code.append(argv[i + 1].text)
            break
        if py and t == "-m":
            return                                              # a module: not inspected
        if name.startswith("perl") and re.match(r"^-[a-zA-Z]*i", t):
            files = [w for w in argv[i + 1:] if not w.text.startswith("-")][1:]
            for f in files:
                ctx.target(f, "overwrite")
        if t == "-":
            break
        if t.startswith("-"):
            i += 1
            continue
        if name in ("bun", "deno", "npx", "bunx") and t in ("run", "x", "exec", "test", "install", "add"):
            i += 1
            continue
        if name in ("npx", "bunx") and t in ("tsx", "ts-node", "node"):
            i += 1                                              # npx tsx <script>: inspect the script
            continue
        script = argv[i]
        break
    if not code and script is None:
        code += c.heredocs
        if not c.heredocs and c.piped_in:
            raise Uncertain(f"{name} reads code from a pipe the hook cannot see")
    for src in code:
        m = fileop_re(name).search(src)
        if m:
            raise Uncertain(f"inline {name} code does file or process operations ({m.group(0).strip()!r}); "
                            "the hook cannot tell what it deletes")
    if script is not None:
        _scan_file(script, ctx, as_shell=False, interp=name)


def _scan_file(word, ctx, as_shell, interp=None):
    """Inspect a script the agent may have written before letting it run."""
    paths = resolve(word, ctx.cwd)
    if len(paths) != 1:
        raise Uncertain(f"cannot tell which script {word.text!r} runs")
    p = os.path.realpath(paths[0])
    if not any(p == r or p.startswith(r.rstrip("/") + "/") for r in WRITABLE_ROOTS):
        return                                                  # operator-owned code, not agent-writable
    if not os.path.isfile(p):
        return
    if "/node_modules/" in p:
        return                                                  # installed dependency code (eslint, tsx, jest)
    if _upstream_file(p):
        return                                                  # the repository's own, unmodified, pushed
    try:
        if os.path.getsize(p) > 1_000_000:
            raise Uncertain(f"script {p} is too large to inspect")
        with open(p, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as e:
        raise Uncertain(f"cannot read script {p}: {e}")
    first = text.split("\n", 1)[0]
    if as_shell is None:
        if first.startswith("#!"):
            prog = os.path.basename(first[2:].strip().split()[-1 if "env" in first.split()[0] else 0])
            as_shell = prog in SHELLS
            interp = prog
        else:
            as_shell = True
    if as_shell:
        if first.startswith("#!"):
            text = text.split("\n", 1)[1] if "\n" in text else ""
        analyze_script(text, ctx)
        return
    m = fileop_re(interp, p).search(text)
    if m:
        raise Uncertain(f"script {p} ({interp or 'interpreter'}) does file or process operations "
                        f"({m.group(0).strip()!r}); the hook cannot tell what it deletes")


# ------------------------------------------------------------------- git

def _upstream_file(p):
    """True when `p` is a tracked file with no local changes whose last commit is on a remote: the
    repository's own script, not something the agent wrote. Any doubt: False (it is inspected)."""
    try:
        r = find_repo(p)
        if not r:
            return False
        rel = os.path.relpath(p, r)
        if not git(r, "ls-files", "--", rel).strip() or status_entries(r, [p]):
            return False
        last = git(r, "rev-list", "-n", "1", "HEAD", "--", rel, ok_codes=(0, 128)).strip()
        return bool(last) and bool(git(r, "for-each-ref", "--count=1", "--contains", last, "--format=%(refname)",
                                       "refs/remotes").strip())
    except Uncertain:
        return False


def task_worktree(r):
    """True when repo `r` is the worker's own task worktree (SAS_TASK_WORKTREE, under a
    .wk-worktrees dir) with its worker/ task branch (SAS_TASK_BRANCH) checked out."""
    if not (r and TASK_WORKTREE and TASK_BRANCH.startswith(branchprefix.current())):
        return False
    rr = os.path.realpath(r)
    if rr != os.path.realpath(TASK_WORKTREE) or "/.wk-worktrees/" not in rr + "/":
        return False
    head = git(r, "symbolic-ref", "-q", "HEAD", ok_codes=(0, 1)).strip()
    return head == "refs/heads/" + TASK_BRANCH


def merge_abort_at_remote(r):
    """Decision D6 (finding 29): the worker may run `git merge --abort` in its own task worktree when a
    merge is in progress and HEAD is exactly its branch's remote-tracking head (refs/remotes/<remote>/<task
    branch>): HEAD is on the remote, and what the abort drops came from the merged branch or is the run's
    own conflict resolution, so nothing unpushed is lost. Anywhere else the general rule applies."""
    if not task_worktree(r):
        return False
    if not git(r, "rev-parse", "-q", "--verify", "MERGE_HEAD", ok_codes=(0, 1)).strip():
        return False
    head = git(r, "rev-parse", "-q", "--verify", "HEAD", ok_codes=(0, 1)).strip()
    if not head:
        return False
    refs = git(r, "for-each-ref", "--points-at", head, "--format=%(refname)", "refs/remotes").split()
    return any(ref.startswith("refs/remotes/") and ref.split("/", 3)[-1] == TASK_BRANCH for ref in refs)


GIT_BUILTINS = {
    "add", "am", "annotate", "apply", "archive", "bisect", "blame", "branch", "bundle", "cat-file", "check-attr",
    "check-ignore", "checkout", "checkout-index", "cherry", "cherry-pick", "clean", "clone", "commit", "config",
    "count-objects", "describe", "diff", "diff-files", "diff-index", "diff-tree", "difftool", "fetch",
    "filter-branch", "filter-repo", "for-each-ref", "format-patch", "fsck", "gc", "grep", "hash-object", "help",
    "init", "log", "ls-files", "ls-remote", "ls-tree", "merge", "merge-base", "mergetool", "mv", "name-rev",
    "notes", "prune", "pull", "push", "range-diff", "read-tree", "rebase", "reflog", "remote", "repack",
    "replace", "reset", "restore", "rev-list", "rev-parse", "revert", "rm", "shortlog", "show", "show-branch",
    "show-ref", "sparse-checkout", "stash", "status", "submodule", "switch", "symbolic-ref", "tag",
    "update-index", "update-ref", "var", "verify-commit", "version", "whatchanged", "worktree", "maintenance",
    "lfs", "credential", "rerere", "write-tree", "commit-tree", "mktree", "mktag", "unpack-objects",
}


def _git_alias(sub, cwd):
    """Whether `sub` is a git alias in the repo at `cwd` (an alias is checked as what it expands to)."""
    if not cwd or not os.path.isdir(cwd) or not protect_root(cwd):
        return False
    try:
        return bool(git(find_repo(cwd) or cwd, "config", "--get", f"alias.{sub}", ok_codes=(0, 1)).strip())
    except Uncertain:
        return False


def _git(argv, ctx, alias_depth=0, env=None):
    env = env or {}
    cwd = ctx.cwd
    i = 0
    cfg_keys, top_flags = [], []
    while i < len(argv):
        w = argv[i]
        t = w.text
        if t.startswith(("--exec-path", "--config-env", "--paginate")) or t in ("-p",):
            top_flags.append(t.split("=", 1)[0])
        if t == "-C":
            if i + 1 >= len(argv):
                raise ParseError("git -C without a path")
            ps = resolve(argv[i + 1], cwd)
            cwd = ps[0]
            i += 2
            continue
        if t == "-c":
            if i + 1 < len(argv):
                cfg_keys.append(argv[i + 1].text.split("=", 1)[0])
            if i + 1 < len(argv) and argv[i + 1].text.startswith("alias."):
                k, _, v = argv[i + 1].text.partition("=")
                ctx.git_aliases[k[6:]] = v
            i += 2
            continue
        if t.startswith(("--git-dir", "--work-tree", "--namespace")):
            cwd = None
            i += 1 if "=" in t else 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        break
    if i >= len(argv):
        return
    sub = argv[i].text
    rest = argv[i + 1:]
    texts = [w.text for w in rest]

    def repo():
        if cwd is None:
            raise Uncertain("git with --git-dir/--work-tree or an unknown directory")
        if not protect_root(cwd):
            return None
        return find_repo(cwd)

    def need(desc, probs):
        ctx.problems.extend(f"git {sub}: {desc}: {p}" for p in probs)

    if GIT_READONLY:
        if sub in GIT_BUILTINS or not (ctx.git_aliases.get(sub) or _git_alias(sub, cwd)):
            why = git_readonly_problem(sub, texts, cfg_keys, top_flags, env)
        else:                                                   # an alias: checked again as what it expands to
            why = git_readonly_problem("show", [], cfg_keys, top_flags, env)
        if why:
            ctx.problems.append(f"git {sub}: this session may only read with git ({why})")
            return
    if sub not in GIT_BUILTINS:
        if alias_depth > 4:
            raise Uncertain("git alias recursion")
        val = ctx.git_aliases.get(sub)
        r = None
        if val is None and cwd and os.path.isdir(cwd):
            r = find_repo(cwd) if protect_root(cwd) else None
            out = git(r or cwd, "config", "--get", f"alias.{sub}", ok_codes=(0, 1)) if (r or protect_root(cwd)) else ""
            val = out.strip() or None
        if val is None:
            return
        if val.startswith("!"):
            analyze_script(val[1:] + " " + " ".join(shlex.quote(x) for x in texts), ctx)
            return
        expanded = [Word(x) for x in shlex.split(val)] + rest
        sub_ctx_cwd, ctx.cwd = ctx.cwd, cwd
        try:
            _git(expanded, ctx, alias_depth + 1, env)
        finally:
            ctx.cwd = sub_ctx_cwd
        return

    def paths_after_dd():
        if "--" in texts:
            return rest[texts.index("--") + 1:]
        return None

    def resolve_all(ws):
        out = []
        for w in ws:
            out += resolve(w, cwd)
        return out

    def dirty(paths=None, untracked=False):
        r = repo()
        if not r:
            return []
        return [e[3:] for e in status_entries(r, paths, untracked=untracked)]

    for k, w in enumerate(rest):
        if w.text == "--output" and k + 1 < len(rest):
            ctx.target(rest[k + 1], "overwrite")
        elif w.text.startswith("--output="):
            ctx.target(Word(w.text.split("=", 1)[1]) if not w.dynamic else w, "overwrite")
    if sub in ("filter-branch", "filter-repo"):
        need("rewrites the whole history", ["always needs the owner"])
        return
    if sub == "reflog" and texts and texts[0] in ("expire", "delete"):
        need("drops reflog entries (the only record of unreachable commits)", ["always needs the owner"])
        return
    if sub == "gc" and any(t.startswith("--prune") and t not in ("--prune",) for t in texts):
        need("prunes unreachable objects", ["--prune=<date> always needs the owner"])
        return
    if sub == "prune":
        need("prunes unreachable objects", ["always needs the owner"])
        return
    if sub in ("update-ref", "checkout-index", "read-tree", "symbolic-ref", "replace"):
        if sub == "read-tree" and not ({"-u", "--reset"} & set(texts)):
            return
        if sub == "checkout-index" and not ({"-f", "--force", "-a", "--all"} & set(texts)):
            return
        if sub in ("symbolic-ref", "replace") and len([t for t in texts if not t.startswith("-")]) < 2 and "-d" not in texts:
            return
        need("low-level ref/worktree rewrite", ["always needs the owner"])
        return
    if sub == "push":
        bad = [t for t in texts if t in ("-f", "--force", "-d", "--delete", "--mirror", "--prune")
               or t.startswith("--force-with-lease") or t.startswith("--force-if-includes")
               or (not t.startswith("-") and (t.startswith("+") or t.startswith(":")))]
        bad += [t for t in texts if re.match(r"^-[a-zA-Z]*[fd][a-zA-Z]*$", t)]
        lease = [t for t in bad if t.startswith(("--force-with-lease", "--force-if-includes"))]
        if bad and len(lease) == len(bad) and cwd and protect_root(cwd) and task_worktree(find_repo(cwd)):
            bad = []                                            # the worker's own branch; the publishing hook checks it
        if bad:
            need("force/delete on the remote", [f"{' '.join(bad)} always needs the owner"])
        return
    r = repo()
    if r is None:
        return                                                  # not under a protected root, or not a repo
    if sub == "clean":
        flags, args = _opts_and_args(rest, takes_arg={"-e", "--exclude"})
        if {"-n", "--dry-run"} & flags or "-X" in flags:
            return
        paths = resolve_all(args) or [cwd]
        ents = [e for e in status_entries(r, paths, untracked=True) if e.startswith("??")]
        need("deletes untracked files", [e[3:] for e in ents][:20])
        return
    if sub == "reset":
        flags, args = _opts_and_args(rest)
        pd = paths_after_dd()
        if pd is not None or not args and not ({"--hard", "--keep", "--merge"} & flags):
            return
        target = args[0].text if args else "HEAD"
        if args and args[0].dynamic:
            raise Uncertain("git reset to a non-static commit")
        if args and not git(r, "rev-parse", "-q", "--verify", target + "^{commit}", ok_codes=(0, 1)).strip():
            return                                              # paths, not a commit: index only
        if {"--hard", "--keep", "--merge"} & flags:
            need("discards uncommitted changes", dirty()[:20])
        elif "--soft" in flags and task_worktree(r):
            return                                              # the worker's own branch: the reflog keeps it
        if args and unpushed_commits(r, "HEAD", target):
            need("moves the branch off commits not on any remote", [f"HEAD has unpushed commits not in {target}"])
        return
    if sub in ("checkout", "switch"):
        flags, args = _opts_and_args(rest, takes_arg={"-b", "-B", "--orphan", "-c", "-C", "--conflict"})
        force = bool({"-f", "--force", "--discard-changes"} & flags)
        for i2, w in enumerate(rest):
            if w.text in ("-B", "-C") and i2 + 1 < len(rest):
                b = rest[i2 + 1].text
                if git(r, "rev-parse", "-q", "--verify", "refs/heads/" + b, ok_codes=(0, 1)).strip() and \
                        unpushed_commits(r, "refs/heads/" + b):
                    need("resets a branch with unpushed commits", [b])
        if force:
            need("discards uncommitted changes", dirty()[:20])
        if sub == "switch":
            return
        pd = paths_after_dd()
        if pd is not None:
            tree = [a for a in args if a not in pd]
            ps = resolve_all(pd) or [cwd]
            need("overwrites working-tree files", dirty(ps, untracked=bool(tree))[:20])
            return
        if not args:
            return
        first = args[0]
        if not first.dynamic and git(r, "rev-parse", "-q", "--verify", first.text + "^{commit}", ok_codes=(0, 1)).strip():
            pathw = args[1:]
            if pathw:
                need("overwrites working-tree files", dirty(resolve_all(pathw), untracked=True)[:20])
            return
        need("overwrites working-tree files", dirty(resolve_all(args))[:20])
        return
    if sub == "restore":
        flags, args = _opts_and_args(rest, takes_arg={"-s", "--source"})
        if ({"-S", "--staged"} & flags) and not ({"-W", "--worktree"} & flags):
            return
        src = bool({"-s", "--source"} & flags) or any(t.startswith("--source=") for t in texts)
        need("overwrites working-tree files", dirty(resolve_all(args) or [cwd], untracked=src)[:20])
        return
    if sub == "stash":
        op = texts[0] if texts else "push"
        if op in ("drop", "clear"):
            if git(r, "rev-parse", "-q", "--verify", "refs/stash", ok_codes=(0, 1)).strip():
                need("deletes stashed work", ["stash entries exist"])
        return
    if sub == "branch":
        flags, args = _opts_and_args(rest, takes_arg={"-u", "--set-upstream-to", "--contains", "--merged",
                                                      "--no-merged", "--points-at", "--format", "--sort"})
        names = [a.text for a in args]
        if {"-r", "--remotes"} & flags:
            return
        victims = []
        if {"-d", "-D", "--delete"} & flags:
            victims = names
        elif {"-f", "--force"} & flags and names:
            victims = names[:1]
        elif {"-M", "-C"} & flags and len(names) >= 2:
            victims = names[-1:]
        for b in victims:
            ref = "refs/heads/" + b
            if not git(r, "rev-parse", "-q", "--verify", ref, ok_codes=(0, 1)).strip():
                continue
            up = git(r, "for-each-ref", ref, "--format=%(upstream)%00%(upstream:track)").strip().split("\0")
            if unpushed_commits(r, ref):
                need("deletes or moves a branch", [f"{b} has commits not on any remote"])
            elif not up[0]:
                need("deletes or moves a branch", [f"{b} has no upstream"])
            elif len(up) > 1 and "ahead" in up[1]:
                need("deletes or moves a branch", [f"{b} is {up[1]}"])
        return
    if sub == "rebase":
        if {"--continue", "--edit-todo", "--show-current-patch"} & set(texts):
            return
        if {"--abort", "--quit"} & set(texts):
            need("abandons the rebase in progress", dirty()[:20])
            return
        interactive = any(t in ("-i", "--interactive") or re.match(r"^-[a-zA-Z]*i[a-zA-Z]*$", t) for t in texts)
        quiet_editor = env.get("GIT_SEQUENCE_EDITOR") in ("true", ":")
        runs = any(t in ("-x", "--exec") or t.startswith("--exec=") or re.match(r"^-[a-zA-Z]*x", t) for t in texts)
        if task_worktree(r) and not runs and (not interactive or quiet_editor):
            return                                              # the worker's own branch: the reflog keeps it
        if unpushed_commits(r):
            need("rewrites commits not on any remote", ["HEAD has unpushed commits"])
        return
    if sub == "commit":
        if "--amend" in texts and task_worktree(r):
            return                                              # the worker's own branch: the reflog keeps it
        if "--amend" in texts and unpushed_commits(r):
            need("rewrites a commit not on any remote", ["HEAD is not on any remote"])
        return
    if sub in ("merge", "cherry-pick", "revert", "am") and {"--abort", "--quit", "--skip"} & set(texts):
        if sub == "merge" and texts == ["--abort"] and merge_abort_at_remote(r):
            return                                              # D6: nothing unpushed is lost
        need("abandons the operation in progress", dirty()[:20])
        return
    if sub == "worktree":
        if texts and texts[0] == "remove":
            flags, args = _opts_and_args(rest[1:])
            for a in args:
                ctx.target(a, "delete")
        return
    if sub == "rm":
        flags, args = _opts_and_args(rest)
        if "--cached" in flags:
            return
        need("removes files with uncommitted changes", dirty(resolve_all(args))[:20])
        return
    if sub == "mv":
        flags, args = _opts_and_args(rest)
        if {"-f", "--force"} & flags and len(args) >= 2:
            ctx.target(args[-1], "overwrite")
        return
    if sub == "submodule" and texts and texts[0] in ("deinit", "foreach"):
        if texts[0] == "foreach":
            raise Uncertain("git submodule foreach runs commands in each submodule")
        flags, args = _opts_and_args(rest[1:])
        for a in args:
            ctx.target(a, "delete")
        return


# =================================================================== Write / Edit

def _lines(text):
    return Counter(l.strip() for l in (text or "").splitlines() if l.strip())


def _lost(old, new):
    o, n = _lines(old), _lines(new)
    return sum((o - n).values()), sum(o.values())


def analyze_edit(tool, ti):
    path = ti.get("file_path") or ti.get("notebook_path")
    if not isinstance(path, str) or not path:
        raise Uncertain("no file path")
    p = normpath(os.path.expanduser(path), "/")
    if not protect_root(p) or in_free(p) or not os.path.isfile(p) or in_inplace(p):
        return []
    probs = subtree_problems(p, Budget(), "overwrite")
    if not probs:
        return []                                               # clean tracked or ignored file
    try:
        with open(p, encoding="utf-8") as fh:
            cur = fh.read()
    except (OSError, UnicodeDecodeError):
        return probs + ["the current file is binary or unreadable"]
    if tool == "Write":
        lost, total = _lost(cur, ti.get("content") or "")
        if total and (not _lines(ti.get("content")) or lost > WRITE_MAX_LOST
                      or (lost >= WRITE_MIN_LOST and lost / total >= WRITE_LOST_FRAC)):
            return probs[:3] + [f"this Write drops {lost} of {total} non-blank lines"]
        return []
    if tool == "Edit":
        old, new = ti.get("old_string") or "", ti.get("new_string") or ""
        lost, _ = _lost(old, new)
        if ti.get("replace_all") and old:
            lost *= max(1, cur.count(old))
        if lost > EDIT_MAX_DROPPED:
            return probs[:3] + [f"this Edit drops {lost} non-blank lines (limit {EDIT_MAX_DROPPED})"]
        return []
    if tool == "NotebookEdit":
        mode = ti.get("edit_mode") or "replace"
        if mode == "insert":
            return []
        try:
            nb = json.loads(cur)
            cells = nb.get("cells") or []
            cid = ti.get("cell_id")
            cell = next((c for c in cells if c.get("id") == cid), None)
            if cell is None and isinstance(cid, str) and re.fullmatch(r"cell-\d+", cid):
                cell = cells[int(cid[5:])]
            src = cell.get("source") if cell else None
            old = "".join(src) if isinstance(src, list) else (src or "")
        except Exception:
            return probs[:3] + ["cannot read the notebook cell being changed"]
        if cell is None:
            return probs[:3] + ["cannot find the notebook cell being changed"]
        lost, _ = _lost(old, "" if mode == "delete" else ti.get("new_source") or "")
        if lost > EDIT_MAX_DROPPED:
            return probs[:3] + [f"this NotebookEdit drops {lost} non-blank lines (limit {EDIT_MAX_DROPPED})"]
        return []
    return []


# =================================================================== approvals

def approval_key(tool, ti):
    if tool in ("Bash", "Monitor"):
        return ti.get("command") or ""
    path = ti.get("file_path") or ti.get("notebook_path") or ""
    if tool == "Write":
        h = hashlib.sha256((ti.get("content") or "").encode()).hexdigest()[:16]
    elif tool == "Edit":
        blob = f"{ti.get('old_string')}\0{ti.get('new_string')}\0{bool(ti.get('replace_all'))}"
        h = hashlib.sha256(blob.encode()).hexdigest()[:16]
    else:
        blob = f"{ti.get('cell_id')}\0{ti.get('edit_mode')}\0{ti.get('new_source')}"
        h = hashlib.sha256(blob.encode()).hexdigest()[:16]
    return f"{tool} {path} sha256:{h}"


def _state(name):
    p = os.path.join(STATE_DIR, name)
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _save_state(name, data):
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    p = os.path.join(STATE_DIR, name)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, p)


def find_approval(key, now_ms=None):
    """An unused owner approval for exactly `key`, consumed on success. Returns
    (granted: bool, note: str)."""
    now_ms = now_ms or int(time.time() * 1000)
    h = approval.key_hash(key)
    try:
        cfg = approval.load_config()
    except (OSError, ValueError) as e:
        return False, f"cannot read config.json ({e})"
    msgs = os.path.join(AGENT_HOME, "messages.jsonl")
    consumed, claims = _state("consumed.json"), _state("claims.json")
    ttl_ms = approval.TTL_HOURS * 3_600_000
    notes = []
    for req in approval.read_requests(h):
        ask = req.get("ask_ts")
        if not isinstance(ask, int) or isinstance(ask, bool):
            notes.append(f"{req['id']}: no `sent` timestamp recorded")
            continue
        if str(ask) in consumed:
            notes.append(f"{req['id']}: that approval was already used")
            continue
        if claims.get(str(ask), h) != h:
            notes.append(f"{req['id']}: message {ask} already belongs to another request")
            continue
        claims.setdefault(str(ask), h)
        if now_ms > ask + ttl_ms:
            notes.append(f"{req['id']}: expired")
            continue
        v = approval.verdict(approval.owner_responses(req["id"], h, ask, cfg, msgs))
        if v is None:
            notes.append(f"{req['id']}: no owner answer yet")
            continue
        if v[0] == "decline":
            notes.append(f"{req['id']}: the owner DECLINED ({v[2]})")
            consumed[str(ask)] = {"hash": h, "owner_ts": v[1], "verdict": "decline", "at": now_ms}
            continue
        consumed[str(ask)] = {"hash": h, "owner_ts": v[1], "verdict": "approve", "at": now_ms, "id": req["id"]}
        _save_state("consumed.json", consumed)
        _save_state("claims.json", claims)
        return True, f"approved by the owner ({v[2]}, message {v[1]}) for request {req['id']}"
    _save_state("claims.json", claims)
    _save_state("consumed.json", consumed)
    return False, "; ".join(notes)


# =================================================================== main

def audit(rec):
    try:
        os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
        rec = dict(rec, at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        with open(os.path.join(STATE_DIR, "guard.log"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def deny_message(reasons, key, uncertain=False):
    hooks = os.path.dirname(os.path.realpath(__file__))
    head = ("BLOCKED by the deletion guardrail: it cannot tell what this would delete, so it fails closed."
            if uncertain else "BLOCKED by the deletion guardrail: this would destroy unpushed content.")
    lines = [head] + [f"  - {r}" for r in reasons[:12]]
    if len(reasons) > 12:
        lines.append(f"  - ... and {len(reasons) - 12} more")
    lines += ["",
              "Prefer a way that keeps the content (commit it, move it within the repo, or leave it). "
              "If it really must go, ask the owner:",
              f"  1. python3 {hooks}/approval.py request --cmd {shlex.quote(key)}",
              "  2. send the DM it prints with send.py --to <owner>, then",
              "     python3 " + hooks + "/approval.py sent <id> --ts <timestamp send.py printed>",
              "  3. when the owner reacts with a thumbs-up (or quotes the ask and says approve), retry the",
              "     EXACT same command or edit. The approval is single-use and expires "
              f"{approval.TTL_HOURS:g}h after the ask."]
    return "\n".join(lines)


def decide(data):
    """Returns (decision, reason). decision is 'allow' or 'deny'."""
    tool = data.get("tool_name") or ""
    ti = data.get("tool_input") or {}
    cwd = data.get("cwd") or os.getcwd()
    uncertain = False
    creates, trees, chain = [], set(), None
    try:
        if tool in ("Bash", "Monitor"):
            cmd = ti.get("command")
            if not isinstance(cmd, str):
                if tool == "Monitor":
                    return "allow", "monitor without a shell command"
                raise Uncertain("no command")
            ctx = Ctx(os.path.realpath(cwd))
            if fast_path(cmd):
                return "allow", "read-only fast path"
            chain = ctx
            analyze_script(cmd, ctx)
            probs, creates, trees = ctx.problems, ctx.creates, ctx.trees
        elif tool in ("Write", "Edit", "NotebookEdit"):
            probs = analyze_edit(tool, ti)
            fp = ti.get("file_path") or ti.get("notebook_path")
            if CREATED_LEDGER and tool != "Edit" and isinstance(fp, str) and os.path.isabs(fp):
                p = normpath(os.path.expanduser(fp), "/")
                if protect_root(p) and not os.path.lexists(p) and not in_free(p):
                    creates = [p]
        else:
            return "allow", "tool not guarded"
    except Uncertain as e:
        probs, uncertain = [str(e)], True
    except Exception as e:                                       # a bug must not open the gate
        probs, uncertain = [f"guardrail internal error: {type(e).__name__}: {e}"], True
    if not probs:
        if creates:
            record_pending(data, creates, trees)
        return "allow", "no unpushed content affected"
    key = approval_key(tool, ti)
    granted, note = find_approval(key)
    if granted:
        return "allow", note + " | was: " + "; ".join(probs[:5])
    msg = deny_message(probs, key, uncertain)
    if chain is not None and chain.parts > 1:
        parts = [chain.blocked_uncertain] if uncertain and chain.blocked_uncertain else chain.blocked_parts
        if parts:
            msg += ("\n\nBlocked part" + ("s" if len(parts) > 1 else "") + " of this chained command: "
                    + "; ".join(f"`{x}`" for x in parts[:5]) + ". Nothing in the command ran, the other parts "
                    "included: run those again on their own, without the blocked part.")
    if note:
        msg += f"\n(approval status: {note})"
    return "deny", msg


_FAST_RE = re.compile(r"[`$<>\\]|\b(xargs|eval|exec)\b")


def fast_path(cmd):
    """Obviously read-only: every command in a simple chain is a read-only tool or a
    read-only git subcommand, with no redirections, substitutions or expansions."""
    if _FAST_RE.search(cmd) or "\n" in cmd:
        return False
    try:
        cmds = split_commands(lex(cmd, []))
    except ParseError:
        return False
    for c in cmds:
        if c.redirs or not c.words or getattr(c, "env", None):
            return False                                        # VAR=... prefixes get the full analysis
        name = c.words[0].text
        if name in ("cd", "pushd", "awk", "gawk", "mawk", "find", "sed"):
            return False
        if name == "git":
            rest = [w.text for w in c.words[1:]]
            if not rest or rest[0] not in ("status", "log", "diff", "show", "rev-parse", "ls-files",
                                           "blame", "describe", "shortlog", "remote", "for-each-ref",
                                           "grep", "ls-tree"):
                return False
            if any(t.startswith(("--output", "--ext-diff", "--open-files-in-pager")) or
                   (rest[0] == "grep" and t.startswith("-O")) for t in rest):
                return False
            if rest[0] == "remote" and len(rest) > 1 and rest[1] not in ("-v", "show", "get-url"):
                return False
            continue
        if name not in READ_ONLY:
            return False
    return True


def main():
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
    if isinstance(data, dict) and (data.get("hook_event_name") == "PostToolUse"
                                   or os.environ.get("SAS_HOOK_PHASE") == "post"):
        n = confirm_created(data)                 # never blocks: the tool has already run
        if n:
            audit({"tool": data.get("tool_name"), "decision": "created", "what": f"{n} new path(s) recorded"})
        sys.exit(0)
    if not isinstance(data, dict) or "tool_name" not in data:
        decision, reason = "deny", "guardrail: unreadable hook input"
    else:
        decision, reason = decide(data)
    ti = data.get("tool_input") if isinstance(data, dict) else None
    summary = ""
    if isinstance(ti, dict):
        summary = ti.get("command") or ti.get("file_path") or ti.get("notebook_path") or ""
    audit({"tool": data.get("tool_name") if isinstance(data, dict) else None, "decision": decision,
           "what": str(summary)[:500], "reason": reason[:2000]})
    if decision == "deny":
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))
    sys.exit(0)


if __name__ == "__main__":
    main()
