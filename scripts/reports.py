#!/usr/bin/env python3
"""Open-item tracker for the Signal group(s) the agent serves.

The promise lives here, not in a session. A maintainer is told "we'll come back
to you"; sessions get purged, renamed and handed over, so the obligation is kept
in an append-only file on disk and rendered to REPORTS.md after every change.

  reports.py ingest            # rows for new @mentions of the agent and direct messages
  reports.py ingest --dry-run  # show what ingest would file; write nothing
  reports.py list [--all]      # open items (or everything)
  reports.py stale [--hours N] # awaiting longer than N hours (default 24)
  reports.py claim  IN-03 --owner coordinator
  reports.py answer IN-03 --text "what we told them"
  reports.py fixed  IN-03 --release "1.0 (42)" [--text "what changed"]
  reports.py annotate IN-03 --note "..." [--platform ...] [--build ...]
  reports.py merge IN-13 --into IN-12   # a follow-up that is detail on an earlier row
  reports.py queued IN-03 --release "1.0 (43)"   # fix MERGED, not yet released
  reports.py told   IN-03 --release "1.0 (42)"   # told them; AWAITING their confirmation
  reports.py notify IN-03            # reporter has been told it shipped
  reports.py close  IN-03 --note "not a report"

A fix nobody told the reporter about is the same broken promise as no fix, so
`fixed` does not close a row — `notify` does. `stale` surfaces both an unanswered
report and a shipped fix the reporter has not been told about.

`queued` is earlier still: the fix is merged but the build is not out, so there is
nothing truthful to tell the reporter yet — we name a build as a fact once it
exists, never as a promise. A `queued` row stays open but does NOT count as
stale, because nobody is failing to do anything. It becomes `told` when the
build ships.

The agent works for the owner (the `admins` UUIDs). Anyone else gets information
only: WORK they ask for needs the owner's yes, given in the owner's direct chat,
and that yes is checked on disk rather than taken from the session's word:

  reports.py ask     IN-07 --note "what was asked" [--asked-ts <ts>]   # row -> needs-approval
  reports.py approve IN-07 --msg-ts <timestamp>      # the owner's DM saying yes
  reports.py decline IN-07 --msg-ts <timestamp>      # the owner's DM saying no

approve/decline succeed only if messages.jsonl holds that message, sent by an admin
in a direct chat (no group), after they were asked. Rows from admins never
need approval. The owner may also answer with a reaction to the agent's question:
--asked-ts is the timestamp send.py printed for that DM, and the reaction must be on
exactly that message. Only 👍 ✅ 👌 (yes) and 👎 ❌ (no) count; any other emoji is
refused as ambiguous.

`told` is the step between: we have given them the build, and we are waiting to
hear whether it actually worked for them. "We shipped a fix" and "their problem
is gone" are different claims, and only they can make the second one. A row in
`told` stays open, and `stale` surfaces it if the silence runs long — someone who
tried the fix and is still stuck usually goes quiet rather than complaining twice.
"""
import argparse, datetime, json, os, sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from agentcfg import MESSAGES, ADMINS, GROUP_NAMES, DIRECT_NAMES, STALE_HOURS, REPORTS_LOG, REPORTS_MD, READONLY, HARDENED
import msglookup

EVENTS = REPORTS_LOG   # append-only truth
RENDER = REPORTS_MD    # always regenerated
OPEN = ("awaiting", "claimed", "answered", "fixed", "told", "queued", "needs-approval", "approved", "declined")


