#!/usr/bin/env bash
# Start the development worker's dispatcher (worker/dispatch.py) BY HAND, as the agent's own
# user (dev), on the host: outside both the Signal agent's sandbox and the worker's.
#
# It renders settings.json.template into ~/.config/signal-worker-session/ (files 0444,
# directory 0555, the way session/launch.sh renders the agent's), keeps the user-scope sandbox
# keys in the worker's own Claude config dir (~/.claude-signal-worker), creates the writable
# cache dir (~/.signal-worker-cache), then runs the dispatcher in the foreground. Ctrl-C stops
# it; a task in progress is stopped too and reported as interrupted.
#
#   start.sh                  render, then run the dispatcher in the foreground
#   start.sh --once           render, then one pass over the queue, then exit
#                             (B9.3: both refuse outside signal-worker.service, exit 78, unless
#                              SW_ALLOW_FOREGROUND=1: tests and debugging only)
#   start.sh --systemd        render, then run it as a transient user unit, signal-worker
#                             (stop: systemctl --user stop signal-worker;
#                              logs: journalctl --user -u signal-worker). Pre-B9 installs only: once the
#                              persistent signal-worker.service exists it refuses and points at
#                              systemctl --user start signal-worker and worker-deploy (B9.12)
#   start.sh --render-only    render and stop
#   start.sh --dry-run        print the dispatcher command; writes nothing
#   start.sh --from-release   (release layout, B9.5) run THIS release, the one the script lives in
#                             (~/.signal-agent/releases/<sha12>/worker/start.sh), with the settings and the
#                             read-only code rendered when it was built: nothing is rendered or copied here.
#                             ~/.signal-agent/bin/dispatcher runs it, as the persistent signal-worker unit's
#                             ExecStart; combines with --once and --dry-run. Exit 78: not a usable release.
#
# Log in once in the worker's config dir: CLAUDE_CONFIG_DIR=~/.claude-signal-worker claude
#
# It also renders the worker's read-only dir (~/.signal-worker-ro, SW_RO_DIR): bin/wk-heavy and
# bin/respolicy.py (the machine-load policy; on the worker's PATH), and tasks/<id>/, where the
# dispatcher puts each running task's amendments and TIME-UP marker. The worker may read it, not
# write it.
#
# It also creates the agents' shared notes folder (config.json "notes_dir"), which the worker may write
# (for reports); a shared scratch tree and conventions file are readable only when SAS_SCRATCH and
# SAS_DEV_CLAUDE_MD name them. With worker.allow_push on, a fine-grained GitHub token in
# ~/.claude-signal-worker/gh-token (0600; see README) is handed to the worker as GH_TOKEN. An SSH
# signing key in ~/.claude-signal-worker/signing_key (0600), if present, signs the worker's commits.
#
# Overrides (mainly for tests): SAS_WORK_DIR, SAS_SCRATCH, SAS_DEV_CLAUDE_MD, SAS_BOT_DIR, SW_GH_TOKEN_FILE,
# SW_SIGNING_KEY, SIGNAL_AGENT_HOME, SIGNAL_AGENT_DATA, SW_CONF_DIR,
# SW_STATE_DIR, SW_CLAUDE_DIR, SW_CACHE_DIR, SW_RO_DIR, SW_CLAUDE, SAS_PYTHON, SIGNAL_AGENT_CLAUDE_DIR,
# SAS_CONF_DIR, SAS_STATE_DIR (the Signal agent's own dirs, which the worker is denied), SAS_SRV_CONFIG.
#
# The worker block comes from the installed config.json ($SIGNAL_AGENT_HOME/config.json), never from
# the shared source (SAS_SRV_CONFIG, session/srvconfig.sh), which the worker's sandbox
# denies. start.sh warns, loudly, when the source differs from the installed copy or has uncommitted
# changes, and never applies it: that is install.sh --apply-config, run by hand.
set -euo pipefail
umask 002

