"""A backlog work order: the agent's direct message to the owner that lists several parts, approved
with one 👍 (scripts/approvedmsg.py checks the approval). The format, at the end of the message:

  Work order (backlog):
  Part 1: example-wallet --base develop
  What the worker should do for part 1, on as many lines as it needs.
  Part 2: example-wallet --stack-on-previous
  Part 2's text: it starts from part 1's worker/ branch and its PR targets that branch.
  Part 3: example-farm/example-chart --pr 123
  Part 3's text.

Each part header is `Part <n>: <repo> [options]`, numbered 1, 2, 3 ... in order. Options:
  --pr <N>             continue that open pull request (its head must be a worker/ branch)
  --branch worker/<name>   continue that worker/ branch
  --base <branch>      a new PR into <branch>; with --base-commit <sha> to start from that commit
  --base-pr <N>        a new PR based on PR N's head branch, looked up when the part starts (not a
                       pinned commit); its PR targets that branch
  --stack-on-previous  start from the previous part's worker/ branch (same repo) and target its PR;
                       runs only after that part finished and pushed. Not on part 1, and not with
                       --pr, --branch, --base or --base-pr.
  --after-pr <N>[,<M>] start only once those PRs (same repository) are merged, from the then
                       current tip of the base; a closed, unmerged one fails the part
  --model opus|sonnet  the model the part runs on (default: config worker.default_model)
  --retarget <branch>  with --pr: the worker may change that PR's base to <branch> (gh pr edit --base)
  --close              with --pr: the worker may close that PR (never deleting its branch)
  --merge              with --pr: no worker run; the DISPATCHER merges that PR on the host once every
                       check on its head is green (worker/merging.py: worker/ PRs of the worker's own, in
                       worker.merge_repos only, never bypassing protection). It waits for every earlier
                       part; consecutive --merge parts are a merge train (a refusal stops the rest).
                       A merge queue on the base: the PR is enqueued instead (pinned to the head sha)
  --no-seam            with --merge: the PR has no seam, so a repo's worker.merge_clearance rule (a
                       CLEARED review at the head) does not apply to it
  --est-min <N>        the part's estimated worker minutes (1 to 1440; optional, any part): the
                       dispatcher records it with the part's actual minutes, and `task.py backlog
                       list` and the DAILY DIGEST compare the two per part kind
  --track <name>       parts with the same track name (consecutive, same repo) run as ONE worker run:
                       one branch, one pull request, one commit per part, in order. Only the track's
                       first part carries the other options.
Parts without --stack-on-previous are independent: they may run alongside other work, and a failed
part stops only the stacked parts after it. At most MAX_PARTS parts.

A whole work order can be one track: "Work order (track):" instead of "Work order (backlog):", with
the same Part lines, all in one repo (no --track or --stack-on-previous; options on part 1 only).

Pure parsing, shared by task.py (a pre-check in the agent's sandbox) and worker/dispatch.py (the
check that counts, on the host, over the text from the sealed send ledger)."""
import re

import branchprefix
import workercfg

MAX_PARTS = 15
EST_MAX = 1440               # --est-min: the part's estimated worker minutes, 1 to 1440
PART_TEXT_MAX = 4000
APPROVAL_HOURS = 72          # a backlog's 👍 is good for this long, and no part starts after it
HEADER = re.compile(r"^\s*work order \((backlog|track)\)\s*:\s*$", re.I)
TRACK_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,19}$")
# Options that say how a run starts: on a track, only its first part may carry them.
START_KEYS = ("pr", "branch", "base", "base_commit", "base_pr", "stack", "after_prs", "model", "retarget", "close",
              "merge", "no_seam")
PART = re.compile(r"^\s*part\s+([0-9]{1,3})\s*:\s*(\S+)\s*(.*?)\s*$", re.I)


class Invalid(Exception):
    pass


def is_backlog(text):
    return isinstance(text, str) and any(HEADER.match(line) for line in text.splitlines())


def is_track(text):
    return isinstance(text, str) and any((m := HEADER.match(line)) and m.group(1).lower() == "track"
                                         for line in text.splitlines())


