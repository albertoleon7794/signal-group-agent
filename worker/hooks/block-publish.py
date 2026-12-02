#!/usr/bin/env python3
"""Publishing guardrail for the development worker: a Claude Code PreToolUse hook (Bash, Monitor).

With worker.allow_push false it blocks everything that publishes or changes
something outside this machine:
  git push; git send-email;
  gh: anything but read-only subcommands (so gh pr create, gh pr merge, gh release create,
      gh repo edit, ...), and gh api with a mutating method (-X POST/PUT/PATCH/DELETE, or
      fields without -X, which gh sends as POST; GraphQL mutations);
  npm/pnpm/yarn publish (and unpublish, deprecate, dist-tag, owner, access);
  cargo publish, yank, owner; docker/podman/buildah/nerdctl push;
  twine upload, poetry/uv/flit/hatch publish, gem push.
With allow_push true (the default is false; level pr and above set it) exactly these are unlocked:
  - git push of the task's own branch: every refspec's destination (or the checked-out branch,
    for a bare `git push` or HEAD) must be SW_TASK_BRANCH (worker/... when the dispatcher did not
    name one), to SW_TASK_REMOTE when a remote is named; never main or master, and never
    --mirror, --all, --delete, --prune, --tags, --force/-f or +refspecs. --force-with-lease
    (after a rebase) is allowed only to SW_TASK_BRANCH, and a lease that names a ref
    (--force-with-lease=<ref>[:<sha>]) must name SW_TASK_BRANCH. No -u/--set-upstream: the dispatcher
    already set the branch's upstream (the worker cannot write git config in its sandbox);
  - gh pr create, with --base exactly SW_TASK_BASE when the task names a base (and no --base
    otherwise), --head only the task's branch and --repo only SW_TASK_REPO;
  - gh pr edit <N> (--title, --body, --body-file only), gh pr comment <N> (--body,
    --body-file only) and gh pr ready <N> [--undo], where N is the task's PR (SW_TASK_PR) or a PR
    whose head branch is SW_TASK_BRANCH (looked up with SW_GH pr view on the host);
  - a reply to a review thread on that PR: gh api -X POST repos/<owner>/<repo>/pulls/<N>/comments/
    <id>/replies with a body field only (-f body=... or -F body=@file), no tool credit.
Read-only GitHub calls are always allowed: gh pr view/checks/diff/list, gh run view/list, and gh
api GET calls. gh api's flags are read the way gh's own parser reads them (-XPOST, -iXPOST,
-fkey=v), and a call counts as mutating with any method other than GET/HEAD, with fields or
--input and no -X GET, with a GraphQL mutation or a query read from a file, or with a flag this
hook does not know.
In the task's worktree, history may be tidied (commit --amend, reset, rebase) only while
SW_TASK_BRANCH is checked out. gh pr checkout is denied in the owner's own checkouts.

Never rebase or force-push a branch with an open pull request: git rebase, git push
--force-with-lease, and any git pull that does not itself say --no-rebase (config, -c, an include or
GIT_CONFIG_* could make it rebase; the command-line option beats them all) are denied when the task
branch has an open PR. The dispatcher says so (SW_TASK_OPEN_PR=1, for a task
continuing a PR); otherwise the hook asks GitHub (SW_GH pr list --head SW_TASK_BRANCH --state open),
and a lookup that fails counts as an open PR. Once a PR is open, newer work is merged, never rebased.

The one exception is a restack pass on a stacked PR (native GitHub stacked pull requests): the
dispatcher sets SW_TASK_RESTACK=1 and SW_TASK_LEASE_SHA=<the PR head's sha on the remote when the pass
started> only for that pass. Then, on the task's own branch, a non-interactive git rebase is allowed
(never -i/--interactive, --edit-todo, -x/--exec or --root), and so is exactly one kind of forced push:
git push --force-with-lease=<SW_TASK_BRANCH>:<SW_TASK_LEASE_SHA> (refs/heads/ prefix optional). A bare
lease, a lease without that sha, --force, +refspecs and other branches stay denied, and the sign-off
check below covers every rebased commit (they are on no remote yet). A pull that rebases stays denied.

PR base and close: gh pr edit <N> --base <branch> only when the dispatcher allowed exactly that base
(SW_TASK_ALLOW_BASE, from the task's approved --retarget), and gh pr close <N> [--comment ...] only
when it allowed closing (SW_TASK_ALLOW_CLOSE=1, from --close); N must be the task's PR (SW_TASK_PR),
and --delete-branch is always denied.

Read-only GraphQL: gh api graphql with a query, inline or read from a file (-F query=@file), is a
read unless the query text contains "mutation" (or the body comes from --input).

The Agent tool (sub-agents) is allowed, but never with an isolation mode (isolation: worktree or
remote): sub-agents share the task's worktree, where every rule here applies to them too.
gh repo fork is no longer the worker's: the dispatcher sets up the owner's fork (and the `fork`
remote) on the host before the run. Everything else above stays blocked: registry publishing,
releases, image pushes, gh api mutations and every other gh mutation, and above all merging
(gh pr merge, merge endpoints) and closing (gh pr close). Merging is never the worker's: the dispatcher
alone merges, host side, on an approved --merge order (worker/merging.py); nothing here unlocks it.

Tool credit: git commit, gh pr create, gh pr edit and gh pr comment are denied when their
message, title or body (inline, a heredoc in the command, or a -F/--file/--body-file file)
carries a tool-credit line ("Generated with Claude Code", "Co-Authored-By: Claude", the robot
emoji, anthropic.com / claude.com/claude-code links and the like).

Always, whatever allow_push says:
  - The owner's own checkouts are not the worker's: every repo under work_dir (SW_WORK_DIR) outside
    <work_dir>/.wk-worktrees/ counts as one. There, git switch, checkout, restore, reset, stash
    (but list and show), commit, merge, pull, rebase, cherry-pick, revert and am are denied:
    the worker works in its own worktree. Where the directory cannot be worked out (cd to a
    variable, --git-dir, --work-tree, GIT_DIR=...), those commands are denied too;
  - no commit (or merge, cherry-pick, revert, am, rebase) while main or master is checked out:
    the worker works on its own worker/<task>-<slug> branch;
  - no turning commit signing off (--no-gpg-sign, commit.gpgsign / tag.gpgsign overrides);
  - a git push only when every commit it would publish (on the pushed ref and on no remote-tracking ref
    but the dispatcher's keep/ refs: git log <src> --not --exclude=*/keep/* --remotes, i.e. base..HEAD
    for a new branch, a fast-forward, a merge with two parents, a restack or a same-tree force push)
    carries a Signed-off-by: trailer AND a good signature (%G? == G, checked against SW_ALLOWED_SIGNERS,
    the worker's allowed_signers; SW_REQUIRE_SIGNED=0 turns the signature half off, for tests only),
    merge commits included. Those commits are unpushed, so amending them (git commit --amend --no-edit
    -s -S) is allowed;
  - same-tree force push (2026-11-29): with an open PR too, git push
    --force-with-lease=<SW_TASK_BRANCH>:<full 40-hex sha> is allowed when the pushed commit's tree equals
    that sha's tree (git's lease makes it the remote head's tree). It repairs sign-offs or signatures on
    commits already on a pull request without changing a file, so the PR, its reviews and a tree-based
    clearance stay valid. A bare lease, a short sha, --force, +refspecs, another branch and a different
    tree stay denied, and every rewritten commit still passes the sign-off and signature check. To make
    that rewrite, git rebase -S --signoff <base> (both flags, non-interactive, no --onto/--root/--exec)
    is allowed even with an open PR;
  - a git push only when no commit it would publish adds what looks like a secret (secretscan.py:
    known token shapes, a high-entropy value assigned to a token/secret/password/api_key name, an
    added .env, *.pem, id_rsa and the like). The message names file, line and kind and shows at most
    the first 4 characters. There is no allowlist: the worker rewrites its unpushed commits;
  - never a push to keep/<branch>-<sha>: those refs are the dispatcher's (it parks an earlier run's
    unpushed work there on the host, outside this hook, before a task starts);
  - no git aliases defined on the fly (git -c alias.x=..., git config alias.*), which could
    hide any of the above;
  - sign-off everywhere (2026-11-29), at the command, before any commit exists: git commit needs -s
    (--signoff); git merge, rebase, cherry-pick, revert and am need both --signoff (-s) and -S
    (--gpg-sign), unless they make no commit (merge --ff-only/--squash/--no-commit, cherry-pick/revert
    -n/--no-commit, or a --continue/--abort/--skip/--quit of one already started); git pull only with
    --ff-only (never a merge or rebase commit); --no-verify (and commit -n), --no-signoff and
    --no-gpg-sign are refused; so are core.hooksPath (-c, --config-env, git config), a -c or git config
    of user.name/user.email/user.signingkey/gpg.*, the plumbing that writes commits without any hook
    (commit-tree, filter-branch, filter-repo, fast-import, replace), and changing the worker's git config
    environment (GIT_CONFIG_COUNT/KEY_*/VALUE_*/PARAMETERS/GLOBAL/SYSTEM/NOSYSTEM, GIT_COMMITTER_*, env -i,
    env -u GIT_*). The worker's git config (start.sh) points core.hooksPath at its read-only hooks dir,
    whose commit-msg hook (worker/githooks/) refuses a commit message without the worker's own
    Signed-off-by: line; the push check above stays the backstop for anything run from a script;
  - gh pr update-branch and the update-branch API (REST PUT .../update-branch, GraphQL
    updatePullRequestBranch) are always refused: GitHub would write a merge (or rebase) commit with no
    Signed-off-by: trailer on the PR's branch.

Claims (harness 1130, C2/C3; check_claims): with SW_CLAIMS_FILE set, a git push whose own commits (as
unpublished() lists them, merge commits left out) change files another owner claims in claims.md is refused
with CLAIM HOLD, and the hold is recorded in SW_CLAIM_MARKER for the dispatcher (approval and worktree kept);
for an old order, SW_CLAIM_OPEN_PRS adds the files open PRs by anyone already change. Exempt: the claims owner (SW_CLAIMS_OWNER),
work on the claim's landing branch or PR, a merged landing PR, SW_CLAIM_RELEASED=1. Fails open (D7).

Guard changes (2026-11-29): gh label list reads (creating labels stays blocked); a review-thread reply may
also be gh api -X POST repos/<owner>/<repo>/pulls/<N>/comments with only body and a numeric in_reply_to
(without in_reply_to it is a new line comment: blocked); unresolveReviewThread on the task's own worker/ PR,
checked like resolveReviewThread but needing no reply; a {owner}/{repo} placeholder is refused when the task
names its repository; gh run rerun stays blocked (the dispatcher reruns CI, 2 per head sha); and a refused
chained command names the blocked part (nothing in it ran).

Like protect-unpushed.py it fails closed: a command it cannot read (unbalanced quotes, a
variable as the program name next to a publishing word) is denied. It is one layer: with
allow_push false the worker also has no credentials, and git push URLs are rewritten to an
unusable scheme (pushInsteadOf, set by worker/start.sh).

Decision output follows the hook contract: deny prints a permissionDecision "deny" and exits
0; allow prints nothing. Environment: SW_ALLOW_PUSH (0|1; unset means 0, so a
hook run without start.sh's rendering fails closed), SW_HOOK_LOG (optional audit file), and per
task (set by the dispatcher in the task's settings): SW_TASK_BRANCH, SW_TASK_REMOTE, SW_TASK_PR,
SW_GH (the gh binary for PR lookups), SW_TASK_BASE, SW_TASK_REPO, and for a restack pass only
SW_TASK_RESTACK and SW_TASK_LEASE_SHA.

PR actions (2026-11-28), all with allow_push only:
  - gh pr edit <N> --add-reviewer/--add-label/--add-assignee on the task's own PR (as for title and body);
    removing reviewers, labels or assignees stays blocked.
  - resolving a review thread (gh api graphql with only a resolveReviewThread mutation, the thread id inline
    or as its one variable): the thread is read on GitHub here and must be on the task's own worker/ PR in the
    task's repository, with the worker's own reply as its last comment, written since the task started
    (SW_TASK_STARTED). Every other GraphQL mutation stays blocked.
  - gh pr review <N> --comment with one body (--body or --body-file) whose first line is the verdict
    (CLEARED at <sha> / CHANGES at <sha> / NOTE; the sha must be the PR's current head), only on a PR the
    approved work order names with --review-prs (SW_TASK_REVIEW_PRS), in the task's repository. --approve
    is always denied, --request-changes too (it would block the PR), and merging stays blocked.
"""
import datetime, json, os, re, shlex, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))   # not agent-writable (-I drops the script dir)
import secretscan  # noqa: E402
import msgcheck  # noqa: E402  (pure: the commit-message rules, shared with the commit-msg hook and the dispatcher)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))),
                                "scripts"))   # the deployed checkout's scripts/ (not agent-writable either)
