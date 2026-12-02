// scripts/deploy.ts against a throwaway git repo, a temp HOME, a temp config source and fake
// id/gh/systemctl/pgrep/free/uptime on PATH. Nothing here touches the real checkout, <worker-home>,
// the shared config source and scratch trees, GitHub, the network or a real systemd unit.
// Run: bun test scripts/deploy.test.ts
import { afterEach, beforeEach, describe, expect, test as bunTest } from "bun:test";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { configuredBranchPrefix, dumpLike, keyBlob, latestWkCommit, loadSite, planConfig, simpleDiff, workerSignerLine } from "./deploy";

// Site-local values (personal repos, users, reviewers) live in an untracked deploy.site.json; the tests use a
// fixture with neutral names, written to a temp dir and named through SGA_DEPLOY_SITE.
const TARGET = "local/example-target";
const SITE = {
  target: TARGET, agent_user: "agentuser", read_user: "owneruser",
  worker_keys: {
    fork_fallback: ["example-memory"], default_base: { "example-wallet": "feat/example-base" },
    merge_repos: ["example-drill", "example-wallet"],
    merge_clearance: { "example-wallet": { reviewers: ["example-reviewer"], verdict: "CLEARED" } },
  },
  repo_names: ["example-memory", "example-drill"],
};

// Each test spawns `bun deploy.ts` (often twice) plus git: well under a second when idle, but bun's
// default 5 s per test was exceeded under load (two failures once in a ~5 s run). Give each one
// headroom (a per-test timeout: setDefaultTimeout is not in every bun this runs on).
const TEST_TIMEOUT_MS = 60_000;
const test = (name: string, fn: () => void | Promise<void>) => bunTest(name, fn, TEST_TIMEOUT_MS);

const SCRIPT = path.join(import.meta.dir, "deploy.ts");
const DEPLOYED = "local/scope-allowlist";
const HAVE_KEYGEN = !!Bun.which("ssh-keygen");

const FAKES: Record<string, string> = {
  id: `#!/bin/sh
[ "$1" = -un ] && { echo "$FAKE_USER"; exit 0; }
exec /usr/bin/id "$@"
`,
  gh: `#!/bin/sh
echo "gh $*" >>"$FAKE/gh.log"
case "$1 $2" in
  "extension list") [ -e "$FAKE/gh-installed" ] && printf 'gh stack\\tgithub/gh-stack\\tv0.1\\n'; exit 0 ;;
  "extension install") [ -e "$FAKE/gh-fails" ] && { echo "network down"; exit 1; }; touch "$FAKE/gh-installed" ;;
esac
`,
  systemctl: `#!/bin/sh
echo "$*" >>"$FAKE/systemctl.log"
case "$*" in
  *is-active*)
    s=$(cat "$FAKE/unit-state" 2>/dev/null || echo inactive)
    # like a real stop: "deactivating" for a few reads while jobs wrap up, then gone
    if [ "$s" = deactivating ]; then n=$(cat "$FAKE/deactivating-reads" 2>/dev/null || echo 0)
      if [ "$n" -gt 0 ]; then echo $((n-1)) >"$FAKE/deactivating-reads"; else echo inactive >"$FAKE/unit-state"; fi; fi
    echo "$s"; [ "$s" = active ] ;;
  *stop*) if [ -s "$FAKE/deactivating-reads" ]; then echo deactivating; else echo inactive; fi >"$FAKE/unit-state" ;;
esac
`,
  pgrep: `#!/bin/sh
[ -s "$FAKE/pgrep-dispatch" ] && case "$*" in *dispatch*) cat "$FAKE/pgrep-dispatch"; exit 0 ;; esac
exit 1
`,
  free: "#!/bin/sh\necho 'Mem: 64Gi 10Gi 54Gi'\n",
  uptime: "#!/bin/sh\necho ' 10:00:00 up 1 day,  load average: 0.10, 0.10, 0.10'\n",
};