def _options(n, raw):
    toks, out, i = raw.split(), {}, 0
    while i < len(toks):
        t = toks[i]
        if t in ("--stack-on-previous", "--close", "--merge", "--no-seam"):
            key = "stack" if t == "--stack-on-previous" else t[2:].replace("-", "_")
            if key in out:
                raise Invalid(f"part {n}: {t} given twice")
            out[key] = True
            i += 1
            continue
        if t not in ("--pr", "--branch", "--base", "--base-commit", "--base-pr", "--after-pr", "--model",
                     "--retarget", "--track", "--est-min") or i + 1 >= len(toks):
            raise Invalid(f"part {n}: unknown or incomplete option {t[:40]!r}")
        key, v = t[2:].replace("-", "_"), toks[i + 1]
        key = "after_prs" if key == "after_pr" else key
        if key in out:
            raise Invalid(f"part {n}: {t} given twice")
        if key in ("pr", "base_pr"):
            if not v.lstrip("#").isdigit() or not workercfg.valid_pr(int(v.lstrip("#"))):
                raise Invalid(f"part {n}: {t} {v[:20]!r} is not a pull request number")
            v = int(v.lstrip("#"))
        elif key == "after_prs":
            v = workercfg.parse_pr_list(v)
            if v is None:
                raise Invalid(f"part {n}: --after-pr takes pull request numbers, comma-separated "
                              f"(at most {workercfg.AFTER_MAX})")
        elif key == "model" and not workercfg.valid_model(v):
            raise Invalid(f"part {n}: --model {v[:20]!r} is not one of {', '.join(sorted(workercfg.MODELS))}")
        elif key == "retarget" and not workercfg.valid_base(v):
            raise Invalid(f"part {n}: --retarget {v[:80]!r} is not a plain branch name")
        elif key == "track" and not TRACK_NAME.match(v):
            raise Invalid(f"part {n}: --track {v[:40]!r} is not a short name (letters, digits, - and _)")
        elif key == "branch" and not workercfg.valid_branch(v):
            raise Invalid(f"part {n}: --branch {v[:80]!r} is not a {branchprefix.current()} branch")
        elif key == "base" and not workercfg.valid_base(v):
            raise Invalid(f"part {n}: --base {v[:80]!r} is not a plain branch name")
        elif key == "base_commit" and not workercfg.valid_sha(v):
            raise Invalid(f"part {n}: --base-commit must be a full commit sha")
        elif key == "est_min":
            if not (v.isdigit() and 1 <= int(v) <= EST_MAX):
                raise Invalid(f"part {n}: --est-min {v[:20]!r} is a whole number of minutes from 1 to {EST_MAX}")
            v = int(v)
        out[key] = v
        i += 2
    if sum(k in out for k in ("pr", "branch", "base", "stack", "base_pr")) > 1:
        raise Invalid(f"part {n}: use at most one of --pr, --branch, --base, --base-pr and --stack-on-previous")
    if "base_commit" in out and "base" not in out:
        raise Invalid(f"part {n}: --base-commit needs --base")
    if ("retarget" in out or "close" in out) and "pr" not in out:
        raise Invalid(f"part {n}: --retarget and --close need --pr <N> (the PR they act on)")
    if "retarget" in out and "close" in out:
        raise Invalid(f"part {n}: use --retarget or --close, not both")
    if "no_seam" in out and "merge" not in out:
        raise Invalid(f"part {n}: --no-seam is only for a --merge part")
    if "merge" in out and ("pr" not in out or set(out) - {"pr", "merge", "no_seam", "est_min"}):
        raise Invalid(f"part {n}: --merge takes only --pr <N> (the PR the dispatcher merges), --no-seam and "
                      "--est-min")
    return out


