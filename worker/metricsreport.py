#!/usr/bin/env python3
"""Throughput metrics report, batch B8 (design §B, §B.1, §E). Read-only over the dispatcher's files.

  metricsreport.py [--days N | --from T --to T] [--json] [--gh --repo OWNER/NAME ...] [--no-task-files]
                   [--state-dir D] [--data-dir A] [--tz ZONE] [--owner LOGIN ...] [--per-pr]

Sources, joined into one list of ledger records:
  - <state>/metrics.jsonl, the v2 ledger (worker/metrics.py);
  - worker.log before the first v2 line, replayed through the same mapping (metrics.from_log) as back-fill
    (v 1, mono null, second resolution);
  - <state>/ledger.jsonl (v1: the owner's approval ts per task, when the start line lacks it);
  - tasks/{done,running,queue}/*.json, only the keys id, repo, pr, submitted_at and tier (--no-task-files: skip);
  - <state>/deploys.jsonl (worker-deploy);
  - GitHub (PRs with reviews, Actions runs) read with `gh` only with --gh, at most GH_MAX_CALLS calls GH_GAP_S
    apart, cached in <state>/metrics-gh/<owner>_<name>.json; without --gh a cached copy is used when present.

Every measure is over elapsed wall-clock time (design §B.1, C1-C2): nights and weekends count. Working vs
off-hours splits use --tz (default America/Los_Angeles, Mon-Fri 09:00-18:00, A-met-7); the partner's split is not
reported (A-met-8). The output has numbers only: no task text, no chat, no logins (per-PR rows only with --per-pr).
"""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import metrics  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "scripts"))   # scripts/branchprefix.py
import branchprefix  # noqa: E402

GH_MAX_CALLS = 6
GH_GAP_S = 1.0
GH_RUN_LIMIT = 3000                 # Actions runs per repo (all branches; the worker/ filter is applied after)
DEFAULT_TZ = "America/Los_Angeles"
WORK_HOURS = (9, 18)
VERDICT = re.compile(r"^\s*\**\s*(CLEARED|CHANGES|NOT CLEARED|NOTE)\b\**(?:\s+at\s+`?([0-9a-f]{7,40}))?", re.I)
TIER = re.compile(r"\b(?:tier[:/ _-]?)?(T[0-2])\b", re.I)


# ------------------------------------------------------------------------------ interval maths

def union(ivs):
    out = []
    for s, e in sorted((s, e) for s, e in ivs if s is not None and e is not None and e > s):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


def clip(ivs, lo, hi):
    return [(max(s, lo), min(e, hi)) for s, e in ivs if min(e, hi) > max(s, lo)]


def total(ivs, lo=None, hi=None):
    u = union(ivs)
    if lo is not None:
        u = clip(u, lo, hi)
    return sum(e - s for s, e in u)


def subtract(a, b):
    """a minus b, both lists of intervals."""
    out, b = [], union(b)
    for s, e in union(a):
        cur = s
        for bs, be in b:
            if be <= cur or bs >= e:
                continue
            if bs > cur:
                out.append((cur, bs))
            cur = max(cur, be)
        if cur < e:
            out.append((cur, e))
    return out


def intersect(a, b):
    return subtract(a, subtract(a, b))


