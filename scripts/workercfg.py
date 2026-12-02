"""The "worker" block of config.json: which repos the development worker may work on, and
its limits. Pure parsing, no side effects and no import of agentcfg, so install.sh --check,
the Signal agent's task.py and the host-side dispatcher (worker/dispatch.py) share one reading.

  "worker": {
    "level": "off",               # the one switch (README: Guardrail levels): off (default), local, pr, upkeep,
                                  # merge, merge-auto. A missing block or level means off: nothing is queued.
                                  # The keys below can only narrow what the level allows
    "repos_root": "/home/you/worker-repos",  # the folder all worker repos live under (default ~/worker-repos)
    "repos": {},                  # an explicit map {"name": "<repos_root>/<repo>"}, or "auto" (every git repo under
                                  # repos_root, top level and one below, named by its path relative to it); default none
    "max_age_hours": 24,          # an owner request older than this is not dispatched
    "timeout_minutes": 480,       # one worker run (a track of several parts fits); told to wrap up 15 min
                                  # before, then killed
    "reserve_gib": 8,             # memory kept free for others (respolicy: the start gate, wk-heavy)
    "gate_wait_minutes": 30,      # how long a task waits for the machine before it is requeued
    "allow_push": false,          # pushing worker/* branches and gh pr create (merging is never allowed); true from level pr
    "allowed_domains": [...],     # the worker sandbox's network allowlist (default: DEFAULT_DOMAINS)
    "extra_domains": [...],       # added to allowed_domains, so the allowlist grows without a code change
    "builder_host": null,         # the ssh host wk-build runs checks on (remote-check); null (default) or ""
                                  # keeps wk-build off (the worker then uses wk-heavy only)
    "max_parallel": 3,            # worker tasks at once (1 to 3), for independent work only: never two
                                  # on the same PR or branch, and stacked backlog parts stay in order
    "default_model": "opus",      # the model a task runs on unless it names one (task.py --model, or a
                                  # backlog part's --model): an alias from MODELS
    "fork_fallback": false,       # without push access to a repo's origin: false (default) fails the task
                                  # before the run; true, or a list of repo names, pushes to the owner's fork
    "stop_wrapup_minutes": 3,     # on the dispatcher's first Ctrl-C/SIGTERM, how long each running worker
                                  # gets to commit, push and report before it is stopped
    "stall_minutes": 20,          # a running worker with no output for this long is stalled: TASK STALLED
                                  # for the agent, and a reason the supervisor accepts for a restart (5 to 1440)
    "wip_cap": 5,                 # no new part that would open a NEW worker/ PR in a repo that already has this
                                  # many open worker/ PRs by the worker (WIP CAP event; passes on existing PRs are
                                  # never held); 0 turns the cap off (0 to 50)
    "claims_file": null,           # advisory, off unless set. claims.md (scripts/claims.py): a task or part whose changes touch files
                                  # another session claimed is held (CLAIM HOLD) until the claim goes, its
                                  # landing PR merges or the owner 👍s; null turns the claims checks off
    "branch_prefix": "worker/",   # the prefix of the branches the worker makes (scripts/branchprefix.py: one lowercase word and a slash)
    "claims_owner": "worker",     # the owner token in claims.md whose own claims never hold the worker (a token [a-z0-9-]+)
    "stale_part_hours": 12,       # an order approved more than this many hours before it runs is also held
                                  # over files an open PR by anyone already changes (C3; 0 = off, at most 720)
    "merge_upkeep_repos": [],     # repos without native stacked PRs: a stacked PR there is kept current
                                  # by merging its base (signed, signed-off merge commit); everywhere else
                                  # (the default) the upkeep restacks it (rebase --signoff, lease push)
    "merge_repos": [],            # repos where the DISPATCHER (never the worker) may merge the worker's own
                                  # green worker/ PRs on an approved --merge order (worker/merging.py); default none
    "default_base": {},           # {"repo": "branch"}: the base of a new PR when the order sets none
                                  # (e.g. {"example-wallet": "feat/example-base"}); an order whose text
                                  # names another base is refused
    "merge_clearance": {},        # {"repo": {"reviewers": ["login", ...], "verdict": "CLEARED"}}: in such a
                                  # repo the dispatcher merges or enqueues only a PR with a formal review by
                                  # one of those reviewers whose first line is exactly "<verdict> at <head sha>"
                                  # (or a sha with the same tree) and no later CHANGES/NOT CLEARED from them,
                                  # unless the approved order says --no-seam. No default reviewers.
    "auto_enqueue": false,        # true: within a live segment approval, the dispatcher enqueues the
                                  # segment's own green (and cleared) PRs into a merge queue without a new
                                  # order (each one a segment action; daily digest; stop revokes)
    "segment_max_actions": 20,    # a backlog/track 👍 is also a standing segment approval: at most this
    "segment_hours": 72,          # many follow-up actions on its own PRs, for this many hours after the 👍
    "builder_wake": null,         # wake the builder when wk-build finds it off (worker/wake.py): {"mac",
                                  # "broadcast", "port"} (Wake-on-LAN) or {"command": [argv]}, plus
                                  # "wait_seconds" (default 180, <= 900) and "poll_seconds"; never suspends it
    "retry": {"enabled": true, "retry_delay_minutes": 5, "usage_resume_minutes": 60,
              "usage_resume_max_hours": 12},
                                  # one automatic retry (builder 65/69, network) and one resume after a usage
                                  # limit per order (worker/housekeep.py); enabled false turns both off
    "ci_rerun_max": 2,            # gh run rerun --failed on our worker/ PRs, per head sha (0 to 2; 0 = off),
                                  # after a worker push and by the upkeep poll's flake retry together
    "ci_flake_patterns": [...],   # the upkeep poll re-runs a failed run on a granted worker/ PR's current head
                                  # once when its failed step's log matches one of these (literal, any case,
                                  # not inside a longer word or number; worker/cirerun.py); [] = off. Default
                                  # FLAKE_PATTERNS
    "rerun_repos": [],            # repos where task.py submit --rerun-failed <run id> may re-run a failed run
                                  # of the worker's own open worker/ PR (host side, capped); default none
    "cleanup_merged": true,       # delete merged worker/ branches whose head is on the base, and the worker's
                                  # own stale worktrees (host side, every cleanup_hours = 6)
    "fetch_hosts": [...],         # hosts task.py fetch may name (worker/hostreq.py; default DEFAULT_FETCH_HOSTS
                                  # there); exact names or *.example.org
    "fetch_dir": null,            # default <notes dir>/fetched, where  # where fetched pages are saved for the agent to read
    "secret_allowlist": [],       # reviewed rules for test fixtures the secret scan may let through:
                                  # [{"name", "paths": [globs], "pattern": regex on the added line, "why"}];
                                  # only high-entropy assignments, never token shapes or key blocks (default none)
    "owner_login": "",            # the GitHub login whose own non-worker/ PRs a fix-up may enqueue (D2); no default,
                                  # unset = `fixup enqueue` refuses (fail closed)
    "lane_wip_cap": 2,            # A-67 (worker/lanes.py): at most this many open slices (backlog parts running,
                                  # or done with an open worker/ PR) per lane of a parallel map; a new part in a
                                  # full lane waits (LANE CAP). 0 = off (0 to 50)
    "area_wait_cap": 2,           # A-67: at most this many of our open T1/T2 PRs per area not cleared at their
                                  # head; a new T1/T2 part in that area waits (AREA CAP). 0 = off (0 to 50)
    "seam_tier": {"enabled": false, "areas_file": ".github/seams/areas.yml",
                  "register_file": ".github/seams/register.yml", "mode": "report", "repos": []}
                                  # A-66 (scripts/seamtier.py): when enabled, the worker runs wk-tier before
                                  # its first push and puts the tier in the PR body, and the dispatcher adds a
                                  # "seam tier" line to the result. Report only ("mode" is only "report"):
                                  # nothing is labelled, posted or held. A relative file is read from the repo
                                  # at the merge base, an absolute one from the host; "repos": [] = every repo
  }

A missing block, a missing "level" or a missing "repos" means off / no repos. An entry that does not validate is dropped
and reported; it never widens anything. Discovery (discover()) reads the work_dir tree, and is
shared with session/launch.sh, which names the same repos as git safe.directory entries.
"""
import os, re, sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))   # branchprefix.py lives beside this file
import branchprefix  # noqa: E402

