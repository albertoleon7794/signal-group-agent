"""Harness round 3a, the publishing hook (worker/hooks/block-publish.py):
  - never rebase or force-push a branch with an open PR (the dispatcher's word, or a GitHub lookup
    that fails closed), including the bypasses through git pull and -c config;
  - gh pr edit --base and gh pr close only as the dispatcher allows, only on the task's own PR,
    never --delete-branch;
  - read-only GraphQL queries, inline or from a file; mutations stay blocked;
  - the Agent tool without isolation;
  - the Actions log hosts in the default allowlist."""
import importlib.util, json, os, subprocess, sys

from common import SCRIPTS
from test_worker_settings import hook
from worker_common import WorkerHome


class Rig(WorkerHome):
    def setUp(self):
        super().setUp()
        self.wt = os.path.join(self.work_dir, ".wk-worktrees", "wallet", "T1")
        self.git("-C", self.repo, "worktree", "add", "-q", "-b", "worker/T1-x", self.wt)
        self.gh = os.path.join(self.bindir, "gh")
        self.no_pr()
        self.task = dict(branch="worker/T1-x", remote="origin", pr="7", gh=self.gh, repo="acme/wallet")

    def no_pr(self):
        self.gh_responses(("pr list --head worker/T1-x --state open", "0", 0), ("pr view 12", {"headRefName": "worker/T1-x"}, 0))

    def h(self, cmd, **over):
        return hook(cmd, cwd=self.wt, allow_push=True, **dict(self.task, **over))


class NoRewriteWithOpenPR(Rig):
    REWRITES = ["git rebase origin/main", "git rebase -i --autosquash HEAD~3", "git pull --rebase",
                "git pull -r origin main", "git pull --rebase=merges", "git pull -qr", "git -c pull.rebase=true pull",
                "git -c branch.worker/T1-x.rebase=interactive pull", "git push --force-with-lease",
                "git push --force-with-lease=worker/T1-x", "git push --force-if-includes --force-with-lease",
                "env GIT_SEQUENCE_EDITOR=true git rebase -i HEAD~2", "bash -c 'git rebase main'",
                "nice git -C . rebase main", "git pull", "git pull --ff-only origin main",
                "git -c pull.rebase=false pull", "GIT_CONFIG_PARAMETERS=\"'pull.rebase'='true'\" git pull",
                "git -c include.path=/tmp/x pull", "git pull --no-rebase --rebase"]

    # Sign-off everywhere (2026-11-29): these are refused before the open-PR check, by the rule against
    # -c pull.*/branch.* on a pull and against replacing the harness's GIT_CONFIG_* environment.
    REFUSED_FIRST = {"git -c pull.rebase=true pull": "-c pull.* or branch.*",
                     "git -c branch.worker/T1-x.rebase=interactive pull": "-c pull.* or branch.*",
                     "git -c pull.rebase=false pull": "-c pull.* or branch.*",
                     "GIT_CONFIG_PARAMETERS=\"'pull.rebase'='true'\" git pull": "GIT_CONFIG_PARAMETERS"}

    def test_dispatcher_says_open_pr(self):
        for cmd in self.REWRITES:
            with self.subTest(cmd=cmd):
                self.assertIn(self.REFUSED_FIRST.get(cmd, "has an open pull request"), self.h(cmd, open_pr="1") or "", cmd)

    def test_lookup_finds_an_open_pr(self):
        self.gh_responses(("pr list --head worker/T1-x --state open", "1", 0))
        for cmd in ("git rebase origin/main", "git push --force-with-lease", "git pull --rebase"):
            with self.subTest(cmd=cmd):
                self.assertIn("has an open pull request", self.h(cmd, pr="") or "", cmd)
        args = [c["args"] for c in self.gh_calls()]
        self.assertIn(["pr", "list", "--head", "worker/T1-x", "--state", "open", "--json", "number", "--jq", "length",
                       "--repo", "acme/wallet"], args)

    def test_lookup_failure_counts_as_open(self):
        self.gh_responses()                                # gh answers nothing: exit 1
        self.assertIn("has an open pull request", self.h("git rebase origin/main", pr="") or "")
        self.assertIn("has an open pull request", self.h("git push --force-with-lease", pr="") or "")

    def test_no_pr_yet_allows_tidying(self):
        for cmd in ("git rebase -S --signoff --autosquash origin/main", "git push --force-with-lease"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd, pr=""), cmd)
        # Sign-off everywhere: without -S --signoff, or as a rebasing pull, it is refused even with no PR.
        self.assertIn("--signoff", self.h("git rebase --autosquash origin/main", pr="") or "")
        self.assertIn("--ff-only", self.h("git pull --rebase", pr="") or "")

    def test_merging_is_always_fine(self):
        for cmd in ("git merge --no-ff -S --signoff origin/main", "git pull --no-rebase --ff-only",
                    "git rebase --abort", "git push", "git fetch origin"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.h(cmd, open_pr="1"), cmd)
        # Sign-off everywhere (2026-11-29): a merging pull writes a merge commit without a sign-off, so a pull
        # is --ff-only only, and a merge needs -S --signoff.
        for cmd in ("git pull --no-rebase", "git pull --rebase=false", "git -c pull.rebase=true pull --no-rebase",
                    "git merge --no-ff origin/main"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.h(cmd, open_pr="1"), cmd)

    def test_without_allow_push_no_lookup(self):
        self.assertIsNone(hook("git rebase -S --signoff origin/main", cwd=self.wt, allow_push=False, branch="worker/T1-x",
                               gh=self.gh))
        self.assertEqual(self.gh_calls(), [])


