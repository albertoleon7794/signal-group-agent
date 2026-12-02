# Sourced by install.sh, session/launch.sh and worker/start.sh: give the read user (config.json
# "read_user"; OFF unless it is set to an account name) READ-ONLY access to the agent's work products and logs through
# POSIX ACLs. Nothing here ever grants write. Idempotent: every start re-applies it, so files
# that older code or a tool created 0600 are covered again.
#
# Readable (u:<user>:r-X, plus the same default ACL on every directory so new files inherit it):
#   the agent home (~/.signal-agent) except rpc/ (signal-cli's private socket dir), the data dir
#   (~/.signal-agent-data), and, only when worker.level is not off, the worker's state dir
#   (~/.local/state/signal-worker) except gh-empty/.
# Traverse only (u:<user>:--x, no listing): $HOME and any directory between it and those, when
#   "other" cannot already traverse it.
# Never readable (an explicit u:<user>:--- entry, which wins over the "other" bits): the paths in
#   readacl_denied below (signal-cli's keys, both Claude config dirs, ~/.ssh, ...), rpc/,
#   gh-empty/, and any file or directory in a readable tree whose name looks like a key or token.
#
# The user: $SIGNAL_AGENT_READ_USER if set, else config.json "read_user". Unset, empty or
# "none" turns it off (the default); a user that does not exist is skipped. No setfacl: a warning, then carry on.
# Uses AGENT_HOME and AGENT_DATA from the sourcing script.

# Names that look like keys or tokens: never granted, explicitly denied, inside the readable trees.
READACL_SECRET_NAMES=('*token*' '*secret*' '*credential*' '*.pem' '*.key' '*.p12' 'id_rsa*' 'id_ed25519*'
  'id_ecdsa*' 'id_dsa*' 'signing_key*' '.netrc' '.git-credentials' 'hosts.yml' '.npmrc' '.pypirc')

readacl_user() {
  if [ -n "${SIGNAL_AGENT_READ_USER+set}" ]; then
    printf '%s\n' "$SIGNAL_AGENT_READ_USER"
    return
  fi
  local cfg="$AGENT_HOME/config.json"
  if [ -f "$cfg" ] && command -v python3 >/dev/null; then
    python3 -I -c '
import json, sys
try:
    c = json.load(open(sys.argv[1], encoding="utf-8"))
except (OSError, ValueError):
    c = {}
v = c.get("read_user", "") if isinstance(c, dict) else ""
print(v if isinstance(v, str) else "")' "$cfg" 2>/dev/null && return
  fi
  printf '%s\n' ""
}

readacl_worker_on() {  # true when config.json worker.level is not off (the worker's state dir is then covered)
  local cfg="$AGENT_HOME/config.json"
  [ -f "$cfg" ] && command -v python3 >/dev/null || return 1
  python3 -I -c '
import json, sys
try:
    w = json.load(open(sys.argv[1], encoding="utf-8")).get("worker")
except (OSError, ValueError, AttributeError):
    w = None
sys.exit(0 if isinstance(w, dict) and w.get("level", "off") not in ("off", None) else 1)' "$cfg" 2>/dev/null
}

readacl_targets() {  # the trees the read user may read
  printf '%s\n' "$AGENT_HOME" "$AGENT_DATA"
  if readacl_worker_on; then printf '%s\n' "${SW_STATE_DIR:-$HOME/.local/state/signal-worker}"; fi
}

readacl_denied() {   # never readable: secrets, credentials and anything that can act as the agent
  printf '%s\n' \
    "${SAS_SIGNAL_CLI_DIR:-$HOME/.local/share/signal-cli}" \
    "${SIGNAL_AGENT_CLAUDE_DIR:-$HOME/.claude-signal-agent}" \
    "${SW_CLAUDE_DIR:-$HOME/.claude-signal-worker}" \
    "${SAS_CONF_DIR:-$HOME/.config/signal-agent-session}" \
    "${SW_CACHE_DIR:-$HOME/.signal-worker-cache}" \
    "$HOME/.ssh" "$HOME/.gnupg" "$HOME/.claude" "$HOME/.claude.json" "$HOME/.config/gh" \
    "$HOME/.netrc" "$HOME/.git-credentials" \
    "$AGENT_HOME/rpc" \
    "${SW_STATE_DIR:-$HOME/.local/state/signal-worker}/gh-empty"
}

