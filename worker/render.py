"""Render the worker's settings.json.template into a settings dir (settings.json, mcp.json,
rendered-from.json, files 0444), as worker/start.sh and the release build (tools/release.py) do.

  python3 -I -B render.py TEMPLATE DEST create|nocreate REPO_DIR WORK_DIR AGENT_HOME AGENT_DATA CONF_DIR STATE_DIR \
      CLAUDE_DIR CACHE_DIR AGENT_CLAUDE_DIR AGENT_CONF_DIR AGENT_STATE_DIR PYTHON SCRATCH DEV_CLAUDE_MD BOT_DIR \
      RO_DIR SRV_CONFIG_ROOT [RO_CODE_DIR]

REPO_DIR is the tree whose hooks the settings name (worker/hooks, session/hooks): the checkout for a flat
install, releases/<sha12> for a release. RO_CODE_DIR (default RO_DIR) holds the worker's read-only code:
bin/ (first on its PATH, and BASH_ENV), git-hooks/ (core.hooksPath) and allowed_signers. A release passes
RO_DIR/releases/<sha12>, so a task started on that release keeps that release's bins and git hooks after a flip.
"""
import json, os, re, shlex, shutil, subprocess, sys
(tpl, dest, create, repo_dir, work_dir, agent, data, conf, state, claude_dir, cache, agent_claude, agent_conf,
 agent_state, python, scratch, dev_claude_md, bot_dir, ro_dir, srv_root) = sys.argv[1:21]
ro_code = sys.argv[21] if len(sys.argv) > 21 and sys.argv[21] else ro_dir
def _under(p, root):
    return p == root or p.startswith(root.rstrip("/") + "/")
for p in (work_dir, bot_dir, cache, ro_dir):          # everything the worker may read or write
    if not srv_root.startswith("/") or _under(p, srv_root) or _under(srv_root, p):
        sys.exit(f"the shared config tree {srv_root} overlaps {p}; the worker must never reach it")
# workercfg from this file's own tree (realpath: never a sibling release through a symlink); REPO_DIR may
# name a release that is still being built.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "scripts"))
os.environ["SAS_WORK_DIR"] = work_dir
import workercfg
# B9.12: start.sh --render-config renders against another config file (worker-deploy --config, before it installs it)
with open(os.environ.get("SW_RENDER_CONFIG") or os.path.join(agent, "config.json"), encoding="utf-8") as fh:
    _cfg = json.load(fh)
w, problems = workercfg.parse(_cfg, work_dir)
hide = workercfg.hide_paths(_cfg)      # config.json "hide_paths": folders neither sandbox may read (default none)
if problems:
    sys.exit("config.json worker block has problems (run install.sh --check):\n  " + "\n  ".join(problems))
if not w["repos"]:
    sys.exit("config.json worker.repos is empty: nothing for the worker to work on")
home = os.path.expanduser("~")
# Each task runs in its own worktree, <work_dir>/.wk-worktrees/<repo>/<task id> (worker/dispatch.py),
# whose git metadata lives in the owner's repo: name them all safe with git's "/*" pattern.
worktrees_glob = os.path.join(work_dir, ".wk-worktrees") + "/*"
subs = {"@SRV_CONFIG_ROOT@": srv_root,
        "@WORK_DIR@": work_dir, "@AGENT_HOME@": agent, "@AGENT_DATA@": data, "@CONF_DIR@": conf, "@STATE_DIR@": state,
        "@CLAUDE_DIR@": claude_dir, "@CACHE_DIR@": cache, "@AGENT_CLAUDE_DIR@": agent_claude,
        "@AGENT_CONF_DIR@": agent_conf, "@AGENT_STATE_DIR@": agent_state,
        "@SCRATCH@": scratch, "@DEV_CLAUDE_MD@": dev_claude_md, "@BOT_DIR@": bot_dir, "@RO_DIR@": ro_dir,
        "@RO_CODE_DIR@": ro_code,
        "@RESERVE_GIB@": f"{w['reserve_gib']:g}",
        "@WORKER_HOOKS_DIR@": os.path.join(repo_dir, "worker", "hooks"),
        "@SESSION_HOOKS_DIR@": os.path.join(repo_dir, "session", "hooks"),
        "@ALLOW_PUSH@": "1" if w["allow_push"] else "0",
        "@SAFE_DIRS@": ":".join(sorted(w["repos"].values()) + [worktrees_glob]), "@PYTHON@": python, "@HIDE_ROOTS@": ":".join(hide)}
def walk(v, key=None):
    if isinstance(v, dict):
        return {k: walk(x, k) for k, x in v.items()}
    if isinstance(v, list):
        return [walk(x) for x in v]
    if isinstance(v, str):
        for k, s in subs.items():
            v = v.replace(k, shlex.quote(s) if key == "command" else s)
        if re.search(r"@[A-Z_]+@", v):
            sys.exit(f"unrendered placeholder in {v!r}")
        return v
    return v
