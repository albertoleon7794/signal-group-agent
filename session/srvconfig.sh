# Sourced by install.sh, session/launch.sh and worker/start.sh: the shared config source.
#
# The source of truth for the agent's non-secret configuration is a git repo in the shared tree,
# you name with SAS_SRV_CONFIG (for example /srv/shared/config/agent), so another user can read and edit it:
# group SAS_SRV_CONFIG_GROUP (when set), mode 2770 (it holds phone numbers and group ids), files 0660. The agent never reads it: the daemon, the session and
# the worker read the INSTALLED copy, <agent home>/config.json, which only `install.sh
# --apply-config`, run by the agent's own user, replaces. Anyone in the shared group can edit the source,
# so a change there takes effect only through that deliberate apply; launch.sh and start.sh warn
# when the two differ, and never apply anything themselves.
#
# Secrets (signal-cli's data, both Claude config dirs, the GitHub token and signing key, ~/.ssh,
# the gh config) are never copied here: only config.json and README.md are ever written.
#
# OFF by default: SAS_SRV_CONFIG unset, "" or "none" means no shared source (the installed copy is the only one).
# Nothing here runs, creates a directory or prints a note unless it is set.
# Uses AGENT_HOME and REPO_DIR/REPO from the sourcing script.

SRV_CONFIG=${SAS_SRV_CONFIG-}                  # OFF unless SAS_SRV_CONFIG names a directory
SRV_CONFIG=${SRV_CONFIG%/}
SRV_CONFIG_GROUP=${SAS_SRV_CONFIG_GROUP:-}        # empty: the group is left alone
SRV_APPLIED_NAME=config.applied     # in the agent home: which source commit is installed

srv_enabled() { [ -n "$SRV_CONFIG" ] && [ "$SRV_CONFIG" != none ]; }

srv_git() { git -C "$SRV_CONFIG" -c safe.directory="$SRV_CONFIG" "$@"; }

srv_head() { srv_git rev-parse --verify -q HEAD 2>/dev/null || true; }

srv_dirty() {  # prints the uncommitted changes (git status --short), if any
  srv_git status --porcelain 2>/dev/null || echo "?? (not a git repo)"
}

# Record which source commit the installed copy came from: commit, when and by whom, and the
# installed file's sha256 (so a hand edit of the installed copy shows up too).
srv_record_applied() {
  local commit=${1:-$(srv_head)} f="$AGENT_HOME/$SRV_APPLIED_NAME" sum
  sum=$(python3 -I -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' \
    "$AGENT_HOME/config.json")
  printf 'commit %s\nsource %s\napplied %s by %s\nsha256 %s\n' "${commit:-none}" "$SRV_CONFIG" \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(id -un)" "$sum" >"$f.tmp"
  chmod 0640 "$f.tmp"
  mv -f "$f.tmp" "$f"
}

# A git identity for the commit when the user has none configured (a fresh account); signing and
# everything else follow the user's own git config.
srv_commit() {  # srv_commit <message>
  local name email
  name=$(srv_git config user.name || true)
  email=$(srv_git config user.email || true)
  if [ -z "$name" ]; then
    export GIT_AUTHOR_NAME="${GIT_AUTHOR_NAME:-$(id -un)}" GIT_COMMITTER_NAME="${GIT_COMMITTER_NAME:-$(id -un)}"
  fi
  if [ -z "$email" ]; then
    export GIT_AUTHOR_EMAIL="${GIT_AUTHOR_EMAIL:-$(id -un)@$(hostname)}" \
      GIT_COMMITTER_EMAIL="${GIT_COMMITTER_EMAIL:-$(id -un)@$(hostname)}"
  fi
  srv_git commit -q -s -m "$1" || return 1
  # Sign-off everywhere (2026-11-29): refuse to leave a commit here without its Signed-off-by: line.
  if [ -n "$(srv_signoff_gaps HEAD)" ]; then
    echo "the commit to $SRV_CONFIG has no Signed-off-by: line (git commit -s)" >&2
    return 1
  fi
}

# The commits in <range> (default HEAD, the one commit) with no Signed-off-by: trailer, one
# "<short sha> <subject>" per line. A range is <from>..HEAD.
srv_signoff_gaps() {
  local range=${1:-HEAD} n=()
  case "$range" in *..*) ;; *) n=(-n 1) ;; esac
  srv_git log "${n[@]}" --format='%H%x1f%h %s%x1f%(trailers:key=Signed-off-by,valueonly,separator=%x2c)' "$range" -- \
    2>/dev/null | while IFS=$'\x1f' read -r _sha line so; do
      [ -n "$so" ] || printf '%s\n' "$line"
    done
}