// The repo's scripts, faked: they log what they were asked and mimic the effects deploy.ts relies on.
const INSTALL = `#!/bin/bash
set -e
echo "install \${1:-plain}" >>"$FAKE/install.log"
[ -e "$FAKE/install-fails" ] && { echo "boom: install failed"; exit 3; }
[ "\${1:-}" = --supervisor ] && [ -e "$FAKE/supervisor-fails" ] && { echo "Failed to connect to bus"; exit 4; }
AH=$SIGNAL_AGENT_HOME; SRV=$SAS_SRV_CONFIG
case "\${1:-}" in
  "")
    mkdir -p "$AH"; [ -f "$AH/config.json" ] || cp "$FAKE/seed-config.json" "$AH/config.json"
    if [ ! -e "$SRV/config.json" ]; then
      (umask 007; mkdir -p "$SRV"); chgrp "$SAS_SRV_CONFIG_GROUP" "$SRV"; chmod 2770 "$SRV"
      cp "$AH/config.json" "$SRV/config.json"; echo readme >"$SRV/README.md"; chmod 0660 "$SRV"/*
      git -C "$SRV" init -q --shared=group; git -C "$SRV" add .; git -C "$SRV" commit -q -s -m "Import current config"
    fi ;;
  --apply-config)
    cp "$SRV/config.json" "$AH/config.json"
    echo "commit $(git -C "$SRV" rev-parse HEAD)" >"$AH/config.applied" ;;
  --check) [ -e "$FAKE/check-fails" ] && { echo "config.json is not ready"; exit 1; }; echo "config.json looks complete" ;;
esac
`;
const START = `#!/bin/bash
echo "start $*" >>"$FAKE/start.log"
# systemd-run refuses a unit name that is still loaded (e.g. "deactivating")
if [ "$1" = --systemd ]; then
  s=$(cat "$FAKE/unit-state" 2>/dev/null || echo inactive)
  case "$s" in active|activating|deactivating|reloading) echo "Failed to start transient service unit: Unit signal-worker.service was already loaded"; exit 1 ;; esac
  echo active >"$FAKE/unit-state"
fi
exit 0
`;
const LAUNCH = `#!/bin/bash
echo "launch $*" >>"$FAKE/launch.log"
[ "$1" = --dry-run ] && [ -e "$FAKE/approved" ] && echo "first prompt: approved (sha256 x)" >&2
exit 0
`;

const SEED = { account: "+14155550123", groups: { main: "SECRETGROUPID=" }, worker: { repos: "auto", max_parallel: 2 } };

let root: string, home: string, fake: string, repo: string, srv: string, scratch: string, agentHome: string;
let envBase: Record<string, string>;

const w = (p: string, text: string, mode = 0o664) => {
  fs.mkdirSync(path.dirname(p), { recursive: true });
  fs.writeFileSync(p, text);
  fs.chmodSync(p, mode);
};
const sh = (cmd: string[], cwd?: string) => {
  const p = Bun.spawnSync({ cmd, cwd, env: envBase, stdout: "pipe", stderr: "pipe" });
  if (p.exitCode) throw new Error(`${cmd.join(" ")}: ${p.stderr.toString()}`);
  return p.stdout.toString().trim();
};
const git = (...a: string[]) => sh(["git", "-C", repo, ...a]);
const read = (p: string) => (fs.existsSync(p) ? fs.readFileSync(p, "utf8") : "");

function deploy(args: string[], opts: { user?: string; input?: string; env?: Record<string, string> } = {}) {
  const e = { ...envBase, FAKE_USER: opts.user ?? "agentuser", ...(opts.env ?? {}) };
  const cmd = ["bun", SCRIPT, "--checkout", repo, ...args];
  const p = opts.input !== undefined
    ? Bun.spawnSync({ cmd: ["bash", "-c", 'printf "%s" "$IN" | "$@"', "x", ...cmd], env: { ...e, IN: opts.input }, stdout: "pipe", stderr: "pipe" })
    : Bun.spawnSync({ cmd, env: e, stdin: "ignore", stdout: "pipe", stderr: "pipe" });
  return { code: p.exitCode, out: p.stdout.toString() + p.stderr.toString() };
}

beforeEach(() => {
  root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "sga-deploy-")));
  home = path.join(root, "home");
  fake = path.join(root, "fake");
  repo = path.join(root, "repo");
  srv = path.join(root, "config", "signal-agent");
  scratch = path.join(root, "scratch");
  agentHome = path.join(home, ".signal-agent");
  const bin = path.join(root, "bin");
  for (const d of [home, fake, repo, bin, scratch, path.dirname(srv)]) fs.mkdirSync(d, { recursive: true });
  for (const [n, body] of Object.entries(FAKES)) w(path.join(bin, n), body, 0o775);
  w(path.join(fake, "meminfo"), "MemTotal: 67108864 kB\nMemAvailable: 33554432 kB\n");
  w(path.join(fake, "loadavg"), "0.50 0.40 0.30 1/100 1\n");
  w(path.join(fake, "seed-config.json"), JSON.stringify(SEED, null, 2) + "\n");
  w(path.join(root, "gitconfig"), "[user]\n\tname = T\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n");
  const clean: Record<string, string> = {};
  for (const [k, v] of Object.entries(process.env)) {
    if (v !== undefined && !/^(SAS_|SW_|SIGNAL_AGENT|SGA_|GIT_)/.test(k)) clean[k] = v;
  }
  const group = Bun.spawnSync({ cmd: ["/usr/bin/id", "-gn"], stdout: "pipe" }).stdout.toString().trim();
  w(path.join(root, "deploy.site.json"), JSON.stringify(SITE));
  envBase = {
    ...clean, SGA_DEPLOY_SITE: path.join(root, "deploy.site.json"), HOME: home, FAKE: fake, PATH: `${bin}:${process.env.PATH}`,
    GIT_CONFIG_GLOBAL: path.join(root, "gitconfig"), GIT_CONFIG_NOSYSTEM: "1",
    SIGNAL_AGENT_HOME: agentHome, SAS_SRV_CONFIG: srv, SAS_SRV_CONFIG_GROUP: group, SAS_WORK_DIR: "/work_dir",
    SGA_DEPLOY_EXPECT_HOME: home, SGA_DEPLOY_LOG_DIR: scratch, SGA_DEPLOY_MEMINFO: path.join(fake, "meminfo"),
    SGA_DEPLOY_LOADAVG: path.join(fake, "loadavg"), SGA_DEPLOY_STOP_TIMEOUT: "2", SGA_DEPLOY_POLL_SECONDS: "0.05",
  };
  // The deployed checkout: the deployed branch, plus the target one commit ahead.
  sh(["git", "init", "-q", "-b", DEPLOYED, repo]);
  w(path.join(repo, "install.sh"), INSTALL, 0o775);
  w(path.join(repo, "worker", "start.sh"), START, 0o775);
  w(path.join(repo, "session", "launch.sh"), LAUNCH, 0o775);
  w(path.join(repo, "README.md"), "v1\n");
  git("add", ".");
  git("commit", "-q", "-m", "deployed");
  git("branch", TARGET);
  git("checkout", "-q", TARGET);
  w(path.join(repo, "README.md"), "v2\n");
  git("commit", "-q", "-am", "new harness");
  git("checkout", "-q", DEPLOYED);
  w(path.join(agentHome, "task.py"), "#!/bin/sh\n# like the real task.py: a bare `status` needs a task id and exits 2\n[ \"$1\" = list ] || { echo 'give a task id' >&2; exit 2; }\necho 'queue: empty; running: none'\n", 0o775);
});