WORKER_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
REPO_DIR=$(dirname "$WORKER_DIR")
TEMPLATE="$WORKER_DIR/settings.json.template"
AGENT_HOME=${SIGNAL_AGENT_HOME:-$HOME/.signal-agent}
AGENT_HOME=${AGENT_HOME%/}
AGENT_DATA=${SIGNAL_AGENT_DATA:-$AGENT_HOME-data}
# The repos root and notes folder come from config.json (worker.repos_root, notes_dir) with neutral defaults
# (~/worker-repos, <data dir>/notes); the SAS_ variables override them (tests).
cfg_default() {  # cfg_default <expression over parsed worker settings w and notes dir n>
  PYTHONDONTWRITEBYTECODE=1 SIGNAL_AGENT_HOME="$AGENT_HOME" SIGNAL_AGENT_DATA="$AGENT_DATA" python3 -I -c '
import json, os, sys
sys.path.insert(0, sys.argv[1])
import workercfg
try:
    cfg = json.load(open(sys.argv[2], encoding="utf-8"))
except (OSError, ValueError):
    cfg = {}
w, _p = workercfg.parse(cfg)
print(eval(sys.argv[3], {"w": w, "n": workercfg.notes_dir(cfg)}))' "$REPO_DIR/scripts" "$AGENT_HOME/config.json" "$1"
}
WORK_DIR=${SAS_WORK_DIR:-$(cfg_default 'w["repos_root"]')}
CONF_DIR=${SW_CONF_DIR:-$HOME/.config/signal-worker-session}
STATE_DIR=${SW_STATE_DIR:-$HOME/.local/state/signal-worker}
CLAUDE_DIR=${SW_CLAUDE_DIR:-$HOME/.claude-signal-worker}
CACHE_DIR=${SW_CACHE_DIR:-$HOME/.signal-worker-cache}
RO_DIR=${SW_RO_DIR:-$HOME/.signal-worker-ro}
BOT_DIR=${SAS_BOT_DIR:-$(cfg_default 'n')}
SCRATCH=${SAS_SCRATCH:-$BOT_DIR}                   # the worker reads only the notes folder unless a site sets this
DEV_CLAUDE_MD=${SAS_DEV_CLAUDE_MD:-$AGENT_HOME/shared-CLAUDE.md}
BUILD_DIR=${SW_BUILD_DIR:-$HOME/.signal-worker-builds}
TOKEN_FILE=${SW_GH_TOKEN_FILE:-$CLAUDE_DIR/gh-token}
AGENT_CLAUDE_DIR=${SIGNAL_AGENT_CLAUDE_DIR:-$HOME/.claude-signal-agent}
AGENT_CONF_DIR=${SAS_CONF_DIR:-$HOME/.config/signal-agent-session}
AGENT_STATE_DIR=${SAS_STATE_DIR:-$HOME/.local/state/signal-agent-session}
if [ -n "${SAS_PYTHON:-}" ]; then PYTHON=$SAS_PYTHON
elif [ -x /usr/bin/python3 ]; then PYTHON=/usr/bin/python3
else PYTHON=$(command -v python3)
fi
CLAUDE=${SW_CLAUDE:-claude}
export SAS_WORK_DIR="$WORK_DIR" SIGNAL_AGENT_HOME="$AGENT_HOME" SIGNAL_AGENT_DATA="$AGENT_DATA" SW_CONF_DIR="$CONF_DIR" \
  SW_STATE_DIR="$STATE_DIR" SW_CLAUDE_DIR="$CLAUDE_DIR" SW_CLAUDE="$CLAUDE" SW_GH_TOKEN_FILE="$TOKEN_FILE" \
  SAS_SCRATCH="$SCRATCH" SAS_DEV_CLAUDE_MD="$DEV_CLAUDE_MD" SAS_BOT_DIR="$BOT_DIR" \
  SW_CACHE_DIR="$CACHE_DIR" SW_RO_DIR="$RO_DIR" SW_BUILD_DIR="$BUILD_DIR" PYTHONDONTWRITEBYTECODE=1

