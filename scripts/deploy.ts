#!/usr/bin/env bun
/**
 * Deploy a local branch (--target, default from deploy.site.json, else main) to the agent and
 * its worker (dry run unless --execute).
 *
 * TypeScript on bun, standard library and Bun APIs only (no package.json, no dependencies).
 * NEEDS `bun` ON PATH for the user running it: the agent user for phase A, the read user for phase B.
 * Tests: `bun test scripts/deploy.test.ts`.
 *
 * Two phases, one per Unix user. The script detects who runs it (`id -un`) and runs only that
 * user's phase, then says what the other user still has to run:
 *
 *   Phase A, as the agent user (log in as that user; umask is set to 002 here):
 *     A1 pre-flight    nothing in the dispatcher's tasks/running/; memory and load; the deployed
 *                      checkout is clean, the agent user can write it, and the target fast-forwards it
 *     A2 fast-forward  git merge --ff-only <target> in the deployed checkout (never reset/force)
 *     A3 install       ./install.sh (also seeds the shared config source when it does not exist)
 *     A4 config        the shared config source (2770, its group, git, files 0660);
 *                      adds the keys this branch needs when absent (worker.fork_fallback,
 *                      default_base, merge_clearance, from the untracked deploy.site.json; it never adds
 *                      to worker.merge_repos), shows the diff, commits it (git commit -s),
 *                      ./install.sh --apply-config, ./install.sh --check. worker.auto_enqueue is never
 *                      set (default false). working_days_licence is never guessed: the config does not
 *                      mark which groups are the owner's own, so a note says what to add by hand
 *     A5 gh-stack      gh extension install github/gh-stack, unless gh extension list shows it
 *     A5b signers      optional (asked; yes with --yes): the worker's key line from its rendered
 *                      ~/.signal-worker-ro/allowed_signers appended to the agent user's own git
 *                      gpg.ssh.allowedSignersFile (or ~/.config/git/allowed_signers, created and set),
 *                      so the agent's session reads worker commits as G; never removes a line
 *     A6 restart       restarts the dispatcher when it runs as the signal-worker user unit (starts
 *                      it when it is not running); a dispatcher in a terminal and the agent's
 *                      interactive session get printed manual steps. Runs
 *                      session/launch.sh --approve-prompt (you answer y/N) when needed
 *     A6b supervisor   ./install.sh --supervisor: the worker supervisor's user units
 *                      (signal-worker-supervisor.service + .timer, every minute; worker/supervisor.py
 *                      answers the agent's task.py dispatcher start|restart requests), timer enabled;
 *                      idempotent (re-renders the units, enable --now)
 *     A7 verify        task.py list, the dispatcher state, what to look for in worker.log; warns
 *                      (never fails) when the newest worker-branch commit in work_dir does not read G with the
 *                      worker's rendered allowed_signers
 *   Phase B, as the read user (only when one is configured):
 *     B1 safe.directory  git config --global --add safe.directory the shared config source
 *
 *   ./deploy.sh                    dry run: every check, and what each step would do
 *   ./deploy.sh --execute          do it, asking before each step that changes something
 *   ./deploy.sh --execute --yes    no questions (install.sh --apply-config gets --yes too; the
 *                                  first-prompt approval is always left to you)
 *   ./deploy.sh --verify-only      phase A: only A7 (e.g. after the manual restarts)
 *
 * Pre-B9 installs only (B9.12): once the persistent ~/.config/systemd/user/signal-worker.service exists
 * (SAS_SYSTEMD_USER_DIR), phase A refuses and points at worker-deploy, which deploys with a handover instead of
 * a drain. Phase B is unchanged.
 *
 * Every step is idempotent: a finished step is skipped (or safely repeated) on a re-run, so after
 * a failure, fix what it says and run the same command again. The first failing step stops the
 * run with its name and the fix. Nothing is rolled back or deleted; the previous SHA and a
 * `git reset --keep` rollback hint are printed.
 *
 * Each --execute run is logged (step names, results, SHAs; never file contents or command output,
 * so no config values or secrets) to <log dir>/YYYY-MM-DD-deploy-log.md, mode 664.
 * A dry run changes nothing and writes no log.
 *
 * Environment overrides (the repo's own, plus test hooks): SIGNAL_AGENT_HOME, SIGNAL_AGENT_DATA,
 * SAS_SRV_CONFIG, SAS_SRV_CONFIG_GROUP, SAS_WORK_DIR; SGA_DEPLOY_AGENT_USER (default: the current user),
 * SGA_DEPLOY_READ_USER (default: none), SGA_DEPLOY_SITE, SGA_DEPLOY_EXPECT_HOME, SGA_DEPLOY_LOG_DIR, SGA_DEPLOY_MEMINFO,
 * SGA_DEPLOY_LOADAVG, SGA_DEPLOY_STOP_TIMEOUT, SGA_DEPLOY_POLL_SECONDS; SW_RO_DIR and SW_CLAUDE_DIR
 * (as in worker/start.sh).
 */
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

// Site-local settings live in an untracked file, never in this repo: `deploy.site.json` next to the repo root
// (gitignored), or the file named by SGA_DEPLOY_SITE. Shape (all keys optional):
//   {"target": "<local branch>", "agent_user": "<unix user>", "read_user": "<unix user>",
//    "srv_config": "<dir>", "srv_group": "<group>", "work_dir": "<repos root>", "log_dir": "<dir>",
//    "worker_keys": {"fork_fallback": [...], "default_base": {...}, "merge_clearance": {...}},
//    "repo_names": ["<repo>", ...]}        // repos added to an explicit worker.repos map
// worker_keys are added only when the key is absent. worker.merge_repos is never added or appended by this tool,
// whatever the file says: widening who may merge is the owner's own edit; the tool only prints the suggestion.
export type Site = { target?: string; agent_user?: string; read_user?: string; srv_config?: string; srv_group?: string; work_dir?: string; log_dir?: string; worker_keys?: Record<string, unknown>; repo_names?: string[] };
export function loadSite(file?: string): Site {
  const p = file ?? (process.env.SGA_DEPLOY_SITE || path.join(path.dirname(path.dirname(fs.realpathSync(import.meta.path))), "deploy.site.json"));
  try {
    const o = JSON.parse(fs.readFileSync(p, "utf8"));
    return o && typeof o === "object" && !Array.isArray(o) ? (o as Site) : {};
  } catch {
    return {};
  }
}
const SITE = loadSite();
export const TARGET = SITE.target ?? "main";             // the default --target
const UNIT = "signal-worker";
const MIN_MEM_GIB = 2;

/** (key, value) pairs the site file adds to the worker block when the key is absent. Never merge_repos. */
export const workerKeys = (site: Site): [string, unknown][] => Object.entries(site.worker_keys ?? {}).filter(([k]) => k !== "merge_repos");
export const repoNames = (site: Site): string[] => site.repo_names ?? []; // added to an explicit worker.repos map
// The working-days licence block (scripts/licence.py: chats, days, hours, daily_cap; WD_DEFAULTS).
export const WD_DEFAULTS = { days: ["mon", "tue", "wed", "thu", "fri"], hours: "08:00-18:00", daily_cap: 12 };

const env = (name: string, dflt: string): string => {
  const v = process.env[name];
  return v === undefined || v === "" ? dflt : v;
};
const say = (msg = ""): void => {
  process.stdout.write(msg + "\n");
};
const indent = (text: string, pad = "    "): string =>
  text.split("\n").filter((l, i, a) => l !== "" || i < a.length - 1).map((l) => pad + l).join("\n");