import claims  # noqa: E402
import branchprefix  # noqa: E402  (the worker branch prefix: SW_BRANCH_PREFIX from the dispatcher, else the default)

# Claims (harness 1130, C2/C3), set by the dispatcher per task: SW_CLAIMS_FILE (the live claims.md; unset = off),
# SW_CLAIM_REPO (the task's worker repo name), SW_CLAIM_MARKER (where a hold is recorded for the dispatcher, in
# its state dir), SW_CLAIM_BASE_BRANCH and SW_CLAIM_PRS (the task's base branch and its PR/base PR: work on a
# claim's landing branch or PR is exempt), SW_CLAIM_OPEN_PRS (C3: the open-PR snapshot for a part approved more
# than worker.stale_part_hours ago) and SW_CLAIM_RELEASED=1 (the owner released this task's hold with a 👍).
CLAIMS_FILE = os.environ.get("SW_CLAIMS_FILE") or ""
CLAIM_REPO = os.environ.get("SW_CLAIM_REPO") or ""
CLAIM_MARKER = os.environ.get("SW_CLAIM_MARKER") or ""
CLAIM_BASE = os.environ.get("SW_CLAIM_BASE_BRANCH") or ""
CLAIM_PRS = [int(x) for x in (os.environ.get("SW_CLAIM_PRS") or "").split(",") if re.fullmatch(r"[1-9][0-9]{0,7}", x)]
CLAIM_OPEN_PRS = os.environ.get("SW_CLAIM_OPEN_PRS") or ""
CLAIM_RELEASED = os.environ.get("SW_CLAIM_RELEASED") == "1"

ALLOW_PUSH = os.environ.get("SW_ALLOW_PUSH", "0") == "1"
TASK_BRANCH = os.environ.get("SW_TASK_BRANCH") or ""
TASK_REMOTE = os.environ.get("SW_TASK_REMOTE") or ""
TASK_PR = os.environ.get("SW_TASK_PR") or ""
TASK_BASE = os.environ.get("SW_TASK_BASE") or ""       # the base branch a new PR must target (task.py --base)
TASK_REPO = os.environ.get("SW_TASK_REPO") or ""       # owner/name of the PR's repository (upstream)
GH = os.environ.get("SW_GH") or "gh"
OPEN_PR = os.environ.get("SW_TASK_OPEN_PR") == "1"     # the dispatcher knows the task branch has an open PR
ALLOW_BASE = os.environ.get("SW_TASK_ALLOW_BASE") or ""   # gh pr edit --base <this>, from an approved --retarget
ALLOW_CLOSE = os.environ.get("SW_TASK_ALLOW_CLOSE") == "1"  # gh pr close, from an approved --close
# gh pr review --comment on exactly these PRs (another side's, e.g. the partner team's), from an approved --review-prs
REVIEW_PRS = {x for x in (os.environ.get("SW_TASK_REVIEW_PRS") or "").split(",") if re.fullmatch(r"[1-9][0-9]{0,7}", x)}
TASK_STARTED = os.environ.get("SW_TASK_STARTED") or ""   # ISO time the task started (resolving threads)
# A restack pass on a stacked PR: rebase and one lease-pinned force-push to the task branch (see above).
LEASE_SHA = (os.environ.get("SW_TASK_LEASE_SHA") or "").lower()
RESTACK = (os.environ.get("SW_TASK_RESTACK") == "1" and bool(re.fullmatch(r"[0-9a-f]{40}", LEASE_SHA))
           and bool(os.environ.get("SW_TASK_BRANCH")))
# Signatures (2026-11-29): every commit a push would publish must have a good signature (%G? == G) as
# well as a Signed-off-by: trailer. Always on; SW_REQUIRE_SIGNED=0 counts only with SW_TEST_MODE=1 (the test helper): a hook
# rendered without it fails closed. SW_ALLOWED_SIGNERS (from the dispatcher: the worker's allowed_signers,
# rendered by start.sh) is passed to git explicitly, so the check does not depend on the hook inheriting
# the task's GIT_CONFIG_* environment.
REQUIRE_SIGNED = not (os.environ.get("SW_TEST_MODE") == "1" and os.environ.get("SW_REQUIRE_SIGNED") == "0")
ALLOWED_SIGNERS = os.environ.get("SW_ALLOWED_SIGNERS") or ""
SHA40 = re.compile(r"[0-9a-f]{40}")
REBASE_INTERACTIVE = {"-i", "--interactive", "--edit-todo", "-x", "--exec", "--root"}
# Tool-credit lines that must never reach a commit or PR (case-insensitive).
CREDIT = re.compile(r"generated (with|by)\s+\[?(claude|anthropic|an? ai\b|ai\b)|co-authored-by:[^\n]*(claude|anthropic)|"
                    r"\U0001F916|anthropic\.com|claude\.(ai|com)/(code|claude-code)|noreply@anthropic", re.I)
WORK_DIR = os.path.normpath(os.environ.get("SW_WORK_DIR") or os.path.expanduser("~/worker-repos"))
WORKTREES = os.path.join(WORK_DIR, ".wk-worktrees")
# Changes a checkout's branch, index or files, or commits there: never in the owner's own checkout.
MAIN_CHECKOUT_BLOCKED = {"switch", "checkout", "restore", "reset", "stash", "commit", "merge", "pull", "rebase",
                         "cherry-pick", "revert", "am"}
GIT_ENV = re.compile(r"^GIT_(DIR|WORK_TREE|COMMON_DIR|INDEX_FILE)=")
# Environment that would replace the worker's git config (core.hooksPath, signing, identity) or the identity
# its Signed-off-by: line must match: never set, exported or unset in the worker.
GIT_CFG_ENV = re.compile(r"^GIT_(CONFIG(_[A-Z0-9_]*)?|COMMITTER_(NAME|EMAIL)|EXEC_PATH|TEMPLATE_DIR)$")
# Config the worker never overrides: its hooks dir and its signing and identity.
LOCKED_CONFIG = re.compile(r"^(core\.hookspath|user\.(name|email|signingkey|usesigningkey)|gpg\..*|commit\.gpgsign|"
                           r"tag\.gpgsign|trailer\..*|format\.signoff)$", re.I)
# Plumbing that writes commits (or replaces them) without a commit-msg hook and without -s.
COMMIT_PLUMBING = {"commit-tree", "filter-branch", "filter-repo", "fast-import", "replace"}
SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}
WATCHED = {"git", "gh", "npm", "pnpm", "yarn", "cargo", "docker", "podman", "buildah", "nerdctl",
           "twine", "poetry", "uv", "flit", "hatch", "gem"}
PY_PUBLISH = {"twine": "upload", "poetry": "publish", "uv": "publish", "flit": "publish", "hatch": "publish",
              "gem": "push"}
PUSH_OPTS_WITH_ARG = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
SENSITIVE = re.compile(r"push|publish|release|merge|\bapi\b|\bpr\b|send-email|yank|\bfork\b|"
                       r"\b(switch|checkout|restore|reset|stash|commit|rebase|cherry-pick|revert|pull)\b", re.I)
MAIN = re.compile(r"(^|[:/+])(main|master)$")
GIT_ARG_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
                "--exec-path"}
COMMITTING = {"commit", "merge", "cherry-pick", "revert", "am", "rebase"}
# gh subcommands that only read. Everything else counts as a GitHub mutation.
GH_READ = {
    "pr": {"list", "view", "diff", "checks", "status", "checkout"},
    "issue": {"list", "view", "status"},
    "repo": {"view", "list", "clone"},
    "release": {"list", "view", "download"},
    "run": {"list", "view", "watch", "download"},
    "workflow": {"list", "view"},
    "label": {"list"},                                 # 2026-11-29: reading labels; creating them stays blocked
    "search": None, "status": None, "help": None, "browse": None, "version": None, "--version": None,
    "--help": None, "auth": {"status"},
}
GH_FLAGS_WITH_ARG = {"-R", "--repo", "--hostname"}
NPM_PUBLISH = {"publish", "unpublish", "deprecate", "dist-tag", "owner", "access"}


class Deny(Exception):
    pass


FULL_COMMAND = [""]                                   # the whole Bash command (heredocs included)
TOP_PART = [None, 0]                                  # the top-level simple command being checked, and how many


def credit_in(text):
    m = CREDIT.search(text or "")
    return m.group(0) if m else None


def read_msg_file(path, cwd):
    """Contents of a message/body file named on the command line ('' when unreadable or stdin)."""
    if not path or path == "-":
        return ""
    p = os.path.expanduser(path)
    if not os.path.isabs(p):
        if cwd is None:
            return ""
        p = os.path.join(cwd, p)
    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            return fh.read(1 << 20)
    except OSError:
        return ""


def check_credit(what, args, file_flags, cwd):
    """Deny a commit or PR text carrying a tool-credit line: inline args, the whole command (for
    heredocs and $(cat <<EOF ...)), and any message file it names."""
    texts = [FULL_COMMAND[0]] + list(args)
    i = 0
    while i < len(args):
        a = args[i]
        if a in file_flags and i + 1 < len(args):
            texts.append(read_msg_file(args[i + 1], cwd))
            i += 2
            continue
        for f in file_flags:
            if f.startswith("--") and a.startswith(f + "="):
                texts.append(read_msg_file(a.split("=", 1)[1], cwd))
        i += 1
    for t in texts:
        hit = credit_in(t)
        if hit:
            raise Deny(f"{what} carries a tool-credit line ({hit!r}): remove every AI, Claude or tool attribution "
                       "(\"Generated with ...\", \"Co-Authored-By: Claude ...\", the robot emoji, anthropic.com or "
                       "claude.com links) from the message, title or body, then run it again")


def check_header_words(what, args, cwd):
    """Deny a PR title or body with a line that starts with a git header word (B2, finding 31): a merge
    queue builds its squash commit from them, and GitHub then signs that commit wrongly and ejects the PR.
    Inline args, the whole command (heredocs) and any body file it names (-F / --body-file)."""
    texts = [FULL_COMMAND[0]] + list(args) + [read_msg_file(v, cwd) for v in flag_values(args, "-F", "--body-file")]
    for t in texts:
        hit = msgcheck.text_problems(t)
        if hit:
            raise Deny(f"{what} is blocked: its title or body has {hit[0]}. A merge queue builds its squash commit "
                       "from the PR's title and body, and a line starting with "
                       f"{'/'.join(msgcheck.HEADER_WORDS)} and a space gets that commit signed wrongly and the PR "
                       "ejected. Reword or indent that line, then run it again")


