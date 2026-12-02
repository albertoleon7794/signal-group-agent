#!/usr/bin/env python3
"""The dispatcher's state files: one registry of what this release can read and what it writes (B9.6).

Every JSON state file the dispatcher (and the supervisor, the push guard and the heartbeat) keeps carries a
schema version: `"_schema": N` at the top of a JSON object. A file without it is version 0 (every file written
before B9), so this module is safe to deploy on today's state: version 0 is read exactly as before.

Rules (expand/contract, docs/OPERATING.md "State file versions"):
  - `reads` is the inclusive range of versions this release can read; `writes` is the one it writes.
  - A release writes N only when the release before it can still read N: new keys are optional, nothing is
    renamed or removed in the same release. Dropping old fields (contract) happens one release later.
  - A file of a version outside `reads` is never read as if it were empty: accept() raises StateVersionError
    (not a ValueError, so the `except (OSError, ValueError)` fallbacks around the readers cannot swallow it and
    overwrite the file), and the dispatcher refuses to start on one (exit 78, startup()).
  - Migrations are expand-only and idempotent. A migration step marked lazy (a pure `_schema` stamp) is
    applied in memory on read and reaches the disk with the next ordinary write; any other step is persisted
    by migrate() after the dispatcher takes its lock, with each file copied first to
    <state dir>/state-backups/<epoch>/<root>/<path>.

Shapes:
  object  a JSON object of named fields: stamped with `_schema` once `writes` >= 1.
  map     a JSON object keyed by ids (PR keys, task ids, order ids): today's readers iterate every key, so the
          stamp can only be written by a release whose predecessor already skips it. This release reads
          and strips `_schema` (reads 0..1) and writes 0; the next release may write 1.
  task    a task or order file the dispatcher checks key by key (parse_task): reads 0..1, writes 0 (task.py,
          in the agent's sandbox, writes these too and is not part of this change).
  list    a JSON list (no room for a key): version 0 only; a later version would wrap it in an object.
  jsonl   an append-only log: version 0 only (a later version adds `_schema` per line, after one release
          that skips it).

Not registered (ephemeral request/answer channels, drained within a pass, or derived copies never read back):
tasks/events, tasks/*-requests, tasks/cancel*, tasks/fetch, tasks/status, tasks/revoke, tasks/claims-release*,
tasks/amend, tasks/notices, tasks/dispatcher-requests|results, tasks/ci-rerun[-results],
tasks/fixup-requests|results, the *.txt and *.md copies, runs/*.settings.json
(rendered per task), the build dirs. They are listed in UNVERSIONED so the inventory test knows them.

CLI (B9.7 --check and B9.8's gates call these):
  statefmt.py ranges                         this release's registry as JSON
  statefmt.py scan --state-dir D --data-dir A    the versions found on disk
  statefmt.py can-read --old-ranges F|legacy [--state-dir D --data-dir A]
                                             exit 0 when the old release can read the state as this release
                                             leaves it (the on-disk versions plus what this release writes)
  statefmt.py migrate [--dry-run] --state-dir D --data-dir A
"""

import fnmatch
import json
import os
import shutil
import subprocess
import sys
import time

KEY = "_schema"
REGISTRY_FORMAT = 1                 # the shape of `ranges` output, for an old release's caller
EXIT_UNKNOWN_VERSION = 78           # the dispatcher's exit status on an unreadable state version (EX_CONFIG)


class StateVersionError(RuntimeError):
    """A state file has a version this release cannot read. Deliberately not a ValueError."""

    def __init__(self, path, name, version, reads):
        self.path, self.name, self.version, self.reads = path, name, version, reads
        super().__init__(f"{path}: {name} is schema version {version!r}; this release reads "
                         f"{reads[0]} to {reads[1]} (a newer release wrote it: deploy that release or restore "
                         "the state from state-backups/)")