const q = (s: string): string => (/^[\w@%+=:,./-]+$/.test(s) ? s : "'" + s.replace(/'/g, "'\\''") + "'");
const qj = (cmd: string[]): string => cmd.map(q).join(" ");

interface RunOpts { cwd?: string; interactive?: boolean; timeoutSec?: number; env?: Record<string, string | undefined> }

/** {code, out}. interactive: inherit the terminal (output not captured). A missing command is 127. */
export function run(cmd: string[], o: RunOpts = {}): { code: number; out: string } {
  const full = o.timeoutSec && Bun.which("timeout") ? ["timeout", String(o.timeoutSec), ...cmd] : cmd;
  if (!Bun.which(full[0], { PATH: (o.env ?? process.env).PATH ?? "" }) && !full[0].includes("/")) {
    return { code: 127, out: `${cmd[0]}: command not found` };
  }
  try {
    const p = Bun.spawnSync({
      cmd: full,
      cwd: o.cwd,
      env: (o.env ?? process.env) as Record<string, string>,
      stdin: o.interactive ? "inherit" : "ignore",
      stdout: o.interactive ? "inherit" : "pipe",
      stderr: o.interactive ? "inherit" : "pipe",
    });
    const out = o.interactive ? "" : (p.stdout?.toString() ?? "") + (p.stderr?.toString() ?? "");
    return { code: p.exitCode ?? 1, out: out.trim() };
  } catch (e) {
    return { code: 127, out: `${cmd[0]}: ${(e as Error).message}` };
  }
}

export class Failed extends Error {
  constructor(public why: string, public fix: string) {
    super(why);
  }
}
class Declined extends Error {}

/** One line from stdin, synchronously ("" at EOF). */
function readLine(): string {
  const buf = Buffer.alloc(1);
  let line = "";
  for (;;) {
    let n = 0;
    try {
      n = fs.readSync(0, buf, 0, 1, null);
    } catch {
      return line;
    }
    if (n === 0) return line;
    const ch = buf.toString("utf8", 0, n);
    if (ch === "\n") return line;
    line += ch;
  }
}

const exists = (p: string): boolean => fs.existsSync(p);
const isLink = (p: string): boolean => {
  try {
    return fs.lstatSync(p).isSymbolicLink();
  } catch {
    return false;
  }
};

/** The main checkout of the repo this file lives in, also from a linked worktree (read from the
 *  .git entry: no git call, so no safe.directory is needed for the worktree). */
export function defaultCheckout(): string {
  const root = path.dirname(path.dirname(fs.realpathSync(import.meta.path)));
  const dotgit = path.join(root, ".git");
  if (fs.statSync(dotgit, { throwIfNoEntry: false })?.isDirectory()) return root;
  let gitdir = "";
  try {
    gitdir = fs.readFileSync(dotgit, "utf8").trim().split("gitdir:")[1]?.trim() ?? "";
  } catch {
    throw new Error(`not in a git checkout: ${root} (pass --checkout)`);
  }
  const full = fs.realpathSync(path.resolve(root, gitdir));
  const i = full.indexOf("/.git/worktrees/");
  if (i < 0) throw new Error(`cannot work out the main checkout from ${dotgit} (pass --checkout)`);
  return full.slice(0, i);
}

interface Args {
  execute: boolean; yes: boolean; target: string; checkout?: string; verifyOnly: boolean;
  leaveWorkerStopped: boolean; help: boolean;
}

export function parseArgs(argv: string[]): Args {
  const a: Args = { execute: false, yes: false, target: TARGET, verifyOnly: false, leaveWorkerStopped: false, help: false };
  for (let i = 0; i < argv.length; i++) {
    const x = argv[i];
    if (x === "--execute") a.execute = true;
    else if (x === "--yes" || x === "-y") a.yes = true;
    else if (x === "--verify-only") a.verifyOnly = true;
    else if (x === "--leave-worker-stopped") a.leaveWorkerStopped = true;
    else if (x === "--target" || x === "--checkout") {
      const v = argv[++i];
      if (!v) throw new Failed(`${x} needs a value`, "see --help");
      if (x === "--target") a.target = v;
      else a.checkout = v;
    } else if (x === "-h" || x === "--help") a.help = true;
    else throw new Failed(`unknown option ${x}`, "see --help");
  }
  return a;
}

export class Ctx {
  execute: boolean; yes: boolean; home: string; checkout: string; target: string;
  agentHome: string; data: string; runningDir: string; workerLog: string; srv: string;
  srvGroup: string; work_dir: string; logDir: string; logLines: string[] = []; manual: string[] = [];
  prev: string | null = null; branch = "";

  constructor(public a: Args, public user: string) {
    this.execute = a.execute;
    this.yes = a.yes;
    this.home = process.env.HOME || os.homedir();
    this.checkout = fs.realpathSync(a.checkout ?? defaultCheckout());
    this.target = a.target;
    this.agentHome = env("SIGNAL_AGENT_HOME", path.join(this.home, ".signal-agent")).replace(/\/+$/, "");
    this.data = env("SIGNAL_AGENT_DATA", this.agentHome + "-data");
    this.runningDir = path.join(this.data, "tasks", "running");
    this.workerLog = path.join(this.data, "worker.log");
    const gid = run(["id", "-gn"]);                    // neutral defaults; a site file or the env overrides them
    this.srv = env("SAS_SRV_CONFIG", SITE.srv_config ?? path.join(os.homedir(), ".signal-agent-config")).replace(/\/+$/, "");
    this.srvGroup = env("SAS_SRV_CONFIG_GROUP", SITE.srv_group ?? (gid.code === 0 ? gid.out.trim() : "users"));
    this.work_dir = env("SAS_WORK_DIR", SITE.work_dir ?? path.join(os.homedir(), "worker-repos")).replace(/\/+$/, "");
    this.logDir = env("SGA_DEPLOY_LOG_DIR", SITE.log_dir ?? os.homedir());
  }

  git(...args: string[]) {
    return run(["git", "-C", this.checkout, ...args]);
  }
  srvGit(...args: string[]) {
    return run(["git", "-C", this.srv, "-c", "safe.directory=" + this.srv, ...args]);
  }
  log(line: string) {
    this.logLines.push(line);
  }
  confirm(question: string): void {
    if (this.yes) return;
    process.stdout.write(`  ? ${question} [y/N] `);
    const ans = readLine().trim().toLowerCase();
    if (ans === "y" || ans === "yes") return;
    throw new Declined(question);
  }
  /** An optional step: dry run prints it (false); --yes does it; otherwise ask, and a "no" skips only
   *  this step (false) instead of stopping the run. */
  offer(what: string): boolean {
    if (!this.execute) {
      say("  would (optional): " + what);
      return false;
    }
    if (this.yes) return true;
    process.stdout.write(`  ? ${what} (optional; no skips just this) [y/N] `);
    const ans = readLine().trim().toLowerCase();
    return ans === "y" || ans === "yes";
  }
  /** Dry run: print what would happen, false. Execute: ask, true. */
  act(what: string): boolean {
    if (!this.execute) {
      say("  would: " + what);
      return false;
    }
    this.confirm(what);
    return true;
  }
}

// ---- phase A ------------------------------------------------------------------------------------

export function runningTasks(ctx: Ctx): string[] {
  try {
    return fs.readdirSync(ctx.runningDir).filter((n) => !n.startsWith(".")).sort();
  } catch {
    return [];
  }
}

function machineLoad(): { lines: string[]; problems: string[] } {
  const lines: string[] = [];
  const problems: string[] = [];
  for (const cmd of [["free", "-h"], ["uptime"]]) {
    const r = run(cmd);
    lines.push(r.code === 0 ? r.out : `${cmd.join(" ")}: ${r.out}`);
  }
  const n = os.cpus().length || 1;
  lines.push(`nproc: ${n}`);
  try {
    const m = fs.readFileSync(env("SGA_DEPLOY_MEMINFO", "/proc/meminfo"), "utf8").match(/^MemAvailable:\s+(\d+)/m);
    if (!m) throw new Error("no MemAvailable line");
    const gib = Number(m[1]) / 1048576;
    if (gib < MIN_MEM_GIB) problems.push(`MemAvailable ${gib.toFixed(1)} GiB is under ${MIN_MEM_GIB} GiB`);
  } catch (e) {
    problems.push(`cannot read MemAvailable: ${(e as Error).message}`);
  }
  try {
    const l1 = parseFloat(fs.readFileSync(env("SGA_DEPLOY_LOADAVG", "/proc/loadavg"), "utf8").split(/\s+/)[0]);
    if (Number.isNaN(l1)) throw new Error("unparsable");
    if (l1 > 2 * n) problems.push(`1-minute load ${l1.toFixed(1)} is far above nproc ${n}`);
  } catch (e) {
    problems.push(`cannot read the load average: ${(e as Error).message}`);
  }
  return { lines, problems };
}

/** Directories in the checkout (and reflog files) the current user cannot write. git writes through
 *  lock files and renames, so directory write access is what a fast-forward needs. GNU find's
 *  -writable/-executable use access(2), so ACLs count (Bun's fs.accessSync ignores the mode). */
export function unwritable(checkout: string): string[] {
  const r = run(["find", checkout, "(", "-path", path.join(checkout, ".claude"), "-o", "-path",
    path.join(checkout, ".git", "worktrees"), ")", "-prune", "-o", "(", "-type", "d", "(", "!", "-writable", "-o",
    "!", "-executable", ")", ")", "-print", "-o", "(", "-type", "f", "-path", path.join(checkout, ".git", "logs") + "/*",
    "!", "-writable", ")", "-print"]);
  const bad = r.out.split("\n").filter((l) => l && !l.startsWith("find: "));
  if (r.code && !bad.length) bad.push(`(find failed: ${r.out.split("\n")[0]})`);
  return bad;
}

const fixPermsCmd = (p: string): string =>
  `as the owner of ${q(p)}: chgrp -R <shared group> ${q(p)} && chmod -R g+rwX ${q(p)} && ` +
  `find ${q(p)} -type d -exec chmod g+s {} +`;

/** done: the target is already in HEAD; ff: it fast-forwards; no: diverged or missing. */
function ffState(ctx: Ctx): { state: "done" | "ff" | "no"; head: string | null; tgt: string | null } {
  const h = ctx.git("rev-parse", "HEAD");
  const t = ctx.git("rev-parse", "--verify", "-q", "refs/heads/" + ctx.target);
  if (h.code || t.code) return { state: "no", head: h.code ? null : h.out, tgt: null };
  if (ctx.git("merge-base", "--is-ancestor", t.out, h.out).code === 0) return { state: "done", head: h.out, tgt: t.out };
  if (ctx.git("merge-base", "--is-ancestor", h.out, t.out).code === 0) return { state: "ff", head: h.out, tgt: t.out };
  return { state: "no", head: h.out, tgt: t.out };
}

function stepPreflight(ctx: Ctx): void {
  const busy = runningTasks(ctx);
  if (busy.length) {
    throw new Failed(`worker task(s) running in ${ctx.runningDir}: ${busy.join(", ")}`,
      `wait until ${path.join(ctx.agentHome, "task.py")} status shows nothing running (or cancel them: ` +
      "task.py cancel <id>), then re-run");
  }
  say(`  [ok] nothing in ${ctx.runningDir}`);
  const { lines, problems } = machineLoad();
  say(indent(lines.join("\n")));
  if (problems.length) throw new Failed("machine under strain: " + problems.join("; "), "wait for it to ease, then re-run");
  say("  [ok] machine load");

  const top = ctx.git("rev-parse", "--show-toplevel");
  if (top.code) {
    if (/dubious ownership|safe\.directory/.test(top.out)) {
      throw new Failed(`git refuses ${ctx.checkout} (owned by another user)`,
        `as ${ctx.user}: git config --global --add safe.directory ${q(ctx.checkout)}`);
    }
    throw new Failed(`${ctx.checkout} is not a usable git checkout: ${top.out}`, "pass --checkout PATH");
  }
  const br = ctx.git("symbolic-ref", "--short", "-q", "HEAD");
  if (br.code) throw new Failed(`${ctx.checkout} is on a detached HEAD`, "check out the deployed branch there");
  ctx.branch = br.out;
  const st = ctx.git("status", "--porcelain", "--untracked-files=no");
  if (st.code || st.out) {
    throw new Failed(`${ctx.checkout} has uncommitted changes to tracked files:\n${indent(st.out)}`,
      `commit or stash them there (they are not part of ${ctx.target}), then re-run`);
  }
  say(`  [ok] ${ctx.checkout} is clean, on ${ctx.branch}`);
  const { state, head, tgt } = ffState(ctx);
  if (!tgt) throw new Failed(`no local branch ${ctx.target}`, "check --target");
  if (state === "no") {
    throw new Failed(`${ctx.target} does not fast-forward ${ctx.branch} (they have diverged)`,
      `rebase ${ctx.target} onto ${ctx.branch} in its worktree, then re-run (this script never resets)`);
  }
  say("  [ok] " + (state === "done" ? `${ctx.branch} already contains ${ctx.target}`
    : `${ctx.target} fast-forwards ${ctx.branch} (${head!.slice(0, 8)} -> ${tgt.slice(0, 8)})`));
  const bad = unwritable(ctx.checkout);
  if (bad.length) {
    throw new Failed(`${ctx.user} cannot write ${bad.length} path(s) in the checkout, e.g. ${bad.slice(0, 5).join(", ")}`,
      fixPermsCmd(ctx.checkout));
  }
  say(`  [ok] ${ctx.user} can write the checkout`);
  ctx.log(`A1 pre-flight: ok (${ctx.branch} at ${head!.slice(0, 12)}, target ${ctx.target} at ${tgt.slice(0, 12)})`);
}

function stepFastForward(ctx: Ctx): void {
  const { state, head, tgt } = ffState(ctx);
  ctx.prev = head;
  if (state === "done") {
    say(`  [skip] ${ctx.branch} already contains ${ctx.target} (${head!.slice(0, 12)})`);
    ctx.log(`A2 fast-forward: already done (${head!.slice(0, 12)})`);
    return;
  }
  const commits = ctx.git("log", "--oneline", `${head}..${tgt}`).out.split("\n").filter(Boolean);
  say(`  ${commits.length} commit(s) to deploy, ${head!.slice(0, 12)} -> ${tgt!.slice(0, 12)}:`);
  say(indent(commits.slice(0, 30).join("\n") + (commits.length > 30 ? "\n..." : "")));
  const cmd = ["git", "-C", ctx.checkout, "merge", "--ff-only", ctx.target];
  if (!ctx.act(qj(cmd))) return;
  const r = run(cmd);
  if (r.code) throw new Failed("git merge --ff-only failed:\n" + indent(r.out), "see the git message above; re-run when fixed");
  say(`  [done] ${ctx.branch} is now at ${tgt!.slice(0, 12)}`);
  ctx.log(`A2 fast-forward: ${ctx.branch} ${head!.slice(0, 12)} -> ${tgt!.slice(0, 12)}`);
}

function stepInstall(ctx: Ctx): void {
  if (!ctx.act(`cd ${q(ctx.checkout)} && ./install.sh`)) return;
  const r = run(["bash", path.join(ctx.checkout, "install.sh")], { cwd: ctx.checkout });
  say(indent(r.out));
  if (r.code) throw new Failed(`./install.sh exited ${r.code}`, "fix what install.sh reported above, then re-run");
  ctx.log("A3 install: ./install.sh ok");
}

// -- A4: config

type Json = Record<string, unknown>;
const clone = <T>(v: T): T => JSON.parse(JSON.stringify(v));
const same = (a: unknown, b: unknown): boolean => JSON.stringify(a) === JSON.stringify(b);

/** The working-days licence block (top level). Never added automatically: config.json "groups" maps
 *  names to group ids and marks none of them as the owner's own (a configured group can be a team chat
 *  with other people in it), and the licence would let the agent post there without an @mention, so the
 *  chats are never guessed. When the block is absent, a note says exactly what to add. */
function planLicence(next: Json, notes: string[]): void {
  if ("working_days_licence" in next) {
    notes.push("working_days_licence is already set; left as is");
    return;
  }
  const groups = next.groups && typeof next.groups === "object" ? Object.keys(next.groups as Json) : [];
  notes.push("working_days_licence not added: config.json does not say which of its groups " +
    `(${groups.length ? groups.join(", ") : "none"}) are the owner's own chats. The owner, to enable it, add at the ` +
    `top level, naming only your own chats: "working_days_licence": ${JSON.stringify({ chats: ["<group name>"], ...WD_DEFAULTS })} ` +
    "(it stays off until your DM \"working days licence on\")");
}

/** The keys this branch needs, added only when absent. */
export function planConfig(cfg: Json, work_dir: string, site: Site = SITE): { next: Json; changes: string[]; notes: string[] } {
  const next = clone(cfg);
  const changes: string[] = [];
  const notes: string[] = [];
  if (next.worker === undefined) {
    next.worker = {};
    changes.push("worker: new block");
  }
  const w = next.worker as Json;
  if (w === null || typeof w !== "object" || Array.isArray(w)) {
    return { next: cfg, changes: [], notes: ["worker is not an object; left as is (fix it by hand)"] };
  }
  for (const [key, value] of workerKeys(site)) {
    if (!(key in w)) {
      w[key] = clone(value);
      changes.push(`worker.${key} = ${JSON.stringify(value)}`);
    } else if (!same(w[key], value)) {
      notes.push(`worker.${key} is already set (${JSON.stringify(w[key])}); left as is (this deploy suggests ${JSON.stringify(value)})`);
    }
  }
  if (!("auto_enqueue" in w)) notes.push("worker.auto_enqueue left absent (default false); not added");
  const repos = w.repos ?? "auto";
  if (repos && typeof repos === "object" && !Array.isArray(repos)) {
    for (const name of repoNames(site)) {
      if (!(name in (repos as Json))) {
        (repos as Json)[name] = `${work_dir}/${name}`;
        changes.push(`worker.repos.${name} = ${work_dir}/${name}`);
      }
    }
  } else {
    notes.push(`worker.repos is ${JSON.stringify(repos)}: repos under the repos root are found automatically`);
  }
  if (site.worker_keys?.merge_repos !== undefined && !same((w as Json).merge_repos, site.worker_keys.merge_repos)) {
    notes.push(`worker.merge_repos is not changed by this tool (the site file suggests ${JSON.stringify(site.worker_keys.merge_repos)}; ` +
      "each needs a worker.merge_clearance rule and worker.level merge or higher: add it yourself if you want it)");
  }
  planLicence(next, notes);
  return { next, changes, notes };
}

const asciiJson = (v: unknown): string =>
  JSON.stringify(v, null, 2).replace(/[^\x00-\x7f]/g, (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"));

/** Serialise like the existing file (indent 2; \u escapes as Python's json.dump writes them, or not). */
export function dumpLike(cfg: unknown, oldText: string): string {
  let old: unknown;
  try {
    old = JSON.parse(oldText);
  } catch {
    return asciiJson(cfg) + "\n";
  }
  if (JSON.stringify(old, null, 2) + "\n" === oldText) return JSON.stringify(cfg, null, 2) + "\n";
  return asciiJson(cfg) + "\n";
}

/** A minimal unified-style diff (changed region with 3 lines of context): enough to review a few keys. */
export function simpleDiff(a: string, b: string): string {
  const x = a.split("\n");
  const y = b.split("\n");
  let s = 0;
  while (s < x.length && s < y.length && x[s] === y[s]) s++;
  let ex = x.length;
  let ey = y.length;
  while (ex > s && ey > s && x[ex - 1] === y[ey - 1]) {
    ex--;
    ey--;
  }
  if (s === x.length && s === y.length) return "";
  const c0 = Math.max(0, s - 3);
  const out = ["--- a/config.json", "+++ b/config.json", `@@ -${c0 + 1} +${c0 + 1} @@`];
  for (let i = c0; i < s; i++) out.push(" " + x[i]);
  for (let i = s; i < ex; i++) out.push("-" + x[i]);
  for (let i = s; i < ey; i++) out.push("+" + y[i]);
  for (let i = ex; i < Math.min(x.length, ex + 3); i++) out.push(" " + x[i]);
  return out.join("\n");
}

function groupId(name: string): number | null {
  const r = run(["getent", "group", name]);
  if (r.code) return null;
  const gid = Number(r.out.split(":")[2]);
  return Number.isFinite(gid) ? gid : null;
}

function srvSetup(ctx: Ctx): { fixes: [string, () => void][]; fatal: string[] } {
  const fixes: [string, () => void][] = [];
  const fatal: string[] = [];
  const d = ctx.srv;
  if (isLink(d) || isLink(path.dirname(d))) return { fixes, fatal: [`${d} (or its parent) is a symlink`] };
  const gid = groupId(ctx.srvGroup);
  if (gid === null) return { fixes, fatal: [`no group ${ctx.srvGroup}`] };
  const me = process.geteuid!();
  const st = fs.statSync(d);
  const mode = st.mode & 0o7777;
  if (st.gid !== gid) {
    if (st.uid === me) fixes.push([`group of ${d} is not ${ctx.srvGroup}`, () => fs.chownSync(d, -1, gid)]);
    else fatal.push(`group of ${d} is not ${ctx.srvGroup} (its owner must chgrp it)`);
  }
  if (mode !== 0o2770) {
    if (st.uid === me) fixes.push([`mode of ${d} is ${mode.toString(8)}, want 2770`, () => fs.chmodSync(d, 0o2770)]);
    else fatal.push(`mode of ${d} is ${mode.toString(8)}, want 2770 (its owner must chmod it)`);
  }
  for (const name of ["config.json", "README.md"]) {
    const p = path.join(d, name);
    if (!exists(p)) {
      if (name === "config.json") fatal.push(`no ${p}`);
      continue;
    }
    const s = fs.statSync(p);
    const m = s.mode & 0o7777;
    if (m !== 0o660) {
      if (s.uid === me) fixes.push([`mode of ${p} is ${m.toString(8)}, want 0660`, () => fs.chmodSync(p, 0o660)]);
      else fatal.push(`mode of ${p} is ${m.toString(8)}, want 0660 (its owner must chmod it)`);
    }
  }
  if (!fs.statSync(path.join(d, ".git"), { throwIfNoEntry: false })?.isDirectory()) fatal.push(`${d} is not a git repo`);
  return { fixes, fatal };
}

function stepConfig(ctx: Ctx): void {
  const src = path.join(ctx.srv, "config.json");
  const installed = path.join(ctx.agentHome, "config.json");
  let base = src;
  if (!exists(src)) {
    if (ctx.execute) {
      throw new Failed(`no shared config source ${src} after ./install.sh`,
        `check that ${ctx.user} can create ${ctx.srv} (its parent must be group-writable by ${ctx.srvGroup}), then re-run; ` +
        "install.sh seeds it (session/srvconfig.sh srv_seed)");
    }
    say(`  ${ctx.srv} does not exist yet; ./install.sh (A3) seeds it from ${installed}`);
    base = installed;
  } else {
    const { fixes, fatal } = srvSetup(ctx);
    if (fatal.length) {
      throw new Failed(`${ctx.srv} is not set up as intended: ${fatal.join("; ")}`,
        `see session/srv-config.README.md (2770, group ${ctx.srvGroup}, git repo, files 0660), then re-run`);
    }
    for (const [desc, fn] of fixes) {
      say("  [fix] " + desc);
      if (ctx.act("correct it")) {
        fn();
        ctx.log("A4 config: fixed " + desc);
      }
    }
    if (!fixes.length) say(`  [ok] ${ctx.srv}: 2770, group ${ctx.srvGroup}, git repo, files 0660`);
    const dirty = ctx.srvGit("status", "--porcelain");
    if (dirty.code || dirty.out) {
      throw new Failed(`${ctx.srv} has uncommitted changes (or git fails there):\n${indent(dirty.out)}`,
        `commit them (git -C ${ctx.srv} commit -s) or revert them, then re-run`);
    }
  }
  let oldText: string;
  let cfg: Json;
  try {
    oldText = fs.readFileSync(base, "utf8");
  } catch {
    say(`  ${base} does not exist yet either; ./install.sh creates it`);
    return;
  }
  try {
    cfg = JSON.parse(oldText);
  } catch (e) {
    throw new Failed(`${base} is not valid JSON: ${(e as Error).message}`, "fix it, commit, then re-run");
  }
  const { next, changes, notes } = planConfig(cfg, ctx.work_dir);
  for (const n of notes) say("  [note] " + n);
  if (changes.length) {
    const newText = dumpLike(next, oldText);
    say(`  Keys to add to ${src}:`);
    say(indent(changes.join("\n")));
    for (const c of changes.filter((x) => x.includes(" += "))) say("  [note] adding to an existing list: " + c);
    say(indent(simpleDiff(oldText, newText)));
    if (ctx.act(`write these keys to ${src} and commit (git commit -s)`)) commitConfig(ctx, src, newText, changes);
  } else {
    say(`  [skip] the worker keys are already in ${base}`);
    ctx.log("A4 config: keys already present");
  }

  const yesFlag = ctx.yes ? " --yes" : "";
  if (!ctx.execute) {
    say(`  would: cd ${q(ctx.checkout)} && ./install.sh --apply-config${yesFlag}  (when the installed copy differs)`);
    say(`  would: cd ${q(ctx.checkout)} && ./install.sh --check`);
    return;
  }
  let identical = false;
  try {
    identical = fs.readFileSync(src).equals(fs.readFileSync(installed));
  } catch {}
  const head = ctx.srvGit("rev-parse", "HEAD").out;
  let applied = "";
  try {
    applied = fs.readFileSync(path.join(ctx.agentHome, "config.applied"), "utf8").split("\n")[0].split(/\s+/).pop() ?? "";
  } catch {}
  if (identical && applied === head) {
    say(`  [skip] the installed copy already is commit ${head.slice(0, 12)}`);
    ctx.log(`A4 config: installed copy already at ${head.slice(0, 12)}`);
  } else {
    say(`  running: ./install.sh --apply-config${yesFlag}  (it shows the diff and asks)`);
    const r = run(["bash", path.join(ctx.checkout, "install.sh"), "--apply-config", ...(ctx.yes ? ["--yes"] : [])],
      { cwd: ctx.checkout, interactive: true });
    if (r.code) throw new Failed(`./install.sh --apply-config exited ${r.code}`, "fix what it reported (or answer y), then re-run");
    ctx.log(`A4 config: ./install.sh --apply-config applied ${head.slice(0, 12)}`);
  }
  const chk = run(["bash", path.join(ctx.checkout, "install.sh"), "--check"], { cwd: ctx.checkout });
  say(indent(chk.out));
  if (chk.code) throw new Failed("./install.sh --check failed", `fix ${src} as reported above, commit, then re-run`);
  ctx.log("A4 config: ./install.sh --check ok");
}

function commitConfig(ctx: Ctx, src: string, newText: string, changes: string[]): void {
  const tmp = path.join(ctx.srv, `.config.json.${process.pid}`);
  fs.writeFileSync(tmp, newText, { mode: 0o660 });
  fs.chmodSync(tmp, 0o660);
  fs.renameSync(tmp, src);
  const signed = /^(true|yes|on|1)$/i.test(ctx.srvGit("config", "--get", "commit.gpgsign").out.trim());
  const msg = `Deploy ${ctx.target}: add worker settings\n\n${changes.map((c) => "- " + c).join("\n")}`;
  const e: Record<string, string | undefined> = { ...process.env };
  const host = os.hostname();
  if (!ctx.srvGit("config", "user.name").out) {
    e.GIT_AUTHOR_NAME ??= ctx.user;
    e.GIT_COMMITTER_NAME ??= ctx.user;
  }
  if (!ctx.srvGit("config", "user.email").out) {
    e.GIT_AUTHOR_EMAIL ??= `${ctx.user}@${host}`;
    e.GIT_COMMITTER_EMAIL ??= `${ctx.user}@${host}`;
  }
  const git = ["git", "-C", ctx.srv, "-c", "safe.directory=" + ctx.srv];
  for (const cmd of [[...git, "add", "config.json"], [...git, "commit", "-q", "-s", "-m", msg]]) {
    const r = run(cmd, { env: e });
    if (r.code) {
      throw new Failed(`git ${cmd[5]} failed:\n${indent(r.out)}`,
        `config.json is written but not committed: fix the git problem, then git -C ${ctx.srv} commit -s -am ` +
        "'Add worker settings' and re-run");
    }
  }
  const head = ctx.srvGit("rev-parse", "HEAD").out;
  // Sign-off everywhere (2026-11-29): the commit must carry its Signed-off-by: line (and, with
  // commit.gpgsign, a signature), or the deploy stops here.
  const trailers = ctx.srvGit("log", "-1", "--format=%(trailers:key=Signed-off-by,valueonly)", "HEAD").out.trim();
  if (!trailers) {
    throw new Failed(`the config commit ${head.slice(0, 12)} has no Signed-off-by: line`,
      `amend it: git -C ${ctx.srv} commit --amend --no-edit -s, then re-run`);
  }
  if (signed && ctx.srvGit("log", "-1", "--format=%G?", "HEAD").out.trim() === "N") {
    throw new Failed(`the config commit ${head.slice(0, 12)} is not signed although commit.gpgsign is on`,
      `fix signing for ${ctx.user}, then git -C ${ctx.srv} commit --amend --no-edit -s -S and re-run`);
  }
  const how = signed ? "signed (commit.gpgsign) and signed off"
    : `signed off only: ${ctx.user} has no commit.gpgsign, so it is not cryptographically signed`;
  say(`  [done] committed ${head.slice(0, 12)} (${how})`);
  ctx.log(`A4 config: committed ${head.slice(0, 12)} to ${ctx.srv} (${signed ? "signed" : "signed off, unsigned"}); ` +
    `added ${changes.map((c) => c.split(/ \+?= /)[0]).join(", ")}`);
}

function stepGhStack(ctx: Ctx): void {
  const l = run(["gh", "extension", "list"]);
  if (l.code === 127) throw new Failed(`gh is not installed for ${ctx.user}`, "install the GitHub CLI, then re-run");
  if (l.code) throw new Failed("gh extension list failed:\n" + indent(l.out), `fix gh for ${ctx.user} (gh auth status), then re-run`);
  if (l.out.includes("gh-stack")) {
    say("  [skip] the gh stack extension is installed");
    ctx.log("A5 gh-stack: already installed");
    return;
  }
  const cmd = ["gh", "extension", "install", "github/gh-stack"];
  if (!ctx.act(qj(cmd))) return;
  const r = run(cmd, { timeoutSec: 300 });
  say(indent(r.out));
  if (r.code) throw new Failed("gh extension install github/gh-stack failed", "see above (network? gh auth?), then re-run");
  ctx.log("A5 gh-stack: installed");
}

// -- A5b: the worker's signing key in the agent user's own allowed signers

const workerRoDir = (ctx: Ctx): string => env("SW_RO_DIR", path.join(ctx.home, ".signal-worker-ro"));
const workerClaudeDir = (ctx: Ctx): string => env("SW_CLAUDE_DIR", path.join(ctx.home, ".claude-signal-worker"));
const renderedSigners = (ctx: Ctx): string => path.join(workerRoDir(ctx), "allowed_signers");
const tilde = (p: string, home: string): string => (p === "~" || p.startsWith("~/") ? home + p.slice(1) : p);

/** "<type> <base64>" of an allowed_signers or .pub line ("" when it holds no key). */
export function keyBlob(line: string): string {
  const m = line.match(/(?:^|\s)((?:ssh-|ecdsa-|sk-)\S+)\s+([A-Za-z0-9+/=]+)/);
  return m ? `${m[1]} ${m[2]}` : "";
}

/** The worker's entry in its rendered allowed_signers (worker/start.sh): the line holding the key of
 *  signing_key.pub when that is readable, else the first entry (start.sh writes the worker's own first). */
export function workerSignerLine(rendered: string, pub: string): string | null {
  const lines = rendered.split("\n").map((l) => l.trim()).filter((l) => l && !l.startsWith("#") && keyBlob(l));
  const blob = keyBlob(pub);
  return (blob ? lines.find((l) => keyBlob(l) === blob) : lines[0]) ?? null;
}

/** Optional: the agent user's own git (the agent's session) reads the worker's commits as G, not U. Adds the worker's
 *  line to the agent user's gpg.ssh.allowedSignersFile (or creates ~/.config/git/allowed_signers and names it);
 *  appends only, never removes or rewrites a line. */
function stepSigners(ctx: Ctx): void {
  const rendered = renderedSigners(ctx);
  let text = "";
  try {
    text = fs.readFileSync(rendered, "utf8");
  } catch {
    say(`  [skip] no ${rendered} (worker/start.sh renders it when the worker has a signing key); re-run after A6`);
    ctx.log("A5b signers: no rendered allowed_signers; skipped");
    return;
  }
  let pub = "";
  try {
    pub = fs.readFileSync(path.join(workerClaudeDir(ctx), "signing_key.pub"), "utf8");
  } catch {}
  const line = workerSignerLine(text, pub);
  if (!line) {
    say(`  [skip] ${rendered} holds no key of the worker's`);
    ctx.log("A5b signers: no worker key in the rendered file; skipped");
    return;
  }
  const cur = run(["git", "config", "--global", "--get", "gpg.ssh.allowedSignersFile"]);
  const configured = cur.code === 0 ? cur.out.trim() : "";
  const file = configured ? path.resolve(ctx.home, tilde(configured, ctx.home)) : path.join(ctx.home, ".config", "git", "allowed_signers");
  let have = "";
  try {
    have = fs.readFileSync(file, "utf8");
  } catch {}
  const blob = keyBlob(line);
  const listed = have.split("\n").some((l) => !l.trim().startsWith("#") && keyBlob(l) === blob);
  if (listed && configured) {
    say(`  [skip] ${file} (the agent user's gpg.ssh.allowedSignersFile) already lists the worker's key`);
    ctx.log("A5b signers: already listed");
    return;
  }
  const what = [listed ? "" : `append the worker's key line to ${file}${have || exists(file) ? "" : " (new file)"}`,
    configured ? "" : `git config --global gpg.ssh.allowedSignersFile ${q(file)}`].filter(Boolean).join("; then ");
  say(`  worker key: ${line.split(/\s+/).slice(0, 2).join(" ")}...`);
  if (!ctx.offer(what)) {
    if (ctx.execute) {
      say("  [skip] not wanted: the agent's own git keeps reading the worker's commits as U");
      ctx.log("A5b signers: declined");
    }
    return;
  }
  try {
    if (!listed) {
      if (isLink(file)) throw new Error(`${file} is a symlink; not written`);
      fs.mkdirSync(path.dirname(file), { recursive: true });
      const sep = have && !have.endsWith("\n") ? "\n" : "";
      fs.appendFileSync(file, sep + line + "\n", { mode: 0o644 });
    }
    if (!configured) {
      const r = run(["git", "config", "--global", "gpg.ssh.allowedSignersFile", file]);
      if (r.code) throw new Error("git config failed: " + r.out);
    }
  } catch (e) {
    say(`  WARNING: ${(e as Error).message}`);
    ctx.manual.push(`Optional: add the worker's key to your git allowed signers by hand: ${what}`);
    ctx.log("A5b signers: failed (left as a manual step)");
    return;
  }
  say("  [done] " + what);
  ctx.log(`A5b signers: ${listed ? "" : "appended the worker's key; "}${configured ? "" : "set gpg.ssh.allowedSignersFile"}`);
}

/** The branch prefix the worker uses: scripts/branchprefix.py's default, and config.json worker.branch_prefix. */
export const DEFAULT_BRANCH_PREFIX = "worker/";
const BRANCH_PREFIX_OK = /^[a-z][a-z0-9-]{0,23}\/$/;

/** worker.branch_prefix from the installed config.json when it is a valid prefix, else the default. */
export function configuredBranchPrefix(agentHome: string): string {
  try {
    const cfg = JSON.parse(fs.readFileSync(path.join(agentHome, "config.json"), "utf8"));
    const v = cfg?.worker?.branch_prefix;
    if (typeof v === "string" && BRANCH_PREFIX_OK.test(v)) return v;
  } catch {
    // no readable config: the default
  }
  return DEFAULT_BRANCH_PREFIX;
}

/** The most recent worker branch tip (local or remote-tracking) across the repos in work_dir, or null. */
export function latestWkCommit(work_dir: string, prefix: string = DEFAULT_BRANCH_PREFIX): { repo: string; ref: string; sha: string } | null {
  let names: string[] = [];
  try {
    names = fs.readdirSync(work_dir).filter((n) => !n.startsWith("."));
  } catch {
    return null;
  }
  let best: { repo: string; ref: string; sha: string; t: number } | null = null;
  for (const n of names) {
    const repo = path.join(work_dir, n);
    if (isLink(repo) || !exists(path.join(repo, ".git"))) continue;
    const r = run(["git", "-C", repo, "-c", "safe.directory=" + repo, "for-each-ref", "--sort=-committerdate",
      "--format=%(committerdate:unix) %(objectname) %(refname)", "refs/heads/" + prefix, "refs/remotes/"], { timeoutSec: 30 });
    if (r.code) continue;
    for (const l of r.out.split("\n")) {
      const [t, sha, ref] = l.split(" ");
      if (!ref || !(ref.startsWith("refs/heads/" + prefix) || new RegExp("^refs/remotes/[^/]+/" + prefix).test(ref))) continue;
      if (!best || Number(t) > best.t) best = { repo, ref, sha, t: Number(t) };
      break;                                           // sorted newest first: one per repo
    }
  }
  return best && { repo: best.repo, ref: best.ref, sha: best.sha };
}

/** A7, warn only: a recent worker commit reads G with the worker's rendered allowed_signers. */
function checkWorkerSignature(ctx: Ctx): void {
  const signers = renderedSigners(ctx);
  if (!exists(signers)) {
    say(`  [note] no ${signers}: the worker signature check is skipped`);
    return;
  }
  const prefix = configuredBranchPrefix(ctx.agentHome);
  const c = latestWkCommit(ctx.work_dir, prefix);
  if (!c) {
    say(`  [note] no ${prefix} branch in ${ctx.work_dir}: the worker signature check is skipped`);
    return;
  }
  const r = run(["git", "-C", c.repo, "-c", "safe.directory=" + c.repo, "-c", "gpg.ssh.allowedSignersFile=" + signers,
    "log", "-1", "--format=%G?", c.sha], { timeoutSec: 30 });
  const g = r.code ? "?" : r.out.trim().split("\n").pop() ?? "?";
  const where = `${path.basename(c.repo)} ${c.ref.replace(/^refs\/(heads|remotes)\//, "")} ${c.sha.slice(0, 12)}`;
  if (g === "G") {
    say(`  [ok] the latest worker commit (${where}) reads G with ${signers}`);
    ctx.log("A7 verify: latest worker-branch commit reads G");
  } else {
    say(`  WARNING: the latest worker commit (${where}) reads ${g}, not G, with ${signers} ` +
      "(an older commit from before the signing fix, or the worker's key is missing there: check worker/start.sh's output)");
    ctx.log(`A7 verify: WARNING latest worker-branch commit reads ${g}`);
  }
}

// -- A6: restart

function pgrep(ctx: Ctx, pattern: string): number[] {
  const r = run(["pgrep", "-a", "-u", ctx.user, "-f", pattern]);
  if (r.code) return [];
  return r.out.split("\n").map((l) => Number(l.split(" ")[0])).filter((p) => p > 0 && p !== process.pid);
}

const unitState = (): string => run(["systemctl", "--user", "is-active", UNIT], { timeoutSec: 30 }).out.trim().split("\n").pop() || "";
// "active" only: a unit that is still shutting down ("deactivating") is not a running dispatcher, but it is not gone either.
const unitActive = (): boolean => unitState() === "active";
// Gone means nothing left to wait for: not active, activating, deactivating or reloading.
const unitGone = (): boolean => !["active", "activating", "deactivating", "reloading", "refreshing"].includes(unitState());

function dispatcherState(ctx: Ctx): { state: "systemd" | "terminal" | "stopped"; pids: number[] } {
  const pids = pgrep(ctx, "worker/dispatch\\.py");
  // still shutting down counts as the unit (not a terminal dispatcher), so a re-run waits for it instead of giving up
  if (!unitGone()) return { state: "systemd", pids };
  return { state: pids.length ? "terminal" : "stopped", pids };
}

const sessionSteps = (ctx: Ctx): string[] => [
  "  the agent's session is an interactive claude in its own terminal; this script does not drive it. There:",
  "    1. Ask the agent to bring ~/.signal-agent-data/HANDOFF.md up to date; wait until it has.",
  "    2. Type /exit.",
  "    3. Run: signal-agent-start   (re-renders its settings from the deployed checkout)",
  `    4. Then: ${q(path.join(ctx.checkout, "deploy.sh"))} --verify-only`,
];

function sleepSec(s: number): void {
  Bun.sleepSync(Math.max(1, Math.round(s * 1000)));
}

function stepRestart(ctx: Ctx): void {
  const startSh = path.join(ctx.checkout, "worker", "start.sh");
  const { state, pids } = dispatcherState(ctx);
  say(`  dispatcher: ${state}${pids.length ? ` (pid ${pids.join(", ")})` : ""}`);
  const busy = runningTasks(ctx);
  if (busy.length && state !== "stopped") {
    throw new Failed(`a worker task started meanwhile: ${busy.join(", ")}`,
      "wait for it to finish (task.py status), then re-run; earlier steps are skipped or repeated safely");
  }
  if (state === "terminal") {
    say("  [manual] the dispatcher runs in a terminal: this script will not stop it");
    ctx.manual.push(`Dispatcher: in its terminal, Ctrl-C it (nothing is running), then run ${startSh} ` +
      `(or ${startSh} --systemd to run it as the signal-worker user unit)`);
    ctx.log("A6 restart: dispatcher in a terminal, left for a manual restart");
  } else if (state === "systemd" || !ctx.a.leaveWorkerStopped) {
    const timeout = Number(env("SGA_DEPLOY_STOP_TIMEOUT", "600"));
    const what = state === "systemd"
      ? `systemctl --user stop ${UNIT}; wait up to ${timeout}s for it to stop; ${startSh} --systemd`
      : `${startSh} --systemd   (the dispatcher is not running)`;
    if (ctx.act(what)) {
      if (state === "systemd") {
        run(["systemctl", "--user", "stop", "--no-block", UNIT], { timeoutSec: 30 });
        const deadline = Date.now() + timeout * 1000;
        while (!unitGone() && Date.now() < deadline) sleepSec(Number(env("SGA_DEPLOY_POLL_SECONDS", "3")));
        if (!unitGone()) {
          throw new Failed(`${UNIT} did not stop in time`,
            `check systemctl --user status ${UNIT} (a job may be wrapping up); re-run once it has stopped`);
        }
      }
      // A unit that ended in "failed" keeps its name until reset; systemd-run would then refuse the same unit name.
      run(["systemctl", "--user", "reset-failed", UNIT], { timeoutSec: 30 });
      const r = run(["bash", startSh, "--systemd"], { cwd: ctx.checkout, timeoutSec: 300 });
      say(indent(r.out));
      if (r.code) throw new Failed(`worker/start.sh --systemd exited ${r.code}`, "fix what it reported, then re-run");
      ctx.log(`A6 restart: dispatcher ${state === "systemd" ? "restarted" : "started"} via worker/start.sh --systemd`);
    }
  } else {
    say("  [skip] the dispatcher is not running (--leave-worker-stopped)");
    ctx.manual.push(`Start the dispatcher when you want it: ${startSh} --systemd`);
  }

  const launch = path.join(ctx.checkout, "session", "launch.sh");
  const dry = run(["bash", launch, "--dry-run"], { cwd: ctx.checkout, timeoutSec: 120 });
  if (dry.out.includes("first prompt: approved")) {
    say("  [skip] the agent's first prompt is already approved");
  } else if (!ctx.execute) {
    say(`  would: ${launch} --approve-prompt   (you review the prompt and answer y/N)`);
  } else if (process.stdin.isTTY) {
    say(`  running: ${launch} --approve-prompt   (review it; your answer, not --yes, decides)`);
    const r = run(["bash", launch, "--approve-prompt"], { cwd: ctx.checkout, interactive: true });
    if (r.code) throw new Failed("the first prompt was not approved", `run ${launch} --approve-prompt, then re-run`);
    ctx.log("A6 restart: first prompt approved");
  } else {
    ctx.manual.push(`Approve the agent's first prompt (no terminal here to ask): ${launch} --approve-prompt`);
  }
  ctx.manual.push(...sessionSteps(ctx));
  if (ctx.execute) ctx.log("A6 restart: the agent's session left for a manual restart (HANDOFF, /exit, signal-agent-start)");
}

// -- A6b: the worker supervisor (2026-11-29, local/worker-status)

function stepSupervisor(ctx: Ctx): void {
  if (!ctx.act(`cd ${q(ctx.checkout)} && ./install.sh --supervisor   (the worker supervisor's timer, every minute)`)) return;
  const r = run(["bash", path.join(ctx.checkout, "install.sh"), "--supervisor"], { cwd: ctx.checkout });
  say(indent(r.out));
  if (r.code) {
    throw new Failed(`./install.sh --supervisor exited ${r.code}`,
      "fix what it reported (systemctl --user must reach the agent user's user manager), then re-run");
  }
  ctx.log("A6b supervisor: ./install.sh --supervisor ok (signal-worker-supervisor.timer enabled)");
}

function stepVerify(ctx: Ctx): void {
  const taskPy = path.join(ctx.agentHome, "task.py");
  if (!ctx.execute) {
    say(`  would: ${taskPy} list; check the dispatcher is running`);
  } else {
    const r = run([taskPy, "list"], { timeoutSec: 120 });
    say(indent(r.out));
    if (r.code) throw new Failed(`task.py list exited ${r.code}`, `see above; check ${ctx.workerLog}`);
    const { state } = dispatcherState(ctx);
    say("  dispatcher: " + state);
    if (state === "stopped" && !ctx.a.leaveWorkerStopped) {
      ctx.manual.push(`The dispatcher is not running: start it (${ctx.checkout}/worker/start.sh --systemd)`);
    }
    ctx.log(`A7 verify: task.py list ok; dispatcher ${state}`);
  }
  checkWorkerSignature(ctx);
  const log = q(ctx.workerLog);
  say("  In the dispatch log, check:");
  say(`    tail -n 50 ${log}      (a fresh start line, no errors)`);
  say(`    grep -E '"event": "(MERGE|cleanup-deferred|retry-scheduled)' ${log} | tail`);
  say("    Send one --merge order for a repo NOT on worker.merge_repos: it must be refused (a MERGE... refusal).");
}

// ---- phase B --------------------------------------------------------------------------------------

function stepSafeDirectory(ctx: Ctx): void {
  const r = run(["git", "config", "--global", "--get-all", "safe.directory"]);
  const have = r.code === 0 ? r.out.split("\n") : [];
  if (have.includes(ctx.srv) || have.includes("*")) {
    say(`  [skip] safe.directory already lists ${ctx.srv}`);
    ctx.log("B1 safe.directory: already set");
    return;
  }
  const cmd = ["git", "config", "--global", "--add", "safe.directory", ctx.srv];
  if (!ctx.act(qj(cmd))) return;
  const w = run(cmd);
  if (w.code) throw new Failed("git config failed: " + w.out, "run it by hand: " + qj(cmd));
  say("  [done]");
  ctx.log("B1 safe.directory: added " + ctx.srv);
}

type Step = [string, string, (c: Ctx) => void];
const PHASE_A: Step[] = [["A1", "pre-flight", stepPreflight], ["A2", "fast-forward", stepFastForward],
  ["A3", "install", stepInstall], ["A4", "config", stepConfig], ["A5", "gh-stack", stepGhStack],
  ["A5b", "signers", stepSigners], ["A6", "restart", stepRestart], ["A6b", "supervisor", stepSupervisor],
  ["A7", "verify", stepVerify]];
const PHASE_B: Step[] = [["B1", "safe.directory", stepSafeDirectory]];

// ---- main ---------------------------------------------------------------------------------------

function writeLog(ctx: Ctx, phase: string, result: string): void {
  if (!ctx.execute) return;
  const now = new Date();
  const pad = (n: number) => String(n).padStart(2, "0");
  const day = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
  const p = path.join(ctx.logDir, `${day}-worker-deploy-log.md`);
  try {
    const fresh = !exists(p);
    let text = fresh ? `# Deploy log, ${day}\n\nWritten by scripts/deploy.ts (step results only; no config values, no command output).\n` : "";
    text += `\n## ${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())} phase ${phase} by ${ctx.user}, target ${ctx.target}\n\n`;
    text += [...ctx.logLines, "result: " + result].map((l) => `- ${l}\n`).join("");
    fs.appendFileSync(p, text);
    if (fresh) fs.chmodSync(p, 0o664);
    say("Logged to " + p);
  } catch (e) {
    say(`WARNING: could not write the log ${p}: ${(e as Error).message}`);
  }
}

function passwdHome(user: string): string | null {
  const r = run(["getent", "passwd", user]);
  return r.code ? null : r.out.split(":")[5] ?? null;
}

/** B9.12: the persistent signal-worker.service exists (the bootstrap wrote it): the release layout is installed,
 *  the same test as the supervisor's Paths.b9() and `worker/start.sh --systemd`. null when it does not. */
export function b9UnitFile(home: string): string | null {
  const dir = env("SAS_SYSTEMD_USER_DIR", path.join(home, ".config", "systemd", "user"));
  const unit = path.join(dir, `${UNIT}.service`);
  return fs.existsSync(unit) ? unit : null;
}

export function main(argv: string[]): number {
  let a: Args;
  try {
    a = parseArgs(argv);
  } catch (e) {
    say(`error: ${(e as Error).message}`);
    return 2;
  }
  if (a.help) {
    const src = fs.readFileSync(import.meta.path, "utf8");
    say(src.slice(src.indexOf("/**") + 3, src.indexOf("*/")).replace(/^ \* ?/gm, "").trim());
    return 0;
  }
  process.umask(0o002);
  const id = run(["id", "-un"]);
  const me = id.code === 0 ? id.out.trim() : os.userInfo().username;
  const agentUser = env("SGA_DEPLOY_AGENT_USER", SITE.agent_user ?? me);   // no personal default: the current user
  const readUser = env("SGA_DEPLOY_READ_USER", SITE.read_user ?? "");        // empty: there is no phase B
  const here = q(path.join(path.dirname(path.dirname(fs.realpathSync(import.meta.path))), "deploy.sh"));
  if (me !== agentUser && (readUser === "" || me !== readUser)) {
    say(`REFUSED: you are ${me}. Run phase A as ${agentUser} (log in as ${agentUser}, e.g. su - ${agentUser}) ` +
      `and phase B as ${readUser}:\n  ${here}`);
    return 2;
  }
  let ctx: Ctx;
  try {
    ctx = new Ctx(a, me);
  } catch (e) {
    say(`error: ${(e as Error).message}`);
    return 2;
  }
  let phase: string;
  let steps: Step[];
  let other: string;
  if (me === agentUser) {
    const want = env("SGA_DEPLOY_EXPECT_HOME", passwdHome(me) ?? ctx.home);
    if (path.resolve(ctx.home) !== path.resolve(want)) {
      say(`REFUSED: HOME is ${ctx.home}, not ${me}'s home ${want}. Use a login shell (su - ${me}).`);
      return 2;
    }
    // B9.12: on a B9 install this path is retired: it would fast-forward the checkout and restart the dispatcher
    // with a drain, bypassing the release layout and the handover. Refuse and point at worker-deploy.
    const b9 = b9UnitFile(ctx.home);
    if (b9) {
      const workeracct = q(path.join(path.dirname(path.dirname(fs.realpathSync(import.meta.path))), "worker-deploy"));
      say(`REFUSED: deploy.sh (scripts/deploy.ts) is retired on this install: ${b9} exists (the release layout, B9).`);
      say(`  Deploy with worker-deploy instead, as ${agentUser}:`);
      say(`    ${workeracct} <ref>                 # dry run: the gates, nothing changed`);
      say(`    ${workeracct} <ref> --execute       # build, gates, handover, probation`);
      say(`    ${workeracct} --config --execute    # a config change (replaces install.sh --apply-config)`);
      say("  docs/OPERATING.md \"Deploying with worker-deploy\" is the runbook.");
      return 2;
    }
    phase = "A";
    steps = PHASE_A;
    other = `Then, as ${readUser}: ${here} --execute   (phase B: safe.directory for the config repo)`;
    if (a.verifyOnly) {
      steps = PHASE_A.filter((s) => s[0] === "A7");
      ctx.execute = true; // read-only step: nothing to dry-run
    }
  } else {
    if (a.verifyOnly) {
      say(`REFUSED: --verify-only is phase A; run it as ${agentUser}.`);
      return 2;
    }
    phase = "B";
    steps = PHASE_B;
    other = `Phase A (the deploy itself) runs as ${agentUser}: log in as ${agentUser} (e.g. su - ${agentUser}), then ${here} --execute`;
  }

  say(`${ctx.execute ? "EXECUTE" : "DRY RUN (nothing changes; --execute to act)"}: phase ${phase} as ${me}: ` +
    `deploy ${ctx.target} to ${ctx.checkout}`);
  let result = "complete";
  let code = 0;
  let cur: Step = steps[0];
  try {
    for (const s of steps) {
      cur = s;
      say();
      say(`[${s[0]}] ${s[1]}`);
      s[2](ctx);
    }
  } catch (e) {
    const [key, name] = cur;
    say();
    if (e instanceof Failed) {
      say(`STOPPED at step ${key} (${name}): ${e.why}`);
      say("Fix: " + e.fix);
      say("Then run the same command again: finished steps are skipped or repeated safely.");
      ctx.log(`${key} ${name}: FAILED: ${e.why.split("\n")[0]}`);
      result = `stopped at ${key} ${name}`;
    } else if (e instanceof Declined) {
      say(`STOPPED at step ${key} (${name}): not confirmed. Nothing more was done; re-run to continue.`);
      ctx.log(`${key} ${name}: not confirmed`);
      result = `declined at ${key} ${name}`;
    } else {
      say(`STOPPED at step ${key} (${name}): unexpected error: ${(e as Error).stack ?? e}`);
      ctx.log(`${key} ${name}: unexpected error: ${(e as Error).message}`);
      result = `error at ${key} ${name}`;
    }
    code = 1;
  }
  if (ctx.prev && ctx.execute && phase === "A") {
    say();
    say(`Rollback (never done automatically): cd ${q(ctx.checkout)} && git reset --keep ${ctx.prev.slice(0, 12)} && ` +
      "./install.sh, then restart the dispatcher and the session the same way.");
  }
  if (ctx.manual.length && code === 0) {
    say();
    say("Still to do by hand:");
    for (const m of ctx.manual) say(m.startsWith("  ") ? m : "  - " + m);
  }
  say();
  if (code === 0) {
    say(`RESULT: phase ${phase} ${ctx.execute ? "done" : "dry run finished"}.`);
    say(other);
  } else {
    say(`RESULT: phase ${phase} ${result}.`);
  }
  writeLog(ctx, phase, result);
  return code;
}

if (import.meta.main) process.exit(main(process.argv.slice(2)));
