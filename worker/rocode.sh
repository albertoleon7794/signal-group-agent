# shellcheck shell=bash
# The worker's read-only code: bin/ (wk-heavy, wk-build and their modules; first on the worker's PATH, and
# BASH_ENV) and git-hooks/ (core.hooksPath: worker/githooks/hook under every client-side hook name, plus
# msgcheck.py beside it). Sourced by worker/start.sh, which installs it into the shared read-only dir
# (~/.signal-worker-ro) on every flat start, and by the release build (tools/release.py), which installs
# it once per release into <ro dir>/releases/<sha12>, where it never changes afterwards.
#
#   install_ro_code <worker dir> <dest dir>
RO_BINS="wk-heavy wk-build wk-tier respolicy.py toolenv.py wk-env.sh sandboxdots.py node-proxy-preload.cjs"
RO_GIT_HOOKS="applypatch-msg pre-applypatch post-applypatch pre-commit pre-merge-commit prepare-commit-msg commit-msg
  post-commit pre-rebase post-checkout post-merge pre-push post-rewrite push-to-checkout pre-auto-gc
  reference-transaction sendemail-validate post-index-change"

install_ro_code() {
  local src=$1 dest=$2 f h
  mkdir -p "$dest/bin"
  chmod 0755 "$dest" "$dest/bin"
  for f in $RO_BINS; do
    rm -f "$dest/bin/$f"
    cp "$src/bin/$f" "$dest/bin/$f"
  done
  # wk-tier's rules (A-66) live in scripts/, shared with task.py and the dispatcher: copied beside it.
  rm -f "$dest/bin/seamtier.py"
  cp "$src/../scripts/seamtier.py" "$dest/bin/seamtier.py"
  chmod 0555 "$dest/bin/wk-heavy" "$dest/bin/wk-build" "$dest/bin/wk-tier"
  chmod 0444 "$dest/bin/respolicy.py" "$dest/bin/toolenv.py" "$dest/bin/wk-env.sh" "$dest/bin/sandboxdots.py" \
    "$dest/bin/node-proxy-preload.cjs" "$dest/bin/seamtier.py"
  chmod 0555 "$dest/bin"
  # It chains to the repo's own hook and checks the sign-off and the message in commit-msg.
  if [ -d "$dest/git-hooks" ]; then chmod 0755 "$dest/git-hooks"; rm -f "$dest/git-hooks/"*; fi
  mkdir -p "$dest/git-hooks"
  chmod 0755 "$dest/git-hooks"
  for h in $RO_GIT_HOOKS; do
    cp "$src/githooks/hook" "$dest/git-hooks/$h"
    chmod 0555 "$dest/git-hooks/$h"
  done
  # commit-msg's message check (B2), beside the hooks; not a hook name, so git never runs it on its own.
  cp "$src/hooks/msgcheck.py" "$dest/git-hooks/msgcheck.py"
  chmod 0444 "$dest/git-hooks/msgcheck.py"
  chmod 0555 "$dest/git-hooks"
}