# Create the source dir (2770, the shared group) and seed it from the installed config on the first
# install. Never overwrites an existing source. Only config.json and README.md are written.
srv_seed() {
  srv_enabled || return 0
  local dir=$SRV_CONFIG parent readme="$REPO/session/srv-config.README.md"
  parent=$(dirname "$dir")
  if [ -L "$dir" ] || [ -L "$parent" ]; then
    die "$dir (or its parent) is a symlink; the shared config dir must be a real directory"
  fi
  if [ ! -d "$parent" ]; then
    if [ ! -d "$(dirname "$parent")" ]; then
      say "No $(dirname "$parent") on this machine: no shared config source is created (SAS_SRV_CONFIG)"
      return 0
    fi
    ( umask 002; mkdir "$parent" )
    [ -z "$SRV_CONFIG_GROUP" ] || chgrp "$SRV_CONFIG_GROUP" "$parent" 2>/dev/null || say "WARNING: could not give $parent to group $SRV_CONFIG_GROUP"
    chmod 2775 "$parent"   # lists only the service names; each service dir sets its own access
  fi
  if [ -e "$dir/config.json" ]; then
    say "Kept the existing shared config source $dir/config.json (never overwritten; ./install.sh --apply-config applies it)"
    srv_drift_warn
    return 0
  fi
  ( umask 007; mkdir -p "$dir" )
  [ -z "$SRV_CONFIG_GROUP" ] || chgrp "$SRV_CONFIG_GROUP" "$dir" || die "could not give $dir to group $SRV_CONFIG_GROUP (SAS_SRV_CONFIG_GROUP)"
  chmod 2770 "$dir"        # personal data (phone numbers, group ids): never "other"
  (
    umask 007
    cp "$AGENT_HOME/config.json" "$dir/config.json"
    [ -e "$dir/README.md" ] || cp "$readme" "$dir/README.md"
    chmod 0660 "$dir/config.json" "$dir/README.md"
    if [ ! -d "$dir/.git" ]; then
      srv_git -c init.defaultBranch=main init -q --shared=group
    fi
    srv_git add config.json README.md
    srv_commit "Import current config"
  ) || die "could not seed $dir"
  srv_record_applied
  say "Seeded the shared config source $dir from $AGENT_HOME/config.json (commit $(srv_head | cut -c1-12))"
  say "Edit it there, commit, then apply it with ./install.sh --apply-config"
}

# launch.sh and start.sh: warn, loudly, when the source and the installed copy differ or the
# source has uncommitted changes. Never applies anything.
srv_drift_warn() {
  srv_enabled || return 0
  local src="$SRV_CONFIG/config.json" inst="$AGENT_HOME/config.json" bar dirty
  bar='!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!'
  if [ ! -e "$src" ]; then
    [ -d "$(dirname "$SRV_CONFIG")" ] || return 0     # no shared tree on this machine
    printf '%s\nWARNING: no shared config source at %s: run ./install.sh to create it\n%s\n' "$bar" "$src" "$bar" >&2
    return 0
  fi
  if [ ! -r "$src" ]; then
    printf '%s\nWARNING: cannot read the shared config source %s (group %s?)\n%s\n' "$bar" "$src" "$SRV_CONFIG_GROUP" "$bar" >&2
    return 0
  fi
  if [ -f "$inst" ] && ! cmp -s "$src" "$inst"; then
    printf '%s\n' "$bar" >&2
    echo "WARNING: the shared config source differs from the installed copy this run uses:" >&2
    echo "  source:    $src" >&2
    echo "  installed: $inst" >&2
    echo "  Running with the INSTALLED copy. To review and apply the source, as $(id -un): ./install.sh --apply-config" >&2
    printf '%s\n' "$bar" >&2
  fi
  dirty=$(srv_dirty)
  if [ -n "$dirty" ]; then
    printf '%s\n' "$bar" >&2
    echo "WARNING: the shared config source $SRV_CONFIG has uncommitted changes:" >&2
    printf '%s\n' "$dirty" | sed 's/^/  /' >&2
    echo "  Commit them (git commit -s) before applying; nothing uncommitted is ever applied." >&2
    printf '%s\n' "$bar" >&2
  fi
  return 0
}
