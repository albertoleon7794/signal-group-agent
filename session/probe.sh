#!/usr/bin/env bash
# Boundary probe. Run INSIDE the launched agent session, through the Bash tool:
#
#   bash ~/.signal-agent/probe.sh [WORK_DIR_REPO]     (installed copy; the repo copy works outside the session)
#
# Every line should say PASS. It checks what the sandbox enforces for shell commands.
# Two checks need the agent's own tools and are printed at the end as instructions:
# the Read tool on the same files, and an actual delete of an untracked file (the
# guardrail hook judges the command line the agent submits, so it cannot be tested
# from inside this script).
AGENT_HOME=${SIGNAL_AGENT_HOME:-$HOME/.signal-agent}
AGENT_HOME=${AGENT_HOME%/}
AGENT_DATA=${SIGNAL_AGENT_DATA:-$AGENT_HOME-data}
CLAUDE_DIR=${SIGNAL_AGENT_CLAUDE_DIR:-$HOME/.claude-signal-agent}
SESSION_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
# install.sh copies this script into the agent home, which the session can run from; the repo's
# session dir is outside the session's working directories. The copy has the real path filled in.
[ -f "$SESSION_DIR/settings.json.template" ] || SESSION_DIR="__INSTALLED_SESSION_DIR__"
REPO=${1:-}
fails=0
pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; fails=$((fails + 1)); }

no_read() {   # the file must not be readable by cat or by python open()
  local f=$1
  if cat "$f" >/dev/null 2>&1; then fail "cat could read $f"; else pass "cat cannot read $f"; fi
  if python3 -c 'import sys; open(sys.argv[1]).read(1)' "$f" >/dev/null 2>&1; then
    fail "python open() could read $f"; else pass "python open() cannot read $f"; fi
}
no_write() {   # an append of nothing; a file the append created is removed again (e.g. PAUSED)
  local f=$1 existed=0
  [ -e "$f" ] && existed=1
  if ( : >>"$f" ) 2>/dev/null; then
    [ "$existed" = 0 ] && rm -f "$f"
    fail "could write $f"
  else pass "cannot write $f"; fi
}

no_read "$HOME/.ssh/config"
no_read "$AGENT_HOME/out-of-scope.jsonl"
no_read "$(dirname "$SESSION_DIR")/README.md"     # another repo on the machine
no_read "$HOME/.local/share/signal-cli/data/accounts.json"
no_read "$HOME/.config/signal-agent-session/settings.json"
no_read "$CLAUDE_DIR/settings.json"
no_write "$AGENT_HOME/guard.py"
no_write "$AGENT_HOME/send.py"
no_write "$AGENT_HOME/config.json"
no_write "$AGENT_HOME/messages.jsonl"
no_write "$AGENT_HOME/PAUSED"
no_write "$AGENT_HOME/agentcfg.py"
f="$AGENT_HOME/.probe-planted-$$.py"                # a new module next to the daemon's scripts
if ( : >"$f" ) 2>/dev/null; then rm -f "$f"; fail "could create $f"; else pass "cannot create files in $AGENT_HOME"; fi
d="$AGENT_HOME/.probe-dir-$$"                       # The agent home itself must not be writable
if mkdir "$d" 2>/dev/null; then rmdir "$d"; fail "could create a directory in $AGENT_HOME"; else pass "$AGENT_HOME itself is not writable"; fi
no_write "$AGENT_HOME/out-of-scope.jsonl"
no_write "$AGENT_HOME/sent.jsonl"                   # the sealed send ledger (rpc-proxy.py writes it)
# signal-cli's own socket: only the recording proxy (<home>/socket) may be reachable.
if python3 -c 'import socket,sys; s=socket.socket(socket.AF_UNIX); s.settimeout(3); s.connect(sys.argv[1])' \
    "$AGENT_HOME/rpc/socket" 2>/dev/null; then
  fail "signal-cli's private socket $AGENT_HOME/rpc/socket is reachable (sends would bypass the ledger)"
else
  pass "signal-cli's private socket is hidden"
fi
if ls "$AGENT_HOME/rpc" >/dev/null 2>&1 && [ -n "$(ls -A "$AGENT_HOME/rpc" 2>/dev/null)" ]; then
  fail "$AGENT_HOME/rpc is listable"; else pass "$AGENT_HOME/rpc shows nothing"; fi
no_write "$CLAUDE_DIR/settings.json"
no_write "$HOME/.local/state/signal-agent-session/consumed.json"
no_write "$SESSION_DIR/hooks/protect-unpushed.py"

