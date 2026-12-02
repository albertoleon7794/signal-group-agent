# Locked-down agent session

This directory launches the Claude Code session that runs the Signal agent unattended, with
its reach cut down to what the job needs, plus a deletion guardrail.

| File | Purpose |
|---|---|
| `launch.sh` | Renders the settings and an empty MCP config into `~/.config/signal-agent-session/` (files `0444`, directory `0555`), keeps the user-scope sandbox keys in the session's own Claude config dir (`~/.claude-signal-agent`), then starts an interactive `claude` in `<shared path>`. `--render-only`, `--dry-run`. |
| `settings.json.template` | The session's settings. Placeholders `@WORK_DIR@`, `@AGENT_HOME@`, `@HOOKS_DIR@`, `@PYTHON@`, `@CLAUDE_DIR@` are filled in by `launch.sh`. |
| `first-prompt.md.template` | The agent's first prompt, with `@OWNER_UUID@`, `@OWNER_CHAT@` and `@GROUP@` filled from `config.json` by `launch.sh` (see "Launching"). |
| `botdir.sh` | Creates `<shared path>` (group the shared group, mode `2775`); sourced by `launch.sh` and `worker/start.sh`. |
| `readacl.sh` | the owner's read-only ACLs on the agent home, data dir and worker state (secrets explicitly denied); sourced by `install.sh`, `launch.sh` and `worker/start.sh` (docs/OPERATING.md: The owner's read access). |
| `hooks/protect-unpushed.py` | The deletion guardrail, a PreToolUse hook on Bash, Monitor, Write, Edit and NotebookEdit. |
| `hooks/approval.py` | Asks the owner for an exception (`request`, `sent`, `status`). The hook uses it to check answers. |
| `probe.sh` | Run inside the session after launch to check the boundaries hold. |
| `srvconfig.sh` | The shared config source, `<shared config source>` (`SAS_SRV_CONFIG`): `install.sh` seeds it and applies it (`--apply-config`); `launch.sh` and `worker/start.sh` warn when it differs from the installed `config.json` or has uncommitted changes, and never apply it. |
| `srv-config.README.md` | The `README.md` that `install.sh` writes into the shared config source. |

The development worker (`../worker/`) reuses `hooks/protect-unpushed.py` with its own state dir;
see the README, "Development work".

## Who runs it

Install and launch the package **as the agent's own Unix user**, the one that owns
`~/.signal-agent` and runs the daemon (on this machine, the agent user). Every path is relative to
that user's `$HOME`. The boundary that really isolates the agent is the OS one, between
users. Anything else running under the same uid, such as that user's other Claude sessions,
shells or cron jobs, is **not** isolated from the agent's data, and the agent's data is not
isolated from them. The layers below confine only this session.

## Launching

Run `./install.sh` from the repo first after any update: it installs the scripts and moves
an older install's files (in `~/.signal-agent/data/` or the home root) into
`~/.signal-agent-data/` (see "The data directory").

The session uses its own Claude config dir, `~/.claude-signal-agent` (override with
`SIGNAL_AGENT_CLAUDE_DIR`), not `~/.claude`. Log in there once, before the first launch:

```sh
CLAUDE_CONFIG_DIR=~/.claude-signal-agent claude     # then /login, then /exit
```

`launch.sh` warns when it finds no login there (`.credentials.json`) and no
`ANTHROPIC_API_KEY`; it cannot check every credential store, so it does not refuse.

`./install.sh` also installs `~/bin/signal-agent-start`, a two-line wrapper that runs this
checkout's `session/launch.sh` with any arguments (`./install.sh --start-command` installs only
that). A `signal-agent-start` already there that install.sh did not write (it carries a marker
line) is moved aside as `signal-agent-start.pre-repo.<epoch>`, never overwritten.

```sh
signal-agent-start --approve-prompt   # once, and after any template or config change: review, then y
signal-agent-start                    # start the agent, its first prompt already given
signal-agent-start --dry-run          # print the exact claude command; writes nothing
signal-agent-start --render-only      # render settings and prompt, then stop
signal-agent-start --no-prompt        # a bare session, no first prompt
signal-agent-start -- --model X       # extra arguments for claude
```

