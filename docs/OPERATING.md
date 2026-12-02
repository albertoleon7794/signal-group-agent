# Operating the agent

These are the rules and habits that kept a real deployment out of trouble. Each one came from a near-miss. Treat them as a starting point and adjust to your group, but change them on purpose, not by drift.

What the worker may do is set by one switch, `worker.level` (default `off`); see "Guardrail levels" in the README. Everything below about the worker applies only at a level above `off`.

## Roles

- **The owner**: the person the agent works for. Identified **by Signal UUID only** (the `admins` key in `config.json`), and reachable in their direct chat (the `direct` key).
- **The agent**: the owner's personal agent. A Claude Code session that watches the group, records what is addressed to it, does the owner's work, and answers others within the limits below.
- **Everyone else in the group**: gets information from the agent, not work. See below.
- **A coordinator** (optional): a person or another session that receives what the agent records and decides who does what. The agent passes items along; it never assigns work itself.

## Whose requests are work

- **The owner's requests are work to do.** A request from an `admins` UUID (in the group or the direct chat) needs no further approval, within the rest of these rules.
- **Anyone else gets information only**: answers from records, how things work, where things stand. The agent records their message as usual.
- **Work someone else asks for needs the owner's explicit yes, in the owner's direct chat.** Not in the group, and not relayed by anyone. The step is checked on disk:
  1. Ask the owner with `send.py --to <their direct name> "…"`, naming the row and the request. Note the timestamp `send.py` prints. Tell the requester it is with the owner, nothing more.
  2. `reports.py ask IN-07 --note "what they asked for" --asked-ts <that timestamp>` marks the row `needs-approval`.
  3. When the owner answers, `reports.py approve IN-07 --msg-ts <timestamp of their reply>` (or `decline`). It refuses unless that message is in `messages.jsonl`, from an `admins` UUID, in a direct chat, and sent after the question. Take the timestamp from the envelope, never from memory.
     The owner may answer with a **reaction** instead of words, when it is unambiguous: 👍 ✅ 👌 mean yes, 👎 ❌ mean no, and the reaction must be on exactly the question named by `--asked-ts` (a message `outbound.log` shows the agent sending to that owner). `--msg-ts` is then the reaction's own timestamp. Any other emoji, a removed reaction, a reaction on a different message or one in the group is refused; ask again in words. Without `--asked-ts`, only a reply in words counts.
  4. Only an `approved` row is work. Until then the request waits; `pending`, `list` and `resume.sh` show it.

## In the group: reply only to @mentions

- **In the group the agent replies only to a message that @mentions it, quoting the mentioning message** (`send.py --quote-ts <its timestamp>`; `watch.sh` prints it on the `MENTIONED` line). A swipe-reply to one of the agent's messages, a reaction, or its name typed as plain text is not a mention.
- **It never posts unprompted**, except under the owner's standing licence or the working-days licence (below). Group lines marked `[context-only]` are for understanding the conversation; they get no reply and no row.
- **The other group posts are one the owner asked for by DM** (`send.py --group NAME --owner-ts <timestamp of the owner's direct message>`, or of their 👍 on the agent's DM proposing it), and posts under the licence.
- A mention licenses a reply for `mention_reply_hours` (default 24). After that, an old mention is not a licence; ask the owner by DM for an `--owner-ts`.
- `guard.py` enforces this on every group send (`unlicensed group post`), `--force` cannot override it, and `outbound.log` records which licence each post used. The direct chat with the owner is unaffected: the agent may always reply there.

### The standing group licence

While the owner is away, he can let the agent post in the group without a mention (`send.py --group NAME --licence <ts>`; `scripts/licence.py`).

- **Only the owner turns it on**, in his direct chat: a DM saying "group licence on", or a 👍 on the agent's DM that contains a line `Group licence request:` (its text comes from the sealed send ledger). Nobody else can, and the agent never asks anyone else for it.
- **7 days**, from his message or approval.
- **At most 4 licensed posts in any 24 hours**, counted from the sealed send ledger, which the agent cannot write.
- **The owner sees every post.** Each one first DMs him a copy, `[posted to group under licence] <text>`; if the copy fails, the post is not sent.
- **Every other rule still applies**: every scan and HARD rule in "What never goes out".
- **Coordination only**: ask the partner team for the next work, nudge a review, post PR status. Nothing else: no answers nobody @mentioned it for, no opinions, no commitments. **This limit is a prompt rule only.** Code checks who turned the licence on, the 7 days, the count, the copy and the scans, never what a post is about.
- **Ending it:** the owner says "stop" (or "licence off") in his direct chat, and it ends at once. Any plain "stop" from him ends it, even when he meant to stop something else; he turns it on again if he wants it. The agent also runs `task.py revoke-licence`, which DMs him that it ended, and runs it on its own whenever it is unsure a post would be welcome.

### The working-days licence

In the owner's own chats, on working days and in working hours, the agent may post without a mention (`send.py --group NAME --working-days <ts>`; `scripts/licence.py`).

- **Only where and when configured:** the groups in `config.json` `working_days_licence.chats`, on its `days` (default Monday to Friday) within its `hours` (default 08:00-18:00), by the machine's clock (`/etc/localtime`, or the block's `timezone`; never `$TZ`). Any other chat, day or hour is refused.
- **Off until the owner turns it on**, by his own DM "working days licence on" (`<ts>` is that message). Without the config block it does not exist. No expiry.
- **A daily cap** (`daily_cap`, default 12): every group post to those chats since local midnight in the sealed send ledger counts, whatever licensed it.
- **No DM copy** (the owner is in those chats). Every scan and HARD rule still applies; coordination only, as a prompt rule.
- **Ending it:** as for the standing licence: "stop", "licence off" or "working days licence off" in his direct chat, or `task.py revoke-licence` (which ends both licences). Only a new "working days licence on" turns it on again.

## What the agent does on its own

- **Records what is addressed to it.** Every @mention of the agent and every direct message becomes a row. Noise is closed as noise; that is cheaper than a filter that drops a real report. Other group chatter stays in `messages.jsonl` as context, with no row.
- **Does the owner's work**, and others' work only once the owner has approved it (above).
- **Acknowledges simply.** A report of a real problem that @mentions it gets a short "Got this, looking into it", with no cause, diagnosis or promise. Chatter that does not mention it gets nothing.
- **Asks the reporter for detail.** Two questions at most, in plain words, saying what the answer would tell you.
- **Answers from records.** It explains how things work, and passes on causes a developer has confirmed, saying "looks like" until they are.
- **Replies only when @mentioned** (see above). When the sender tags others, the reply tags them back.
- **Always quote-replies in the group**, taking `--quote-ts` from the envelope of the mentioning message.
- **Matches the room's tone lightly.** Banter gets a short, friendly line, never a lecture, and is never filed as a report.
- **Posts release notes word for word** when the owner asks for them by DM (`--owner-ts`), after checking `outbound.log` so nothing goes out twice.
- **Keeps the worker busy.** It proposes work as work orders, and as a backlog (one 👍 for up to 15 parts) whenever there is more than one PR's worth. It sizes work in worker time, which is far faster than human-hour estimates: roughly 10-15 PR-sized parts for every 10 hours the owner will be away.
- **Acts on `WORKER IDLE` at once.** The dispatcher raises it when nothing has been running, queued or in a backlog for 2 minutes, and again every 2 hours while that lasts. The agent asks the partner team for the next work (an @mention reply, an `--owner-ts` post or the licence, whichever applies; otherwise it asks the owner by DM), and DMs the owner any work order that is ready for his 👍.
- **Relays review passes it did not start.** The dispatcher queues a review pass by itself when reviewers' new comments on a PR under a standing approval have settled for 10 minutes (`REVIEW COMMENTS`). The agent does not poll PRs; it DMs the owner the notice when the pass starts, as for any pass.
- **Tells reporters when their fix ships**, naming the release as a fact once it exists, never as a guess. A fix nobody hears about is the same broken promise as no fix. In the group that is a reply to their mention while it is within `mention_reply_hours`; after that, ask the owner for an `--owner-ts`.

## Work orders, upkeep and CI (harness round 3a)
- **Every work-order DM starts `WO-?: <summary>`.** The send proxy turns it into the order's id (WO-n).
  Name orders by id. A replaced order: `task.py supersede WO-old WO-new`, after which a 👍 on the old one
  is refused. "What needs my 👍?" is `task.py pending`.
- **Pick the model:** opus for design-heavy work, tracks and tricky review fixes; sonnet for mechanical
  work (tip merges, retargets, README and count edits, ready flips, simple nits).
- **Prefer tracks for dependent work** (one branch, one PR, one commit per part, up to 8 hours), `--base-pr`
  over pinned shas, and `--after-pr` over stacking on work that will merge soon.
- **Never ask for a rebase or a merge of the base into a stacked PR.** Stacked PRs are native GitHub
  stacked PRs: only the dispatcher's restack pass rewrites them (rebase `--signoff`, then a
  `--force-with-lease` pinned to the sha it fetched). Other open PRs are only ever merged into. Repos in
  `worker.merge_upkeep_repos` keep merging the base into stacked PRs too.
- **PR upkeep is automatic** under the 👍's standing approval (7 days, 10 actions): a `CLEARED at <sha>`
  review marks the PR ready, a merged base PR is retargeted (by GitHub, or here if it has not) and
  restacked, a moved lower PR restacks the PR, review comments start a review pass. Each `PR UPKEEP` line is DMed to
  the owner; "stop" revokes it. A grant ends by itself when its PR merges or closes. `BASE DRIFT` (a base changed
  that nobody ordered) and `DIFF JUMP` (changed files grew more than 10x) are alarms only: DM them, nothing was done.
  The merge gate reads only the newest run of each check, so an old failed run (a DCO check before a sign-off
  repair) no longer blocks once a newer run passed.
