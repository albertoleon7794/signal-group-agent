# The agent configuration (shared source)

This directory is the source of truth for the agent's non-secret configuration (the Signal group
agent and its development worker, run by the agent user). It lives in the shared tree so that
the read user and the agent user can both read and edit it, through the shared group.

- Mode `2770`, group the shared group, setgid; files `0660`. Not readable by "other": `config.json`
  holds phone numbers, Signal UUIDs and group ids.
- A git repo with no remote: every change is a signed-off commit (`git commit -s`), so the
  history shows who changed what. Created by the first `./install.sh` after this layout was
  introduced, as "Import current config".
- the read user: git refuses a repo another user owns ("dubious ownership") until you run, once,
  `git config --global --add safe.directory <shared config source>`.

## Files

| File | What it is |
| --- | --- |
| `config.json` | Everything the agent is configured with: its account and UUID, the groups and direct chats it may use, the admins, `guard_extra_rules`, limits, `read_user`, and the `worker` block (repos, push rights, allowed domains, reserve). The harness README, "Configure", documents every key. |
| `README.md` | This file. |

## Where the runtime copy goes

Nothing reads this directory at run time. The daemon, the agent's session and the worker read the
installed copy, `~dev/.signal-agent/config.json` (read-only to the session's sandbox; the session
and the worker are denied this directory altogether). `~dev/.signal-agent/config.applied` records
which commit of this repo is installed, when, by whom, and the installed file's sha256.

## Applying a change

1. Edit `config.json` here and commit it: `git commit -s -am "Add the ops group"`.
2. As the agent user, from the harness checkout: `./install.sh --apply-config`. It refuses uncommitted
   changes, validates the file (the same checks as `./install.sh --check`; invalid JSON is
   refused), shows a unified diff of installed vs source, asks for confirmation (`--yes` skips the
   question, for scripts), installs it and records the commit in `config.applied`.
3. The daemon's filters re-read `config.json` when it changes. The session (`signal-agent-start`)
   and the worker (`worker/start.sh`) read it at their next start; the worker's dispatcher refuses
   to run on settings rendered from an older `config.json`, so run `worker/start.sh` again. A change
   to the owner, the direct chats or the group also changes the first prompt:
   `signal-agent-start --approve-prompt`.

Nothing is ever applied automatically. Anyone in the shared group (the read user,
included) can edit this directory, and guard rules and the groups the agent may post in must not
change without a deliberate apply by the agent user. `session/launch.sh` and `worker/start.sh` warn at
start when this source differs from the installed copy or has uncommitted changes.

## Deliberately NOT here: secrets

These stay in the agent user's home (mode 750), never in the shared tree:

- signal-cli's data (`~/.local/share/signal-cli`): the account's identity keys;
- The agent's and the worker's Claude config dirs (`~/.claude-signal-agent`,
  `~/.claude-signal-worker`): logins, the worker's GitHub token (`gh-token`) and commit signing
  key (`signing_key`);
- `~/.ssh` and the gh config (`~/.config/gh`);
- generated and runtime state: the rendered sandbox settings (`~/.config/signal-agent-session`,
  `~/.config/signal-worker-session`), the first-prompt approval (`~/.local/state/...`), the
  agent's data dir and the worker's state.

the read user reads the runtime files there through read-only ACLs (`session/readacl.sh`); the
secrets are explicitly denied.
