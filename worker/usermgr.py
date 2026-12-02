#!/usr/bin/env python3
"""The user systemd manager's health, checked before a task unit is launched (B9.1) and before a
cutover (B9.8, worker-deploy, through the CLI below).

Each worker task runs as a transient user service (wktask-<id>), so the user manager is now on the
critical path. A crash-looping unit once left ~34k failed units behind and froze `systemctl --user`
for minutes; launching into that state would hang or fail. check() is bounded and refuses with a
clear reason when:

- `systemctl --user is-system-running` does not answer within the timeout, or answers anything but
  "running" or "degraded" (degraded only means some unit failed; the count below judges that);
- `systemctl --user list-units --state=failed --all` does not answer within the timeout, or lists
  more than `max_failed` units.

SW_SYSTEMCTL replaces systemctl (tests use a fake); SW_USERMGR_MAX_FAILED and
SW_USERMGR_TIMEOUT_SECONDS override the threshold and the per-call timeout.

CLI: `usermgr.py [--json] [--max-failed N] [--timeout S]` prints one line (or the JSON) and exits 0
when healthy, 1 when not."""
import json, os, subprocess, sys, time

OK_STATES = ("running", "degraded")
MAX_FAILED = 100
TIMEOUT = 10.0


def systemctl():
    return os.environ.get("SW_SYSTEMCTL") or "systemctl"


def _limits(max_failed, timeout):
    if max_failed is None:
        max_failed = int(os.environ.get("SW_USERMGR_MAX_FAILED") or MAX_FAILED)
    if timeout is None:
        timeout = float(os.environ.get("SW_USERMGR_TIMEOUT_SECONDS") or TIMEOUT)
    return max_failed, timeout


def check(max_failed=None, timeout=None, run=subprocess.run):
    """{"ok", "reason", "state", "failed"}: whether a unit may be launched now."""
    max_failed, timeout = _limits(max_failed, timeout)
    res = {"ok": False, "reason": "", "state": None, "failed": None}
    base = [systemctl(), "--user", "--no-pager"]
    try:
        r = run(base + ["is-system-running"], capture_output=True, text=True, timeout=timeout,
                stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        res["reason"] = f"the user systemd manager did not answer is-system-running within {timeout:g} s"
        return res
    except OSError as e:
        res["reason"] = f"systemctl --user could not run: {e}"
        return res
    state = (r.stdout or "").strip().splitlines()[0].strip() if (r.stdout or "").strip() else ""
    res["state"] = state or None
    if state not in OK_STATES:
        res["reason"] = (f"the user systemd manager is {state!r}, not running or degraded" if state else
                         f"systemctl --user is-system-running gave no state (exit {r.returncode}): "
                         f"{(r.stderr or '').strip()[:200]}")
        return res
    try:
        r = run(base + ["list-units", "--state=failed", "--all", "--no-legend", "--plain"], capture_output=True,
                text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        res["reason"] = f"the user systemd manager did not list its failed units within {timeout:g} s"
        return res
    except OSError as e:
        res["reason"] = f"systemctl --user could not run: {e}"
        return res
    if r.returncode != 0:
        res["reason"] = f"systemctl --user list-units failed (exit {r.returncode}): {(r.stderr or '').strip()[:200]}"
        return res
    failed = sum(1 for ln in (r.stdout or "").splitlines() if ln.strip())
    res["failed"] = failed
    if failed > max_failed:
        res["reason"] = (f"the user systemd manager has {failed} failed units (more than {max_failed}): "
                         f"clear them (systemctl --user reset-failed) and find what keeps failing")
        return res
    res.update(ok=True, reason=f"{state}, {failed} failed unit(s)")
    return res


class Cached:
    """check() at most once per `ok_ttl` s while healthy and `bad_ttl` s while not, so a frozen
    manager costs one bounded wait per interval, not one per queued task."""

    def __init__(self, ok_ttl=30.0, bad_ttl=60.0, clock=time.monotonic, fn=None):
        self.ok_ttl, self.bad_ttl, self.clock, self.fn = ok_ttl, bad_ttl, clock, fn or check
        self.last, self.at = None, None

    def __call__(self):
        now = self.clock()
        if self.last is not None:
            ttl = self.ok_ttl if self.last["ok"] else self.bad_ttl
            if now - self.at < ttl:
                return self.last
        self.last, self.at = self.fn(), now
        return self.last

    def forget(self):
        self.last = self.at = None


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(description="Is the user systemd manager healthy enough to launch units?")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--max-failed", type=int)
    ap.add_argument("--timeout", type=float)
    a = ap.parse_args(argv)
    res = check(a.max_failed, a.timeout)
    print(json.dumps(res) if a.json else ("ok: " if res["ok"] else "refused: ") + res["reason"])
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
