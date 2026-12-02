"""The machine-load policy shared by the worker's dispatcher (worker/dispatch.py, before each task)
and wk-heavy (worker/bin/wk-heavy, before each heavy step inside the worker's sandbox).

this host is shared with other users and sessions, so the policy keeps a reserve and moves as
fast as the machine allows without going over it:

  reserve     keep `reserve_gib` (worker.reserve_gib, default 8) of MemAvailable free, and do not
              start while swap is in active use (pswpin/pswpout in /proc/vmstat rising over a few
              seconds).
  estimate    a heavy step's memory: the max peak RSS of its last 5 runs (keyed by repo and a
              normalised command) x 1.25; else a preset (PRESETS); else 4 GiB.
  admission   start when MemAvailable - reserve - (GiB reserved by heavy steps already running)
              >= estimate, and the 1-minute load is below nproc. Reservations live in a small
              state file updated under flock, so two steps starting together never count the
              same free memory. Callers wait a bounded time, never indefinitely.
  parallelism jobs = clamp(min(free cores, floor(spare GiB / per-job GiB)), 1, nproc), per-job 2 GiB
              for cargo and 1 GiB for node test workers; `cargo doc` stays at -j 1.

Pure stdlib, no side effects on import. Everything that reads the machine can be pointed at
test files through the environment: RES_MEMINFO, RES_LOADAVG, RES_VMSTAT, RES_NPROC,
RES_SWAP_SAMPLE_SECONDS (3), RES_STATE_DIR (reservations, history and their lock).
"""
import fcntl, json, os, re, shlex, time

GIB = 1024 ** 3
DEFAULT_RESERVE_GIB = 8.0
DEFAULT_ESTIMATE_GIB = 4.0
HISTORY_RUNS = 5
HISTORY_FACTOR = 1.25
SWAP_PAGES_ACTIVE = 256                      # pages swapped in+out over the sample (~1 MiB)
# (pattern over the normalised command, GiB, per-job override or None)
PRESETS = [
    (re.compile(r"^cargo (\+\S+ )?doc\b"), 28.0, "doc"),
    (re.compile(r"^cargo (\+\S+ )?clippy\b.*--all-features"), 14.0, None),
    (re.compile(r"^(yarn|npm|pnpm)( install| ci)?$|^(yarn|npm|pnpm) (install|ci|i)\b"), 4.0, None),
    (re.compile(r"^(npx |yarn |pnpm )?(exec )?tsc\b"), 4.0, None),
]


def _env(name, default):
    return os.environ.get(name) or default


# ------------------------------------------------------------------ reading the machine

