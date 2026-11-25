#!/usr/bin/env bash
# Install the Signal group agent on macOS or Linux.
#
#   ./install.sh                 copy the scripts to ~/.signal-agent and create config.json
#   ./install.sh --check         validate config.json and report what is missing
#   ./install.sh --service       install and start the background service (launchd or systemd)
#   ./install.sh --uninstall-service
#
# Set SIGNAL_AGENT_HOME to install a second agent somewhere other than ~/.signal-agent
# (give it a different "service_name" in its config.json).
set -euo pipefail

REPO="$(cd "$(dirname "$0")" && pwd)"
AGENT_HOME="${SIGNAL_AGENT_HOME:-$HOME/.signal-agent}"
OS="$(uname -s)"

say() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

need_python() {
  command -v python3 >/dev/null || die "python3 is required"
  python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
    || die "python3 3.11 or newer is required (found $(python3 --version 2>&1))"
}

cfg_get() { python3 -c "import json,sys;print(json.load(open(sys.argv[1])).get(sys.argv[2]) or '')" "$AGENT_HOME/config.json" "$1"; }

install_files() {
  need_python
  mkdir -p "$AGENT_HOME"
  chmod 700 "$AGENT_HOME"
  cp "$REPO"/scripts/* "$AGENT_HOME"/
  chmod +x "$AGENT_HOME"/*.sh "$AGENT_HOME"/*.py
  if [ ! -f "$AGENT_HOME/config.json" ]; then
    cp "$REPO/config.example.json" "$AGENT_HOME/config.json"
    chmod 600 "$AGENT_HOME/config.json"
    say "Created $AGENT_HOME/config.json from the example. Fill it in (see README), then run ./install.sh --check"
  else
    say "Kept your existing $AGENT_HOME/config.json"
  fi
  # Record signal-cli's absolute path so the service finds it regardless of PATH.
  if [ -z "$(cfg_get signal_cli)" ] && command -v signal-cli >/dev/null; then
    python3 - "$AGENT_HOME/config.json" "$(command -v signal-cli)" <<'PY'
import json, sys
p, cli = sys.argv[1], sys.argv[2]
c = json.load(open(p)); c["signal_cli"] = cli
json.dump(c, open(p, "w"), indent=2); open(p, "a").write("\n")
PY
    say "Recorded signal-cli at $(command -v signal-cli)"
  fi
  say "Scripts installed in $AGENT_HOME"
}

check_config() {
  need_python
  [ -f "$AGENT_HOME/config.json" ] || die "no $AGENT_HOME/config.json yet: run ./install.sh first"
  python3 - "$AGENT_HOME/config.json" <<'PY'
import json, os, re, shutil, sys
c = json.load(open(sys.argv[1]))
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
    bad.append("admins: {\"<owner's Signal UUID>\": \"owner\"} (have the owner post once, then read sourceUuid in messages.jsonl)")
jw = c.get("join_watch_group", "")
if jw and jw not in groups:
    bad.append(f"join_watch_group: '{jw}' is not one of the names in groups (or set it to \"\")")
cli = c.get("signal_cli") or shutil.which("signal-cli") or ""
if not cli or not os.access(cli, os.X_OK):
    bad.append("signal_cli: signal-cli not found; install it (README) and set its absolute path here")
if bad:
    print("config.json is not ready:")
    for b in bad:
        print("  -", b)
    sys.exit(1)
print("config.json looks complete")
PY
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
  say "Service removed. Your data in $AGENT_HOME is untouched."
}

case "${1:-}" in
  "")                  install_files ;;
  --check)             check_config ;;
  --service)           install_service ;;
  --uninstall-service) uninstall_service ;;
  -h|--help)           sed -n '2,10p' "$0" ;;
  *)                   die "unknown option: $1 (try --help)" ;;
esac
