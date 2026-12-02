"""Waking the builder on demand, on the host (the broker calls it; the worker's sandbox never can).

The builder (worker.builder_host) is not always on. Before a wk-build request is answered with exit
69 ("unreachable"), the broker probes it; when the probe fails and worker.builder_wake is set, it
wakes the machine and waits, bounded, for ssh to answer:

  "builder_wake": {
    "mac": "02:00:00:00:00:01",       # Wake-on-LAN: a magic packet to this MAC (UDP broadcast, stdlib)
    "broadcast": "192.168.1.255",     # where to send it (default 255.255.255.255)
    "port": 9,                        # UDP port (default 9)
    "command": ["/usr/bin/wakeonlan", "02:00:00:00:00:01"],   # or any wake command instead of "mac"
    "wait_seconds": 180,              # how long to wait for ssh after the wake (default 180, at most 900)
    "poll_seconds": 15                # how often to re-probe meanwhile (default 15)
  }

Without builder_wake (the default) nothing is sent and the first failed probe gives exit 69, as before;
`{"wait_seconds": N}` alone (no mac, no command) is a bounded wait-and-retry for a builder that is
coming up by itself. Either way the local fallback stays: after the wait, exit 69 and the worker runs
the check with wk-heavy.

Nothing here, or anywhere in the worker, ever suspends, powers off or reboots the builder: a wake
command naming any such action is refused when the config is read (workercfg.FORBIDDEN_WAKE), and the only remote
command the broker runs besides remote-check and the clone is `true`.
"""
import os, re, socket, subprocess, sys, time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "scripts"))
from workercfg import FORBIDDEN_WAKE as FORBIDDEN, WAKE_DEFAULTS as DEFAULTS, parse_wake as parse  # noqa: E402,F401
COMMAND_TIMEOUT = 30


def magic_packet(mac):
    """The Wake-on-LAN magic packet: 6 x 0xFF, then the MAC 16 times."""
    b = bytes.fromhex(re.sub(r"[:-]", "", mac))
    if len(b) != 6:
        raise ValueError("bad MAC")
    return b"\xff" * 6 + b * 16


def send_magic_packet(mac, broadcast="255.255.255.255", port=9, sock_factory=None):
    """Send one magic packet by UDP broadcast. Raises OSError when it cannot be sent."""
    pkt = magic_packet(mac)
    s = (sock_factory or (lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM)))()
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.sendto(pkt, (broadcast, port))
    finally:
        s.close()


def send_wake(cfg, run=subprocess.run, sock_factory=None):
    """(ok, how): send the wake configured in `cfg` (mac or command); (True, "none") for a wait-only
    config. A command runs without a shell, bounded by COMMAND_TIMEOUT."""
    if cfg.get("mac"):
        try:
            send_magic_packet(cfg["mac"], cfg.get("broadcast", DEFAULTS["broadcast"]),
                              cfg.get("port", DEFAULTS["port"]), sock_factory=sock_factory)
            return True, f"wake-on-lan to {cfg['mac']} via {cfg.get('broadcast', DEFAULTS['broadcast'])}"
        except OSError as e:
            return False, f"wake-on-lan failed: {e}"
    if cfg.get("command"):
        argv = list(cfg["command"])
        if any(FORBIDDEN.search(x) for x in argv):          # belt and braces: parse() refuses these already
            return False, "refused: the wake command names a suspend or power action"
        try:
            r = run(argv, capture_output=True, text=True, timeout=COMMAND_TIMEOUT, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, f"wake command failed: {e}"
        if r.returncode != 0:
            return False, f"wake command exited {r.returncode}: {(r.stderr or r.stdout or '').strip()[-200:]}"
        return True, "wake command " + argv[0]
    return True, "none (wait only)"


def wake_and_wait(probe, cfg, log=None, sleep=time.sleep, clock=time.monotonic, run=subprocess.run,
                  sock_factory=None, halted=None):
    """(up, note). `probe()` is the broker's 10-second ssh `true`. With no config: one probe, as before.
    With one: probe; if down, send the wake, then re-probe every poll_seconds until wait_seconds pass
    (bounded), or `halted()` says the task ended."""
    if probe():
        return True, "up"
    if not cfg:
        return False, "unreachable (no worker.builder_wake configured)"
    ok, how = send_wake(cfg, run=run, sock_factory=sock_factory)
    if log:
        log("builder-wake", sent=ok, how=how)
    if not ok:
        return False, f"unreachable; {how}"
    deadline = clock() + cfg.get("wait_seconds", DEFAULTS["wait_seconds"])
    poll = cfg.get("poll_seconds", DEFAULTS["poll_seconds"])
    tries = 0
    while clock() < deadline:
        if halted and halted():
            return False, "the task ended while waiting for the builder"
        sleep(min(poll, max(0.0, deadline - clock())))
        tries += 1
        if probe():
            if log:
                log("builder-awake", how=how, probes=tries)
            return True, f"woken ({how}) after {tries} probe(s)"
    return False, (f"still unreachable {cfg.get('wait_seconds', DEFAULTS['wait_seconds']):g} s after the wake "
                   f"({how})")