afterEach(() => {
  fs.chmodSync(path.join(repo, "worker"), 0o775);
  fs.rmSync(root, { recursive: true, force: true });
});

const head = () => git("rev-parse", "HEAD");
const target = () => git("rev-parse", TARGET);
const srvConfig = () => JSON.parse(read(path.join(srv, "config.json")));
const logFiles = () => fs.readdirSync(scratch);

describe("user detection", () => {
  test("a user who is neither agentuser nor owneruser is refused, and nothing happens", () => {
    const before = head();
    const r = deploy(["--execute", "--yes"], { user: "mallory" });
    expect(r.code).toBe(2);
    expect(r.out).toContain("REFUSED: you are mallory");
    expect(r.out).toContain("phase A as agentuser");
    expect(head()).toBe(before);
    expect(read(path.join(fake, "install.log"))).toBe("");
  });

  test("dev with the wrong HOME is refused", () => {
    const r = deploy(["--execute", "--yes"], { env: { SGA_DEPLOY_EXPECT_HOME: "/nonexistent-home" } });
    expect(r.code).toBe(2);
    expect(r.out).toContain("Use a login shell");
  });

  test("owneruser runs only phase B: safe.directory, idempotent, and is told to run phase A as agentuser", () => {
    const r = deploy(["--execute", "--yes"], { user: "owneruser" });
    expect(r.code).toBe(0);
    expect(r.out).toContain("[B1] safe.directory");
    expect(r.out).not.toContain("[A1]");
    expect(r.out).toContain("runs as agentuser");
    expect(read(path.join(root, "gitconfig"))).toContain(`directory = ${srv}`);
    const again = deploy(["--execute", "--yes"], { user: "owneruser" });
    expect(again.out).toContain("[skip] safe.directory already lists");
    expect(read(path.join(root, "gitconfig")).split(srv).length - 1).toBe(1);
    expect(read(path.join(fake, "install.log"))).toBe("");
  });

  test("B9.12: on a B9 install (the persistent unit file exists) phase A refuses and points at worker-deploy", () => {
    const before = head();
    w(path.join(home, ".config", "systemd", "user", "signal-worker.service"), "[Service]\n");
    for (const args of [["--execute", "--yes"], [], ["--verify-only"]]) {
      const r = deploy(args);
      expect(r.code).toBe(2);
      expect(r.out).toContain("retired on this install");
      expect(r.out).toContain("worker-deploy <ref> --execute");
      expect(r.out).toContain("worker-deploy --config --execute");
      expect(r.out).not.toContain("[A1]");
    }
    expect(head()).toBe(before);
    expect(read(path.join(fake, "install.log"))).toBe("");
    expect(read(path.join(fake, "start.log"))).toBe("");
    expect(read(path.join(fake, "systemctl.log"))).toBe("");
    // phase B (the read user) is not a deploy: unchanged
    expect(deploy(["--execute", "--yes"], { user: "owneruser" }).code).toBe(0);
  });

  test("--verify-only as the read user is refused", () => {
    expect(deploy(["--verify-only"], { user: "owneruser" }).code).toBe(2);
  });
});