MODE=run
DISPATCH_ARGS=()
FROM_RELEASE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --render-only) MODE=render ;;
    --dry-run) MODE=dry ;;
    --once) DISPATCH_ARGS=(--once) ;;
    --systemd) MODE=systemd ;;
    --from-release) FROM_RELEASE=1 ;;
    --render-release)   # internal (tools/release.py): --render-release DEST RELEASE_DIR RO_CODE_DIR
      [ $# -ge 4 ] || { echo "--render-release DEST RELEASE_DIR RO_CODE_DIR" >&2; exit 2; }
      MODE=render-release REL_DEST=$2 REL_AS=$3 REL_RO_CODE=$4; shift 3 ;;
    --render-config)    # internal (B9.12, tools/release.py render_config): DEST CONF_AS RELEASE_DIR RO_CODE_DIR;
                        # the config file is SW_RENDER_CONFIG (default the installed config.json)
      [ $# -ge 5 ] || { echo "--render-config DEST CONF_AS RELEASE_DIR RO_CODE_DIR" >&2; exit 2; }
      MODE=render-config REL_DEST=$2 REL_CONF_AS=$3 REL_AS=$4 REL_RO_CODE=$5; shift 4 ;;
    -h|--help) sed -n '2,47p' "$0"; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
  shift
done

# B9.12: on a B9 install (the persistent unit file exists: the same test as the supervisor's Paths.b9()) the
# transient unit is retired. Refuse before anything is rendered or copied, and point at what replaces it.
if [ "$MODE" = systemd ] && [ "$FROM_RELEASE" = 0 ] &&
   [ -f "${SAS_SYSTEMD_USER_DIR:-$HOME/.config/systemd/user}/signal-worker.service" ]; then
  echo "start.sh --systemd is retired on this install: a persistent signal-worker.service exists (release layout, B9)." >&2
  echo "  start or restart the dispatcher: systemctl --user start signal-worker" >&2
  echo "  deploy a new harness release:    worker-deploy <ref> (dry run), then --execute (docs/OPERATING.md \"Deploying with worker-deploy\")" >&2
  exit 2
fi