def now():
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def emit(ev):
    if READONLY:
        sys.exit("REFUSED: SIGNAL_AGENT_READONLY is set (a peek); nothing is written")
    with open(EVENTS, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")


def load():
    """Replay the event log into current state. Order is authoritative."""
    rows = {}
    if os.path.exists(EVENTS):
        for line in open(EVENTS, encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            rid = ev.get("id")
            if not rid:
                continue
            rows.setdefault(rid, {}).update({k: v for k, v in ev.items() if k != "op"})
    return rows


def next_id(rows):
    n = 0
    for rid in rows:
        try:
            n = max(n, int(rid.split("-")[1]))
        except Exception:
            pass
    return f"IN-{n + 1:02d}"


def age_hours(iso):
    try:
        t = datetime.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.UTC)
    except Exception:
        return 0.0
    return (datetime.datetime.now(datetime.UTC) - t).total_seconds() / 3600


def render(rows):
    if READONLY:
        return                                    # a peek leaves REPORTS.md as it was
    open_rows = [r for r in rows.values() if r.get("state") in OPEN and not r.get("notified")]
    done_rows = [r for r in rows.values() if r not in open_rows]
    L = ["# Signal feedback — open items", ""]
    L.append(f"Generated {now()} by `reports.py`. **Do not hand-edit** — it is regenerated")
    L.append("from `reports.jsonl` on every change.")
    L.append("")
    L.append(f"**{len(open_rows)} open**, {len(done_rows)} closed.")
    stale = [r for r in open_rows if r.get("state") == "awaiting" and age_hours(r.get("added", "")) > STALE_HOURS]
    untold = [r for r in open_rows if r.get("state") == "fixed"]
    unconfirmed = [r for r in open_rows if r.get("state") == "told"
                   and age_hours(r.get("told_at", "")) > STALE_HOURS]
    asking = [r for r in open_rows if r.get("state") == "needs-approval"]
    if asking:
        L.append("")
        L.append(f"> **{len(asking)} awaiting the owner's approval** (asked in the owner's direct chat): "
                 + ", ".join(r["id"] for r in asking))
    if stale:
        L.append("")
        L.append(f"> **{len(stale)} awaiting more than {STALE_HOURS}h** — someone was promised an answer: "
                 + ", ".join(r["id"] for r in stale))
    if untold:
        L.append("")
        L.append("> **" + str(len(untold)) + " fixed but the reporter has not been told** — "
                 + ", ".join(f"{r['id']} ({r.get('release','release?')})" for r in untold))
    if unconfirmed:
        L.append("")
        L.append("> **" + str(len(unconfirmed)) + f" told more than {STALE_HOURS}h ago with no "
                 "confirmation** — they may have tried it and still be stuck: "
                 + ", ".join(r["id"] for r in unconfirmed))
    L.append("")
    L.append("| IN | Age | State | Release | Owner | Reporter | What they said |")
    L.append("|---|---|---|---|---|---|---|")
    for r in sorted(open_rows, key=lambda r: r.get("added", "")):
        txt = (r.get("text") or "(attachment only)").replace("\n", " ")
        if len(txt) > 70:
            txt = txt[:67] + "..."
        L.append(f"| {r['id']} | {age_hours(r.get('added','')):.0f}h | {r.get('state','?')} | "
                 f"{r.get('release','—')} | {r.get('owner','—')} | "
                 f"{r.get('reporter_name') or r.get('reporter','?')[:8]} | {txt} |")
    if not open_rows:
        L.append("| — | — | — | — | — | — | *nothing open* |")
    if done_rows:
        L += ["", "## Closed", "", "| IN | State | Reporter | Outcome |", "|---|---|---|---|"]
        for r in sorted(done_rows, key=lambda r: r.get("added", "")):
            out = (r.get("answer") or r.get("note") or "").replace("\n", " ")
            if len(out) > 70:
                out = out[:67] + "..."
            L.append(f"| {r['id']} | {r.get('state')} | {r.get('reporter_name','?')} | {out} |")
    open(RENDER, "w", encoding="utf-8").write("\n".join(L) + "\n")


def ingest(args):
    dry = getattr(args, "dry_run", False) or READONLY
    rows = load()
    known = {r.get("msg_ts") for r in rows.values()}
    added = []
    if not os.path.exists(MESSAGES):
        print("no messages.jsonl")
        return
    for line in open(MESSAGES, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        env = o.get("envelope") or o.get("params", {}).get("envelope") or {}
        dm = env.get("dataMessage") or {}
        body, atts = dm.get("message"), dm.get("attachments") or []
        if not (body or atts):
            continue
        src = env.get("sourceUuid") or env.get("source")
        if str(src or "").lower() == msglookup.AGENT_LC:   # never track our own sends
            continue
        ts = env.get("timestamp")
        if ts in known:
            continue
        gid = (dm.get("groupInfo") or {}).get("groupId")
        if not HARDENED:
            # Plain mode, as always: a row for every message in every chat.
            group = GROUP_NAMES.get(gid, "direct" if not gid else "other")
        # Rows only for what the agent may answer: a group message that @mentions it, or
        # a direct message from an allowed person. Other group chatter is context; it
        # stays in messages.jsonl with no row.
        elif gid:
            if not msglookup.mentions_agent(dm):
                continue
            group = GROUP_NAMES.get(gid, "other")
        else:
            name = DIRECT_NAMES.get(str(src or "").lower())
            if not name:
                continue
            group = f"direct:{name}"
        known.add(ts)
        rid = next_id(rows)
        ev = {"op": "add", "id": rid, "state": "awaiting", "added": now(), "msg_ts": ts,
              "group": group,
              "reporter": src, "reporter_name": env.get("sourceName"),
              "text": body, "attachments": [a.get("filename") or a.get("contentType") for a in atts]}
        if not dry:
            emit(ev)
        rows.setdefault(rid, {}).update(ev)
        added.append(rid)
    if dry:
        if not added:
            print("would ingest 0 new: (none)  [dry run: nothing filed]")
            return
        print(f"would ingest {len(added)} new  [dry run: NOT filed; ids are provisional]:")
    else:
        render(rows)
        if not added:
            print("ingested 0 new: (none)")
            return
        # Print the CONTENT of every new row, never just the ids: a batch reported as
        # bare ids invites closing rows unread (it has happened).
        print(f"ingested {len(added)} new — READ THESE BEFORE ACTING:")
    for rid in added:
        r = rows[rid]
        txt = (r.get("text") or "(attachment only)").replace("\n", " / ")
        att = f" [+{len(r.get('attachments') or [])} att]" if r.get("attachments") else ""
        where = f"[{r.get('group')}] " if r.get("group") not in (None, "feedback") else ""
        print(f"  {rid}  {where}{r.get('reporter_name') or '?'}: {txt[:400]}{att}")


def mutate(args, state, **extra):
    rows = load()
    if args.id not in rows:
        sys.exit(f"unknown id {args.id}")
    ev = {"op": state, "id": args.id, "state": state, f"{state}_at": now()}
    # Reopening must clear the closed stamp. `notify` sets `notified`, and the open
    # filter excludes anything carrying it — so without this a re-claimed row stays
    # invisible for ever (this has hidden a waiting report before).
    if state in OPEN:
        ev["notified"] = ""
    ev.update({k: v for k, v in extra.items() if v is not None})
    emit(ev)
    rows[args.id].update(ev)
    render(rows)
    txt = (rows[args.id].get("text") or "(attachment only)").replace("\n", " / ")
    print(f"{args.id} -> {state}")
    print(f"   was: {rows[args.id].get('reporter_name') or '?'}: {txt[:300]}")


def annotate(args):
    """Add detail to a row without touching its state."""
    rows = load()
    if args.id not in rows:
        sys.exit(f"unknown id {args.id}")
    ev = {"op": "annotate", "id": args.id, "annotated_at": now()}
    for k in ("note", "platform", "build"):
        v = getattr(args, k, None)
        if v is not None:
            # keep earlier notes rather than overwriting them
            ev[k] = f"{rows[args.id][k]} | {v}" if k == "note" and rows[args.id].get(k) else v
    emit(ev)
    rows[args.id].update(ev)
    render(rows)
    print(f"{args.id} annotated")


def merge(args):
    """A follow-up that is really detail on an earlier row."""
    rows = load()
    for rid in (args.id, args.into):
        if rid not in rows:
            sys.exit(f"unknown id {rid}")
    # Merging a row into itself would close it; merging into a closed row would bury the
    # follow-up where nobody looks. Reopen the earlier row first (claim it) if it is closed.
    if args.id == args.into:
        sys.exit(f"REFUSED: cannot merge {args.id} into itself")
    if rows[args.into].get("state") not in OPEN or rows[args.into].get("notified"):
        sys.exit(f"REFUSED: {args.into} is closed; reopen it first (reports.py claim {args.into} --owner ...)")
    detail = rows[args.id].get("text") or "(attachment only)"
    ev = {"op": "annotate", "id": args.into, "annotated_at": now(),
          "note": f"{rows[args.into]['note']} | {detail}" if rows[args.into].get("note") else detail}
    emit(ev); rows[args.into].update(ev)
    ev2 = {"op": "closed", "id": args.id, "state": "closed", "closed_at": now(),
           "notified": now(), "note": f"follow-up detail, merged into {args.into}"}
    emit(ev2); rows[args.id].update(ev2)
    render(rows)
    print(f"{args.id} merged into {args.into}")


def ask(args):
    """Work asked for by someone other than the owner: hold it for the owner's yes."""
    rows = load()
    if args.id not in rows:
        sys.exit(f"unknown id {args.id}")
    if str(rows[args.id].get("reporter") or "").lower() in msglookup.ADMINS_LC:
        sys.exit(f"REFUSED: {args.id} is from an admin; the owner's own requests need no approval")
    if args.asked_ts is not None and not any(
            msglookup.agent_sent_to(args.asked_ts, u) for u in ADMINS):
        sys.exit(f"REFUSED: outbound.log shows no message {args.asked_ts} sent to the owner")
    # Always set: a re-ask without --asked-ts must not inherit the previous question's.
    mutate(args, "needs-approval", ask_note=args.note, asked_ts=args.asked_ts if args.asked_ts is not None else "")


def owner_decision(ts, row, verb):
    """Return (decision text, sender) for the owner's answer `ts`, or exit with why not.
    The answer is a direct message in words, or a reaction to the agent's question."""
    try:
        env, dm, src = msglookup.owner_dm(ts)
        if dm.get("message"):
            return dm["message"], src
        said, target, emoji = msglookup.reaction_verdict(dm, src)
        if not row.get("asked_ts"):
            raise msglookup.Refused(f"{row['id']} was asked without --asked-ts, so a reaction cannot "
                                    "be tied to it; ask in words")
        if target != row["asked_ts"]:
            raise msglookup.Refused(f"the reaction is on message {target}, not on the question about "
                                    f"{row['id']} ({row['asked_ts']})")
        if said != verb:
            raise msglookup.Refused(f"reaction {emoji} means {said}, not {verb}")
        return f"reaction {emoji}", src
    except msglookup.Refused as e:
        sys.exit(f"REFUSED: {e}")


def decide(args, state):
    rows = load()
    if args.id not in rows:
        sys.exit(f"unknown id {args.id}")
    r = rows[args.id]
    if r.get("state") != "needs-approval":
        sys.exit(f"REFUSED: {args.id} is {r.get('state')}, not needs-approval (run `ask` first)")
    text, src = owner_decision(args.msg_ts, r, "approve" if state == "approved" else "decline")
    # The yes must answer this question, so it cannot predate the ask (5 min clock slack).
    try:
        asked_ms = datetime.datetime.strptime(r.get("needs-approval_at", ""), "%Y-%m-%dT%H:%M:%SZ") \
            .replace(tzinfo=datetime.UTC).timestamp() * 1000
    except Exception:
        asked_ms = 0
    if args.msg_ts < asked_ms - 300_000:
        sys.exit(f"REFUSED: message {args.msg_ts} was sent before the owner was asked about {args.id}")
    mutate(args, state, decided_by=src, decision_ts=args.msg_ts, decision_text=text)


def pending(args):
    """Rows still in `awaiting` — created but never triaged by anyone — and rows
    waiting on the owner's approval."""
    rows = load()
    asking = [r for r in rows.values() if r.get("state") == "needs-approval"]
    if asking:
        print(f"!! {len(asking)} AWAITING THE OWNER'S APPROVAL (asked in their direct chat):")
        for r in sorted(asking, key=lambda r: r.get("added", "")):
            print(f"  {r['id']}  {age_hours(r.get('needs-approval_at','')):.1f}h  "
                  f"{r.get('reporter_name') or '?'}: {(r.get('ask_note') or '').replace(chr(10), ' / ')[:300]}")
    sel = [r for r in rows.values() if r.get("state") == "awaiting"]
    if not sel:
        print("no untriaged rows")
        return
    print(f"!! {len(sel)} UNTRIAGED — nobody has read these:")
    for r in sorted(sel, key=lambda r: r.get("added", "")):
        txt = (r.get("text") or "(attachment only)").replace("\n", " / ")
        print(f"  {r['id']}  {age_hours(r.get('added','')):.1f}h  "
              f"{r.get('reporter_name') or '?'}: {txt[:300]}")


def show(args):
    rows = load()
    render(rows)
    sel = rows.values() if getattr(args, "all", False) else [
        r for r in rows.values()
        if r.get("state") in OPEN
        and not r.get("notified")]
    hours = getattr(args, "hours", None)
    if hours is not None:
        sel = [r for r in sel
               if (r.get("state") == "awaiting" and age_hours(r.get("added", "")) > hours)
               or r.get("state") == "fixed"
               or (r.get("state") == "told" and age_hours(r.get("told_at", "")) > hours)
               or (r.get("state") == "needs-approval" and age_hours(r.get("needs-approval_at", "")) > hours)]
    if not sel:
        print("none")
        return
    for r in sorted(sel, key=lambda r: r.get("added", "")):
        txt = (r.get("text") or "(attachment only)").replace("\n", " ")[:60]
        print(f"{r['id']}  {age_hours(r.get('added','')):5.1f}h  {r.get('state'):8}  "
              f"{(r.get('release') or '—'):14}  {(r.get('owner') or '—'):22}  "
              f"{r.get('reporter_name') or '?'}: {txt}")


ap = argparse.ArgumentParser()
sub = ap.add_subparsers(dest="cmd", required=True)
p = sub.add_parser("ingest"); p.add_argument("--dry-run", action="store_true", help="show what would be filed; write nothing")
p.set_defaults(fn=ingest)
sub.add_parser("pending").set_defaults(fn=pending)
p = sub.add_parser("list"); p.add_argument("--all", action="store_true"); p.set_defaults(fn=show)
p = sub.add_parser("stale"); p.add_argument("--hours", type=float, default=STALE_HOURS); p.set_defaults(fn=show)
p = sub.add_parser("claim"); p.add_argument("id"); p.add_argument("--owner", required=True)
p.set_defaults(fn=lambda a: mutate(a, "claimed", owner=a.owner))
p = sub.add_parser("answer"); p.add_argument("id"); p.add_argument("--text", required=True)
p.set_defaults(fn=lambda a: mutate(a, "answered", answer=a.text))
p = sub.add_parser("fixed"); p.add_argument("id"); p.add_argument("--release", required=True)
p.add_argument("--text", default=None)
p.set_defaults(fn=lambda a: mutate(a, "fixed", release=a.release, answer=a.text))
p = sub.add_parser("queued"); p.add_argument("id"); p.add_argument("--release", required=True)
p.set_defaults(fn=lambda a: mutate(a, "queued", release=a.release))
p = sub.add_parser("told"); p.add_argument("id"); p.add_argument("--release", default=None)
p.set_defaults(fn=lambda a: mutate(a, "told", release=a.release))
p = sub.add_parser("notify"); p.add_argument("id")
p.set_defaults(fn=lambda a: mutate(a, "closed", notified=now()))
p = sub.add_parser("annotate"); p.add_argument("id"); p.add_argument("--note", default=None)
p.add_argument("--platform", default=None); p.add_argument("--build", default=None)
p.set_defaults(fn=lambda a: annotate(a))
p = sub.add_parser("merge"); p.add_argument("id"); p.add_argument("--into", required=True)
p.set_defaults(fn=lambda a: merge(a))
p = sub.add_parser("ask"); p.add_argument("id"); p.add_argument("--note", required=True)
p.add_argument("--asked-ts", type=int, default=None, help="timestamp send.py printed for the question to the owner")
p.set_defaults(fn=ask)
for _verb, _state in (("approve", "approved"), ("decline", "declined")):
    p = sub.add_parser(_verb); p.add_argument("id"); p.add_argument("--msg-ts", type=int, required=True)
    p.set_defaults(fn=lambda a, s=_state: decide(a, s))
p = sub.add_parser("close"); p.add_argument("id"); p.add_argument("--note", default=None)
p.set_defaults(fn=lambda a: mutate(a, "closed", note=a.note))
a = ap.parse_args()
a.fn(a)
