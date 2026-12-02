#!/usr/bin/env python3
"""The release layout (blue/green B9.5): immutable release dirs, the current/previous pointers, and the
pointer layer that late-binds the agent home's scripts and the worker's dispatcher to `current`.

  release.py build <ref> [--repo DIR]   build <agent home>/releases/<sha12> (or reuse it); prints its dir
  release.py switch <sha12|previous>    flip `current` to that release atomically; `previous` -> the old one
  release.py link-scripts               the agent home's scripts and probe.sh become symlinks via `current`
  release.py dispatcher                 write <agent home>/bin/dispatcher (resolves `current` once per start)
  release.py unit [--claude PATH]       write the persistent signal-worker.service (never started here)
  release.py status                     current, previous and the releases on disk, as JSON

install.sh --release drives it (see there); worker-deploy (B9.8) imports it. Layout:

  <agent home>/releases/<sha12>/        git archive of <sha>, read-only (dirs 0555, files 0444/0555), with
      RELEASE.json                      {sha, sha12, ref, built_at, built_by, ro_code, rendered, config_sha256,
                                        remote_check (B9.11, when pinned)}
  <agent home>/rendered/<sha12>-<cfg12>/ B9.12: the release's worker settings against another config
                                        (render_config, for worker-deploy --config; worker/cfgrender.py)
      rendered/worker/                  settings.json, mcp.json, rendered-from.json: hooks named under THIS
                                        release's dir, PATH and core.hooksPath under its ro code dir
      rendered/probe.sh                 session/probe.sh with this release's session dir filled in
      tools/remote-check/               B9.11: git archive of the remote-check commit remote-check.pin names
                                        (from SW_REMOTE_CHECK_REPO, no default);
                                        absent when the commit has no remote-check.pin
  <ro dir>/releases/<sha12>/            bin/ and git-hooks/ (worker/rocode.sh), allowed_signers: under the
                                        worker's read-only dir because its sandbox may read only that
                                        (the agent home is denied to it)
  <agent home>/current, previous        relative symlinks (releases/<sha12>), replaced by rename(2)
  <agent home>/bin/dispatcher           stable wrapper: readlink -f current, then exec that release's
                                        worker/start.sh --from-release
  <agent home>/<script>                 with link-scripts: symlink to current/scripts/<script>

Nothing here starts, stops or signals anything. Paths come from the same environment as worker/start.sh:
SIGNAL_AGENT_HOME, SW_RO_DIR, SAS_SYSTEMD_USER_DIR, HOME.
"""
import argparse, datetime, fcntl, getpass, hashlib, json, os, re, shlex, shutil, subprocess, sys, time

SHA12 = re.compile(r"[0-9a-f]{12}")
RELEASE_FILE = "RELEASE.json"
LAYOUT = 1                                  # RELEASE.json "layout": bump when the release dir's shape changes
DISPATCHER_MARKER = "# signal-group-agent: release dispatcher wrapper installed by install.sh --release"
UNIT_BASE = os.environ.get("SW_UNIT_NAME") or "signal-worker"   # SW_UNIT_NAME: tools/smoke_systemd.py only
if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", UNIT_BASE):
    raise ValueError(f"SW_UNIT_NAME {UNIT_BASE!r}: only letters, digits, '_', '.' and '-'")
UNIT_NAME = UNIT_BASE + ".service"
UNIT_ENV = ("SW_UNIT_NAME", "SW_UNIT_PREFIX")   # baked into the unit when set, so its dispatcher knows its name
HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "worker"))
import cfgrender  # noqa: E402  (B9.12: worker settings per (release, config); this tree's own copy)
PIN_FILE = "remote-check.pin"               # B9.11: the remote-check commit each release carries
REMOTE_CHECK_REPO = ""   # set SW_REMOTE_CHECK_REPO to the remote-check clone when a release pins one
REMOTE_CHECK_DIR = os.path.join("tools", "remote-check")


class ReleaseError(Exception):
    pass


def agent_home():
    return os.path.normpath(os.path.expanduser(os.environ.get("SIGNAL_AGENT_HOME") or "~/.signal-agent"))


def ro_dir():
    return os.path.expanduser(os.environ.get("SW_RO_DIR") or "~/.signal-worker-ro")


def unit_dir():
    return os.path.expanduser(os.environ.get("SAS_SYSTEMD_USER_DIR") or "~/.config/systemd/user")