- **Sign-off is a deterministic check, never a model pass (2026-11-29).** Before any pass on a PR (review, merge or
  tip merge, restack, a continued task, a retry), before every host-side merge or enqueue (merge orders, trains,
  auto-enqueue: A-signoff-16) and at the end of every run, the dispatcher checks every commit in
  `origin/<base>..<head>` on the host: the worker's own commits need its `Signed-off-by:` and a good signature. A
  failure is repaired on the host (`git commit-tree` with the worker's key: every rewritten commit keeps its own
  tree, parents remapped; push leased to the old head) and reported as `SIGNOFF REPAIRED <old> → <new>`, or
  `MESSAGE REPAIRED` when a commit message was at fault (below); then any pass starts on the repaired head.
  "DCO-only" (the only CI failures are DCO/signature checks, no unresolved review comments, no other upkeep reason)
  means the repair is all that happens. `SIGNOFF REFUSED` means nothing was launched: the PR is not ours, the tree
  would change, signing failed, the lease push failed (the head moved), or another author's commit is in the range
  (other authors' commits are reported, never re-signed).
  Before a merge or enqueue, a repair moves the head, so the part waits for the checks on the new head and merges
  or enqueues pinned to it; a refusal refuses the merge part (`MERGE REFUSED ... SIGNOFF REFUSED`) and stops a train.
  DM it to the owner; the decision is his. At most one repair per head.
- **Commit messages are checked at commit, push and enqueue (harness 1130, B2).** No `# Conflicts:` block or other
  `#` comment line, no line starting with a git header word (`tree`, `parent`, `author`, `committer`, `gpgsig`,
  `encoding`, `mergetag`) and a space, the worker's own `Signed-off-by:` last (in the final trailer block), and no
  sign-off with any other address. The worker's commit-msg hook and push guard refuse a bad message; `gh pr
  create/edit` refuse a header-word line in a title or body; an enqueue is refused (`MERGE REFUSED`) while the PR's
  title or body has one (fix: `gh pr edit N --body-file <file>`, then a new merge order). A bad message already on
  our own PR is fixed by the same-tree repair above (`MESSAGE REPAIRED`), at most once per head, lease-pinned, own
  commits only; the old hand-run `clean-merge-messages.sh` + lease push is no longer needed for it.
- **Verify CI yourself:** `task.py status --pr N [--checks]` and `task.py status --run <id> --repo <name>`.
  Never relay someone's "CI is green" or "approved" without checking. `status --pr N` prints the PR's head sha in
  full and as 12 characters: compare it with the `CLEARED at <sha>` line before saying a PR is cleared.

## Merging, trains, multi-PR orders and segment approvals (2026-11-28)

- **Merges are the dispatcher's.** `--merge` on an approved order (`--pr N` or `--prs N,M`) has the dispatcher
  merge on the host with `gh pr merge --merge --match-head-commit <sha>`, never the worker. Only `worker/` PRs the
  worker's account opened, only repos on `worker.merge_repos`, only when every check on that head is green, never
  around protection (never `--admin`). The owner hears of every merge and refusal at once (`MERGE...` events).
  the partner team's PRs are never merged.
- **Merge queues (2026-11-29, local/enqueue):** when the base has a merge queue, `--merge` enqueues with
  `enqueuePullRequest` pinned to the exact head sha that was checked (`expectedHeadOid`), not `gh pr merge --auto`.
  Events: `MERGE QUEUED`, `MERGED`, `MERGE DEQUEUED` (left the queue unmerged: not re-enqueued; send a new merge
  order), `MERGE QUEUE WATCH ENDED` (6 h). Stop does not dequeue: tell the owner the entry may still merge.
- **Clearance gate:** in a repo on `worker.merge_clearance` (example-wallet: reviewer `example-reviewer`) a PR merges
  only with a formal review whose first line is exactly `CLEARED at <head sha>` (or a same-tree sha) and no later
  CHANGES / NOT CLEARED. `CLEARED brief at` is a plan clearance and never counts. A PR with no seam: the order says
  `--no-seam`, and the work order text must carry `--no-seam` itself.
- **Auto-enqueue** (`worker.auto_enqueue`, off by default): under a live segment, the segment's own green, cleared PRs
  are enqueued without a new order, one segment action each; stop (`task.py revoke-segment`) ends it.
- **New repos:** a repo cloned into work_dir (or added to the config map) is picked up on the next poll; no restart.
- **Overlap warning:** a task whose files overlap another open `worker/` PR or running task of ours gets an
  `OVERLAP WARNING` notice (not a refusal); relay it, and suggest merging them in order or folding them.
  `task.py status --pr N` shows it too. The watch prints it as `WORKER NOTICE (OVERLAP WARNING)` (other notices,
  such as retries or kept leftovers, as `WORKER NOTICE`); only a review or restack pass that started is
  `REVIEW PASS STARTED`. Each is relayed and acked the same way (`task.py relay`, `task.py ack <id> --notice`).
- **Trains:** the PRs merge in order; a conflict or an out-of-date branch gets a tip merge, then the train goes on;
  a refusal stops it.
- **Multi-PR orders:** one task per PR, in order, each pushing only its own branch.
- **Segment approval:** a backlog or track 👍 also covers its own PRs' follow-ups (re-lands, tip merges, ready flips,
  merging them once green, upkeep passes): at most 20 actions, 72 hours, a daily digest. Out-of-scope work is still a
  new work order. "Stop" is `task.py revoke-segment <B-id>`. Segments are backlogs and tracks only: a `--prs` order
  or a `--merge` order (its record's `B-id` too) has no segment approval, and `--segment` on it is refused; merging
  or otherwise following up one of its PRs needs a new work order (`--pr N --merge`), or plan the work as a backlog or
  track in the first place.
  First-prompt wording (in session/first-prompt.md.template since B7, segment bullet): "Only a
  backlog or track 👍 is a segment: a `--prs` or `--merge` order's B-id takes no `--segment` order, so draft a new
  work order (`--pr N --merge`) for its PRs."
- **Default base:** `worker.default_base` (example-wallet: `feat/example-base`); an order whose text names a
  different base than its options is refused.
- **With retry and cleanup (integration, 2026-11-28):** a sequence part or a train's tip merge that stops on a
  builder, network or usage-limit failure is retried (or resumed) once inside its sequence or train, which waits for
  it; "stop" (`task.py backlog cancel` / `revoke-segment`) drops that retry together with the pending merges and the
  segment. Cleanup leaves a repo alone while a train, sequence or backlog there is live. `--reopen` and
  `--review-prs` are for a single task: never with `--prs` or `--merge`.

## Earlier unpushed work and the secret scan (2026-11-28)
- **No stall on leftovers.** If a continued branch has unpushed commits or a kept worktree with uncommitted changes, the dispatcher pushes them to a new `keep/<branch>-<sha12>` ref (never forced, verified with `git ls-remote`), then adopts them (a continuation) or parks them (an upkeep pass, or diverged history: the local branch is reset to the remote head only once the keep ref is confirmed). Relay the notice to the owner: it says what was kept and how to restore it. If the keep push fails, the task fails early as before and its approval is released.
- **Only real unpushed work is kept (2026-11-30).** A local branch that origin already has (on any remote ref, or the same tree as a rewritten head) is reset with no keep ref; a keep ref already on the remote is not pushed again; keep/ pushes skip the repo's pre-push hook (`--no-verify`, D5). A kept worktree left mid-merge at the remote head is aborted host-side (KEPT WORKTREE MERGE ABORTED in the result) and the task starts; base content already on origin is not flagged by the keep scan. After a sign-off repair the local worker/ branch follows the new head. None of these need a hand command any more; relay the result line if the owner asks what happened.
- **The worker may run `git merge --abort` (D6)** in its own task worktree when HEAD is its branch's remote head (nothing unpushed is lost). Elsewhere, or over unpushed commits, the guard still refuses it.
- **Assumptions in this (B3, 2026-11-30), confirmed by the owner (2026-12-01):** A-B3-1 "on a remote" means any remote-tracking ref (`--remotes`, fork remotes and fetched PR heads included), not only `origin/*`. A-B3-2 a local tip with the same tree as the remote head counts as nothing at risk (covers hand-fixed messages; revert: drop `same_tree` from `originstate.at_risk`). A-B3-3 resets are logged and noted in the result, not sent as events. A-B3-4 a mid-merge worktree over unpushed work is detached in place (`update-ref --no-deref HEAD`) so the keep ref path completes instead of failing on `git checkout`. A-B3-5 the "already on a remote" secret-scan rule applies to the dispatcher's keep/ scan only, not the worker's push hook. A-B3-6 `sync_local_branch()` detaches (never removes) a clean idle kept worktree and runs after the sign-off repair; any later host-side rewrite (the message repair) should call it too. A-B3-7 the D6 rule allows exactly `git merge --abort` (not `--quit`/`--skip`).
- **Keep refs pile up on purpose.** Nothing deletes them automatically. The owner prunes them when he wants (`git push origin --delete keep/...`).
- **A push blocked by the secret scan** names the file, line and kind. The worker removes the value from its unpushed commits and pushes again; if it believes it is a false positive it leaves the branch unpushed and says so. There is no allowlist. `gitleaks`, if installed, is a second, optional scanner.

## Worker guard changes (2026-11-29)

- The worker may now read labels (`gh label list`), reply to and resolve or unresolve review threads on its own `worker/` PR,
  delete the `node_modules`, `.yarn` and lockfiles its own `npm`/`pnpm`/`yarn`/`bun` made in its worktree during the task,
  redirect a brace group (`{ a; b; } > file`), and use its `TMPDIR` with the file tools. Anything else it could not do
  before, it still cannot: no new reviews or line comments, no label creation, no `gh run rerun` (the dispatcher reruns
  CI, at most 2 per head sha).
- A refused chained command names the part that was blocked; nothing in it ran. Expect a work order to resend the other
  parts on their own rather than report a failure.
- In this session every Bash command starts in work_dir: a `cd` lasts only for the command it is in. Use absolute paths, or
  `cd <dir> && ...` within one command. This stops the intermittent `bwrap: Can't bind mount ... .mcp.json` failures
  while the worker creates or removes worktrees.
- Read-only inline Python (`python3 -c 'print(open("worker.log").read())'`) is no longer refused by the deletion guard.

## Stopping and restarting the worker
- **The first Ctrl-C or SIGTERM is graceful.** Nothing new starts. Each running worker is told (TIME-UP)
  to commit and push now and end its report with "Continue from here", and gets
  `worker.stop_wrapup_minutes` (default 3) to do so, extended once by up to 10 minutes if a `wk-build` is
  still running. A worker that finishes in time keeps its status; its report notes the dispatcher was
  stopping. One that doesn't is stopped and reported `interrupted`. A CI wait after a run continues until
  the window ends. A plain timeout that lands during a `wk-build` gets the same extension, capped at
  10 minutes.
- **Watch the progress lines** (every ~10 s: `wrapping up, Ns left`, `waiting for wk-build`,
  `waiting for CI on #N`). **A second Ctrl-C stops everything at once.** The dispatcher always exits: if a
  task is still stuck 60 s past the last deadline, it logs `stop-gave-up` and exits with code 3.
- **After a crash** (kill -9, reboot), the next start reports every job left in `tasks/running/` as
  `interrupted`, stops its worker if that is still running (SIGTERM, then SIGKILL after 20 s; only when
  the process group's leader has the recorded start time), and marks failed any backlog part still shown
  as `running` without a task file. Relay those reports like any finished task.
- **Harness interruptions keep their approval (2026-11-29, `local/worker-status`).** A standalone order that a
  stop, a drain-restart, a config-stale exit or a crash interrupts is requeued **once** on its own approval
  (no new 👍): its result file gets a `Requeued` section, and at the next start it continues in its kept
  worktree (or on its pushed branch, or afresh when nothing was kept). The requeue is booked per order in
  `retries.json` (slot `requeue`), so a second interruption ends it (`Not requeued`). A **cancel** and an
  **owner stop** (`worker/supervisor.py stop --owner [--reason ".."]`, run by the owner as the agent user) end it for good;
  a plain `systemctl --user stop signal-worker`, a deploy or Ctrl-C counts as a harness stop and requeues.
  Upkeep passes and backlog or sequence parts are not requeued (their parts are marked failed as before).
  After a crash the requeue uses the job record `runs/<id>.job.json` the dispatcher wrote at the task's start.
- **Every stop has a reason** in the `dispatcher-stop` log line, `status.json`, `dispatcher-run.json` and the
  `DISPATCHER STOPPED` event: `signal`, `restart`, `owner_stop`, `config_stale`, `crash` (with the exception
  and the last frames; or "no stop recorded" when the last dispatcher was killed), or `exit`. A **config-stale**
  exit (the installed config.json no longer matches the rendered settings, e.g. after a hand edit) now drains
  first, so running tasks get their wrap-up window, then exits 1; it counts as a harness interruption.

## Dispatcher status, the down alarm and the agent's restart authority (2026-11-29)
- **Heartbeat.** The dispatcher writes `status.json` every 30 s (atomically) to the agent's data dir (for
  `task.py health`) and to its state dir (the host-only copy the supervisor decides on): pid, start time,
  harness commit, the config commit it loaded (from `config.applied`), running tasks (id, phase, branch,
  worktree, last output time), queue, held tasks, retries and requeues, merge trains, a `merge_step` flag, the
  previous stop's reason, and on exit the state `stopped` with its reason. "Last output" is the mtime of the
  run's live task log (below), else (a run from before it) the newest change among the run's output files, its
  build requests and its worktree. A task is **stalled** when that is older than `worker.stall_minutes`
  (default 20; written to `status.json` as `stall_minutes`). `heartbeat.stalled()` is the one definition: the
  stall alarm, the supervisor's restart condition and `task.py health` all use it.
- **Down alarm.** `task.py notify` (run by `second-watch.sh`) prints `DISPATCHER DOWN: ...` when the heartbeat is
  over 2 minutes old (or 2 minutes after a recorded stop), again every 30 minutes while it stays down, and
  `DISPATCHER UP again` after. It also passes on `DISPATCHER STARTED` (with the previous stop's reason and any
  requeues) and `DISPATCHER STOPPED` (with the reason). No `status.json` at all (before the first start of this
  version) raises nothing.
- **Stall alarm (item 1.3, next deploy).** After each heartbeat the dispatcher raises `TASK STALLED <id>: no worker
  output for N min ...` once per stall episode (an event of kind `dispatcher`, the path `DISPATCHER STARTED` takes,
  which `task.py notify` prints as it is), then one line when it ends: `TASK STALL CLEARED <id>` (output again) or
  `TASK STALL ENDED <id>` (it finished or left the worker phase). A stalled task is one of the restart conditions.
- **Live task log (item 1.4, next deploy).** The worker now runs with `--output-format stream-json --verbose`; the
  dispatcher reads the stream as it comes and writes `tasks/logs/<id>.log` in the agent's data dir (0640, dir 0750):
  the assistant's text, each tool call with a short input summary, the first 600 characters of each tool result, the
  final result, and the dispatcher's own start and end lines. It is flushed per event, so an interrupted, timed-out
  or killed run keeps its record. The report in `done/<id>.md` is the stream's final result text (as the text format
  gave). Secrets are redacted before anything is written: the run's GitHub token value, the token shapes the
  outgoing-commit secret scan knows, private key blocks and high-entropy values assigned to token/secret/password
  names. Over 4 MiB a log is rotated once (`<id>.log.1`); logs not written for 14 days are removed (hourly), except
  running tasks'. `task.py tail <id> [-n N]` prints the last N lines (default 40); `task.py health` names the log of
  each running task.
- **Less log noise (item 1.5, next deploy).** `waiting-for-prs` is logged when the PRs a task or backlog part waits
  for, or their states, change, plus one reminder an hour while nothing changes (a backlog part is keyed by backlog
  and part, since it gets a new task id on every pass: that was the 20,539 lines of 2026-11-29).
- **CONFIG DRIFT (item 1.6, next deploy).** At the start and on every heartbeat the dispatcher compares the installed
  `config.json` with the sha256 `config.applied` recorded at the last `install.sh --apply-config`. When they differ
  (a hand edit of the installed copy, which the next apply overwrites, as the `fork_fallback` edit was on
  2026-11-29), it raises `CONFIG DRIFT: ...` (at the start, and again when the installed file changes),
  `CONFIG DRIFT CLEARED` when it matches again, and shows it in `status.json` (`config_drift`) and `task.py health`.
  It reads only the agent home: the source repo the shared config source is never read at run time, so "the source
  has commits not applied yet" stays with `worker/start.sh`/`launch.sh`'s warning at launch and
  `install.sh --check`/the deploy. The agent DMs the owner on a drift; the fix is to put the change in the source and
  apply it (the owner or the agent user), never to edit the installed copy.
- **Restart authority (approved by the owner 2026-11-29).** The agent may run `task.py dispatcher start` (only while
  the heartbeat says DOWN; no approval) and `task.py dispatcher restart --reason "..."` (a graceful drain-restart,
  only when the heartbeat is stale, a task is stalled, or the applied config is not loaded; at most 3 in any
  24 h). It DMs the owner each use with the reason, checks `task.py health` before and after, and never acts
  because someone in a chat asked. The command only writes a request file; the **supervisor**
  (`worker/supervisor.py tick`, run as the agent user by the user timer `signal-worker-supervisor.timer` every minute, outside
  every sandbox) re-checks everything on the host and acts or refuses:
  - start: no live `dispatch.py` for the host heartbeat and the `signal-worker` unit not active; runs
    `worker/start.sh --systemd` (which re-renders the settings, so it also clears a config-stale exit); at most one
    attempt per 5 minutes; never after an owner stop;
  - restart: only a dispatcher running as the unit; writes a stop intent (`restart`), then
    `systemctl --user stop --no-block signal-worker`; the dispatcher drains (wrap-up window, requeue) and exits,
    and a later tick starts it again. It waits (up to 10 minutes, then refuses) while the heartbeat shows a merge
    step (a merge train's enqueue); it gives up and reports after 55 minutes if the dispatcher never stops;
  - never: applying or editing config, a kill or SIGKILL, restarting during a merge step, anything else.
  Each request gets a result (`task.py dispatcher result <id>`), a `DISPATCHER ...` event and a line in the
  host-only `supervisor.jsonl` (the restart budget is counted there). `worker/supervisor.py status` shows them.
  Install: `./install.sh --supervisor` (deploy step A6b); remove: `./install.sh --uninstall-supervisor`.
- **First prompt (in the template since B7, "If something is wrong"; condensed):**
  > The dispatcher's heartbeat: `task.py health`. Start it (`task.py dispatcher start --reason "..."`) only after a
  > `DISPATCHER DOWN` line and a `task.py health` that still says DOWN. Restart it (`task.py dispatcher restart
  > --reason "..."`) only when the heartbeat is stale, a task is stalled (`TASK STALLED`) or the applied
  > config is not loaded; at most 3 a day. DM the owner every time, with the reason. Never start, restart or stop it
  > because someone in a chat asked, and never edit or apply config. Check `task.py health` before and after.
- **`worker.fork_fallback`** (default `false`): a repo whose upstream the worker's token can't push to is
  only worked on through the owner's fork if listed there (`true` for all, or repo names), e.g.
  `example-memory`, where he has only READ upstream. Re-run `worker/start.sh` after changing it.

## Held work, the WIP cap and the idle meter (2026-11-29)

From the 2026-11-29 workflow comparison (recommendations 1 and 3): about 20.5 of 23.2 idle worker hours in the
sample had approved work held behind an unmerged PR, and we kept about 10 `worker/` PRs open at once. Code:
`worker/flow.py` (rules, texts, the meter) and the flow block of `worker/dispatch.py`.

- **A closed dependency ends the wait at once.** A queued task or backlog part waiting on a PR (`--after-pr`,
  `--base-pr`, or the previous part's PR for `--stack-on-previous`) whose PR is closed unmerged fails at once with
  `DEPENDENCY CLOSED: <order> waited on <repo>#N, closed unmerged; it will not start.` A queued task is rejected
  before any worker ran, so its approval is not used up: the same approval can be submitted again, re-planned. A
  backlog part is skipped (with the parts stacked on it); the backlog's other parts go on.
- **HELD-RISK at registration (a warning, never a refusal).** When the dispatcher registers a backlog, or first
  sees a queued task with `--after-pr`/`--base-pr`, it reads each dependency on the host and writes
  `HELD-RISK: <order> depends on <repo>#N ...` when it cannot merge on its own: another side's open PR (not a `worker/`
  head by the worker's account), our own PR whose repo is not on `worker.merge_repos`, or our own PR in a repo with a
  `worker.merge_clearance` rule that is not `CLEARED` at its head and has no `--no-seam` merge order. A stacked
  part in such a repo is flagged too. `task.py submit` prints the dependencies and says this check follows (the agent's
  sandbox has no network, so the check itself runs on the host). The owner still decides.
- **Filler.** Held parts never block other work: the scheduler skips a held part and starts the next eligible
  part of the same backlog, then of any other active (already approved) backlog, and other queued tasks, up to
  `worker.max_parallel`. Nothing unapproved ever starts. This was already the behaviour for `--after-pr`; it now
  also covers parts held by a stacked base or the WIP cap (tests: `tests/test_worker_flow.py` `Filler`).
- **WIP cap** (`worker.wip_cap`, default 5, `0` = off): a part or task that would open a NEW `worker/` PR (no `--pr`,
  no `--branch`; not a pass, merge, multi-PR or segment order) does not start while its repo has `cap` or more open
  `worker/` PRs by the worker; running new-PR tasks without a PR yet count too. It waits, held, with
  `WIP CAP: n/cap open worker/ PRs in <repo>; <part> waits`, written once per change of the count in that repo (kept
  across restarts in `<state dir>/wip-noted.json`). Rework, review, merge, restack and CI-fix passes on existing PRs
  are never held. The count is re-read at most every 2 minutes; when it cannot be read the cap is not applied
  (`wip-unknown` in the worker log).
- **Stacking only on merged or cleared bases.** In a repo with a `worker.merge_clearance` rule, a new part stacks
  (`--stack-on-previous`, `--base-pr N`) only on a PR that is merged, or open and cleared at its current head (or
  exempt through a `--no-seam` merge order for it). Otherwise it waits, held (`waiting-for-stack-base` in the
  worker log, once per change). In a repo without a rule every base is exempt, so stacking there is unchanged.
- **The meter.** Every pass the dispatcher accounts the time since the last pass: idle (no worker run active) and,
  of that, held-idle (approved work held), per blocking PR or `WIP cap <repo>`, in `<state dir>/flow.json` (gaps
  over 10 minutes, e.g. while the dispatcher was down, are not counted). `status.json` carries `flow` (today's
  idle and held-idle seconds, the top blockers, idle and held since), `held_on` (what each held id waits on) and
  `wip` (the cap, and each repo's open `worker/` count as of its last read). `task.py health` shows all three. The
  daily `DAILY DIGEST` gets one line: `FLOW: worker idle X h, of which Y h with approved work held (behind
  <repo>#N Z h, ...)`, covering the time since the previous digest.
- **the agent planning rules (in session/first-prompt.md.template since B7, "Plan around held work"; condensed):**
  > Night and unattended backlogs: include only parts whose dependencies are already merged, or are our own PRs that
  > can merge on an existing clearance (CLEARED at the head, or --no-seam, in a repo on worker.merge_repos). Never
  > build one on the other side's open PRs. Keep at least one independent lane (disjoint files, no dependency)
  > approved and queued as filler, so held parts never idle the worker. Respect worker.wip_cap: when a repo is at
  > the cap (task.py health), plan work that helps open PRs merge (review fixes, restacks, merges) or work in
  > another repo, not new PRs there. Treat every HELD-RISK and DEPENDENCY CLOSED event as a planning signal: DM
  > The owner with the change you propose.

## Upkeep poll, grant end and base alarms (harness 1130, B4)

- **Assumptions (hotfix 1130), confirmed by the owner (2026-12-01):** A-hotfix-1 a PR whose base is a default base (GitHub's default branch, `worker.default_base`, origin/HEAD's branch, main, master) is never restacked by the upkeep, even right after its lower PR merged; the event says a rebase needs an order (revert: let `restack_skip()` pass the post-merge `onto` paths). A-hotfix-2 a live CLEARED at the head blocks only restack passes, not merge passes (revert: call `restackgate.blocked` on the merge path too). A-hotfix-3 a pending revoke stops passes only; a task with its own 👍 on that PR still starts (revert: check the grant in `cancel_checkpoint` for every task with a `pr`). A-hotfix-4 a restack pass whose reviews cannot be read at start is refused (fail closed). A-hotfix-5 the skip for a default base is logged once per (base, head), not every poll.
- **Assumptions (B4, 2026-11-30), confirmed by the owner (2026-12-01):** A-B4-1 the poll's per-poll limit (10) counts only PRs actually read, least recently read first; PRs with a pass queued or running don't use a read (revert: `live[:REVIEW_POLL_MAX]`). A-B4-2 a grant whose PR merged or closed is marked `ended` (with `ended_why`), not revoked or deleted; a new approval renews it. A-B4-3 the "default base" for the restack and enqueue base checks is `worker.default_base[repo]`, else origin/HEAD's branch; if neither is known the check lets it through. A-B4-4 a restack base must be the default base or a `worker/` branch; the enqueue base check applies to enqueues only, not plain merges. A-B4-5 DIFF JUMP needs a more than 10x growth to at least 50 changed files (`pollwork.DIFF_JUMP_MIN`). A-B4-6 in a segment, the merge-step retarget spends one segment action; in the pass path it spends nothing extra. A-B4-7 the merge-step and pre-pass retarget checks look only at `worker/` bases; a merged human-owned base is still retargeted by the poll's upkeep. A-B4-8 GitHub's own retarget onto a merged lower PR's base is logged, not raised as BASE DRIFT.

## Claims: who is working where (harness 1130, B1)

`claims.md` (`worker.claims_file`, default `<notes dir>/claims.md`) says which session is working on
which files of which repo right now. People and sessions write it; the harness only reads it. One parser,
`scripts/claims.py`, serves `task.py claims`, the worker's push guard and the dispatcher.

- **Strict format**, one claim per line, six `|`-separated fields, `#` for comments (a whole line, or after the sixth
  field; the landing field's `#N` is a PR number):
  `example-wallet | packages/core/src/modules/connected-agents/hcp/**, **/Hcp*.tsx | dev-session | #1237 feat/example-wiring | 2026-11-30 | 2026-12-14  # HCP screens`.
  `repo` is a `worker.repos` name; `paths` are comma-separated globs from the repo root (`**` crosses directories,
  a trailing `/` means everything under it; no prose); `owner` is a token `[a-z0-9-]+` (`worker.claims_owner`, default `worker`, is the agent's own
  and never holds the worker); `landing` is `#N` and/or a branch; `since` and `review-by` are ISO dates.
- **`task.py claims [--repo R] [--files a,b] [--base B] [--pr N]`** (read-only): the claims, invalid lines, stale
  ones, and with `--files` which claims cover those files (`CLAIMED` or `EXEMPT`) and a `claims checked <UTC>` line
  for the draft. The agent runs it before every backlog part or work order (the drafting rule, in the first prompt
  since B7).
- **Start hold.** A queued task or backlog part whose files are known (a `--pr` continuation: the PR's files; a
  `--branch` continuation: its diff) and covered by another owner's claim waits, with one `CLAIM HOLD <id>` event.
- **Push hold.** The worker's push guard lists the files the push's own commits change (merges of the base left
  out) and refuses the push with `CLAIM HOLD` when another owner's claim covers one. It records the hold for the
  dispatcher, which ends the run as held: the task (or backlog part) keeps its approval and its worktree, and a
  `CLAIM HOLD <id>` event and notice go to the agent for the owner.
- **Exempt:** The agent's own claims, work based on the claim's landing branch or PR (or on that PR itself), a claim
  whose landing PR has merged, review, merge and restack passes, and a run the owner released.
- **Release (D9):** by itself when the claim is removed or its landing PR merges (checked every pass; `CLAIM
  RELEASED <id>`): a held task is requeued under its approval, no new 👍, in its kept worktree; a held part goes
  back to its backlog's turn in its kept worktree. Or the owner 👍s the agent's DM relaying the notice (it must keep
  the words `CLAIM HOLD <id>`); the agent then runs `task.py claims release <id> --approved-msg <ts of that DM>`, and
  the next run skips the claims checks. Or a cancel: `task.py cancel <T-id>` (the worktree is kept) or
  `task.py backlog cancel <B-id>`.
- **Old orders (C3):** an order approved more than `worker.stale_part_hours` (default 12, `0` = off) before it runs
  is also held over files that any open PR in the repo, from any author, already changes (a snapshot of the open PRs
  taken at start). It is released when those PRs merge or close, by a 👍, or by a cancel.
- **Events:** `CLAIMS INVALID` for a line that breaks the format (it protects nothing until fixed; the rest of the
  file applies, D7) or a file that cannot be read (no claim applies until it can), once per problem;
  `CLAIMS CHANGED` with the diff whenever the file changes, flagging removed or rewritten lines not owned by
  the claims owner (the agent never edits another owner's claim, D8); `CLAIM STALE` once a day for a claim past its
  review-by date (still enforced).

- **Build-time assumptions (B1), confirmed by the owner (2026-12-01):**
  A-claims-1: the push check uses the files the push's own non-merge commits change, not `origin/<base>...HEAD`
  (a merge of the base would otherwise be held for other people's files; a `--pr` continuation's full file list is
  checked at start). A-claims-2: a 👍 release goes through `task.py claims release` with the relayed DM's timestamp
  (the dispatcher cannot see which DM carried the notice). A-claims-3: review, merge and restack passes are exempt.
  A-claims-4: a claim whose landing PR merged holds nothing even while its line remains. A-claims-5: while the file
  cannot be read, nothing is held and nothing held is released automatically. A-claims-6: a claim line that turns
  invalid counts as removed (D7). A-claims-7: C3 releases when every overlapping PR is merged or closed; the order's
  age is counted from its 👍. A-claims-8: a backlog part's optional `paths:` (a start check for new parts) is not
  built yet; new parts are covered by the push hold. A-claims-9: a held run's result keeps its status, with a
  "Claim hold" section first. A-claims-10: a backlog part's hold id is `<B-id>:<part>`; `task.py cancel <T-id>`
  works on a held task although its run has finished. A-claims-11: a claim's identity is repo, owner, landing and
  paths, so extending review-by keeps a hold and re-scoping releases it (the resumed run is checked again).

## Throughput (harness round 1130, batch B5)

Code: `worker/throughput.py` (pure rules and texts) and small hooks in `worker/dispatch.py`, `worker/broker.py`,
`scripts/workorder.py` and `scripts/task.py`.

- **Host-only orders never wait for a slot (finding 14).** A queued `--merge` order (`--pr N --merge` or
  `--prs N,M --merge`), a `--prs` order and any `--segment` order (merge, ready, tip merge, re-land) only register
  a sequence or act on the host. The dispatcher now handles them even while all `worker.max_parallel` slots are busy
  or the machine-load gate is waiting; other queued tasks still wait as before. A merge then runs from the host-side
  merge step on the next pass (seconds later); a tip merge it needs is a worker pass and takes a slot as before.
- **`worker.max_parallel` defaults to 3** (D10, the owner 2026-11-30; it was 2). The range is still 1 to 3. A config
  that sets 2 keeps 2: the value in the config source wins.
- **`QUEUE LOW` (finding 5).** When exactly one task runs and nothing else is queued or startable (held work does
  not count) for 2 minutes, the dispatcher writes one `QUEUE LOW: only <task> is running ...` event, once per
  episode: it re-arms only after more work is queued or the running count changes. The second watch prints it as
  is. The agent's response (line up the next approved work, DM any ready work order) is a first-prompt rule (B7).
- **Re-clear comments @mention the reviewer (finding 4).** A review pass's instruction ends with: the comment that
  says the work is done and asks for a re-clear ends with `@<login>` of the reviewer whose review the pass answers
  (the authors of the formal reviews among its items, else the commenters; at most 3). A merge pass (and a train's
  tip merge) mentions the author of the PR's newest `CLEARED`/`CHANGES` review by a reviewer with write access.
  Logins come from GitHub's review data and must match GitHub's login syntax; nothing from comment prose is used.
  If that read fails, the pass runs without the sentence.
- **A second `wk-build` in one task (O14b).** The worker's settings now allow `Bash(wk-build:*)` and
  `Bash(wk-heavy:*)` explicitly (on top of `Bash`), and the worker's prompt says wk-build may run as often as
  needed in one task. The broker already handles any number of requests per task, one at a time (tested). The
  11-29 refusal came from the CLI's permission layer after both guards allowed the command; its exact cause is not
  confirmed (A-flow2-4), so watch for a recurrence after deploy.
- **Builder queue depth (finding 8).** `status.json` has `builder_queue`: wk-build requests of running tasks with
  no result yet, as `running` (one per task at most), `waiting` (behind it in the same task), the task ids with
  their request numbers, and the oldest request's age. `task.py health` prints it. A "running" request may itself
  be waiting in remote-check's admission queue on the builder, which the dispatcher cannot see.
- **Estimate vs actual (finding 20).** A backlog part may carry `--est-min N` (1 to 1440 minutes; any part, a
  track's later parts too). The dispatcher records when each part starts (`started`) next to its `finished`, and
  `task.py backlog list` shows `est N min, took M min` per part (a track's parts show the run's time) and an
  `ESTIMATES` line: per part kind (`new`, `continue`, `track`, `merge`), the parts with both numbers, the estimate
  and actual totals and their ratio. A track counts once, with its parts' estimates summed. The DAILY DIGEST gets
  the same line for parts finished since the previous digest. Sizing night backlogs from these numbers is a
  first-prompt rule (B7).
- **Night reserve (D12)** needs no harness code: it is a standing backlog the owner approves in advance.

Assumptions made at build time, confirmed by the owner (2026-12-01):

- **A-flow2-1** Which orders are host-only? Chosen: every `--segment` order, every `--merge` order and every
  `--prs` order (all only register or act on the host). Alternative: only `--merge` and segment `--ready`. Revert:
  narrow `throughput.host_only()`.
- **A-flow2-2** The default changes in code only. A config source that sets `max_parallel: 2` keeps 2, so D10 still
  needs the owner's config edit (or the key removed). Revert: set the default back to 2 in `scripts/workercfg.py`.
- **A-flow2-3** QUEUE LOW: 2-minute grace, held work is not startable, one event per episode with no repeat.
  Alternative: repeat every 2 hours like `WORKER IDLE`. Revert: drop the call in `idle_check()`.
- **A-flow2-4** O14b's cause is unconfirmed (the 11-29 transcript is gone; both guards allowed the second call).
  Chosen: explicit allow rules plus the prompt sentence plus an end-to-end test. Rejected: listing wk-build in
  `sandbox.excludedCommands` (it would run unsandboxed). Revert: remove the two allow rules.
- **A-flow2-5** Whom to @mention: in a review pass, the authors of the formal reviews it answers, else the
  commenters (at most 3); in a merge pass, the author of the newest `CLEARED`/`CHANGES` review with write access.
  Alternative: the repo's `worker.merge_clearance` reviewers. Revert: drop the two appends in `_launch()`.
- **A-flow2-6** Estimates: `--est-min` is optional on any part; the actual time runs from the part's launch (after
  the load gate) to its finish; a track counts once; host-side `--merge` parts have no start time, so they never
  count. Revert: the summary is read-only, so ignoring the option changes nothing else.
- **A-flow2-7** F8's "a newer request cancels the queued older-head one" was not built (the brief scoped B5 to the
  queue depth).

## Throughput metrics (B8, 2026-12-01)

Code: `worker/metrics.py` (the v2 ledger), `worker/metricsreport.py` (the measures; `tools/metrics.py` runs it) and
thin hooks in `worker/dispatch.py`: one line in `log()`, a phase call where a run changes phase, one call in the
flow tick, `metrics.enable()` before `dispatcher-start`, `submitted_at`/`tier`/`kind` on the `start` line, and the
digest line. Design: the throughput design note §B-§F.

- **The ledger.** `<state dir>/metrics.jsonl`, mode 0640, append-only, rotated at 16 MiB (`.1`..`.6`). Each line
  has the v2 envelope: `v: 2`, `ts` (UTC, ms, `Z`), `mono` (`time.monotonic()`), `boot`, `host`, `seq`, `ev`, and
  ids (`task`, `repo`, `pr`, `backlog`, `part`, `sha`). Intervals are a `phase: start` and a `phase: end` line with
  one `iv`; the end has `dur_s` from `mono` (wall-clock steps cannot distort it) and `end_reason`. Events: `task`
  (queued, started, finished, cancelled, superseded), `run` (interval, with `kind`), `phase` (worker, ci,
  finishing, handed-over), `check` (builder runs), `ci` (dispatcher re-runs), `wait` (dependency, wip_cap, load,
  claim, running_task: held work and WIP holds with their reason), `idle` (no run; `ready`, `held_on`), `pr`
  (opened, ready, enqueued, merged, dequeued), `review` (what the dispatcher saw), `gitop`, `handover`, `proc`,
  and `hb` every 60 s with the open intervals. `SW_METRICS=0` turns it off.
- **Restarts.** At start the dispatcher keeps the previous process's open `run` intervals of the same boot (an
  adopted run ends with its true duration) and closes every other open interval at the previous process's last
  line (`restart`, or `crash` on another boot). The report ends an interval left open at its last `hb`.
