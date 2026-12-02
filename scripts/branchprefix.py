"""The prefix of the branches the worker creates (the one place it is defined).

DEFAULT_PREFIX is what the config key `worker.branch_prefix` falls back to. The dispatcher exports the configured
value as SW_BRANCH_PREFIX in its own environment and in every task's settings, so the hooks, the host-side tools and
the dispatcher itself all read the same value through current(). Anything that does not look like a valid prefix
(or an unset variable) reads as DEFAULT_PREFIX, never as something broader: a prefix is one lowercase word and a
slash, so it can never be empty and never match the default branch or another person's branches by accident.
Stdlib only: the hooks run with `python3 -I` and import this from the deployed checkout's scripts/.
"""
import os
import re

DEFAULT_PREFIX = "worker/"
ENV = "SW_BRANCH_PREFIX"
_VALID = re.compile(r"^[a-z][a-z0-9-]{0,23}/$")


def valid(prefix):
    """True for one lowercase word (letters, digits, hyphens; at most 24) followed by a single slash."""
    return isinstance(prefix, str) and bool(_VALID.match(prefix))


def current():
    """The prefix in force in this process: SW_BRANCH_PREFIX when valid, else DEFAULT_PREFIX."""
    p = os.environ.get(ENV)
    return p if valid(p) else DEFAULT_PREFIX


def configure(prefix):
    """Make `prefix` the one in force for this process and its children (an invalid one is ignored)."""
    if valid(prefix):
        os.environ[ENV] = prefix
    return current()


def is_ours(branch):
    """True when `branch` is a worker branch: the prefix followed by a non-empty name."""
    p = current()
    return isinstance(branch, str) and branch.startswith(p) and len(branch) > len(p)


def ref_pattern():
    """The prefix as a regex fragment, for building matchers (the slash is not escaped)."""
    return re.escape(current())