# find(1) arguments matching the secret-looking names.
_readacl_secret_expr() {
  local n first=1
  for n in "${READACL_SECRET_NAMES[@]}"; do
    [ $first = 1 ] || printf '%s\0' -o
    printf '%s\0' -iname "$n"
    first=0
  done
}

# True when "other" may already traverse <dir> (then no ACL entry is needed).
_readacl_other_x() { [ $(( 0$(stat -c %a "$1" 2>/dev/null || echo 0) & 1 )) = 1 ]; }

apply_read_acls() {  # apply_read_acls [quiet]
  local quiet=${1:-} u
  u=$(readacl_user)
  case "$u" in ""|none) return 0 ;; esac
  if ! id -u -- "$u" >/dev/null 2>&1; then
    [ "$quiet" = quiet ] || echo "read access: no user $u here; skipped"
    return 0
  fi
  if [ "$u" = "$(id -un)" ]; then return 0; fi
  if ! command -v setfacl >/dev/null; then
    echo "WARNING: setfacl not found (install the acl package); $u gets no read access to the agent's files" >&2
    return 0
  fi
  local failed=0 t p d excl=()
  while IFS= read -r -d '' p; do excl+=("$p"); done < <(_readacl_secret_expr)   # not mapfile: bash 3.2
  # 1. Never readable: an explicit --- entry, so traversing $HOME cannot reach them through "other".
  while IFS= read -r p; do
    if [ -d "$p" ] && [ ! -L "$p" ] && [ -O "$p" ]; then
      setfacl -m "u:$u:---,d:u:$u:---" -- "$p" 2>/dev/null || failed=1
    elif [ -e "$p" ] && [ ! -L "$p" ] && [ -O "$p" ]; then
      setfacl -m "u:$u:---" -- "$p" 2>/dev/null || failed=1
    fi
  done < <(readacl_denied)
  # 2. Traverse only, up to $HOME (or the first directory this user does not own).
  while IFS= read -r t; do
    [ -d "$t" ] && [ ! -L "$t" ] || continue
    d=$(dirname -- "$t")
    while [ "$d" != / ] && [ -d "$d" ] && [ ! -L "$d" ] && [ -O "$d" ]; do
      if ! _readacl_other_x "$d" && ! { command -v getfacl >/dev/null &&
          getfacl -cp -- "$d" 2>/dev/null | grep -q "^user:$u:"; }; then
        setfacl -m "u:$u:--x" -- "$d" 2>/dev/null || failed=1
      fi
      [ "$d" = "${HOME%/}" ] && break
      d=$(dirname -- "$d")
    done
  done < <(readacl_targets)
  # 3. Read: every regular file and directory in each tree, never a symlink, socket or pruned path.
  local denied=()
  while IFS= read -r p; do denied+=(-path "$p" -o); done < <(readacl_denied)
  while IFS= read -r t; do
    [ -d "$t" ] && [ ! -L "$t" ] && [ -O "$t" ] || continue
    find "$t" \( "${denied[@]}" "${excl[@]}" \) -prune -o -type d -user "$(id -un)" -print0 |
      xargs -0 -r setfacl -m "u:$u:r-x,d:u:$u:r-X" -- 2>/dev/null || failed=1
    find "$t" \( "${denied[@]}" "${excl[@]}" \) -prune -o -type f -user "$(id -un)" -print0 |
      xargs -0 -r setfacl -m "u:$u:r-X" -- 2>/dev/null || failed=1
    # Secret-looking names inside the tree: explicitly denied (a default ACL may have given them r).
    find "$t" -mindepth 1 \( "${denied[@]}" -false \) -prune -o \
        \( "${excl[@]}" \) \( -type f -o -type d \) -user "$(id -un)" -prune -print0 |
      xargs -0 -r setfacl -m "u:$u:---" -- 2>/dev/null || failed=1
  done < <(readacl_targets)
  if [ $failed = 1 ]; then
    echo "WARNING: some read ACLs for $u could not be set (filesystem without ACLs, or files not owned by $(id -un))" >&2
  elif [ "$quiet" != quiet ]; then
    echo "read access: $u may read the agent home and the data dir (and the worker's state when it is on); read-only, see docs/OPERATING.md"
  fi
  return 0
}