class Spec:
    __slots__ = ("name", "roots", "pattern", "shape", "reads", "writes", "legacy", "owner", "note")

    def __init__(self, name, roots, pattern, shape, reads, writes, legacy, owner, note):
        self.name, self.roots, self.pattern, self.shape = name, roots, pattern, shape
        self.reads, self.writes, self.legacy, self.owner, self.note = reads, writes, legacy, owner, note

    def as_dict(self):
        return {"roots": list(self.roots), "pattern": self.pattern, "shape": self.shape, "reads": list(self.reads),
                "writes": self.writes, "owner": self.owner}


# roots: "state" = SW_STATE_DIR (~/.local/state/signal-worker, host only); "data" = SIGNAL_AGENT_DATA (the
# agent's data dir; tasks/ is under it). `legacy` is the highest version a pre-statefmt release (e35cc43 and
# earlier) reads correctly: 1 where its readers only .get() named fields (checked by hand for this change),
# else 0. Ordered by nothing in particular; lookups prefer the longest pattern.
def _s(name, roots, pattern, shape, reads, writes, legacy, owner, note):
    return Spec(name, roots, pattern, shape, reads, writes, legacy, owner, note)


O, M, T, L, J = "object", "map", "task", "list", "jsonl"
SPECS = [
    # objects: stamped _schema 1 from this release (v1 = v0 + the stamp; old readers ignore the key)
    _s("status", ("state", "data"), "status.json", O, (0, 1), 1, 1, "dispatcher", "heartbeat (heartbeat.py)"),
    _s("dispatcher-run", ("state",), "dispatcher-run.json", O, (0, 1), 1, 1, "dispatcher", "the run record"),
    _s("stop-intent", ("state",), "stop-intent.json", O, (0, 1), 1, 1, "supervisor", "supervisor -> dispatcher"),
    _s("supervisor-state", ("state",), "supervisor-state.json", O, (0, 1), 1, 1, "supervisor", ""),
    _s("flow", ("state",), "flow.json", O, (0, 1), 1, 1, "dispatcher", "idle / held-idle meter"),
    _s("idle", ("state",), "idle.json", O, (0, 1), 1, 1, "dispatcher", "idle alarm state"),
    _s("tasks-idle", ("data",), "tasks/idle.json", O, (0, 1), 1, 1, "dispatcher", "The agent's idle copy"),
    _s("review-poll", ("state",), "review-poll.json", O, (0, 1), 1, 1, "dispatcher", "{last, prs}"),
    _s("digest", ("state",), "digest.json", O, (0, 1), 1, 1, "dispatcher", "{last}"),
    _s("cleanup", ("state",), "cleanup.json", O, (0, 1), 1, 1, "dispatcher", "{at}"),
    _s("claims-state", ("state",), "claims-state.json", O, (0, 1), 1, 1, "dispatcher", "{error, invalid, stale}"),
    _s("claim-hold", ("state",), "claim-holds/*.json", O, (0, 1), 1, 1, "dispatcher", "claimhold.save_hold"),
    _s("backlog", ("state",), "backlogs/*.json", O, (0, 1), 1, 1, "dispatcher", "backlogs, trains, segments"),
    _s("retry-entry", ("state",), "retry-queue/*.json", O, (0, 1), 1, 1, "dispatcher", "scheduled retries"),
    _s("job", ("state",), "runs/*.job.json", O, (0, 1), 1, 1, "dispatcher", "interrupts.save_job"),
    # B9.2: run records, the leader epoch and the handover (worker/runrec.py); new files, so v1 from the start
    _s("run", ("state",), "runs/*.run.json", O, (0, 1), 1, 1, "dispatcher", "runrec.save_run: adoption record"),
    _s("leader", ("state",), "leader.json", O, (0, 1), 1, 1, "dispatcher", "runrec.take_leadership: the epoch"),
    _s("handover", ("state",), "handover.json", O, (0, 1), 1, 1, "dispatcher", "runrec.write_handover"),
    # B9.4: wk-build units (worker/broker.py): the adoption record, and wkrun's exit record
    _s("build-unit", ("state",), "builds/*/*.build.json", O, (0, 1), 1, 1, "dispatcher", "broker: adoption record"),
    _s("build-exit", ("state",), "builds/*/*.exit.json", O, (0, 1), 0, 1, "wkrun", "worker/bin/wkrun"),
    # objects still written as 0 here: their writer lives outside the dispatcher
    _s("exit", ("state",), "runs/*.exit.json", O, (0, 1), 0, 1, "wkrun", "worker/bin/wkrun (stdlib only, stable)"),
    _s("claim-marker", ("state",), "runs/*.claim-hold.json", O, (0, 1), 0, 1, "hook", "push guard's marker"),
    # deploy 1201 (CI rerun and fix-up batches, merged in b9-int2): their writers (cirerun._save,
    # singlegrant.rule_since, task.py notify) don't stamp yet; every reader looks up named keys or skips non-dict
    # entries, so a stamped copy reads the same (A-int2-1)
    _s("ci-rerun", ("state",), "ci-rerun.json", O, (0, 1), 0, 1, "dispatcher", "cirerun.RerunState {pending, done}"),
    _s("grant-rules", ("state",), "grant-rules.json", O, (0, 1), 0, 1, "dispatcher", "singlegrant.rule_since"),
    _s("notify-delivered", ("data",), "tasks/notify-delivered.json", O, (0, 1), 0, 1, "agent",
       "task.py notify {ids, at}"),
    # maps: read and strip _schema now; written as 0 until the release after this one
    _s("grants", ("state",), "grants.json", M, (0, 1), 0, 0, "dispatcher", "standing approvals"),
    _s("superseded", ("state",), "superseded.json", M, (0, 1), 0, 0, "dispatcher", ""),
    _s("base-expect", ("state",), "base-expect.json", M, (0, 1), 0, 0, "dispatcher", ""),
    _s("signoff-repairs", ("state",), "signoff-repairs.json", M, (0, 1), 0, 0, "dispatcher", ""),
    _s("wip-noted", ("state",), "wip-noted.json", M, (0, 1), 0, 0, "dispatcher", ""),
    _s("lanes-noted", ("state",), "lanes-noted.json", M, (0, 1), 0, 0, "dispatcher", "A-67 LANE/AREA CAP"),
    _s("claim-start-noted", ("state",), "claim-start-noted.json", M, (0, 1), 0, 0, "dispatcher", ""),
    _s("claim-released", ("state",), "claim-released.json", M, (0, 1), 0, 0, "dispatcher", ""),
    _s("status-rate", ("state",), "status-rate.json", M, (0, 1), 0, 0, "dispatcher", ""),
    _s("retries", ("state",), "retries.json", M, (0, 1), 0, 0, "dispatcher", "housekeep.RetryBook"),
    _s("ci-reruns", ("state",), "ci-reruns.json", M, (0, 1), 0, 0, "dispatcher", "housekeep CI re-runs"),
    _s("ci-flake", ("state",), "ci-flake.json", M, (0, 1), 0, 0, "dispatcher", "cirerun.FlakeBook (deploy 1201)"),
    # task files: checked key by key (parse_task), also written by task.py in the sandbox
    _s("task-queued", ("data",), "tasks/queue/*.json", T, (0, 1), 0, 0, "agent", "task.py and the dispatcher"),
    _s("task-running", ("data",), "tasks/running/*.json", T, (0, 1), 0, 0, "dispatcher", ""),
    _s("task-done", ("data",), "tasks/done/*.json", T, (0, 1), 0, 0, "dispatcher", ""),
    # lists and logs: version 0 only
    _s("fetch-rate", ("state",), "fetch-rate.json", L, (0, 0), 0, 0, "dispatcher", "hostreq.rate_ok"),
    _s("ledger", ("state",), "ledger.jsonl", J, (0, 0), 0, 0, "dispatcher", ""),
    _s("actions", ("state",), "actions.jsonl", J, (0, 0), 0, 0, "dispatcher", ""),
    _s("supervisor-log", ("state",), "supervisor.jsonl", J, (0, 0), 0, 0, "supervisor", ""),
    _s("created", ("state",), "runs/*.created.jsonl", J, (0, 0), 0, 0, "hook", "the deletion guard's ledger"),
    # B8: the v2 metrics ledger. Its `v: 2` is the event envelope's field, not a `_schema` stamp, so the file is
    # version 0 like every JSONL log (A-B9.6-2, A-B8-1); rotated copies metrics.jsonl.1..6 are read the same way
    _s("metrics", ("state",), "metrics.jsonl", J, (0, 0), 0, 0, "dispatcher", "worker/metrics.py (B8)"),
    _s("metrics-rotated", ("state",), "metrics.jsonl.*", J, (0, 0), 0, 0, "dispatcher", "worker/metrics.py rotation"),
    _s("deploys", ("state",), "deploys.jsonl", J, (0, 0), 0, 0, "worker-deploy", "tools/workerdeploy.py; read by B8"),
]
BY_NAME = {s.name: s for s in SPECS}
_ORDERED = sorted(SPECS, key=lambda s: -len(s.pattern.split("/")))