class RetargetAndClose(Rig):
    def test_retarget_only_to_the_allowed_base_on_the_tasks_pr(self):
        self.assertIsNone(self.h("gh pr edit 7 --base develop", allow_base="develop"))
        self.assertIsNone(self.h("gh pr edit 7 --base=develop", allow_base="develop"))
        self.assertIsNone(self.h("gh pr edit 7 -B develop -R acme/wallet", allow_base="develop"))
        for cmd, over, why in (
                ("gh pr edit 7 --base main", {"allow_base": "develop"}, "only to the branch an approved work order"),
                ("gh pr edit 7 --base develop", {}, "none for this task"),
                ("gh pr edit 7 -Bdevelop", {"allow_base": "develop"}, "is blocked"),
                ("gh pr edit 7 --base develop --base main", {"allow_base": "develop"}, "--base main"),
                ("gh pr edit 12 --base develop", {"allow_base": "develop"}, "only on this task's own PR"),
                ("gh pr edit 12 --base develop", {"allow_base": "develop", "pr": ""}, "the task names none"),
                ("gh api -X PATCH repos/acme/wallet/pulls/7 -f base=develop", {"allow_base": "develop"}, "mutating"),
                ("gh pr edit 7 --base develop -R other/repo", {"allow_base": "develop"}, "this task's repository")):
            with self.subTest(cmd=cmd, over=over):
                self.assertIn(why, self.h(cmd, **over) or "", cmd)

    def test_close_only_when_allowed_and_never_deleting_the_branch(self):
        self.assertIsNone(self.h("gh pr close 7", allow_close="1"))
        self.assertIsNone(self.h("gh pr close 7 --comment 'Superseded by #9'", allow_close="1"))
        for cmd, over, why in (
                ("gh pr close 7", {}, "only a work order that says --close"),
                ("gh pr close 7 --delete-branch", {"allow_close": "1"}, "--delete-branch is always blocked"),
                ("gh pr close 7 -d", {"allow_close": "1"}, "--delete-branch is always blocked"),
                ("gh pr close --delete-branch=true 7", {"allow_close": "1"}, "--delete-branch is always blocked"),
                ("gh pr close 12", {"allow_close": "1"}, "only on this task's own PR"),
                ("gh pr close 7 8", {"allow_close": "1"}, "exactly one PR"),
                ("gh pr reopen 7", {"allow_close": "1"}, "changes GitHub"),
                ("gh api -X PATCH repos/acme/wallet/pulls/7 -f state=closed", {"allow_close": "1"}, "mutating"),
                ("gh pr close 7 -c 'Generated with Claude Code'", {"allow_close": "1"}, "tool-credit")):
            with self.subTest(cmd=cmd, over=over):
                self.assertIn(why, self.h(cmd, **over) or "", cmd)
        self.assertIsNotNone(hook("gh pr close 7", cwd=self.wt, allow_push=False, allow_close="1", **self.task))