WORK_DIR = os.path.normpath(os.environ.get("SAS_WORK_DIR") or os.path.join(os.path.expanduser("~"), "worker-repos"))

# Guardrail levels, most to least restrictive. Each includes everything below it in this list.
LEVELS = ("off", "local", "pr", "upkeep", "merge", "merge-auto")
# The lowest level at which a capability key may be beyond its off value (an explicit key above its level is a
# problem, never a widening), and the value the level implies when the key is not given.
CAPABILITY_MIN = {"repos": "local", "allow_push": "pr", "fork_fallback": "pr", "ci_rerun_max": "pr",
                  "auto_review_passes": "pr", "rerun_repos": "upkeep", "cleanup_merged": "upkeep",
                  "merge_repos": "merge", "auto_enqueue": "merge-auto"}

DEFAULT_DOMAINS = [
    # GitHub, including release downloads (github.com/.../releases/download redirects to these:
    # the prebuilt askar, anoncreds and indy-vdr libraries example-wallet's install scripts fetch)
    "github.com", "api.github.com", "codeload.github.com", "objects.githubusercontent.com",
    "raw.githubusercontent.com", "release-assets.githubusercontent.com",
    # Rust: crates (sparse index) and rustup toolchains pinned by rust-toolchain.toml
    "crates.io", "index.crates.io", "static.crates.io", "static.rust-lang.org",
    # Node: registries, Yarn Berry itself (corepack downloads the packageManager version from
    # repo.yarnpkg.com), and Node headers/binaries (node-gyp, corepack)
    "registry.npmjs.org", "registry.yarnpkg.com", "repo.yarnpkg.com", "nodejs.org",
    # Python
    "pypi.org", "files.pythonhosted.org",
    # Android/Gradle (React Native app builds): the wrapper, google(), mavenCentral(), plugins, jitpack
    "services.gradle.org", "downloads.gradle.org", "plugins.gradle.org", "plugins-artifacts.gradle.org",
    "dl.google.com", "maven.google.com", "repo.maven.apache.org", "repo1.maven.org", "www.jitpack.io",
    "jitpack.io",
] + [
    # GitHub Actions logs (gh run view --log / --log-failed): the API redirects run logs to
    # results-receiver.actions.githubusercontent.com and job logs to productionresultssa<N>.blob.core.windows.net.
    # The storage accounts are GitHub's own, as `gh api meta` lists them (domains.actions_inbound: 0-19,
    # 30-49, 100-199); never *.blob.core.windows.net, which is any Azure customer's storage.
    "*.actions.githubusercontent.com",
] + [f"productionresultssa{n}.blob.core.windows.net" for n in (*range(0, 20), *range(30, 50), *range(100, 200))]
DEFAULTS = {"max_age_hours": 24.0, "timeout_minutes": 480.0, "allow_push": False, "reserve_gib": 8.0,
            "gate_wait_minutes": 30.0, "builder_host": None,
            "max_parallel": 3, "default_model": "opus", "fork_fallback": False, "stop_wrapup_minutes": 3.0,
            "stall_minutes": 20.0, "wip_cap": 5, "claims_file": None, "claims_owner": "worker", "branch_prefix": branchprefix.DEFAULT_PREFIX,
            "stale_part_hours": 12.0, "secret_allowlist": [], "owner_login": "",
            "lane_wip_cap": 2, "area_wait_cap": 2,
            "merge_upkeep_repos": [], "merge_repos": [], "default_base": {}, "merge_clearance": {},
            "auto_enqueue": False, "segment_max_actions": 20,
            "segment_hours": 72.0, "builder_wake": None, "ci_rerun_max": 0, "cleanup_merged": False, "auto_review_passes": False,
            "level": "off", "enabled": False, "repos_root": None, "fetch_dir": None,
            "ci_flake_patterns": ["jwt:expired", "Failed to download", "ETIMEDOUT", "ECONNRESET", "503"],
            "rerun_repos": [],
            "seam_tier": {"enabled": False, "areas_file": ".github/seams/areas.yml",
                          "register_file": ".github/seams/register.yml", "mode": "report", "repos": [], "side": "ours"},
            "retry": {"enabled": True, "retry_delay_minutes": 5.0, "usage_resume_minutes": 60.0,
                      "usage_resume_max_hours": 12.0}}