# Files the dispatcher writes that are deliberately not versioned (see the module docstring).
UNVERSIONED = ("dispatch.lock", "gh-empty", "claims-last.md", "state-backups", "runs/*.settings.json",
               "tasks/events/*.json", "tasks/*-requests/*", "tasks/cancel/*", "tasks/cancel-results/*",
               "tasks/fetch/*", "tasks/status/*", "tasks/revoke/*", "tasks/claims-release/*",
               "tasks/claims-release-results/*", "tasks/amend/*", "tasks/notices/*", "tasks/backlog-cancel/*",
               "tasks/dispatcher-requests/*", "tasks/dispatcher-results/*",
               "tasks/ci-rerun/*", "tasks/ci-rerun-results/*", "tasks/fixup-requests/*", "tasks/fixup-results/*", "tasks/*.txt", "tasks/done/*.md",
               "tasks/rejected/*", "tasks/logs/*", "tasks/digests/*", "worker.log", "config.applied", "config.json",
               "metrics-gh/*")   # B8: the report's read-only GitHub cache (rebuilt by --gh)

# Expand migrations: MIGRATIONS[name][from_version] = (to_version, fn, lazy). fn(obj) -> obj (without _schema),
# idempotent. A lazy step changes nothing but the stamp, so it is applied on read and never forces a rewrite.
MIGRATIONS = {}