def segments(cmd):
    """Simple commands of a shell line, as token lists. Newlines and backticks also separate."""
    lex = shlex.shlex(cmd.replace("\n", " ; ").replace("`", " ; "), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        toks = list(lex)
    except ValueError as e:
        raise Deny(f"cannot read this command ({e}); write it without unbalanced quotes")
    seg, out = [], []
    for t in toks:
        if t and all(c in "();<>|&" for c in t):
            if seg:
                out.append(seg)
            seg = []
            if t in ("<", ">", ">>", "<<", "<<<", ">|", "&>", "&>>"):
                seg = ["__redirect__"]
        else:
            seg.append(t)
    if seg:
        out.append(seg)
    return [[t for t in s if t != "__redirect__"] for s in out if s != ["__redirect__"]]


def base(tok):
    return os.path.basename(tok)


def under(p, root):
    return p == root or p.startswith(root.rstrip("/") + "/")


def main_checkout(d):
    """True when `d` is (in) one of the owner's checkouts: under work_dir but not under .wk-worktrees.
    An unknown directory (None) counts as one: fail closed."""
    if d is None:
        return True
    rd = os.path.realpath(d)
    if under(rd, os.path.realpath(WORKTREES)) or under(os.path.normpath(d), WORKTREES):
        return False
    return under(rd, os.path.realpath(WORK_DIR)) or under(os.path.normpath(d), WORK_DIR)


def head_branch(d):
    """The branch checked out in the repo containing `d` ('' when not on a branch or unknown)."""
    if d is None:
        return ""
    d = os.path.abspath(d)
    while True:
        g = os.path.join(d, ".git")
        if os.path.isdir(g):
            break
        if os.path.isfile(g):
            try:
                with open(g, encoding="utf-8") as fh:
                    line = fh.read(4096).strip()
            except OSError:
                return ""
            if not line.startswith("gitdir:"):
                return ""
            g = os.path.normpath(os.path.join(d, line[7:].strip()))
            break
        parent = os.path.dirname(d)
        if parent == d:
            return ""
        d = parent
    try:
        with open(os.path.join(g, "HEAD"), encoding="utf-8") as fh:
            ref = fh.read(4096).strip()
    except OSError:
        return ""
    return ref[len("ref: refs/heads/"):] if ref.startswith("ref: refs/heads/") else ""


_OPEN = []


def branch_has_open_pr():
    """Whether the task branch has an open pull request: the dispatcher's word (SW_TASK_OPEN_PR), else a
    lookup on GitHub. No task branch, or a lookup that fails, counts as yes (fail closed). Without
    allow_push no PR can exist for the worker's branch, so no."""
    if OPEN_PR:
        return True
    if not ALLOW_PUSH:
        return False
    if not TASK_BRANCH:
        return True
    if _OPEN:
        return _OPEN[0]
    cmd = [GH, "pr", "list", "--head", TASK_BRANCH, "--state", "open", "--json", "number", "--jq", "length"] \
        + (["--repo", TASK_REPO] if TASK_REPO else [])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        ans = r.returncode != 0 or r.stdout.strip() != "0"
    except (OSError, subprocess.SubprocessError):
        ans = True
    _OPEN.append(ans)
    return ans


NO_REWRITE = ("{what} is blocked: {branch} has an open pull request, so its history is never rewritten "
              "(reviewers' comments and stacked PRs depend on it). Bring in newer work with `git fetch` and "
              "`git merge --no-ff -S --signoff origin/<base>` (a signed, signed-off merge commit), then a plain "
              "`git push`")


def pull_rebases(rest, configs):
    """Whether a git pull may rebase. Config can make a plain pull rebase (pull.rebase, branch.*.rebase,
    an include, GIT_CONFIG_* in the environment), so with an open PR a pull must say --no-rebase (or
    --rebase=false) itself: the command line beats config. The last such option counts."""
    last = None
    for a in rest:
        if a in ("-r", "--rebase") or (a.startswith("--rebase=") and a.split("=", 1)[1].lower() != "false"):
            last = "rebase"
        elif a in ("--no-rebase", "--rebase=false"):
            last = "merge"
        elif re.match(r"^-[a-zA-Z]+$", a) and "r" in a[1:]:
            last = "rebase"
    return last != "merge"


def signoff_rebase(rest):
    """A sign-off and signature repair: a non-interactive `git rebase` that says both --signoff and -S
    (or --gpg-sign), with no --onto, --root, --exec or interactive option. Allowed even with an open PR:
    replayed on the same base it changes no file, and its push is then allowed only as a same-tree force
    push (check_push()), so anything else it might change can never reach the pull request."""
    if "--signoff" not in rest or not any(a == "-S" or a == "--gpg-sign" or a.startswith("--gpg-sign=")
                                          for a in rest):
        return False
    return not any(a in REBASE_INTERACTIVE or a.startswith(("--exec=", "--interactive=", "--onto"))
                   or (re.match(r"^-[a-zA-Z]+$", a) and ("i" in a[1:] or "x" in a[1:])) for a in rest)


def locked_config(kv):
    """Deny a command-line config (git -c k=v, --config-env k=VAR) of the worker's locked keys."""
    k = kv.split("=", 1)[0].strip()
    if LOCKED_CONFIG.match(k):
        raise Deny(f"git -c {k} is blocked in the worker: its hooks dir (core.hooksPath), signing and identity are "
                   "set by the harness and never overridden. Commit with `git commit -s`; if the commit-msg hook "
                   "or signing refuses, fix the message (add your Signed-off-by: line with -s) or report it")


def check_git_config(rest):
    """git config: reading is fine; writing (or unsetting) a locked key is not, in any scope."""
    words = [a for a in rest if not a.startswith("-")]
    if words[:1] in (["get"], ["list"]) or any(a in ("--get", "--get-all", "--get-regexp", "-l", "--list",
                                                     "--show-origin", "--show-scope") for a in rest):
        return
    writes = {"--unset", "--unset-all", "--add", "--replace-all"}
    if words[:1] in (["set"], ["unset"]):
        keys = words[1:2]
    else:
        keys = words[:1] if len(words) > 1 or writes & set(rest) else []   # `git config <key>` only reads
    for k in keys:
        if LOCKED_CONFIG.match(k):
            raise Deny(f"git config {k} is blocked in the worker: its hooks dir (core.hooksPath), signing and "
                       "identity are set by the harness and never changed")


def _long(a, full, least):
    """Whether `a` (before any =value) is `full` or an abbreviation git would accept, at least `least` long."""
    a = a.split("=", 1)[0]
    return a.startswith("--") and len(a) >= least and full.startswith(a)


# Options that take the next word as their value (so a message such as -m "--no-verify" is not an option).
SIGN_VALUE_OPTS = {"--message", "--file", "--author", "--date",
                   "--template", "--reuse-message", "--reedit-message", "--fixup", "--trailer",
                   "--cleanup", "--pathspec-from-file", "--strategy", "--strategy-option", "--onto", "--exec",
                   "--into-name", "--mainline", "--patch-format", "--resolvemsg", "--whitespace", "--empty"}
SHORT_WITH_VALUE = {"commit": "mFcCt", "merge": "mFXsS", "rebase": "XsSx", "cherry-pick": "XmS",
                    "revert": "XmS", "am": "CpS"}
NO_COMMIT = {"merge": ("--ff-only", "--squash", "--no-commit"), "cherry-pick": ("-n", "--no-commit"),
             "revert": ("-n", "--no-commit")}
CONTROL = ("--continue", "--abort", "--skip", "--quit", "--show-current-patch")
SIGN_HOW = {"commit": "`git commit -s ...` (signing is automatic)",
            "merge": "`git merge --no-ff -S --signoff ...`",
            "rebase": "`git rebase -S --signoff ...`",
            "cherry-pick": "`git cherry-pick -S --signoff ...`",
            "revert": "`git revert -S --signoff ...`",
            "am": "`git am -S --signoff ...`"}


def sign_opts(sub, rest):
    """(flags seen, signoff, gpg) for a committing git command: every option word (values of options that
    take one are skipped; -- ends them), combined short flags split, and whether the LAST of
    -s/--signoff vs --no-signoff, and -S/--gpg-sign vs --no-gpg-sign, turns them on."""
    seen, signoff, gpg, i = [], False, False, 0
    shorts = SHORT_WITH_VALUE.get(sub, "")
    while i < len(rest):
        a = rest[i]
        i += 1
        if a == "--":
            break
        if not a.startswith("-") or a == "-":
            continue
        if a.startswith("--"):
            seen.append(a.split("=", 1)[0])
            if a in ("--signoff",):
                signoff = True
            elif _long(a, "--no-signoff", 7):
                signoff = False
            elif a == "--gpg-sign" or a.startswith("--gpg-sign="):
                gpg = True
            elif _long(a, "--no-gpg-sign", 6):
                gpg = False
            if "=" not in a and a in SIGN_VALUE_OPTS and i < len(rest):
                i += 1                                 # its value
            continue
        for j, ch in enumerate(a[1:]):
            seen.append("-" + ch)
            if ch == "s" and sub in ("commit", "cherry-pick", "revert", "am"):   # merge/rebase -s: --strategy
                signoff = True
            elif ch == "S":
                gpg = True
                break                                  # -S<keyid>: the rest is its value
            elif ch in shorts:
                if j == len(a) - 2 and i < len(rest):
                    i += 1                             # -m msg: the next word is the value
                break
    return seen, signoff, gpg


def check_signing(sub, rest):
    """Sign-off everywhere at the command (see the module docstring)."""
    if sub == "pull":
        ff = [a for a in rest if a in ("--ff-only", "--ff", "--no-ff")]
        if not ff or ff[-1] != "--ff-only" or any(a in ("-r", "--rebase") or a.startswith("--rebase=")
                                                    for a in rest if a != "--rebase=false"):
            raise Deny("git pull is allowed only as `git pull --ff-only` in the worker: a pull that merges or rebases "
                       "writes commits without your sign-off. To bring in newer work, `git fetch`, then "
                       "`git merge --no-ff -S --signoff origin/<base>`")
        return
    if sub not in SIGN_HOW and sub != "stash":
        return
    if any(_long(a, "--no-verify", 6) for a in rest if a != "--"):
        raise Deny(f"git {sub} --no-verify is blocked in the worker: the commit-msg hook that checks your "
                   "Signed-off-by: line always runs")
    if sub == "stash":
        return
    seen, signoff, gpg = sign_opts(sub, rest)
    if sub == "commit" and "-n" in seen:
        raise Deny("git commit -n (--no-verify) is blocked in the worker: the commit-msg hook that checks your "
                   "Signed-off-by: line always runs")
    if any(_long(a, "--no-gpg-sign", 6) for a in seen):
        raise Deny("commit signing cannot be turned off in the worker (--no-gpg-sign)")
    if any(a in CONTROL or a == "--edit-todo" for a in seen) and sub != "commit":
        return                                         # continuing or stopping one already started
    if sub in NO_COMMIT:
        last = [a for a in seen if a in NO_COMMIT[sub] or a in ("--commit", "--no-squash", "--ff", "--no-ff")]
        if last and last[-1] in NO_COMMIT[sub]:
            return                                     # makes no commit
    need_gpg = sub != "commit"                          # git commit is signed by commit.gpgsign
    if not signoff or (need_gpg and not gpg):
        miss = " and ".join(([] if signoff else ["-s" if sub == "commit" else "--signoff"])
                            + ([] if gpg or not need_gpg else ["-S"]))
        raise Deny(f"git {sub} without {miss} is blocked in the worker: every commit it makes, merge commits "
                   f"included, must be signed and signed off. Use {SIGN_HOW[sub]}")


def check_git(args, cwd, env_git_dir=False):
    i, here, elsewhere, configs = 0, cwd, env_git_dir, []
    while i < len(args):
        a = args[i]
        if a.startswith(("--git-dir=", "--work-tree=")):
            elsewhere = True
        if a in GIT_ARG_OPTS and i + 1 < len(args):
            v = args[i + 1]
            if a in ("--git-dir", "--work-tree"):
                elsewhere = True
            if a == "-C":
                if "$" in v:
                    raise Deny("git -C with a variable path: give the path literally")
                here = os.path.join(here, os.path.expanduser(v)) if here is not None else None
            if a in ("-c", "--config-env") and v.lower().startswith("alias."):
                raise Deny("git aliases cannot be defined on the command line in the worker")
            if a in ("-c", "--config-env"):
                configs.append(v)
                locked_config(v)
            i += 2
            continue
        if a.startswith("-"):
            if a.startswith("-c") and a[2:].lower().startswith("alias."):
                raise Deny("git aliases cannot be defined on the command line in the worker")
            if a.startswith("-c") and len(a) > 2:
                configs.append(a[2:])
                locked_config(a[2:])
            if a.startswith("--config-env="):
                locked_config(a.split("=", 1)[1])
            if a.startswith("--exec-path="):
                raise Deny("git --exec-path is blocked in the worker")
            i += 1
            continue
        break
    if i >= len(args):
        return
    sub, rest = args[i], args[i + 1:]
    if sub == "config" and any(t.lower().startswith("alias.") for t in rest):
        raise Deny("defining git aliases is blocked in the worker")
    if sub == "send-email":
        raise Deny("git send-email is blocked in the worker")
    if sub == "config":
        check_git_config(rest)
    if sub in COMMIT_PLUMBING:
        raise Deny(f"git {sub} is blocked in the worker: it writes commits without the commit-msg hook and "
                   "without a sign-off. Make commits with `git commit -s` (merges, rebases, cherry-picks: "
                   "-S --signoff)")
    if sub in COMMITTING and head_branch(here) in ("main", "master"):
        raise Deny(f"git {sub} on {head_branch(here)} is blocked: create and switch to your "
                   f"{branchprefix.current()}<task>-<slug> branch first (git switch -c ...)")
    if sub in MAIN_CHECKOUT_BLOCKED and not (sub == "stash" and rest[:1] in (["list"], ["show"])):
        if elsewhere:
            raise Deny(f"git {sub} with --git-dir, --work-tree or GIT_DIR is blocked in the worker: run it "
                       "in your worktree (cd there or git -C <worktree>)")
        if main_checkout(here):
            raise Deny(f"git {sub} is blocked here: {here if here is not None else 'this directory'} is "
                       f"the owner's own checkout (or cannot be worked out), not your worktree under {WORKTREES}. "
                       f"Work only in your worktree, on your {branchprefix.current()} branch")
    if TASK_BRANCH and (sub in ("rebase", "reset") or (sub == "commit" and "--amend" in rest)) \
            and rest[:1] not in (["--abort"], ["--continue"], ["--quit"]) and head_branch(here) != TASK_BRANCH:
        raise Deny(f"git {sub} here is blocked: rewriting history is allowed only on this task's branch "
                   f"{TASK_BRANCH}, checked out in your worktree")
    if sub == "rebase" and RESTACK:
        bad = [a for a in rest if a in REBASE_INTERACTIVE or a.startswith(("--exec=", "--interactive="))
               or (re.match(r"^-[a-zA-Z]+$", a) and ("i" in a[1:] or "x" in a[1:]))]
        if bad:
            raise Deny(f"git rebase {bad[0]} is blocked: a restack is a plain, non-interactive rebase "
                       "(`git rebase -S --signoff ...`)")
    elif sub == "rebase" and rest[:1] not in (["--abort"], ["--quit"], ["--continue"]) \
            and not signoff_rebase(rest) and branch_has_open_pr():
        raise Deny(NO_REWRITE.format(what="git rebase", branch=TASK_BRANCH or "this branch")
                   + ". To repair missing sign-offs or signatures only, `git rebase -S --signoff <base>` is allowed; "
                   "its push must then be a same-tree force push (see the push refusal for the exact form)")
    if sub == "pull" and any(LOCKED_CONFIG.match(c.split("=", 1)[0]) or c.lower().startswith(("pull.", "branch."))
                             for c in configs):
        raise Deny("git pull with -c pull.* or branch.* is blocked: use `git pull --ff-only` as it is")
    if sub == "pull" and pull_rebases(rest, configs) and branch_has_open_pr():
        raise Deny(NO_REWRITE.format(what="git pull --rebase", branch=TASK_BRANCH or "this branch"))
    if sub == "commit":
        check_credit("git commit", rest, ("-F", "--file"), here)
    check_signing(sub, rest)
    if sub == "push":
        if not ALLOW_PUSH:
            raise Deny("git push is blocked: worker.allow_push is off. Leave the branch for the owner and "
                       "say in your report that it is ready to push")
        srcs = check_push(rest, head_branch(here), here)
        check_signoff(srcs, here)
        check_secrets(srcs, here)
        check_claims(srcs, here)


SIGNOFF = re.compile(r"^Signed-off-by:[ \t]*\S", re.M | re.I)


SIG_WHY = {"N": "unsigned", "B": "bad signature", "U": "signed by a key not in the worker's allowed_signers",
           "X": "expired signature", "Y": "signed by an expired key", "R": "signed by a revoked key",
           "E": "signature cannot be checked"}


def sig_git_args():
    """-c gpg.ssh.allowedSignersFile=<the worker's file> when the dispatcher named it."""
    return ["-c", "gpg.ssh.allowedSignersFile=" + ALLOWED_SIGNERS] if ALLOWED_SIGNERS else []


def unpublished(srcs, cwd, fmt):
    """`git log` records (split on \x1e) of the commits a push of `srcs` would publish: reachable from a
    pushed source and from no remote-tracking ref, except the dispatcher's keep/ refs (an earlier run's
    UNPUSHED work it parked there; a fetch can bring them in as <remote>/keep/..., and they must not
    count as published). This is base..HEAD for every shape of push: a new branch (everything since
    the base, which is on a remote), a fast-forward (since the remote branch), a merge with two parents
    (the merge commit and any unpushed side), and a restack or same-tree force push (every rewritten
    commit, none of which is on a remote)."""
    if cwd is None:
        raise Deny("git push from a directory the hook cannot work out is blocked: run it in your worktree")
    out = []
    for src in srcs:
        try:
            r = subprocess.run(["git", *sig_git_args(), "-C", cwd, "log", "-n", "500", "--format=" + fmt, src,
                                "--not", "--exclude=*/keep/*", "--remotes", "--"], capture_output=True, text=True,
                               timeout=60, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as e:
            raise Deny(f"git push is blocked: could not list the commits it would publish ({e})")
        if r.returncode != 0:
            raise Deny("git push is blocked: could not list the commits it would publish "
                       f"(git log {src} --not --remotes: {(r.stderr or '').strip()[:200]})")
        out += [rec.strip("\n") for rec in r.stdout.split("\x1e") if rec.strip("\n")]
    return out


def check_signoff(srcs, cwd):
    """Every commit the push would publish (unpublished(): base..HEAD) must carry a Signed-off-by:
    trailer and, unless SW_REQUIRE_SIGNED=0, a good signature (%G? == G, checked against the worker's
    allowed_signers), merge commits included. Rewriting those unpushed commits is allowed (the open-PR
    rule is about pushed history), so the message says how."""
    bad, seen, msgs = [], set(), []
    for rec in unpublished(srcs, cwd, "%H%x1f%P%x1f%G?%x1f%s%x1f%ae%x1f%ce%x1f%B%x1e"):
        f = rec.split("\x1f")
        if len(f) != 7 or not f[0] or f[0] in seen:
            continue
        seen.add(f[0])
        nosign = not SIGNOFF.search(f[6])
        sig = f[2].strip() or "N"
        unsigned = REQUIRE_SIGNED and sig != "G"
        why = [] if nosign else msgcheck.problems(f[6], f[5].strip().lower(), [f[4].strip().lower()])
        if nosign or unsigned:
            bad.append((f[0], len(f[1].split()) > 1, f[3], nosign, sig if unsigned else ""))
        elif why:
            msgs.append((f[0], len(f[1].split()) > 1, f[3], why))
    if not bad:
        if msgs:
            check_messages(msgs, cwd)
        return
    head = subprocess.run(["git", "-C", cwd, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=20,
                          stdin=subprocess.DEVNULL).stdout.strip()

    def what(nosign, sig):
        return ", ".join(([] if not nosign else ["no Signed-off-by"]) + ([SIG_WHY.get(sig, f"%G? {sig}")] if sig
                                                                         else []))
    lines = "; ".join(f"{sha[:12]}{' (merge)' if merge else ''} {subj[:60]!r}: {what(n, g)}"
                      for sha, merge, subj, n, g in bad[:5])
    fix = []
    if any(sha == head for sha, *_r in bad):
        fix.append("for HEAD (a merge commit too): `git commit --amend --no-edit -s -S`")
    if any(sha != head for sha, *_r in bad):
        fix.append("for older unpushed commits (or pushed ones being repaired): `git rebase -S --signoff <the base, or the last good pushed commit>` "
                   "(non-interactive; it re-signs and signs off every commit and keeps the tree; for an unpushed "
                   "merge commit, redo the merge with `git merge --no-ff -S --signoff ...`)")
    fix.append("then a plain `git push` when only unpushed commits changed; when commits that were already "
               f"pushed had to be rewritten, push with `git push --force-with-lease=<your {branchprefix.current()} branch>:<the sha "
               "now on the remote>`, which the hook allows only when the new head's tree is exactly the "
               "remote head's tree (the pull request and its reviews stay as they are)")
    sigs = {g for *_r, g in bad if g}
    if sigs & {"U", "E"}:
        fix.append(f"a signature that reads {'/'.join(sorted(sigs & {'U', 'E'}))} means the signature could not "
                   "be matched to the worker's key (allowed_signers"
                   + (f": {ALLOWED_SIGNERS}" if ALLOWED_SIGNERS else ", which the dispatcher did not name") +
                   "): if `git log -1 --format=%G?` still reads U or E after re-signing, stop and report it")
    kinds = []
    if any(n for *_r, n, _g in bad):
        kinds.append("lack a Signed-off-by: trailer")
    if sigs:
        kinds.append("lack a good signature")
    raise Deny(f"git push is blocked: {len(bad)} commit(s) it would publish {' or '.join(kinds)} ({lines}). "
               "Every commit, merge commits included, must be signed (-S; signing is automatic, never turn it off) "
               "and signed off (-s / --signoff). Fix: " + "; ".join(fix) + ". Then push again")


def check_messages(msgs, cwd):
    """The commit-message rules (B2; msgcheck.problems: no '#' lines or Conflicts block, no header-word
    line, the committer's Signed-off-by: in the final trailer block, no one else's sign-off) on every commit
    the push would publish, as the commit-msg hook applies them at commit time."""
    head = subprocess.run(["git", "-C", cwd, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=20,
                          stdin=subprocess.DEVNULL).stdout.strip()
    lines = "; ".join(f"{sha[:12]}{' (merge)' if merge else ''} {subj[:60]!r}: {', '.join(why)}"
                      for sha, merge, subj, why in msgs[:5])
    fix = []
    if any(sha == head for sha, *_r in msgs):
        fix.append("for HEAD (a merge commit too): write the message to a file with no '#' lines and run "
                   "`git commit --amend -S -s -F \"$TMPDIR/msg\" --cleanup=strip` (the tree stays as it is)")
    if any(sha != head for sha, *_r in msgs):
        fix.append("an older commit's message cannot be fixed with a non-interactive rebase: if it is unpushed, "
                   "stop and say so in your report (the dispatcher's same-tree message repair rewrites a PR's "
                   "commits with the same trees)")
    raise Deny(f"git push is blocked: {len(msgs)} commit(s) it would publish have a bad message ({lines}). Commit "
               "messages carry no git comment lines or Conflicts: block (commit a merge with -F <file> "
               "--cleanup=strip, never --no-edit), no line starting with a git header word, and only your own "
               "Signed-off-by: (from -s, never typed), in the final trailer block. Fix: " + "; ".join(fix)
               + ". Then push again")


def audit(entry):
    """One line in SW_HOOK_LOG (if set); never fails the hook."""
    logp = os.environ.get("SW_HOOK_LOG")
    if logp:
        try:
            with open(logp, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(dict({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, **entry)) + "\n")
        except OSError:
            pass


def check_secrets(srcs, cwd):
    """No push while a commit it would publish (git log -p <src> --not --remotes) adds what looks like a
    secret (secretscan.py, plus gitleaks when it is on PATH). The message names file, line and kind,
    never the secret (first 4 characters only). Those commits are unpushed, so the worker removes it by
    rewriting them."""
    rules = secretscan.rules_from_env()               # fix-ups item 9: worker.secret_allowlist, reviewed
    allowed = []
    try:
        found = secretscan.scan(cwd, srcs, allow=rules, allowed=allowed)
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        raise Deny(f"git push is blocked: could not scan the commits it would publish for secrets ({e})")
    extra, err = secretscan.gitleaks(cwd, srcs)       # optional: only when gitleaks is installed
    if err:
        audit({"event": "gitleaks-error", "error": err[:300]})
    found += secretscan.drop_allowed_gitleaks(extra, allowed)
    if allowed:
        audit({"event": "secret-allowlisted", "findings": [f"{secretscan.describe([f])} by rule {n}"
                                                           for f, n in allowed][:20]})
    if found:
        hints = secretscan.allow_hints(rules, found, _raw_allowlist())
        raise Deny(f"git push is blocked: the commits it would publish add what looks like a secret: "
                   f"{secretscan.describe(found)}. Remove it from those unpushed commits (git commit --amend for "
                   "the last one; git rebase or git reset --soft <the last pushed commit> and commit again for "
                   "older ones), keep the value out of the repository (read it from the environment or an "
                   "ignored file), then push again. If it is a test value generated for the test, follow the "
                   "allowlist convention below (or propose a worker.secret_allowlist rule to the owner in your "
                   "report, naming the file:line and rule above). If it is not a secret, leave the branch unpushed "
                   "and say so in your report"
                   + (". Allowlist: " + "; ".join(hints[:10]) if hints else ""))


def _raw_allowlist():
    try:
        v = json.loads(os.environ.get("SW_SECRET_ALLOWLIST") or "[]")
        return v if isinstance(v, list) else []
    except ValueError:
        return []


def pushed_files(srcs, cwd):
    """The paths changed by the commits a push of `srcs` would publish (the same set as unpublished(): on no
    remote-tracking ref but the dispatcher's keep/ refs), merge commits left out (a merge of the base brings
    in other people's files, which are not this task's change). None when git cannot list them."""
    out = set()
    for src in srcs:
        try:
            r = subprocess.run(["git", "-C", cwd, "log", "-n", "500", "--no-merges", "--no-renames", "--name-only",
                                "--format=", src, "--not", "--exclude=*/keep/*", "--remotes", "--"],
                               capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode != 0:
            return None
        out |= {l.strip() for l in r.stdout.splitlines() if l.strip()}
    return sorted(out)


def check_claims(srcs, cwd):
    """CLAIM HOLD (harness 1130, C2/C3): a push whose commits change files another session has claimed in
    claims.md (or, for an old part, files an open PR by anyone already changes) is refused, and the hold is
    recorded in SW_CLAIM_MARKER for the dispatcher, which keeps the task's approval and worktree and resumes it
    when the claim is removed, its landing PR merges, or the owner 👍s the CLAIM HOLD notice. Exempt: the agent's
    own claims, work based on the claim's landing branch or PR, a claim whose landing PR has merged, and a run
    The owner released (SW_CLAIM_RELEASED=1). Fails open: an unreadable claims file, an invalid line or a git
    error never refuses a push (the dispatcher reports those)."""
    if CLAIM_RELEASED or not CLAIM_REPO or not (CLAIMS_FILE or CLAIM_OPEN_PRS) or cwd is None:
        return
    files = pushed_files(srcs, cwd)
    if not files:
        if files is None:
            audit({"event": "claims-check-skipped", "reason": "the pushed files could not be listed"})
        return
    held, prs = [], []
    if CLAIMS_FILE:
        st = claims.load(CLAIMS_FILE)
        if st["error"]:
            audit({"event": "claims-unreadable", "error": st["error"]})
        for c, hit in claims.blocking(st["claims"], CLAIM_REPO, files, base=CLAIM_BASE, prs=CLAIM_PRS):
            if c.get("landing_pr") and pr_field(str(c["landing_pr"]), TASK_REPO or None, "state") == "MERGED":
                continue                              # landed: the claim no longer holds anything
            held.append((c, hit))
    if CLAIM_OPEN_PRS:
        snap = claims.load_snapshot(CLAIM_OPEN_PRS) or []
        prs = claims.open_pr_overlaps(snap, files, skip_prs=CLAIM_PRS, skip_heads=[TASK_BRANCH, CLAIM_BASE])
    if not held and not prs:
        return
    rec = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "repo": CLAIM_REPO, "branch": TASK_BRANCH,
           "claims": [{"key": c["key"], "owner": c["owner"], "landing": c["landing"], "landing_pr": c.get("landing_pr"),
                       "paths": c["paths"], "files": hit[:50]} for c, hit in held],
           "prs": [{"number": p.get("number"), "author": p.get("author"), "head": p.get("head"), "files": hit[:50]}
                   for p, hit in prs]}
    if CLAIM_MARKER:
        try:
            tmp = CLAIM_MARKER + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(rec, fh)
            os.replace(tmp, CLAIM_MARKER)
        except OSError as e:
            audit({"event": "claim-marker-error", "error": str(e)[:300]})
    audit({"event": "claim-hold", "claims": [c["key"] for c, _h in held], "prs": [p.get("number") for p, _h in prs]})
    what = "; ".join([f"{', '.join(hit[:5])} claimed by {c['owner']} (landing {c['landing']}; claims.md line "
                      f"{c.get('line')})" for c, hit in held]
                     + [f"{', '.join(hit[:5])} already changed by open PR #{p.get('number')} "
                        f"({p.get('author') or 'unknown author'})" for p, hit in prs])
    raise Deny("CLAIM HOLD: this push would publish changes to files another session is working on: " + what +
               ". Do not push them any other way, do not move the change to other files to get around this, and "
               "never edit or remove a claim. Stop here: keep your work committed in this worktree (not pushed), "
               "and end your report saying the push was held by a claim. The dispatcher keeps this task's approval "
               "and worktree, tells the owner, and resumes the task when the claim is released")


def tree_of(cwd, rev):
    """`git rev-parse <rev>^{tree}`, or '' when it cannot be read."""
    if cwd is None:
        return ""
    try:
        r = subprocess.run(["git", "-C", cwd, "rev-parse", "--verify", "--quiet", rev + "^{tree}"],
                           capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    out = r.stdout.strip()
    return out if r.returncode == 0 and re.fullmatch(r"[0-9a-f]{40,64}", out) else ""


def same_tree_lease(leases, srcs, cwd):
    """The same-tree force push (2026-11-29): a push that rewrites the task branch's pushed history
    without changing a single file, e.g. to add missing Signed-off-by: trailers or signatures to
    commits already on a pull request. Allowed, even with an open PR, only when every lease is exactly
    --force-with-lease=<SW_TASK_BRANCH>:<40-hex sha> (one sha), all refspecs push one source, and that
    source's tree equals the tree of the lease sha. git itself refuses the push unless the remote branch
    is still at that sha, so the new head's tree is then exactly the current remote head's tree. The
    sign-off and signature check still runs on every rewritten commit. Returns (ok, why-not)."""
    if not TASK_BRANCH or not leases:
        return False, "no task branch or no lease"
    shas = set()
    for t in leases:
        v = t.split("=", 1)[1] if t.startswith("--force-with-lease=") else ""
        v = v[len("refs/heads/"):] if v.startswith("refs/heads/") else v
        ref, _c, sha = v.partition(":")
        if ref != TASK_BRANCH or not SHA40.fullmatch(sha.lower()):
            return False, f"the lease must be exactly --force-with-lease={TASK_BRANCH}:<the full sha on the remote>"
        shas.add(sha.lower())
    if len(shas) != 1 or len(set(srcs)) != 1:
        return False, "one lease sha and one pushed source only"
    old, new = tree_of(cwd, next(iter(shas))), tree_of(cwd, srcs[0])
    if not old or not new:
        return False, "the lease sha or the pushed commit cannot be read here (git fetch first)"
    if old != new:
        return False, (f"the new head's tree ({new[:12]}) is not the remote head's tree ({old[:12]}): only a "
                       "rewrite that changes no file may be force-pushed")
    return True, ""


def check_push(rest, head, cwd=None):
    """With allow_push: only the task's own branch (any worker/* branch when the dispatcher named
    none), to the task's remote, fast-forward or --force-with-lease (with an open pull request only
    in a restack pass, or as a same-tree force push: same_tree_lease())."""
    words, i, lease, leases = [], 0, None, []
    while i < len(rest):
        t = rest[i]
        if t in ("--mirror", "--all", "--branches", "--delete", "-d", "--prune", "--tags", "--follow-tags") \
                or t.startswith(("--receive-pack", "--exec")) or t in ("--receive-pack", "--exec"):
            raise Deny(f"git push {t} is blocked: the worker pushes only its own {branchprefix.current()} branch")
        if t in ("-u", "--set-upstream") or (re.match(r"^-[a-zA-Z]+$", t) and "u" in t[1:]):
            raise Deny("git push -u is not needed and cannot work here: the dispatcher already set your branch's "
                       "upstream and push remote, so run plain `git push`")
        if t in ("-f", "--force") or (re.match(r"^-[a-zA-Z]+$", t) and "f" in t[1:]):
            raise Deny("git push --force is blocked: use --force-with-lease (only to your own task branch, after "
                       "a rebase) or push a fast-forward")
        if t.startswith(("--force-with-lease", "--force-if-includes")):
            lease = t
            if t.startswith("--force-with-lease"):
                leases.append(t)
            ref = t.split("=", 1)[1].split(":", 1)[0] if t.startswith("--force-with-lease=") else ""
            ref = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
            if ref and ref != TASK_BRANCH:
                raise Deny(f"git push {t} is blocked: the lease may name only this task's own branch "
                           f"{TASK_BRANCH or '(none named)'}")
        if t in PUSH_OPTS_WITH_ARG:
            i += 2
            continue
        if not t.startswith("-"):
            words.append(t)
        i += 1
    if words and TASK_REMOTE and words[0] != TASK_REMOTE:
        raise Deny(f"git push to {words[0]!r} is blocked: this task pushes to the remote {TASK_REMOTE!r} "
                   "(plain `git push` uses it)")
    refspecs = words[1:]                              # words[0] is the remote
    if not refspecs:
        refspecs = ["HEAD"]
    for r in refspecs:
        if r.startswith("+"):
            raise Deny(f"git push {r} is blocked: a +refspec forces the push; use --force-with-lease to your own "
                       "task branch instead")
        dst = r.split(":", 1)[-1]
        if dst == "HEAD":
            dst = head
        dst = dst[len("refs/heads/"):] if dst.startswith("refs/heads/") else dst
        if dst.startswith(("keep/", "refs/keep/")):
            raise Deny(f"git push {r} is blocked: keep/ refs are pushed only by the dispatcher, when it parks "
                       "an earlier run's unpushed work before a task starts")
        if not dst.startswith(branchprefix.current()) or MAIN.search(dst) or "$" in dst:
            raise Deny(f"git push {r} is blocked: the worker pushes only {branchprefix.current()}<task>-<slug> branches, never main "
                       "or master (merging is never the worker's)")
        if TASK_BRANCH and dst != TASK_BRANCH:
            raise Deny(f"git push {r} is blocked: this task pushes only its own branch {TASK_BRANCH}")
    if lease and not TASK_BRANCH:
        raise Deny(f"git push {lease} is allowed only to the task's own branch, which the dispatcher did not name")
    if lease and RESTACK:
        want = f"{TASK_BRANCH}:{LEASE_SHA}"
        for t in leases or [lease]:
            v = t.split("=", 1)[1] if "=" in t else ""
            v = v[len("refs/heads/"):] if v.startswith("refs/heads/") else v
            ref, _c, sha = v.partition(":")
            if ref != TASK_BRANCH or sha.lower() != LEASE_SHA:
                raise Deny(f"git push {t} is blocked: a restack pushes only with a lease pinned to the sha the "
                           f"dispatcher fetched: `git push --force-with-lease={want}`")
        return [(r.split(":", 1)[0] if ":" in r else r) or "HEAD" for r in refspecs]
    srcs = [(r.split(":", 1)[0] if ":" in r else r) or "HEAD" for r in refspecs]
    if lease:
        ok, why = same_tree_lease(leases, srcs, cwd)
        if ok:
            audit({"event": "same-tree-force-push", "branch": TASK_BRANCH, "lease": leases[0]})
            return srcs
        if branch_has_open_pr():
            raise Deny(NO_REWRITE.format(what=f"git push {lease}", branch=TASK_BRANCH) +
                       ". The one exception is a same-tree force push, which keeps the pull request and its "
                       f"reviews: `git push --force-with-lease={TASK_BRANCH}:<the sha now on the remote>`, allowed "
                       f"only when the new head's tree equals the remote head's tree (here: {why})")
    return srcs


def gh_words(args, positions=False):
    words, pos, i = [], [], 0
    while i < len(args):
        a = args[i]
        if a in GH_FLAGS_WITH_ARG:
            i += 2
            continue
        if a.startswith("-") and a not in ("--version", "--help"):
            i += 1
            continue
        words.append(a)
        pos.append(i)
        i += 1
    return (words, pos) if positions else words


# gh api's flags (pflag): short ones that take a value, and boolean short ones. A short flag may
# carry its value attached (-XPOST, -fbody=x) or be bundled after booleans (-iXPOST).
API_SHORT_VALUE = set("XFfHpqt")
API_SHORT_BOOL = set("i")
API_LONG_VALUE = {"--method", "--field", "--raw-field", "--input", "--header", "--jq", "--template", "--hostname",
                  "--cache", "--preview"}
API_LONG_BOOL = {"--include", "--paginate", "--silent", "--verbose", "--slurp", "--help"}


class ApiCall:
    def __init__(self):
        self.method, self.endpoint, self.fields, self.inputs, self.unknown = None, None, [], [], []


def gh_api_parse(args):
    """gh api's arguments as pflag reads them: the method, the endpoint, the -f/-F fields (as
    (flag, value) pairs) and --input files. Unknown flags are recorded (callers fail closed)."""
    c, i = ApiCall(), 0

    def take(flag, value):
        if flag in ("-X", "--method"):
            c.method = value.upper()
        elif flag in ("-f", "-F", "--field", "--raw-field"):
            c.fields.append((flag, value))
        elif flag == "--input":
            c.inputs.append(value)
    while i < len(args):
        a = args[i]
        if a == "--":
            if c.endpoint is None and i + 1 < len(args):
                c.endpoint = args[i + 1]
            break
        if a.startswith("--"):
            name, eq, val = a.partition("=")
            if name in API_LONG_VALUE:
                if not eq:
                    val = args[i + 1] if i + 1 < len(args) else ""
                    i += 1
                take(name, val)
            elif name not in API_LONG_BOOL:
                c.unknown.append(a)
            i += 1
            continue
        if a.startswith("-") and len(a) > 1:
            j = 1
            while j < len(a):
                ch = a[j]
                if ch in API_SHORT_VALUE:
                    val = a[j + 1:]
                    if val.startswith("="):
                        val = val[1:]
                    if not val:
                        val = args[i + 1] if i + 1 < len(args) else ""
                        i += 1
                    take("-" + ch, val)
                    break
                if ch not in API_SHORT_BOOL:
                    c.unknown.append(a)
                    break
                j += 1
            i += 1
            continue
        if c.endpoint is None:
            c.endpoint = a
        i += 1
    return c


def gh_api_mutating(args, cwd=None):
    """(mutating, endpoint). Only GET (or HEAD) calls read: an explicit other method, fields or an
    --input body without -X GET (gh then sends POST), a GraphQL mutation, and any flag this hook does
    not know all count as mutating. A GraphQL query may come from a file (-F query=@file): the file is
    read here, and one that cannot be read, or says "mutation", counts as mutating."""
    c = gh_api_parse(args)
    if c.unknown:
        return True, c.endpoint or ""
    if (c.endpoint or "").lstrip("/") == "graphql":
        texts = list(args) + [v for _, v in c.fields]
        unreadable = False
        for flag, v in c.fields:
            key, _, val = v.partition("=")
            if flag in ("-F", "--field") and val.startswith("@"):
                body = read_msg_file(val[1:], cwd) if val[1:] not in ("", "-") else ""
                if not body.strip():
                    unreadable = True
                texts.append(body)
            elif flag in ("-f", "--raw-field") and key == "query" and val.startswith("@"):
                pass                                  # -f sends "@..." literally: not a file
        mutating = any("mutation" in t.lower() for t in texts) or bool(c.inputs) or unreadable
    else:
        mutating = (c.method or ("POST" if (c.fields or c.inputs) else "GET")) not in ("GET", "HEAD")
    return mutating, c.endpoint or ""


REPLY_ENDPOINT = re.compile(r"^/?repos/([^/\s]+)/([^/\s]+)/pulls/([1-9][0-9]{0,7})/comments/([1-9][0-9]{0,15})/replies$")
# POST .../pulls/N/comments with in_reply_to=<comment id>: the other form of a reply to a review thread.
# Without in_reply_to the same endpoint makes a new line comment, which stays blocked.
COMMENTS_ENDPOINT = re.compile(r"^/?repos/([^/\s]+)/([^/\s]+)/pulls/([1-9][0-9]{0,7})/comments$")


def check_review_reply(args, cwd):
    """gh api -X POST repos/<owner>/<repo>/pulls/<N>/comments/<id>/replies -f body=...: a reply to a
    review thread, only on the task's own PR, with a body field and nothing else. False when the
    call is not such a reply (the caller then denies it as a mutation)."""
    c = gh_api_parse(args)
    m = REPLY_ENDPOINT.match(c.endpoint or "")
    m2 = COMMENTS_ENDPOINT.match(c.endpoint or "")
    if not (m or m2) or c.unknown or c.inputs or (c.method or "POST") != "POST":
        return False
    keys = [v.partition("=")[0] for _, v in c.fields]
    if m2:
        if "in_reply_to" not in keys:
            raise Deny("a new review line comment (POST .../pulls/N/comments without in_reply_to) is blocked in the "
                       "worker: it may only reply to an existing review thread on its own PR")
        if sorted(keys) != ["body", "in_reply_to"] or not re.fullmatch(
                r"[1-9][0-9]{0,15}", dict(v.partition("=")[::2] for _, v in c.fields)["in_reply_to"]):
            raise Deny("a review-thread reply through .../pulls/N/comments may set only body and in_reply_to (the "
                       "numeric id of a comment in the thread): -f body=... -F in_reply_to=<id>")
        m = m2
    elif not c.fields or any(k != "body" for k in keys):
        raise Deny("a review-thread reply may set only the body field (-f body=... or -F body=@file)")
    owner, name, n = m.group(1), m.group(2), m.group(3)
    placeholder = (owner, name) == ("{owner}", "{repo}")
    if placeholder and TASK_REPO:
        raise Deny(f"name the repository in a review-thread reply: repos/{TASK_REPO}/pulls/{n}/... (gh would fill "
                   "{owner}/{repo} from the local remotes, which may not be the task's repository)")
    if not placeholder and TASK_REPO and f"{owner}/{name}".lower() != TASK_REPO.lower():
        raise Deny(f"gh api reply on {owner}/{name} is blocked: the task's repository is {TASK_REPO}")
    for flag, v in c.fields:
        if v.partition("=")[0] != "body":
            continue
        body = v.split("=", 1)[1]
        if flag in ("-F", "--field") and body.startswith("@"):
            body = read_msg_file(body[1:], cwd)
        hit = credit_in(body)
        if hit:
            raise Deny(f"the reply carries a tool-credit line ({hit!r}): remove every AI, Claude or tool attribution")
    check_credit("gh api reply", [], (), cwd)
    own_pr(n, None if placeholder else f"{owner}/{name}", "a reply on PR")
    return True


UPDATE_BRANCH = ("GitHub's update-branch (gh pr update-branch, PUT .../pulls/N/update-branch, the GraphQL "
                 "updatePullRequestBranch mutation) is always blocked: GitHub would write a merge or rebase commit "
                 "with no Signed-off-by: trailer on the PR's branch. Merge the base locally with "
                 "`git merge --no-ff -S --signoff origin/<base>` and push")


def check_gh(args, cwd=None):
    if not args:
        return
    if args[0] == "api":
        if re.search(r"update-branch|updatePullRequestBranch", " ".join(args), re.I):
            raise Deny(UPDATE_BRANCH)
        mutating, endpoint = gh_api_mutating(args[1:], cwd)
        if mutating and re.search(r"/merges?\b|mergePullRequest|enablePullRequestAutoMerge", " ".join(args)):
            raise Deny("merging through gh api is always blocked in the worker")
        if mutating and ALLOW_PUSH and check_review_reply(args[1:], cwd):
            return
        if mutating and ALLOW_PUSH and check_resolve_thread(args[1:], cwd):
            return
        if mutating:
            raise Deny(f"gh api with a mutating method ({endpoint}) is blocked in the worker")
        return
    w = gh_words(args)
    if w[:2] == ["pr", "update-branch"]:
        raise Deny(UPDATE_BRANCH)
    if w[:2] == ["pr", "merge"]:
        raise Deny("gh pr merge is always blocked in the worker: merging is never the worker's (only the "
                   "dispatcher merges, on the host, on an approved --merge order once every check is green)")
    if not w:
        return
    if w[:2] == ["pr", "checkout"] and main_checkout(cwd):
        raise Deny("gh pr checkout is blocked here: it switches branches, and this is the owner's own checkout "
                   "(or cannot be worked out). Your worktree already has your branch")
    allowed = GH_READ.get(w[0], set())
    if allowed is None or (len(w) > 1 and w[1] in allowed):
        return
    if w[:2] == ["pr", "create"]:
        if not ALLOW_PUSH:
            raise Deny("gh pr create is blocked: worker.allow_push is off")
        check_pr_create(args)
        check_credit("gh pr create", args, ("-F", "--body-file"), cwd)
        check_header_words("gh pr create", args, cwd)
        return
    if w[:2] == ["pr", "close"]:
        if any(a in ("-d", "--delete-branch") or a.startswith("--delete-branch=") for a in args):
            raise Deny("gh pr close --delete-branch is always blocked in the worker: the branch stays")
        if not (ALLOW_PUSH and ALLOW_CLOSE):
            raise Deny("gh pr close is blocked: only a work order that says --close (approved by the owner) lets "
                       "the worker close its own PR")
        check_pr_update("close", args, cwd)
        return
    if w[:2] in (["pr", "edit"], ["pr", "comment"], ["pr", "ready"]):
        if not ALLOW_PUSH:
            raise Deny(f"gh pr {w[1]} is blocked: worker.allow_push is off")
        check_pr_update(w[1], args, cwd)
        return
    if w[:2] == ["pr", "review"]:
        if not ALLOW_PUSH:
            raise Deny("gh pr review is blocked: worker.allow_push is off")
        check_pr_review(args, cwd)
        return
    if w[:2] == ["run", "rerun"]:
        raise Deny(f"gh run rerun is blocked in the worker: the dispatcher reruns failed CI on {branchprefix.current()} PRs itself, at "
                   "most 2 times per head sha (worker.ci_rerun_max). Report the failing check instead, or fix it "
                   "and push")
    if w[:2] == ["repo", "fork"]:
        raise Deny("gh repo fork is blocked in the worker: the dispatcher sets up the owner's fork and the push "
                   "remote before the run. If the push is refused, stop and report it")
    raise Deny(f"gh {' '.join(w[:2])} changes GitHub and is blocked in the worker (allow_push unlocks only "
               f"git push of the task's {branchprefix.current()} branch, gh pr create, gh pr edit/comment/ready on the task's own PR "
               "(title, body, reviewers, labels, assignees), replies to its review threads, resolving the threads "
               "it answered, and comment-only reviews on the PRs a work order names with --review-prs)")


def flag_values(args, short, long_):
    """Every value given for a flag (-Bx, -B x, --base x, --base=x)."""
    out, i = [], 0
    while i < len(args):
        a = args[i]
        if a == long_ or a == short:
            out.append(args[i + 1] if i + 1 < len(args) else "")
            i += 2
            continue
        if a.startswith(long_ + "="):
            out.append(a.split("=", 1)[1])
        elif short and a.startswith(short) and len(a) > len(short) and not a.startswith("--"):
            out.append(a[len(short):].lstrip("="))
        i += 1
    return out


def check_pr_create(args):
    """gh pr create: the base is the task's (SW_TASK_BASE) and nothing else; the head, if named, is
    the task's branch; the repository, if named, the task's."""
    bases = flag_values(args, "-B", "--base")
    if TASK_BASE:
        if bases != [TASK_BASE]:
            raise Deny(f"gh pr create must target this task's base: pass exactly `--base {TASK_BASE}`")
    elif bases:
        raise Deny("gh pr create --base is blocked: this task opens its pull request against the default branch "
                   "(The owner names another base with task.py submit --base)")
    for h in flag_values(args, "-H", "--head"):
        if TASK_BRANCH and h.split(":", 1)[-1] != TASK_BRANCH:
            raise Deny(f"gh pr create --head {h} is blocked: the pull request's head is this task's branch "
                       f"{TASK_BRANCH}")
    for r in flag_values(args, "-R", "--repo"):
        if TASK_REPO and r.lower() != TASK_REPO.lower():
            raise Deny(f"gh pr create --repo {r} is blocked: this task's repository is {TASK_REPO}")


# Flags each gh pr update may take: True when the flag takes a value.
PR_UPDATE_FLAGS = {"edit": {"-t": True, "--title": True, "-b": True, "--body": True, "-F": True, "--body-file": True,
                            "-R": True, "--repo": True, "-B": True, "--base": True, "--add-reviewer": True,
                            "--add-label": True, "--add-assignee": True},
                   "close": {"-c": True, "--comment": True, "-R": True, "--repo": True},
                   "comment": {"-b": True, "--body": True, "-F": True, "--body-file": True, "-R": True,
                               "--repo": True},
                   "ready": {"--undo": False, "-R": True, "--repo": True}}


def check_pr_update(sub, args, cwd):
    """gh pr edit|comment <N>: only title/body flags, and N must be the task's PR or a PR whose head
    is the task's branch."""
    allowed = PR_UPDATE_FLAGS[sub]
    i = 0
    while i < len(args) and args[i] != sub:
        i += 1
    rest, nums, repo, j, retarget = args[i + 1:], [], None, 0, False
    while j < len(rest):
        a = rest[j]
        flag = a.split("=", 1)[0] if a.startswith("--") else a
        if a.startswith("-"):
            if flag not in allowed:
                raise Deny(f"gh pr {sub} {flag} is blocked: the worker may change only a PR's title and body, add "
                           "reviewers, labels and assignees (never remove them), add comments, and mark it ready or "
                           "back to draft")
            if not allowed[flag]:
                if "=" in a:
                    raise Deny(f"gh pr {sub} {a} is blocked: {flag} takes no value")
                j += 1
                continue
            val = a.split("=", 1)[1] if "=" in a and a.startswith("--") else (rest[j + 1] if j + 1 < len(rest) else "")
            if flag in ("-B", "--base"):
                if not ALLOW_BASE or val != ALLOW_BASE:
                    raise Deny(f"gh pr edit --base {val} is blocked: the worker may change its PR's base only to the "
                               "branch an approved work order names with --retarget"
                               + (f" ({ALLOW_BASE})" if ALLOW_BASE else " (none for this task)"))
                retarget = True
            if flag in ("-R", "--repo"):
                repo = val
                if TASK_REPO and val.lower() != TASK_REPO.lower():
                    raise Deny(f"gh pr {sub} --repo {val} is blocked: this task's repository is {TASK_REPO}")
            j += 1 if ("=" in a and a.startswith("--")) else 2
            continue
        nums.append(a)
        j += 1
    if len(nums) != 1 or not re.fullmatch(r"#?[1-9][0-9]{0,7}", nums[0]):
        raise Deny(f"gh pr {sub} needs exactly one PR number (gh pr {sub} <N> ...): the worker may change only "
                   "its own task's PR")
    n = nums[0].lstrip("#")
    check_credit(f"gh pr {sub}", rest, ("-F", "--body-file"), cwd)
    if sub == "edit":
        check_header_words("gh pr edit", rest, cwd)
    if sub == "close" or retarget:
        if not TASK_PR or n != TASK_PR:
            raise Deny(f"gh pr {sub} {n} is blocked: closing or retargeting is allowed only on this task's own PR"
                       + (f" #{TASK_PR}" if TASK_PR else " (the task names none)"))
        return
    own_pr(n, repo, f"gh pr {sub}")


VERDICT = re.compile(r"^(CLEARED at ([0-9a-f]{7,40})|CHANGES at ([0-9a-f]{7,40})|NOTE)(?![\w-])")
REVIEW_FLAGS = {"-c": False, "--comment": False, "-b": True, "--body": True, "-F": True, "--body-file": True,
                "-R": True, "--repo": True}


def check_pr_review(args, cwd):
    """gh pr review <N> --comment --body/--body-file: a comment-only review, never an approval or a request
    for changes, on a PR the work order names (SW_TASK_REVIEW_PRS), in the task's repository, whose body's
    first line is the verdict: CLEARED at <sha>, CHANGES at <sha> (the PR's current head) or NOTE."""
    i = 0
    while i < len(args) and args[i] != "review":
        i += 1
    rest, nums, repo, bodies, comment, j = args[i + 1:], [], None, [], False, 0
    while j < len(rest):
        a = rest[j]
        flag = a.split("=", 1)[0] if a.startswith("--") else a[:2] if a.startswith("-") else a
        if a.startswith("-"):
            if flag in ("-a", "--approve"):
                raise Deny("gh pr review --approve is always blocked in the worker: it never approves a pull request")
            if flag in ("-r", "--request-changes"):
                raise Deny("gh pr review --request-changes is blocked in the worker: post a comment-only review "
                           "(--comment) whose first line is CHANGES at <sha>")
            if flag not in REVIEW_FLAGS:
                raise Deny(f"gh pr review {flag} is blocked: only --comment with --body or --body-file")
            if not REVIEW_FLAGS[flag]:
                if a not in ("-c", "--comment"):
                    raise Deny(f"gh pr review {a} is blocked: write the flags apart (--comment --body-file <file>)")
                comment = True
                j += 1
                continue
            if a.startswith("--") and "=" in a:
                val, step = a.split("=", 1)[1], 1
            elif not a.startswith("--") and len(a) > 2:
                val, step = a[2:], 1
            else:
                val, step = (rest[j + 1] if j + 1 < len(rest) else ""), 2
            if flag in ("-R", "--repo"):
                repo = val
            elif flag in ("-F", "--body-file"):
                if val in ("", "-"):
                    raise Deny("gh pr review --body-file needs a file (not stdin)")
                bodies.append((read_msg_file(val, cwd), True))
            else:
                bodies.append((val, False))
            j += step
            continue
        nums.append(a)
        j += 1
    if not comment:
        raise Deny("gh pr review needs --comment: the worker posts comment-only reviews (never --approve or "
                   "--request-changes)")
    if len(nums) != 1 or not re.fullmatch(r"#?[1-9][0-9]{0,7}", nums[0]):
        raise Deny("gh pr review needs exactly one PR number (gh pr review <N> --comment --body-file <file>)")
    n = nums[0].lstrip("#")
    if n not in REVIEW_PRS:
        raise Deny(f"gh pr review {n} is blocked: the worker reviews only the PRs its work order names with "
                   "--review-prs" + (f" ({', '.join(sorted(REVIEW_PRS, key=int))})" if REVIEW_PRS else " (none here)"))
    if repo is not None and (not TASK_REPO or repo.lower() != TASK_REPO.lower()):
        raise Deny(f"gh pr review --repo {repo} is blocked: this task's repository is {TASK_REPO or 'unknown'}")
    if len(bodies) != 1 or not bodies[0][0].strip():
        raise Deny("gh pr review needs exactly one non-empty body (--body or --body-file)")
    body, from_file = bodies[0]
    if not from_file and ("$(" in body or "`" in body or "$(" in FULL_COMMAND[0]):
        raise Deny("gh pr review: write the body to a file and pass --body-file, so its first line can be checked")
    first = body.lstrip("\n").splitlines()[0].strip() if body.strip() else ""
    m = VERDICT.match(first)
    if not m:
        raise Deny("gh pr review: the body's first line must be the verdict: `CLEARED at <sha>`, `CHANGES at <sha>` "
                   "(the PR's current head sha) or `NOTE`")
    sha = m.group(2) or m.group(3)
    if sha:
        head = pr_field(n, repo or TASK_REPO or None, "headRefOid")
        if not head or not head.lower().startswith(sha):
            raise Deny(f"gh pr review {n}: the verdict names {sha}, but the PR's head is "
                       f"{head[:12] if head else 'unknown'}; review the current head and name it")
    check_credit("gh pr review", rest, ("-F", "--body-file"), cwd)


RESOLVE_QUERY = re.compile(r"^\s*mutation\s*(?:[A-Za-z_]\w*\s*)?(?:\(\s*\$(?P<var>[A-Za-z_]\w*)\s*:\s*ID!\s*\)\s*)?"
                           r"\{\s*(?P<op>resolveReviewThread|unresolveReviewThread)\s*\(\s*input\s*:\s*\{\s*threadId\s*:\s*"
                           r"(?:\$(?P<ref>[A-Za-z_]\w*)|\"(?P<lit>[A-Za-z0-9_=-]{1,200})\")\s*\}\s*\)\s*"
                           r"\{[\w\s{}]*\}\s*\}\s*$")
THREAD_LOOKUP = ("query($id: ID!) { node(id: $id) { ... on PullRequestReviewThread { isResolved "
                 "pullRequest { number headRefName repository { nameWithOwner } } "
                 "comments(last: 1) { nodes { viewerDidAuthor createdAt } } } } }")


def _iso(t):
    try:
        return datetime.datetime.strptime(str(t)[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def check_resolve_thread(args, cwd):
    """gh api graphql with only a resolveReviewThread mutation: a review thread the task answered on its own
    worker/ PR. The thread is looked up on GitHub: it must be on this task's PR (or one whose head is the task's
    branch), a worker/ head, in the task's repository, and its last comment must be the worker's own reply,
    written since this task started (SW_TASK_STARTED). False when the call is not such a mutation."""
    c = gh_api_parse(args)
    if (c.endpoint or "").lstrip("/") != "graphql" or c.unknown or c.inputs or (c.method or "POST") != "POST":
        return False
    query, var = None, {}
    for flag, v in c.fields:
        key, _, val = v.partition("=")
        if key == "query":
            if flag in ("-F", "--field") and val.startswith("@"):
                val = read_msg_file(val[1:], cwd)
            query = val
        else:
            var[key] = val
    m = RESOLVE_QUERY.match(query or "")
    if not m or "esolveReviewThread" not in (query or ""):
        return False
    op = m.group("op")
    tid = m.group("lit")
    if m.group("ref"):
        if m.group("ref") != m.group("var") or set(var) != {m.group("ref")}:
            raise Deny(f"{op}: pass the thread id as the one declared variable (-f id=<thread id>)")
        tid = var[m.group("ref")]
    elif var:
        raise Deny(f"{op}: no other fields than the query")
    if not tid or not re.fullmatch(r"[A-Za-z0-9_=-]{1,200}", tid):
        raise Deny(f"{op} needs a review thread id (PRRT_...)")
    try:
        r = subprocess.run([GH, "api", "graphql", "-f", "query=" + THREAD_LOOKUP, "-f", "id=" + tid],
                           capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        node = ((json.loads(r.stdout) if r.returncode == 0 else {}).get("data") or {}).get("node") or {}
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        node = {}
    prd = node.get("pullRequest") if isinstance(node, dict) else None
    if not isinstance(prd, dict):
        raise Deny(f"{op} {tid}: the thread could not be read on GitHub, so it is not changed")
    n, head = str(prd.get("number") or ""), str(prd.get("headRefName") or "")
    repo = str((prd.get("repository") or {}).get("nameWithOwner") or "")
    if TASK_REPO and repo.lower() != TASK_REPO.lower():
        raise Deny(f"{op}: the thread is on {repo}, not this task's repository {TASK_REPO}")
    if not head.startswith(branchprefix.current()):
        raise Deny(f"{op}: PR #{n}'s head {head!r} is not a {branchprefix.current()} branch: the worker resolves threads "
                   "only on its own PRs")
    if not ((TASK_PR and n == TASK_PR) or (TASK_BRANCH and head == TASK_BRANCH)):
        raise Deny(f"{op}: the thread is on PR #{n}, not this task's PR")
    if op == "unresolveReviewThread":
        return True                                   # reopening a thread on its own PR: no reply needed
    last = ((node.get("comments") or {}).get("nodes") or [None])[-1]
    started = _iso(TASK_STARTED)
    at = _iso(last.get("createdAt")) if isinstance(last, dict) else None
    if not isinstance(last, dict) or not last.get("viewerDidAuthor") or not started or at is None or at < started:
        raise Deny("resolveReviewThread: resolve only a thread this task addressed: first reply in it saying what "
                   "you changed (gh api .../comments/<id>/replies), then resolve it")
    return True


def pr_field(n, repo, field):
    """One field of PR n, looked up on GitHub; '' when unknown."""
    cmd = [GH, "pr", "view", n, "--json", field, "--jq", "." + field] + (["--repo", repo] if repo else [])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def own_pr(n, repo, what):
    """Deny unless PR n is the task's PR or one whose head is the task's branch (looked up on GitHub)."""
    if TASK_PR and n == TASK_PR:
        return
    if not TASK_BRANCH:
        raise Deny(f"{what} {n} is blocked: it is not this task's PR")
    head = pr_head(n, repo or TASK_REPO or None)
    if head != TASK_BRANCH:
        raise Deny(f"{what} {n} is blocked: the worker may change only this task's PR"
                   + (f" (#{TASK_PR})" if TASK_PR else "") + f" or one it opened from {TASK_BRANCH}"
                   + (f"; #{n}'s head is {head}" if head else ""))


def pr_head(n, repo):
    """PR n's head branch, looked up on GitHub (the hook runs on the host); '' when unknown."""
    cmd = [GH, "pr", "view", n, "--json", "headRefName", "--jq", ".headRefName"] + (["--repo", repo] if repo else [])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def check_git_env(seg):
    """No setting, exporting or unsetting the worker's git config environment (GIT_CFG_ENV), and no env -i
    or env -u of a GIT_ variable: they would drop its core.hooksPath, signing or identity."""
    for j, t in enumerate(seg):
        name = t.split("=", 1)[0]
        if "=" in t and GIT_CFG_ENV.match(name) and (j == 0 or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", seg[j - 1])
                                                     or base(seg[j - 1]) in ("env", "export", "declare",
                                                                             "typeset", "local", "readonly")
                                                     or (seg[j - 1].startswith("-")
                                                         and any(base(x) == "env" for x in seg[:j]))):
            raise Deny(f"setting {name} is blocked in the worker: the harness sets its git config "
                       "(hooks dir, signing, identity) in the environment and it is never replaced")
        if base(t) == "unset" and any(GIT_CFG_ENV.match(x.split("=", 1)[0]) for x in seg[j + 1:]
                                      if not x.startswith("-")):
            raise Deny("unsetting the worker's git config environment (GIT_CONFIG_*) is blocked")
        if base(t) == "env":
            for x in seg[j + 1:]:
                if not x.startswith("-"):
                    break
                if x in ("-i", "--ignore-environment", "-") or re.match(r"^-[a-zA-Z]*i", x):
                    raise Deny("env -i is blocked in the worker: it drops the harness's git config (hooks dir, "
                               "signing, identity)")
            k = j + 1
            while k < len(seg) and seg[k].startswith("-"):
                x = seg[k]
                val = seg[k + 1] if x in ("-u", "--unset") and k + 1 < len(seg) else x
                if x.startswith(("-u", "--unset")) and "GIT_" in val.upper():
                    raise Deny("env -u GIT_... is blocked in the worker: it drops the harness's git config")
                k += 2 if x in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string") else 1


def check_segment(seg, cwd, depth, git_env=False):
    """Raise Deny for a blocked simple command. Every position whose program is a watched
    tool is checked, so wrappers (env, nice, timeout, xargs, find -exec) do not hide one."""
    if any("gpgsign" in t.lower() or t == "--no-gpg-sign" for t in seg):
        raise Deny("commit signing cannot be turned off in the worker; if signing fails, leave the changes "
                   "uncommitted and report it")
    check_git_env(seg)
    words = [t for t in seg if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t)]
    if words and "$" in words[0] and SENSITIVE.search(" ".join(seg)):
        raise Deny("a variable as the program name next to a publishing word: write the command literally")
    for i, t in enumerate(seg):
        b = base(t)
        if b == "eval" or (b in SHELLS and "-c" in seg[i + 1:i + 2]):
            inner = " ".join(seg[i + 1:]) if b == "eval" else (seg[i + 2] if i + 2 < len(seg) else "")
            if depth > 4:
                raise Deny("too deeply nested shell commands")
            check_command(inner, cwd, depth + 1, git_env)
            continue
        if b not in WATCHED:
            continue
        args = seg[i + 1:]
        if b == "git":
            check_git(args, cwd, git_env or any(GIT_ENV.match(t) for t in seg[:i]))
        elif b == "gh":
            check_gh(args, cwd)
        elif b in ("npm", "pnpm"):
            sub = [a for a in args if not a.startswith("-")][:1]
            if sub and sub[0] in NPM_PUBLISH:
                raise Deny(f"{b} {sub[0]} is always blocked in the worker")
        elif b == "yarn":
            sub = [a for a in args if not a.startswith("-")][:2]
            if sub[:1] in (["publish"], ["unpublish"]) or sub == ["npm", "publish"]:
                raise Deny("yarn publish is always blocked in the worker")
        elif b == "cargo":
            sub = [a for a in args if not a.startswith("-")][:1]
            if sub and sub[0] in ("publish", "yank", "owner", "login"):
                raise Deny(f"cargo {sub[0]} is always blocked in the worker")
        elif b in PY_PUBLISH:
            if PY_PUBLISH[b] in args:
                raise Deny(f"{b} {PY_PUBLISH[b]} is always blocked in the worker")
        else:   # container tools
            sub = [a for a in args if not a.startswith("-")][:2]
            if "push" in sub[:1] or sub in (["image", "push"], ["manifest", "push"]):
                raise Deny(f"{b} push is always blocked in the worker")


def check_command(cmd, cwd, depth=0, git_env=False):
    """cwd None means unknown (after `cd $X`, `cd -`, ...): main_checkout() then fails closed."""
    segs = segments(cmd)
    if depth == 0:
        TOP_PART[1] = len(segs)
    for seg in segs:
        if depth == 0:
            TOP_PART[0] = seg
        words = [t for t in seg if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t)]
        if words[:1] in (["cd"], ["pushd"], ["popd"]):
            arg = [x for x in words[1:] if not x.startswith("-") or x == "-"][:1]
            if words[0] == "popd" or arg == ["-"] or (arg and ("$" in arg[0] or "`" in arg[0])):
                cwd = None
            elif not arg:
                cwd = os.path.expanduser("~")
            elif cwd is not None or os.path.isabs(os.path.expanduser(arg[0])):
                cwd = os.path.join(cwd or "/", os.path.expanduser(arg[0]))
            continue
        if (not words or words[0] in ("export", "declare", "typeset", "local", "readonly")) \
                and any(GIT_ENV.match(t) for t in seg):
            git_env = True                            # GIT_DIR=... for the commands after it
            continue
        check_segment(seg, cwd, depth, git_env)


def decide(data):
    if data.get("tool_name") in ("Agent", "Task"):
        ti = data.get("tool_input") or {}
        iso = ti.get("isolation") if isinstance(ti, dict) else None
        if iso:
            return "deny", ("publishing guardrail: sub-agents run without isolation (isolation: "
                            f"{str(iso)[:20]} is blocked): they share this task's worktree, where every rule applies; "
                            "give each one its own files and commit from the main session")
        return "allow", ""
    if data.get("tool_name") not in ("Bash", "Monitor"):
        return "allow", ""
    ti = data.get("tool_input") or {}
    cmd = ti.get("command") if isinstance(ti, dict) else None
    if not isinstance(cmd, str):
        return "allow", ""
    FULL_COMMAND[0] = cmd
    try:
        check_command(cmd, str(data.get("cwd") or os.getcwd()))
    except Deny as e:
        why = "publishing guardrail: " + str(e)
        if TOP_PART[1] > 1 and TOP_PART[0]:
            part = " ".join(TOP_PART[0])
            part = part if len(part) <= 160 else part[:157] + "..."
            why += (f". Blocked part of this chained command: `{part}`. Nothing in the command ran, the other parts "
                    "included: run those again on their own, without the blocked part")
        return "deny", why
    return "allow", ""


def main():
    try:
        data = json.loads(sys.stdin.read())
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        data = None
    if data is None:
        decision, reason = "deny", "publishing guardrail: unreadable hook input"
    else:
        decision, reason = decide(data)
    logp = os.environ.get("SW_HOOK_LOG")
    if logp and decision == "deny":
        try:
            ti = (data or {}).get("tool_input") or {}
            with open(logp, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "decision": decision,
                                     "what": str(ti.get("command", ""))[:500], "reason": reason}) + "\n")
        except OSError:
            pass
    if decision == "deny":
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))
    sys.exit(0)


if __name__ == "__main__":
    main()