describe("dry run", () => {
  test("does nothing: no merge, no install, no config, no gh install, no restart, no log", () => {
    w(path.join(agentHome, "config.json"), JSON.stringify(SEED, null, 2) + "\n", 0o640);   // today's installed copy
    const installed = read(path.join(agentHome, "config.json"));
    const before = head();
    const r = deploy([]);
    expect(r.code).toBe(0);
    expect(read(path.join(agentHome, "config.json"))).toBe(installed);
    expect(r.out).toContain("DRY RUN");
    expect(r.out).toContain("would: git -C");
    expect(r.out).toContain("worker.fork_fallback");   // shows the planned keys from the installed/seed copy
    expect(head()).toBe(before);
    expect(fs.existsSync(srv)).toBe(false);
    expect(read(path.join(fake, "install.log"))).toBe("");
    expect(read(path.join(fake, "gh.log"))).not.toContain("install");
    expect(read(path.join(fake, "start.log"))).toBe("");
    expect(read(path.join(fake, "systemctl.log"))).not.toContain("stop");
    expect(logFiles()).toEqual([]);
  });
});

describe("pre-flight refusals", () => {
  test("a task in tasks/running/ refuses before anything changes", () => {
    w(path.join(home, ".signal-agent-data", "tasks", "running", "T1.json"), "{}");
    const before = head();
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(1);
    expect(r.out).toContain("STOPPED at step A1 (pre-flight)");
    expect(r.out).toContain("T1.json");
    expect(head()).toBe(before);
    expect(read(path.join(fake, "install.log"))).toBe("");
  });

  test("a target that does not fast-forward is refused; nothing is reset", () => {
    w(path.join(repo, "other.txt"), "x\n");
    git("add", "other.txt");
    git("commit", "-q", "-m", "diverge");
    const before = head();
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(1);
    expect(r.out).toContain("does not fast-forward");
    expect(r.out).toContain("never resets");
    expect(head()).toBe(before);
  });

  test("uncommitted tracked changes are refused", () => {
    w(path.join(repo, "README.md"), "local edit\n");
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(1);
    expect(r.out).toContain("uncommitted changes");
  });

  test("a directory dev cannot write is refused with the exact fix", () => {
    fs.chmodSync(path.join(repo, "worker"), 0o555);
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(1);
    expect(r.out).toContain("cannot write");
    expect(r.out).toContain(`chgrp -R <shared group> ${repo} && chmod -R g+rwX ${repo}`);
  });

  test("machine under strain is refused", () => {
    w(path.join(fake, "meminfo"), "MemAvailable: 100000 kB\n");
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(1);
    expect(r.out).toContain("machine under strain");
  });
});