def _identity(o):
    return o


for _sp in SPECS:
    if _sp.writes >= 1:
        MIGRATIONS.setdefault(_sp.name, {})[0] = (1, _identity, True)


# ------------------------------------------------------------------------------------------ lookups

def spec_for(path):
    """The Spec whose pattern matches the end of `path` (component by component), or None."""
    parts = os.path.normpath(str(path)).split(os.sep)
    for s in _ORDERED:
        pat = s.pattern.split("/")
        if len(parts) >= len(pat) and all(fnmatch.fnmatchcase(a, b) for a, b in zip(parts[-len(pat):], pat)):
            return s
    return None


def version_of(obj, shape="object"):
    """The schema version of a parsed file: `_schema` of an object (0 when absent), 0 for a list; None for a
    malformed stamp (a bool, a negative number or not an int)."""
    if isinstance(obj, dict):
        v = obj.get(KEY, 0)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            return None
        return v
    return 0


def _chain(spec, v):
    """[(from, to, fn, lazy)]: the migration steps from version v up to the version this release writes."""
    steps, chain = [], MIGRATIONS.get(spec.name, {})
    while v in chain and v < spec.writes:
        to, fn, lazy = chain[v]
        steps.append((v, to, fn, lazy))
        v = to
    return steps


def _upgrade(spec, obj, v):
    """Apply _chain(spec, v) to obj. Returns (obj, version reached)."""
    for _a, to, fn, _lz in _chain(spec, v):
        obj, v = fn(obj), to
    return obj, v


def accept(path, obj, spec=None):
    """Check a parsed state file against the registry and return what the callers expect: the object
    without `_schema`, migrated in memory to the version this release writes. Unregistered paths and
    values of an unexpected type pass through unchanged (the callers already handle those)."""
    spec = spec or spec_for(path)
    if spec is None or not isinstance(obj, (dict, list)):
        return obj
    v = version_of(obj)
    if v is None or not (spec.reads[0] <= v <= spec.reads[1]):
        raise StateVersionError(path, spec.name, obj.get(KEY) if isinstance(obj, dict) else v, spec.reads)
    if isinstance(obj, dict):
        if KEY in obj:
            obj = {k: x for k, x in obj.items() if k != KEY}
        obj, _v = _upgrade(spec, obj, v)
    return obj


