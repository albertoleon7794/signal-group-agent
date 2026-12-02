#!/usr/bin/env python3
"""Worker settings per (release, config) (blue/green B9.12). Stdlib only, no side effects.

A release's worker settings are rendered once, at build, against the config.json installed then
(releases/<sha12>/rendered/worker, RELEASE.json `config_sha256`). `worker-deploy --config` installs a new
config.json without a new release: it first renders the same release against the new config into

  <agent home>/rendered/<sha12>-<cfg12>/worker/      settings.json, mcp.json, rendered-from.json (0444)
  <agent home>/rendered/<sha12>-<cfg12>/RENDER.json  {release, config_sha256, config_commit, rendered_at, ...}

where <cfg12> is the first 12 hex digits of the config file's sha256 (its content, not its commit, so the
same content from two commits shares one render). `start.sh --from-release` picks the dir with conf_dir()
(the per-config render for the installed config.json when there is one, else the release's own), and the
dispatcher's ConfigStale check hands over instead of draining when matching() names a dir it does not run
on yet (dispatch.py), so a config change restarts the same release on the new settings while the tasks
keep running in their units.

  cfgrender.py conf-dir HOME RELEASE_DIR [CONFIG]    print the settings dir a start would use
"""
import hashlib, json, os, sys

RENDERED = "rendered"
RENDER_FILE = "RENDER.json"


def digest(path):
    """sha256 hex of a file's content, or None when it cannot be read."""
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return None


def render_dir(home, sha12, dg):
    return os.path.join(home, RENDERED, f"{sha12}-{dg[:12]}")


def _sha12(release_dir):
    return os.path.basename(os.path.normpath(release_dir))


def _own(release_dir):
    return os.path.join(release_dir, "rendered", "worker")


def _built_with(release_dir):
    try:
        with open(os.path.join(release_dir, "RELEASE.json"), encoding="utf-8") as fh:
            rel = json.load(fh)
    except (OSError, ValueError):
        return None
    return rel.get("config_sha256") if isinstance(rel, dict) else None


def matching(home, release_dir, config=None):
    """The settings dir rendered for exactly this config (default <home>/config.json) and this release: the
    per-config render when there is one, else the release's own when it was built with this config; None
    when neither exists (a re-render is needed)."""
    dg = digest(config or os.path.join(home, "config.json"))
    if not dg or not release_dir:
        return None
    d = os.path.join(render_dir(home, _sha12(release_dir), dg), "worker")
    if os.path.isfile(os.path.join(d, "settings.json")):
        return d
    own = _own(release_dir)
    if _built_with(release_dir) == dg and os.path.isfile(os.path.join(own, "settings.json")):
        return own
    return None


def conf_dir(home, release_dir, config=None):
    """The settings dir a start of this release uses: matching() when there is one, else the release's own
    rendered/worker (whose ConfigStale check then reports the mismatch, as before B9.12)."""
    return matching(home, release_dir, config) or _own(release_dir)


def main(argv):
    if len(argv) in (3, 4) and argv[0] == "conf-dir":
        print(conf_dir(os.path.normpath(argv[1]), os.path.normpath(argv[2]), argv[3] if len(argv) > 3 else None))
        return 0
    print(__doc__.strip().splitlines()[-1].strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