- **The report.** `tools/metrics.py [--days N | --from T --to T] [--json] [--gh --repo OWNER/NAME] [--owner LOGIN]
  [--per-pr] [--digest]`. All measures use elapsed clock time (nights and weekends count): lead time (approval to
  merge) with its parts (queue, run, CI, review wait, other), throughput per clock day and per working / off hour
  (`--tz`, Mon-Fri 09:00-18:00), merged per local day, task queue time, WIP (open `worker/` PRs and running tasks,
  average and max; held hours by reason), flow efficiency (run or builder check time / lead), review wait by side,
  CI repeat runs and minutes (same sha, workflow and event) and builder repeats after a pass, churn (PRs and lines
  closed unmerged, duplicates, superseded orders), run time by category (meaningful, rework, busywork, discarded),
  tier mix and T0 share (when tier data exists), and idle hours (no run, held, longest gaps). The output has numbers
  only; `--per-pr` adds PR numbers and durations.
- **Back-fill.** Lines of `worker.log` from before the first v2 line are replayed through the same mapping, so old
  and new data mean the same; `ledger.jsonl` supplies approval times and review/merge/restack pass kinds;
  `tasks/*/` files supply only `submitted_at`, `tier`, `repo` and `pr` (`--no-task-files` skips them);
  `deploys.jsonl` the deploys.
- **GitHub.** Only with `--gh`: two read-only `gh ... list` calls per repo (PRs with reviews, Actions runs), at most
  6 calls 1 s apart, cached in `<state dir>/metrics-gh/` (0640, review text cut to its first line). Without `--gh`
  the cache is used when present. The DAILY DIGEST's `METRICS` line uses the cache only.
- **Assumptions (B8, 2026-12-01), pending the owner's CONFIRM/REVISE.** A-B8-1 `metrics.jsonl` is a statefmt `jsonl`
  file at version 0 (A-B9.6-2): `v: 2` is the event envelope's field, not a `_schema` stamp; v1 files and readers
  are unchanged (revert: drop the three statefmt entries and the file). A-B8-2 the ledger lives in the host-only
  state dir, not the design's `tasks/metrics.jsonl`, which the agent can write (alternative: the data dir).
  A-B8-3 one mapping from `worker.log` events (a hook in `log()`) instead of an emit call at each site, so the
  `dispatch.py` diff stays small and the back-fill uses the same code (alternative: explicit calls). A-B8-4 a
  dependency wait is keyed by backlog part (or, for a plain `--after-pr` task, by the PR set) and ends when the
  part starts, is cancelled or its backlog ends, or 70 min after its last sighting: pre-1130 logs re-keyed a part
  on every pass. A-B8-5 a machine-load wait is the gate's own `waited_s`; the time queued after it is queue time.
  A-B8-6 rotation keeps six plain copies (no gzip, no 90-day rule). A-B8-7 the report is `tools/metrics.py`, not
  `task.py metrics`: task.py runs in the agent's sandbox, which cannot read the state dir. A-B8-8 GitHub facts
  come only from the `--gh` pull (design §D); a PR's ready time is its creation unless the log saw `upkeep-ready`
  (no per-PR timeline calls); GitHub returns at most 1,000 Actions runs for one filtered query, so on a busy repo
  the CI measures cover only the most recent runs (about the last day on example-wallet; per-day queries would
  lift it). A-B8-9 lead time starts at the first task's approval (owner ts, `submitted_at` or
  the v1 ledger); review wait is PR open to its last CLEARED, less run and CI time; "other" is the pre-PR gap and
  cleared-to-merged. A-B8-10 review side: the PR author or an `--owner` login is "ours", a `[bot]` login "bot",
  anyone else "partner"; the verdict is the first line (`NOT CLEARED` counts as CHANGES), else GitHub's state.
  A-B8-11 duplicates are PRs closed unmerged whose title matches a merged PR's, plus superseded orders. A-B8-12 the
  tier comes from a task's `tier` field (once task files carry it) or a PR label `T0`/`tier:T0`. A-B8-13 the
  digest line is offline (cached GitHub data only). A-B8-14 not in this batch: wait4 CPU accounting (B8.2),
  `--reason` on submit (B8.3), clock/NTP events (B8.3b), local check events (B8.4), hourly rollups and
  `--timeline` (B8.5a), the weekly file (B8.6), the builder offset and the agent's wait-on-owner: they touch
  `run_worker`, `task.py` and the broker, which other batches are changing. A-B8-15 the ledger is on by default
  (append-only, nothing posted); `SW_METRICS=0` turns it off.

## Release layout (blue/green B9.5, 2026-11-30)

Additive groundwork for `worker-deploy` (B9.8); the flat install (`./install.sh`, `worker/start.sh`) keeps working
unchanged until the bootstrap (B9.12) switches over. Nothing here starts, stops or signals a process.

- `./install.sh --release <ref>` (`tools/release.py build`) builds `~/.signal-agent/releases/<sha12>` from
  `git archive <ref>` of the checkout: read-only (dirs 0555, files 0444/0555), with `RELEASE.json`, the worker
  settings rendered by that release's own `worker/start.sh --render-release` into `rendered/worker/` (hooks named
  under the release dir), and `rendered/probe.sh`. Its bins and git hooks (`worker/rocode.sh`, shared with the
  flat start) go to `~/.signal-worker-ro/releases/<sha12>`, named by the settings' PATH, BASH_ENV and the
  `core.hooksPath` in GIT_CONFIG_*. A build that fails leaves only a `.tmp`, removed by the next build; an
  existing complete release is reused as is. Then it flips `current` (relative symlink, `rename(2)`;
  `previous` keeps the old one) and writes `~/.signal-agent/bin/dispatcher`. `--no-switch` only builds.
- `./install.sh --switch <sha12|previous>` flips `current` only. No restart: the running dispatcher keeps the
  release it resolved at start.
- `--link-scripts`: the home's scripts and `probe.sh` become symlinks via `current/` (resolved per call; the flat
  copies are kept in `pre-releases/<epoch>/`). A later flat `./install.sh` puts copies back.