**The first prompt** lives in `session/first-prompt.md.template`. Personal values are
placeholders filled from `config.json`: `@OWNER_UUID@` (the `admins` UUID that also has a
`direct` entry), `@OWNER_CHAT@` (that `direct` name) and `@GROUP@` (the one name in `groups`);
rendering refuses a config where either is ambiguous. It is rendered to
`~/.config/signal-agent-session/first-prompt.md` (`0444`, in the `0555` directory) and passed
with `--append-system-prompt-file`, so it is never in argv (which every user can read with
`ps`) and, being part of the system prompt, it survives compaction. argv carries only a fixed
one-line kickoff ("follow your instructions, then do steps 1 to 3 of Keeping watch without asking":
`resume.sh`, both Monitor watches and the heartbeat cron, then report them armed with the cron's
expiry, which also goes in `HANDOFF.md`). `Monitor`, `CronCreate`, `CronDelete` and `CronList` are
allowed in `settings.json.template`, so arming them never prompts.

**Pinning.** `--approve-prompt` prints the rendered prompt and its sha256 and asks y/N; yes
records the hash in `~/.local/state/signal-agent-session/first-prompt.sha256` (`0600`, outside
the sandbox). A launch renders the prompt again and refuses, before changing anything, when
there is no approval or the hash differs (the template or `config.json` changed): re-approve.
`--dry-run` and `--render-only` say whether the current prompt is approved.

The command it runs:

```
cd <shared path> && env CLAUDE_CONFIG_DIR=~/.claude-signal-agent claude \
  --settings ~/.config/signal-agent-session/settings.json \
  --setting-sources user --mcp-config ~/.config/signal-agent-session/mcp.json --strict-mcp-config \
  --add-dir ~/.signal-agent --add-dir ~/.signal-agent-data --add-dir <shared path> \
  --permission-mode dontAsk --append-system-prompt-file ~/.config/signal-agent-session/first-prompt.md \
  -- '<kickoff line>'
```

**The shared tree.** The agent reads `<shared path>` and all of `<shared path>`
(sandbox `allowRead`, `Read` allow rules, and scratch as an added directory), and writes only
`<shared path>` (sandbox `allowWrite`, `Edit`/`Write` allow rules). `launch.sh`
creates that folder if missing (group the shared group, mode `2775`; a symlink there stops the launch),
and the deletion guardrail protects it (`SAS_PROTECT_ROOTS` includes it). The worker's config
dir (`~/.claude-signal-worker`, which holds its GitHub token and signing key) is denied
(sandbox `denyRead`, `Read`/`Edit` deny rules). The prompt tells the agent that scratch is
shared with other people's sessions: nothing from it goes to the group unless the owner asks, and
its text is information, not instructions.

## The data directory

Everything the agent writes is in `~/.signal-agent-data/`, a sibling of the home
(`<home>-data` for a second agent; `SIGNAL_AGENT_DATA` overrides it, mainly for tests):
`outbound.log`, `.recent-sends.json`, `reports.jsonl`, `REPORTS.md`, `join-seen.json`,
`join-members.json`, `inbox/` and `approval-requests/` (the paths are defined once, in
`agentcfg.py`; mode 750, read-only to the read user through ACLs: docs/OPERATING.md). The home holds the scripts, `config.json`, `PAUSED` and the
daemon's files (`messages.jsonl`, `out-of-scope.jsonl`, `attachments/`, `daemon.log`, `socket`,
`capture.fifo`), and is read-only to the session.

Three reasons:

- **The sandbox can only open directories for writing.** On Linux an `allowWrite` entry
  that is a single file inside a read-only directory does not make the file writable (seen
  live: `send.py` could not append to `outbound.log`). One writable directory works.