def releases_dir(home=None):
    return os.path.join(home or agent_home(), "releases")


def ro_code_dir(sha12, ro=None):
    return os.path.join(ro or ro_dir(), "releases", sha12)


def _git(repo, *args):
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise ReleaseError(f"git {' '.join(args)}: {r.stderr.strip()[:300]}")
    return r.stdout.strip()


def resolve(repo, ref):
    """The full commit sha <ref> names in <repo>."""
    if not ref or ref.startswith("-"):
        raise ReleaseError(f"not a ref: {ref!r}")
    sha = _git(repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ReleaseError(f"{ref} does not name a commit in {repo}")
    return sha


def read_pin(path):
    """The 40-hex sha in a remote-check.pin: the first token of its first line that is neither blank nor a
    comment (#). None when the file does not exist; ReleaseError when it is not exactly that."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise ReleaseError(f"{PIN_FILE}: cannot read it: {e}")
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#"):
            sha = line.split()[0]
            if not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise ReleaseError(f"{PIN_FILE}: {sha[:60]!r} is not a full 40-hex commit sha")
            return sha
    raise ReleaseError(f"{PIN_FILE} names no commit")


def _archive_into(repo, sha, dest, what):
    """`git -C <repo> archive <sha>` extracted into <dest> (which must exist)."""
    archive = subprocess.Popen(["git", "-C", repo, "archive", "--format=tar", sha], stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE)
    untar = subprocess.run(["tar", "-x", "-f", "-", "-C", dest], stdin=archive.stdout, capture_output=True,
                           timeout=300)
    archive.stdout.close()
    err = archive.stderr.read().decode(errors="replace")
    archive.stderr.close()
    if archive.wait(timeout=60) != 0 or untar.returncode != 0:
        raise ReleaseError(f"git archive {what} failed: {(err or untar.stderr.decode(errors='replace'))[:300]}")


def _add_remote_check(tmp, env):
    """B9.11: archive the remote-check commit the release's remote-check.pin names into tools/remote-check/.
    Returns {"sha", "source"} or None when the release has no pin (a commit before B9.11)."""
    sha = read_pin(os.path.join(tmp, PIN_FILE))
    if sha is None:
        return None
    repo = (env if env is not None else os.environ).get("SW_REMOTE_CHECK_REPO") or REMOTE_CHECK_REPO
    if not repo or not os.path.isdir(repo):
        raise ReleaseError(f"{PIN_FILE}: no remote-check repo at {repo or '(unset)'} (SW_REMOTE_CHECK_REPO)")
    r = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "--quiet", sha + "^{commit}"],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or r.stdout.strip() != sha:
        raise ReleaseError(f"{PIN_FILE}: {sha[:12]} is not a commit in {repo}")
    dest = os.path.join(tmp, REMOTE_CHECK_DIR)
    if os.path.lexists(dest):
        raise ReleaseError(f"{REMOTE_CHECK_DIR} is already in the release tree: remove it from the commit")
    os.makedirs(dest, mode=0o755)
    _archive_into(repo, sha, dest, f"remote-check {sha[:12]}")
    if not os.path.isfile(os.path.join(dest, "src", "cli.ts")):
        raise ReleaseError(f"remote-check {sha[:12]} has no src/cli.ts")
    return {"sha": sha, "source": os.path.realpath(repo)}


def _writable(path):
    """Make a tree we own writable again (a release is read-only), so it can be replaced or removed."""
    if not os.path.lexists(path) or os.path.islink(path):
        return
    for d, dirs, _ in os.walk(path):
        try:
            os.chmod(d, 0o755)
        except OSError:
            pass


def remove_tree(path):
    """Remove a release (or ro code) dir we built: read-only on purpose, so made writable first."""
    if os.path.islink(path):
        os.unlink(path)
    elif os.path.lexists(path):
        _writable(path)
        shutil.rmtree(path)


def _read_only(path):
    """Dirs 0555, files 0555 when executable else 0444; symlinks (from git archive) left as they are."""
    for d, dirs, files in os.walk(path, topdown=False):
        for f in files:
            p = os.path.join(d, f)
            if os.path.islink(p):
                continue
            mode = os.stat(p).st_mode
            os.chmod(p, 0o555 if mode & 0o111 else 0o444)
        os.chmod(d, 0o555)


def read_release(path):
    """RELEASE.json of a release dir, or None when it is missing, unreadable or names another dir."""
    try:
        with open(os.path.join(path, RELEASE_FILE), encoding="utf-8") as fh:
            rel = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(rel, dict) or rel.get("sha12") != os.path.basename(os.path.normpath(path)) \
            or not str(rel.get("sha", "")).startswith(rel["sha12"]):
        return None
    return rel


def _sha256(path):
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return None


def _applied_commit(home):
    try:
        with open(os.path.join(home, "config.applied"), encoding="utf-8") as fh:
            m = re.match(r"commit ([0-9a-f]{40}|none)\s*$", fh.readline())
    except OSError:
        return None
    return m.group(1) if m else None


class _Lock:
    """releases/.build.lock: one build at a time (worker-deploy holds its own deploy.lock above this)."""
    def __init__(self, d):
        self.path = os.path.join(d, ".build.lock")

    def __enter__(self):
        self.fh = open(self.path, "a")
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self.fh.close()


def build(repo, ref, home=None, ro=None, env=None, log=print):
    """Build <home>/releases/<sha12> from `git archive <sha>` of <repo> (or reuse a complete one already
    there): install its bins and git hooks into <ro>/releases/<sha12>, render its worker settings with its
    own worker/start.sh --render-release, render probe.sh, write RELEASE.json, make it read-only, then
    rename the .tmp dir into place. Returns the release dir. A failure leaves nothing but a .tmp, which
    the next build removes."""
    home, ro = home or agent_home(), ro or ro_dir()
    sha = resolve(repo, ref)
    sha12 = sha[:12]
    rels = releases_dir(home)
    os.makedirs(rels, mode=0o750, exist_ok=True)
    final = os.path.join(rels, sha12)
    with _Lock(rels):
        if read_release(final):
            log(f"release {sha12} already built: {final}")
            return final
        for n in os.listdir(rels):                   # leftovers of an interrupted build
            if n.endswith(".tmp"):
                remove_tree(os.path.join(rels, n))
        if os.path.lexists(final):                   # no valid RELEASE.json: never finished, never used
            remove_tree(final)
        tmp = final + ".tmp"
        os.makedirs(tmp, mode=0o755)
        try:
            _archive_into(repo, sha, tmp, sha12)
            for need in ("worker/start.sh", "worker/render.py", "worker/rocode.sh", "worker/dispatch.py"):
                if not os.path.isfile(os.path.join(tmp, need)):
                    raise ReleaseError(f"{sha12} has no {need}: not a release-layout commit (B9.5 or later)")
            rc = _add_remote_check(tmp, env)
            # The read-only code first (rendering writes allowed_signers into it). Its final path is named in
            # the settings; nothing can use it before the release itself exists, so a stale one is replaced.
            code = ro_code_dir(sha12, ro)
            os.makedirs(os.path.dirname(code), mode=0o755, exist_ok=True)
            remove_tree(code + ".tmp")
            r = subprocess.run(["bash", "-c", '. "$1/rocode.sh" && install_ro_code "$1" "$2"', "rocode",
                                os.path.join(tmp, "worker"), code + ".tmp"], capture_output=True, text=True,
                               timeout=120, env=env)
            if r.returncode != 0:
                raise ReleaseError(f"installing the read-only code failed: {r.stderr.strip()[:500]}")
            remove_tree(code)
            os.rename(code + ".tmp", code)
            os.chmod(code, 0o755)
            r = subprocess.run(["bash", os.path.join(tmp, "worker", "start.sh"), "--render-release",
                                os.path.join(tmp, "rendered", "worker"), final, code], capture_output=True, text=True,
                               timeout=120, env=env)
            if r.returncode != 0:
                raise ReleaseError(f"rendering the worker settings failed: {(r.stderr or r.stdout).strip()[:800]}")
            os.chmod(code, 0o555)
            with open(os.path.join(tmp, "session", "probe.sh"), encoding="utf-8") as fh:
                probe = fh.read().replace("__INSTALLED_SESSION_DIR__", os.path.join(final, "session"))
            with open(os.path.join(tmp, "rendered", "probe.sh"), "w", encoding="utf-8") as fh:
                fh.write(probe)
            os.chmod(os.path.join(tmp, "rendered", "probe.sh"), 0o755)
            cfg = os.path.join(home, "config.json")
            rel = {"layout": LAYOUT, "sha": sha, "sha12": sha12, "ref": ref,
                   "built_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "built_by": getpass.getuser(), "source": os.path.realpath(repo),
                   "ro_code": code, "rendered": {"worker": os.path.join(final, "rendered", "worker"),
                                                 "probe": os.path.join(final, "rendered", "probe.sh")},
                   "config_sha256": _sha256(cfg), "config_applied": _applied_commit(home)}
            if rc:
                rel["remote_check"], rel["remote_check_source"] = rc["sha"], rc["source"]
            with open(os.path.join(tmp, RELEASE_FILE), "w", encoding="utf-8") as fh:
                json.dump(rel, fh, indent=2)
                fh.write("\n")
            _read_only(tmp)
            os.rename(tmp, final)
        except BaseException:
            remove_tree(tmp)
            raise
    log(f"built release {sha12} ({ref}): {final}")
    return final


def render_config(rel_dir, config_file, home=None, env=None, commit=None, log=print):
    """B9.12 (`worker-deploy --config`): render release <rel_dir>'s worker settings against <config_file> into
    <home>/rendered/<sha12>-<cfg12>/worker (cfgrender.render_dir), with that release's own
    `worker/start.sh --render-config`, read-only, through a .tmp dir and rename(2). Returns the settings dir: an
    existing render for that config is reused, and the release's own rendered/worker when it was built with
    this very config. <home> is where rendered/ goes (a dry run passes a throwaway one); the agent home the
    settings name comes from SIGNAL_AGENT_HOME in <env>, as for a build. ReleaseError when the release predates
    --render-config or rendering fails."""
    home = home or agent_home()
    rel = read_release(rel_dir)
    if not rel:
        raise ReleaseError(f"{rel_dir} is not a complete release")
    dg = cfgrender.digest(config_file)
    if not dg:
        raise ReleaseError(f"cannot read {config_file}")
    own = os.path.join(rel_dir, "rendered", "worker")
    if rel.get("config_sha256") == dg and os.path.isfile(os.path.join(own, "settings.json")):
        log(f"release {rel['sha12']} was built with this config: {own}")
        return own
    dest = cfgrender.render_dir(home, rel["sha12"], dg)
    if os.path.isfile(os.path.join(dest, "worker", "settings.json")) and \
            os.path.isfile(os.path.join(dest, cfgrender.RENDER_FILE)):
        log(f"already rendered: {dest}")
        return os.path.join(dest, "worker")
    start = os.path.join(rel_dir, "worker", "start.sh")
    try:
        with open(start, encoding="utf-8") as fh:
            if "--render-config)" not in fh.read():
                raise ReleaseError(f"release {rel['sha12']} predates per-config rendering (B9.12): deploy a "
                                   "newer release first, or use its build-time config")
    except OSError as e:
        raise ReleaseError(f"cannot read {start}: {e}")
    os.makedirs(os.path.dirname(dest), mode=0o750, exist_ok=True)
    tmp = dest + ".tmp"
    remove_tree(tmp)
    if os.path.lexists(dest):                         # no RENDER.json: never finished
        remove_tree(dest)
    os.makedirs(os.path.join(tmp, "worker"), mode=0o755)
    try:
        code = rel.get("ro_code") or ro_code_dir(rel["sha12"])
        r = subprocess.run(["bash", start, "--render-config", os.path.join(tmp, "worker"), os.path.join(dest, "worker"),
                            rel_dir, code], capture_output=True, text=True, timeout=120,
                           env=dict(env if env is not None else os.environ, SW_RENDER_CONFIG=config_file))
        if r.returncode != 0:
            raise ReleaseError(f"rendering {rel['sha12']} against the new config failed: "
                               f"{(r.stderr or r.stdout).strip()[-800:]}")
        meta = {"release": rel["sha12"], "config_sha256": dg, "config_commit": commit,
                "rendered_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "rendered_by": getpass.getuser()}
        with open(os.path.join(tmp, cfgrender.RENDER_FILE), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, indent=2)
            fh.write("\n")
        _read_only(tmp)
        os.rename(tmp, dest)
    except BaseException:
        remove_tree(tmp)
        raise
    log(f"rendered {rel['sha12']} for config {dg[:12]}: {dest}")
    return os.path.join(dest, "worker")


def config_renders(sha12, home=None):
    """The per-config render dirs of a release (<home>/rendered/<sha12>-*), for GC."""
    d = os.path.join(home or agent_home(), cfgrender.RENDERED)
    try:
        return sorted(os.path.join(d, n) for n in os.listdir(d) if n.startswith(sha12 + "-"))
    except OSError:
        return []


def _link(path):
    try:
        return os.readlink(path)
    except OSError:
        return None


def _symlink_atomic(target, path):
    """Point <path> at <target> with rename(2): a reader sees the old link or the new, never neither."""
    tmp = f"{path}.new.{os.getpid()}"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    os.symlink(target, tmp)
    os.replace(tmp, path)


def current(home=None):
    """sha12 that `current` points at, or None."""
    t = _link(os.path.join(home or agent_home(), "current"))
    return os.path.basename(os.path.normpath(t)) if t else None


def previous(home=None):
    t = _link(os.path.join(home or agent_home(), "previous"))
    return os.path.basename(os.path.normpath(t)) if t else None


def switch(sha12, home=None, log=print):
    """Flip `current` to releases/<sha12> (relative link, rename(2)); `previous` then names the release
    `current` named before. "previous" as <sha12> flips back. Returns (old sha12 or None, new sha12)."""
    home = home or agent_home()
    if sha12 == "previous":
        sha12 = previous(home)
        if not sha12:
            raise ReleaseError("no previous release to switch to")
    if not SHA12.fullmatch(sha12 or ""):
        raise ReleaseError(f"not a release id (12 hex digits): {sha12!r}")
    if not read_release(os.path.join(releases_dir(home), sha12)):
        raise ReleaseError(f"no complete release {sha12} in {releases_dir(home)}")
    old = current(home)
    if old == sha12:
        log(f"current is already {sha12}")
        return old, sha12
    _symlink_atomic(os.path.join("releases", sha12), os.path.join(home, "current"))
    if old and read_release(os.path.join(releases_dir(home), old)):
        _symlink_atomic(os.path.join("releases", old), os.path.join(home, "previous"))
    log(f"current: {old or '(none)'} -> {sha12}")
    return old, sha12


def link_scripts(home=None, log=print):
    """Each scripts/*.py and *.sh of the current release becomes <home>/<name> -> current/scripts/<name>
    (resolved per call, so the session's paths stay the same across flips), and <home>/probe.sh ->
    current/rendered/probe.sh. A regular file there is kept in <home>/pre-releases/<epoch>/ first. A link
    into current/scripts/ whose script the release no longer has is removed. Returns the names linked."""
    home = home or agent_home()
    cur = os.path.join(home, "current")
    if not read_release(os.path.realpath(cur)):
        raise ReleaseError(f"{cur} does not point at a complete release: switch first")
    src = os.path.join(cur, "scripts")
    names = sorted(n for n in os.listdir(src) if n.endswith((".py", ".sh")) and os.path.isfile(os.path.join(src, n)))
    links = {n: os.path.join("current", "scripts", n) for n in names}
    links["probe.sh"] = os.path.join("current", "rendered", "probe.sh")
    aside = os.path.join(home, "pre-releases", str(int(time.time())))
    for n, target in links.items():
        p = os.path.join(home, n)
        if os.path.lexists(p) and not os.path.islink(p):
            if not os.path.isfile(p):
                raise ReleaseError(f"{p} is not a file; move it away by hand")
            os.makedirs(aside, mode=0o750, exist_ok=True)
            shutil.copy2(p, os.path.join(aside, n))
        if _link(p) != target:
            _symlink_atomic(target, p)
    for n in sorted(os.listdir(home)):
        t = _link(os.path.join(home, n))
        if t and t.startswith(os.path.join("current", "scripts") + os.sep) and n not in links:
            os.unlink(os.path.join(home, n))
            log(f"removed {n}: the current release has no such script")
    if os.path.isdir(aside):
        log(f"kept the flat copies it replaced in {aside}")
    log(f"linked {len(links)} scripts in {home} via current/")
    return sorted(links)


DISPATCHER = """#!/usr/bin/env bash
@MARKER@
# The worker dispatcher's stable entry point (ExecStart of the persistent signal-worker unit). It resolves
# the `current` release ONCE, then runs that release's own worker/start.sh --from-release: a flip of
# `current` while it runs changes nothing until the next start. Arguments (--once, --dry-run) pass through.
set -euo pipefail
export SIGNAL_AGENT_HOME="${SIGNAL_AGENT_HOME:-@AGENT_HOME@}"
link=${SW_RELEASE_LINK:-$SIGNAL_AGENT_HOME/current}
rel=$(readlink -f -- "$link" || true)
if [ -z "$rel" ] || [ ! -f "$rel/RELEASE.json" ] || [ ! -f "$rel/worker/start.sh" ]; then
  echo "dispatcher: $link does not point at a release (install.sh --release <ref>)" >&2
  exit 78
fi
exec bash "$rel/worker/start.sh" --from-release "$@"
"""


def write_dispatcher(home=None, log=print):
    home = home or agent_home()
    d = os.path.join(home, "bin")
    os.makedirs(d, mode=0o750, exist_ok=True)
    p = os.path.join(d, "dispatcher")
    if os.path.lexists(p) and (os.path.islink(p) or DISPATCHER_MARKER not in open(p, encoding="utf-8").read()):
        aside = f"{p}.pre-release.{int(time.time())}"
        os.rename(p, aside)
        log(f"moved {p} aside to {aside} (not written by install.sh --release)")
    body = DISPATCHER.replace("@MARKER@", DISPATCHER_MARKER).replace("@AGENT_HOME@", home)
    with open(p + ".tmp", "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(p + ".tmp", 0o755)
    os.replace(p + ".tmp", p)
    log(f"wrote {p}")
    return p


def _unit_value(v):
    """A value for Environment=/ExecStart=: specifiers escaped, quotes and backslashes escaped."""
    if "\n" in v:
        raise ReleaseError("a unit value cannot hold a newline")
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def render_unit(home=None, path_env=None, claude=None, data=None, template=None):
    home = home or agent_home()
    with open(template or os.path.join(os.path.dirname(HERE), "service", "signal-worker.service.template"),
              encoding="utf-8") as fh:
        body = fh.read()
    subs = {"@AGENT_HOME@": home, "@AGENT_DATA@": data or os.environ.get("SIGNAL_AGENT_DATA") or home + "-data",
            "@PATH@": path_env if path_env is not None else os.environ.get("PATH", "/usr/bin:/bin"),
            "@CLAUDE@": claude or shutil.which(os.environ.get("SW_CLAUDE") or "claude") or "claude"}
    for k, v in subs.items():
        body = body.replace(k, _unit_value(v))
    if re.search(r"@[A-Z_]+@", body):
        raise ReleaseError("unrendered placeholder in the unit template")
    extra = "".join(f'Environment="{k}={_unit_value(os.environ[k])}"\n' for k in UNIT_ENV if os.environ.get(k))
    if extra:                                     # a smoke unit only; the live unit's text is unchanged
        body = body.replace("Environment=PYTHONDONTWRITEBYTECODE=1\n", "Environment=PYTHONDONTWRITEBYTECODE=1\n" + extra, 1)
    return body


def write_unit(home=None, udir=None, log=print, **kw):
    """Write <unit dir>/signal-worker.service (ExecStart=<home>/bin/dispatcher). Never enables, starts or
    reloads anything: install.sh does the daemon-reload, and B9.12's bootstrap starts it."""
    udir = udir or unit_dir()
    os.makedirs(udir, exist_ok=True)
    p = os.path.join(udir, UNIT_NAME)
    body = render_unit(home, **kw)
    with open(p + ".tmp", "w", encoding="utf-8") as fh:
        fh.write(body)
    os.replace(p + ".tmp", p)
    log(f"wrote {p}")
    return p


SUPERVISOR = "signal-worker-supervisor.service"


def write_supervisor_unit(home=None, udir=None, data=None, path_env=None, python=None, log=print):
    """B9.10: when the supervisor's service is installed (./install.sh --supervisor), re-render it so its
    ExecStart runs <home>/current/worker/supervisor.py (resolved per tick) instead of the source checkout's,
    whose start.sh --systemd refuses once the persistent unit exists. The timer is untouched. Returns the path
    written, or None when no supervisor is installed. No daemon-reload (the caller does one)."""
    home = home or agent_home()
    udir = udir or unit_dir()
    p = os.path.join(udir, SUPERVISOR)
    if not os.path.isfile(p):
        return None
    with open(os.path.join(os.path.dirname(HERE), "service", SUPERVISOR + ".template"), encoding="utf-8") as fh:
        body = fh.read()
    py = python or ("/usr/bin/python3" if os.path.exists("/usr/bin/python3") else shutil.which("python3"))
    subs = {"@REPO@": os.path.join(home, "current"), "@AGENT_HOME@": home,
            "@AGENT_DATA@": data or os.environ.get("SIGNAL_AGENT_DATA") or home + "-data",
            "@PATH@": path_env if path_env is not None else os.environ.get("PATH", "/usr/bin:/bin"), "@PYTHON@": py}
    for k, v in subs.items():
        if any(c in v for c in "\n\"\\%#"):
            raise ReleaseError(f"{k} {v!r}: a character the supervisor template cannot take")
        body = body.replace(k, v)
    if re.search(r"@[A-Z_]+@", body):
        raise ReleaseError("unrendered placeholder in the supervisor template")
    with open(p + ".tmp", "w", encoding="utf-8") as fh:
        fh.write(body)
    os.replace(p + ".tmp", p)
    log(f"wrote {p} (runs current/worker/supervisor.py)")
    return p


START_MARKER = "# signal-group-agent: start wrapper installed by install.sh"   # install.sh's, kept identical
START = """#!/usr/bin/env bash
@MARKER@
# Starts the Signal agent session from the current release (B9.9): --dry-run, --render-only, --approve-prompt,
# --no-prompt, --fingerprint, -- ARGS
export SIGNAL_AGENT_HOME="${SIGNAL_AGENT_HOME:-@AGENT_HOME@}"
exec bash @LAUNCH@ "$@"
"""


def start_command_path(bin_dir=None):
    return os.path.join(os.path.expanduser(bin_dir or os.environ.get("SIGNAL_AGENT_BIN_DIR") or "~/bin"),
                        "signal-agent-start")


def write_start_command(home=None, bin_dir=None, log=print):
    """B9.9: <bin>/signal-agent-start (SIGNAL_AGENT_BIN_DIR, default ~/bin) runs <home>/current/session/launch.sh,
    so the session starts from whatever release is current. A file there without install.sh's marker, or a
    symlink, is moved aside as signal-agent-start.pre-repo.<epoch> (as install.sh does), never overwritten."""
    home = home or agent_home()
    dest = start_command_path(bin_dir)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.lexists(dest):
        foreign = os.path.islink(dest)
        if not foreign:
            try:
                with open(dest, encoding="utf-8", errors="replace") as fh:
                    foreign = START_MARKER not in fh.read().splitlines()
            except OSError:
                foreign = True
        if foreign:
            aside = f"{dest}.pre-repo.{int(time.time())}"
            os.rename(dest, aside)
            log(f"moved {dest} aside to {aside} (not written by install.sh)")
    launch = os.path.join(home, "current", "session", "launch.sh")
    body = START.replace("@MARKER@", START_MARKER).replace("@LAUNCH@", shlex.quote(launch))
    body = body.replace("@AGENT_HOME@", home.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
                        .replace("`", "\\`"))
    with open(dest + ".tmp", "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(dest + ".tmp", 0o755)
    os.replace(dest + ".tmp", dest)
    log(f"wrote {dest} (runs {launch})")
    return dest


def status(home=None):
    home = home or agent_home()
    rels = releases_dir(home)
    out = {"current": current(home), "previous": previous(home), "releases": []}
    if os.path.isdir(rels):
        for n in sorted(os.listdir(rels)):
            if SHA12.fullmatch(n):
                rel = read_release(os.path.join(rels, n)) or {}
                out["releases"].append({"sha12": n, "complete": bool(rel), "ref": rel.get("ref"),
                                        "built_at": rel.get("built_at")})
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("ref")
    b.add_argument("--repo", default=os.path.dirname(HERE))
    s = sub.add_parser("switch")
    s.add_argument("sha12")
    sub.add_parser("link-scripts")
    sub.add_parser("dispatcher")
    u = sub.add_parser("unit")
    u.add_argument("--claude")
    sub.add_parser("status")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "build":
            print(build(a.repo, a.ref, log=lambda m: print(m, file=sys.stderr)))
        elif a.cmd == "switch":
            switch(a.sha12)
        elif a.cmd == "link-scripts":
            link_scripts()
        elif a.cmd == "dispatcher":
            write_dispatcher()
        elif a.cmd == "unit":
            write_unit(claude=a.claude)
        else:
            print(json.dumps(status(), indent=2))
    except (ReleaseError, OSError, subprocess.SubprocessError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