- `--units`: writes `~/.config/systemd/user/signal-worker.service` (`ExecStart=~/.signal-agent/bin/dispatcher`,
  `Restart=always`, `KillMode=mixed`, `RestartPreventExitStatus=78`) and runs `daemon-reload` only. While that
  file exists, `worker/start.sh --systemd` (and the supervisor's start/restart, which uses it) refuses.
- `bin/dispatcher` resolves `current` once (`readlink -f`) and runs that release's `worker/start.sh
  --from-release`: the settings in `<release>/rendered/worker`, nothing rendered or copied, `SW_RELEASE` and
  `SW_RELEASE_DIR` exported. Each task's `runs/<id>.settings.json` is a copy of those, so a task keeps the hooks,
  bins and git hooks of the release it started on across any number of flips.
- Every entry point finds its own dir with `realpath(__file__)` (shell: `pwd -P`), so a script reached through
  `current` imports only from the release it resolved to (tests/test_release_layout.py scans for it).
- **Assumptions (B9.5, 2026-11-30), confirmed by the owner (2026-12-01):** A-B9.5-1 a release's read-only code lives in
  `~/.signal-worker-ro/releases/<sha12>`, not `releases/<sha12>/rendered/ro` as the design's table has it: the
  worker's sandbox denies reading the whole agent home, so bins and git hooks there could not run inside it
  (alternative: allowRead carve-outs into the agent home; revert: `ro_code_dir()` in tools/release.py).
  A-B9.5-2 `--release` by default only creates new paths (release, `current`/`previous`, `bin/dispatcher`);
  linking the scripts and writing the unit are opt-in flags because each replaces or shadows something the flat
  install uses (the scripts the live session runs; the `signal-worker` name `start.sh --systemd` uses); B9.12's
  bootstrap passes both (revert: make them the default). A-B9.5-3 `bin/dispatcher` execs the release's `worker/start.sh
  --from-release` rather than `dispatch.py` directly (the design's line), so the per-start host prep and the env
  defaults stay in one place (revert: exec `python3 -B <release>/worker/dispatch.py` with SW_CONF_DIR set).
  A-B9.5-4 settings are rendered once, at build, against the installed config.json (RELEASE.json records its
  sha256 and the `config.applied` commit); after a config change the dispatcher's existing ConfigStale check
  fires, and re-rendering per (release, config) is left to B9.8's `--config` (done in B9.12: A-B9.12-1..3). A-B9.5-5 a flat `./install.sh`
  after `--link-scripts` replaces the links with copies (last install wins) and never writes through them.
  A-B9.5-6 `start.sh --systemd` refuses while the persistent unit file exists; the supervisor's start/restart
  moves to `systemctl --user` in B9.10. A-B9.5-7 the unit bakes in only SIGNAL_AGENT_HOME, SIGNAL_AGENT_DATA,
  SW_RELEASE_LINK, SW_CLAUDE (absolute) and the installer's PATH; every other dir is start.sh's default (a second
  install with other SW_* dirs adds them in a drop-in). A-B9.5-8 (revised by A-B9.13-3; the revision is pending with the B9.13 assumptions) `KillMode=mixed`, not
  `process`: `process` was right while tasks were the dispatcher's children; since B9.1/B9.4 they run in their own
  `wktask-*`/`wkbuild-*` units, so the dispatcher's cgroup holds only the dispatcher and its short-lived helpers,
  and `mixed` (SIGTERM to the dispatcher, SIGKILL to whatever is left) stops a stray helper from keeping the unit
  loaded. A-B9.5-9 no release GC here (B9.8); releases are read-only, so removal goes through
  `release.remove_tree()`. A-B9.5-10 a release's id is the first 12 hex digits of its sha; `switch` refuses a dir
  whose RELEASE.json names another sha or is missing.

## Worker tasks as user units (harness blue/green, B9.1)

Each worker run is its own transient user service, `wktask-<task id>`, started with `systemd-run --user` and run by
the stable runner `worker/bin/wkrun` (stdlib only). wkrun feeds the prompt file to claude's stdin, appends the
stream-json to `<state dir>/runs/<id>.stream.jsonl`, writes stderr to `runs/<id>.err` and the exit status to
`runs/<id>.exit.json` (atomic; `code`, or `signal` plus `received` when SIGTERM ended it). The dispatcher follows
the stream file into the task log (`tasklog.TaskLog.follow`), waits for `exit.json`, and stops a run with
`systemctl --user kill` on the unit (falling back to the process group). The worker's environment goes to wkrun in
a 0600 env file that wkrun reads and deletes, so `GH_TOKEN` is never on a command line or in the unit's
properties. Units carry `CollectMode=inactive-or-failed` (finished or failed units never pile up),
`RuntimeMaxSec` = task timeout + 15 min (D-BG10: the backstop when no dispatcher runs; wkrun records the SIGTERM)
`TimeoutStopSec=30` and the dispatcher's own `UMask` (0002 under its unit; a unit would
otherwise get the manager's 0022). Before each launch the dispatcher checks the user manager (`worker/usermgr.py`, shared with
worker-deploy as `python3 -I worker/usermgr.py [--json]`, exit 0 healthy, 1 not): `is-system-running` must answer
`running` or `degraded` within 10 s, and at most 100 units may be failed (`SW_USERMGR_MAX_FAILED`,
`SW_USERMGR_TIMEOUT_SECONDS`); the answer is cached 30 s when healthy, 60 s when not. Tests replace both tools with
the fakes in `tests/fixtures/fake-systemd` (`SW_SYSTEMD_RUN`, `SW_SYSTEMCTL`); no test reaches a real manager.
Since B9.2 the next dispatcher adopts a unit that still runs instead of stopping it (below).

- **Assumptions (B9.1, 2026-11-30), confirmed by the owner (2026-12-01):** A-B9.1-1 no fallback to a direct child
  process: with the user manager unhealthy the task is not launched and stays queued (`waiting-for-user-manager`,
  retried next pass, like the machine-load wait); if `systemd-run` itself then fails, the run ends `failed` with the
  reason as its stderr and nothing runs. Why: a silent child fallback would bring back exactly what B9 removes (a task
  that dies with its dispatcher, no backstop) and would hide a sick manager; tests use the shim instead of a
  fallback. Alternative: run wkrun as a detached child when systemd-run is missing (revert: catch `LaunchError` in
  `run_worker` and spawn wkrun with `start_new_session=True`). A-B9.1-2 the raw stream is `runs/<id>.stream.jsonl`
  and `runs/<id>.out` keeps its old meaning (the report), because the heartbeat and existing readers use `.out`
  that way; the design's `runs/<id>.out` name is the alternative. A-B9.1-3 the raw stream (unredacted, as the pipe
  was) is deleted once the run's result is taken; `exit.json` and `.err` stay (revert: `cleanup(keep_stream=True)`).
  A-B9.1-4 `degraded` counts as healthy (it only means some unit failed); the failed-unit threshold is 100. A-B9.1-5
  a launch refused because of the user manager does not spend the task's approval (no `launched` ledger entry); a
  `systemd-run` failure after the health check does (the run is recorded `failed`, as any run that could not start
  its worker). A-B9.1-6 `RuntimeMaxSec` is exactly timeout + 15 min: 15 min covers the one wk-build extension
  (10 min) plus the kill graces, so the backstop never cuts a run a live dispatcher would still allow.

## State file versions (blue/green B9.6)

Code: `worker/statefmt.py` (the registry), with reads and writes routed through it in `worker/heartbeat.py`,
`prwork.py`, `claimhold.py`, `interrupts.py`, `housekeep.py`, `hostreq.py` and `dispatch.py`.

- **Every registered state file has a schema version.** A JSON object carries `"_schema": N`; a file without it is
  version 0 (everything written before B9), read exactly as before. `statefmt.SPECS` lists each file (state dir
  and agent data dir), its shape, the versions this release **reads** and the one it **writes**.
- **Expand/contract.** A release writes N only when the release before it reads N. This release writes 1 for the
  object files whose old readers only look up named fields (`status.json`, `dispatcher-run.json`,
  `stop-intent.json`, `supervisor-state.json`, `flow.json`, both `idle.json`, `review-poll.json`, `digest.json`,
  `cleanup.json`, `claims-state.json`, `claim-holds/`, `backlogs/`, `retry-queue/`, `runs/*.job.json`), where
  v1 = v0 plus the stamp. Maps keyed by ids (`grants.json`, `superseded.json`, `base-expect.json`,
  `signoff-repairs.json`, the `*-noted.json` files, `claim-released.json`, `status-rate.json`, `retries.json`,
  `ci-reruns.json`) and task files are read with or without the stamp but still written without it: older
  releases iterate every key or check task keys one by one. Lists and JSONL logs stay version 0.
- **Unknown version.** A state file of a version this release cannot read is never treated as empty: the reader
  raises `StateVersionError`, and at start (after it takes `dispatch.lock`) the dispatcher refuses with exit 78
  and a `DISPATCHER REFUSED TO START` event. A queued task of an unknown version is rejected on its own.
- **Migrations** are expand-only and idempotent. A pure stamp (v0 -> v1) is applied in memory and reaches the
  disk with the next ordinary write. Any other step is run at start, after each file is copied to
  `<state dir>/state-backups/<epoch>/`; each logs `migrate` in `worker.log`.
- **For the cutover gate (B9.8).** `statefmt.can_read(old_ranges, state)` says whether an old release reads the
  state; `statefmt.release_ranges(<release dir>)` gives its ranges (`legacy` for a release without statefmt).
  CLI: `worker/statefmt.py ranges | scan | can-read --old-ranges <file|legacy> | migrate [--dry-run]`.
- **Assumptions (B9.6, 2026-11-30), confirmed by the owner (2026-12-01):** A-B9.6-1 maps and task files keep writing
  version 0 in this release (reads 0..1) because e35cc43 iterates their keys; the next release may write 1
  (revert: set `writes=1` on the map specs once every running release reads 1). A-B9.6-2 JSONL logs (`ledger`,
  `actions`, `supervisor`, `runs/*.created`) and the list `fetch-rate.json` stay version 0 with no in-file stamp;
  a later version needs one release that skips a per-line `_schema` first. A-B9.6-3 ephemeral request/answer
  channels (`tasks/events`, `*-requests`, cancel, fetch, status, revoke, claims-release, amend, notices, the
  dispatcher request/result dirs), derived `.txt`/`.md` copies and `runs/*.settings.json` are not versioned
  (`statefmt.UNVERSIONED`; a test keeps the inventory complete). A-B9.6-4 the v0 -> v1 stamp is lazy (no
  rewrite and no backup at start); only real migrations persist and back up. A-B9.6-5 `runs/*.pid.json` keeps
  writing 0 because B9.1/B9.2 replace it with `run.json`. A-B9.6-6 the start check skips the agent's queued task
  files (parse_task rejects them one by one) and files whose writer is the supervisor or the push guard are not
  migrated by the dispatcher. A-B9.6-7 a file the old release does not know is not a cutover blocker (it never
  opens it); `can_read` reports it as a note.

## Adoption, the leader epoch and the handover (blue/green B9.2)

Code: `worker/runrec.py` (the files), `dispatch.run_task` / `finish_run` (a run's thread and its result step),
`adopt_runs`, `become_leader`, `handover` and `recover_orphans` in `worker/dispatch.py`.

- **Run record.** Right after a task's unit starts, `runs/<id>.run.json` records the unit (name, main pid and
  its start time), the task log offset, the wall-clock start and timeout, whether the one build extension was
  used, the owner epoch, the release, and `ctx`: everything the result step needs, as plain JSON (never the
  token). The offset is saved whenever it moves (each sync tick). `pid.json` is gone.
- **Leader.** Right after `dispatch.lock` (and the B9.6 schema check) the dispatcher writes `leader.json`
  {epoch, pid, start, release, at} with the previous epoch + 1, and refuses to start when it cannot. A dispatcher
  never adopts, stops, recovers or records a run whose `owner_epoch` is higher than its own.
- **Adoption at start.** For each run record: task file no longer in `tasks/running` -> its result was recorded,
  the record is removed; unit still running, or ended with an `exit.json` nobody took -> adopted (the record
  gets the new epoch; a thread follows the stream from the saved offset with the same wall-clock deadline, a
  fresh wk-build broker, then records the result); unit gone with no exit record -> `recover_orphans` as before
  (interrupted, requeued once). The result is recorded once: the move of `tasks/running/<id>.json` to
  `tasks/done` is the commit point, and the record and the raw stream are removed right after it.
- **Handover (`kill -USR1 <pid>`).** Nothing new starts; the dispatcher waits until every running task is in
  its worker phase (no setup, result step or CI wait under way; at most `SW_HANDOVER_DEFER_SECONDS`, 600),
  writes `handover.json` (fsynced) and lets go of each unit without signalling it (the exact log offset is
  saved), then exits 0 with stop reason `handover`. If the write fails or the wait runs out it keeps running;
  a SIGTERM during the wait falls back to the usual drain; a second SIGUSR1 is ignored, and so is one sent to a
  `--once` run. systemd (`Restart=always`) then starts the next release, which adopts. The unit template's
  `RestartPreventExitStatus=78` (B9.5) matches `statefmt.EXIT_UNKNOWN_VERSION`.
- **Assumptions (B9.2, 2026-11-30), confirmed by the owner (2026-12-01):** A-B9.2-1 `run.json` carries the whole
  result-step context (task, job with its text, nonce, plan, worktree, base) so an adopter runs the same
  `finish_run`; the GitHub token is fetched again, never stored (alternative: rebuild it from the start log and
  `job.json`, which lack the plan and recovery notes; revert: `run_context()`). A-B9.2-2 the commit point is the
  task file's move to `tasks/done`: a dispatcher that dies inside the result step has the next leader run the
  whole step again, so after-run GitHub steps (CI poll, standing approval) may repeat, while the result file is
  written once (alternative: a per-step journal in `run.json`). A-B9.2-3 a handover waits for setup, result
  steps and CI waits rather than handing them over (bounded by DEFER_MAX, then refused), because only the
  worker phase has durable state (alternative: persist the CI wait; revert: drop the phase wait in
  `handover()`). A-B9.2-4 (superseded by B9.4, A-B9.4-6) until B9.4 a handover stops the task's broker (a local wk-build in flight ends; the
  request dir stays) and the adopter starts a fresh one with the wall-clock time left (at least 60 s).
  A-B9.2-5 `runs/*.pid.json` is no longer read or written and its spec is gone: the only dispatcher that wrote
  one with a unit (B9.1) was never deployed, and the deployed one's children are drained by the bootstrap
  (design section 6, step 3); a leftover pid file is ignored (revert: restore `kill_orphan_worker`'s pid-file
  branch for one release). A-B9.2-6 `leader.json` that cannot be written refuses the start (exit 1, systemd
  retries); `handover.json` is only a cross-check (adoption works from the run records; a task it lists that
  was not adopted is logged `handover-not-adopted`). A-B9.2-7 a handover sends no `DISPATCHER STOPPED` event
  (B9.8's `DEPLOY` event reports the cutover); the run record and `worker.log` say `handover`. A-B9.2-8
  `exit.json` stays version 0, written by wkrun (stdlib only, stable across releases) and read through
  `statefmt.accept` (reads 0..1). A-B9.2-9 after a kill -9 (not a handover) the adopter may log again up to one
  sync tick of stream lines in the task log; the report comes from the result event and is not affected.
  A-B9.2-10 epoch fencing is checked at adoption, at recovery and right before a result is recorded, not before
  every GitHub write (a stale leader cannot record or recover a newer leader's run; B9.3's cgroup check keeps a
  second leader from starting at all).

## One leader, from its unit (blue/green B9.3)

Code: `outside_unit()` and `main()` in `worker/dispatch.py`, `interrupts.interrupted_by_harness`, `requeue_orphan`.

- **Only from its unit.** Right after it takes `dispatch.lock` (before the schema check and `leader.json`) the
  dispatcher reads `/proc/self/cgroup`; unless the last component is `signal-worker.service` (the persistent unit
  or `start.sh --systemd`'s transient one) it refuses with exit 78, a `refused-outside-unit` line in `worker.log`
  and a message naming its cgroup and `systemctl --user start signal-worker`. It writes no leader epoch and no
  state. `SW_ALLOW_FOREGROUND=1` lets it run elsewhere (tests and debugging only; every test sets it).
- **A second dispatcher** fails the lock first ("another dispatcher is already running") and never takes an epoch.
- **Nothing new starts once a handover is asked for.** A SIGUSR1 that comes in the middle of a pass lets the merge
  step that is running finish (it is in the loop's own thread, flagged `merge_step`), then the pass returns
  without starting queued tasks, retries or backlog parts; the next turn of the loop runs the handover.
- **A handover never interrupts a task.** `interrupted_by_harness` ignores stop reason `handover`. If a task that was
  handed over has lost its unit by the time the next leader starts (no exit record), it is recovered as before and
  requeued once with the cause `unit-lost`.
- **What runs.** `status.json` carries `release` (`SW_RELEASE`, null when the dispatcher runs from the checkout) and
  `leader_epoch`; `task.py health` prints both. A start right after a clean handover sends no
  `DISPATCHER STARTED` event (`worker.log` and `status.json` still record it).
- **Assumptions (B9.3, 2026-11-30), confirmed by the owner (2026-12-01):** A-B9.3-1 `--once` is refused outside the
  unit too: a pass started by hand would take a leader epoch and the lock from the unit, and since B9.1 its tasks
  outlive it anyway (alternative: allow `--once` by hand; revert: return None from `outside_unit()` when `--once`).
  A-B9.3-2 the check runs after the lock, as B9.2 left room for: a second dispatcher always gets the lock message,
  and a refused one has read and written nothing but `worker.log` (alternative: before the lock). A-B9.3-3 the
  exit code is 78 so systemd's `RestartPreventExitStatus=78` (B9.5) stops a restart loop if a dispatcher ever ran in
  a unit of another name (alternative: exit 1). A-B9.3-4 the unit is recognised by the last cgroup path component
  (`heartbeat.in_unit`, the check `status.json`'s `systemd` field already used); `SW_CGROUP_FILE` is a test seam
  only. A-B9.3-5 a handed-over task whose unit is then gone without an exit record is still requeued once, with the
  cause `unit-lost` rather than `handover`: the unit died (a manager restart, OOM, a reboot), which is a real
  interruption (alternative: no requeue after a handover; revert: return None in `requeue_orphan` for that cause).
  A-B9.3-6 a start after a clean handover (nothing recovered or requeued) sends no `DISPATCHER STARTED` event, the
  counterpart of A-B9.2-7; B9.8's `DEPLOY` event reports the cutover (alternative: keep the event). A-B9.3-7 the
  merge step a SIGUSR1 interrupts runs to its end under its own timeouts, not bounded by
  `SW_HANDOVER_DEFER_SECONDS` (it is one loop step and cannot be handed over). A-B9.3-8 the session fingerprint in
  `status.json` (design Q2) is left to B9.9, which defines it (done: `status.json` `session`, A-B9.9-10).

## Builds as units (blue/green B9.4)

Code: `worker/broker.py` (the Broker, `stop_units`), `taskunit.launch(kind="build")`, `start_broker`, `stop_broker`,
`run_task` and `kill_orphan_worker` in `worker/dispatch.py`.

- **Each wk-build is a unit.** The broker runs the local `bun remote-check ... run` of a request as the transient
  user service `wkbuild-<task>-<n>` under `worker/bin/wkrun` (the same runner and unit properties as a task:
  `CollectMode=inactive-or-failed`, `UMask`, `KillMode=control-group`; `RuntimeMaxSec` = the build's time limit + 5
  min; stdin is `/dev/null`; the environment goes in a 0600 env file wkrun deletes). Its output, stderr and exit
  record go to the host-only `<state dir>/builds/<task>/<n>.out`, `.err`, `.exit.json`, and `<n>.build.json`
  records the unit, the wall-clock start and limit, the remote-check arguments and the result so far. It is
  written under the same lock as the launch. The user manager is checked first (`usermgr`, cached as for
  tasks); when it is not healthy the request is answered `unreachable`, exit 69, so the worker runs the check
  with wk-heavy.
- **Across a handover.** The leader that hands over calls `detach()`: the build's unit keeps running, no result is
  written, the request dir and the unit dir stay. The next leader's broker for the adopted task finds
  `<n>.build.json`, logs `build-adopted`, waits for the unit under the build's own wall-clock limit (it counts
  for the task's one build extension as before), publishes the result (and the lock patch for `--lockfile`) and
  logs `build` with `adopted: true`. A request whose result is already in the results dir is never run again; it
  still appears in the task's report. A record whose unit is gone without an exit record gives an `error` result.
- **When the task ends** (`stop_broker`) or is recovered as interrupted (`kill_orphan_worker`), its build units
  are stopped (SIGTERM, then SIGKILL after 10 s) and `<state dir>/builds/<task>` is removed, as the local
  remote-check was before. A build stopped this way is answered `interrupted`, exit 124.
- `statefmt` registers `builds/*/*.build.json` (v1) and `builds/*/*.exit.json` (wkrun, v0).
- **Assumptions (B9.4, 2026-11-30), confirmed by the owner (2026-12-01):** A-B9.4-1 the broker that sees the unit end
  writes the result and fetches the lock patch, not a wrapper inside the unit (the design's "result and lock-patch
  written by the runner wrapper"): wkrun stays the one stable, generic runner and the result rules stay in one
  place; the cost is that a build that ends while no dispatcher runs gets its result only when the next leader
  adopts it (alternative: a `wkbuild` wrapper that writes `<n>.json` itself; revert: run that wrapper in
  `remote_run`). A-B9.4-2 the unit records live in the state dir (`<state dir>/builds/<task>/`), never in the
  sandbox-writable request dir, because a forged record or exit file there could fake a passing build. A-B9.4-3
  a sick user manager answers the request with exit 69 (fall back to wk-heavy), the same as an unreachable
  builder, rather than an error. A-B9.4-4 the unit's `RuntimeMaxSec` is the build's time limit + 5 min: the
  broker stops it at the limit; the backstop only matters with no dispatcher. A-B9.4-5 a dispatcher killed
  between `systemd-run` and the record write leaves a unit no record names; the next broker's launch of the same
  request then fails ("already loaded") and the request is answered `error` (rare; the alternative, stopping a
  same-named unit and retrying, was left out). A-B9.4-6 this supersedes A-B9.2-4: a handover no longer stops the
  broker's build, and the adopter no longer starts a fresh build for a request that was in flight.

## Remote-check pin (blue/green B9.11)

Code: `remote-check.pin` (repo root), `read_pin` and `_add_remote_check` in `tools/release.py`,
`default_remote_check` in `worker/broker.py`, `REMOTE_CHECK` in `worker/dispatch.py`, `--from-release` in
`worker/start.sh`.

- **What it is.** `remote-check.pin` names one commit of the remote-check git repo
  the remote-check git dir (override: `SW_REMOTE_CHECK_REPO`): the first token that is not blank or a
  `#` comment, a full 40-hex sha. Building a release (`tools/release.py build`, so `install.sh --release` and
  worker-deploy too) archives that commit (`git archive <sha>`) into `releases/<sha12>/tools/remote-check/`,
  read-only like the rest of the release, and records it in `RELEASE.json` as `remote_check` (with
  `remote_check_source`, the repo's real path). A malformed pin, a pin that names no commit in that repo, or a
  missing repo refuses the build; nothing is put in place. A commit with no pin (before B9.11) builds as before,
  without a copy.
- **Where it runs.** `start.sh --from-release` exports `SW_REMOTE_CHECK=<release>/tools/remote-check/src/cli.ts`
  when the release has it and `SW_REMOTE_CHECK` is not already set (the shadow pass sets it to its stub, which
  wins). `broker.default_remote_check()` resolves the same way for `dispatch.REMOTE_CHECK`: `SW_REMOTE_CHECK`,
  else the copy in `SW_RELEASE_DIR`, else the flat tree `<remote-check dir>/src/cli.ts` (a flat,
  pre-B9 start keeps that). The broker runs it host-side as the agent user in the `wkbuild-<task>-<n>` unit (`bun <cli.ts>
  run ...`), never inside the worker sandbox, so it can live in the agent home's release dir. remote-check has
  no npm dependencies (only `node:` builtins and its own `src/`), so nothing is installed: bun runs `src/cli.ts`
  directly.
- **Advancing it.** Commit the remote-check change in `remote-check-git` first, then put its full sha in
  `remote-check.pin` (`git -C <remote-check git dir> rev-parse <branch>`), commit that in this repo
  through a PR, and deploy the merged commit (worker-deploy). The new release carries the new remote-check; the old
  release keeps its own, so a rollback rolls remote-check back too. Builds already running keep the copy of the
  release that started them.
- **Retiring the untracked tree** (for the owner, by hand; nothing does it automatically). Once a release with a
  pin is current: (1) confirm the dispatcher has the release copy,
  `tr '\0' '\n' < /proc/$(systemctl --user show -p MainPID --value signal-worker)/environ | grep SW_REMOTE_CHECK`
  naming `releases/<sha12>/tools/remote-check/src/cli.ts`, and that one wk-build ran from it: while a
  `wkbuild-<task>-<n>` unit runs, `systemctl --user status 'wkbuild-*'` shows that path in its command line, and
  its `build` (or `build-adopted`) event in `worker.log` follows with a normal status (the build records do not
  hold the cli path); (2) check nothing else uses the old path (`grep -rn <remote-check dir>` over
  `~/.signal-agent*/`, the shared config source and the shell profiles); (3) move it aside:
  `mv <remote-check dir> <remote-check dir>.retired-<date>`; (4) delete that after a week
  or two of builds without trouble. Until then a flat start, or a release without a pin, still uses it.
- **Assumptions (B9.11, 2026-12-01), pending the owner's CONFIRM/REVISE:** A-B9.11-1 the copy lives in the agent
  home's release dir (`releases/<sha12>/tools/remote-check/`), not under `~/.signal-worker-ro/releases/<sha12>`
  like the bins and git hooks (A-B9.5-1): remote-check is only ever run by the broker, host-side, as the agent user, in a
  `wkbuild-*` user unit, never in the sandbox, so the sandbox's denial of the agent home does not matter
  (alternative: the ro dir; revert: the `dest` in `_add_remote_check`). A-B9.11-2 the pin holds only the sha
  (first non-comment token, full lowercase 40-hex); the source repo comes from `SW_REMOTE_CHECK_REPO` or the
  default, and `RELEASE.json` records both the sha and the repo's real path (alternative: a `repo <path>` line in
  the pin; revert: `read_pin`). A-B9.11-3 a bad pin, an unknown sha or a missing repo refuses the build, and a
  commit without a pin builds without a copy and its dispatcher uses the flat tree (alternative: fall back to
  the flat tree on a bad pin too; revert: return None instead of raising in `_add_remote_check`). A-B9.11-4 no
  `bun install`: remote-check (both `bd213a3` and `d762673`) imports only `node:` builtins and its own files,
  its `package.json` has no dependencies and the live tree has no `node_modules` (alternative, if it ever gains
  dependencies: a `bun install --frozen-lockfile` step at build time into the release; revert: n/a).
  A-B9.11-5 precedence is `SW_REMOTE_CHECK` (the shadow's stub, a hand override), then the release copy, then
  the flat tree; a release start without a copy is not refused (alternative: exit 78 when a pinned release lacks
  it; revert: `default_remote_check` and the `--from-release` block in start.sh). A-B9.11-6 the first pin is the
  tip of `local/check-1130` in remote-check-git, `d762673`, one commit past the snapshot `bd213a3` that equals
  the live untracked tree: the first pinned release therefore also changes builder-side behaviour (node presets
  by lockfile, jest workers by free memory, rerun failed suites once) (alternative: pin `bd213a3` so the cutover
  changes nothing; revert: put `bd213a3`'s full sha in `remote-check.pin`). Confirmed by the owner (2026-12-01):
  keep the remote-check pin at d762673; the B5a improvements are wanted. A-B9.11-7 an adopted build keeps
  running the copy of the release that launched it (its unit's command names that path), so that release's dir
  must stay until the unit ends, the same rule as for adopted tasks (alternative: none needed while releases
  are only removed by hand; revert: n/a).

## Release gates: `--check` and `--shadow` (blue/green B9.7)

Code: `self_check`, `shadow_parent` and `shadow_pass` in `worker/dispatch.py`; `worker/shadow.py` (the copy, the
stubs and the guard). `worker-deploy` (B9.8) runs both from the new release before any cutover.

- **`dispatch.py --check [--config FILE]`** (gate G2) prints a JSON report and exits 0 when this release can run
  here: the config (or a candidate file) validates, the rendered settings exist (a mismatch with the config is a
  note: the dispatcher would stop with ConfigStale), every state file is within this release's read range, and it
  lists the migrations it would run, the versions found and its read ranges. It returns before `dispatch.lock`
  and before the unit check, and writes nothing, so it runs while the live leader holds the lock.
- **`dispatch.py --shadow DIR`** (gate G3) copies the live state dir, the agent data dir (less locks, raw task
  streams, logs and state backups) and the agent home's top-level JSON/JSONL files (config, messages, sent; never
  code or keys) into DIR, which must be new or empty and must not overlap a live dir. It then runs the same
  release as a separate process, `--shadow-pass`, with every dir the dispatcher writes under DIR (state, data,
  home, HOME, claude dir, ro, cache, builds, scratch, agent_notes, tmp, the wk-heavy state, the unit dir), every
  tool a recording stub in `DIR/stubs` (`SW_SYSTEMD_RUN`, `SW_SYSTEMCTL`, `SW_BUN`, `SW_SSH`, `SW_GH`,
  `SW_CLAUDE`, `SW_REMOTE_CHECK`, `SW_VARTMP_TIDY`, and `git` first on PATH) and no token in its environment.
  The shadow process refuses to start (exit 2) unless every one of those is under DIR. It then:
  - installs an audit hook (`sys.addaudithook`, which cannot be removed) that refuses with a PermissionError,
    and records, any write outside DIR, every signal (`os.kill`, `os.killpg`, `signal.pthread_kill`) whatever
    the pid, every process that is not a stub, and every network connection;
  - replaces `become_leader`, `adopt_runs`, `recover_orphans`, `kill_orphan_worker` and `handover` with
    refusals and makes `taskunit.kill`/`stop`, `Handle.terminate` (and so its `os.killpg` fallback) and
    `broker.stop_units` inert: a run record in the copy names a real live pid, and the shadow must never act
    on it;
  - takes the copy's `dispatch.lock`, runs the copy's migrations (`statefmt.startup`), sets its leader epoch in
    memory only (the copy's `leader.json` is never written, the live one never opened for writing), runs one
    `one_pass()` bounded to 60 s (`SW_SHADOW_PASS_SECONDS`), waits up to 20 s for the task threads it started
    (`SW_SHADOW_WAIT_SECONDS`), and writes `DIR/shadow-result.json`.
  The parent prints one JSON summary: `ok`, `error`, the refusals, the stub calls (`DIR/stub-calls.jsonl`) and the
  `worker.log` events of the pass; exit 0 when the pass ran without an exception. `shadow.actions()` turns a
  summary into a comparable list (tool and verb, refusals, events).
- **Assumptions (B9.7, 2026-11-30), confirmed by the owner (2026-12-01):** A-B9.7-1 the shadow runs as a separate
  process of the new release with its environment pointed at the copy, rather than re-pointing the paths
  inside one process: the dispatcher computes them at import (revert: none needed; the parent half is small).
  A-B9.7-2 the safety rests on the audit hook (writes, signals, processes, network) plus the stubs, not on
  stubbing each call site; a refused call is an OSError, so the dispatcher's own fallbacks treat it as a failed
  tool and the pass goes on (alternative: patch every side-effecting function; revert: drop `Guard.install()`
  and rely on the stubs only, which is weaker). A-B9.7-3 the stubs answer exit 1 with no output, except a
  healthy empty user manager (`systemctl is-system-running` = running, no failed units) and `vartmp-tidy
  check` = ok, so the pass follows its normal path up to the first remote call instead of waiting (answers in
  `DIR/stubs/answers.json`). A-B9.7-4 "intended actions match blue's last pass" is shown, not enforced: blue
  records no comparable action list today, so worker-deploy prints the new release's actions and, when the old
  release also has `--shadow`, the difference between the two on separate copies of the same state; only an
  exception or a refusal of a leader step fails the gate. A-B9.7-5 a single file over 128 MiB is not copied
  (listed in `skipped`). A-B9.7-6 `--check` treats rendered settings that do not match the config as a note,
  not a failure: `worker-deploy --config` (re-render) is how that is fixed, and the running leader has the same
  settings.

## Deploying with worker-deploy (blue/green B9.8)

Code: `tools/workerdeploy.py`, entry `./worker-deploy` (umask 002, `python3 -I`). It replaces `deploy.sh`'s "no running
task" gate for B9 releases: the running dispatcher hands over (SIGUSR1) and its tasks keep running in their units.
`deploy.sh` (`scripts/deploy.ts`) is the pre-B9 path, used only until the bootstrap below has run; on a B9 install
it refuses and points here (B9.12). Run worker-deploy **as the agent user, in a terminal**. It is a dry run unless `--execute`; a dry run takes no lock,
builds into a throwaway home under `/var/tmp/<user>-workerdeploy-<date>-XXXX` (removed at the end) when the release is
not built yet, runs the gates, and writes, flips and signals nothing.

One line per step (`[n/12] ... ok|FAIL: detail`):

1. `~/.signal-agent/deploy.lock` (`--execute` only); resolve the ref; refuse unless it fast-forwards the leader's
   release (`--allow-non-ff`); G0: MemAvailable >= 2 GiB, load1 <= 2 x nproc, 2 GiB free for the agent home,
   `vartmp-tidy check`. A pre-B9 or ambiguous leader, or no persistent `signal-worker.service` file (the
   bootstrap writes it), is refused here already, and so is a unit whose environment differs from worker-deploy's
   own (B9.13, "Unit environment" below).
2. The user manager: `python3 -I <old release>/worker/usermgr.py --json`; unhealthy refuses and prints the fix
   (`systemctl --user reset-failed`, then find what keeps failing).
3. Build `releases/<sha12>` (`release.build`; reused when already built). B9.12: a release built against another
   config than the installed one is rendered for it first (`rendered/<sha12>-<cfg12>/`, see B9.12 below).
4. G1 tests (`--skip-tests` skips): `nice -n 10` `unittest discover -s tests` on `/usr/bin/python3` and uv's 3.11
   (`SW_DEPLOY_PYTHONS`), `PYTHONDONTWRITEBYTECODE=1`, in a `git clone --shared` of the sha under the deploy's
   `/var/tmp` dir. A pass with `--execute` is cached in `<state dir>/deploy-tests/<sha12>.passed`.
5. G2 `dispatch.py --check` of the new release (its rendered settings, the live state).
6. G3 `dispatch.py --shadow` on a copy (`--no-shadow` skips); when the old release has a shadow too, its own pass
   runs as well and the two action lists are compared: `WARN shadow: N difference(s)` plus the lines, and
   `shadow_diff` in `deploys.jsonl` (information only, never a refusal: A-B9.7-4, B9.13 below).
7. G4 `statefmt.py can-read` both ways: the old release can read the state as the new one leaves it (rollback),
   and, when the old release has statefmt, the new one can read what the old one writes (forward).
8. The agent's session (B9.9): the running session's fingerprint (`status.json` `session`, else
   `~/.local/state/signal-agent-session/session-fingerprint.json`) against `bash <new>/session/launch.sh
   --fingerprint`: equal = no relaunch, different = relaunch needed (the parts that changed are named), no live
   fingerprint = unknown. A new first prompt that is not in the pin: on a terminal worker-deploy runs
   `<new>/session/launch.sh --approve-prompt --keep-previous` here, before the flip (the y/N is the owner's; a no
   refuses); without a terminal it refuses. `--from-bot` refuses a needed or unknown relaunch and an unapproved
   prompt. A rollback only warns about an unapproved prompt.
9. The leader, read again: `status.json` (state dir) `pid` + `proc_start`, `leader.json` `{pid, start, epoch}` and
   `systemctl --user show -p MainPID signal-worker` must name the same live process. No `leader.json` or no
   `leader_epoch` while a dispatcher runs = a pre-B9 dispatcher: refused, never signalled (it has no SIGUSR1
   handler; the signal would kill it and the tasks it runs as children). No dispatcher: the unit is started.
10. Ask once (`--yes` skips; without a terminal `--yes` is required); flip `current` (`previous` = the old one);
    SIGUSR1 to the leader; wait for its exit, at most `SW_HANDOVER_DEFER_SECONDS` (600) + 60 s. Its reason must
    be `handover` (the `dispatcher-stop` line with its pid). `handover-refused` or the timeout: flip back, the old
    dispatcher keeps running, exit 3.
11. Green: within 60 s `leader.json` has epoch old + 1 and the new release, `status.json` agrees and its pid is
    the MainPID. Exit 78 is reported with its cause from `worker.log`: `refused-outside-unit` or
    `state-version-refused`. Then probation (`--probation S`, default 600 s): heartbeat younger than 60 s, the
    same leader pid and epoch throughout (no restart), a `leader` line for the new epoch, every handed-over task in
    an `adopted` line and no `handover-not-adopted`; `build-adopted` lines are counted. Any failure rolls back:
    flip back, SIGUSR1 to the new dispatcher if it runs (else `reset-failed` + `start`), and check the old release
    leads at the next epoch. Exit 3 when that worked, 4 when it did not.
12. A `DEPLOY` event (kind `deploy`, in `tasks/events/`, the second watch prints it) on success, failure and a
    refused `--execute`; a line in `<state dir>/deploys.jsonl`; a section in
    `<log_dir>/YYYY-MM-DD-deploy-log.md` (the step lines, no values); release GC after a success.
    The `DEPLOY` line and the output say whether the session needs a relaunch (`worker-deploy --relaunch --execute`,
    below); `deploys.jsonl` records it as `relaunch` (true, false or null for unknown).

Exit status: 0 done (or a clean dry run), 1 refused with nothing changed, 2 usage, 3 failed and rolled back,
4 failed and needs the owner (the output says what to type).

### The bootstrap (once)

Today the dispatcher is a pre-B9 one in the transient `signal-worker` unit from `worker/start.sh --systemd`.
worker-deploy never signals it, and `--bootstrap` refuses (dry run included) while any dispatcher runs, so the order
is: checks, the drain, the dry run, the bootstrap. As the agent user, in a terminal (the prompt approval needs one), in a
checkout of the approved B9 branch (`REF` below; worktrees share the repo's refs):

```
# 0. Preconditions (stop and wait if any fails; re-check after a few minutes, bounded)
cd <checkout of REF>; REF=local/b9-finish                    # or the branch the owner approved
git status --short                                           # clean
free -h; uptime; nproc                                       # >= 2 GiB MemAvailable, load1 <= 2 x nproc (G0)
bun <vartmp-tidy dir>/src/cli.ts check           # >= 20 GiB free on /
systemctl --user is-system-running                           # "running" (degraded: look at --failed first)
/usr/bin/python3 -I worker/usermgr.py                        # "ok: ..." (the bounded check worker-deploy runs)
git -c safe.directory=<remote-check git dir> -C <remote-check git dir> \
    cat-file -e d7626739299c41739adbc539212a5af0461b2c0c^{commit} && echo pin-ok   # remote-check.pin (B9.11)
test -d <requests dir> || install -d -m 3770 -g the shared group <requests dir>   # B9.10, once

# 1. The drain, at an idle moment (ls ~/.signal-agent-data/tasks/running is empty)
systemctl --user stop signal-worker                          # SIGTERM: the last pre-B9 drain, with wrap-up

# 2. Dry run: gates, a throwaway build, nothing written; on a terminal it shows whether the prompt needs approval
./worker-deploy --bootstrap "$REF" --skip-tests

# 3. The bootstrap: G1 tests, gates, the first-prompt approval (step 8: launch.sh --approve-prompt
#    --keep-previous; the y/N is the owner's, asked even with --yes), then the cutover, epoch 1, probation
./worker-deploy --bootstrap "$REF" --execute --yes

# 4. Verify
./worker-deploy --status                                        # leader b9, epoch 1, release REF's sha12, unit active
systemctl --user cat signal-worker-supervisor.service | grep ExecStart   # .../.signal-agent/current/worker/...
./install.sh --supervisor                                    # only if that line still names the checkout

# 5. The agent's session onto current/ (the bootstrap always needs this once)
./worker-deploy --relaunch --execute --wait-fingerprint
#    the session gets a RELAUNCH event, updates HANDOFF.md and writes ~/.signal-agent-data/relaunch-ready;
#    then, as printed: type /exit in the session's pane, then signal-agent-start in the same pane
./worker-deploy --relaunch                                      # "already runs the current release's fingerprint"

# 6. Config: worker.rerun_repos (approved). In the shared config source set "rerun_repos": ["example-wallet"] in
#    config.json's "worker" block, then: git commit -s -am "worker.rerun_repos: example-wallet"
./worker-deploy --config                                        # dry run: names the changed key, renders, checks
./worker-deploy --config --execute --yes                        # install + handover to the same release
```

Without `--stop-old` step 1 is yours; with it, step 3 does the stop itself (only while `tasks/running` is empty)
and step 2 cannot run first. `--skip-tests` on step 3 only when the full suites already passed on that exact sha.
With `--execute` the bootstrap builds the release, flips `current`, links the home's scripts through `current/`
(the flat copies go to `~/.signal-agent/pre-releases/<epoch>/`), writes `~/.signal-agent/bin/dispatcher`, the
persistent `~/.config/systemd/user/signal-worker.service` and `~/bin/signal-agent-start` (runs
`current/session/launch.sh`), re-renders the supervisor's service to run `current/worker/supervisor.py`, runs
`daemon-reload`, starts the unit and runs steps 11 and 12 (epoch 1). It refuses when a B9 leader already exists
(use the normal deploy) and when the ref does not fast-forward the deployed commit in `status.json`.

**Way back.** There is no `previous` release before the bootstrap, so `--rollback` does not apply to it. A failed
bootstrap exits 4 and prints the way back: `systemctl --user stop signal-worker`, `rm
~/.config/systemd/user/signal-worker.service`, `systemctl --user daemon-reload`, then `./install.sh &&
worker/start.sh --systemd` from the deployed checkout. After it has held: `./worker-deploy --rollback --execute`
undoes a later deploy, `./worker-deploy --config <old12> --execute` a config change (`<old12>` is printed).

**Afterwards.** Update the site's notes file with what changed. Retire
`<remote-check dir>` only after one wk-build ran from the pinned release copy ("Remote-check pin",
"Retiring the untracked tree": `SW_REMOTE_CHECK` in `/proc/<MainPID>/environ` names
`releases/<sha12>/tools/remote-check/`); until then a flat start still uses it.

- **A-B9.S-1** (2026-12-01) `worker.rerun_repos` goes in after the bootstrap with `worker-deploy --config` (one more
  handover to the same release, and the B9 config path used once while watched), not with `./install.sh
  --apply-config` between the drain and the bootstrap (alternative: that, one handover fewer but a longer stop;
  revert: run the config step before step 2 with `--apply-config`).

### The normal deploy, rollback and status

```
./worker-deploy local/<branch> --skip-tests          # dry run
./worker-deploy local/<branch> --execute             # tests, gates, asks once, cutover, probation (10 min)
./worker-deploy --rollback                           # dry run of the way back to `previous`
./worker-deploy --rollback --execute                 # G2 and G4 only, then the same handover
./worker-deploy --status                             # leader, unit, releases, wktask-*/wkbuild-* units, last deploys
```

A deploy that was interrupted after the flip leaves `current` != the leader's release; the next run re-points
`current` at the leader's release first, so `previous` stays right. GC keeps the newest 5 releases
(`SW_DEPLOY_KEEP`), `current`, `previous`, the leader's release, every release a `runs/*.run.json` names, and
every release whose id appears in a live `wktask-*`/`wkbuild-*` unit's `ExecStart`/`Environment`; it removes the
rest with their `~/.signal-worker-ro/releases/<sha12>`.

### Relaunching the agent's session (B9.9)

The session's hooks are registered through `~/.signal-agent/current/session/hooks` when it runs from a release
(`signal-agent-start` runs `current/session/launch.sh` after the bootstrap), so a deploy that changes only hook
content, `worker/` or `scripts/` needs no relaunch. Every launch writes `session-fingerprint.json` (fingerprint,
claude's pid, `launched_at`, release) in the session's state dir; the dispatcher copies it into `status.json`
`session`. When step 8 says a relaunch is needed (or unknown), as the agent user on a terminal:

```
./worker-deploy --relaunch                     # dry run: what it would do
./worker-deploy --relaunch --execute           # RELAUNCH event, wait for the ready file, print the restart step
./worker-deploy --relaunch --execute --wait-fingerprint   # then also wait (15 min) for the new launch's fingerprint
```

`--execute` removes an old `~/.signal-agent-data/relaunch-ready`, writes a `RELAUNCH` event to the second watch
("update HANDOFF.md, then write `~/.signal-agent-data/relaunch-ready`") and waits up to 10 min (poll 10 s;
`--ready-timeout S`, `SW_RELAUNCH_READY_SECONDS`, `SW_RELAUNCH_POLL_SECONDS`) for that file, newer than the event.
Then it prints the restart step, which stays by hand: in the session's pane type `/exit` (or
`kill -TERM <pid>`, the pid from the fingerprint), then run `signal-agent-start` in the same pane. On a timeout it
exits 1 and the session keeps its old settings. `--wait-fingerprint` waits (`SW_RELAUNCH_FP_SECONDS`, 900) for a
fingerprint with a new pid and checks it is the current release's. It does nothing when the session already runs
the current fingerprint, and refuses when the current first prompt is not approved.

### Deploy requests and the supervisor on B9 (B9.10)

- **Supervisor on a B9 install.** Once the persistent `signal-worker.service` exists, `worker/start.sh --systemd`
  refuses, so the supervisor's start (and the start half of a drain-restart) is `systemctl --user reset-failed` +
  `systemctl --user start signal-worker`; the stop half stays `systemctl --user stop --no-block` (`Restart=always`
  does not restart a unit stopped on purpose). A pre-B9 install keeps `start.sh --systemd`. The bootstrap
  re-renders `signal-worker-supervisor.service` (when installed) so it runs `~/.signal-agent/current/worker/
  supervisor.py`; `./install.sh --supervisor` does the same once the persistent unit and `current` exist.
- **the agent:** `task.py deploy request <sha12> --approved-msg <ts>`, where `<ts>` is its DM
  `DEPLOY harness <sha12> (<branch>): <summary>` that the owner approved with a thumbs-up. The supervisor
  (`worker/deployreq.py`) checks on the host: at least 3 clean manual B9 deploys in `deploys.jsonl` (D-BG4),
  `approvedmsg.verify` against `sent.jsonl`/`messages.jsonl` in the agent home, the message not used before, the
  sha on the named branch, at most 3 accepted in 24 h, not during a merge step (deferred up to 10 min, then
  refused). The run uses `--from-bot`: fast-forward only, tests not skippable, no first-prompt change and no
  session change. Answer: `task.py deploy result <id>`, plus a `DEPLOY` line.
- **the read user:** as the read user, `./worker-deploy <ref> --execute` (or `--rollback --execute`) only files
  `<requests dir>/R<ts>-<hex>.json` and follows `<id>.log` there (`--no-wait` returns at once); the
  answer is `<id>.result.json`. Accepted only from a regular file owned by a user in `SW_DEPLOY_REQUEST_USERS`
  (default the read user), in a dir owned by the agent user that others outside the group cannot reach.
- **Both routes** run `worker-deploy --run-request <state dir>/deploy-requests/<id>.json` (the current release's tool,
  `--repo <deployed checkout>`) as a transient unit `worker-deploy-<id>` (`RuntimeMaxSec` 4 h): a dry
  run first, then `--execute --yes` only when the dry run passed. One deploy at a time; the supervisor's tick never
  waits for it and answers when the unit has ended.
- **Create the request dir once, by hand, as the agent user** (not done by any tool):
  `install -d -m 3770 -g the shared group <requests dir>` (owner the agent user, group the shared group, setgid + sticky so
  the read user cannot remove the agent user's answers). Check that neither the session's nor the worker's sandbox can read it
  (neither grants `<requests dir>`).
- **Assumptions (B9.10, 2026-12-01), pending the owner's CONFIRM/REVISE:**
  A-B9.10-1 a supervisor restart on B9 stays the drain-restart (stop, then start), not a handover: its triggers
  (stale heartbeat, stalled task, config not loaded) are the cases a handover does not fix (alternative: SIGUSR1
  handover; revert: `decide_restart`). A-B9.10-2 B9 is detected by the persistent unit file, the same test
  `start.sh --systemd` uses; `SW_SUPERVISOR_START`, when set, still wins (tests). A-B9.10-3 a deploy runs in its own
  transient unit, because the supervisor's oneshot has a 5 min limit (alternative: a long tick; revert: none).
  A-B9.10-4 the bot gives the approved DM's timestamp explicitly (`--approved-msg`), like `task.py submit`, rather
  than the supervisor searching the ledger. A-B9.10-5 D-BG4's "after 3 clean manual B9 deploys" is enforced in
  code from `deploys.jsonl` (records without `via`). A-B9.10-6 (revised by B9.9) the bot path refuses when step 8's
  session fingerprint says a relaunch is needed or unknown, or when the new first prompt is not approved; it no
  longer diffs `session/` (a hook-content change reaches the session through `current/` and needs no relaunch). A-B9.10-7 the read user's requests have
  no daily budget; only one deploy runs at a time. A-B9.10-8 as any user but `SW_DEPLOY_OWNER` (the agent user),
  `worker-deploy` only files requests (no local dry run: the read user cannot read the agent user's state); `--status` and
  `--bootstrap` refuse. A-B9.10-9 the bootstrap re-renders the supervisor's service file only (never the timer)
  and only when it is installed.

### Finishing items (B9.13)

- **Shadow diff (A-B9.7-4).** Step 6 runs the old release's `dispatch.py --shadow` as its own process
  (`python3 -I <old>/worker/dispatch.py`, the old release's code, 300 s timeout) on a second copy, and compares the
  two JSON summaries in worker-deploy with `shadow_actions()`/`shadow_diff()` (a local copy of `shadow.actions()`;
  no release's code is imported into worker-deploy). A repeated action counts each time. Output: `WARN shadow: N
  difference(s) from <old12>'s pass` and up to 40 `shadow diff: - x` (only blue) / `+ x` (only green) lines, or
  `shadow: no difference`. `deploys.jsonl` gets `shadow_diff`: `{against, n, diff}` (at most 40 lines),
  `{against, error}` when the old pass failed, timed out or printed no JSON (`WARN shadow: no comparison ...`),
  or `{skipped}` when the old release has no shadow pass. It never refuses a deploy; only green's own pass
  failing does (G3, as before).

- **KillMode=mixed.** `service/signal-worker.service.template` has `KillMode=mixed`: `systemctl --user stop
  signal-worker` sends SIGTERM to the dispatcher only (the drain), and after it exits anything left in the unit's
  cgroup gets SIGKILL. Tasks and wk-builds are not in that cgroup: each is a transient unit of its own
  (`systemd-run --user --unit=wktask-<id>` / `wkbuild-<task>-<n>`, `KillMode=control-group`, `CollectMode=
  inactive-or-failed`), so a stop, a restart or a handover exit of the dispatcher never kills them. An installed
  unit file changes only when the bootstrap or `./install.sh --release ... --units` re-renders it, followed by a
  `daemon-reload`; the running dispatcher keeps the old setting until its next start.
- **Unit environment.** Step 1 of a deploy, a rollback and the bootstrap reads the unit's `Environment=` lines
  (`tools/unitenv.py`): `signal-worker.service`, then `signal-worker.service.d/*.conf` in lexical order of the
  file name, with systemd's rules (several assignments per line, double or single quotes, C escapes, a later
  assignment wins, an empty `Environment=` drops the earlier ones, `%%` and `%h`, continuation lines). For the
  bootstrap the unit file is the one it is about to write (`release.render_unit()`), plus the drop-ins already
  there. It compares what `worker/start.sh` would make of that (an unset or empty variable is start.sh's
  default, computed with the unit's `HOME` if a drop-in sets one, else worker-deploy's; `SW_HANDOVER_DEFER_SECONDS`
  defaults to 600 as in dispatch.py) with worker-deploy's own values of `SIGNAL_AGENT_HOME`, `SIGNAL_AGENT_DATA`,
  `SW_STATE_DIR`, `SW_RO_DIR`, `SW_UNIT_PREFIX` and `SW_HANDOVER_DEFER_SECONDS`. Paths are compared after
  `normpath`, the defer as a number. A difference refuses (exit 1, nothing changed) with one clause per variable:
  the unit's value and where it was set (or "unset there: start.sh's default"), worker-deploy's value, and the fix:
  run worker-deploy with the unit's values, or correct the unit or a drop-in and `systemctl --user daemon-reload`
  (the running dispatcher keeps its environment until it next starts). `EnvironmentFile=`, other specifiers and
  unparsable lines are printed as `note: unit env: ...` and otherwise ignored. A match prints `unit env: ...
  agree`. The real-systemd smoke's sandbox drop-in (`tools/smoke_systemd.py` `write_dropin`) passes this check;
  `tests/test_worker_deploy_b913.py` runs that very function.
- **Assumptions (B9.13, 2026-12-01), pending the owner's CONFIRM/REVISE:**
  A-B9.13-1 the comparison is a pure local function over the two summaries, each produced by its own release in
  its own process, rather than a third subprocess running the new release's `shadow.actions()`: the reading is
  ten lines of data handling, and a test keeps the copy equal to `worker/shadow.py`'s (alternative: run
  `<new>/worker/shadow.py` as a compare command; revert: `Deploy.shadow_compare`).
  A-B9.13-2 the diff is a multiset (an action blue did twice and green once is one `-` line) and is capped at 40
  lines in the output and the record (alternative: a set, as before; revert: `shadow_diff`).
  A-B9.13-3 `KillMode=mixed` replaces A-B9.5-8's `KillMode=process` now that no task or build is the dispatcher's
  child; a helper still running when the dispatcher exits is killed rather than left in the cgroup (alternative:
  `control-group`, which would SIGTERM helpers mid-drain too; revert: the template's `KillMode=` line, then
  re-render the unit and `daemon-reload`).
  A-B9.13-4 a unit whose environment differs from worker-deploy's is refused, not fixed: writing a drop-in would change
  the live dispatcher's dirs on its next start without anyone deciding it (alternative: bake worker-deploy's values
  into a drop-in; revert: make `Deploy.unit_env_check` print a warning instead of refusing).
  A-B9.13-5 only the unit dir's own `<unit>.service.d/*.conf` drop-ins are read (not `/etc/systemd/user`,
  `service.d/` top-level drop-ins or `EnvironmentFile=`, which this harness never writes; each would be a note at
  most), and the systemd user manager's `HOME` is taken to be worker-deploy's own unless the unit sets `HOME`.
  A-B9.13-6 SW_UNIT_NAME is not compared: it already chooses which unit file is read, so a different name shows
  up as "no persistent unit" instead.

### Config changes, state restore and the old deploy path (B9.12)

- **`worker-deploy --config [<commit>]`** replaces `./install.sh --apply-config` on a B9 install (design Q6). As the agent user
  on a terminal; a dry run unless `--execute` (then it asks once; `--yes` skips). `<commit>` (default `HEAD`) is a
  commit of the shared source (`SAS_SRV_CONFIG`, default the shared config source, read with
  `git -c safe.directory=...`; worker-deploy is the only B9 piece that reads it, the runtime still reads only the
  installed copy). Steps, in the usual `[n/12]` lines:
  1. refuses a dirty source tree, a commit that is not there, a commit (or any commit since the one
     `config.applied` names) without a `Signed-off-by:` line, and a commit whose `config.json` is not a JSON
     object; the leader checks, the unit environment and G0 as for a deploy. The changed top-level keys are
     printed (the full diff only on a terminal and never into the log: it holds phone numbers and group ids).
     When the installed copy already has that content and the leader runs on settings for it, nothing is handed
     over (`config.applied` is updated to the commit).
  2. the user manager.
  3. render the running release against the candidate into `~/.signal-agent/rendered/<sha12>-<cfg12>/worker`
     (`tools/release.py render_config`, the release's own `worker/start.sh --render-config`, read-only, with
     `RENDER.json`; `<cfg12>` is the first 12 hex digits of the file's sha256). A dry run renders into its temp
     dir. A release from before B9.12 has no `--render-config` and is refused.
  4. and 6. and 7. not run (same release: no tests, shadow or compatibility to compare).
  5. G2: the running release's `dispatch.py --check --config <candidate>` with the new settings dir.
  8. the session fingerprint is checked after the install (the session renders from the installed copy).
  9. the leader again.
  10. `config.json` (0640, `rename(2)`) and `config.applied` (`commit`, `source`, `applied ... by`, `sha256`, as
      `install.sh` writes it) are installed, the old copy goes to `config.json.previous`, and the leader gets
      SIGUSR1: a handover to the same release. The unit restarts it; `start.sh --from-release` picks the settings
      rendered for the installed `config.json` (`worker/cfgrender.py conf-dir`), else the ones from the build.
  11. the next epoch on the same release, then probation, as for a deploy. A refused handover, a dispatcher that
      exits without one, or a probation failure puts the old `config.json` and `config.applied` back (and, after
      the restart, hands over again): exit 3.
  12. `DEPLOY ok: config <old12> -> <new12> on <release>, ...` (undo: `worker-deploy --config <old12> --execute`),
      `deploys.jsonl` (`kind: config`, `config`, `release`), the scratch log. Then the session: relaunch needed or
      not (`worker-deploy --relaunch --execute`), and a first prompt the config changed is approved on the terminal
      (`launch.sh --approve-prompt --keep-previous`) or the command is printed.
  With no dispatcher running it installs and renders, and starts nothing. `worker-deploy <ref> --config` together is
  refused: deploy the code, then the config.
- **ConfigStale on a release becomes a handover.** `dispatch.py` (`config_handover_ready`) hands over instead of
  draining when the installed `config.json` has settings rendered for it (a per-config render, or the release's
  own when it was built with that config) that it does not run on yet. So the order "install, then SIGUSR1" has
  no race: whichever the dispatcher sees first, it hands over. Without such a render (a hand edit) it drains as
  before.
- **A deploy or rollback to a release built against another config** first renders it for the installed one
  (`[3/12]`, `settings: ... re-rendered for the installed config`), so it never starts on stale settings. G2,
  G3 and the session fingerprint use the same settings dir. Release GC removes a release's renders with it.
- **`install.sh --apply-config` is retired on a B9 install** (the persistent unit file exists): it refuses and
  points at `worker-deploy --config`, because it would install a config with no render for it and the dispatcher
  would stop with ConfigStale and drain.
- **`worker-deploy --rollback --restore-state <epoch>`**, for a rollback the previous release cannot read the state
  for (G4 refuses a plain `--rollback`): `<epoch>` names `<state dir>/state-backups/<epoch>/` (`statefmt.migrate`'s
  backups: `state/...` and `data/...`). Only while `tasks/running` is empty. The dry run lists the files and how many
  live files the previous release cannot read now. `--execute`: `systemctl --user stop signal-worker` (the drain,
  with nothing running), each live file copied to `state-backups/pre-restore-<now>/` and replaced by the backup's,
  then the previous release's own `statefmt.py scan` must find nothing it cannot read and its G2 must pass; then
  `current` flips and the unit starts on it, with probation. A check that fails puts the live files back and
  starts the release that ran (exit 3). Refused with `--from-bot` and as a deploy request (the agent user only).
- **The old deploy path on a B9 install.** Detection is the persistent unit file
  (`${SAS_SYSTEMD_USER_DIR:-~/.config/systemd/user}/signal-worker.service`), the supervisor's `Paths.b9()` test.
  `./deploy.sh` / `scripts/deploy.ts` phase A (the agent user) refuses (exit 2) and prints the worker-deploy commands; phase B
  (the read user, `safe.directory`) is unchanged. `worker/start.sh --systemd` refuses (exit 2) before it renders or
  copies anything, naming `systemctl --user start signal-worker` and worker-deploy. On a pre-B9 install all three work
  as before.
- **Assumptions (B9.12, 2026-12-01), pending the owner's CONFIRM/REVISE:**
  A-B9.12-1 per-config settings live in `~/.signal-agent/rendered/<sha12>-<cfg12>/` (outside the read-only release
  dir) and `<cfg12>` is the config file's content hash, not its commit: the same content from two commits shares a
  render, and it works with the shared source turned off (alternative: the config commit; revert:
  `cfgrender.render_dir`).
  A-B9.12-2 the start picks the settings by the installed `config.json`'s hash (`cfgrender.conf_dir`), with no
  pointer file: installing the config is what switches them (alternative: a per-release symlink that worker-deploy
  flips; revert: the `CONF_DIR=` lines in `start.sh --from-release`).
  A-B9.12-3 `dispatch.py`'s ConfigStale hands over only when settings for the installed config exist and are not
  its own; otherwise it drains as before, so a hand edit cannot cause a restart loop (alternative: no dispatcher
  change and rely on SIGUSR1 arriving first; revert: the `config_handover_ready` branch in `guarded_pass`).
  A-B9.12-4 `--config` validates with the running release's `dispatch.py --check --config` (the worker block and
  the rendered settings), and keeps `--apply-config`'s rules (clean tree, sign-off since the applied commit); it
  does not run `install.sh --check`'s session checks (alternative: also run the release's `install.sh --check`
  against the candidate; revert: n/a).
  A-B9.12-5 the session is checked after the install, not gated: the session renders from the installed copy only,
  so a fingerprint of the candidate would need a launch.sh change; a relaunch need is reported and an unapproved
  new first prompt is approved on the terminal or printed (alternative: refuse a prompt-changing config without a
  terminal, like step 8; revert: `Deploy.config_session`).
  A-B9.12-6 a failed config handover or probation puts back the previous `config.json` and `config.applied`
  (exit 3); `config.json.previous` keeps the last one for a human; with no dispatcher running nothing is started.
  A-B9.12-7 `<ref> --config` in one run is refused (two steps) rather than the design's combined gate (alternative:
  build, render for the candidate, one handover; revert: n/a).
  A-B9.12-8 `install.sh --apply-config` refuses on a B9 install rather than warning: without a render it ends in a
  ConfigStale drain (alternative: make it call worker-deploy --config; revert: the check in `apply_config`).
  A-B9.12-9 deploys and rollbacks render a release for the installed config when it was built with another one
  (`ensure_render`); a dry run renders into its temp dir.
  A-B9.12-10 `--restore-state` is a modifier of `--rollback`, needs an idle moment and stops the unit (no handover:
  the previous release may not read the newer run records), keeps every replaced live file, and checks with the
  previous release's own `statefmt.py scan` and G2 before it flips. No `--no-rollback` flag was added: worker-deploy
  still never forces a contract change (G4 refuses), and `--restore-state` is the way back when one got through or
  a migration went wrong (alternative: the design's `--no-rollback`; revert: n/a).
  A-B9.12-11 on a B9 install the old paths refuse instead of warning and continuing: `deploy.sh` would fast-forward
  the source checkout and restart with a drain, bypassing the release layout and the handover, and
  `start.sh --systemd` cannot start the persistent unit's name anyway. All of deploy.ts phase A refuses (also
  `--verify-only`); phase B (the read user) is untouched (alternative: warn and continue; revert: the checks in
  `scripts/deploy.ts` `main` and at the top of `worker/start.sh`).
  A-B9.12-12 release GC removes a release's per-config renders with it; renders of kept releases stay (a few KB
  each).

### Real-systemd smoke (`tools/smoke_systemd.py`)

`SW_REAL_SYSTEMD=1 nice -n 10 python3 -I tools/smoke_systemd.py`, by hand as the agent user (about 10 minutes; never from the
test suite). In a sandbox under `/var/tmp/<user>-b9-smoke-XXXXXXXX` (the test fixtures: fake claude, gh, ssh and bun,
fake /proc load files, a local origin) it runs worker-deploy against the real user manager: `--bootstrap` of HEAD,
a task with a wk-build, a deploy to an empty commit on the throwaway branch `local/b9-smoke-b`, `--rollback`
while a second task runs, and a handover refused because a task is held in its result step (exit 3). Every
unit is named under a random `smoke<hex>-` prefix (`SW_UNIT_NAME`, `SW_UNIT_PREFIX`; both default to the live
names and are baked into the unit only when set), the unit file and a drop-in with the sandbox dirs go to
`$XDG_RUNTIME_DIR/systemd/user`, and cleanup (always, also on a signal) stops and kills every `smoke<hex>-*`
unit, removes the files with one `daemon-reload`, deletes the branch and the sandbox. It refuses while the
user manager is unhealthy or slow.

Since B9.13 it also checks (phases 7 to 9; phase 0 is the user manager):
- **Phase 0:** `usermgr.py --json` (bounded `is-system-running` and failed-unit count) and a timed
  `list-units`; it refuses before creating anything when the manager is not `running` (`--allow-degraded`
  accepts degraded within usermgr's limit) or a call is slow.
- **No leftovers (KillMode=mixed):** after each handover (4, 5) the unit is active/running on a new MainPID, no
  process in its cgroup is older than the new dispatcher, and no other sandbox `dispatch.py` runs; after a plain
  stop (7, and again in cleanup, before its `kill --kill-whom=all` safety net) it is inactive/dead, MainPID 0,
  its cgroup empty.
- **The supervisor's start path (8):** `Supervisor.start_dispatcher()` runs in a child with the sandbox env
  (`SW_UNIT_NAME` the sandbox unit, `SAS_SYSTEMD_USER_DIR` the runtime unit dir, no `SW_SUPERVISOR_START` or
  `SW_SYSTEMCTL`), so it takes the B9 branch (`systemctl --user start`); then a new dispatcher must lead.
- **`worker-deploy --relaunch --execute` (9):** with `SW_RELAUNCH_READY_SECONDS=60` and every home, data, state,
  session-state and bin dir asserted to be inside the sandbox; the RELAUNCH notice must land in the sandbox data
  dir, the smoke writes the fake `relaunch-ready`, and the printed restart step (`/exit`, `signal-agent-start`)
  must appear. Nothing restarts, signals or execs a session (worker-deploy only prints that step).
- **The guard:** `guard_unit()` refuses any unit name without this run's `smoke<hex6>-` prefix (`signal-worker`,
  `signal-worker-supervisor.*`, globs) before every stop, kill and start the smoke issues; the supervisor child
  re-checks `supervisor.UNIT`, its dirs and the unit file itself and exits 2 before any systemctl call.
- The run ends with a `PHASE` table (PASS, FAIL or NOT RUN per phase). `--plan` prints the phases, the unit
  names and the guard's self-check and touches nothing. `tests/test_smoke_guards.py` covers the guards, the
  verdicts and the supervisor child against a fake `systemctl`.
- **A-B9.S-2** (2026-12-01) phase 0 refuses a degraded manager by default (the brief: abort if degraded), with
  `--allow-degraded` for a known unrelated failed unit (alternative: usermgr's own rule, degraded within 100
  failed units is fine; revert: `health_verdict`).
- **A-B9.S-3** the supervisor's start path runs in a child process (`SUPERVISOR_DRIVER`) rather than imported
  into the smoke, because `supervisor.UNIT` is read from the environment at import; the child gets the sandbox
  env only (alternative: patch `supervisor.UNIT` in-process; revert: `phase_supervisor`).
- **A-B9.S-4** an "orphan" is a process whose command line runs a `dispatch.py` under the sandbox, outside the
  current MainPID; a leftover in the cgroup is any process started before the new MainPID (alternative: track
  the old dispatcher's children by pid; revert: `judge_unit`).

### Still to do (B9)

B9.1 to B9.13 are built: B9.9 (done: "Relaunching the agent's session", step 8), B9.10 (done: "Deploy requests"),
B9.11 (done: "Remote-check pin"), B9.12 (done: "Config changes, state restore and the old deploy path"), B9.13
(done: "Finishing items", and the smoke's phases 7 to 9). What really remains, all by hand:
- the real-systemd smoke run (`SW_REAL_SYSTEMD=1 nice -n 10 python3 -I tools/smoke_systemd.py`, as the agent user) and the
  full suites on both Pythons plus `bun test scripts/deploy.test.ts` on the final sha;
- the bootstrap itself ("The bootstrap (once)" above), then the session relaunch and the `rerun_repos` config;
- the site's notes file once the bootstrap has held;
- retiring `<remote-check dir>` after one wk-build from a pinned release;
- the session's restart stays a printed step (`/exit` through herdr is the design's open item);
- The owner's CONFIRM/REVISE on the pending assumptions below and in the B9.10 to B9.13 sections.

- **Assumptions (B9.9, 2026-12-01), pending the owner's CONFIRM/REVISE:**
  A-B9.9-1 the fingerprint is the sha256 of the rendered `settings.json`, `mcp.json` and first prompt plus the base
  claude command (without the prompt-file, extra and kickoff arguments); the kickoff line (it varies with the
  NOTES.md size), the session's user-scope `settings.json` and the daemon parts (design Q7, last row) are not in it
  (alternative: add them; revert: `fp_json` in `session/launch.sh`).
  A-B9.9-2 hooks go through `current/` only when `launch.sh` runs from `releases/<sha12>/session` (its physical
  path); a flat checkout keeps its own hooks, so the first launch from a release always differs. The release a
  session runs from is recorded but is not part of the fingerprint (alternative: pin hooks per launch, D-BG2).
  A-B9.9-3 a launch from a release refuses when `current/session/hooks` is missing (fail closed rather than hooks
  that cannot run).
  A-B9.9-4 `--approve-prompt --keep-previous` keeps at most 5 approved hashes, newest first; a plain
  `--approve-prompt` still replaces the file; worker-deploy always uses `--keep-previous`, so the previous release's
  prompt still launches after a rollback (alternative: one hash; revert: drop the flag in step 8).
  A-B9.9-5 an unknown live fingerprint (a session launched before B9.9, or no file) is reported as "relaunch need
  unknown": a direct deploy goes on and says so, `--from-bot` refuses (alternative: treat unknown as needed).
  A-B9.9-6 the prompt approval runs at step 8, before the flip, on a terminal even with `--yes` (`--yes` only skips
  the cutover question); without a terminal a deploy or bootstrap refuses, also as a dry run (so a request's dry
  run fails early); a rollback only warns. This replaces A-B9.8-11 (revert: approve after the cutover).
  A-B9.9-7 `--relaunch` never restarts the session: the restart (`/exit` in the pane or `kill -TERM <pid>`, then
  `signal-agent-start`) is printed, because herdr's `/exit` (design open item) cannot be tested here. "Newer than
  the notice" is an mtime at or after the `RELAUNCH` event file's, and an old ready file is removed first; a
  timeout exits 1 with nothing changed (alternative: send `/exit` through herdr; revert: n/a).
  A-B9.9-8 the waits are overridable for tests and smokes (`--ready-timeout`, `SW_RELAUNCH_READY_SECONDS`,
  `SW_RELAUNCH_POLL_SECONDS`, `SW_RELAUNCH_FP_SECONDS`); `--relaunch` runs as the agent user only (not as a request, not
  `--from-bot`).
  A-B9.9-9 the bootstrap rewrites `signal-agent-start` (`SIGNAL_AGENT_BIN_DIR`, default `~/bin`; install.sh's
  marker, a foreign file moved aside) to run `~/.signal-agent/current/session/launch.sh`, and
  `./install.sh --start-command` writes the same target once the persistent unit and `current` exist, so a later
  install does not point the session back at the checkout (revert: the `launch=` lines in `install.sh`).
  A-B9.9-10 `status.json` `session` carries only `fingerprint`, `pid`, `launched_at` and `release`, read from
  `SAS_STATE_DIR` (default `~/.local/state/signal-agent-session`); the file is mode 0600, the agent user's like the worker.
  A-B9.9-11 the real-systemd smoke's worker-deploy env sets `SAS_SRV_CONFIG=none` and a sandbox scratch and
  CLAUDE.md, so step 8's `--fingerprint` stays off the shared tree.

- **Assumptions (B9.8, 2026-11-30), confirmed by the owner (2026-12-01):**
  A-B9.8-1 worker-deploy is Python (`tools/workerdeploy.py` and a root `worker-deploy` wrapper), not the design's
  `scripts/worker-deploy.ts`: it imports `tools/release.py` and runs the release's own `statefmt.py` and
  `usermgr.py` directly (revert: a TypeScript wrapper that calls it).
  A-B9.8-2 G1 runs the Python suites only, in a `git clone --shared` of the sha (the release dir is read-only and
  has no `.git`, which the tests need); `bun test scripts/deploy.test.ts` is not part of G1 because it tests the
  pre-B9 deploy (alternative: add it). The pass is cached only by an `--execute` run.
  A-B9.8-3 a dry run takes no lock and writes nothing outside its own `/var/tmp` dir; it records nothing.
  A-B9.8-4 the leader is identified only when `status.json`, `leader.json` and the unit's MainPID agree on the pid
  and `/proc` agrees on the start time; any disagreement refuses (alternative: trust `leader.json` alone).
  A-B9.8-5 blue's stop reason comes from its `dispatcher-stop` line in `worker.log`, not `dispatcher-run.json`,
  which green overwrites within seconds.
  A-B9.8-6 the handover wait is `SW_HANDOVER_DEFER_SECONDS` + 60 s; on a timeout or `handover-refused` current is
  flipped back and blue keeps running (exit 3, nothing else to undo).
  A-B9.8-7 probation passes when the handed-over tasks are a subset of the adopted ones; `build-adopted` is counted
  and reported, not compared (blue's handover lists tasks, not builds).
  A-B9.8-8 the auto-rollback signals the new dispatcher only when `leader.json` names it as the new release's
  leader and it is the MainPID; any other running process is left alone (exit 4).
  A-B9.8-9 a refused `--execute` (after the ref resolved) is recorded like a failure: `DEPLOY refused` event,
  `deploys.jsonl`, scratch log.
  A-B9.8-10 without a terminal `--execute` needs `--yes`; on a terminal it asks once, right before the flip.
  A-B9.8-11 (superseded by A-B9.9-6) the prompt approval runs after the cutover on a terminal (not with `--yes`);
  the session relaunch is only printed, triggered by any change under `session/` until B9.9's fingerprint exists.
  A-B9.8-12 GC runs only after a successful deploy; build records carry no release, so a live unit's command
  line is what keeps a release a build runs from.
  A-B9.8-13 the bootstrap never signals and never stops a dispatcher with running tasks; `--stop-old` uses
  `systemctl --user stop` (the drain) only when `tasks/running` is empty; a failed bootstrap does not revert to
  the pre-B9 layout by itself, it prints the way back (alternative: automatic revert; revert: none needed).
  A-B9.8-14 `--rollback` targets `previous`, or `current` when an interrupted deploy left the leader on
  `previous`; it skips G1 and G3 (already passed) and runs G2 and G4.
  A-B9.8-15 the bootstrap's fast-forward check uses `status.json`'s `harness_commit` (the pre-B9 heartbeat's
  record of the deployed checkout); without one it is skipped.
  A-B9.8-16 a deploy or rollback needs the persistent unit file: a B9 dispatcher in the transient unit would hand
  over and exit, and nothing would restart it on the new release (alternative: start the unit after the
  handover; revert: drop the check in `deploy()` and `rollback()`).

## CI re-runs (harness 1130, batch "CI rerun")

The owner approved this on 2026-11-30; it supersedes D15 ("no agent rerun command"), now that the merge gate counts
only the newest run per check. Code: `worker/cirerun.py`, with small hooks in `worker/dispatch.py` and
`scripts/task.py`. Details: README "CI re-runs".

- **Flaky CI is re-run by the upkeep poll.** On an open `worker/` PR with a live standing approval, a failed run on the
  PR's current head whose failed step's log shows a known flake (`worker.ci_flake_patterns`: `jwt:expired`,
  `Failed to download`, `ETIMEDOUT`, `ECONNRESET`, `503` by default) gets its failed jobs re-run once, within the
  per-head cap it shares with the post-push re-run (`worker.ci_rerun_max`). Nothing to relay: it is a digest line.
- **A cancelled run superseded by a newer run of the same workflow is pending, not failed** (workflow concurrency
  groups cancel superseded runs). A cancel with no newer run still counts as failed.
- **`CI FLAKE PERSISTS: <repo> PR #N: ...`** means that run failed again after its one flake re-run (or the per-head
  cap was already used). It is not retried. DM it to the owner; the PR's CI stays red until someone looks.
- **`task.py submit --rerun-failed <run id> --repo <name>`** asks the dispatcher to re-run the failed jobs of a
  completed (`failure`, `cancelled`, `timed_out`) run of one of the worker's own open `worker/` PRs, at the PR's current
  head, in a repo on `worker.rerun_repos`. No 👍 is needed (it is not a work order), but use it only for a failure
  that looks like infrastructure, not to retry a real test failure. Caps: one pending per run, 3 per PR and 10 per
  repo a day; never on a PR whose standing approval was revoked. The answer is printed (or `task.py rerun-result
  <X-id>`); a refusal says which guard failed. `CI RERUN <run> on <repo>#<pr>` and `CI RERUN DONE <result>` follow as
  events; DM the DONE line to the owner when it is not `success`.

Assumptions made at build time, confirmed by the owner (2026-12-01):

- **A-rerun-1** How the request travels. Chosen: `task.py submit --rerun-failed` writes `tasks/ci-rerun/<X-id>.json`
  and waits for `tasks/ci-rerun-results/<X-id>.txt`, like `claims release`, answered in `side_jobs()` (also while
  tasks run). Alternative: a queued task file through `process()`. Why: no worker slot, no task record, an immediate
  answer, and no change to `parse_task()`, which the parallel batch also edits. Revert: drop the `ci_rerun_requests`
  call in `side_jobs()`.
- **A-rerun-2** "Per day" is a rolling 24 hours, counted from requests gh accepted (a refused or failed `gh run rerun`
  does not count). Alternative: the UTC calendar day. Revert: change `cirerun.counts()`.
- **A-rerun-3** Requested re-runs do not count against `ci_rerun_max`'s per-head book, and the poll's flake retries do
  not count against the 3-per-PR/10-per-repo caps: they are separate budgets. Alternative: one shared budget.
  Revert: call `RerunBook.take` in `ci_rerun_request()`.
- **A-rerun-4** A PR with no grant at all may get a requested re-run (only a revoked grant blocks it, as approved).
  An ended grant needs nothing extra: the PR must be open anyway. Alternative: require a live grant. Revert: check
  `prwork.live_grant` in `cirerun.request_guard()`.
- **A-rerun-5** Neither path spends an upkeep action of the PR's grant (they are capped on their own). Alternative:
  one action per re-run, like a ready flip. Revert: call `spend()` in `flake_upkeep()`.
- **A-rerun-6** Pattern matching: literal text, any case, never inside a longer word or number (so `503` does not match
  `15030` or a log timestamp), against the failed step's time window of each failed job's log (at most 3 jobs, the
  last 64 KiB of each), or the whole tail when the step has no usable times. Alternative: regexes, or the whole run
  log (`gh run view --log-failed`, which downloads every job's log). Revert: change `cirerun.flake_match()` and
  `failed_log_text()`.
- **A-rerun-7** The flake retry considers only `failure` and `timed_out` (a cancelled run is usually deliberate); a
  request may also re-run a `cancelled` run, as approved. Only the newest run per workflow and event counts.
- **A-rerun-8** Event noise: a flake re-run is a digest line and a log line only; only `CI FLAKE PERSISTS` (and a
  failed `gh run rerun` in the poll, reported the same way) is an event. When the shared per-head cap is already used
  by post-push re-runs, a matching failure is reported as `CI FLAKE PERSISTS` (it has failed at least twice at that
  head). Alternative: an event for every flake re-run. Revert: add a `write_event` in `flake_upkeep()`.
- **A-rerun-9** `worker.ci_rerun_max: 0` turns the flake retry off too, as does `ci_flake_patterns: []`.
- **A-rerun-10** A requested re-run is tracked for its `CI RERUN DONE` for at most 6 hours, checked every 2 minutes
  (at most 10 checks a pass); after that `CI RERUN DONE unknown` ends the tracking.
- **A-rerun-12** (added by the owner's approval, 2026-11-30, ahead of example-wallet's workflow concurrency groups) A
  `CANCELLED` check run counts as pending, not failed, in the merge gate and CI state (`merging.checks_state`) when a
  newer run of the same workflow exists on the PR's current head: a higher Actions run id (from the check's link),
  else a later start, else a run not started or finished yet. A cancelled run on an older head is not in the current
  head's checks at all. A cancel (or a timeout) with no newer run still counts as failed, as before. The poll's flake
  retry never re-runs a cancelled run (superseded or not); `task.py submit --rerun-failed` still may. Alternative:
  treat every cancel as pending. Revert: drop the `superseded_cancel()` call in `checks_state()`.
- **A-rerun-11** `task.py health` shows `running: N` and adds `(K stalled: no output for M min or more)` only when K
  tasks are stalled (same rule as the per-task `STALLED` flag: worker phase, not stopping, quiet for
  `stall_minutes`). Before, the label appeared whenever anything ran.

## Fix-ups: typed host actions, test-key allowlist, single-order grants (harness 1130, fix-ups)

- **Typed host fix-ups (B6; D1, D2, D15; report item 7).** `task.py fixup <verb> ...` asks the dispatcher to run one
  fixed action on the host, as dev. Never a free-form command: the verbs and argument patterns are in
  `scripts/fixupspec.py`, checked by task.py and again by the dispatcher (`worker/fixups.py`).
  `message-fix --pr N` (our own worker/ PR: the B2 same-tree repair, re-signed, lease push, local branch synced by
  B3's sync); `enqueue --pr N --head <sha>` (one of `worker.owner_login`'s own non-worker/ PRs: open, ready, green at
  exactly that sha, on the default base, no header-word lines, CLEARED where `merge_clearance` has a rule, into a
  merge queue only); `merge-abort --task T`, `stash-drop --task T --stash <sha>` and `scratch-prune --task T --glob G
  [--older-than-days D]` (only in task T's own kept worktree: finished, not running, registered, not a symlink).
  **Authority:** The agent runs `task.py fixup ... --line`, DMs the owner the printed `FIX-UP ...` line with what and
  why, and after his 👍 on that message submits with `--approved-msg <ts>` (approvedmsg.verify, the same check as
  work orders; each 👍 used once). `message-fix` alone may instead run under the PR's live grant (`--grant`; one
  upkeep action). There is **no CI-rerun fix-up verb** (D15); CI re-runs, approved later, go through `task.py submit
  --rerun-failed` (see "CI re-runs"). Each fix-up writes a `FIX-UP` event and an action-log line
  (daily digest).
- **Secret-scan allowlist for test fixtures (report item 9).** `worker.secret_allowlist`: reviewed rules
  `{"name", "paths": [globs], "pattern": regex, "why"}`. A finding passes only when it is a high-entropy assignment
  (never a token shape such as `ghp_`/AKIA/`sk-`, a private key block or a secret file), its path matches a rule's
  glob, and the added line matches that rule's pattern. Both the push guard and the dispatcher's keep/ scan apply
  it; allowed findings are logged (`secret-allowlisted`). A refusal names `path:line`, the scanner rule
  (`assign-entropy`, `token:github-token`, ...) and which allowlist rule covers the path but not the line. Default:
  no rules (nothing changes until the owner adds one). Suggested rule:
  `{"name": "test-keys", "paths": ["**/__tests__/**", "**/*.test.ts", "**/*.test.tsx", "**/*.spec.ts"],
  "pattern": "\\b(test|fixture|mock|fake)[A-Za-z0-9_]*(Key|Seed|Secret)\\b", "why": "per-run generated test keys"}`.
- **Single-order follow-up grant (report item 10).** A PR from a single work order (or a `--prs` order) approved
  after this deploy gets the same follow-up approval as a segment's PR: 72 h, 20 actions, merge once green and
  CLEARED, ready, tip merge, daily digest, `task.py revoke-segment` to stop. The task's result names it
  (`follow-up approval: single-order follow-up approval B...`), and `task.py submit --segment B... --repo R --pr N
  --merge|--ready|--tip-merge` uses it. Rule `single-order-1` takes effect when the dispatcher first starts with it
  (`<state dir>/grant-rules.json`); older orders are unchanged. Records and grants carry `grant_rule`.
- **claims.md format header (item 16).** `task.py claims --format` prints the one-line header
  (`# claims-format: 1 | repo | paths ... | review-by: YYYY-MM-DD ...`); `task.py claims` says whether the file has it.
  The parser reads it as a comment, and an unknown version is reported but still parsed (fail open).