describe("execute", () => {
  test("restart waits while the unit is still deactivating, then starts it (2026-11-29 A6 failure)", () => {
    fs.writeFileSync(path.join(fake, "unit-state"), "active\n");
    fs.writeFileSync(path.join(fake, "deactivating-reads"), "5\n");
    const r = deploy(["--execute", "--yes"]);
    expect(r.out).not.toContain("start.sh --systemd exited");
    expect(r.code).toBe(0);
    expect(read(path.join(fake, "systemctl.log"))).toContain("reset-failed signal-worker");
    expect(read(path.join(fake, "start.log"))).toContain("start --systemd");
    expect(read(path.join(fake, "unit-state")).trim()).toBe("active");
  }, 60_000);

  test("a unit stuck deactivating past the timeout stops the run before starting a second copy", () => {
    fs.writeFileSync(path.join(fake, "unit-state"), "active\n");
    fs.writeFileSync(path.join(fake, "deactivating-reads"), "100000\n");
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).not.toBe(0);
    expect(r.out).toContain("did not stop in time");
    expect(read(path.join(fake, "start.log"))).toBe("");
  }, 60_000);

  test("full phase A: ff, install, config commit and apply, gh-stack, restart, verify, log", () => {
    fs.writeFileSync(path.join(fake, "unit-state"), "active\n");
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(0);
    expect(head()).toBe(target());
    expect(git("symbolic-ref", "--short", "HEAD")).toBe(DEPLOYED);
    // config source created, keys added, committed signed off
    const st = fs.statSync(srv);
    expect(st.mode & 0o7777).toBe(0o2770);
    const cfg = srvConfig();
    expect(cfg.worker.fork_fallback).toEqual(["example-memory"]);
    expect(cfg.worker.default_base).toEqual({ "example-wallet": "feat/example-base" });
    expect("merge_repos" in cfg.worker).toBe(false);            // never added by the tool: it only suggests it
    expect(r.out).toContain("worker.merge_repos is not changed by this tool");
    expect(cfg.worker.merge_clearance).toEqual({ "example-wallet": { reviewers: ["example-reviewer"], verdict: "CLEARED" } });
    expect("auto_enqueue" in cfg.worker).toBe(false);
    expect("working_days_licence" in cfg).toBe(false);          // never guessed: a note says what to add
    expect(r.out).toContain("working_days_licence not added");
    expect(r.out).toContain("its groups (main)");
    expect(cfg.worker.repos).toBe("auto");
    expect(cfg.worker.max_parallel).toBe(2);
    const msg = sh(["git", "-C", srv, "log", "-1", "--format=%B"]);
    expect(msg).toContain("Signed-off-by: T <t@example.invalid>");
    expect(fs.statSync(path.join(srv, "config.json")).mode & 0o777).toBe(0o660);
    expect(r.out).toContain("signed off only");
    // applied and checked
    expect(read(path.join(fake, "install.log")).split("\n").filter(Boolean)).toEqual(
      ["install plain", "install --apply-config", "install --check", "install --supervisor"]);
    expect(r.out).toContain("[A6b] supervisor");
    expect(JSON.parse(read(path.join(agentHome, "config.json")))).toEqual(cfg);
    // gh stack, restart, verify
    expect(read(path.join(fake, "gh.log"))).toContain("gh extension install github/gh-stack");
    expect(read(path.join(fake, "systemctl.log"))).toContain("--user stop --no-block signal-worker");
    expect(read(path.join(fake, "start.log"))).toContain("start --systemd");
    expect(r.out).toContain("queue: empty");
    expect(r.out).toContain("signal-agent-start");
    expect(r.out).toContain("--approve-prompt");   // no terminal in the test: printed as a manual step
    expect(r.out).toContain("git reset --keep");
    // log: dated, 664, no config values
    const logs = logFiles();
    expect(logs.length).toBe(1);
    expect(logs[0]).toMatch(/^\d{4}-\d{2}-\d{2}-worker-deploy-log\.md$/);
    const log = read(path.join(scratch, logs[0]));
    expect(fs.statSync(path.join(scratch, logs[0])).mode & 0o777).toBe(0o664);
    expect(log).toContain("A2 fast-forward");
    expect(log).toContain("result: complete");
    expect(log).not.toContain("+14155550123");
    expect(log).not.toContain("SECRETGROUPID");
  });

  test("a config commit that ends up without a Signed-off-by: line stops the run before it is applied", () => {
    // A commit-msg hook (via the test's global git config) strips the trailer git commit -s added.
    const hooks = path.join(root, "strip-hooks");
    w(path.join(hooks, "commit-msg"), "#!/bin/sh\nsed -i '/^Signed-off-by:/d' \"$1\"\n", 0o775);
    fs.appendFileSync(path.join(root, "gitconfig"), `[core]\n\thooksPath = ${hooks}\n`);
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(1);
    expect(r.out).toContain("STOPPED at step A4 (config)");
    expect(r.out).toContain("has no Signed-off-by: line");
    expect(r.out).toContain("commit --amend --no-edit -s");
    expect(read(path.join(fake, "install.log"))).not.toContain("--apply-config");
    expect(read(path.join(fake, "start.log"))).toBe("");
  });

  test("A6b installs the worker supervisor's timer; a failure stops the run with its fix; a re-run finishes", () => {
    fs.writeFileSync(path.join(fake, "unit-state"), "active\n");
    fs.writeFileSync(path.join(fake, "supervisor-fails"), "");
    let r = deploy(["--execute", "--yes"]);
    expect(r.code).not.toBe(0);
    expect(r.out).toContain("./install.sh --supervisor exited 4");
    expect(r.out).toContain("systemctl --user must reach");
    fs.rmSync(path.join(fake, "supervisor-fails"));
    r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(0);
    expect(read(path.join(fake, "install.log")).match(/--supervisor/g)?.length).toBe(2);
  });

  test("a re-run is idempotent: nothing is merged, committed or installed twice", () => {
    fs.writeFileSync(path.join(fake, "approved"), "");
    expect(deploy(["--execute", "--yes"]).code).toBe(0);
    const commits = sh(["git", "-C", srv, "rev-list", "--count", "HEAD"]);
    const cfg = read(path.join(srv, "config.json"));
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(0);
    expect(r.out).toContain("[skip] " + DEPLOYED + " already contains");
    expect(r.out).toContain("[skip] the worker keys are already in");
    expect(r.out).toContain("[skip] the installed copy already is commit");
    expect(r.out).toContain("[skip] the gh stack extension is installed");
    expect(r.out).toContain("[skip] the agent's first prompt is already approved");
    expect(sh(["git", "-C", srv, "rev-list", "--count", "HEAD"])).toBe(commits);
    expect(read(path.join(srv, "config.json"))).toBe(cfg);
    expect(read(path.join(fake, "install.log")).match(/--apply-config/g)?.length).toBe(1);
    expect(read(path.join(fake, "gh.log")).match(/extension install/g)?.length).toBe(1);
    expect(head()).toBe(target());
  });

  test("config keys are added only when absent; an explicit repos map gets the two repos", () => {
    w(path.join(fake, "seed-config.json"), JSON.stringify({
      account: "+14155550123",
      worker: { repos: { "example-memory": "/elsewhere/vam" }, merge_repos: ["other"], fork_fallback: true },
    }, null, 2) + "\n");
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(0);
    const cfg = srvConfig();
    expect(cfg.worker.merge_repos).toEqual(["other"]);          // an existing list is never extended
    expect(r.out).not.toContain("adding to an existing list");
    expect(cfg.worker.fork_fallback).toBe(true);
    expect(cfg.worker.default_base).toEqual({ "example-wallet": "feat/example-base" });
    expect(cfg.worker.repos).toEqual({ "example-memory": "/elsewhere/vam", "example-drill": "/work_dir/example-drill" });
    expect(r.out).not.toContain("worker.merge_repos is already set");
    const log = read(path.join(scratch, logFiles()[0]));
    expect(log).not.toContain("+14155550123");
  });

  test("existing merge_repos with example-wallet, merge_clearance and the licence block stay exactly as they are", () => {
    const seeded = {
      account: "+14155550123", groups: { mine: "G1=" },
      working_days_licence: { chats: ["mine"], days: ["mon"], hours: "09:00-17:00", daily_cap: 3 },
      worker: { repos: "auto", fork_fallback: true, default_base: {}, merge_repos: ["example-wallet", "example-drill"],
        merge_clearance: { "example-wallet": { reviewers: ["someone"], verdict: "CLEARED" } }, auto_enqueue: true },
    };
    w(path.join(fake, "seed-config.json"), JSON.stringify(seeded, null, 2) + "\n");
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(0);
    expect(srvConfig()).toEqual(seeded);
    expect(r.out).toContain("[skip] the worker keys are already in");
    expect(r.out).toContain("worker.merge_clearance is already set");
    expect(r.out).toContain("working_days_licence is already set");
    expect(sh(["git", "-C", srv, "rev-list", "--count", "HEAD"])).toBe("1");   // only install.sh's import
  });

  test("--target deploys another local branch", () => {
    git("branch", "local/other", TARGET);
    git("branch", "-D", TARGET);
    expect(deploy(["--execute", "--yes"]).out).toContain(`no local branch ${TARGET}`);
    const r = deploy(["--execute", "--yes", "--target", "local/other"]);
    expect(r.code).toBe(0);
    expect(r.out).toContain("deploy local/other to");
    expect(head()).toBe(git("rev-parse", "local/other"));
  });

  test("a failing step stops the run with its name and fix; a re-run resumes", () => {
    fs.writeFileSync(path.join(fake, "install-fails"), "");
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(1);
    expect(r.out).toContain("STOPPED at step A3 (install): ./install.sh exited 3");
    expect(r.out).toContain("Fix: ");
    expect(r.out).toContain("run the same command again");
    expect(read(path.join(fake, "gh.log"))).not.toContain("install");
    expect(read(path.join(fake, "start.log"))).toBe("");
    expect(head()).toBe(target());   // A2 had finished
    const log = read(path.join(scratch, logFiles()[0]));
    expect(log).toContain("A3 install: FAILED");
    fs.unlinkSync(path.join(fake, "install-fails"));
    const again = deploy(["--execute", "--yes"]);
    expect(again.code).toBe(0);
    expect(again.out).toContain("[skip] " + DEPLOYED + " already contains");
  });

  test("install.sh --check failing stops at A4", () => {
    fs.writeFileSync(path.join(fake, "check-fails"), "");
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(1);
    expect(r.out).toContain("STOPPED at step A4 (config): ./install.sh --check failed");
  });

  test("uncommitted edits in the config source are not committed for someone else", () => {
    expect(deploy(["--execute", "--yes"]).code).toBe(0);
    fs.appendFileSync(path.join(srv, "README.md"), "edit\n");
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(1);
    expect(r.out).toContain("has uncommitted changes");
  });

  test("answering no at a prompt stops before that step changes anything", () => {
    const before = head();
    const r = deploy(["--execute"], { input: "n\n" });
    expect(r.code).toBe(1);
    expect(r.out).toContain("STOPPED at step A2 (fast-forward): not confirmed");
    expect(head()).toBe(before);
  });

  test("a dispatcher running in a terminal is left alone, with manual steps", () => {
    fs.writeFileSync(path.join(fake, "pgrep-dispatch"), "4242 python3 worker/dispatch.py\n");
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(0);
    expect(r.out).toContain("the dispatcher runs in a terminal");
    expect(r.out).toContain("Ctrl-C");
    expect(read(path.join(fake, "start.log"))).toBe("");
    expect(read(path.join(fake, "systemctl.log"))).not.toContain("stop");
  });

  test("--leave-worker-stopped does not start a stopped dispatcher", () => {
    const r = deploy(["--execute", "--yes", "--leave-worker-stopped"]);
    expect(r.code).toBe(0);
    expect(read(path.join(fake, "start.log"))).toBe("");
  });
});