RETRY_KEYS = {"enabled", "retry_delay_minutes", "usage_resume_minutes", "usage_resume_max_hours"}
# The models a task may name: alias -> the claude CLI's --model value. Only these are accepted, in
# config, in task.py and in a backlog part, so a task file cannot pass an arbitrary --model string.
MODELS = {"opus": "opus", "sonnet": "sonnet"}
MAX_PARALLEL = 3
KEYS = {"level", "repos_root", "auto_review_passes", "repos", "max_age_hours", "timeout_minutes", "allow_push", "allowed_domains", "extra_domains",
        "reserve_gib", "gate_wait_minutes", "builder_host", "max_parallel", "default_model", "fork_fallback",
        "stop_wrapup_minutes", "merge_upkeep_repos", "merge_repos", "default_base", "segment_max_actions",
        "segment_hours", "builder_wake", "retry", "ci_rerun_max", "cleanup_merged", "fetch_hosts", "fetch_dir",
        "merge_clearance", "auto_enqueue", "stall_minutes", "wip_cap", "claims_file", "claims_owner", "branch_prefix", "stale_part_hours",
        "ci_flake_patterns", "rerun_repos", "secret_allowlist", "owner_login", "seam_tier",
        "lane_wip_cap", "area_wait_cap"}
SEAM_TIER_KEYS = {"enabled", "areas_file", "register_file", "mode", "repos", "side"}
SEAM_TIER_DEFAULT = DEFAULTS["seam_tier"]
FLAKE_PATTERNS = list(DEFAULTS["ci_flake_patterns"])
FLAKE_PATTERNS_MAX = 20
FLAKE_PATTERN_LEN = (2, 100)
HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")   # an ssh host name or ~/.ssh/config alias

# A queued task file, as task.py writes it: exactly these keys (note, pr, branch, base, base_commit
# optional; at most one of pr and branch; base only for a new branch; exactly one of owner_ts and
# approved_msg, or neither for a review pass: review_pass true with pr and nothing else), named <id>.json.
TASK_ID = re.compile(r"^T[0-9]{14}-[0-9a-f]{6}$")
BACKLOG_ID = re.compile(r"^B[0-9]{14}-[0-9a-f]{6}$")
TASK_KEYS = {"id", "owner_ts", "approved_msg", "repo", "note", "submitted_at", "pr", "branch", "base", "base_commit",
             "review_pass", "merge_pass", "restack_pass", "onto", "model", "after_prs", "base_pr", "retarget", "close",
             "prs", "merge", "segment", "ready", "tip_merge", "reland", "by", "reopen", "review_prs", "no_seam",
             "tier"}
TASK_TIERS = ("T0", "T1", "T2")    # tier: the seam tier (A-66) the dispatcher computed for the task's branch
# prs: a multi-PR order (one task per PR, in sequence); merge: the dispatcher merges (host side, never the
# worker); segment: an order under a backlog's standing segment approval (no new 👍) with merge, ready,
# tip_merge (and pr) or reland (a part number); by: the train or segment a queued tip merge runs under;
# no_seam: a merge order whose approved text says --no-seam (no clearance needed in a merge_clearance repo).
PRS_MAX = 10                      # PRs one multi-PR order or merge train may list
REVIEW_PRS_MAX = 5                # PRs a task may post comment-only reviews on (--review-prs N,M)
AFTER_MAX = 10                    # PRs a task may wait for (--after-pr N,M)
# A base branch for a new PR (task.py --base): a plain branch name, at most six levels, no "..", no
# "@{", no leading "-" or ".", no ".lock" or "." at the end, no "HEAD".
BASE_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}(/[A-Za-z0-9][A-Za-z0-9._-]{0,99}){0,5}$")
SHA = re.compile(r"^([0-9a-f]{40}|[0-9a-f]{64})$")
# A branch a task may continue: one the worker made (the configured branch prefix), a safe git ref name.
BRANCH_TAIL = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}(/[A-Za-z0-9][A-Za-z0-9._-]{0,99})*$"
PR_MAX = 10_000_000
AMEND_MAX = 20                    # amendments per task
AMEND_NAME = re.compile(r"^([1-9][0-9]{0,2})\.md$")
TASK_REQUIRED = {"id", "repo"}             # plus exactly one of owner_ts and approved_msg
NOTE_MAX = 4000
TASK_FILE_MAX = 16384

