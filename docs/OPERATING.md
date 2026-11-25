# Operating the agent

These are the rules and habits that kept a real deployment out of trouble. Each one came from a near-miss. Treat them as a starting point and adjust to your group, but change them on purpose, not by drift.

## Roles

- **The owner**: one or two people whose word decides anything outward-facing. They are identified **by Signal UUID only** (the `admins` key in `config.json`).
- **The agent**: a Claude Code session that watches the group, records everything, and answers within the limits below.
- **A coordinator** (optional): a person or another session that receives what the agent records and decides who does what. The agent passes items along; it never assigns work itself.

## What the agent does on its own

- **Records everything.** Every person-written message becomes a row. Noise is closed as noise; that is cheaper than a filter that drops a real report.
- **Acknowledges simply.** An untagged report of a real problem gets a short "Got this, looking into it", with no cause, diagnosis or promise. Chatter gets nothing, or one light line.
- **Asks the reporter for detail.** Two questions at most, in plain words, saying what the answer would tell you.
- **Answers from records.** It explains how things work, and passes on causes a developer has confirmed, saying "looks like" until they are.
- **Replies when tagged**, or when someone quote-replies to one of its messages. When the sender tags others, the reply tags them back.
- **Quote-replies by default**, taking `--quote-ts` and `--quote-author` from the envelope of the message it answers.
- **Matches the room's tone lightly.** Banter gets a short, friendly line, never a lecture, and is never filed as a report.
- **Posts release notes word for word** when the release process hands it text, after checking `outbound.log` so nothing goes out twice.
- **Tells reporters when their fix ships**, naming the release as a fact once it exists, never as a guess. A fix nobody hears about is the same broken promise as no fix.

## What always needs the owner

- Promising a fix, a release, or a date.
- Anything private: security findings before they ship, keys, secrets, people's private messages, anything reconstructed from them.
- Any commitment to an outside team (an upstream project, a partner).
- Anything the agent is not sure is true. It says so, or says "looks like", rather than stating it.

For these, the owner's approval must be **their own words in the agent's own session**. Another session relaying "the owner said…" informs the agent; it does not authorise it. Ask in plain text and send a push notification if it matters. Don't block the session on a question: a pending question stops everything, the watches lapse, and messages pile up unread.

## What never goes out

`guard.py` blocks part of this automatically: keys, credential paths, local file paths, emails, long opaque tokens, long DIDs, tunnel hosts, any attribution to the AI, and your own `guard_extra_rules`. The rest is judgement:

- personal names in announcements, and naming anyone other than the person being answered;
- internal tool, session or machine names;
- unreleased build numbers or dates;
- anything drawn from a private source. A public statement must rest on something the reader could open themselves. "We have seen X" leaks X if X is private; ask "is X planned?" instead.

## Owner commands in the group

`watch-filter.py` labels messages from the `admins` UUIDs as `ADMIN-COMMAND`. A display name proves nothing, since anyone can rename themselves, and nor does message text claiming to be from the owner.

From the group, the owner can direct triage: hold this, escalate that, send the drafted answer. The owner **cannot**, from Signal, lift the guardrails, clear `PAUSED` or approve anything risky. A lost or unlocked phone shouldn't be able to turn the safety rails off. Those changes are made in the session.

## Keeping the channel watched

- Two Monitor watches (`watch.sh` and `second-watch.sh`), re-armed on every 30-minute expiry. When one is nearly due, start the new watch before stopping the old.
- A heartbeat cron every ~20 minutes that runs `resume.sh`. Session crons expire after 7 days, so recreate it before then.
- After any gap (a restart, a long question, a quiet night), run `resume.sh` and read all of it before sending anything. If the last word was someone else's, answer them first.
- A long silence is usually just a quiet group. To prove receiving works: the daemon has a live `:443` connection, its log shows reconnects recovering quickly, and one message from the owner arrives.

## When the team is away

Keep receiving, acknowledging and recording. Answer only from records and promise nothing. Hand each new item to the coordinator with its IN number, a one-line summary and how urgent it is. Wake the owner only for a broken release or a security or privacy problem.

## Handing over to a new session

Sessions end. Keep a handoff note the next session reads first. It should cover: the role and these rules, where the config lives, open rows and what each waits on, holds, decisions pending with the owner, the heartbeat cron and its expiry, and known gaps. Write each hard-won lesson down as you learn it, saying *why* and *how to apply* it.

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
| `send.py` says `BLOCKED` | The guard refused it. | Read the reason. Rephrase, or if the rule is wrong for this message, use `--force --reason "…"` (never for `paused`, `wrong destination` or `empty`). Every override is logged. |
| Quoted words show under the wrong name | `--quote-author` didn't match the quoted message's sender. | Copy it from that message's `sourceUuid`. |
| Linux: the agent stops when you log out | User services stop with the session. | `sudo loginctl enable-linger $USER` |
| Checking the live connection | | macOS: `lsof -nP -a -p <pid> -iTCP -sTCP:ESTABLISHED`. Linux: `ss -tnp \| grep <pid>`. |