def stamp(path, obj, spec=None):
    """The object as this release writes it: `_schema` first when the file's write version is >= 1."""
    spec = spec or spec_for(path)
    if spec is None or spec.writes < 1 or not isinstance(obj, dict):
        return obj
    out = {KEY: spec.writes}
    out.update((k, x) for k, x in obj.items() if k != KEY)
    return out


def load(path, default=None):
    """Read, check and accept() one JSON state file; `default` when it is missing or not JSON."""
    try:
        with open(path, encoding="utf-8") as fh:
            obj = json.load(fh)
    except (OSError, ValueError):
        return default
    return accept(path, obj)


def write_atomic(path, obj, mode=0o640, indent=None):
    """stamp() and write `obj` to `path` atomically (a temp file in the same dir, then rename)."""
    os.makedirs(os.path.dirname(path) or ".", mode=0o750, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.statefmt.tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w", encoding="utf-8") as fh:
        json.dump(stamp(path, obj), fh, indent=indent)
        if indent is not None:
            fh.write("\n")
    os.replace(tmp, path)


# ------------------------------------------------------------------------------------------ the registry

def ranges():
    """This release's registry: {"registry": N, "files": {name: {reads, writes, ...}}}."""
    return {"registry": REGISTRY_FORMAT, "files": {s.name: s.as_dict() for s in SPECS}}


def writes_map():
    return {s.name: s.writes for s in SPECS}


LEGACY = "legacy"


def legacy_ranges():
    """What a release without statefmt.py (e35cc43 and earlier) reads: version 0, plus the `_schema` stamp on
    the object files whose readers only .get() named fields."""
    return {"registry": 0, "files": {s.name: {"reads": [0, s.legacy]} for s in SPECS}}


def release_ranges(release_dir, timeout=30):
    """The read ranges of the release checked out at `release_dir`: its own `statefmt.py ranges` (run with
    this interpreter, isolated), or legacy_ranges() when it has no statefmt.py. Raises RuntimeError when the
    release has one that fails."""
    p = os.path.join(release_dir, "worker", "statefmt.py")
    if not os.path.isfile(p):
        return legacy_ranges()
    r = subprocess.run([sys.executable, "-I", p, "ranges"], capture_output=True, text=True, timeout=timeout,
                       cwd=os.path.dirname(p))
    if r.returncode != 0:
        raise RuntimeError(f"{p} ranges failed ({r.returncode}): {(r.stderr or r.stdout).strip()[:300]}")
    return json.loads(r.stdout)


# ------------------------------------------------------------------------------------------ scanning

def _roots(state_dir=None, data_dir=None):
    return {k: v for k, v in (("state", state_dir), ("data", data_dir)) if v}


def files(spec, roots):
    """[(root name, absolute path)] of the files on disk for `spec` (no symlinks followed out)."""
    out = []
    for r in spec.roots:
        base = roots.get(r)
        if not base:
            continue
        pat = spec.pattern.split("/")
        d = os.path.join(base, *pat[:-1])
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            p = os.path.join(d, n)
            if fnmatch.fnmatchcase(n, pat[-1]) and not n.startswith(".") and os.path.isfile(p) \
                    and not os.path.islink(p) and spec_for(p) is spec:
                out.append((r, p))
    return out


def file_version(spec, path):
    """The version of one file on disk: None when it is missing or not JSON (callers treat those as the
    readers do: absent), "bad" for a malformed stamp."""
    try:
        with open(path, encoding="utf-8") as fh:
            if spec.shape == J:
                line = fh.readline()
                obj = json.loads(line) if line.strip() else {}
            else:
                obj = json.load(fh)
    except (OSError, ValueError):
        return None
    v = version_of(obj)
    return "bad" if v is None else v


def scan(state_dir=None, data_dir=None):
    """{name: sorted list of versions found} for every registered file present; "bad" marks a malformed
    stamp. Names with no file on disk are left out."""
    roots, out = _roots(state_dir, data_dir), {}
    for s in SPECS:
        found = set()
        for _r, p in files(s, roots):
            v = file_version(s, p)
            if v is not None:
                found.add(v)
        if found:
            out[s.name] = sorted(found, key=lambda x: (isinstance(x, str), x))
    return out


def unreadable(state_dir=None, data_dir=None, ranges_doc=None, skip_owners=()):
    """[(path, name, version)] of the files whose version is outside the read range (this release's, or the
    given ranges document's), leaving out the files of the owners in `skip_owners`."""
    rd = (ranges_doc or ranges())["files"]
    roots, bad = _roots(state_dir, data_dir), []
    for s in SPECS:
        if s.owner in skip_owners:
            continue
        lo, hi = (rd.get(s.name) or {}).get("reads") or s.reads
        for _r, p in files(s, roots):
            v = file_version(s, p)
            if v is not None and (v == "bad" or not lo <= v <= hi):
                bad.append((p, s.name, v))
    return bad


def as_written(found, writes=None):
    """The versions the state will hold once this release has run: what is on disk plus what it writes."""
    writes = writes_map() if writes is None else writes
    out = {k: set(v if isinstance(v, (list, tuple, set)) else [v]) for k, v in (found or {}).items()}
    for k, w in writes.items():
        out.setdefault(k, set()).add(w)
    return {k: sorted(v, key=lambda x: (isinstance(x, str), x)) for k, v in out.items()}


def can_read(old_release_version, state):
    """Can the old release read `state`? (B9.8's G4 rollback gate and G2's refusal both call this.)

    old_release_version: the old release's read ranges, as its `statefmt.py ranges` prints them (a dict with
      "files", or the bare {name: {"reads": [lo, hi]}} map), or "legacy"/None for a release without statefmt.
      release_ranges(dir) gives either from a release directory.
    state: {name: version or list of versions}: scan() of the live state, as_written(scan()) for the state as
      this release leaves it, or writes_map() alone.
    Returns (ok, problems): ok is False when any version present is outside the old release's read range or
    a stamp is malformed. A file the old release has never heard of is fine (it never opens it); it is listed
    in problems as a note prefixed "note:" without failing.
    """
    old = old_release_version
    if old is None or old == LEGACY:
        old = legacy_ranges()
    rd = old.get("files", old) if isinstance(old, dict) else {}
    problems, ok = [], True
    for name in sorted(state or {}):
        vs = state[name]
        vs = vs if isinstance(vs, (list, tuple, set)) else [vs]
        r = (rd.get(name) or {}).get("reads")
        if r is None:
            problems.append(f"note: {name} is unknown to the old release (it does not read it)")
            continue
        lo, hi = int(r[0]), int(r[1])
        for v in vs:
            if v == "bad" or not isinstance(v, int) or isinstance(v, bool):
                ok = False
                problems.append(f"{name}: malformed _schema ({v!r})")
            elif not lo <= v <= hi:
                ok = False
                problems.append(f"{name}: version {v} is outside the old release's read range {lo}..{hi}")
    return ok, problems


# ------------------------------------------------------------------------------------------ migrations

def plan(state_dir=None, data_dir=None, include_lazy=False):
    """[(path, name, from, to)] of the persisted migrations this release would run (lazy ones only when
    include_lazy). Files owned by another process (the supervisor, the push guard, the agent) are left out:
    their writers migrate them."""
    roots, out = _roots(state_dir, data_dir), []
    for s in SPECS:
        if s.owner != "dispatcher" or s.shape == J:
            continue
        for _r, p in files(s, roots):
            v = file_version(s, p)
            if not isinstance(v, int) or v >= s.writes:
                continue
            steps = _chain(s, v)
            if steps and (include_lazy or not all(st[3] for st in steps)):
                out.append((p, s.name, v, steps[-1][1]))
    return out


def migrate(state_dir, data_dir=None, dry_run=False, log=None, include_lazy=False, now=None):
    """Run the planned expand migrations: copy every file to <state_dir>/state-backups/<epoch>/<root>/<rel>
    first, then rewrite each at the version this release writes. Idempotent: a second run plans nothing.
    Returns (plan, backup dir or None). Raises StateVersionError on a state file it cannot read; the agent's
    queued task files are left to parse_task, which rejects such a task on its own."""
    bad = unreadable(state_dir, data_dir, skip_owners=("agent",))
    if bad:
        p, name, v = bad[0]
        raise StateVersionError(p, name, v, BY_NAME[name].reads)
    todo = plan(state_dir, data_dir, include_lazy=include_lazy)
    if dry_run or not todo:
        for p, name, a, b in todo:
            log and log("migrate-planned", file=p, name=name, frm=a, to=b)
        return todo, None
    epoch = int(time.time() if now is None else now)
    bdir = os.path.join(state_dir, "state-backups", str(epoch))
    roots = _roots(state_dir, data_dir)
    for p, name, _a, _b in todo:
        root = next(r for r in BY_NAME[name].roots if roots.get(r) and
                    os.path.commonpath([os.path.abspath(roots[r]), os.path.abspath(p)]) == os.path.abspath(roots[r]))
        dst = os.path.join(bdir, root, os.path.relpath(p, roots[root]))
        os.makedirs(os.path.dirname(dst), mode=0o750, exist_ok=True)
        shutil.copy2(p, dst)
    for p, name, a, b in todo:
        s = BY_NAME[name]
        with open(p, encoding="utf-8") as fh:
            obj = json.load(fh)
        obj = accept(p, obj, s)
        mode = os.stat(p).st_mode & 0o777
        write_atomic(p, obj, mode=mode, indent=1)
        if log:
            log("migrate", file=p, name=name, frm=a, to=b, backup=bdir)
    return todo, bdir


def startup(state_dir, data_dir=None, log=None):
    """The dispatcher's start check, after it holds dispatch.lock: refuse (StateVersionError) on any file this
    release cannot read, then run the persisted migrations. Returns the migrations run."""
    todo, _b = migrate(state_dir, data_dir, log=log)
    return todo


# ------------------------------------------------------------------------------------------ CLI

def _main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="The dispatcher's state-file registry (B9.6).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ranges", help="this release's registry as JSON")
    for name in ("scan", "can-read", "migrate"):
        p = sub.add_parser(name)
        p.add_argument("--state-dir", default=os.path.expanduser(os.environ.get("SW_STATE_DIR")
                                                                 or "~/.local/state/signal-worker"))
        home = os.path.normpath(os.path.expanduser(os.environ.get("SIGNAL_AGENT_HOME") or "~/.signal-agent"))
        p.add_argument("--data-dir", default=os.path.expanduser(os.environ.get("SIGNAL_AGENT_DATA") or home + "-data"))
        if name == "can-read":
            p.add_argument("--old-ranges", required=True, help="a JSON file from the old release, or 'legacy'")
            p.add_argument("--on-disk-only", action="store_true", help="ignore what this release would write")
        if name == "migrate":
            p.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "ranges":
        print(json.dumps(ranges(), indent=1, sort_keys=True))
        return 0
    if a.cmd == "scan":
        print(json.dumps({"found": scan(a.state_dir, a.data_dir),
                          "unreadable": [list(x) for x in unreadable(a.state_dir, a.data_dir)]}, indent=1))
        return 0
    if a.cmd == "can-read":
        if a.old_ranges == LEGACY:
            old = LEGACY
        else:
            with open(a.old_ranges, encoding="utf-8") as fh:
                old = json.load(fh)
        found = scan(a.state_dir, a.data_dir)
        ok, problems = can_read(old, found if a.on_disk_only else as_written(found))
        for line in problems:
            print(line)
        print("ok" if ok else "REFUSED: the old release cannot read this state")
        return 0 if ok else 1
    try:
        todo, bdir = migrate(a.state_dir, a.data_dir, dry_run=a.dry_run)
    except StateVersionError as e:
        print(str(e), file=sys.stderr)
        return EXIT_UNKNOWN_VERSION
    for p, name, x, y in todo:
        print(f"migrate {p} ({name}) v{x}->v{y}" + (" (dry run)" if a.dry_run else ""))
    if bdir:
        print(f"backup: {bdir}")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
