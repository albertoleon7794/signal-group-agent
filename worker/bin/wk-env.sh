# Sourced by every non-interactive bash in the worker's sandbox (BASH_ENV, set by start.sh):
# derives the per-tool proxy variables from the sandbox's HTTP(S)_PROXY, whose port is only known
# at run time, and puts the repo's pinned Node first on PATH (toolenv.py). Silent; never fails.
if [ -z "${WK_ENV_DONE:-}" ] || [ "${WK_ENV_DIR:-}" != "$PWD" ]; then
  __wk_env=$(python3 -I -B "$(dirname "${BASH_SOURCE[0]}")/toolenv.py" --sh 2>/dev/null) && eval "$__wk_env"
  unset __wk_env
  export WK_ENV_DONE=1 WK_ENV_DIR="$PWD"
fi
true