def pct(vals, p):
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    k = (len(v) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def h(s):
    return None if s is None else round(s / 3600.0, 2)


# ------------------------------------------------------------------------------ working hours

def _zone(tz):
    try:
        import zoneinfo
        return zoneinfo.ZoneInfo(tz)
    except Exception:
        return datetime.timezone.utc


def work_intervals(lo, hi, tz=DEFAULT_TZ, hours=WORK_HOURS):
    """The UTC intervals of Mon-Fri working hours in zone `tz` within [lo, hi) (DST by zoneinfo)."""
    z = _zone(tz)
    d = datetime.datetime.fromtimestamp(lo, z).date() - datetime.timedelta(days=1)
    end = datetime.datetime.fromtimestamp(hi, z).date() + datetime.timedelta(days=1)
    out = []
    while d <= end:
        if d.weekday() < 5:
            s = datetime.datetime(d.year, d.month, d.day, hours[0], tzinfo=z).timestamp()
            e = datetime.datetime(d.year, d.month, d.day, hours[1], tzinfo=z).timestamp()
            out.append((s, e))
        d += datetime.timedelta(days=1)
    return clip(out, lo, hi)


def local_day(t, tz=DEFAULT_TZ):
    return datetime.datetime.fromtimestamp(t, _zone(tz)).strftime("%Y-%m-%d")


# ------------------------------------------------------------------------------ loading

def _jsonl(path):
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    out.append(r)
    except OSError:
        pass
    return out


def t_of(r):
    return metrics.parse_ts(r.get("at_ts") or r.get("ts"))


def backfill(log_lines, before=None):
    """worker.log lines (parsed) -> v1 ledger records, through the live mapping. Lines at or after `before`
    (the first v2 line) are skipped: the live ledger has them."""
    led = metrics.Ledger(sink=[], host="host", boot="")
    for e in log_lines:
        at = metrics.parse_ts(e.get("at"))
        if at is None or (before is not None and at >= before):
            continue
        try:
            led.observe(e.get("event"), e, at=at)
        except Exception:
            continue
    return led.sink


def task_files(data_dir):
    out = {}
    for sub in ("done", "running", "queue"):
        d = os.path.join(data_dir, "tasks", sub)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            if not n.endswith(".json"):
                continue
            try:
                with open(os.path.join(d, n), encoding="utf-8") as fh:
                    t = json.load(fh)
            except (OSError, ValueError):
                continue
            if isinstance(t, dict) and isinstance(t.get("id"), str):
                out[t["id"]] = {k: t.get(k) for k in ("repo", "pr", "submitted_at", "tier")
                                if t.get(k) is not None}
                out[t["id"]]["where"] = sub
    return out


def load(state_dir, data_dir, task_files_too=True, gh_data=None):
    v2 = metrics.read_lines(os.path.join(state_dir, metrics.NAME))
    first = min((t_of(r) for r in v2 if r.get("v") == metrics.V and t_of(r) is not None), default=None)
    recs = backfill(_jsonl(os.path.join(data_dir, "worker.log")), before=first) + v2
    src = {"v2_lines": len(v2), "backfilled_lines": len(recs) - len(v2),
           "v2_since": metrics.iso_ms(first) if first else None}
    approvals, kinds = {}, {}
    for e in _jsonl(os.path.join(state_dir, "ledger.jsonl")):
        if isinstance(e.get("id"), str) and e.get("owner_ts") is not None:
            approvals.setdefault(e["id"], metrics.parse_ts(e["owner_ts"]))
        for k, name in (("review_pass", "review"), ("merge_pass", "merge"), ("restack_pass", "restack")):
            if isinstance(e.get(k), str):
                kinds[e[k]] = name                    # v1 ledger: the pass a task id ran
    tasks = task_files(data_dir) if task_files_too else {}
    deploys = [d for d in _jsonl(os.path.join(state_dir, "deploys.jsonl")) if not d.get("dry_run")]
    return {"recs": recs, "approvals": approvals, "kinds": kinds, "tasks": tasks, "deploys": deploys, "gh": gh_data or {},
            "src": src}


# ------------------------------------------------------------------------------ GitHub (read-only)

def _repo_key(repo):
    return str(repo or "").rstrip("/").split("/")[-1]


def gh_cache_path(state_dir, repo):
    return os.path.join(state_dir, "metrics-gh", repo.replace("/", "_") + ".json")


def gh_fetch(repos, state_dir, since, run=None, sleep=time.sleep):
    """PRs (with reviews) and Actions runs per repo: two `gh` calls per repo, at most GH_MAX_CALLS in all,
    GH_GAP_S apart. Read-only. Cached under <state>/metrics-gh/."""
    run = run or (lambda args: subprocess.run(args, capture_output=True, text=True, timeout=120))
    out, calls = {}, 0
    day = time.strftime("%Y-%m-%d", time.gmtime(since))
    for repo in repos:
        if calls >= GH_MAX_CALLS:
            break
        data = {"fetched": metrics.iso_ms(time.time()), "prs": [], "runs": []}
        for kind, args in (
                ("prs", ["gh", "pr", "list", "-R", repo, "--state", "all", "--limit", "400", "--search",
                         f"updated:>={day}", "--json", "number,headRefName,author,createdAt,mergedAt,closedAt,"
                         "state,additions,deletions,isDraft,labels,title,reviews"]),
                ("runs", ["gh", "run", "list", "-R", repo, "--limit", str(GH_RUN_LIMIT), "--created", f">={day}", "--json",
                          "databaseId,headSha,headBranch,workflowName,event,status,conclusion,createdAt,"
                          "startedAt,updatedAt,attempt"])):
            if calls >= GH_MAX_CALLS:
                break
            if calls:
                sleep(GH_GAP_S)
            calls += 1
            r = run(args)
            if getattr(r, "returncode", 1) != 0:
                raise RuntimeError(f"gh {kind} for {repo} failed: {(r.stderr or '')[:200]}")
            data[kind] = json.loads(r.stdout or "[]")
        for x in data["prs"]:                         # keep only what the measures use: no review prose
            x["reviews"] = [{"author": {"login": (rv.get("author") or {}).get("login")}, "state": rv.get("state"),
                             "submittedAt": rv.get("submittedAt"),
                             "body": ((rv.get("body") or "").strip().splitlines() or [""])[0][:80]}
                            for rv in x.get("reviews") or []]
        out[repo] = data
        p = gh_cache_path(state_dir, repo)
        os.makedirs(os.path.dirname(p), mode=0o750, exist_ok=True)
        with os.fdopen(os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(p + ".tmp", p)
    return out


def gh_cached(state_dir):
    d, out = os.path.join(state_dir, "metrics-gh"), {}
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for n in names:
        if n.endswith(".json"):
            try:
                with open(os.path.join(d, n), encoding="utf-8") as fh:
                    out[n[:-5].replace("_", "/", 1)] = json.load(fh)
            except (OSError, ValueError):
                continue
    return out


def verdict_of(review):
    body = (review.get("body") or "").strip().splitlines()
    m = VERDICT.match(body[0]) if body else None
    if m:
        v = m.group(1).upper()
        return ("CHANGES" if v == "NOT CLEARED" else v), m.group(2)
    st = review.get("state")
    return {"APPROVED": "CLEARED", "CHANGES_REQUESTED": "CHANGES"}.get(st, "COMMENT"), None


# ------------------------------------------------------------------------------ the model

def build(data, now):
    recs = data["recs"]
    starts, ends, last_hb = {}, {}, {}
    for r in recs:
        iv = r.get("iv")
        if r.get("phase") == "start" and iv:
            starts[iv] = r
        elif r.get("phase") == "end" and iv:
            ends[iv] = r
        elif r.get("ev") == "hb":
            for i in r.get("open") or []:
                last_hb[i] = t_of(r)
    m = {"tasks": {}, "runs": [], "checks": [], "prs": {}, "waits": [], "idles": [], "reviews": [], "ci": [],
         "handovers": 0, "deploys": 0, "superseded": 0, "ci_reruns": 0, "crash_closed": 0}

    def task(tid):
        return m["tasks"].setdefault(tid, {"id": tid})

    def pr(repo, n):
        try:
            n = int(n)
        except (TypeError, ValueError):
            return None
        return m["prs"].setdefault((_repo_key(repo), n), {"repo": _repo_key(repo), "n": n, "tasks": set(),
                                                         "reviews": [], "ci": [], "enqueued": []})

    for iv, r in starts.items():
        s = t_of(r)
        e_rec = ends.get(iv)
        if e_rec is not None:
            e = metrics.parse_ts(e_rec.get("ended")) or t_of(e_rec)
            if e_rec.get("dur_s") is not None and e_rec.get("dur_from") is None:
                e = s + float(e_rec["dur_s"])          # monotonic duration (design C5)
            if e_rec.get("end_reason") in ("crash", "restart"):
                m["crash_closed"] += 1
        else:
            e = last_hb.get(iv) or now
        ev = r.get("ev")
        if ev == "run":
            tid = r.get("task")
            m["runs"].append({"task": tid, "s": s, "e": e, "kind": r.get("kind"), "reason": r.get("reason"),
                              "repo": r.get("repo"), "pr": r.get("pr"), "status": (e_rec or {}).get("status")})
            if tid:
                t = task(tid)
                t.setdefault("started", s)
                t["started"] = min(t["started"], s)
                for k in ("repo", "backlog", "part", "tier"):
                    if r.get(k) is not None:
                        t.setdefault(k, r[k])
                if r.get("pr") is not None:
                    t["pr"] = r["pr"]
        elif ev == "wait":
            m["waits"].append({"on": r.get("waiting_on"), "s": s, "e": e, "task": r.get("task")})
        elif ev == "idle":
            m["idles"].append({"s": s, "e": e, "ready": bool(r.get("ready"))})
    for r in recs:
        ev, t = r.get("ev"), t_of(r)
        if r.get("phase") in ("start", "end"):
            continue
        if ev == "check" and r.get("started"):
            m["checks"].append({"s": metrics.parse_ts(r["started"]), "e": metrics.parse_ts(r["ended"]),
                                "task": r.get("task"), "sha": r.get("sha"), "status": r.get("status"),
                                "where": r.get("where")})
        elif ev == "wait" and r.get("started"):
            m["waits"].append({"on": r.get("waiting_on"), "s": metrics.parse_ts(r["started"]),
                               "e": metrics.parse_ts(r["ended"]), "task": r.get("task")})
        elif ev == "task" and r.get("task"):
            tk = task(r["task"])
            st = r.get("state")
            if st == "queued":
                tk["queued"] = min(tk.get("queued") or t, t)
            elif st == "finished":
                tk["finished"], tk["status"] = t, r.get("status")
            elif st in ("cancel", "rejected", "backlog-part-skipped"):
                tk.setdefault("finished", t)
                tk.setdefault("status", st)
            for k in ("repo", "tier"):
                if r.get(k) is not None:
                    tk.setdefault(k, r[k])
        elif ev == "task" and r.get("state") == "superseded":
            m["superseded"] += 1
        elif ev == "pr":
            p = pr(r.get("repo"), r.get("pr"))
            if p is None:
                continue
            st = r.get("state")
            if r.get("task"):
                p["tasks"].add(r["task"])
                task(r["task"])["pr"] = p["n"]
            if st == "opened":
                p["opened"] = min(p.get("opened") or t, t)
            elif st == "seen":
                p["seen"] = min(p.get("seen") or t, t)
            elif st == "merged":
                p.setdefault("merged", t)
            elif st == "enqueued":
                p["enqueued"].append(t)
            elif st == "ready":
                p.setdefault("ready", t)
        elif ev == "review":
            p = pr(r.get("repo"), r.get("pr"))
            if p is not None:
                p["reviews"].append({"at": t, "verdict": r.get("verdict"), "side": "log", "src": "log"})
        elif ev == "ci" and r.get("op") == "rerun":
            m["ci_reruns"] += 1
        elif ev == "handover" and r.get("op") == "handover":
            m["handovers"] += 1
    for r in m["runs"]:                               # v1 ledger pass kinds (start lines before B8 lack them)
        k = (data.get("kinds") or {}).get(r["task"])
        if k and r.get("kind") in (None, "new", "continue"):
            r["kind"] = k
    # tasks: approval fallbacks and the task files
    for tid, q in data.get("approvals", {}).items():
        if tid in m["tasks"] and q and not m["tasks"][tid].get("queued"):
            m["tasks"][tid]["queued"] = q
    for tid, tf in data.get("tasks", {}).items():
        tk = m["tasks"].get(tid)
        if tk is None and tf.get("where") != "queue":
            continue
        tk = task(tid)
        q = metrics.parse_ts(tf.get("submitted_at"))
        if q and not tk.get("queued"):
            tk["queued"] = q
        for k in ("repo", "tier", "pr"):
            if tf.get(k) is not None:
                tk.setdefault(k, tf[k])
        tk["where"] = tf.get("where")
    for tid, tk in m["tasks"].items():
        if tk.get("pr") is not None and tk.get("repo"):
            p = pr(tk["repo"], tk["pr"])
            if p is not None:
                p["tasks"].add(tid)
    # GitHub
    for repo, g in (data.get("gh") or {}).items():
        runs = [x for x in g.get("runs") or [] if str(x.get("headBranch") or "").startswith(branchprefix.current())]
        by_branch = {}
        for x in runs:
            s = metrics.parse_ts(x.get("startedAt") or x.get("createdAt"))
            e = metrics.parse_ts(x.get("updatedAt"))
            c = {"s": s, "e": e, "sha": x.get("headSha"), "wf": x.get("workflowName"), "event": x.get("event"),
                 "attempt": x.get("attempt") or 1, "conclusion": x.get("conclusion"), "branch": x.get("headBranch")}
            m["ci"].append(c)
            by_branch.setdefault(c["branch"], []).append(c)
        for x in g.get("prs") or []:
            if not str(x.get("headRefName") or "").startswith(branchprefix.current()):
                continue
            p = pr(repo, x.get("number"))
            p["gh"] = True
            p["opened"] = metrics.parse_ts(x.get("createdAt")) or p.get("opened")
            if x.get("mergedAt"):
                p["merged"] = metrics.parse_ts(x["mergedAt"])
            elif x.get("closedAt"):
                p["closed"] = metrics.parse_ts(x["closedAt"])
            p["lines"] = (x.get("additions") or 0) + (x.get("deletions") or 0)
            p["title"] = re.sub(r"\W+", " ", str(x.get("title") or "").lower()).strip()
            for lb in x.get("labels") or []:
                mt = TIER.search(str(lb.get("name") or ""))
                if mt:
                    p["tier"] = mt.group(1).upper()
            author = ((x.get("author") or {}).get("login") or "").lower()
            p["author"] = author
            p["ci"] = by_branch.get(x.get("headRefName"), [])
            for rv in x.get("reviews") or []:
                login = ((rv.get("author") or {}).get("login") or "").lower()
                v, sha = verdict_of(rv)
                p["reviews"].append({"at": metrics.parse_ts(rv.get("submittedAt")), "verdict": v, "sha": sha,
                                     "login": login, "src": "gh"})
    return m


# ------------------------------------------------------------------------------ the measures

def compute(m, lo, hi, tz=DEFAULT_TZ, owners=(), deploys=(), per_pr=False):
    W = hi - lo
    days = W / 86400.0
    work = work_intervals(lo, hi, tz)
    work_s = total(work)
    off_s = W - work_s
    owners = {o.lower() for o in owners}
    runs_by_task = {}
    for r in m["runs"]:
        runs_by_task.setdefault(r["task"], []).append((r["s"], r["e"]))
    checks_by_task = {}
    for c in m["checks"]:
        checks_by_task.setdefault(c["task"], []).append((c["s"], c["e"]))
    out = {"window": {"from": metrics.iso_ms(lo), "to": metrics.iso_ms(hi), "clock_h": h(W),
                      "work_h": h(work_s), "off_h": h(off_s), "tz": tz}}

    # throughput
    merged = [p for p in m["prs"].values() if p.get("merged") and lo <= p["merged"] < hi]
    merged_work = sum(1 for p in merged if any(s <= p["merged"] < e for s, e in work))
    done = [t for t in m["tasks"].values() if t.get("finished") and lo <= t["finished"] < hi]
    per_day = {}
    for p in merged:
        per_day[local_day(p["merged"], tz)] = per_day.get(local_day(p["merged"], tz), 0) + 1
    out["throughput"] = {
        "prs_merged": len(merged), "prs_merged_per_clock_day": round(len(merged) / days, 2) if days else None,
        "prs_merged_per_work_h": round(merged_work / (work_s / 3600), 3) if work_s else None,
        "prs_merged_per_off_h": round((len(merged) - merged_work) / (off_s / 3600), 3) if off_s else None,
        "merged_by_local_day": dict(sorted(per_day.items())),
        "tasks_finished": len(done), "tasks_done_ok": sum(1 for t in done if t.get("status") == "done"),
        "tasks_finished_per_clock_day": round(len(done) / days, 2) if days else None,
        "merged_source": {"gh": sum(1 for p in merged if p.get("gh")),
                          "log_only": sum(1 for p in merged if not p.get("gh"))}}

    # lead time and its components, flow efficiency (merged PRs with at least one worker task)
    rows = []
    for p in merged:
        tks = [m["tasks"][t] for t in p["tasks"] if t in m["tasks"]]
        qs = [t.get("queued") or t.get("started") for t in tks if t.get("queued") or t.get("started")]
        if not qs:
            continue
        a, mg = min(qs), p["merged"]
        if mg <= a:
            continue
        starts = [t["started"] for t in tks if t.get("started")]
        fs = min(starts) if starts else a
        runs = clip(union([iv for t in p["tasks"] for iv in runs_by_task.get(t, [])]), a, mg)
        checks = clip(union([iv for t in p["tasks"] for iv in checks_by_task.get(t, [])]), a, mg)
        ci = clip(union([(c["s"], c["e"]) for c in p.get("ci") or []]), a, mg)
        opened = p.get("opened") or p.get("seen") or fs
        clears = [r["at"] for r in p["reviews"] if r["verdict"] == "CLEARED" and r.get("at") and r["at"] <= mg]
        review_end = max(clears) if clears else mg
        rw = clip([(max(opened, a), review_end)], a, mg)
        run_s = total(runs)
        ci_s = total(subtract(ci, runs))
        rev_s = total(subtract(rw, runs + ci))
        queue_s = max(0.0, min(fs, mg) - a)
        lead = mg - a
        active = total(runs + checks)
        rows.append({"repo": p["repo"], "pr": p["n"], "lead_s": lead, "queue_s": queue_s, "run_s": run_s,
                     "ci_s": ci_s, "review_wait_s": rev_s,
                     "other_s": max(0.0, lead - queue_s - run_s - ci_s - rev_s),
                     "merge_wait_s": (mg - max(clears)) if clears else None, "active_s": active,
                     "flow_eff": active / lead, "tier": p.get("tier")})
    sums = {k: sum(r[k] for r in rows) for k in ("lead_s", "queue_s", "run_s", "ci_s", "review_wait_s", "other_s",
                                                 "active_s")}
    out["lead"] = {
        "n": len(rows), "median_h": h(pct([r["lead_s"] for r in rows], 50)),
        "p90_h": h(pct([r["lead_s"] for r in rows], 90)),
        "components_sum_h": {k[:-2]: h(v) for k, v in sums.items() if k not in ("lead_s", "active_s")},
        "components_share": {k[:-2]: (round(v / sums["lead_s"], 3) if sums["lead_s"] else None)
                             for k, v in sums.items() if k not in ("lead_s", "active_s")},
        "components_median_h": {k[:-2]: h(pct([r[k] for r in rows], 50))
                                for k in ("queue_s", "run_s", "ci_s", "review_wait_s", "other_s")},
        "cleared_to_merged_median_h": h(pct([r["merge_wait_s"] for r in rows if r["merge_wait_s"] is not None], 50))}
    out["flow_efficiency"] = {
        "median": _r(pct([r["flow_eff"] for r in rows], 50)), "p90": _r(pct([r["flow_eff"] for r in rows], 90)),
        "pooled": _r(sums["active_s"] / sums["lead_s"]) if sums["lead_s"] else None}
    task_q = [t["started"] - t["queued"] for t in m["tasks"].values()
              if t.get("queued") and t.get("started") and lo <= t["started"] < hi and t["started"] >= t["queued"]]
    out["task_queue"] = {"n": len(task_q), "median_h": h(pct(task_q, 50)), "p90_h": h(pct(task_q, 90))}

    # WIP
    open_ivs = []
    for p in m["prs"].values():
        s = p.get("opened") or p.get("seen")
        if s is None:
            continue
        e = p.get("merged") or p.get("closed") or hi
        if p.get("gh") or p.get("merged") or p.get("closed"):
            open_ivs.append((s, e))
    run_ivs = [(r["s"], r["e"]) for r in m["runs"]]
    out["wip"] = {"open_prs_avg": _r(_avg_level(open_ivs, lo, hi), 2), "open_prs_max": _max_level(open_ivs, lo, hi),
                  "open_prs_at_end": sum(1 for s, e in open_ivs if s <= hi < e or (s <= hi and e == hi)),
                  "running_avg": _r(_avg_level(run_ivs, lo, hi), 2), "running_max": _max_level(run_ivs, lo, hi),
                  "queued_now": sum(1 for t in m["tasks"].values() if t.get("where") == "queue"),
                  "held_h_by_reason": {on: h(total([(w["s"], w["e"]) for w in m["waits"] if w["on"] == on], lo, hi))
                                       for on in sorted({w["on"] for w in m["waits"] if w["on"]})}}

    # review wait by side (GitHub)
    sides = {}
    for p in m["prs"].values():
        if not p.get("gh") or not p.get("opened"):
            continue
        seen = set()
        for r in sorted((r for r in p["reviews"] if r.get("src") == "gh" and r.get("at")), key=lambda r: r["at"]):
            if not (lo <= r["at"] < hi):
                continue
            side = "bot" if r["login"].endswith("[bot]") else (
                "ours" if r["login"] in owners or r["login"] == p.get("author") else "partner")
            sd = sides.setdefault(side, {"reviews": 0, "first_wait_s": [], "verdicts": {}})
            sd["reviews"] += 1
            sd["verdicts"][r["verdict"]] = sd["verdicts"].get(r["verdict"], 0) + 1
            if side not in seen:
                seen.add(side)
                sd["first_wait_s"].append(r["at"] - (p.get("ready") or p["opened"]))
    out["review_wait_by_side"] = {k: {"reviews": v["reviews"], "verdicts": v["verdicts"],
                                      "first_review_median_h": h(pct(v["first_wait_s"], 50)),
                                      "first_review_p90_h": h(pct(v["first_wait_s"], 90))}
                                  for k, v in sorted(sides.items())}
    out["review_log"] = {"cleared_seen": sum(1 for p in m["prs"].values() for r in p["reviews"]
                                              if r["src"] == "log" and r["verdict"] == "CLEARED"
                                              and lo <= (r["at"] or 0) < hi),
                         "changes_passes": sum(1 for p in m["prs"].values() for r in p["reviews"]
                                               if r["src"] == "log" and r["verdict"] == "CHANGES"
                                               and lo <= (r["at"] or 0) < hi)}

    # CI and builder repeat runs
    groups = {}
    for c in m["ci"]:
        if c["s"] and lo <= c["s"] < hi and c["conclusion"] != "skipped":
            groups.setdefault((c["sha"], c["wf"], c["event"]), []).append(c)
    rep_n, rep_s, all_s = 0, 0.0, 0.0
    for g in groups.values():
        g.sort(key=lambda c: c["s"])
        for i, c in enumerate(g):
            d = max(0.0, (c["e"] or c["s"]) - c["s"])
            all_s += d
            if i or (c.get("attempt") or 1) > 1:
                rep_n, rep_s = rep_n + 1, rep_s + d
    bchecks = sorted((c for c in m["checks"] if c["s"] and lo <= c["s"] < hi), key=lambda c: c["s"])
    passed, b_rep_n, b_rep_s = set(), 0, 0.0
    for c in bchecks:
        if c["sha"] in passed:
            b_rep_n, b_rep_s = b_rep_n + 1, b_rep_s + (c["e"] - c["s"])
        if c["status"] in ("pass", "passed", "ok", "success"):
            passed.add(c["sha"])
    out["ci"] = {"runs": sum(len(g) for g in groups.values()), "runner_min": round(all_s / 60, 1),
                 "repeat_runs": rep_n, "repeat_min": round(rep_s / 60, 1),
                 "repeat_share": _r(rep_s / all_s) if all_s else None, "dispatcher_reruns": m["ci_reruns"],
                 "builder_runs": len(bchecks), "builder_min": round(sum(c["e"] - c["s"] for c in bchecks) / 60, 1),
                 "builder_repeat_after_pass": b_rep_n, "builder_repeat_min": round(b_rep_s / 60, 1)}

    # churn
    closed = [p for p in m["prs"].values() if p.get("closed") and not p.get("merged") and lo <= p["closed"] < hi]
    merged_titles = {p.get("title") for p in m["prs"].values() if p.get("merged") and p.get("title")}
    dups = [p for p in closed if p.get("title") and p["title"] in merged_titles]
    out["churn"] = {"closed_unmerged": len(closed), "lines_closed_unmerged": sum(p.get("lines") or 0 for p in closed),
                    "duplicate_prs": len(dups), "duplicate_lines": sum(p.get("lines") or 0 for p in dups),
                    "superseded_orders": m["superseded"]}

    # effort by category (run time)
    closed_set = {(p["repo"], p["n"]) for p in m["prs"].values() if p.get("closed") and not p.get("merged")}
    cat = {}
    for r in m["runs"]:
        d = total([(r["s"], r["e"])], lo, hi)
        if not d:
            continue
        c = metrics.classify(r.get("kind"), r.get("reason"))
        tk = m["tasks"].get(r["task"]) or {}
        prk = (_repo_key(tk.get("repo") or r.get("repo")), _int(tk.get("pr") or r.get("pr")))
        c = metrics.discarded_after(c, prk in closed_set)
        cat[c] = cat.get(c, 0.0) + d
    run_all = sum(cat.values())
    out["effort"] = {"run_h": h(run_all), "run_share_of_clock": _r(run_all / W) if W else None,
                     "by_category_share": {k: _r(v / run_all) for k, v in sorted(cat.items())} if run_all else {}}

    # tiers
    tiers = {}
    for p in merged:
        t = p.get("tier") or next((m["tasks"][x].get("tier") for x in p["tasks"]
                                   if x in m["tasks"] and m["tasks"][x].get("tier")), None)
        if t:
            tiers.setdefault(str(t).upper(), []).append(next((r["lead_s"] for r in rows if r["pr"] == p["n"]
                                                              and r["repo"] == p["repo"]), None))
    n_t = sum(len(v) for v in tiers.values())
    out["tiers"] = None if not n_t else {
        "merged_with_tier": n_t, "t0_share": _r(len(tiers.get("T0", [])) / n_t),
        "mix": {k: len(v) for k, v in sorted(tiers.items())},
        "lead_median_h": {k: h(pct(v, 50)) for k, v in sorted(tiers.items())}}

    # idle
    busy = union(run_ivs)
    idle = subtract([(lo, hi)], busy)
    held = intersect(idle, [(w["s"], w["e"]) for w in m["waits"] if w["on"] not in ("risk",)])
    gaps = sorted((e - s for s, e in idle), reverse=True)
    v2_idle = [(i["s"], i["e"]) for i in m["idles"]]
    out["idle"] = {"no_run_h": h(total(idle)), "no_run_share": _r(total(idle) / W) if W else None,
                   "no_run_work_h": h(total(intersect(idle, work))), "held_h": h(total(held)),
                   "longest_gaps_h": [h(g) for g in gaps[:3]],
                   "live_idle_h": h(total(v2_idle, lo, hi)) if v2_idle else None,
                   "live_idle_ready_h": h(total([(i["s"], i["e"]) for i in m["idles"] if i["ready"]], lo, hi))
                   if v2_idle else None}
    out["ops"] = {"handovers": m["handovers"], "intervals_closed_on_restart": m["crash_closed"],
                  "deploys": sum(1 for d in deploys if lo <= (metrics.parse_ts(d.get("at")) or 0) < hi
                                 and d.get("kind") in ("deploy", "rollback", "bootstrap"))}
    if per_pr:
        out["per_pr"] = [{k: (h(v) if k.endswith("_s") and v is not None else v) for k, v in r.items()}
                         for r in rows]
    return out


def _r(x, n=3):
    return None if x is None else round(x, n)


def _int(x):
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


def _avg_level(ivs, lo, hi):
    return sum(total([iv], lo, hi) for iv in ivs) / (hi - lo) if hi > lo else None


def _max_level(ivs, lo, hi):
    pts = []
    for s, e in clip(ivs, lo, hi):
        pts += [(s, 1), (e, -1)]
    cur = best = 0
    for _, d in sorted(pts, key=lambda x: (x[0], x[1])):
        cur += d
        best = max(best, cur)
    return best


# ------------------------------------------------------------------------------ output

def text(out):
    w, tp, ld, fe, wip, ci, ch, ef, idl = (out[k] for k in ("window", "throughput", "lead", "flow_efficiency",
                                                              "wip", "ci", "churn", "effort", "idle"))
    lines = [f"Window {w['from']} to {w['to']}: {w['clock_h']} clock h ({w['work_h']} working, {w['off_h']} off, "
             f"{w['tz']})",
             f"Throughput: {tp['prs_merged']} PRs merged ({tp['prs_merged_per_clock_day']}/clock day; "
             f"{tp['prs_merged_per_work_h']}/working h, {tp['prs_merged_per_off_h']}/off h; source gh "
             f"{tp['merged_source']['gh']}, log only {tp['merged_source']['log_only']}); {tp['tasks_finished']} tasks "
             f"finished ({tp['tasks_done_ok']} done, {tp['tasks_finished_per_clock_day']}/clock day)",
             "Merged by local day: " + (", ".join(f"{k} {v}" for k, v in tp["merged_by_local_day"].items()) or "none"),
             f"Lead time (approval to merge, n {ld['n']}): median {ld['median_h']} h, p90 {ld['p90_h']} h; "
             "share of summed lead: " + ", ".join(f"{k} {_p(v)}" for k, v in ld["components_share"].items()),
             "  medians (h): " + ", ".join(f"{k} {v}" for k, v in ld["components_median_h"].items())
             + f"; cleared to merged {ld['cleared_to_merged_median_h']}",
             f"Flow efficiency: median {_p(fe['median'])}, p90 {_p(fe['p90'])}, pooled {_p(fe['pooled'])}",
             f"Task queue (queued to start, n {out['task_queue']['n']}): median {out['task_queue']['median_h']} h, "
             f"p90 {out['task_queue']['p90_h']} h",
             f"WIP: open {branchprefix.current()} PRs avg {wip['open_prs_avg']}, max {wip['open_prs_max']}, at end "
             f"{wip['open_prs_at_end']}; running avg {wip['running_avg']}, max {wip['running_max']}; queued now "
             f"{wip['queued_now']}; held h " + (", ".join(f"{k} {v}" for k, v in wip["held_h_by_reason"].items())
                                                 or "none")]
    rv = out["review_wait_by_side"]
    lines.append("Review wait by side: " + ("; ".join(
        f"{k} {v['reviews']} reviews ({', '.join(f'{a} {b}' for a, b in sorted(v['verdicts'].items()))}), "
        f"first review median {v['first_review_median_h']} h p90 {v['first_review_p90_h']} h"
        for k, v in rv.items()) or "no GitHub data (--gh)")
        + f"; dispatcher saw CLEARED {out['review_log']['cleared_seen']}, review passes queued "
          f"{out['review_log']['changes_passes']}")
    lines.append(f"CI: {ci['runs']} runs, {ci['runner_min']} runner-min, repeats {ci['repeat_runs']} "
                 f"({ci['repeat_min']} min, {_p(ci['repeat_share'])}); dispatcher reruns {ci['dispatcher_reruns']}; "
                 f"builder {ci['builder_runs']} runs {ci['builder_min']} min, repeat after pass "
                 f"{ci['builder_repeat_after_pass']} ({ci['builder_repeat_min']} min)")
    lines.append(f"Churn: {ch['closed_unmerged']} PRs closed unmerged ({ch['lines_closed_unmerged']} lines); "
                 f"duplicates {ch['duplicate_prs']} ({ch['duplicate_lines']} lines); superseded orders "
                 f"{ch['superseded_orders']}")
    lines.append(f"Effort: {ef['run_h']} run-h ({_p(ef['run_share_of_clock'])} of clock); " + ", ".join(
        f"{k} {_p(v)}" for k, v in ef["by_category_share"].items()))
    t = out["tiers"]
    lines.append("Tiers: " + ("no tier data" if not t else
                              f"T0 share {_p(t['t0_share'])} of {t['merged_with_tier']}; mix "
                              + ", ".join(f"{k} {v}" for k, v in t["mix"].items()) + "; lead median h "
                              + ", ".join(f"{k} {v}" for k, v in t["lead_median_h"].items())))
    lines.append(f"Idle: no run {idl['no_run_h']} h ({_p(idl['no_run_share'])} of clock; {idl['no_run_work_h']} h in "
                 f"working hours), held {idl['held_h']} h; longest gaps {idl['longest_gaps_h']} h"
                 + (f"; live idle {idl['live_idle_h']} h, with ready work {idl['live_idle_ready_h']} h"
                    if idl["live_idle_h"] is not None else ""))
    o = out["ops"]
    lines.append(f"Ops: {o['handovers']} handovers, {o['deploys']} deploys, {o['intervals_closed_on_restart']} "
                 "intervals closed on restart")
    if out.get("sources"):
        s = out["sources"]
        lines.append(f"Sources: v2 lines {s['v2_lines']} (since {s['v2_since']}), back-filled {s['backfilled_lines']}"
                     f", gh repos {s.get('gh_repos', 0)}")
    return "\n".join(lines)


def _p(x):
    return "-" if x is None else f"{round(x * 100)}%"


def digest_line(state_dir, data_dir, now=None, tz=DEFAULT_TZ):
    """The METRICS line of the DAILY DIGEST: the last 24 clock hours, offline (cached GitHub data only)."""
    now = time.time() if now is None else now
    d = load(state_dir, data_dir, gh_data=gh_cached(state_dir))
    o = compute(build(d, now), now - 86400, now, tz=tz, deploys=d["deploys"])
    tp, ld, fe, wip, ci, ch, idl = (o[k] for k in ("throughput", "lead", "flow_efficiency", "wip", "ci", "churn",
                                                   "idle"))
    return (f"METRICS 24 clock-h: merged {tp['prs_merged']} PRs (work-h {tp['prs_merged_per_work_h']}/h, off-h "
            f"{tp['prs_merged_per_off_h']}/h), {tp['tasks_done_ok']} tasks done | lead med {ld['median_h']}h p90 "
            f"{ld['p90_h']}h, flow eff {_p(fe['pooled'])} | review wait {_p(ld['components_share'].get('review_wait'))}"
            f" of lead | WIP {wip['open_prs_avg']} avg, {wip['running_avg']} running | idle {idl['no_run_h']}h "
            f"(held {idl['held_h']}h) | CI repeats {ci['repeat_min']} min, builder repeats {ci['builder_repeat_min']}"
            f" min | closed unmerged {ch['closed_unmerged']} ({ch['lines_closed_unmerged']} lines)")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Throughput metrics over a clock-time window (read-only).")
    ap.add_argument("--days", type=float, default=7.0)
    ap.add_argument("--from", dest="frm")
    ap.add_argument("--to")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--gh", action="store_true", help="read PRs, reviews and Actions runs with gh (read-only)")
    ap.add_argument("--repo", action="append", default=[], help="OWNER/NAME for --gh (repeatable)")
    ap.add_argument("--owner", action="append", default=[], help="logins counted as our side in review wait")
    ap.add_argument("--no-task-files", action="store_true")
    ap.add_argument("--per-pr", action="store_true", help="include per-PR rows (PR numbers and durations)")
    ap.add_argument("--digest", action="store_true", help="print the digest line only")
    ap.add_argument("--tz", default=DEFAULT_TZ)
    ap.add_argument("--state-dir", default=os.path.expanduser(os.environ.get("SW_STATE_DIR")
                                                               or "~/.local/state/signal-worker"))
    ap.add_argument("--data-dir", default=os.path.expanduser(os.environ.get("SIGNAL_AGENT_DATA")
                                                              or os.path.expanduser("~/.signal-agent") + "-data"))
    a = ap.parse_args(argv)
    now = time.time()
    hi = metrics.parse_ts(a.to) if a.to else now
    lo = metrics.parse_ts(a.frm) if a.frm else hi - a.days * 86400
    if lo is None or hi is None or hi <= lo:
        ap.error("bad window")
    if a.digest:
        print(digest_line(a.state_dir, a.data_dir, hi, a.tz))
        return 0
    if a.gh and not a.repo:
        ap.error("--gh needs --repo OWNER/NAME")
    gh = gh_fetch(a.repo, a.state_dir, lo) if a.gh else gh_cached(a.state_dir)
    d = load(a.state_dir, a.data_dir, task_files_too=not a.no_task_files, gh_data=gh)
    out = compute(build(d, now), lo, hi, tz=a.tz, owners=a.owner, deploys=d["deploys"], per_pr=a.per_pr)
    out["sources"] = dict(d["src"], gh_repos=len(gh))
    print(json.dumps(out, indent=1, sort_keys=True) if a.json else text(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