def parse(text):
    """The parts of a backlog work order, in order: [{"n", "repo", "text", and optional "pr",
    "branch", "base", "base_commit", "stack"}]. Raises Invalid with the reason."""
    if not isinstance(text, str):
        raise Invalid("the message has no text")
    lines = text.splitlines()
    heads = [i for i, line in enumerate(lines) if HEADER.match(line)]
    if not heads:
        raise Invalid("the message has no \"Work order (backlog):\" or \"Work order (track):\" line")
    if len(heads) > 1:
        raise Invalid("the message has more than one \"Work order (backlog):\" or \"(track):\" line")
    whole_track = HEADER.match(lines[heads[0]]).group(1).lower() == "track"
    parts, cur = [], None
    for line in lines[heads[0] + 1:]:
        m = PART.match(line)
        if m:
            n = int(m.group(1))
            if n != len(parts) + 1:
                raise Invalid(f"part {n} is out of order: parts are numbered 1, 2, 3 ...")
            if len(parts) >= MAX_PARTS:
                raise Invalid(f"a backlog has at most {MAX_PARTS} parts")
            repo = m.group(2)
            if not workercfg.valid_name(repo):
                raise Invalid(f"part {n}: {repo[:64]!r} is not a repo name")
            cur = {"n": n, "repo": repo, "text": [], **_options(n, m.group(3))}
            parts.append(cur)
        elif cur is None:
            if line.strip():
                raise Invalid("the first line after \"Work order (backlog):\" must be \"Part 1: <repo> ...\"")
        else:
            cur["text"].append(line)
    if not parts:
        raise Invalid("the backlog has no parts")
    for i, p in enumerate(parts):
        p["text"] = "\n".join(p["text"]).strip()
        if not p["text"]:
            raise Invalid(f"part {p['n']} has no text")
        if len(p["text"]) > PART_TEXT_MAX:
            raise Invalid(f"part {p['n']}'s text is longer than {PART_TEXT_MAX} characters")
        if p.get("stack"):
            if i == 0:
                raise Invalid("part 1 cannot stack on a previous part")
            if parts[i - 1]["repo"] != p["repo"]:
                raise Invalid(f"part {p['n']} stacks on part {p['n'] - 1}, which is in another repo")
    if whole_track:
        for p in parts:
            if p.get("track") or p.get("stack") or p.get("merge"):
                raise Invalid(f"part {p['n']}: a \"Work order (track):\" is one track already (no --track, "
                              "--stack-on-previous or --merge)")
            p["track"] = "track"
    seen = set()
    for i, p in enumerate(parts):
        t = p.get("track")
        if not t:
            continue
        first = i == 0 or parts[i - 1].get("track") != t
        if first:
            if t in seen:
                raise Invalid(f"part {p['n']}: the parts of track {t!r} must be consecutive")
            seen.add(t)
            continue
        if p["repo"] != parts[i - 1]["repo"]:
            raise Invalid(f"part {p['n']}: every part of track {t!r} is in the same repo")
        extra = [k for k in START_KEYS if k in p]
        if extra:
            raise Invalid(f"part {p['n']}: only the first part of track {t!r} takes options "
                          f"(found {', '.join('--' + k.replace('_', '-') for k in extra)})")
    return parts


def track_runs(parts):
    """The parts grouped into runs: [[i], [j, j+1, ...], ...] (indexes; a track is one run)."""
    runs = []
    for i, p in enumerate(parts):
        if p.get("track") and runs and parts[runs[-1][-1]].get("track") == p["track"]:
            runs[-1].append(i)
        else:
            runs.append([i])
    return runs


def describe(p):
    if p.get("pr"):
        opt = f" --pr {p['pr']}"
    elif p.get("branch"):
        opt = f" --branch {p['branch']}"
    elif p.get("base"):
        opt = f" --base {p['base']}" + (f" --base-commit {p['base_commit'][:12]}" if p.get("base_commit") else "")
    elif p.get("base_pr"):
        opt = f" --base-pr {p['base_pr']}"
    elif p.get("stack"):
        opt = " (stacked on the previous part)"
    else:
        opt = ""
    if p.get("after_prs"):
        opt += " --after-pr " + ",".join(map(str, p["after_prs"]))
    if p.get("retarget"):
        opt += f" --retarget {p['retarget']}"
    if p.get("close"):
        opt += " --close"
    if p.get("merge"):
        opt += " --merge (merged by the dispatcher)"
    if p.get("no_seam"):
        opt += " --no-seam (no clearance review needed)"
    if p.get("model"):
        opt += f" --model {p['model']}"
    if p.get("track"):
        opt += f" [track {p['track']}]"
    if p.get("est_min"):
        opt += f" --est-min {p['est_min']}"
    return f"part {p['n']}: {p['repo']}{opt}"