function keygen(p: string, comment: string): string {
  fs.mkdirSync(path.dirname(p), { recursive: true });
  // through bash: this bun's spawnSync drops an empty argument (the -N "" passphrase)
  sh(["bash", "-c", 'ssh-keygen -q -t ed25519 -N "" -C "$1" -f "$2"', "keygen", comment, p]);
  return read(p + ".pub").split(/\s+/).slice(0, 2).join(" ");
}

(HAVE_KEYGEN ? describe : describe.skip)("worker signing key (A5b) and signature check (A7)", () => {
  let key: string, line: string, rendered: string;
  beforeEach(() => {
    key = path.join(home, ".claude-signal-worker", "signing_key");
    const pub = keygen(key, "worker");
    keygen(path.join(root, "other_key"), "other");
    rendered = path.join(home, ".signal-worker-ro", "allowed_signers");
    line = `signal-worker namespaces="git" ${pub}`;
    w(rendered, `# Rendered by worker/start.sh\n${line}\nme@example.org ssh-ed25519 AAAAdevs\n`, 0o444);
  });
  const globalCfg = () => read(path.join(root, "gitconfig"));

  test("no allowedSignersFile: creates ~/.config/git/allowed_signers, sets it, idempotent", () => {
    const r = deploy(["--execute", "--yes"]);
    expect(r.code).toBe(0);
    const file = path.join(home, ".config", "git", "allowed_signers");
    expect(read(file)).toBe(line + "\n");
    expect(globalCfg()).toContain(`allowedSignersFile = ${file}`);
    const again = deploy(["--execute", "--yes"]);
    expect(again.out).toContain("already lists the worker's key");
    expect(read(file)).toBe(line + "\n");
    expect(globalCfg().split("allowedSignersFile").length - 1).toBe(1);
  });

  test("an existing file only gets the line appended; nothing is removed", () => {
    const file = path.join(home, "my_signers");
    w(file, "me@example.org ssh-ed25519 AAAAdevs", 0o644);           // no trailing newline
    sh(["git", "config", "--global", "gpg.ssh.allowedSignersFile", "~/my_signers"]);
    expect(deploy(["--execute", "--yes"]).code).toBe(0);
    expect(read(file)).toBe(`me@example.org ssh-ed25519 AAAAdevs\n${line}\n`);
    expect(globalCfg()).toContain("allowedSignersFile = ~/my_signers");
  });

  test("dry run changes nothing; a no skips only this step", () => {
    expect(deploy([]).out).toContain("would (optional): append the worker's key line");
    expect(fs.existsSync(path.join(home, ".config", "git", "allowed_signers"))).toBe(false);
    fs.rmSync(path.join(home, ".signal-worker-ro"), { recursive: true });
    expect(deploy(["--execute", "--yes", "--leave-worker-stopped"]).code).toBe(0);
    w(rendered, line + "\n", 0o444);
    // the second run asks at A3 (install: y), A5b (signers: n) and A6b (supervisor: y); A2/A4/A5 are done,
    // A6 is left stopped
    const r = deploy(["--execute", "--leave-worker-stopped"], { input: "y\nn\ny\n" });
    expect(r.code).toBe(0);
    expect(r.out).toContain("[skip] not wanted");
    expect(r.out).toContain("RESULT: phase A done");
    expect(fs.existsSync(path.join(home, ".config", "git", "allowed_signers"))).toBe(false);
  });

  test("A7 warns, never fails, when the newest worker/ commit does not read G", () => {
    const work_dir = path.join(root, "work_dir");
    const r1 = path.join(work_dir, "wallet");
    sh(["git", "init", "-q", "-b", "main", r1]);
    w(path.join(r1, "a"), "1\n");
    sh(["git", "-C", r1, "add", "a"]);
    sh(["git", "-C", r1, "commit", "-q", "-m", "base"]);
    sh(["git", "-C", r1, "switch", "-q", "-c", "worker/T1-x"]);
    w(path.join(r1, "a"), "2\n");
    sh(["git", "-C", r1, "-c", "gpg.format=ssh", "-c", `user.signingkey=${key}`, "commit", "-q", "-S", "-s", "-am", "signed"]);
    const good = deploy(["--verify-only"], { env: { SAS_WORK_DIR: work_dir } });
    expect(good.code).toBe(0);
    expect(good.out).toContain("[ok] the latest worker commit (wallet worker/T1-x");
    sh(["git", "-C", r1, "-c", "gpg.format=ssh", "-c", `user.signingkey=${path.join(root, "other_key")}`, "commit", "-q",
      "-S", "-s", "--allow-empty", "-m", "someone else's key"]);   // the same branch's tip: the newest
    const bad = deploy(["--verify-only"], { env: { SAS_WORK_DIR: work_dir } });
    expect(bad.code).toBe(0);
    expect(bad.out).toContain("reads U, not G");
    expect(deploy(["--verify-only"], { env: { SAS_WORK_DIR: path.join(root, "none") } }).out).toContain("no worker/ branch in");
  });
});