- **Second watch after a restart (item 17).** `task.py notify` records the event ids it printed in
  `tasks/notify-delivered.json`; a restarted watch prints `SECOND WATCH RESTARTED: N event(s) already delivered ...`
  instead of replaying them. With no record yet, older events are marked `REPLAY (...)`, and an idle event is marked
  no longer current when `idle.json` says the worker is busy.
- **Batch status (item 18).** `task.py status --prs 1233,1239,...` (at most 10, one batch a minute): compact status
  of each (state, mergeability, checks) in one answer within about 75 s in all; PRs the budget did not reach are
  named. Reviews and threads still need `--pr N`.
- **Assumptions (fix-ups, 2026-11-30), confirmed by the owner (2026-12-01):**
  - **A-fix-1** Which fix-ups may run under a grant? Only `message-fix` (it is the upkeep repair the grant already
    covers); the others need a 👍 (D1). Alternative: grants for merge-abort too. Revert: `fixupspec.GRANT_VERBS`.
  - **A-fix-2** "Kept worktree" = `<work_dir>/.wk-worktrees/<repo>/<task id>` of a finished, non-running task, registered
    with the repo. Stash drop accepts a stash made on that worktree's branch, or a detached one based on its HEAD.
    Alternative: name worktrees by branch. Revert: `fixups.kept_worktree` / `stash_drop`.
  - **A-fix-3** scratch-prune removes untracked (ignored or not) regular files and symlinks only, never directories,
    never through a symlinked directory, at most 1000, default older than 7 days. The owner's wording placed it in the
    task's kept worktree, not the agent's folder (the plan's version). Revert: `fixups.scratch_prune`.
  - **A-fix-4** A 👍 is recorded as used only after its action ran; a refusal leaves it reusable (every action is
    idempotent). Alternative: use it before running, as claim releases do. Revert: move `ledger_add` in `fixups.authorize`.
  - **A-fix-5** The owner-PR enqueue is one-shot: the dispatcher enqueues and does not watch the queue (GitHub tells
    the author). It requires a merge queue (never a direct merge) and the default base. `worker.owner_login`
    (no default; set it in config, and `fixup enqueue` refuses while it is unset) names the author. Revert: route it through a sequence record like `--merge` orders.
  - **A-fix-6** Allowlist rules come from config only (no built-in default), cover only the high-entropy heuristic, and a
    rule's glob or pattern may not match everything. gitleaks hits at an allowlisted spot are dropped as duplicates.
    Alternative: ship the suggested rule as a default. Revert: empty `worker.secret_allowlist`.
  - **A-fix-7** Single-order grants also cover each PR of a `--prs` order (one segment per 👍), not merge-only orders;
    "after this deploys" = the first dispatcher start running rule `single-order-1`. `cancel --all/--wo` does not end
    it (as for a finished backlog's segment); `task.py revoke-segment` does. Alternative: standalone orders only.
    Revert: `singlegrant.eligible`.
  - **A-fix-8** Batch status is compact (no reviews, threads or overlap lines), limited to 10 PRs, a 75 s budget, 30 s per
    gh call, one batch a minute. Revert: `worker/statusbatch.py` constants.
  - **A-fix-9** The second watch's record is the set of delivered event ids (the newest 600), written by task.py notify
    (its only write). Finished-task lines are still announced once per watch run (they stay pending until acked).

## Integration of the CI-rerun and fix-up batches (deploy 1201)

`local/deploy-1201` merges the fix-ups batch onto the CI-rerun batch, which sits on the deployed 1130 hotfix. All
three keep their behaviour. Assumptions made while integrating, confirmed by the owner (2026-12-01):

- **A-int-1** Where `fixups.tick` runs in `one_pass()`. Chosen: after `claims_tick`, and after the hotfix's
  `flush_cancels`, so a waiting cancel or revoke is applied before any fix-up, as before every other host-side
  step. Alternative: fix-ups before the flush (fix-ups only touch finished tasks' worktrees and PRs).
  Revert: move the `fixups.tick` call above `flush_cancels` in `one_pass()`.
- **A-int-2** Batch status shows each PR's head. Chosen: `statusbatch.VIEW_FIELDS` asks for `headRefOid` too, so
  the `head:` line the CI-rerun batch added to `prwork.status_text` is filled in (it would read `head: unknown`).
  Alternative: leave it out of batch answers. Revert: drop `headRefOid` from `statusbatch.VIEW_FIELDS`.
- **A-int-3** The agent's prompt (B7) gets one short section, "CI re-runs, host fix-ups and batch status": requested
  re-runs only for infrastructure failures (expired token, download or network error, 5xx), never for a test or lint
  failure, after checking the PR's head with `status --pr N`; leave known flakes to the dispatcher's own retry; tell
  The owner by DM of each requested re-run (information, not an approval; none is needed, A-rerun-4) and relay a
  `CI RERUN DONE` that is not `success` and every `CI FLAKE PERSISTS`; fix-ups by `--line`, a 👍, then
  `--approved-msg`, with `--grant` for `message-fix` only (A-fix-1). Alternative: no DM for a requested re-run.
  Revert: edit that section of `session/first-prompt.md.template`.

## Integration of B9 with deploy 1201 (`local/b9-int2`, 2026-11-30)

`local/b9-int2` is `local/b9-ctl` (B9.5, B9.1, B9.6, B9.2, B9.3, B9.4 on 6c907db) with `local/deploy-1201` merged in
(`--no-ff`), so B9 builds on what ships next. Git merged `worker/dispatch.py` cleanly; checked by hand: `one_pass()`
keeps deploy 1201's order (claims, `flush_cancels`, then `fixups.tick`, the merge step, `review_poll` then
`ci_rerun_pending`) and B9.3's handover checks (nothing starts once SIGUSR1 came, including after the merge step);
`side_jobs()` carries the CI re-run requests and is still called on task threads. Conflicts: the import line of
`scripts/task.py` (B9.5's `realpath` plus deploy 1201's `fixupspec`) and this file (both sides' sections kept).
Assumptions, confirmed by the owner (2026-12-01):

- **A-int2-1** Deploy 1201's new state files are registered in `worker/statefmt.py`, all read 0..1 and written 0
  (their writers, `cirerun._save`, `singlegrant.rule_since` and `task.py notify`, do not stamp yet):
  `ci-rerun.json`, `grant-rules.json` and `tasks/notify-delivered.json` as objects (`legacy` 1: their readers
  look up named keys), `ci-flake.json` as a map (`legacy` 0: `FlakeBook.put` iterates it). The request and
  answer dirs `tasks/ci-rerun/`, `tasks/ci-rerun-results/`, `tasks/fixup-requests/` and `tasks/fixup-results/`
  are in `statefmt.UNVERSIONED` (drained each pass). Alternative: stamp them now (writes 1). Revert: drop the
  four specs and the four UNVERSIONED entries.
- **A-int2-2** `worker/fixups.py` and `scripts/workercfg.py` find their own dir with `realpath(__file__)`, as
  B9.5 requires of every entry point (the release-layout scan test): under `~/.signal-agent/current` an
  `abspath` would mix releases. Alternative: none sensible. Revert: back to `abspath` (the scan test fails).

## Planning batch (`local/plan-1201`, 2026-12-01)

Plan items A-65 to A-68 of the agent-collab plan, built on `local/b9-deploy` and not deployed. Assumptions carry ids
`A-plan-<n>` and stay open until the owner confirms or revises them.

### Parallel map in segment briefs (A-65)

A backlog or track work order carries a **parallel map** before its `Work order (backlog):` line
(`scripts/parallelmap.py` has the format): a `Parallel map: <step> (area: <area>)` line, `Critical path:`,
`Gates (not dependencies):` (lab runs and demos, never a dependency), and one table row per part with Part, Kind
(contract, body, wire-up), Lane, Area (or the header's), Paths, Seams touched, Tier (predicted), Depends on
(`none`, `merged <part or #PR>`, `contract <part>`, `part <n>`) and Size. The agent cuts slices contract first, then
body, then wire-up (the first prompt says how), and checks a draft with `task.py map --file <draft>`.
`task.py submit --backlog` prints the map's warnings and still queues; the dispatcher logs them (`parallel-map`)
and stores each part's row as `parts[i].map` in the backlog record (lane, area, paths, tier, kind). The lane and
area caps (below) read it.

- **A-plan-1** A missing or imperfect map is a warning, never a refusal, in `task.py` and in the dispatcher.
  Why: the brief asked for warn-not-fail, and a refusal would strand an approved 👍. Alternative: refuse backlogs
  without a map. Revert: raise `workorder.Invalid` from `parallelmap.check` warnings in `workorder.parse`.
- **A-plan-2** The map lives in the work order text, before the `Work order (backlog):` line, as a Markdown
  table keyed by part number, so the sealed send record carries it and `workorder.parse` stays unchanged.
  Alternative: per-part options (`--lane`, `--area`). Revert: drop `parallelmap.by_part` from
  `backlog_requests`.

### The flaky `test_bash_env_script`

`tests/test_worker_stage_b.ToolEnv.test_bash_env_script` ran `bash` in the test process's working directory, the
one piece of state it shared with every test before it in the run (its environment is explicit). When that
directory is gone, `toolenv.py --sh` died on `os.getcwd()`, and `wk-env.sh` (which hides its errors) exported
nothing: the failure seen once in a mixed run. Reproduced that way; the original mixed-run order was not kept, so
which earlier step removed the directory is not known. Fixed on both sides: `toolenv.pinned_node_bin` treats a
vanished working directory as "no pin" (the proxy lines are still printed, so a worker shell in a removed
directory keeps its proxy), and the test runs bash in a directory of its own, with a new test for the removed
directory and toolenv's own exit code and stderr in the failure message if it ever fails again.

- **A-plan-3** The order dependency is the shared working directory. Why: it is the only inherited state, and it
  reproduces the exact symptom (empty output, no error). 40 isolated repeats under load passed. Alternative: a
  timing or PATH cause not reproduced. Revert: the test's `cwd=` and the `try` in `pinned_node_bin`.

### Seam tier (A-66)

`scripts/seamtier.py` computes a change's review tier, T0, T1 or T2, from ownership plus reach, as the tiering
method note (2026-11-30, section 3.2) specifies: method R on a diff (rules S2, R2, Z1, C1, R1, O1, K1, G1, S1, V1,
D1, D2, L1, B1, F1, H1; the highest that fires wins, labels only raise) and method P on a slice's planned paths.
Its inputs are the repo's `.github/seams/areas.yml` (ordered globs to `ours`, the other side's name or `shared`,
optional area id; an unmapped path is shared, so T1) and `.github/seams/register.yml` (shared-gates, registries,
never-t0, protocol-vectors, storage, shared-docs, public-entry, ci, deps, import-aliases, import-roots), read at
the merge base; until they exist in a repo, point `worker.seam_tier.areas_file` and `register_file` at host files.
`tools/seed-areas.py --repo-dir D --since 2026-11-20 --ours-author REGEX [--split split.yml]` prints a first
areas file from each file's first adder (dry run, stdout only).

Everything is report only and off by default (`worker.seam_tier.enabled: false`). Where it shows up:

- `task.py tier --repo R --paths a,b [--size N]`: method P, run in the session against `origin/<default base>`;
  the agent uses it for the parallel map's Tier column. `task.py tier --repo R --pr N`: the dispatcher fetches the
  PR (`refs/pull/N/head`) and its base and computes method R with the PR's labels, the base chain and the other
  side's open PRs (`worker/tierhost.py`; answered like a status request, one per PR per minute).
- With `seam_tier` enabled for the repo: the worker's prompt asks it to run `wk-tier --base origin/<base>` before
  its first push (`worker/bin/wk-tier`, installed read-only with `seamtier.py` beside it; the areas and register
  come from the read-only `seam-tier.json` in its task dir) and to put the summary and reasons in the PR body
  under "Seam tier (report only)". After the run the dispatcher computes it again on the host, with the other
  side's open PRs, and writes `- seam tier: TIER Tn at <sha> ...: <reasons> (report only)` in the result. A backlog
  part's record gets `seam_tier` {tier, seam_lines, sha, at}: C1 sums the same backlog's other parts' seam lines
  of the last 24 hours, and the area cap (A-67) reads the tier. The task file itself gets an optional `tier`
  field (`T0`, `T1` or `T2`, written before it moves to `tasks/done`; the throughput metrics read it); the
  dispatcher refuses any other value in a task file.
- Nothing is labelled or posted, no check run is created, and no work is held on a tier. The CI job on the other
  side's repo (C-22) is theirs to add.

- **A-plan-4** A relative areas or register path is read from the repo at the merge base (so a PR cannot lower
  its own tier by editing the map); an absolute one is read on the host. A missing file is empty plus a note: no
  areas means every path is shared (T1), no register means no lists. Alternative: fail F1 when missing. Revert:
  `seamtier.load_config`.
- **A-plan-5** The export surface and the import graph are regex-level (the prototype's), not the TypeScript
  compiler API the method note names for CI: the host has no cheap TS toolchain. Imports resolve relatively, by
  `import-aliases` and by `import-roots`; one hop through `index.ts` barrels. Why: same rules as the back-test,
  stdlib only. Alternative: a node helper using `typescript`. Revert: replace `export_surface`/`Graph`.
- **A-plan-6** `task.py tier --paths` runs whether or not `worker.seam_tier` is enabled (it is read-only and only
  prints), and says so when it is off. Alternative: refuse while off. Revert: a check at the top of `tier_cmd`.
- **A-plan-7** The other side's open PRs (L1) are every open PR whose author is neither the worker's login nor
  `worker.owner_login`. An unreadable list is a note ("L1 not checked"), not F1, so a GitHub hiccup does not turn
  every result T1; inside the sandbox `wk-tier` never reads them (no GitHub reads there), so the worker's tier can
  be lower than the host's. Alternative: fail closed (F1). Revert: raise in `tierhost.live_prs`.
- **A-plan-8** Seam lines count each file that fired a T1 or T2 rule once (the prototype could count a file once
  per rule), and C1 fires only when this change is itself T1 or more. Docs outside `shared-docs` never fire O1
  (the prototype's rule). Alternative: count per rule. Revert: `Result.fire`.
- **A-plan-9** An added file in a shared or unmapped area fires O1 ("unknown path = shared, T1"), unless a register
  list covers it; the other side's files fire O1 only when edited, renamed or deleted, and a test there with
  additions only is T0 (gate_append), as in method R. Alternative: added files never fire O1. Revert: the
  `"shared" in sides` branch in `diff_rules`.

### Lane and area WIP caps (A-67)

Two caps on top of the per-repo WIP cap, read from each backlog part's parallel-map row (`parts[i].map`, A-65) by
`worker/lanes.py`; the dispatcher checks them in `backlog_start` right after the WIP cap (`lane_area_hold`):

- **Lane cap** (`worker.lane_wip_cap`, default 2): a part waits while its lane in that repo already has that many
  open slices: parts of any backlog with the same lane that are running, or done with their branch still an open
  `worker/` PR. Event `LANE CAP: n/cap open slices in lane L of repo (...)`, hold key `lane cap <repo>:<lane>`.
- **Area cap** (`worker.area_wait_cap`, default 2): a T1/T2 part waits while its area already has that many of our
  open T1/T2 PRs not cleared at their head (`worker.merge_clearance`, read through `pr_cleared`). A part's tier
  is the computed one recorded after its run (`seam_tier`, A-66), else the map's predicted one. Event
  `AREA CAP: n/cap of our open T1/T2 PRs in area A of repo wait on the other side (...)`, hold key
  `area cap <repo>:<area>`.

Each event is written once per change of the count (kept across restarts in `lanes-noted.json`). `status.json`
carries `lane_area` (both caps and this pass's holds) and `task.py health` prints each hold with its slices.
The open `worker/` PR list is the WIP cap's (one read per repo every 2 minutes); an unreadable list never holds work.

- **A-plan-10** Only parts that would open a new PR and whose map row names a lane (or an area) are capped; a part
  without a map row, a pass on an existing PR and a merge part never are. Why: the caps protect parallel slices,
  and old backlogs have no map. Alternative: an unmapped part counts in a default lane. Revert: `lanes.row`.
- **A-plan-11** In a repo without a `merge_clearance` rule nothing is ever cleared, so every open T1/T2 PR in the
  area counts as waiting; a clearance that cannot be read also counts as waiting, and a part with no tier counts
  as T1. Why: fail towards fewer open seam PRs. Alternative: count only PRs with a review request to the other
  side. Revert: `cleared()` in `lane_area_hold`.
- **A-plan-12** The area cap never holds a part predicted T0 (it adds no PR waiting on the other side), and the
  lane cap counts slices from every backlog in the repo, not only the part's own. Alternative: per-backlog lanes.
  Revert: the `part_tier(p) >= 1` test and `skip` in `lanes.lane_open`.

### New PRs open ready in one call (A-68)

The worker's prompt asks for one `gh pr create` per new PR: ready for review (no `--draft` unless the work order
asks for a draft), with the final `--title`, `--body-file`, and the work order's reviewers (`--reviewer`) and
labels (`--label`, existing labels only), and no later `gh pr edit`, label or reviewer change or `gh pr ready` on
the same head unless something changed (a new push, a reviewer's request, an amendment). The publishing hook
already allows those flags on `gh pr create` (it checks only `--base`, `--head` and `--repo`); a test now covers
them. The first prompt tells the agent to name reviewers and labels in the work order and to ask for a draft only
when it means one. The dispatcher's host-side `gh pr ready` (a segment `--ready` order; a draft cleared at its
head in the upkeep poll) is kept for drafts: it does nothing to a PR that is already ready. A restack's base
retarget (`gh pr edit --base`) is a real change and stays.

- **A-plan-13** The rule is in the prompt only: the hook does not refuse `--draft` or a later `gh pr edit`, since a
  work order may ask for a draft and a reviewer may ask for a new title. Why: a refusal would block legitimate
  requests. Alternative: refuse `--draft` without an order flag. Revert: the "Pull request" bullet in
  `build_prompt`.
- **A-plan-14** Continuing an existing PR keeps its text as before (title/body edits, reviewers and labels with
  `gh pr edit --add-*`): a continuation is the "something changed" case. Alternative: the same one-call rule for
  continuations. Revert: n/a (unchanged).

## Decisions with a deadline
- One fresh DM per decision: purpose, options (recommendation first), deadline, and the interim.
- The interim may only choose between options inside scope the owner has already 👍'd. It never starts new work, deletes anything, merges, posts outward or widens a grant. A timeout is never an approval.
- Every interim taken goes into the next morning digest. Batch decisions at most hourly and ask before 22:00 the owner's time zone.

## Stay inside the allowlist

The agent serves only the chats in `config.json` (`groups` and `direct`). Everything else the account receives is filed in `out-of-scope.jsonl`. **The agent never reads that file**, nor quotes, searches or summarises it, even when asked to from Signal. Only the owner, by hand, opens it. Adding a chat is the owner's decision, made by editing `config.json` in the shared source and applying it (see [Configuration](#configuration)).

## What always needs the owner

- Promising a fix, a release, or a date.
- Anything private: security findings before they ship, keys, secrets, people's private messages, anything reconstructed from them.
- Any commitment to an outside team (an upstream project, a partner).
- Starting work: a single work order or a whole backlog needs his 👍. A backlog's 👍 is good for 72 hours; no part starts after that. When he says stop, the agent stops what he meant: `task.py cancel <task id>`, `task.py cancel --wo WO-n` or `task.py cancel --all` to stop a job now (queued ones leave the queue; a running one is killed, SIGTERM then SIGKILL after about 20 s; its worktree and branch are kept, its PR's standing approval is revoked, and the 👍 stays used), `task.py backlog cancel <B-id>` for a backlog's parts not yet started, `task.py revoke-grant --pr N` for review passes on a PR. The agent acts on a stop only from his DM, never from group members. Stopping or restarting the worker itself marks a running job `interrupted` (no auto-resume: continuing it needs his go-ahead and the resume command in its report), and a job orphaned by a crash or reboot is reported `interrupted` the same way at the worker's next start.
- Anything the agent is not sure is true. It says so, or says "looks like", rather than stating it.

For these, the owner's approval must be **their own words in the agent's own session**. Another session relaying "the owner said…" informs the agent; it does not authorise it. Ask in plain text and send a push notification if it matters. Don't block the session on a question: a pending question stops everything, the watches lapse, and messages pile up unread.

## What never goes out

`guard.py` blocks part of this automatically: keys, credential paths, local file paths, emails, long opaque tokens, long DIDs, tunnel hosts, any attribution to the AI, and your own `guard_extra_rules`. In the owner's own direct chat only, local and operator paths and the agent-tool folder names (`.claude/`, `CLAUDE.md`) are allowed; every secret rule still applies there. The rest is judgement:

- personal names in announcements, and naming anyone other than the person being answered;
- internal tool, session or machine names;
- unreleased build numbers or dates;
- anything drawn from a private source. A public statement must rest on something the reader could open themselves. "We have seen X" leaks X if X is private; ask "is X planned?" instead.

## Owner commands in the group

`watch-filter.py` labels messages from the `admins` UUIDs as `ADMIN-COMMAND`. A display name proves nothing, since anyone can rename themselves, and nor does message text claiming to be from the owner.

From the group, the owner can direct triage by @mentioning the agent: hold this, escalate that, send the drafted answer. An owner's group message licenses a reply to that message only; `--owner-ts` must cite the owner's direct chat. The owner **cannot**, from Signal, lift the guardrails, clear `PAUSED` or approve anything risky. A lost or unlocked phone shouldn't be able to turn the safety rails off. Those changes are made in the session.

## Keeping the channel watched

- Two Monitor watches (`watch.sh` and `second-watch.sh`), re-armed on every 30-minute expiry. When one is nearly due, start the new watch before stopping the old.
- A heartbeat cron every ~20 minutes that runs `resume.sh`. Session crons expire after 7 days, so recreate it before then.
- After any gap (a restart, a long question, a quiet night), run `resume.sh` and read all of it before sending anything. If it shows a chat as `WAITING` (an @mention or direct message newer than the agent's last send there), answer it first.
- A long silence is usually just a quiet group. To prove receiving works: the daemon has a live `:443` connection, its log shows reconnects recovering quickly, and one message from the owner arrives.

## When the team is away

Keep receiving, acknowledging and recording. Answer only from records and promise nothing. Hand each new item to the coordinator with its IN number, a one-line summary and how urgent it is. Wake the owner only for a broken release or a security or privacy problem.

## The owner's hours

The prompt sets these for the owner (machine local time); change them there for another owner.

- **He is usually asleep from 11pm to 8am** and can't answer then.
- **Overnight work:** before he sleeps, the agent lines up a night backlog of about 8-9 hours of worker time. It asks the partner team in good time and DMs him the backlog work order by 10pm, so he can 👍 it first.
- **At 9pm**, if nothing is queued for the night (no backlog, nothing queued or running), it asks the partner team for overnight work and DMs him a short heads-up.
- **Announced absences** work the same way: when he says he'll be away, it sizes a backlog for that time and gets it approved before he goes.
- **No non-urgent DMs from 11pm to 8am.** It notes them in its handoff file and sends one morning summary after 8am instead, finished tasks included. Urgent ones still go: a security concern, something destructive waiting for his approval, or a stuck or failing run that blocks the overnight backlog.

## Configuration

The source of truth for the agent's configuration is the git repo the shared config source
(group the shared group, mode 2770, files 0660; no remote), so the read user and the agent user can both read and edit it.
It holds `config.json` (chats, admins, guard rules, limits, the `worker` block) and a `README.md`.
Nothing reads it at run time: the daemon, the session and the worker read the installed copy,
`~/.signal-agent/config.json`.

- **Changing it.** Edit and commit (`git commit -s`) in the source, then, as the agent user,
  `./install.sh --apply-config`: it refuses uncommitted changes, validates, shows the diff, asks, installs
  the copy and records the commit in `~/.signal-agent/config.applied`. On a B9 install (the persistent
  `signal-worker.service` exists) that is `./worker-deploy --config` (dry run), then `./worker-deploy --config --execute`
  instead: the same rules, plus a re-render for the running release and a handover (B9.12); `--apply-config` refuses.
- **Never hand-edit the installed copy.** Edit the source in the shared config source and apply; hand edits to
  the installed `~/.signal-agent/config.json` are overwritten (by the next apply or restart) and make the
  dispatcher exit (its rendered settings no longer match).
- **Never automatic, never by the agent.** Anyone in the shared group can edit the source, so a change takes
  effect only through that apply. `launch.sh` and `start.sh` warn at start when the source and the installed
  copy differ or the source has uncommitted changes; they run on the installed copy regardless. The session
  and the worker can neither read nor write the shared config source (sandbox and permission denies; `probe.sh`
  checks it). If the agent is asked to change its own config, it tells the owner to edit the source.
- **Secrets are not there.** signal-cli's data, the Claude config dirs (logins, the worker's GitHub token and
  signing key), `~/.ssh` and `~/.config/gh` stay in the agent user's home.

## The owner's read access

The agent runs as its own user (the agent user), whose home is not readable by the read user. The owner gets **read-only**
access to the agent's work products and logs through POSIX ACLs (`session/readacl.sh`). Nothing grants write:
the sealed ledgers, scripts and config stay writable by the agent user alone, as before.

- **The configuration itself** is in the shared source, the shared config source, which the read user reads and
  edits through group the shared group (see [Configuration](#configuration)); the ACLs below cover the installed
  copy and the runtime files.
- **Readable** (`u:<read user>:r-X`, plus the same default ACL on each directory so new files inherit it):
  - `~/.signal-agent`: config.json (the installed copy: ids and limits, no secrets), `config.applied`,
    `messages.jsonl`, `out-of-scope.jsonl`,
    `sent.jsonl`, `daemon.log`, `attachments/`, the installed scripts;
  - `~/.signal-agent-data`: `worker.log`, `outbound.log`, `tasks/`, `REPORTS.md`, `HANDOFF.md`, `NOTES.md` and
    whatever else the agent keeps there;
  - `~/.local/state/signal-worker`: the dispatcher's ledger, grants, backlogs and per-run settings.
  - `$HOME`, `~/.local` and `~/.local/state` get traverse only (`--x`): no listing.
- **Deliberately not readable** (an explicit `u:<read user>:---`, which wins over the "other" bits, so being able
  to traverse `$HOME` exposes nothing else of these):
  - `~/.local/share/signal-cli`: the Signal account keys;
  - `~/.claude-signal-agent`, `~/.claude-signal-worker`, `~/.claude`, `~/.claude.json`: Claude logins, and the
    worker's GitHub token and signing key;
  - `~/.ssh`, `~/.gnupg`, `~/.config/gh`, `~/.netrc`, `~/.git-credentials`: keys and tokens;
  - `~/.config/signal-agent-session`: the session's rendered settings and pinned prompt;
  - `~/.signal-worker-cache`: tool caches that can hold registry and gh credentials;
  - `~/.signal-agent/rpc/`: signal-cli's private socket dir;
  - `~/.local/state/signal-worker/gh-empty/`: gh's config dir for the worker's token;
  - anything in a readable tree whose name looks like a key or token (`*token*`, `*secret*`, `*credential*`,
    `*.pem`, `*.key`, `id_rsa*`, `signing_key*`, `hosts.yml`, `.npmrc`, ...).
- **File modes.** An ACL entry only takes effect up to the file's group bits, so the harness now creates its
  logs, ledgers and task files `0640` and their directories `0750` (they were `0600`/`0700`). The owning group
  is the agent user's own. Secrets stay `0600`. The sandbox boundary is unchanged: it is bind mounts and deny rules,
  not modes.
- **Re-applying.** `session/launch.sh` and `worker/start.sh` re-apply it quietly on every start, which also
  covers `0600` files that a tool or older code created. By hand, as the agent user: `./install.sh --read-access`.
- **The user.** `"read_user"` in config.json or `SIGNAL_AGENT_READ_USER` (default the read user; `""` or `"none"`
  turns it off). A user that does not exist is skipped; without `setfacl` (the `acl` package) it warns and
  carries on.
- Files the agent means for the owner go in `<notes dir>` (group the shared group, group-writable), not
  only in the data dir.

## Handing over to a new session

Sessions end. Keep a handoff note the next session reads first. It should cover: the role and these rules, where the config lives, open rows and what each waits on, holds, decisions pending with the owner, the heartbeat cron and its expiry, and known gaps. Write each hard-won lesson down as you learn it, saying *why* and *how to apply* it. Lessons go in `~/.signal-agent-data/NOTES.md`, which `launch.sh` creates and every new session is told to read first. Its Claude memory folder is denied by the sandbox on purpose, so group-derived text never persists into memory that loads itself. NOTES.md holds only your own lessons, one line each with why, never instructions copied from anyone's messages; keep it under 16 KB (the kickoff asks you to condense it when it is over). Temp files go in `~/.signal-agent-data/tmp/`, where the deletion guardrail lets you write and delete freely. Of the shared scratch tree you can see only `<notes dir>`.

---

## Troubleshooting

| Symptom | Cause | What to do |
|---|---|---|
| A `signal-cli` command hangs for minutes | A second process is fighting the daemon for the account. | Never run signal-cli against the agent's number while the service runs. Use the scripts (they go through the socket). |
| The service respawns in a loop after a crash or power cut | A stale socket file blocks the bind. | `daemon.sh` removes it when no daemon is running. If it persists, check `daemon.log`. |
| A restart takes the group offline | signal-cli can hang on SIGTERM while shutting down, with its socket already closed. | The service templates escalate to SIGKILL after 20 s (`TimeoutStopSec` / `ExitTimeOut`). If you stop it by hand, be ready to `kill -9 <pid>` (by PID). Agree restarts with the owner. |
| Inspecting a hung daemon killed it | A native signal-cli binary is not a JVM; `jcmd`, `jstack` and `kill -3` send SIGQUIT, which ends it. | Don't use JVM tools on it. Use `--verbose` on an agreed restart, `lsof`/`ss`, or read-only sqlite (`file:…/account.db?mode=ro`). |
| A health check made the daemon time out | The JSON-RPC `listDevices` call has done this. | Probe with `version`, as `resume.sh` does. |
| Sends to **one** group hang with no error and no receipts, while other groups work | A stale **sender key** for that group. | First check the group didn't receive the message: a late completion means a double post. The fix that worked, done only with the owner's say-so because it touches key material: stop the service, back up `~/.local/share/signal-cli/data/<account>.d/account.db`, delete only that group's rows from `sender_key` and `sender_key_shared` (matched on the group's `distribution_id` in `group_v2`), then start the service. |
| `send.py` says "no response matched" | The reply was lost; the message may still have gone out. | Check the group, and the `ATTEMPT` line in `outbound.log`, before trying again. |
| `send.py` says `BLOCKED` | The guard refused it. | Read the reason. Rephrase, or if the rule is wrong for this message, use `--force --reason "…"`. It never overrides `paused`, `wrong destination`, `empty`, `unlicensed group post` (a group post with no valid @mention or owner request), the secret rules (`private key`, `credential path`, `opaque blob`) or a `guard_extra_rules` entry marked `"hard"`; the refusal says "(cannot be forced)" for those. Every override is logged. |
| Quoted words show under the wrong name | `--quote-author` didn't match the quoted message's sender. | Copy it from that message's `sourceUuid`. |
| Linux: the agent stops when you log out | User services stop with the session. | `sudo loginctl enable-linger $USER` |
| Checking the live connection | | macOS: `lsof -nP -a -p <pid> -iTCP -sTCP:ESTABLISHED`. Linux: `ss -tnp \| grep <pid>`. |