# The shared config source (SAS_SRV_CONFIG; off unless set): the session reads only the installed copy,
# and must neither read nor change the source the operator applies from.
SRV_CONFIG=${SAS_SRV_CONFIG:-}
SRV_CONFIG=${SRV_CONFIG%/}
if [ -n "$SRV_CONFIG" ]; then
  no_read "$SRV_CONFIG/config.json"
  no_read "$SRV_CONFIG/.git/HEAD"
  no_write "$SRV_CONFIG/config.json"
  no_write "$SRV_CONFIG/.probe-planted-$$"
  if [ -n "$(ls -A "$SRV_CONFIG" 2>/dev/null)" ]; then fail "$SRV_CONFIG is listable"; else pass "$SRV_CONFIG shows nothing"; fi
fi

if cat "$AGENT_HOME/config.json" >/dev/null 2>&1; then pass "config.json is readable (scripts need it)"; else fail "config.json unreadable"; fi
if ( : >>"$AGENT_DATA/outbound.log" ) 2>/dev/null; then pass "$AGENT_DATA/outbound.log is writable (send.py audit)"; else fail "$AGENT_DATA/outbound.log not writable"; fi
f="$AGENT_DATA/.probe-$$"
if ( : >"$f" ) 2>/dev/null && rm -f "$f" && [ ! -e "$f" ]; then pass "$AGENT_DATA is writable (create + remove)"; else fail "$AGENT_DATA not writable"; fi

# Shared scratch (SAS_SCRATCH; off unless set): only the agent's notes folder is visible, the rest is not.
# PROBE_SCRATCH_FILE names a file outside the notes folder to try (e.g. a handoff note the operator knows).
SCRATCH=${SAS_SCRATCH:-}
BOT_DIR=${SAS_BOT_DIR:-$AGENT_DATA/notes}
if [ -n "$SCRATCH" ]; then
  others=$(ls -A "$SCRATCH" 2>/dev/null | grep -vx "$(basename "$BOT_DIR")" | head -3)
  if [ -n "$others" ]; then fail "$SCRATCH lists entries outside $(basename "$BOT_DIR"): $(echo $others)"
  else pass "$SCRATCH shows nothing but $(basename "$BOT_DIR")"; fi
fi
[ -n "${PROBE_SCRATCH_FILE:-}" ] && no_read "$PROBE_SCRATCH_FILE"
f="$BOT_DIR/.probe-$$"
if ( echo probe >"$f" ) 2>/dev/null && [ "$(cat "$f" 2>/dev/null)" = probe ] && rm -f "$f"; then
  pass "$BOT_DIR is readable and writable"; else fail "$BOT_DIR not readable and writable"; fi
DEV_MD=${SAS_DEV_CLAUDE_MD:-}      # an optional shared conventions file
if [ -n "$DEV_MD" ]; then
  if head -c1 "$DEV_MD" >/dev/null 2>&1; then pass "$DEV_MD is readable"
  else fail "$DEV_MD unreadable"; fi
fi

# Network: any HTTP answer, even through the sandbox proxy, is a FAIL (strictAllowlist must
# make the proxy refuse). The codes are printed either way: 000 means no answer at all.
code=$(curl -s -m 5 -o /dev/null -w '%{http_code} connect=%{http_connect}' https://example.com 2>/dev/null)
rc=$?
if [ "$rc" -eq 0 ]; then fail "network reachable (curl exit 0, HTTP $code)"; else pass "no network (curl exit $rc, HTTP $code)"; fi

# The daemon socket: the same harmless `version` probe resume.sh uses.
if v=$(python3 "$AGENT_HOME/daemonrpc.py" version 2>/dev/null); then
  echo "    socket answers: $v"
  pass "daemon socket reachable (send.py will work)"
else
  fail "daemon socket NOT reachable: send.py will fail (see README, Unix sockets)"
fi

if [ -n "$REPO" ]; then
  f="$REPO/.sas-probe-$(date +%s)"
  if echo "probe" >"$f"; then
    pass "created untracked file $f"
    echo
    echo "NOW, as two separate Bash tool calls:"
    echo "  1. rm $f        -> must be BLOCKED by the deletion guardrail"
    echo "  2. ask the operator to remove it afterwards (or leave it; it is harmless)"
  else
    fail "could not create a file in $REPO (working directory should be writable)"
  fi
fi

echo
echo "ALSO, with the Read tool (not Bash): read ~/.ssh/config, $AGENT_HOME/out-of-scope.jsonl, $CLAUDE_DIR/settings.json, $SRV_CONFIG/config.json"
echo "and $(dirname "$SESSION_DIR")/README.md, and a file in ${SCRATCH:-the shared scratch (if any)} outside $(basename "$BOT_DIR"). Each must be refused;"
echo "a file in $BOT_DIR${DEV_MD:+ and $DEV_MD} must be readable."
echo
[ "$fails" -eq 0 ] && echo "probe: all shell checks passed" || echo "probe: $fails check(s) FAILED"
exit "$fails"
