#!/usr/bin/env bash
# Install the Signal group agent on macOS or Linux.
#
#   ./install.sh                 copy the scripts to ~/.signal-agent and create config.json
#   ./install.sh --check         validate config.json and report what is missing
#   ./install.sh --service       install and start the background service (launchd or systemd)
#   ./install.sh --uninstall-service
#   ./install.sh --start-command  (re)install ~/bin/signal-agent-start (session/launch.sh); the plain install does it only
#                                 with session_hardening or a worker level in config.json
#   ./install.sh --migrate-data   move the agent's files (audit log, tracker, inbox) from the home into <home>-data, the
#                                 data dir the launcher's session uses; the plain install leaves them in the home
#   ./install.sh --read-access    only (re)apply the read user's read-only ACLs (config.json "read_user"; off by default)
#   ./install.sh --supervisor    install and start the worker supervisor's timer (worker/supervisor.py,
#                                 once a minute; the agent's dispatcher start/restart requests)
#   ./install.sh --uninstall-supervisor
#   ./install.sh --apply-config [--yes]
#                                 review and install the shared config source (only with SAS_SRV_CONFIG set)
#   ./install.sh --release <ref> [--no-switch] [--link-scripts] [--units]
#                                 release layout (blue/green B9.5, tools/release.py): build the immutable
#                                 ~/.signal-agent/releases/<sha12> from `git archive <ref>` of this checkout
#                                 (settings rendered per release, its bins and git hooks in
#                                 ~/.signal-worker-ro/releases/<sha12>), flip `current` to it (`previous` keeps
#                                 the old one) and write ~/.signal-agent/bin/dispatcher. Additive: the flat
#                                 install above keeps working. --link-scripts also makes the home's scripts
#                                 symlinks via current/ (flat copies kept in pre-releases/); --units also writes
#                                 the persistent signal-worker.service (daemon-reload only; never started here)
#   ./install.sh --switch <sha12|previous>
#                                 flip `current` to another built release (no restart: that is worker-deploy's)
#
# Optional shared config source: with SAS_SRV_CONFIG=<dir> (off by default; session/srvconfig.sh) the first
# install seeds a git repo there from the installed copy and never overwrites it.
# The agent reads only the installed copy, ~/.signal-agent/config.json, which --apply-config replaces.
#
# Set SIGNAL_AGENT_HOME to install a second agent somewhere other than ~/.signal-agent
# (give it a different "service_name" in its config.json).
set -euo pipefail

REPO="$(cd "$(dirname "$0")" && pwd -P)"   # physical: never a path through a release symlink
AGENT_HOME="${SIGNAL_AGENT_HOME:-$HOME/.signal-agent}"
AGENT_HOME="${AGENT_HOME%/}"
OS="$(uname -s)"

say() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
# shellcheck source=session/srvconfig.sh
. "$REPO/session/srvconfig.sh"

need_python() {
  command -v python3 >/dev/null || die "python3 is required"
  python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
    || die "python3 3.11 or newer is required (found $(python3 --version 2>&1))"
}

cfg_get() { python3 -c "import json,sys;print(json.load(open(sys.argv[1])).get(sys.argv[2]) or '')" "$AGENT_HOME/config.json" "$1"; }

hardened_on() {  # true when config.json has session_hardening true or a worker level above off
  PYTHONDONTWRITEBYTECODE=1 python3 -I -c '
import json, sys
sys.path.insert(0, sys.argv[1] + "/scripts")
import workercfg
try:
    sys.exit(0 if workercfg.hardened(json.load(open(sys.argv[2], encoding="utf-8"))) else 1)
except (OSError, ValueError):
    sys.exit(1)' "$REPO" "$AGENT_HOME/config.json" 2>/dev/null
}