describe("pure helpers", () => {
  test("the branch prefix is worker/ unless config.json sets a valid one, and the A7 check honours it", () => {
    const home = fs.mkdtempSync(path.join(os.tmpdir(), "wkprefix-"));
    try {
      expect(configuredBranchPrefix(home)).toBe("worker/");                    // no config
      for (const bad of ["", "/", "Worker/", "a b/", "x", "../", "w//", "a".repeat(30) + "/", 5, null]) {
        fs.writeFileSync(path.join(home, "config.json"), JSON.stringify({ worker: { branch_prefix: bad } }));
        expect(configuredBranchPrefix(home)).toBe("worker/");                  // invalid: never broader
      }
      fs.writeFileSync(path.join(home, "config.json"), JSON.stringify({ worker: { branch_prefix: "agent-x/" } }));
      expect(configuredBranchPrefix(home)).toBe("agent-x/");
      const wd = path.join(home, "work_dir");
      const repo = path.join(wd, "wallet");
      sh(["git", "init", "-q", "-b", "main", repo]);
      w(path.join(repo, "a"), "1\n");
      sh(["git", "-C", repo, "add", "a"]);
      sh(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "base"]);
      sh(["git", "-C", repo, "branch", "worker/T1-x"]);
      expect(latestWkCommit(wd, "agent-x/")).toBeNull();                       // a non-matching branch is not the worker's
      sh(["git", "-C", repo, "branch", "agent-x/T2-y"]);
      expect(latestWkCommit(wd, "agent-x/")?.ref).toBe("refs/heads/agent-x/T2-y");
      expect(latestWkCommit(wd)?.ref).toBe("refs/heads/worker/T1-x");
    } finally {
      fs.rmSync(home, { recursive: true, force: true });
    }
  });

  test("planConfig leaves repos auto alone and adds a missing worker block", () => {
    const a = planConfig({ worker: { repos: "auto" } }, "/s", SITE);
    expect(a.changes.length).toBe(3);                     // fork_fallback, default_base, merge_clearance: never merge_repos
    expect(a.notes.join("\n")).toContain("worker.auto_enqueue left absent");
    expect((a.next.worker as any).repos).toBe("auto");
    const b = planConfig({}, "/s", SITE);
    expect(b.changes[0]).toBe("worker: new block");
    const done = planConfig(b.next, "/s", SITE);
    expect(done.changes).toEqual([]);
  });

  test("dumpLike keeps Python-style \\u escapes when the file uses them", () => {
    const old = '{\n  "a": "\\ud83d\\udc4d"\n}\n';
    expect(dumpLike({ a: "👍", b: 1 }, old)).toBe('{\n  "a": "\\ud83d\\udc4d",\n  "b": 1\n}\n');
    expect(dumpLike({ a: "é" }, '{\n  "a": "x"\n}\n')).toBe('{\n  "a": "é"\n}\n');
  });

  test("planConfig never adds to merge_repos, whatever the site file says", () => {
    const a = planConfig({ worker: { repos: "auto", merge_repos: ["example-drill"] } }, "/s", SITE);
    expect((a.next.worker as any).merge_repos).toEqual(["example-drill"]);
    const none = planConfig({ worker: { repos: "auto" } }, "/s", SITE);
    expect("merge_repos" in (none.next.worker as any)).toBe(false);
    expect(none.notes.join("\n")).toContain("worker.merge_repos is not changed by this tool");
    expect(planConfig({ worker: { repos: "auto" } }, "/s", {}).changes).toEqual([]);   // no site file: nothing added
  });

  test("loadSite reads the file named by SGA_DEPLOY_SITE or the default location, and tolerates a missing one", () => {
    expect(loadSite(path.join(root, "deploy.site.json")).target).toBe(TARGET);
    expect(loadSite(path.join(root, "absent.json"))).toEqual({});
  });

  test("workerSignerLine picks the worker's key, keyBlob ignores principals and options", () => {
    const rendered = '# Rendered\nw@x namespaces="git" ssh-ed25519 AAAAworker\nme@x ssh-ed25519 AAAAme\n';
    expect(workerSignerLine(rendered, "ssh-ed25519 AAAAme comment\n")).toBe("me@x ssh-ed25519 AAAAme");
    expect(workerSignerLine(rendered, "")).toBe('w@x namespaces="git" ssh-ed25519 AAAAworker');
    expect(workerSignerLine(rendered, "ssh-ed25519 AAAAnone")).toBeNull();
    expect(workerSignerLine("# nothing\n", "")).toBeNull();
    expect(keyBlob('a@b namespaces="git" ssh-ed25519 AAAA1')).toBe("ssh-ed25519 AAAA1");
  });

  test("simpleDiff shows only the changed lines with context", () => {
    const d = simpleDiff("a\nb\nc\n", "a\nb\nX\nc\n");
    expect(d).toContain("+X");
    expect(d).not.toContain("-b");
    expect(simpleDiff("same\n", "same\n")).toBe("");
  });
});