# The release layout (B9.5): this script's own tree is the release; its settings were rendered into
# <release>/rendered/worker and its bins and git hooks installed into <ro dir>/releases/<sha12> at build time.
RELEASE_DIR="" RELEASE_SHA="" RO_CODE=$RO_DIR
if [ "$FROM_RELEASE" = 1 ]; then
  case "$MODE" in
    render) echo "--render-only: a release is rendered when it is built (install.sh --release)" >&2; exit 2 ;;
    systemd) echo "--systemd: a release runs as the persistent signal-worker unit (install.sh --release --units)" >&2
             exit 2 ;;
  esac
  [ -f "$REPO_DIR/RELEASE.json" ] || { echo "$REPO_DIR is not a release (no RELEASE.json)" >&2; exit 78; }
  RELEASE_SHA=$("$PYTHON" -I -c 'import json,re,sys; s=json.load(open(sys.argv[1])).get("sha12","")
print(s if re.fullmatch(r"[0-9a-f]{12}", s) else "")' "$REPO_DIR/RELEASE.json" 2>/dev/null || true)
  [ -n "$RELEASE_SHA" ] && [ "$(basename "$REPO_DIR")" = "$RELEASE_SHA" ] ||
    { echo "$REPO_DIR/RELEASE.json does not name this release" >&2; exit 78; }
  RELEASE_DIR=$REPO_DIR
  # B9.12: the settings rendered for the installed config.json (worker-deploy --config writes
  # <agent home>/rendered/<sha12>-<cfg12>/worker), else the ones rendered at build (worker/cfgrender.py)
  CONF_DIR=$("$PYTHON" -I -B "$WORKER_DIR/cfgrender.py" conf-dir "$AGENT_HOME" "$RELEASE_DIR" 2>/dev/null ||
             echo "$RELEASE_DIR/rendered/worker")
  RO_CODE=$RO_DIR/releases/$RELEASE_SHA
  [ -f "$CONF_DIR/settings.json" ] || { echo "release $RELEASE_SHA: no $CONF_DIR/settings.json" >&2; exit 78; }
  export SW_CONF_DIR="$CONF_DIR" SW_RELEASE="$RELEASE_SHA" SW_RELEASE_DIR="$RELEASE_DIR"
  if [ -z "${SW_ALLOWED_SIGNERS:-}" ] && [ -f "$RO_CODE/allowed_signers" ]; then
    export SW_ALLOWED_SIGNERS="$RO_CODE/allowed_signers"
  fi
  # B9.11: the release's own pinned remote-check (tools/release.py), unless one is set (shadow's stub)
  if [ -z "${SW_REMOTE_CHECK:-}" ] && [ -f "$RELEASE_DIR/tools/remote-check/src/cli.ts" ]; then
    export SW_REMOTE_CHECK="$RELEASE_DIR/tools/remote-check/src/cli.ts"
  fi
fi

CMD=("$PYTHON" -B "$WORKER_DIR/dispatch.py" "${DISPATCH_ARGS[@]}")

# The shared config source: warn when it is not what is installed (never applied from here).
# shellcheck source=../session/srvconfig.sh
. "$REPO_DIR/session/srvconfig.sh"
srv_drift_warn
if srv_enabled; then SRV_CONFIG_ROOT=$(dirname "$SRV_CONFIG"); else SRV_CONFIG_ROOT=/nonexistent-shared-config; fi

render() {  # render <dest dir> <create|nocreate>   (worker/render.py; the release build uses it too)
  "$PYTHON" -I -B "$WORKER_DIR/render.py" "$TEMPLATE" "$1" "$2" "$REPO_DIR" "$WORK_DIR" "$AGENT_HOME" "$AGENT_DATA" \
    "$CONF_DIR" "$STATE_DIR" "$CLAUDE_DIR" "$CACHE_DIR" "$AGENT_CLAUDE_DIR" "$AGENT_CONF_DIR" "$AGENT_STATE_DIR" \
    "$PYTHON" "$SCRATCH" "$DEV_CLAUDE_MD" "$BOT_DIR" "$RO_DIR" "$SRV_CONFIG_ROOT"
}

if [ "$MODE" = render-release ]; then
  # A release's settings (tools/release.py, at build time): the hooks named under the release's final dir,
  # the bins and git hooks under its own read-only code dir. Nothing else is created or changed.
  [ -f "$AGENT_HOME/config.json" ] || { echo "no $AGENT_HOME/config.json" >&2; exit 1; }
  mkdir -p "$REL_DEST"
  "$PYTHON" -I -B "$WORKER_DIR/render.py" "$TEMPLATE" "$REL_DEST" create "$REL_AS" "$WORK_DIR" "$AGENT_HOME" \
    "$AGENT_DATA" "$REL_AS/rendered/worker" "$STATE_DIR" "$CLAUDE_DIR" "$CACHE_DIR" "$AGENT_CLAUDE_DIR" \
    "$AGENT_CONF_DIR" "$AGENT_STATE_DIR" "$PYTHON" "$SCRATCH" "$DEV_CLAUDE_MD" "$BOT_DIR" "$RO_DIR" \
    "$SRV_CONFIG_ROOT" "$REL_RO_CODE"
  exit $?
fi

if [ "$MODE" = render-config ]; then
  # B9.12: this release's settings against another config file (worker-deploy --config, before it installs that
  # file): the hooks under the release's dir, the conf dir named as CONF_AS (where the render is moved to).
  cfg=${SW_RENDER_CONFIG:-$AGENT_HOME/config.json}
  [ -f "$cfg" ] || { echo "no config file $cfg" >&2; exit 1; }
  mkdir -p "$REL_DEST"
  SW_RENDER_CONFIG="$cfg" "$PYTHON" -I -B "$WORKER_DIR/render.py" "$TEMPLATE" "$REL_DEST" create "$REL_AS" "$WORK_DIR" \
    "$AGENT_HOME" "$AGENT_DATA" "$REL_CONF_AS" "$STATE_DIR" "$CLAUDE_DIR" "$CACHE_DIR" "$AGENT_CLAUDE_DIR" \
    "$AGENT_CONF_DIR" "$AGENT_STATE_DIR" "$PYTHON" "$SCRATCH" "$DEV_CLAUDE_MD" "$BOT_DIR" "$RO_DIR" \
    "$SRV_CONFIG_ROOT" "$REL_RO_CODE"
  exit $?
fi

if [ "$MODE" = dry ]; then
  [ -n "$RELEASE_DIR" ] && echo "release $RELEASE_SHA: settings $CONF_DIR/settings.json" >&2
  if [ -z "$RELEASE_DIR" ]; then
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    render "$tmp" nocreate                       # validates config and template; nothing is kept
  fi
  printf '%q' "${CMD[0]}"
  printf ' %q' "${CMD[@]:1}"
  echo
  exit 0
fi

[ -f "$AGENT_HOME/config.json" ] || { echo "no $AGENT_HOME/config.json" >&2; exit 1; }
for d in "$CLAUDE_DIR" "$STATE_DIR" "$CACHE_DIR" "$BUILD_DIR"; do
  [ -L "$d" ] && { echo "$d is a symlink; it must be a real directory" >&2; exit 1; }
  mkdir -p "$d" && chmod 0700 "$d"
done
chmod 0750 "$STATE_DIR"     # logs, ledger and grants: readable by the read user (session/readacl.sh)
# Every tool's cache, shared by all tasks, so a new worktree's install is mostly offline linking.
mkdir -p "$CACHE_DIR"/{cargo,npm,yarn,yarn-global,corepack,corepack-shims,pip,xdg,xdg-data,xdg-state,gh,wk-heavy,gradle,bun,node-gyp,rustup}
# corepack's shims (yarn, pnpm) go in the cache, on the worker's PATH: node's own bin dir is
# read-only in the sandbox. Writes only the shims; Yarn itself is downloaded on first use.
if command -v corepack >/dev/null; then
  corepack enable --install-directory "$CACHE_DIR/corepack-shims" >/dev/null 2>&1 ||
    echo "WARNING: corepack enable failed; Yarn Berry repos will not install in the worker" >&2
else
  echo "WARNING: no corepack on PATH; Yarn Berry repos (packageManager yarn@4) will not install in the worker" >&2
fi
# The worker's read-only dir: wk-heavy, wk-build and their modules (copied fresh on every start),
# and tasks/ for the dispatcher. dev owns it; the worker's sandbox may only read it.
[ -L "$RO_DIR" ] && { echo "$RO_DIR is a symlink; it must be a real directory" >&2; exit 1; }
mkdir -p "$RO_DIR/tasks"
chmod 0755 "$RO_DIR" "$RO_DIR/tasks"
# shellcheck source=rocode.sh
. "$WORKER_DIR/rocode.sh"
if [ -n "$RELEASE_DIR" ]; then
  # A release's bins and git hooks were installed once, at build time, into <ro dir>/releases/<sha12>
  # (tools/release.py); the rendered settings name them there, so nothing is copied here.
  for d in "$RO_CODE/bin" "$RO_CODE/git-hooks"; do
    [ -d "$d" ] || { echo "release $RELEASE_SHA: no $d (rebuild it: install.sh --release)" >&2; exit 78; }
  done
else
  install_ro_code "$WORKER_DIR" "$RO_DIR"
fi
# shellcheck source=../session/botdir.sh
. "$REPO_DIR/session/botdir.sh"
make_bot_dir "$BOT_DIR"
# The owner's read-only access to the agent's files and the worker's state, re-applied on every start.
# shellcheck source=../session/readacl.sh
. "$REPO_DIR/session/readacl.sh"
apply_read_acls quiet

# The worker's own Claude config dir: some sandbox keys count only in the user scope.
"$PYTHON" -I - "$CLAUDE_DIR/settings.json" <<'PY'
import json, os, sys
p = sys.argv[1]
cur = {}
if os.path.exists(p):
    with open(p, encoding="utf-8") as fh:
        try:
            cur = json.load(fh)
        except ValueError as e:
            sys.exit(f"{p} is not valid JSON ({e}); fix it, then start again")
if not isinstance(cur, dict):
    sys.exit(f"{p} is not a JSON object; fix it, then start again")
changed = False
for keys, val in {("sandbox", "network", "strictAllowlist"): True, ("sandbox", "filesystem", "disabled"): False}.items():
    d = cur
    for k in keys[:-1]:
        d = d.setdefault(k, {}) if isinstance(d, dict) else None
        if not isinstance(d, dict):
            sys.exit(f"{p}: {'.'.join(keys)} cannot be set (not an object); fix it, then start again")
    if d.get(keys[-1]) is not val:
        d[keys[-1]], changed = val, True
if changed:
    tmp = p + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        json.dump(cur, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, p)
    print(f"updated {p} (sandbox.network.strictAllowlist, sandbox.filesystem.disabled)")
PY

if [ -z "$RELEASE_DIR" ]; then
  mkdir -p "$CONF_DIR"
  chmod 0755 "$CONF_DIR"
  render "$CONF_DIR" create
  chmod 0555 "$CONF_DIR"
  echo "rendered $CONF_DIR/settings.json (read-only)"
else
  echo "release $RELEASE_SHA: settings $CONF_DIR/settings.json (rendered at build)"
fi
[ "$MODE" = render ] && exit 0

for bin in bwrap socat git "$CLAUDE"; do
  command -v "$bin" >/dev/null || { echo "missing: $bin" >&2; exit 1; }
done
if [ ! -e "$CLAUDE_DIR/.credentials.json" ] && [ -z "${ANTHROPIC_API_KEY:-}" ]; then
  echo "WARNING: no login found in $CLAUDE_DIR. Log in once: CLAUDE_CONFIG_DIR=$CLAUDE_DIR claude (/login, /exit)" >&2
fi

if [ "$MODE" = systemd ]; then
  # (A persistent signal-worker.service owns the name: refused above, before rendering, with the pointer.)
  exec systemd-run --user --unit signal-worker --collect --same-dir \
    --setenv=SAS_WORK_DIR="$WORK_DIR" --setenv=SIGNAL_AGENT_HOME="$AGENT_HOME" --setenv=SIGNAL_AGENT_DATA="$AGENT_DATA" \
    --setenv=SW_CONF_DIR="$CONF_DIR" --setenv=SW_STATE_DIR="$STATE_DIR" --setenv=SW_CLAUDE_DIR="$CLAUDE_DIR" \
    --setenv=SW_GH_TOKEN_FILE="$TOKEN_FILE" --setenv=SAS_SCRATCH="$SCRATCH" --setenv=SAS_DEV_CLAUDE_MD="$DEV_CLAUDE_MD" \
    --setenv=SAS_BOT_DIR="$BOT_DIR" --setenv=SW_CACHE_DIR="$CACHE_DIR" --setenv=SW_RO_DIR="$RO_DIR" --setenv=SW_BUILD_DIR="$BUILD_DIR" \
    --setenv=SW_CLAUDE="$(command -v "$CLAUDE")" --setenv=PATH="$PATH" --setenv=PYTHONDONTWRITEBYTECODE=1 \
    -p UMask=0002 -p KillMode=mixed -p TimeoutStopSec=45min "${CMD[@]}"
fi
exec "${CMD[@]}"