def mem_available():
    """MemAvailable in bytes (0 when it cannot be read: fail closed)."""
    try:
        with open(_env("RES_MEMINFO", "/proc/meminfo"), encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def load1():
    """The 1-minute load average (a huge number when it cannot be read: fail closed)."""
    try:
        with open(_env("RES_LOADAVG", "/proc/loadavg"), encoding="ascii") as fh:
            return float(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        return float("inf")


def nproc():
    v = os.environ.get("RES_NPROC")
    if v and v.isdigit() and int(v) > 0:
        return int(v)
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def swap_counters():
    """pswpin + pswpout from /proc/vmstat, or None."""
    try:
        with open(_env("RES_VMSTAT", "/proc/vmstat"), encoding="ascii") as fh:
            vals = dict(line.split()[:2] for line in fh if line.startswith(("pswpin ", "pswpout ")))
        return int(vals["pswpin"]) + int(vals["pswpout"])
    except (OSError, ValueError, KeyError):
        return None


def swap_active(sample_seconds=None, sleep=time.sleep):
    """True when pages are being swapped in or out right now (sampled over a few seconds)."""
    s = float(_env("RES_SWAP_SAMPLE_SECONDS", "3")) if sample_seconds is None else sample_seconds
    a = swap_counters()
    if a is None:
        return False                                  # no swap accounting: nothing to watch
    sleep(s)
    b = swap_counters()
    return b is not None and b - a > SWAP_PAGES_ACTIVE


# ------------------------------------------------------------------ estimates and history

def normalise(argv):
    """A stable key for a command: program basename, then its arguments, with job counts
    (-j N, -jN, --jobs N, --jobs=N), the wk-heavy wrapper and env assignments dropped."""
    out, skip = [], False
    for i, a in enumerate(argv):
        if skip:
            skip = False
            continue
        if not out and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", a):
            continue
        if a in ("-j", "--jobs"):
            skip = True
            continue
        if re.match(r"^(-j\d+|--jobs=\d+)$", a):
            continue
        out.append(os.path.basename(a) if not out else a)
    return " ".join(out)


def preset(norm):
    for rx, gib, kind in PRESETS:
        if rx.search(norm):
            return gib, kind
    return None, None


def job_kind(norm):
    """'doc' (cargo doc: -j 1), 'cargo' (2 GiB a job), 'node-test' (1 GiB a job) or 'other'."""
    if preset(norm)[1] == "doc":
        return "doc"
    if re.match(r"^cargo\b", norm):
        return "cargo"
    if re.match(r"^(yarn|npm|pnpm|npx|node|jest|vitest|bun)\b", norm):
        return "node-test"
    return "other"


PER_JOB_GIB = {"cargo": 2.0, "node-test": 1.0, "other": 2.0, "doc": None}


def state_dir():
    return os.path.expanduser(_env("RES_STATE_DIR", "~/.signal-worker-cache/wk-heavy"))


class Locked:
    """flock on <state dir>/lock for the reservations and history files."""

    def __init__(self, d=None):
        self.d = d or state_dir()

    def __enter__(self):
        os.makedirs(self.d, exist_ok=True)
        self.fh = open(os.path.join(self.d, "lock"), "a")
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()

    def path(self, name):
        return os.path.join(self.d, name)

    def read(self, name):
        try:
            with open(self.path(name), encoding="utf-8") as fh:
                o = json.load(fh)
            return o if isinstance(o, dict) else {}
        except (OSError, ValueError):
            return {}

    def write(self, name, obj):
        tmp = self.path(name) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=1, sort_keys=True)
        os.replace(tmp, self.path(name))


def history_key(repo, norm):
    return f"{repo or '?'}::{norm}"


def estimate_gib(repo, norm, d=None):
    """(GiB, source): history x 1.25, else a preset, else the default."""
    with Locked(d) as lk:
        runs = lk.read("history.json").get(history_key(repo, norm)) or []
    peaks = [float(x) for x in runs if isinstance(x, (int, float)) and x > 0][-HISTORY_RUNS:]
    if peaks:
        return round(max(peaks) * HISTORY_FACTOR, 2), f"history ({len(peaks)} run(s), max {max(peaks):.2f} GiB x 1.25)"
    gib, _ = preset(norm)
    if gib:
        return gib, "preset"
    return DEFAULT_ESTIMATE_GIB, "default"


def record_peak(repo, norm, peak_gib, d=None):
    if not peak_gib or peak_gib <= 0:
        return
    with Locked(d) as lk:
        h = lk.read("history.json")
        k = history_key(repo, norm)
        h[k] = ([x for x in h.get(k) or [] if isinstance(x, (int, float))] + [round(peak_gib, 3)])[-HISTORY_RUNS:]
        lk.write("history.json", h)


# ------------------------------------------------------------------ reservations and admission

# A reservation is alive while its owner holds an flock on <state>/held/<name>.lock. Process ids
# would not do: wk-heavy runs in the worker's sandbox, whose pid namespace is not the host's, and
# a lock is released by the kernel however its holder ends.
_HELD = {}


def _held_path(lk, name):
    return os.path.join(lk.d, "held", re.sub(r"[^A-Za-z0-9_.-]", "_", name) + ".lock")


def _hold(lk, name):
    os.makedirs(os.path.join(lk.d, "held"), exist_ok=True)
    fh = open(_held_path(lk, name), "a")
    fcntl.flock(fh, fcntl.LOCK_EX)
    _HELD[name] = fh


def _alive(lk, name):
    p = _held_path(lk, name)
    if name in _HELD:
        return True
    try:
        fh = open(p, "a")
    except OSError:
        return False
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return True                                   # someone holds it: the step still runs
    fh.close()
    try:
        os.unlink(p)
    except OSError:
        pass
    return False


def live_reservations(lk):
    """Reservations whose owner still holds its lock; dead ones are dropped (and saved)."""
    r = lk.read("reservations.json")
    live = {k: v for k, v in r.items() if isinstance(v, dict) and _alive(lk, k)}
    if live != r:
        lk.write("reservations.json", live)
    return live


def reserved_gib(d=None):
    with Locked(d) as lk:
        return sum(float(v.get("gib") or 0) for v in live_reservations(lk).values())


def _evaluate(live, estimate, reserve_gib, swap):
    avail = mem_available() / GIB
    reserved = sum(float(v.get("gib") or 0) for v in live.values())
    spare = avail - reserve_gib - reserved
    n, l1 = nproc(), load1()
    if swap:
        return False, spare, "swap is in active use"
    if l1 >= n:
        return False, spare, f"1-minute load {l1:.2f} is not below nproc {n}"
    if spare < estimate:
        return False, spare, (f"MemAvailable {avail:.1f} GiB - reserve {reserve_gib:g} - reserved {reserved:.1f} "
                              f"= {spare:.1f} GiB, below the estimate {estimate:g} GiB")
    return True, spare, "ok"


def check(estimate, reserve_gib=DEFAULT_RESERVE_GIB, swap=None, d=None):
    """One admission check, without reserving: (ok, spare GiB, reason). `swap` is the result of
    swap_active() (sampled by the caller outside the lock), or None to skip that check."""
    with Locked(d) as lk:
        return _evaluate(live_reservations(lk), estimate, reserve_gib, swap)


def try_reserve(name, estimate, reserve_gib=DEFAULT_RESERVE_GIB, pid=None, swap=None, d=None, hold_gib=None):
    """Admit and reserve atomically (under the lock). Returns (ok, spare GiB at admission, reason).
    The reservation (`hold_gib`, default the estimate) stays until release() or its process exits."""
    with Locked(d) as lk:
        live = live_reservations(lk)
        ok, spare, reason = _evaluate(live, estimate, reserve_gib, swap)
        if ok:
            _hold(lk, name)
            live[name] = {"gib": estimate if hold_gib is None else hold_gib, "pid": pid or os.getpid(), "at": int(time.time())}
            lk.write("reservations.json", live)
    return ok, spare, reason


def release(name, d=None):
    with Locked(d) as lk:
        r = lk.read("reservations.json")
        if r.pop(name, None) is not None:
            lk.write("reservations.json", r)
        fh = _HELD.pop(name, None)
        if fh:
            try:
                os.unlink(_held_path(lk, name))
            except OSError:
                pass
            fh.close()


def wait_for_admission(admit, wait_s, poll_s, sleep=time.sleep, clock=time.monotonic):
    """Call admit() -> (ok, spare, reason) until ok or wait_s has passed. Never waits longer.
    Returns (ok, spare, reason, waited seconds)."""
    t0 = clock()
    while True:
        ok, spare, reason = admit()
        waited = clock() - t0
        if ok or waited + poll_s > wait_s:
            return ok, spare, reason, waited
        sleep(poll_s)


def jobs(kind, spare_gib, n=None, load=None):
    """clamp(min(free cores, floor(spare / per-job GiB)), 1, nproc); cargo doc is always 1."""
    n = n or nproc()
    if kind == "doc":
        return 1
    load = load1() if load is None else load
    free_cores = int(n - min(load, n))
    per = PER_JOB_GIB.get(kind) or 2.0
    by_mem = int(max(spare_gib, 0) // per)
    return max(1, min(min(free_cores, by_mem), n))


def jobs_env(n, kind):
    """Environment caps for a step running with n jobs."""
    env = {"CARGO_BUILD_JOBS": str(n), "GOFLAGS": f"-p={n}", "MAKEFLAGS": f"-j{n}", "JEST_WORKERS": str(n),
           "WK_JOBS": str(n), "RUST_TEST_THREADS": str(n), "NEXTEST_TEST_THREADS": str(n),
           "NODE_TEST_CONCURRENCY": str(n), "CMAKE_BUILD_PARALLEL_LEVEL": str(n)}
    if kind == "doc":
        env["CARGO_BUILD_JOBS"] = "1"
    return env


def describe(argv):
    return " ".join(shlex.quote(a) for a in argv)