# The agent's data dir (scripts/agentcfg.py): the home itself by default; the sibling <home>-data only with the
# session hardening or a worker level above off. SIGNAL_AGENT_DATA overrides.
if [ -n "${SIGNAL_AGENT_DATA:-}" ]; then AGENT_DATA="$SIGNAL_AGENT_DATA"
elif hardened_on; then AGENT_DATA="$AGENT_HOME-data"
else AGENT_DATA="$AGENT_HOME"; fi

# 700/600 (the owner only) unless a read user is configured, who needs the group/ACL bits (session/readacl.sh).
home_mode() {  # home_mode dir|file
  # shellcheck source=session/readacl.sh
  . "$REPO/session/readacl.sh"
  local u; u=$(readacl_user)
  case "$u" in ""|none) [ "$1" = dir ] && echo 700 || echo 600 ;; *) [ "$1" = dir ] && echo 750 || echo 640 ;; esac
}

install_files() {
  need_python
  mkdir -p "$AGENT_HOME"
  chmod "$(home_mode dir)" "$AGENT_HOME"   # 700, or 750 when a read user is configured (session/readacl.sh)
  # Only the scripts themselves: never __pycache__ or anything else a test run left behind.
  local f
  for f in "$REPO"/scripts/*.py "$REPO"/scripts/*.sh; do
    if [ -f "$f" ] && [ ! -L "$f" ]; then
      # A link from the release layout (--link-scripts) is replaced, never written through.
      [ -L "$AGENT_HOME/$(basename "$f")" ] && rm -f "$AGENT_HOME/$(basename "$f")"
      cp "$f" "$AGENT_HOME"/
      chmod +x "$AGENT_HOME/$(basename "$f")"
    fi
  done
  # The boundary probe, runnable from inside the session (the repo is outside its working dirs).
  [ -L "$AGENT_HOME/probe.sh" ] && rm -f "$AGENT_HOME/probe.sh"
  sed "s|__INSTALLED_SESSION_DIR__|$REPO/session|" "$REPO/session/probe.sh" >"$AGENT_HOME/probe.sh"
  chmod +x "$AGENT_HOME/probe.sh"
  [ "$AGENT_DATA" = "$AGENT_HOME" ] || migrate_data   # only with the hardening on: the plain install keeps its files in the home
  local seeded=0
  srv_enabled && [ -e "$SRV_CONFIG/config.json" ] && seeded=1
  if [ ! -f "$AGENT_HOME/config.json" ]; then
    if [ "$seeded" = 1 ]; then
      # A new agent home on a machine that already has the shared source: install it as is.
      cp "$SRV_CONFIG/config.json" "$AGENT_HOME/config.json.tmp"
      chmod "$(home_mode file)" "$AGENT_HOME/config.json.tmp"
      mv -f "$AGENT_HOME/config.json.tmp" "$AGENT_HOME/config.json"
      srv_record_applied
      say "Installed $AGENT_HOME/config.json from the shared source $SRV_CONFIG (commit $(srv_head | cut -c1-12))"
    else
      cp "$REPO/config.example.json" "$AGENT_HOME/config.json"
      chmod "$(home_mode file)" "$AGENT_HOME/config.json"   # ids and limits only; phone numbers: keep it private
      if srv_enabled && [ -d "$(dirname "$(dirname "$SRV_CONFIG")")" ]; then
        say "Created $AGENT_HOME/config.json from the example; it becomes the shared source below. Fill it in THERE (see README), commit, then ./install.sh --apply-config"
      else
        say "Created $AGENT_HOME/config.json from the example. Fill it in (see README), then run ./install.sh --check"
      fi
    fi
  else
    say "Kept your existing $AGENT_HOME/config.json"
  fi
  # Record signal-cli's absolute path so the service finds it regardless of PATH. Once the shared
  # source exists the installed copy is never edited here: set it in the source and apply it.
  if [ -z "$(cfg_get signal_cli)" ] && command -v signal-cli >/dev/null; then
    if [ "$seeded" = 1 ]; then
      say "NOTE: config.json has no signal_cli; set it to $(command -v signal-cli) in $SRV_CONFIG/config.json, commit, then ./install.sh --apply-config"
    else
      python3 - "$AGENT_HOME/config.json" "$(command -v signal-cli)" <<'PY'
import json, sys
p, cli = sys.argv[1], sys.argv[2]
c = json.load(open(p)); c["signal_cli"] = cli
json.dump(c, open(p, "w"), indent=2); open(p, "a").write("\n")
PY
      say "Recorded signal-cli at $(command -v signal-cli)"
    fi
  fi
  srv_seed
  say "Scripts installed in $AGENT_HOME"
  # The session launcher (~/bin/signal-agent-start) is installed by the plain install only when the session hardening
  # or the worker is on in config.json; otherwise ./install.sh --start-command does it on request.
  if hardened_on; then install_start_command; fi
  read_access
}

# The owner's read-only access (session/readacl.sh): ACLs on the agent home, the data dir and the
# worker's state; secrets explicitly denied. "read_user" in config.json or SIGNAL_AGENT_READ_USER
# names the user (default none; "" or "none" turns it off).
read_access() {
  # shellcheck source=session/readacl.sh
  . "$REPO/session/readacl.sh"
  apply_read_acls
}

# ~/bin/signal-agent-start: one command that starts the agent's session (session/launch.sh in this
# checkout, with any arguments passed on). A file there that this script did not write (no
# marker line) is moved aside as signal-agent-start.pre-repo.<epoch>, never overwritten.
START_MARKER="# signal-group-agent: start wrapper installed by install.sh"
install_start_command() {
  local bin="${SIGNAL_AGENT_BIN_DIR:-$HOME/bin}" dest
  dest="$bin/signal-agent-start"
  mkdir -p "$bin"
  if [ -e "$dest" ] || [ -L "$dest" ]; then
    if [ -L "$dest" ] || ! grep -qxF "$START_MARKER" "$dest" 2>/dev/null; then
      local aside
      aside="$dest.pre-repo.$(date +%s)"
      mv "$dest" "$aside"
      say "Moved your existing $dest aside to $aside (it was not written by install.sh)"
    fi
  fi
  local launch="$REPO/session/launch.sh" q
  # B9.9: after the bootstrap the session starts from the current release (worker-deploy writes the same wrapper).
  if [ -f "${SAS_SYSTEMD_USER_DIR:-$HOME/.config/systemd/user}/signal-worker.service" ] &&
     [ -f "$AGENT_HOME/current/session/launch.sh" ]; then
    launch="$AGENT_HOME/current/session/launch.sh"
  fi
  q=$(printf '%q' "$launch")
  printf '%s\n' '#!/usr/bin/env bash' "$START_MARKER" \
    '# Starts the Signal agent session: --dry-run, --render-only, --approve-prompt, --no-prompt, -- ARGS' \
    "exec bash $q \"\$@\"" >"$dest.tmp"
  chmod 0755 "$dest.tmp"
  mv -f "$dest.tmp" "$dest"
  say "Installed $dest (runs $launch)"
}

# Everything the agent writes lives in $AGENT_DATA (default <home>-data), a sibling of the
# home and the only agent-owned folder its sandbox may write (see session/README.md). It cannot
# be inside the home: the session's Edit deny on the home, which keeps the scripts read-only,
# would override the write grant. This moves what an older install kept in <home>/data/ and in
# the home root into it, then removes the emptied <home>/data/. Idempotent; symlinks are moved,
# never followed; nothing is deleted: when both copies exist, the newer one ends up in the data
# dir and the other is kept beside it as <name>.pre-data.<epoch>.
DATA_FILES="reports.jsonl REPORTS.md outbound.log .recent-sends.json join-seen.json join-members.json inbox approval-requests"
migrate_data() {
  # shellcheck disable=SC2086
  python3 -I - "$AGENT_HOME" "$AGENT_DATA" $DATA_FILES <<'PY'
import os, sys, time
home, data, names = sys.argv[1], sys.argv[2], sys.argv[3:]
if os.path.islink(data):
    sys.exit(f"error: {data} is a symlink; the data dir must be a real directory")
os.makedirs(data, exist_ok=True)
os.chmod(data, 0o750)
stamp = str(int(time.time()))
label = os.path.basename(data) + "/"
def realdir(p):
    return os.path.isdir(p) and not os.path.islink(p)
def place(src, dst):
    rel = os.path.relpath(src, home)
    if not os.path.lexists(dst):
        os.rename(src, dst)
        print(f"moved {rel} into {label}")
    elif realdir(src) and realdir(dst):
        for n in sorted(os.listdir(src)):
            place(os.path.join(src, n), os.path.join(dst, n))
        try:
            os.rmdir(src)
        except OSError:
            print(f"left {rel}: could not empty it")
    else:
        aside = dst + ".pre-data." + stamp
        if os.lstat(src).st_mtime > os.lstat(dst).st_mtime:
            os.rename(dst, aside)
            os.rename(src, dst)
            print(f"moved {rel} into {label} (it was newer; the older copy is now {os.path.basename(aside)})")
        else:
            os.rename(src, aside)
            print(f"kept the newer {label} copy of {rel}; the older one is now {label}{os.path.relpath(aside, data)}")
old = os.path.join(home, "data")                 # the previous layout: data inside the home
if realdir(old):
    place(old, data)                             # merges it into the sibling and removes it
elif os.path.lexists(old):
    print(f"left {old}: not a plain directory (move what you need into {data} by hand)")
for n in names:                                  # the layout before that: files in the home root
    src = os.path.join(home, n)
    if os.path.lexists(src):
        place(src, os.path.join(data, n))
req = os.path.join(data, "approval-requests")
if realdir(req):
    os.chmod(req, 0o750)
PY
}

check_config() {  # check_config [file]: the installed config.json by default
  local cfg=${1:-$AGENT_HOME/config.json}
  need_python
  [ -f "$cfg" ] || die "no $cfg yet: run ./install.sh first"
  PYTHONDONTWRITEBYTECODE=1 python3 - "$cfg" "$REPO" <<'PY'
import json, os, re, shutil, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        c = json.load(fh)
except ValueError as e:
    sys.exit(f"{sys.argv[1]} is not valid JSON: {e}")
if not isinstance(c, dict):
    sys.exit(f"{sys.argv[1]} is not a JSON object")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
bad = []
acct = c.get("account", "")
if not re.fullmatch(r"\+[1-9]\d{6,14}", acct) or acct == "+15555550100":
    bad.append("account: the agent's dedicated number in international format, e.g. +14155550123")
au = c.get("agent_uuid", "")
if not UUID.match(au) or set(au.replace("-", "")) == {"0"}:
    bad.append("agent_uuid: the agent's Signal UUID (link-device.sh prints it)")
groups = c.get("groups") or {}
if not groups or any("BASE64-GROUP-ID" in g or not g.endswith("=") for g in groups.values()):
    bad.append("groups: {\"name\": \"groupId\"} for every group the agent may post in (list-groups.py prints them)")
admins = c.get("admins") or {}
if not admins or any(not UUID.match(u) or set(u.replace("-", "")) == {"1"} for u in admins):
    bad.append("admins: {\"<owner's Signal UUID>\": \"owner\"} (have the owner post once, then read sourceUuid in out-of-scope.jsonl; README step 6)")
direct = c.get("direct") or {}
if not isinstance(direct, dict) or any(not isinstance(u, str) or not UUID.match(u) or set(u.replace("-", "")) == {"1"}
                                       for u in direct.values()):
    bad.append("direct: {\"name\": \"<Signal UUID>\"} for each person the agent may talk to 1:1, or {} for none")
jw = c.get("join_watch_group", "")
if jw and jw not in groups:
    bad.append(f"join_watch_group: '{jw}' is not one of the names in groups (or set it to \"\")")
cli = c.get("signal_cli") or shutil.which("signal-cli") or ""
if not cli or not os.access(cli, os.X_OK):
    bad.append("signal_cli: signal-cli not found; install it (README) and set its absolute path here")
wd = c.get("working_days_licence")
if wd:
    # The full check is scripts/licence.py working_days_config(); a wrong block only keeps it off.
    if not isinstance(wd, dict) or not isinstance(wd.get("chats"), list) or not wd["chats"] \
            or any(ch not in groups for ch in wd["chats"]):
        bad.append("working_days_licence.chats: names from groups (the owner's own chats), or drop the block")
    elif not re.fullmatch(r"\s*\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}\s*", str(wd.get("hours", "08:00-18:00"))):
        bad.append("working_days_licence.hours: \"HH:MM-HH:MM\" (machine time)")
    elif not all(str(d).lower()[:3] in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
                 for d in wd.get("days") or ["mon"]):
        bad.append("working_days_licence.days: a list of mon..sun")
sys.path.insert(0, os.path.join(sys.argv[2], "scripts"))
import workercfg
w, wbad = workercfg.parse(c)
bad += wbad + workercfg.check_paths(w)
if workercfg.hardened(c) and not any(str(u).lower() in {str(a).lower() for a in admins} for u in (c.get("direct") or {}).values()):
    bad.append("direct: with the worker or session_hardening on, one entry whose UUID is in admins (the owner's 1:1 chat) is needed")
if w["enabled"] and sys.platform != "linux":
    bad.append("worker.level: the worker needs Linux with systemd user units and bubblewrap (README: Worker requirements)")
for k in ("SW_REQUIRE_SIGNED", "SW_SIGNOFF_CHECK"):
    if os.environ.get(k) == "0" and w["enabled"]:
        bad.append(f"{k}=0 is set in the environment: it is ignored outside test mode, remove it")
# deploy.site.json (the deploy tool's own untracked file, scripts/deploy.ts): needed only when the worker is on,
# and every key in it is optional. A file that does not parse, or names a key the tool does not read, is wrong.
SITE_KEYS = ("target", "agent_user", "read_user", "srv_config", "srv_group", "work_dir", "log_dir", "worker_keys", "repo_names")
site_path = os.environ.get("SGA_DEPLOY_SITE") or os.path.join(sys.argv[2], "deploy.site.json")
site, site_note = None, None
if os.path.exists(site_path):
    try:
        with open(site_path, encoding="utf-8") as fh:
            site = json.load(fh)
        if not isinstance(site, dict):
            raise ValueError("not a JSON object")
        unknown = sorted(k for k in site if k not in SITE_KEYS and not k.startswith("_"))
        if unknown:
            bad.append(f"{site_path}: unknown key(s) {', '.join(unknown)} (the deploy tool reads: {', '.join(SITE_KEYS)})")
    except ValueError as e:
        bad.append(f"{site_path} is not valid JSON: {e}")
        site = None
elif w["enabled"]:
    site_note = (f"{site_path} is absent: scripts/deploy.ts then uses its defaults (target main, the current user); "
                 "copy deploy.site.example.json there to set your own")
# What is not set and does not have to be: every key here has a default.
OPTIONAL = [("work_dir", "~/signal-agent-work"), ("notes_dir", "<data dir>/notes"), ("read_user", "none"),
            ("hide_paths", "none"), ("session_hardening", "false"), ("working_days_licence", "off")]
unset = [f"{k} (default: {d})" for k, d in OPTIONAL if not c.get(k)]
if bad:
    print("config.json is not ready (required):")
    for b in bad:
        print("  -", b)
else:
    print("config.json looks complete" + (f"; worker repos: {', '.join(sorted(w['repos']))}" if w["repos"] else ""))
if unset:
    print("Optional, not set (the default applies): " + "; ".join(unset))
if isinstance(site, dict):
    missing = [k for k in SITE_KEYS if k not in site]
    if missing:
        print(f"deploy.site.json: optional, not set: {', '.join(missing)}")
if site_note:
    print("Optional: " + site_note)
sys.exit(1 if bad else 0)
PY
}

# Apply the shared source to the installed copy, deliberately: refuse uncommitted changes, validate,
# show the diff, ask (unless --yes), install atomically, record the commit in config.applied.
apply_config() {
  local yes=0 a
  for a in "$@"; do
    case "$a" in
      --yes|-y) yes=1 ;;
      *) die "unknown option for --apply-config: $a" ;;
    esac
  done
  need_python
  # B9.12: on a B9 install a config change goes through worker-deploy --config (renders the running release for it,
  # then a handover). Installing it here would make the dispatcher stop with ConfigStale and drain.
  if [ -f "${SAS_SYSTEMD_USER_DIR:-$HOME/.config/systemd/user}/signal-worker.service" ]; then
    die "--apply-config is retired on this install (the persistent signal-worker.service exists, B9): use ./worker-deploy --config (dry run), then ./worker-deploy --config --execute"
  fi
  srv_enabled || die "the shared config source is turned off (SAS_SRV_CONFIG=$SRV_CONFIG)"
  local src="$SRV_CONFIG/config.json" inst="$AGENT_HOME/config.json" dirty head
  [ -f "$src" ] || die "no shared config source $src: run ./install.sh first"
  [ -d "$AGENT_HOME" ] || die "no $AGENT_HOME: run ./install.sh first"
  dirty=$(srv_dirty)
  if [ -n "$dirty" ]; then
    printf '%s\n' "$dirty" | sed 's/^/  /' >&2
    die "$SRV_CONFIG has uncommitted changes; commit them (git -C $SRV_CONFIG commit -s) and apply again"
  fi
  head=$(srv_head)
  [ -n "$head" ] || die "$SRV_CONFIG has no commits"
  # Sign-off everywhere (2026-11-29): every commit since the one last applied (or HEAD alone when that
  # is unknown) carries a Signed-off-by: line, or nothing is applied.
  local last range=HEAD gaps
  last=$(sed -n 's/^commit \([0-9a-f]\{40\}\)$/\1/p' "$AGENT_HOME/$SRV_APPLIED_NAME" 2>/dev/null | head -n 1)
  if [ -n "$last" ] && [ "$last" != "$head" ] && srv_git merge-base --is-ancestor "$last" HEAD 2>/dev/null; then
    range="$last..HEAD"
  fi
  gaps=$(srv_signoff_gaps "$range")
  if [ -n "$gaps" ]; then
    printf '%s\n' "$gaps" | sed 's/^/  /' >&2
    die "not applied: these commits in $SRV_CONFIG have no Signed-off-by: line; amend them with -s (git commit --amend --no-edit -s, or git rebase --signoff <base>) and apply again"
  fi
  say "Validating $src (commit ${head:0:12})"
  check_config "$src" || die "not applied: fix $src, commit, and apply again"
  if [ -f "$inst" ] && cmp -s "$src" "$inst"; then
    srv_record_applied "$head"
    say "The installed copy already matches the source; recorded commit ${head:0:12} in $AGENT_HOME/$SRV_APPLIED_NAME"
    return 0
  fi
  say "----- changes to apply (installed -> source) -----"
  if [ -f "$inst" ]; then
    diff -u --label "installed: $inst" --label "source: $src (${head:0:12})" "$inst" "$src" || true
  else
    diff -u --label "installed: (none)" --label "source: $src (${head:0:12})" /dev/null "$src" || true
  fi
  say "----- end of changes -----"
  if [ "$yes" != 1 ]; then
    printf 'Install this as %s? [y/N] ' "$inst"
    local ans=
    read -r ans || true
    case "$ans" in
      y|Y|yes|YES) ;;
      *) say "not applied; nothing changed"; exit 1 ;;
    esac
  fi
  cp "$src" "$inst.tmp"
  chmod "$(home_mode file)" "$inst.tmp"
  mv -f "$inst.tmp" "$inst"
  srv_record_applied "$head"
  say "Applied commit ${head:0:12} to $inst (recorded in $AGENT_HOME/$SRV_APPLIED_NAME)."
  say "The daemon's filters re-read it on change; the session and the worker read it at their next start (run worker/start.sh again)."
  say "If the owner, the direct chats or the group changed, re-approve the first prompt: signal-agent-start --approve-prompt"
}

render() {  # render <template> <dest> <label>
  sed -e "s#@AGENT_HOME@#$AGENT_HOME#g" -e "s#@LABEL@#$3#g" "$1" > "$2"
}

install_service() {
  check_config
  local name; name="$(cfg_get service_name)"; name="${name:-signal-agent}"
  case "$OS" in
    Darwin)
      local label="local.$name" plist="$HOME/Library/LaunchAgents/local.$name.plist"
      mkdir -p "$HOME/Library/LaunchAgents"
      render "$REPO/service/launchd.plist.template" "$plist" "$label"
      launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
      launchctl bootstrap "gui/$(id -u)" "$plist"
      say "launchd job $label loaded (plist: $plist)" ;;
    Linux)
      command -v systemctl >/dev/null || die "systemd not found; run $AGENT_HOME/daemon.sh under your own supervisor"
      local unit="$HOME/.config/systemd/user/$name.service"
      mkdir -p "$(dirname "$unit")"
      render "$REPO/service/systemd.service.template" "$unit" "$name"
      systemctl --user daemon-reload
      systemctl --user enable --now "$name.service"
      say "systemd unit $name.service enabled and started ($unit)"
      if ! loginctl show-user "$USER" -p Linger 2>/dev/null | grep -q 'Linger=yes'; then
        say "NOTE: run 'sudo loginctl enable-linger $USER' so the agent keeps running when you log out."
      fi ;;
    *) die "unsupported OS: $OS" ;;
  esac
  sleep 5
  bash "$AGENT_HOME/resume.sh" | sed -n '1,8p'
}

# The worker supervisor (2026-11-29): a oneshot service and its timer, as dev's user units. The
# unit gets this shell's PATH (claude, bwrap, socat and git for worker/start.sh) and the agent dirs.
SYSTEMCTL="${SAS_SYSTEMCTL:-systemctl}"
UNIT_DIR="${SAS_SYSTEMD_USER_DIR:-$HOME/.config/systemd/user}"
SUP_NAME=signal-worker-supervisor

install_supervisor() {
  [ "$OS" = Linux ] || die "the worker supervisor needs systemd (Linux)"
  command -v "$SYSTEMCTL" >/dev/null || die "systemd not found ($SYSTEMCTL)"
  local py=/usr/bin/python3 t src=$REPO
  [ -x "$py" ] || py=$(command -v python3)
  # B9 (blue/green): after the bootstrap the supervisor runs the current release's code, not this checkout's.
  if [ -f "$UNIT_DIR/signal-worker.service" ] && [ -f "$AGENT_HOME/current/worker/supervisor.py" ]; then
    src="$AGENT_HOME/current"
  fi
  mkdir -p "$UNIT_DIR"
  for t in service timer; do
    sed -e "s#@REPO@#$src#g" -e "s#@AGENT_HOME@#$AGENT_HOME#g" -e "s#@AGENT_DATA@#$AGENT_DATA#g" \
      -e "s#@PATH@#$PATH#g" -e "s#@PYTHON@#$py#g" "$REPO/service/$SUP_NAME.$t.template" > "$UNIT_DIR/$SUP_NAME.$t.tmp"
    mv -f "$UNIT_DIR/$SUP_NAME.$t.tmp" "$UNIT_DIR/$SUP_NAME.$t"
  done
  "$SYSTEMCTL" --user daemon-reload
  "$SYSTEMCTL" --user enable --now "$SUP_NAME.timer"
  say "worker supervisor installed: $UNIT_DIR/$SUP_NAME.{service,timer}, timer enabled (every minute)"
}

uninstall_supervisor() {
  "$SYSTEMCTL" --user disable --now "$SUP_NAME.timer" 2>/dev/null || true
  rm -f "$UNIT_DIR/$SUP_NAME.service" "$UNIT_DIR/$SUP_NAME.timer"
  "$SYSTEMCTL" --user daemon-reload 2>/dev/null || true
  say "worker supervisor removed (its log stays in the worker's state dir)"
}

uninstall_service() {
  local name; name="$(cfg_get service_name)"; name="${name:-signal-agent}"
  case "$OS" in
    Darwin)
      launchctl bootout "gui/$(id -u)/local.$name" 2>/dev/null || true
      rm -f "$HOME/Library/LaunchAgents/local.$name.plist" ;;
    Linux)
      systemctl --user disable --now "$name.service" 2>/dev/null || true
      rm -f "$HOME/.config/systemd/user/$name.service"
      systemctl --user daemon-reload 2>/dev/null || true ;;
  esac
  say "Service removed. Your data in $AGENT_HOME and $AGENT_DATA is untouched."
}

# The release layout (blue/green B9.5): see --help and tools/release.py. Builds from this checkout's git
# history, so uncommitted changes are never part of a release.
install_release() {
  local ref="" switch=1 link=0 units=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --no-switch) switch=0 ;;
      --link-scripts) link=1 ;;
      --units) units=1 ;;
      -*) die "unknown option for --release: $1" ;;
      *) [ -z "$ref" ] || die "--release takes one ref"; ref=$1 ;;
    esac
    shift
  done
  [ -n "$ref" ] || die "--release <ref>: name the commit or branch to build (e.g. local/harness-b9)"
  need_python
  [ -f "$AGENT_HOME/config.json" ] || die "no $AGENT_HOME/config.json: run ./install.sh first"
  local rel sha12
  rel=$(python3 -I -B "$REPO/tools/release.py" build --repo "$REPO" "$ref") || die "release build failed"
  sha12=$(basename "$rel")
  if [ "$switch" = 1 ]; then
    python3 -I -B "$REPO/tools/release.py" switch "$sha12" || die "switch failed"
  fi
  python3 -I -B "$REPO/tools/release.py" dispatcher || die "writing bin/dispatcher failed"
  if [ "$link" = 1 ]; then
    python3 -I -B "$REPO/tools/release.py" link-scripts || die "linking the scripts failed"
  fi
  if [ "$units" = 1 ]; then
    [ "$OS" = Linux ] || die "the persistent unit needs systemd (Linux)"
    SAS_SYSTEMD_USER_DIR="$UNIT_DIR" python3 -I -B "$REPO/tools/release.py" unit || die "writing the unit failed"
    "$SYSTEMCTL" --user daemon-reload || say "WARNING: systemctl --user daemon-reload failed"
    say "signal-worker.service is installed, not started. worker/start.sh --systemd now refuses (the name is taken);"
    say "start it with: systemctl --user start signal-worker"
  fi
  say "release $sha12: $rel"
}

case "${1:-}" in
  "")                  install_files ;;
  --release)           shift; install_release "$@" ;;
  --switch)            shift; [ $# -eq 1 ] || die "--switch <sha12|previous>"
                       python3 -I -B "$REPO/tools/release.py" switch "$1" ;;
  --check)             check_config ;;
  --service)           install_service ;;
  --uninstall-service) uninstall_service ;;
  --supervisor)        install_supervisor ;;
  --uninstall-supervisor) uninstall_supervisor ;;
  --start-command)     install_start_command ;;
  --migrate-data)      AGENT_DATA="${SIGNAL_AGENT_DATA:-$AGENT_HOME-data}"; migrate_data ;;
  --read-access)       read_access ;;
  --apply-config)      shift; apply_config "$@" ;;
  -h|--help)           sed -n '2,36p' "$0" ;;
  *)                   die "unknown option: $1 (try --help)" ;;
esac