with open(tpl, encoding="utf-8") as fh:
    out = walk(json.load(fh))
fs, env = out["sandbox"]["filesystem"], out["env"]
out["sandbox"]["network"]["allowedDomains"] = list(w["allowed_domains"])
# Toolchains, read-only: whichever exist now (start.sh re-renders on every start).
path = [os.path.join(ro_code, "bin")]                # wk-heavy, wk-build
# corepack's yarn/pnpm shims (start.sh runs `corepack enable --install-directory` there: node's
# own bin dir is read-only in the sandbox, so `corepack enable` cannot run inside it), then what
# `cargo install` puts in the cache's CARGO_HOME (cargo-nextest and the like).
path += [os.path.join(cache, "corepack-shims"), os.path.join(cache, "cargo", "bin")]
for d in ("~/.cargo", "~/.rustup", "~/.bun", "~/.local/bin", "~/.volta", "~/.nvm", "~/.fnm", "~/.gitconfig",
          "~/.config/git"):
    p = os.path.expanduser(d)
    if os.path.exists(p):
        fs["allowRead"].append(p)
for d in ("~/.cargo/bin", "~/.bun/bin", "~/.volta/bin", "~/.local/bin"):
    if os.path.isdir(os.path.expanduser(d)):
        path.append(os.path.expanduser(d))
node = shutil.which("node")
if node:
    real = os.path.realpath(node)
    if real.startswith(home.rstrip("/") + "/"):
        top = os.path.join(home, os.path.relpath(real, home).split(os.sep)[0])
        if top not in fs["allowRead"]:
            fs["allowRead"].append(top)
    if os.path.dirname(node) not in path:
        path.append(os.path.dirname(node))
# rustup installs the toolchain a repo pins (rust-toolchain.toml) into ~/.rustup, which is already
# persistent and shared by every task. Without one, RUSTUP_HOME is the shared cache's rustup dir, so a
# rustup on PATH (a distro package, or one installed later) keeps its toolchains there.
rustup = os.path.expanduser("~/.rustup")
if os.path.isdir(rustup):
    fs["allowWrite"].append(rustup)
    env["RUSTUP_HOME"] = rustup
else:
    env["RUSTUP_HOME"] = os.path.join(cache, "rustup")
env["PATH"] = ":".join(path + [p for p in ("/usr/local/bin", "/usr/bin", "/bin") if p not in path])
# Git: dev does not own the work_dir repos, so name each one safe (every repo discovery found, for
# "auto"). Without push rights, also rewrite every push URL to an unusable scheme, a second layer
# under the hook. With them, git asks gh for GitHub credentials, and gh uses GH_TOKEN, which the
# dispatcher sets from the token file (never readable inside either sandbox).
git = [("safe.directory", p) for p in sorted(w["repos"].values())] + [("safe.directory", worktrees_glob)]
# The sandbox has no ssh (and no key): fetch GitHub over HTTPS instead, through the proxy (an
# origin like git@github.com:org/repo, git dependencies in Cargo.toml or package.json).
git += [("url.https://github.com/.insteadOf", p) for p in ("git@github.com:", "ssh://git@github.com/")]
gh_bin = shutil.which("gh")
if w["allow_push"] and gh_bin:
    git += [("credential.https://github.com.helper", ""),
            ("credential.https://github.com.helper", "!" + shlex.quote(gh_bin) + " auth git-credential")]
    # The worker has no SSH key, so pushes to GitHub SSH remotes (e.g. git@github.com:org/repo) go
    # over HTTPS with the token instead. Fetches keep their configured URL.
    git += [("url.https://github.com/.pushInsteadOf", p)
            for p in ("git@github.com:", "ssh://git@github.com/")]