# A repo name: its path relative to work_dir, one or two components, each starting with a letter or
# digit (so never "..", "." or a hidden directory). Absolute paths cannot match.
_PART = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
REPO_NAME = re.compile(rf"^{_PART}(/{_PART})?$")
DOMAIN = re.compile(r"^(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def valid_branch(b):
    return isinstance(b, str) and bool(re.match("^" + branchprefix.ref_pattern() + BRANCH_TAIL, b)) and ".." not in b and not b.endswith((".lock", "."))


def valid_base(b):
    return isinstance(b, str) and bool(BASE_BRANCH.match(b)) and ".." not in b and b != "HEAD" \
        and not b.endswith((".lock", ".")) and not any(part.endswith(".lock") for part in b.split("/"))


def valid_sha(s):
    return isinstance(s, str) and bool(SHA.match(s))


def valid_pr(n):
    return isinstance(n, int) and not isinstance(n, bool) and 0 < n < PR_MAX


def valid_model(m):
    return isinstance(m, str) and m in MODELS


def valid_after(prs):
    """--after-pr: 1 to AFTER_MAX distinct pull request numbers."""
    return isinstance(prs, list) and 0 < len(prs) <= AFTER_MAX and all(valid_pr(n) for n in prs) \
        and len(set(prs)) == len(prs)


def valid_prs(prs):
    """A multi-PR order's or merge train's PRs: 1 to PRS_MAX distinct pull request numbers, in order."""
    return isinstance(prs, list) and 0 < len(prs) <= PRS_MAX and all(valid_pr(n) for n in prs) \
        and len(set(prs)) == len(prs)


GH_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
VERDICT = re.compile(r"^[A-Z][A-Z]{1,30}$")


def clearance_rule(r):
    """(rule, None) for a valid worker.merge_clearance entry, else (None, why). reviewers: 1 to 10 GitHub
    logins (no default: a rule without them is a problem, never "anyone"); verdict: one upper-case word,
    default CLEARED (so the first line must be exactly "CLEARED at <sha>")."""
    if not isinstance(r, dict) or set(r) - {"reviewers", "verdict"}:
        return None, "must be an object with reviewers (and optionally verdict)"
    revs = r.get("reviewers")
    if not isinstance(revs, list) or not 1 <= len(revs) <= 10 or \
            not all(isinstance(x, str) and GH_LOGIN.match(x) for x in revs):
        return None, "reviewers must be a list of 1 to 10 GitHub logins"
    verdict = r.get("verdict", "CLEARED")
    if not isinstance(verdict, str) or not VERDICT.match(verdict):
        return None, "verdict must be one upper-case word (default CLEARED)"
    return {"reviewers": sorted(set(revs), key=str.lower), "verdict": verdict}, None


def default_base(w, repo):
    """worker.default_base's branch for `repo`, or None."""
    b = ((w or {}).get("default_base") or {}).get(repo)
    return b if valid_base(b) else None


def parse_pr_list(text):
    """'12,34' or '#12, #34' -> [12, 34]; None when it is not a list of PR numbers."""
    if not isinstance(text, str):
        return None
    out = []
    for t in text.split(","):
        t = t.strip().lstrip("#")
        if not t.isdigit() or len(t) > 7:
            return None
        out.append(int(t))
    return out if valid_after(out) else None


def hardened(cfg):
    """True when the session-side hardening applies: the explicit top-level option "session_hardening" (default
    false), or any worker level above off. With both off the simple agent behaves as it always did."""
    cfg = cfg or {}
    if cfg.get("session_hardening") is True:
        return True
    raw = cfg.get("worker")
    return isinstance(raw, dict) and raw.get("level", "off") in LEVELS[1:]


def hide_paths(cfg):
    """The config.json top-level "hide_paths": absolute folders the agent and the worker sandboxes must not read
    (a shared tree on the machine, for example). Default none; entries that are not absolute, normalised
    paths below the root are ignored."""
    v = (cfg or {}).get("hide_paths")
    if not isinstance(v, list):
        return []
    return [p for p in v if isinstance(p, str) and os.path.isabs(p) and os.path.normpath(p) == p and p != "/"
            and ":" not in p and "\n" not in p]


def level_rank(level):
    return LEVELS.index(level) if level in LEVELS else 0


def level_at_least(w, level):
    """True when worker settings `w` are at `level` or above (so level_at_least(w, "pr") is false when off)."""
    return level_rank((w or {}).get("level", "off")) >= level_rank(level)


def under_work_dir(path, work_dir=None):
    work_dir = work_dir or WORK_DIR
    return path.startswith(work_dir.rstrip("/") + "/")


def valid_name(name):
    return isinstance(name, str) and bool(REPO_NAME.match(name)) and ".." not in name.split("/")


def discover(work_dir=None):
    """{name: path} for every git repo under work_dir, at top level and one level down; the name is
    the path relative to work_dir. Hidden entries, symlinks, names with ':' (the safe.directory
    list separator) and names that are not valid_name() are skipped. A repo is not searched
    further: its subdirectories are its own business."""
    work_dir = os.path.normpath(work_dir or WORK_DIR)
    found = {}

    def scan(d, depth):
        try:
            names = sorted(os.listdir(d))
        except OSError:
            return
        for n in names:
            p = os.path.join(d, n)
            if n.startswith(".") or ":" in p or os.path.islink(p) or not os.path.isdir(p):
                continue
            if os.path.lexists(os.path.join(p, ".git")):
                rel = os.path.relpath(p, work_dir)
                if valid_name(rel):
                    found[rel] = p
            elif depth < 2:
                scan(p, depth + 1)
    scan(work_dir, 1)
    return found


def notes_dir(cfg=None):
    """The agent's notes folder: config "notes_dir", else ~/.signal-agent-data/notes. Claims and fetched pages
    default to files in it."""
    v = (cfg or {}).get("notes_dir")
    if isinstance(v, str) and os.path.isabs(os.path.expanduser(v)):
        return os.path.normpath(os.path.expanduser(v))
    # Not from SIGNAL_AGENT_HOME/DATA: the rendered worker settings must not depend on the environment (a
    # different default there would look like a changed config). A second agent home sets notes_dir.
    return os.path.join(os.path.expanduser("~/.signal-agent-data"), "notes")


def parse(cfg, work_dir=None):
    """(worker settings, problems) from a loaded config.json. Problems are strings; any
    entry with a problem is left out of the settings. A missing block, a missing level or level
    "off" gives the closed settings: no repos, no push, nothing beyond the level (see LEVELS)."""
    raw = (cfg or {}).get("worker")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raw, bad_block = {}, ["worker: must be an object"]
    else:
        bad_block = []
    sr = raw.get("repos_root")
    if work_dir is None and isinstance(sr, str) and os.path.isabs(sr):
        work_dir = sr
    work_dir = os.path.normpath(work_dir or WORK_DIR)
    w = dict(DEFAULTS, repos={}, repos_mode="map", allowed_domains=list(DEFAULT_DOMAINS),
             retry=dict(DEFAULTS["retry"]), ci_flake_patterns=list(FLAKE_PATTERNS), rerun_repos=[],
             seam_tier=dict(SEAM_TIER_DEFAULT), repos_root=work_dir)
    problems = list(bad_block)
    if bad_block:
        return w, problems
    for k in sorted(set(raw) - KEYS):
        if not k.startswith("_"):
            problems.append(f"worker.{k}: unknown key")
    level = raw.get("level", "off")
    if level not in LEVELS:
        problems.append("worker.level: must be one of " + ", ".join(LEVELS))
        level = "off"
    rank = LEVELS.index(level)
    w["level"], w["enabled"] = level, rank > 0
    # What the level implies where the key is not given; explicit keys may only narrow it (checked below).
    w["allow_push"] = rank >= level_rank("pr")
    w["auto_review_passes"] = rank >= level_rank("upkeep")
    w["ci_rerun_max"] = 2 if rank >= level_rank("upkeep") else 0
    w["cleanup_merged"] = rank >= level_rank("upkeep")
    w["auto_enqueue"] = rank >= level_rank("merge-auto")
    repos = raw.get("repos", {})
    if repos == "auto":
        w["repos"] = discover(work_dir)
        repos, w["repos_mode"] = {}, "auto"
    elif not isinstance(repos, dict):
        problems.append("worker.repos: must be \"auto\" or an object {\"name\": \"<repos_root>/<repo>\"}")
        repos = {}
    for name, path in repos.items():
        if not valid_name(name):
            problems.append(f"worker.repos: bad name {name!r} (letters, digits, . _ -; at most one /)")
        elif not isinstance(path, str) or not os.path.isabs(path) or os.path.normpath(path) != path:
            problems.append(f"worker.repos.{name}: {path!r} must be an absolute, normalised path")
        elif not under_work_dir(path, work_dir):
            problems.append(f"worker.repos.{name}: {path} is not inside {work_dir}")
        else:
            w["repos"][name] = path
    for k in ("max_age_hours", "timeout_minutes", "reserve_gib", "gate_wait_minutes"):
        if k in raw:
            v = raw[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not v > 0:
                problems.append(f"worker.{k}: must be a positive number")
            else:
                w[k] = float(v)
    if "allow_push" in raw:
        if not isinstance(raw["allow_push"], bool):
            problems.append("worker.allow_push: must be true or false")
        else:
            w["allow_push"] = raw["allow_push"]
    if "allowed_domains" in raw:
        doms = raw["allowed_domains"]
        if not isinstance(doms, list) or not all(isinstance(d, str) and DOMAIN.match(d) for d in doms):
            problems.append("worker.allowed_domains: must be a list of host names (optionally *.example.org)")
        else:
            w["allowed_domains"] = list(dict.fromkeys(doms))
    if "extra_domains" in raw:
        doms = raw["extra_domains"]
        if not isinstance(doms, list) or not all(isinstance(d, str) and DOMAIN.match(d) for d in doms):
            problems.append("worker.extra_domains: must be a list of host names (optionally *.example.org)")
        else:
            w["allowed_domains"] = list(dict.fromkeys(w["allowed_domains"] + doms))
    if "max_parallel" in raw:
        v = raw["max_parallel"]
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= MAX_PARALLEL:
            problems.append(f"worker.max_parallel: must be a whole number from 1 to {MAX_PARALLEL}")
        else:
            w["max_parallel"] = v
    if "default_model" in raw:
        if not valid_model(raw["default_model"]):
            problems.append("worker.default_model: must be one of " + ", ".join(sorted(MODELS)))
        else:
            w["default_model"] = raw["default_model"]
    if "fork_fallback" in raw:
        v = raw["fork_fallback"]
        if isinstance(v, bool):
            w["fork_fallback"] = v
        elif isinstance(v, list) and all(isinstance(x, str) and REPO_NAME.match(x) for x in v):
            w["fork_fallback"] = sorted(set(v))
        else:
            problems.append("worker.fork_fallback: must be true, false or a list of repo names")
    if "merge_upkeep_repos" in raw:
        v = raw["merge_upkeep_repos"]
        if isinstance(v, list) and all(isinstance(x, str) and REPO_NAME.match(x) for x in v):
            w["merge_upkeep_repos"] = sorted(set(v))
        else:
            problems.append("worker.merge_upkeep_repos: must be a list of repo names")
    if "merge_repos" in raw:
        v = raw["merge_repos"]
        if isinstance(v, list) and all(isinstance(x, str) and REPO_NAME.match(x) for x in v):
            w["merge_repos"] = sorted(set(v))
        else:
            problems.append("worker.merge_repos: must be a list of repo names")
    if "default_base" in raw:
        v = raw["default_base"]
        if isinstance(v, dict) and all(isinstance(k, str) and REPO_NAME.match(k) and valid_base(b)
                                       for k, b in v.items()):
            w["default_base"] = dict(sorted(v.items()))
        else:
            problems.append("worker.default_base: must be an object {\"repo\": \"branch\"} of plain branch names")
    if "merge_clearance" in raw:
        v, rules = raw["merge_clearance"], {}
        if not isinstance(v, dict):
            problems.append("worker.merge_clearance: must be an object {\"repo\": {\"reviewers\": [...], "
                            "\"verdict\": \"CLEARED\"}}")
        else:
            for k, r in sorted(v.items()):
                rule, bad = clearance_rule(r)
                if not (isinstance(k, str) and REPO_NAME.match(k)) or bad:
                    problems.append(f"worker.merge_clearance.{str(k)[:64]}: {bad or 'not a repo name'}")
                else:
                    rules[k] = rule
            w["merge_clearance"] = rules
    if "auto_enqueue" in raw:
        v = raw["auto_enqueue"]
        if isinstance(v, bool):
            w["auto_enqueue"] = v
        else:
            problems.append("worker.auto_enqueue: must be true or false")
    if "segment_max_actions" in raw:
        v = raw["segment_max_actions"]
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 100:
            problems.append("worker.segment_max_actions: must be a whole number from 1 to 100")
        else:
            w["segment_max_actions"] = v
    if "segment_hours" in raw:
        v = raw["segment_hours"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 168:
            problems.append("worker.segment_hours: must be a number above 0 and at most 168")
        else:
            w["segment_hours"] = float(v)
    if "fetch_hosts" in raw:
        doms = raw["fetch_hosts"]
        if not isinstance(doms, list) or not all(isinstance(d, str) and DOMAIN.match(d) for d in doms):
            problems.append("worker.fetch_hosts: must be a list of host names (optionally *.example.org)")
        else:
            w["fetch_hosts"] = list(dict.fromkeys(doms))
    if "fetch_dir" in raw:
        v = raw["fetch_dir"]
        if not isinstance(v, str) or not os.path.isabs(v) or os.path.normpath(v) != v or v.count("/") < 3:
            problems.append("worker.fetch_dir: must be an absolute, normalised path (the agent's folder)")
        else:
            w["fetch_dir"] = v
    if "stop_wrapup_minutes" in raw:
        v = raw["stop_wrapup_minutes"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 30:
            problems.append("worker.stop_wrapup_minutes: must be a number above 0 and at most 30")
        else:
            w["stop_wrapup_minutes"] = float(v)
    if "stall_minutes" in raw:
        v = raw["stall_minutes"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 5 <= v <= 1440:
            problems.append("worker.stall_minutes: must be a number from 5 to 1440")
        else:
            w["stall_minutes"] = float(v)
    if "wip_cap" in raw:
        v = raw["wip_cap"]
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 50:
            problems.append("worker.wip_cap: must be a whole number from 0 (off) to 50")
        else:
            w["wip_cap"] = v
    for k in ("lane_wip_cap", "area_wait_cap"):         # A-67
        if k in raw:
            v = raw[k]
            if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 50:
                problems.append(f"worker.{k}: must be a whole number from 0 (off) to 50")
            else:
                w[k] = v
    if "claims_file" in raw:
        v = raw["claims_file"]
        if v is None or v == "":
            w["claims_file"] = None
        elif not isinstance(v, str) or not os.path.isabs(v) or "\n" in v or len(v) > 1024:
            problems.append("worker.claims_file: must be an absolute path, or null to turn the claims checks off")
        else:
            w["claims_file"] = os.path.normpath(v)
    if "claims_owner" in raw:
        v = raw["claims_owner"]
        if not (isinstance(v, str) and re.fullmatch(r"[a-z0-9-]{1,64}", v)):
            problems.append("worker.claims_owner: must be a token of lowercase letters, digits and '-' (default \"worker\")")
        else:
            w["claims_owner"] = v
    if "branch_prefix" in raw:
        v = raw["branch_prefix"]
        if not branchprefix.valid(v):
            problems.append("worker.branch_prefix: must be one lowercase word (letters, digits, '-') and a slash, "
                            f"e.g. \"{branchprefix.DEFAULT_PREFIX}\" (default)")
        else:
            w["branch_prefix"] = v
    if "secret_allowlist" in raw:                     # fix-ups item 9 (worker/hooks/secretscan.py rule_problem)
        v = raw["secret_allowlist"]
        if not isinstance(v, list) or len(v) > 20:
            problems.append("worker.secret_allowlist: must be a list of at most 20 rules")
        else:
            sys_path = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "worker", "hooks")
            import importlib.util
            spec = importlib.util.spec_from_file_location("_secretscan_cfg", os.path.join(sys_path, "secretscan.py"))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            bad = [mod.rule_problem(r) for r in v]
            bad = [b for b in bad if b]
            if bad:
                problems += [f"worker.secret_allowlist: {b}" for b in bad]
            else:
                w["secret_allowlist"] = v
    if "auto_review_passes" in raw:
        if not isinstance(raw["auto_review_passes"], bool):
            problems.append("worker.auto_review_passes: must be true or false")
        else:
            w["auto_review_passes"] = raw["auto_review_passes"]
    if "owner_login" in raw:                          # fix-ups B6/D2: whose non-worker/ PRs a fix-up may enqueue
        v = raw["owner_login"]
        if not (isinstance(v, str) and (v == "" or re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", v))):
            problems.append("worker.owner_login: must be a GitHub login (or empty for unset)")
        else:
            w["owner_login"] = v
    if "stale_part_hours" in raw:
        v = raw["stale_part_hours"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 720:
            problems.append("worker.stale_part_hours: must be a number from 0 (off) to 720")
        else:
            w["stale_part_hours"] = float(v)
    if "builder_host" in raw:
        h = raw["builder_host"]
        if h is None or h == "":
            w["builder_host"] = None
        elif not isinstance(h, str) or not HOST.match(h):
            problems.append("worker.builder_host: must be an ssh host name or alias, or null to turn wk-build off")
        else:
            w["builder_host"] = h
    if "builder_wake" in raw:
        v, probs = parse_wake(raw["builder_wake"])
        problems += probs
        if not probs:
            w["builder_wake"] = v
    if "retry" in raw:
        v = raw["retry"]
        if not isinstance(v, dict):
            problems.append("worker.retry: must be an object")
        else:
            for k in sorted(set(v) - RETRY_KEYS):
                if not k.startswith("_"):
                    problems.append(f"worker.retry.{k}: unknown key")
            if "enabled" in v:
                if isinstance(v["enabled"], bool):
                    w["retry"]["enabled"] = v["enabled"]
                else:
                    problems.append("worker.retry.enabled: must be true or false")
            for k, hi in (("retry_delay_minutes", 240), ("usage_resume_minutes", 1440), ("usage_resume_max_hours", 48)):
                if k in v:
                    x = v[k]
                    if isinstance(x, bool) or not isinstance(x, (int, float)) or not 0 <= x <= hi:
                        problems.append(f"worker.retry.{k}: must be a number from 0 to {hi}")
                    else:
                        w["retry"][k] = float(x)
    if "ci_rerun_max" in raw:
        v = raw["ci_rerun_max"]
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 2:
            problems.append("worker.ci_rerun_max: must be 0, 1 or 2 (at most twice per head sha)")
        else:
            w["ci_rerun_max"] = v
    if "ci_flake_patterns" in raw:
        v, (lo, hi) = raw["ci_flake_patterns"], FLAKE_PATTERN_LEN
        if not (isinstance(v, list) and len(v) <= FLAKE_PATTERNS_MAX
                and all(isinstance(p, str) and lo <= len(p) <= hi and p.isprintable() and p == p.strip() for p in v)
                and len({p.lower() for p in v}) == len(v)):
            problems.append(f"worker.ci_flake_patterns: must be a list of at most {FLAKE_PATTERNS_MAX} distinct "
                            f"one-line strings of {lo} to {hi} characters (literal text, not regexes; [] = off)")
        else:
            w["ci_flake_patterns"] = list(v)
    if "rerun_repos" in raw:
        v = raw["rerun_repos"]
        if isinstance(v, list) and all(isinstance(x, str) and REPO_NAME.match(x) for x in v):
            w["rerun_repos"] = sorted(set(v))
        else:
            problems.append("worker.rerun_repos: must be a list of repo names")
    if "repos_root" in raw and not (isinstance(sr, str) and os.path.isabs(sr) and os.path.normpath(sr) == sr
                                   and sr.count("/") >= 2):
        problems.append("worker.repos_root: must be an absolute, normalised path (not / or a top-level folder)")
    if "seam_tier" in raw:                            # A-66: report only, off by default
        v, probs = parse_seam_tier(raw["seam_tier"])
        problems += probs
        if not probs:
            w["seam_tier"] = v
    if "cleanup_merged" in raw:
        if not isinstance(raw["cleanup_merged"], bool):
            problems.append("worker.cleanup_merged: must be true or false")
        else:
            w["cleanup_merged"] = raw["cleanup_merged"]
    for name in w["merge_repos"][:]:                 # a merge repo needs a clearance rule (or an explicit "none")
        if name not in w["merge_clearance"]:
            problems.append(f"worker.merge_repos.{name}: no merge_clearance rule (merging without a reviewer "
                            "clearance is not allowed; add one)")
            w["merge_repos"].remove(name)
    _enforce_level(w, raw, rank, problems)
    return w, problems


def _enforce_level(w, raw, rank, problems):
    """An explicit key beyond the level is a problem, and the key keeps the closed value. (Values the level
    implies are never beyond it: they are built from the rank above.)"""
    closed = {"repos": {}, "allow_push": False, "fork_fallback": False, "ci_rerun_max": 0,
              "auto_review_passes": False, "rerun_repos": [], "cleanup_merged": False, "merge_repos": [],
              "auto_enqueue": False}
    for key, need in CAPABILITY_MIN.items():
        if rank < level_rank(need) and w.get(key):
            problems.append(f"worker.{key}: needs worker.level {need} or higher (this is {w['level']})")
            w[key] = closed[key]


def parse_seam_tier(raw):
    """(worker.seam_tier settings, problems). Off unless "enabled": true; "mode" is only "report" (the gating
    phase is the other side's CI job, never this harness). A file is a relative repo path (read at the merge
    base) or an absolute host path."""
    v = dict(SEAM_TIER_DEFAULT, repos=[])
    if raw is None:
        return v, []
    if not isinstance(raw, dict):
        return v, ["worker.seam_tier: must be an object {\"enabled\", \"areas_file\", \"register_file\", \"mode\", "
                   "\"repos\"}"]
    probs = [f"worker.seam_tier.{k}: unknown key" for k in sorted(set(raw) - SEAM_TIER_KEYS) if not str(k).startswith("_")]
    if "enabled" in raw:
        if isinstance(raw["enabled"], bool):
            v["enabled"] = raw["enabled"]
        else:
            probs.append("worker.seam_tier.enabled: must be true or false")
    for k in ("areas_file", "register_file"):
        if k in raw:
            x = raw[k]
            if not (isinstance(x, str) and x.strip() and len(x) <= 1024 and "\n" not in x and "\0" not in x
                    and (os.path.isabs(x) or ".." not in x.split("/"))):
                probs.append(f"worker.seam_tier.{k}: must be a repo-relative path (no ..) or an absolute host path")
            else:
                v[k] = os.path.normpath(x) if os.path.isabs(x) else x.strip()
    if "mode" in raw and raw["mode"] != "report":
        probs.append("worker.seam_tier.mode: only \"report\" (report only: nothing is labelled, posted or held)")
    if "repos" in raw:
        x = raw["repos"]
        if isinstance(x, list) and all(isinstance(r, str) and REPO_NAME.match(r) for r in x):
            v["repos"] = sorted(set(x))
        else:
            probs.append("worker.seam_tier.repos: must be a list of repo names ([] = every repo)")
    if "side" in raw:
        x = raw["side"]
        if not (isinstance(x, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", x) and x != "shared"):
            probs.append("worker.seam_tier.side: must be this side's name in the areas file (default ours)")
        else:
            v["side"] = x
    return v, probs


def seam_tier_on(w, repo):
    """True when worker.seam_tier is enabled for `repo`."""
    st = (w or {}).get("seam_tier") or {}
    return bool(st.get("enabled")) and (not st.get("repos") or repo in st["repos"])


# worker.builder_wake (worker/wake.py uses it on the host)
WAKE_MAC = re.compile(r"^[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}$")
WAKE_IPV4 = re.compile(r"^(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}$")
# Words a wake command may never contain: the builder is never suspended, hibernated, powered off or
# rebooted by the worker. rtcwake is refused outright (it suspends as its normal mode).
FORBIDDEN_WAKE = re.compile(r"(suspend|hibernate|hybrid-sleep|suspend-then-hibernate|poweroff|power-off|shutdown|"
                       r"halt|reboot|rtcwake|pm-|sleep|systemctl|loginctl|init\b|telinit|kexec)", re.I)
WAKE_WAIT_MAX = 900
WAKE_DEFAULTS = {"broadcast": "255.255.255.255", "port": 9, "wait_seconds": 180.0, "poll_seconds": 15.0}


def parse_wake(raw):
    """(settings or None, problems) for worker.builder_wake. None (or a missing key) means no wake."""
    if raw is None:
        return None, []
    if not isinstance(raw, dict):
        return None, ["worker.builder_wake: must be an object or null"]
    problems = []
    known = {"mac", "broadcast", "port", "command", "wait_seconds", "poll_seconds"}
    for k in sorted(set(raw) - known):
        if not k.startswith("_"):
            problems.append(f"worker.builder_wake.{k}: unknown key")
    w = dict(WAKE_DEFAULTS)
    if "mac" in raw and "command" in raw:
        problems.append("worker.builder_wake: give mac or command, not both")
    if "mac" in raw:
        if not isinstance(raw["mac"], str) or not WAKE_MAC.match(raw["mac"]):
            problems.append("worker.builder_wake.mac: must look like 02:00:00:00:00:01")
        else:
            w["mac"] = raw["mac"]
    if "broadcast" in raw:
        if not isinstance(raw["broadcast"], str) or not WAKE_IPV4.match(raw["broadcast"]):
            problems.append("worker.builder_wake.broadcast: must be an IPv4 address")
        else:
            w["broadcast"] = raw["broadcast"]
    if "port" in raw:
        v = raw["port"]
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 65535:
            problems.append("worker.builder_wake.port: must be a port number")
        else:
            w["port"] = v
    if "command" in raw:
        c = raw["command"]
        if not (isinstance(c, list) and 0 < len(c) <= 20 and all(isinstance(x, str) and 0 < len(x) <= 200
                                                                 and "\0" not in x for x in c)):
            problems.append("worker.builder_wake.command: must be a list of 1 to 20 strings (an argv, no shell)")
        elif not c[0].startswith("/"):
            problems.append("worker.builder_wake.command: the program must be an absolute path")
        elif any(FORBIDDEN_WAKE.search(x) for x in c):
            problems.append("worker.builder_wake.command: refused: it names a suspend, power-off, reboot or "
                            "sleep action; the worker never suspends the builder")
        else:
            w["command"] = list(c)
    for k, hi in (("wait_seconds", WAKE_WAIT_MAX), ("poll_seconds", 300)):
        if k in raw:
            v = raw[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= hi:
                problems.append(f"worker.builder_wake.{k}: must be a number above 0 and at most {hi}")
            else:
                w[k] = float(v)
    if problems:
        return None, problems
    return w, []


def fork_allowed(w, repo):
    """Whether worker.fork_fallback lets a task on `repo` push to the owner's fork."""
    v = (w or {}).get("fork_fallback")
    return v is True or (isinstance(v, list) and repo in v)


def check_paths(w):
    """Problems a live install would hit: repos that are missing, symlinked or not git repos."""
    problems = []
    for name, path in sorted(w["repos"].items()):
        if not os.path.isdir(path):
            problems.append(f"worker.repos.{name}: {path} does not exist")
        elif os.path.realpath(path) != path:
            problems.append(f"worker.repos.{name}: {path} goes through a symlink; give the real path")
        elif not os.path.lexists(os.path.join(path, ".git")):
            problems.append(f"worker.repos.{name}: {path} is not a git repository")
    return problems