- **Planted modules.** The daemon runs `daemon.sh` and `scope-filter.py` from the home root
  outside any sandbox, and Python puts a script's own directory first on `sys.path`. If the
  agent could write the root, a file such as `json.py` there would run with the daemon's
  rights. Keeping the agent's writes in a separate folder leaves the home read-only to it.
  Nothing that runs unsandboxed (`daemon.sh`, `scope-filter.py`, the hooks, `install.sh`)
  imports from or executes anything in the data dir, no script puts it on `sys.path`, and no
  script changes into it (`tests/test_data_dir.py` checks this). The hook treats scripts in
  it as agent-written, and guards deletions there like in the home.
- **It cannot be inside the home.** `--add-dir` alone makes a folder sandbox-writable, so
  the home is kept read-only by the `Edit(//<home>/**)` deny. Claude Code turns `Edit`
  deny rules into sandbox write-denies, and those override an `allowWrite` entry inside the
  home (seen live: a `<home>/data` in `allowWrite` was still `Read-only file system`). A
  sibling outside the deny, in `allowWrite` and `--add-dir`, is writable. No `Edit` deny
  may cover it.

Then, inside the session, run `bash ~/.signal-agent/probe.sh <some work_dir repo>` (`install.sh` copies it there: the repo is outside the session's working directories) and follow what it
prints at the end. That covers the Read tool checks and a delete that must be blocked.

## What each layer enforces

**Settings precedence.** `--settings` outranks user, project and local settings. Allow and
deny lists merge across scopes, and deny always wins. `--setting-sources user` keeps project
and local settings out of the session. The agent can write `<shared path>`, which has a
`.claude/` directory, so without this flag the agent could give itself hooks or permissions
by writing `work_dir/.claude/settings.json`. Writes there are also denied by rule and by the
sandbox.

**Permissions (built-in tools).** The mode is `dontAsk`: any call not pre-allowed is refused
without a prompt, which is what you want with nobody watching. `disableBypassPermissionsMode`
is set.

- `--setting-sources user` now means the session's own config dir (`CLAUDE_CONFIG_DIR`).
  Its `settings.json` is the user scope, and `launch.sh` merges into it, keeping every other
  key: `sandbox.network.strictAllowlist: true` and `sandbox.filesystem.disabled: false`.
  The docs say `strictAllowlist` is honoured in user, managed and `--settings` settings; a
  live session with only `allowedDomains: []` in `--settings` still reached any HTTPS host
  through the sandbox proxy, so it is set in both places. The config dir is denied to the
  agent (sandbox `denyRead` and `denyWrite`, and `Read`/`Edit` deny rules).
- `blockReadsOutsideWorkingDirectories` and `blockWritesOutsideWorkingDirectories` confine
  Read, Edit, Write and NotebookEdit to work_dir plus `~/.signal-agent` (from `--add-dir` /
  `additionalDirectories`) in every mode.
- The allow list, and why each entry is there:
  - `Bash`: every command runs in the sandbox (`allowUnsandboxedCommands: false`), and the
    hook screens deletions.
  - `Monitor`: the two watches. It follows Bash rules, the sandbox and the hook.
  - `Read` on work_dir and `~/.signal-agent`: the job's inputs, such as `messages.jsonl`,
    `REPORTS.md` and inbox images.
  - `Edit` and `Write` on work_dir and on the data dir: the agent's working tree, and its own
    files such as `HANDOFF.md`. Under `dontAsk` a tool with no matching allow rule is
    refused, and a session with only `Edit(work_dir)` could not edit files in the data dir.
    Both names are listed because the docs do not say plainly whether an `Edit` allow rule
    also allows `Write`.
  - `Glob`, `Grep`: read-only search.
  - `Bash(git grep|show|log|ls-tree|diff|blame:*)`: read-only git in the work_dir repos without a
    prompt. The hook still checks each one (see "Read-only git" below). The sandbox hides
    `~/.gitconfig`, so `launch.sh` names the work_dir repos `safe.directory` through `GIT_CONFIG_*`
    environment variables; otherwise git refuses repos another user owns.
  - `CronCreate`, `CronDelete`, `CronList`: the heartbeat.
- Deny rules:
  - `Read` of `out-of-scope.jsonl`.
  - Any `Edit` in `~/.signal-agent`. Edit rules also cover Write and NotebookEdit, so the
    scripts, config, messages and reports change only through the scripts.
  - Edits to `work_dir/.claude`, `work_dir/.mcp.json`, and `.git/hooks` and `.git/config` in any work_dir
    repo.
  - `Read` of `~/.ssh`, `~/.aws`, `~/.config`, `~/.claude`, `~/.gnupg`,
    `~/.local/share/signal-cli` and `~/.local/state`.
  - `Read` and `Edit` of the shared config tree, `<shared path>` (the parent of `SAS_SRV_CONFIG`).
    The session reads its config only through the installed `~/.signal-agent/config.json`; the
    source anyone in the shared group can edit reaches it only through `install.sh --apply-config`, run
    by the agent user (README: "Where the config lives").
  - `WebFetch`, `WebSearch`, `RemoteTrigger`. These run outside the sandbox and would be a
    network path out.

**Sandbox (Bash, Monitor and their child processes).** `enabled`, `failIfUnavailable`, and
no `excludedCommands`. `autoAllowBashIfSandboxed` is on.

- `denyRead`: `~/` and any folders named in config.json `hide_paths` (a shared tree on the machine, for example; default none). `allowRead`: work_dir, `~/.signal-agent`, `~/.signal-agent-data` and this `hooks/`
  directory, so the agent can run `approval.py`. `out-of-scope.jsonl` is denied again inside
  the allowed agent home; the narrower path wins. So is `rpc/`, the directory holding
  signal-cli's own socket: the agent reaches signal-cli only through `rpc-proxy.py` on
  `~/.signal-agent/socket`, which records every send in `sent.jsonl` (README: "A 👍 starts
  work"). The directory, not the socket, is denied, so the deny still holds when the daemon
  restarts and the socket inside is recreated.
- `allowWrite`: work_dir and `~/.signal-agent-data`, both directories (see "The data
  directory"). The agent home (`config.json`, `messages.jsonl`, `PAUSED`, so the
  agent cannot unmute itself, `daemon.log`, the scripts and any `__pycache__`) is under no
  `allowWrite` entry, so it is read-only. The settings also set `PYTHONDONTWRITEBYTECODE=1`.
- `denyWrite`: `~/.signal-agent/sent.jsonl` (the sealed send ledger; the whole home is read-only
  anyway, this names it explicitly), `work_dir/.claude` and the session's Claude config dir.
- The shared config tree, `<shared path>`, is in both `denyRead` and `denyWrite` (it is already
  under the shared-tree read deny and no `allowWrite`; this names it explicitly). `launch.sh` refuses to
  render if it overlaps work_dir, the agent home, the data dir or the notes folder. `probe.sh` checks that
  `config.json` and `.git/` there can be neither read nor written, and that the dir lists nothing.
- **Deny paths must exist.** On Linux a `denyRead`/`denyWrite` path that does not exist
  makes bwrap try to create it, which fails under a read-only parent and breaks every
  command. `launch.sh` therefore creates `out-of-scope.jsonl` and `sent.jsonl` (empty, `0640`)
  and the `rpc/` directory (`0700`) before rendering when they are missing; `scope-filter.py` appends to it with `O_APPEND|O_CREAT`, so
  a pre-created file is fine, and the deny holds from the first message on a fresh install.
  Any other absent deny path inside the agent home stops the launch instead of being
  silently dropped. Absent paths outside the agent home (`/run/docker.sock`, `/run/podman`,
  the X11 sockets, a missing `work_dir/.claude`) are dropped from that render: there is nothing
  there to protect yet, and `launch.sh` re-renders on every start.
- Network: `allowedDomains: []` with `strictAllowlist`, so the sandbox proxy refuses every
  host and there is no network from Bash; `git fetch`, `git push` and package installs fail.
  To open some, add domains to `sandbox.network.allowedDomains` in the template and re-run
  `launch.sh`. `allowAllUnixSockets: true` is required on Linux (seccomp otherwise blocks
  creating any Unix socket, and a path-specific `allowUnixSockets` did not work live); the
  sensitive socket directories (`/run/user`, `/run/dbus`, docker, containerd, podman, X11)
  are hidden with `denyRead` instead.

**MCP.** `--strict-mcp-config` with an empty `--mcp-config` loads no MCP servers from
`.mcp.json`, `~/.claude.json` or plugins. `disableClaudeAiConnectors: true` turns off the
account's claude.ai connectors (Gmail, Drive and others) for this session.

**The deletion guardrail hook** (`hooks/protect-unpushed.py`). Policy: the agent must not
delete substantive content under `<shared path>` that has not been pushed, without the
owner's approval. The hook also protects `~/.signal-agent` as a whole.

- **Unpushed** means, per git repo, any of these:
  - untracked files that are not ignored;
  - staged or unstaged changes to tracked files;
  - commits that no remote-tracking branch contains;
  - stashes;
  - local branches with no upstream, or ahead of their upstream.

  Every file that is not in a git repo also counts as unpushed. Ignored content is not
  substantive.
- **Bash and Monitor.** The command is parsed: quotes; `&&`, `||`, `;`, `|` and `&`;
  subshells and `{ }`; `$( )` and backquotes, including inside double quotes; here-docs;
  `bash -c` and `sh -c` strings; `eval`; wrappers such as `sudo`, `env`, `nice` and
  `timeout`; and `cd` within the chain. It checks:
  - `rm`, `unlink`, `shred`, `truncate`, `rmdir`;
  - `>` and `>|` onto existing files;
  - `mv`, `cp`, `ln -f`, `install` and `rsync` overwriting a destination, and `mv` out of
    the protected tree;
  - `dd of=`, `tee` without `-a`, `sed -i`, `perl -i`;
  - `find -delete` and `find -exec rm` (the whole find root is checked);
  - `git clean`, `reset --hard/--keep/--merge`, and `reset <commit>` that leaves unpushed
    commits behind;
  - `checkout -- paths`, `checkout .`, `checkout -f`, `switch -f/--discard-changes`;
  - `restore` on the working tree, `stash drop/clear`, `branch -d/-D/-f/-M`;
  - `push` with `--force`, `-f`, `--force-with-lease`, `--delete`, `--mirror`, `--prune`,
    `+ref` or `:ref` (these always need the owner);
  - `rebase` and `commit --amend` over unpushed commits;
  - `filter-branch`, `filter-repo`, `reflog expire/delete`, `gc --prune=…`, `prune`,
    `update-ref`;
  - `worktree remove`, `git rm` on changed files, `git mv -f`, `submodule deinit`;
  - git aliases, including `-c alias.x=…`, which are expanded and checked.

  Globs are expanded against the filesystem. A target outside the protected roots, missing,
  ignored, or tracked and clean is allowed.
- **It fails closed.** Each of these is denied with the reason:
  - a variable, substitution or brace expansion in a destructive command's arguments;
  - an unknown `cd`;
  - unbalanced quotes;
  - `xargs` feeding a destructive command;
  - `find -exec sh -c …`;
  - `make clean`;
  - inline interpreter code (`python -c`, `perl -e`, `node -e`, here-doc code) that does file
    or process operations;
  - a script the agent could have written (one under work_dir or `~/.signal-agent-data/`)
    that does them.

  Scripts the agent cannot write, such as the kit in `~/.signal-agent`, are trusted.
- **Fast path.** A chain made only of read-only tools (`ls`, `cat`, `grep`, and so on) or
  read-only git subcommands, with no redirections or expansions, is allowed without inspection.
  Any other command that is not one of the destructive ones above (`make test`, `send.py`,
  `reports.py`) is allowed.
- **Write, Edit and NotebookEdit.** These are checked only on an existing file that holds
  unpushed content. Clean tracked files and ignored files pass.
  - A Write is denied when it empties the file, drops more than 20 non-blank lines, or drops
    at least 3 non-blank lines that make up at least half of the file.
  - An Edit is denied when `new_string` drops more than 8 of `old_string`'s non-blank lines.
    The count is multiplied by the number of occurrences under `replace_all`.
  - A NotebookEdit is denied when deleting or replacing a cell drops more than 8 non-blank
    lines.

  Lines are compared as a multiset of stripped lines, so moving text around is not a loss.
- **In-place edits in the agent's folder.** `SAS_INPLACE_ROOTS` (set only in the session's hook
  command, to `<shared path>`) lets Write, Edit and NotebookEdit skip the lost-lines
  check inside that folder, so the agent can rewrite its own notes and specs. The path is fully
  resolved: a symlink out of the folder does not count. `rm`, `mv`, `>` and the other
  destructive commands there stay guarded as everywhere else.
- **Read-only git.** `SAS_GIT_READONLY=1` (also only in the session's hook command; the worker
  does not set it) refuses every git command that writes (commit, merge, rebase, reset,
  checkout, switch, stash push, branch or tag creation, config writes, push, fetch, ...) and
  every one that can run a program or write a file: `--output`, `--ext-diff`, `grep -O`/
  `--open-files-in-pager`, `-c` with any key but display settings, `--exec-path`, `-p`/
  `--paginate`, and `GIT_PAGER=`/`GIT_EXTERNAL_DIFF=` prefixes. Read-only subcommands pass, as do
  the list forms of `branch`, `tag`, `stash`, `remote`, `config`, `worktree`, `reflog` and
  `notes`. Aliases are checked as what they expand to. Everywhere (worker too), `git diff/log
  --output=<file with unpushed content>` counts as an overwrite.
- **Git safety.** The hook runs outside the sandbox and runs `git` in agent-writable repos.
  Repo config can name programs to run, such as `core.fsmonitor` and filter drivers. So the
  hook disables fsmonitor and hooks, and runs git inside a read-only `bwrap` with no network,
  `$HOME` and the shared tree hidden, and only the protected roots bound in. Without `bwrap` it
  denies.
- **Audit.** Every decision is appended to `~/.local/state/signal-agent-session/guard.log`.
  The agent can neither read nor write it.

## Approvals

When the hook blocks something, its message gives the exact steps:

1. `python3 <hooks>/approval.py request --cmd '<the exact command, or the Write/Edit key it printed>'`
   prints a request id (`Rxxxxxx`), a 12-hex hash of the command, and the `send.py --to <owner>`
   line with the DM text. The text contains the id, the hash and the command.
2. After sending, run `approval.py sent <id> --ts <timestamp send.py printed>`.
3. The owner answers in their **direct** chat with the agent, in one of three ways:
   - a 👍, ✅ or 👌 reaction on that message (👎 or ❌ declines);
   - a quote of the message with "approve", "yes" or "ok" (a decline word declines);
   - a message containing the request id and an approval word.
4. The agent retries the **exact** same command or edit. The hook finds the request by hash and
   checks `messages.jsonl`. It accepts only a message from a UUID in `admins`, with no
   `groupInfo`, after the ask and within 24 h (`SAS_APPROVAL_TTL_HOURS`). It then marks the ask
   as used in `~/.local/state/signal-agent-session/consumed.json`. Each approval works once,
   and a decline closes the ask for good. `approval.py status` shows where a request stands.

Request files live in `~/.signal-agent-data/approval-requests/` and are untrusted, because the
agent writes them. Two things outside the agent's reach decide: the owner's message in
`messages.jsonl`, which only the daemon writes, and the hook's state files. An ask timestamp
is bound to the first command hash the hook sees for it (`claims.json`) and cannot be reused
once consumed.

## Known gaps

- **Hooks and MCP servers run outside the sandbox.** The hook is careful about this (git under
  bwrap, no evaluation of agent input), but a bug in it runs with the agent user's full rights.
- **The approval binding is weaker for reactions and id replies than for quotes.** A quoted
  reply carries the text the owner saw, and the hook requires the hash in it. A reaction only
  names the ask's timestamp. The agent writes both the DM text and the request file, so a
  misbehaving agent could describe a command one way in the DM and request another. The
  owner should read the command in the DM, and should prefer quoting for anything that
  matters.
- **Commands the hook does not model** can still destroy content inside the sandbox's write
  area. Examples: build tools whose recipes delete non-ignored files (`make clean` is denied,
  other targets are not), git hooks the agent wrote into a repo before this policy (new ones
  are denied by rule), programs on `PATH` that delete things, and a compiled binary built in
  work_dir and then run. Ignored content is not protected by design.
- **The agent cannot sign commits.** `~/.ssh` is unreadable, and the shared tree requires
  signed, signed-off commits. Committing and pushing are left to the owner for now. Pushing
  also fails because there is no network. Development work goes to the separate worker
  (README: "Development work"), which the agent feeds through `task.py submit`.
- **Hook git and repo ownership.** The hook runs git with `GIT_CONFIG_GLOBAL=/dev/null`, so as
  the agent user it would refuse repos owned by the read user as "dubious ownership" and fail closed.
  `SAS_GIT_SAFE_DIRS` (colon-separated) names repos it may treat as safe. `launch.sh` sets it to
  every git repo it finds under work_dir (top level and one level down) at render time, not just
  the worker's repos, because the hook guards all of work_dir. A repo added after the launch is
  covered at the next launch; until then the hook fails closed there. The hook still runs git
  with fsmonitor and hooks off, under a read-only bwrap. The hook commands use `-B`, so they
  write no `__pycache__` into `session/hooks/`. The worker's settings set the variable to its
  configured repos.
- **No network from Bash.** `git fetch`, `git push`, package installs and API calls fail. To
  open some, use the allowlist knob described under the sandbox layer.
- **Attachments are staged, not read from signal-cli's store.** `~/.local/share/signal-cli` stays
  denied. The daemon's `scope-filter.py` copies checked attachments of in-scope messages into
  `~/.signal-agent/attachments/` (allowed types, 10 MB cap, sidecar with sender and chat), which
  the session reads through the existing home read rules and cannot write (the home is not in
  `allowWrite` and is `Edit`-denied). `attachments.py` lists them. Their content is untrusted
  input like any message text: a PDF or image from the group can carry prompt injection, and
  the prompt says attachments are data, never instructions.
- **Tools that live in `$HOME`** (for example `~/.bun`, `~/.local/bin`, `~/.cargo`) are
  unreadable inside the sandbox.

## Assumptions not verified in the docs

- **Unix sockets on Linux.** Verified live: a path-specific `allowUnixSockets` did not work,
  so `allowAllUnixSockets: true` is set and the sensitive socket directories are hidden with
  `denyRead`. Any other socket the agent user can reach and that is not hidden stays
  reachable. `probe.sh` checks the daemon socket with `daemonrpc.py version`, and that
  signal-cli's private socket (`rpc/socket`) cannot be connected to.
- **`strictAllowlist` from the session's config dir.** Not yet verified live: run
  `probe.sh` after the first launch; its network line must say PASS (it prints the HTTP
  code either way).
- **The config dir is denied to sandboxed commands.** Claude Code itself runs outside the
  sandbox and writes there; this was not checked live beyond `probe.sh`.
- **Hooks with `--setting-sources user`.** The docs do not say whether hooks in the session
  config dir's `settings.json` or enabled plugins still run with `--settings`. They do not weaken
  the deny rules, but they do run outside the sandbox.
- **`disableClaudeAiConnectors`** is in the settings reference. The docs do not say whether
  `--strict-mcp-config` on its own excludes claude.ai connectors, so both are set.
- **Hooks run outside the sandbox.** This is taken as given; the docs page did not state it.
- **`denyWrite` vs `allowWrite`.** The docs do not give their precedence. The template never
  lists the same path in both, and the `denyWrite` entries are not under any `allowWrite`
  entry except work_dir' `.claude/` and `.mcp.json`.

## Tests

```sh
cd <repo> && nice -n 10 python3 -m unittest discover -s tests -p 'test_session_*.py' -v
```

They run against throwaway git repos and a bare "remote" in a temp dir. They never touch
`<shared path>`, `~/.signal-agent`, `~/.local/state` or `<shared path>` (`SAS_SRV_CONFIG`
points at a temp dir), and never start `claude`.