# Signing: inert until the key exists. With <worker config dir>/signing_key (an SSH ed25519 private
# key, 0600, owned by dev), the worker's git signs with it; dev's name and email are copied from its
# global git config. The sandbox may read that one file (the rest of the dir stays denied); the
# Signal agent's sandbox denies the whole dir. Without it, commits cannot be signed and the worker
# leaves its changes uncommitted and says so.
key = os.environ.get("SW_SIGNING_KEY") or os.path.join(claude_dir, "signing_key")
if os.path.isfile(key) and not os.path.islink(key):
    st = os.stat(key)
    if st.st_mode & 0o077 or st.st_uid != os.getuid():
        sys.exit(f"{key} must be owned by you with mode 0600 (chmod 600 {key})")
    fs["allowRead"].append(key)
    git += [("gpg.format", "ssh"), ("user.signingkey", key), ("commit.gpgsign", "true")]
    for k in ("user.name", "user.email"):
        try:
            v = subprocess.run(["git", "config", "--global", "--get", k], capture_output=True, text=True,
                               timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            v = ""
        if v:
            git.append((k, v))
    # allowed_signers: the worker's own public key (signing_key.pub, else derived with ssh-keygen -y),
    # for its email, plus the entries of dev's global gpg.ssh.allowedSignersFile, so a local signature
    # check (git log --format=%G?, git verify-commit) inside the sandbox reads G, not U, for the
    # worker's own commits. Written read-only into the worker's read-only dir on every start.
    signers = os.path.join(ro_code, "allowed_signers")
    email = dict(git).get("user.email", "")
    pub = ""
    try:
        with open(key + ".pub", encoding="utf-8") as fh:
            pub = fh.read().strip()
    except OSError:
        try:
            pub = subprocess.run(["ssh-keygen", "-y", "-f", key], capture_output=True, text=True,
                                 timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pub = ""
    lines = []
    # The principal only names the key: %G? reads G for any principal whose key matches, so without a
    # global user.email the worker's key still goes in (under a fixed name) instead of being left out,
    # which made the worker's own commits read U when dev's file holds only other keys.
    if re.match(r"(ssh-|ecdsa-|sk-)", pub):                       # ed25519, rsa, ecdsa and security keys
        lines.append(f'{email or "signal-worker"} namespaces="git" {" ".join(pub.split()[:2])}')
    else:
        print("WARNING: the worker's signing key's public half could not be read (no signing_key.pub and "
              "ssh-keygen -y failed): its own commits will read U in local signature checks, and the "
              "publishing hook will refuse its pushes", file=sys.stderr)
    try:
        dev_signers = subprocess.run(["git", "config", "--global", "--get", "gpg.ssh.allowedSignersFile"],
                                     capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        dev_signers = ""
    if dev_signers:
        try:
            with open(os.path.expanduser(dev_signers), encoding="utf-8") as fh:
                lines += [l.strip() for l in fh if l.strip() and not l.lstrip().startswith("#")]
        except OSError:
            pass
    lines = list(dict.fromkeys(lines))
    if lines:
        git.append(("gpg.ssh.allowedSignersFile", signers))
        if create == "create":
            os.makedirs(ro_code, mode=0o755, exist_ok=True)
            if os.path.lexists(signers):
                os.chmod(signers, 0o644)
            with open(signers + ".tmp", "w", encoding="utf-8") as fh:
                fh.write("# Rendered by worker/start.sh: the worker's signing key and dev's allowed signers.\n")
                fh.write("\n".join(lines) + "\n")
            os.chmod(signers + ".tmp", 0o444)
            os.replace(signers + ".tmp", signers)
    else:
        print("WARNING: no allowed_signers for the worker (no signing_key.pub and ssh-keygen -y failed, or no "
              "user.email): local signature checks will read U", file=sys.stderr)
# Sign-off everywhere (2026-11-29): the worker's git hooks (worker/githooks/hook, copied below into the
# read-only dir under every client-side hook name). In command scope (GIT_CONFIG_*), so no repo, worktree or
# include can point it elsewhere; the hook chains to each repo's own hooks, and its commit-msg refuses a
# message without the worker's Signed-off-by: line. The publishing hook refuses any override of it.
git.append(("core.hooksPath", os.path.join(ro_code, "git-hooks")))
if not w["allow_push"]:
    git += [("url.push-disabled-by-signal-worker://.pushInsteadOf", p)
            for p in ("https://", "http://", "ssh://", "git://", "git@")]
env["GIT_CONFIG_COUNT"] = str(len(git))
for i, (k, v) in enumerate(git):
    env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
# dev's own gh login (~/.config/gh, in the template, and $GH_CONFIG_DIR if dev sets one) is never
# the worker's: it pushes only with its own token file, passed as GH_TOKEN by the dispatcher.
fs["denyRead"] += hide
dev_gh = os.environ.get("GH_CONFIG_DIR") or ""
if dev_gh and os.path.isabs(dev_gh):
    dev_gh = os.path.normpath(dev_gh)
    fs["denyRead"].append(dev_gh)
    out["permissions"]["deny"] += [f"Read(/{dev_gh}/**)", f"Edit(/{dev_gh}/**)"]
# A deny for a path that does not exist makes bwrap try to create it (and fail when its parent
# is read-only), so absent paths are dropped; start.sh re-renders on every start.
for k in ("denyRead", "denyWrite"):
    fs[k] = [p for p in fs[k] if not p.startswith("/") or os.path.lexists(p)]
for name, obj in (("settings.json", out), ("mcp.json", {"mcpServers": {}}), ("rendered-from.json", w)):
    p = os.path.join(dest, name)
    if os.path.exists(p):
        os.chmod(p, 0o644)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2)
        fh.write("\n")
    os.chmod(tmp, 0o444)
    os.replace(tmp, p)
