#!/usr/bin/env python3
"""Make every package manager use the worker sandbox's network proxy.

Claude Code's sandbox runs commands in a network namespace with no route out: the only way out
is its proxy on the host, which it names in HTTP_PROXY / HTTPS_PROXY (and ALL_PROXY, NO_PROXY).
The proxy's port is chosen at run time, so the rendered settings cannot name it. Many tools never
read those variables, and fail as if the registry were blocked:
  - Yarn Berry (2+) reads only its own httpProxy/httpsProxy settings: YARN_HTTP(S)_PROXY;
  - prebuild-install, node-pre-gyp, sharp and node-gyp read npm's config (npm_config_*proxy);
  - Node's own fetch/http (corepack, many postinstall downloaders) read the variables only with
    NODE_USE_ENV_PROXY=1 (Node 24, 22.21+); on older Node (example-wallet pins 20.19) fetch() is
    wrapped by node-proxy-preload.cjs, added to NODE_OPTIONS (askar, anoncreds and indy-vdr
    download their prebuilt libraries with fetch); @electron/get and friends use global-agent;
  - curl and some libcurl users read only the lower-case http_proxy;
  - Java (Gradle, the Android SDK tools) reads only -Dhttp(s).proxyHost/-Port system properties.
proxy_env() derives all of these from whichever proxy variable is set, never overriding a value
that is already set. wk-heavy applies it to every step; wk-env.sh (the sandbox's BASH_ENV)
applies it to every shell command, and also puts the Node version the repo pins (.nvmrc,
.node-version) first on PATH when nvm has it installed (pinned_node_bin).

  toolenv.py --sh     print `export K=V` lines for a shell to eval
"""
import os, shlex, sys
from urllib.parse import urlsplit

sys.dont_write_bytecode = True
# Wraps fetch() to use the proxy on Node versions whose fetch ignores it (node-proxy-preload.cjs)
PRELOAD = os.path.join(os.path.dirname(os.path.realpath(__file__)), "node-proxy-preload.cjs")


def _proxy(env):
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        v = env.get(k)
        if v:
            return v
    return None


def proxy_env(env=None):
    """The variables to add to `env` (default os.environ) so each tool uses the proxy; {} when no
    proxy is set (outside the sandbox nothing changes)."""
    env = os.environ if env is None else env
    p = _proxy(env)
    if not p:
        return {}
    http = env.get("HTTP_PROXY") or env.get("http_proxy") or p
    no = env.get("NO_PROXY") or env.get("no_proxy") or ""
    want = {
        "HTTPS_PROXY": p, "https_proxy": p, "HTTP_PROXY": http, "http_proxy": http,
        "YARN_HTTPS_PROXY": p, "YARN_HTTP_PROXY": http,
        "npm_config_https_proxy": p, "npm_config_proxy": http,
        "NODE_USE_ENV_PROXY": "1",
        "GLOBAL_AGENT_HTTPS_PROXY": p, "GLOBAL_AGENT_HTTP_PROXY": http, "ELECTRON_GET_USE_PROXY": "1",
        "CARGO_HTTP_PROXY": p,
    }
    if no:
        want.update(NO_PROXY=no, no_proxy=no, GLOBAL_AGENT_NO_PROXY=no)
    out = {k: v for k, v in want.items() if not env.get(k)}
    opts = env.get("NODE_OPTIONS", "")
    if os.path.isfile(PRELOAD) and not any(c.isspace() for c in PRELOAD) and PRELOAD not in opts:
        out["NODE_OPTIONS"] = (opts + " --require " + PRELOAD).strip()
    u = urlsplit(p if "://" in p else "http://" + p)
    try:
        port = u.port
    except ValueError:
        port = None
    if u.hostname and u.scheme in ("http", "https") and "-Dhttps.proxyHost" not in env.get("JAVA_TOOL_OPTIONS", ""):
        port = port or (443 if u.scheme == "https" else 80)
        skip = "|".join(h.strip() for h in no.split(",") if h.strip() and "|" not in h) or "localhost|127.0.0.1"
        props = " ".join(f"-D{s}.proxyHost={u.hostname} -D{s}.proxyPort={port}" for s in ("http", "https"))
        props += f" -Dhttp.nonProxyHosts={shlex.quote(skip)}"
        cur = env.get("JAVA_TOOL_OPTIONS", "")
        out["JAVA_TOOL_OPTIONS"] = (cur + " " + props).strip()
    return out


def _vkey(name):
    try:
        return tuple(int(x) for x in name.lstrip("v").split("."))
    except ValueError:
        return ()


def pinned_node_bin(cwd=None, env=None):
    """The bin dir of an installed Node (nvm's $NVM_DIR/versions/node/v*) matching the version the
    repo pins in .nvmrc or .node-version (searched from cwd up to the repo root), or None. Exact
    versions match exactly; "20" or "20.19" match the newest installed 20.x / 20.19.x. Repos such
    as example-wallet enforce their engines range at install time, so the worker must use it."""
    env = os.environ if env is None else env
    try:
        cwd = os.path.abspath(cwd or os.getcwd())
    except OSError:                   # the working directory was removed: no pin to read, and the proxy
        return None                   # lines (shell_lines) must still be printed
    want = None
    d = cwd
    while True:
        for f in (".nvmrc", ".node-version"):
            try:
                with open(os.path.join(d, f), encoding="utf-8") as fh:
                    want = fh.read(64).strip().lstrip("v")
            except OSError:
                continue
            break
        if want or os.path.exists(os.path.join(d, ".git")) or os.path.dirname(d) == d:
            break
        d = os.path.dirname(d)
    if not want or not all(p.isdigit() for p in want.split(".")):
        return None
    root = os.path.join(env.get("NVM_DIR") or os.path.join(env.get("HOME", "/nonexistent"), ".nvm"),
                        "versions", "node")
    try:
        names = os.listdir(root)
    except OSError:
        return None
    parts = want.split(".")
    found = [n for n in names if n.lstrip("v").split(".")[:len(parts)] == parts and _vkey(n)]
    if not found:
        return None
    b = os.path.join(root, max(found, key=_vkey), "bin")
    return b if os.path.isfile(os.path.join(b, "node")) else None


def shell_lines(env=None, cwd=None):
    env = os.environ if env is None else env
    lines = [f"export {k}={shlex.quote(v)}" for k, v in sorted(proxy_env(env).items())]
    b = pinned_node_bin(cwd, env)
    if b and env.get("PATH", "").split(":")[0] != b:
        lines.append(f"export PATH={shlex.quote(b)}:\"$PATH\"")
    return lines


def main(argv):
    if argv[1:] != ["--sh"]:
        print(__doc__.strip().splitlines()[-1].strip(), file=sys.stderr)
        return 2
    for line in shell_lines():
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
