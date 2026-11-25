# signal-group-agent

Run a Claude Code agent inside a Signal group. It reads every message, records each one as a tracked report, answers people within rules you set, and hands real decisions to a human owner.

It is a small set of scripts around [signal-cli](https://github.com/AsamK/signal-cli):

- a background daemon keeps the agent's number connected and writes every message to disk;
- a tracker turns each message into a row that stays open until someone has been answered;
- every outbound message passes a guard that blocks the wrong group, private material, duplicates, and any post while the agent is muted.

It runs on **macOS** (launchd) and **Linux** (systemd user service).

> **Use a dedicated phone number for the agent, never anyone's personal account.** signal-cli runs as a linked device, and a linked device receives *every* conversation on its account. On a personal account, private chats would land on a disk an AI reads. A dedicated number rules that out by construction.

---

## How it fits together

```
 people in the Signal group
          │  (Signal servers)
          ▼
 the agent's number ── primary device: a phone with Signal on it
          │
          └─ linked device: signal-cli daemon (launchd / systemd)
                 ├─ every inbound envelope ─► ~/.signal-agent/messages.jsonl   (permanent record)
                 └─ JSON-RPC socket ◄─ send.py, list-groups.py, join-check.py

 Claude Code session (the agent)
   ├─ Monitor: watch.sh            one line per new message, ingested into the tracker
   ├─ Monitor: second-watch.sh     an independent wake-up, plus join-request alerts
   ├─ cron heartbeat (~20 min)     resume.sh: health, unanswered people, untriaged rows
   ├─ reports.py                   the tracker: one IN-NN row per message, append-only
   └─ send.py ─► guard.py          every outbound message checked and audited
```

Three ideas carry the design:

1. **Capture never depends on the AI session.** The daemon records every message whether or not a session is watching. A crashed or stalled session loses nothing; it reads the backlog when it returns.
2. **The promise lives on disk.** Each message becomes a row (`IN-01`, `IN-02`, …) that survives session restarts and handovers, and stays open until the person has been answered.
3. **One gate for everything outbound**, with an audit log of every attempt and refusal, and a kill switch.

---

## Requirements

|  | macOS | Linux |
|---|---|---|
| Service manager | launchd (built in) | systemd user services |
| signal-cli | `brew install signal-cli` | a release from [GitHub](https://github.com/AsamK/signal-cli/releases) (see below) |
| Python | 3.11 or newer | 3.11 or newer (Debian 12, Ubuntu 24.04 and later ship it) |
| QR code in the terminal (optional) | `brew install qrencode` | `sudo apt install qrencode` (or your distro's package) |
| Claude Code | to run the agent session | to run the agent session |

You also need a phone number for the agent and a phone to put Signal on (§1).

### Installing signal-cli on Linux

Download a release from <https://github.com/AsamK/signal-cli/releases>. Each release offers:

- **a native Linux build** (`…-Linux-native.tar.gz`), which needs no Java; or
- **the Java build** (`signal-cli-<version>.tar.gz`), which needs a recent Java runtime (Java 21 at the time of writing; the release notes say which).

Then, for example:

```sh
VERSION=0.14.8   # the release you downloaded
sudo tar xf signal-cli-${VERSION}*.tar.gz -C /opt
sudo ln -sf /opt/signal-cli-${VERSION}/bin/signal-cli /usr/local/bin/signal-cli   # Java build
# native build: the archive holds a single signal-cli binary; put it in /usr/local/bin
signal-cli --version
```

On ARM machines, check the signal-cli release notes and wiki for the native library (libsignal-client) the Java build needs.

---

## Setup

### 1. Put the agent's number on a phone

Install Signal on a phone with the dedicated number and register it as usual. This phone is the **primary device**; keep it charged and online now and then.

In that Signal app, turn on **Settings → Account → Registration Lock** and keep the PIN safe. Then set the profile name and photo people will see. A plain, honest name works best: people should be able to tell they are talking to the team's assistant.

### 2. Link signal-cli to that number

```sh
git clone https://github.com/albertoleon7794/signal-group-agent.git
cd signal-group-agent
./link-device.sh "signal-group-agent"
```

The script shows a QR code (or a `sgnl://` link if `qrencode` isn't installed). On the agent's phone, go to **Settings → Linked devices → Link new device** and scan it. When it finishes, it prints the agent's **number** and **UUID**; you need both for the config.

### 3. Create the group

From the **owner's own phone**:

1. Create the group and add the agent's number. Make the agent an **admin** if it should see join requests.
2. Group settings:
   - **Approve new members: ON**, so a forwarded invite link isn't an open door.
   - **Add members** and **Edit group info**: *Only admins*.
   - Leave messaging open to everyone; this is a two-way group.
3. Optionally, pin an intake template so reports arrive with what you need:

```
Build / version:
Phone + OS:
What you tried:   (one sentence, your words)
What you expected:
What happened:
When:             (time + timezone)
Screenshot:       (please)
```

### 4. Install the scripts and fill in the config

```sh
./install.sh                 # copies scripts to ~/.signal-agent and creates config.json
```

Edit `~/.signal-agent/config.json`:

| Key | What goes there |
|---|---|
| `account` | The agent's number, international format (from step 2). |
| `agent_uuid` | The agent's UUID (from step 2). The tracker uses it so the agent's own posts never become rows. |
| `groups` | `{"name": "groupId"}` for each group the agent may post in; these are the **only** places it can post. The first name is the default for `send.py`. Get the IDs in step 6. |
| `admins` | `{"<owner UUID>": "owner"}`. Messages from these UUIDs are labelled `ADMIN-COMMAND`. Get the UUID in step 6. |
| `join_watch_group` | The name (from `groups`) of a group whose join requests should raise an alert, or `""`. |
| `signal_cli` | Absolute path to signal-cli. `install.sh` fills it in if it's on your `PATH`. |
| `service_name` | The service name: `local.<name>` on macOS, `<name>.service` on Linux. Change it only to run a second agent. |
| `stale_hours` | How long a row may wait before it counts as overdue (default 24). |
| `guard_extra_rules` | Your own `[name, regex, reason]` rules for text that must never be posted: internal hostnames, code names, and so on. |

### 5. Start the service

```sh
./install.sh --check         # lists anything still missing in config.json
./install.sh --service       # macOS: launchd job; Linux: systemd --user unit. Starts it.
```

On Linux, also run once:

```sh
sudo loginctl enable-linger "$USER"     # keep the agent running when you are logged out
```

`--service` ends by running `~/.signal-agent/resume.sh`. Look for `socket: 0.14.x - serving`.

From now on the daemon **owns the account**. Don't run `signal-cli` commands against the agent's number while the service runs; a second process hangs, and can corrupt the account store. Use the scripts, which go through the daemon's socket.

### 6. Find the group and owner IDs, then test both directions

`groups` and `admins` need values before `--check` will pass. The simplest order:

1. Put placeholder-free but temporary values in for now: for example, the agent's own UUID as the admin, and any valid group ID. Then run `--service`.
2. List the groups:

   ```sh
   python3 ~/.signal-agent/list-groups.py
   ```

3. Have the owner post "hello" in the group, then read their UUID:

   ```sh
   tail -n 5 ~/.signal-agent/messages.jsonl | grep -o '"sourceUuid":"[^"]*"' | tail -1
   ```

4. Put the real values in `config.json`. Scripts read it on every run, so no restart is needed.

Then test:

```sh
cd ~/.signal-agent
python3 reports.py ingest                      # the owner's "hello" appears as IN-01
python3 send.py "Hello, I'm the team's assistant. I'll make sure reports here reach the right people."
```

---

## Running the agent in Claude Code

Open a Claude Code session for the agent. Its first prompt should name its role, the group(s), the owner, and the rules in [docs/OPERATING.md](docs/OPERATING.md). Then set up:

**Two watches.** Use the Monitor tool, with `timeout_ms: 1800000` for both:

- `bash ~/.signal-agent/watch.sh`: one line per new message, ingested into the tracker with its full text. Direct (1:1) message text is redacted from the session.
- `bash ~/.signal-agent/second-watch.sh`: an independent wake-up line on every message, and join-request alerts.

A Monitor lasts at most 30 minutes. **Re-arm each one when it expires**; when one is nearly due, start the new watch before stopping the old. There are two because a single re-arm can fail unnoticed.

**A heartbeat.** Create a recurring session cron, for example `7,27,47 * * * *`, with this prompt:

> Signal agent heartbeat (backup watcher). Run `bash ~/.signal-agent/resume.sh` and act on anything untriaged per the agent's rules; confirm both Monitor watches are armed and re-arm any that expired.

Session crons expire after 7 days. Recreate it before then, and note the expiry date where the next session will see it.

**`resume.sh` first, after any gap.** It shows:

- whether the agent is muted;
- whether the daemon is loaded **and answering**;
- whether it has been restarting;
- whether **someone else had the last word** (someone is waiting);
- new messages with their full text;
- untriaged rows and overdue promises.

### The tracker

| When | Command (in `~/.signal-agent`) |
|---|---|
| New message | `python3 reports.py ingest` (the watch does this) |
| Someone owns it | `reports.py claim IN-07 --owner <who>` |
| Add detail | `reports.py annotate IN-07 --note "..."` |
| A follow-up on the same thing | `reports.py merge IN-09 --into IN-07` |
| You answered | `reports.py answer IN-07 --text "what we told them"` |
| Fix merged, not yet released | `reports.py queued IN-07 --release "1.4 (88)"` |
| Fix released | `reports.py fixed IN-07 --release "1.4 (88)"` |
| Reporter told which release | `reports.py told IN-07`, then `notify IN-07` when they confirm |
| Chatter, not a report | `reports.py close IN-08 --note "chatter"` |
| What's open / overdue / unread | `reports.py list`, `stale`, `pending` |

`REPORTS.md` is regenerated from the append-only `reports.jsonl` on every change; don't edit either by hand. A row closes only once the reporter has been told.

### Sending

```sh
python3 send.py "text" [--group NAME]
python3 send.py "text" --quote-ts <timestamp> --quote-author <uuid>    # reply to a message
python3 send.py "$(printf '\xef\xbf\xbc') thanks!" --mention <uuid> --mention-at 0 --mention-len 1
python3 send.py "see attached" --attachment /path/to/file
```

Take `--quote-ts` and `--quote-author` from the envelope of the message you answer (`timestamp`, `sourceUuid`), never from memory. A wrong author puts the quoted words under someone else's name.

### Kill switch

```sh
touch ~/.signal-agent/PAUSED    # mutes every send at once; --force cannot override it
rm ~/.signal-agent/PAUSED       # resume
```

Messages are still recorded while muted.

---

## Operating rules and troubleshooting

[docs/OPERATING.md](docs/OPERATING.md) covers the rules: what the agent does on its own, what always needs the owner, what never goes out, and how owner commands work. It also covers the traps we hit running this, with fixes.

## Files

| In the repo | Purpose |
|---|---|
| `install.sh` | Install the scripts, check the config, install or remove the service (macOS and Linux). |
| `link-device.sh` | Link signal-cli to the agent's number with a QR code; prints the number and UUID. |
| `config.example.json` | The config template (copied to `~/.signal-agent/config.json`). |
| `service/` | launchd and systemd templates that `install.sh` fills in. |
| `scripts/agentcfg.py` | Loads the config for every script. |
| `scripts/daemon.sh` | Runs the signal-cli daemon and records every message. |
| `scripts/watch.sh`, `watch-filter.py` | The first watch. |
| `scripts/second-watch.sh`, `join-check.py` | The second watch and join-request alerts. |
| `scripts/send.py`, `guard.py` | The only way out: checks, mute switch, dedupe, audit log. |
| `scripts/reports.py` | The tracker. |
| `scripts/resume.sh` | The health and catch-up check. |
| `scripts/list-groups.py` | Group IDs, through the daemon. |
| `scripts/attachments.py` | Copies received attachments into `~/.signal-agent/inbox/` with readable names. |

Everything an agent records stays in `~/.signal-agent` (mode 700): `messages.jsonl`, `outbound.log`, `reports.jsonl`, `REPORTS.md` and `daemon.log`. signal-cli keeps its own account data and attachments in `~/.local/share/signal-cli`. Back both up, and keep both private.

To run a **second agent** on the same machine, install with `SIGNAL_AGENT_HOME=~/.signal-agent-two ./install.sh`, give it a different `service_name`, and export the same `SIGNAL_AGENT_HOME` in the session that runs it.

## Removing it

```sh
./install.sh --uninstall-service      # stops and removes the service; keeps your data
```

To remove the device, unlink it from the agent's phone: **Settings → Linked devices**.

## Licence

Apache License 2.0. See [LICENSE](LICENSE).
