"""Sandbox placeholders: the empty mount points Claude Code's sandbox (bwrap) leaves in a worktree.

To keep a session from writing its shell rc files, git config, editor and Claude settings, the
sandbox bind-mounts over a fixed set of names at the top of the working directory, and when one is
missing it first creates an empty file or directory there as the mount point. Those placeholders
stay behind and show up as untracked files, so every "is the tree clean?" check (wk-build, the
build broker, the dispatcher's kept-worktree and finish checks) refused every task worktree.

dirty_lines() is `git status --porcelain` minus exactly those placeholders: an untracked (`??`)
path whose first component is one of NAMES and which is empty, that is a 0-byte regular file, an
empty directory, or /dev/null bound over it (what the sandbox shows from inside). Anything with
content, any tracked change, any symlink, and any other name still counts as dirty.

Git has no per-worktree exclude file (`$GIT_DIR/info/exclude` of a linked worktree is ignored;
`git rev-parse --git-path info/exclude` points at the common dir), and the common one would also
hide these names in the owner's own checkout, where the deletion guardrail treats ignored files
as unprotected. So nothing is written to any exclude file: the checks filter instead.
"""
import os, stat, subprocess

NAMES = frozenset({".bashrc", ".bash_profile", ".profile", ".zshrc", ".zprofile", ".gitconfig", ".gitmodules",
                   ".ripgreprc", ".mcp.json", ".idea", ".vscode", ".claude"})


def _devnull_rdev():
    try:
        return os.stat("/dev/null").st_rdev
    except OSError:
        return None


def _empty(path, depth=0):
    """True for a 0-byte regular file, /dev/null, or a directory holding only such things."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISREG(st.st_mode):
        return st.st_size == 0
    if stat.S_ISCHR(st.st_mode):
        return st.st_rdev == _devnull_rdev()
    if stat.S_ISDIR(st.st_mode) and depth < 4:
        try:
            names = os.listdir(path)
        except OSError:
            return False
        return all(_empty(os.path.join(path, n), depth + 1) for n in names)
    return False


def is_placeholder(worktree, line):
    """One `git status --porcelain` (v1) line: is it an untracked sandbox placeholder?"""
    if not line.startswith("?? "):
        return False
    rel = line[3:]
    if rel.startswith('"'):                      # quoted (unusual characters): never one of ours
        return False
    rel = rel.rstrip("/")
    parts = rel.split("/")
    if parts[0] not in NAMES or ".." in parts or "" in parts:
        return False
    return _empty(os.path.join(worktree, rel))


def filter_status(worktree, porcelain):
    """The porcelain text's lines that are not sandbox placeholders."""
    return [ln for ln in porcelain.splitlines() if ln.strip() and not is_placeholder(worktree, ln)]


def dirty_lines(worktree, git=("git",), untracked="all", env=None, timeout=60):
    """`git status --porcelain` lines of the worktree that are real changes (placeholders dropped).
    Raises OSError when git status fails, so a caller fails closed."""
    r = subprocess.run([*git, "status", "--porcelain", f"--untracked-files={untracked}"], cwd=worktree,
                       capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)
    if r.returncode != 0:
        raise OSError(f"git status failed: {r.stderr.strip()[-200:]}")
    return filter_status(worktree, r.stdout)


def remove_placeholders(worktree, porcelain):
    """Delete the untracked sandbox placeholders of a worktree, and nothing else, so a later
    `git worktree remove` or clean check sees the tree as it really is. `porcelain` is the output of
    `git status --porcelain --untracked-files=normal` in that worktree (the caller runs git, with
    its own safe.directory settings). For the host only, after the sandboxed session has ended
    (inside it they are mount points). Only empty entries named in NAMES that git reports as
    untracked are touched; a directory is removed bottom-up and only while empty. Returns the
    removed paths, relative."""
    removed = []
    for line in porcelain.splitlines():
        rel = line[3:].rstrip("/")
        if not is_placeholder(worktree, line):
            continue
        if "/" in rel:                            # an untracked file inside a partly tracked .claude/
            p = os.path.join(worktree, rel)
            st = os.lstat(p)
            if stat.S_ISREG(st.st_mode) and st.st_size == 0:
                os.unlink(p)
                removed.append(rel)
            continue
        top = os.path.join(worktree, rel)
        if not _empty(top):
            continue
        if os.path.isdir(top) and not os.path.islink(top):
            for d, dirs, files in os.walk(top, topdown=False):
                for f in files:
                    p = os.path.join(d, f)
                    st = os.lstat(p)
                    if stat.S_ISREG(st.st_mode) and st.st_size == 0:
                        os.unlink(p)
                os.rmdir(d)                       # fails (OSError) if anything non-empty appeared
        else:
            st = os.lstat(top)
            if stat.S_ISREG(st.st_mode) and st.st_size == 0:
                os.unlink(top)
            else:
                continue
        removed.append(os.path.basename(top))
    return removed