class GraphQL(Rig):
    QUERY = ("query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, name: $name) { "
             "pullRequest(number: $number) { reviewThreads(first: 50) { nodes { id isResolved comments(first: 20) { "
             "nodes { databaseId body } } } } } } }")

    def test_read_only_queries_are_allowed(self):
        with open(os.path.join(self.wt, "threads.graphql"), "w") as fh:
            fh.write(self.QUERY)
        for cmd in (f"gh api graphql -f query='{self.QUERY}' -F owner=acme -F name=wallet -F number=7",
                    "gh api graphql -F query=@threads.graphql -F owner=acme -F name=wallet -F number=7",
                    "gh api graphql --paginate -F query=@threads.graphql -f owner=acme --jq .data",
                    f"gh api graphql -F query=@{self.wt}/threads.graphql -F number=7"):
            with self.subTest(cmd=cmd[:60]):
                self.assertIsNone(self.h(cmd), cmd)

    def test_mutations_stay_blocked(self):
        with open(os.path.join(self.wt, "m.graphql"), "w") as fh:
            fh.write("mutation { resolveReviewThread(input: {threadId: \"x\"}) { thread { id } } }")
        with open(os.path.join(self.wt, "body.json"), "w") as fh:
            fh.write('{"query": "query { viewer { login } }"}')
        for cmd in ("gh api graphql -f query='mutation { addComment(input: {}) { clientMutationId } }'",
                    "gh api graphql -F query=@missing.graphql",
                    "gh api graphql -F query=@-", "gh api graphql --input body.json",
                    "gh api graphql -f query='Mutation { x }'", "gh api graphql -F query=@/dev/stdin"):
            with self.subTest(cmd=cmd):
                self.assertIn("mutating", self.h(cmd) or "", cmd)

    def test_resolving_an_unknown_thread_stays_blocked(self):
        with open(os.path.join(self.wt, "m.graphql"), "w") as fh:
            fh.write("mutation { resolveReviewThread(input: {threadId: \"x\"}) { thread { id } } }")
        self.assertIn("could not be read", self.h("gh api graphql -F query=@m.graphql") or "")

    def test_reply_in_thread_with_a_graphql_database_id(self):
        # The thread's first comment's databaseId (from the query above) is the REST reply target.
        self.assertIsNone(self.h("gh api -X POST repos/acme/wallet/pulls/7/comments/2547012345/replies "
                                 "-f body='Renamed in abc123.'"))
        self.assertIn("mutating", self.h("gh api -X POST repos/acme/wallet/pulls/7/comments/PRRC_kwDOabc/replies "
                                         "-f body=x") or "")


class AgentTool(Rig):
    def agent(self, tool_input, tool="Agent"):
        env = dict(os.environ, SW_ALLOW_PUSH="1")
        hook_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "worker", "hooks",
                                 "block-publish.py")
        r = subprocess.run([sys.executable, "-B", hook_path], input=json.dumps({"tool_name": tool,
                                                                                 "tool_input": tool_input}),
                           env=env, capture_output=True, text=True, timeout=30)
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"] if r.stdout.strip() else None

    def test_sub_agents_without_isolation(self):
        self.assertIsNone(self.agent({"description": "review", "prompt": "review the diff"}))
        self.assertIsNone(self.agent({"description": "x", "prompt": "y", "subagent_type": "general-purpose"}, "Task"))
        for iso in ("worktree", "remote"):
            with self.subTest(iso=iso):
                self.assertIn("without isolation", self.agent({"prompt": "y", "isolation": iso}) or "")

    def test_settings_allow_the_agent_tool_and_hook_it(self):
        self.render()
        s = self.settings()
        self.assertIn("Agent", s["permissions"]["allow"])
        m = [x["matcher"] for x in s["hooks"]["PreToolUse"] if any("block-publish.py" in h["command"]
                                                                  for h in x["hooks"])]
        self.assertEqual(m, ["^(Bash|Monitor|Agent|Task)$"])


class ActionsLogHosts(WorkerHome):
    def test_default_allowlist_has_the_actions_log_hosts_but_not_all_of_azure(self):
        sys.path.insert(0, SCRIPTS)
        spec = importlib.util.spec_from_file_location("wc_hosts", os.path.join(SCRIPTS, "workercfg.py"))
        wc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wc)
        d = wc.DEFAULT_DOMAINS
        for host in ("*.actions.githubusercontent.com", "productionresultssa0.blob.core.windows.net",
                     "productionresultssa31.blob.core.windows.net", "productionresultssa199.blob.core.windows.net"):
            self.assertIn(host, d)
        self.assertNotIn("*.blob.core.windows.net", d)
        self.assertNotIn("*.core.windows.net", d)
        self.assertTrue(all(wc.DOMAIN.match(x) for x in d))
        self.render()
        self.assertIn("productionresultssa31.blob.core.windows.net",
                      self.settings()["sandbox"]["network"]["allowedDomains"])
