"""The deterministic sign-off check before rework, and the host-side repair (plan items A-49, A-50).

Plain code, no model: every commit in <base>..<head> of a pull request is read on the host and sorted:
  - own: authored by the worker identity (its email). It must carry the worker's own Signed-off-by:
    trailer and a good signature (%G? == G against the worker's allowed_signers). A commit GitHub
    committed (web-flow, committer noreply@github.com: its stack auto-rebase of our commits) is signed by
    GitHub, so only its trailer is checked;
  - skipped: a merge commit GitHub made (web-flow) for someone else (an "Update branch" click): GitHub
    signs it and it can't carry our trailer;
  - foreign: any other author's commit (a suggestion applied on GitHub, a collaborator's push). It is
    reported, never re-signed: rewriting it would replace its author's signature and sign it off in
    The owner's name.
Commits already on the base are not in <base>..<head>, so they are never checked or rewritten.

An own commit's message is checked too (harness 1130, B2; worker/hooks/msgcheck.py): no '#' comment lines
or Conflicts: block, no line starting with a git header word, its Signed-off-by: in the final trailer block,
and no sign-off for anyone but its author or the worker.

The check fails when an own commit fails. The repair (repair(), D3: the same-tree repair now covers bad
messages too) rewrites base..<head> with git commit-tree, oldest first: each commit that fails, and each
whose parent was rewritten, is made again with the SAME tree, its parents remapped to the rewritten ones,
its author and author date kept, the worker as committer, a fixed message (msgcheck.repair_message(), only
when the message is at fault) and the worker's signature. A commit that passes and whose parents did not
change keeps its sha. Unlike a rebase, this recreates a conflicted merge exactly (its tree is reused, not
merged again). The result is kept only when its tree equals the old head's tree and the check then passes.
It refuses when any skipped or foreign commit is in the range. The caller pushes it with a lease pinned to
the old head, at most once per head.

dco_only() is the classification the dispatcher reports (assumption A-signoff-1): the check fails, every
failing CI check is a DCO or signature check by name (or CI is otherwise green), and nothing else (no
unresolved review comments, no other upkeep reason) wants a pass."""
import os, re, sys, tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "hooks"))
import msgcheck  # noqa: E402  (pure: the commit-message rules, shared with the hooks)

WEB_FLOW_EMAILS = {"noreply@github.com"}
DCO_CHECK = re.compile(r"dco|sign", re.I)
FMT = "%H%x1f%P%x1f%G?%x1f%an%x1f%ae%x1f%ce%x1f%B%x1e"
SIG_WHY = {"N": "unsigned", "B": "bad signature", "U": "signed by a key not in the worker's allowed_signers",
           "X": "expired signature", "Y": "signed by an expired key", "R": "signed by a revoked key",
           "E": "signature can't be checked"}
REWRITE_FMT = "%H%x1f%P%x1f%T%x1f%an%x1f%ae%x1f%ad%x1f%B%x1e"


class Refused(Exception):
    """The repair is refused; str() is the reason for the report."""


def email_of(ident):
    m = re.search(r"<([^<>\s]+@[^<>\s]+)>\s*$", ident or "")
    return m.group(1).lower() if m else ""


def has_signoff(body, email):
    """Whether the message has a Signed-off-by: trailer for `email`."""
    return any(email_of(m.group(1)) == email for m in re.finditer(r"^Signed-off-by:[ \t]*(.+?)[ \t]*$", body or "",
                                                                   re.M | re.I))


def commits(run, base, head):
    """The commits in base..head (newest first) as dicts. `run(*git args)` returns git's stdout."""
    out = []
    for rec in run("log", "--format=" + FMT, f"{base}..{head}").split("\x1e"):
        f = rec.strip("\n").split("\x1f")
        if len(f) < 7:
            continue
        out.append({"sha": f[0], "parents": f[1].split(), "sig": f[2], "author": f"{f[3]} <{f[4]}>",
                    "author_email": f[4].lower(), "committer_email": f[5].lower(), "body": f[6]})
    return out


def classify(cs, worker_email, require_signed=True):
    """{"own_ok", "own_bad", "skipped", "foreign"}: lists of (sha, why); "message": the shas of own commits
    whose message is at fault (a subset of own_bad)."""
    res = {"own_ok": [], "own_bad": [], "skipped": [], "foreign": [], "message": []}
    for c in cs:
        web = c["committer_email"] in WEB_FLOW_EMAILS
        if worker_email and c["author_email"] == worker_email:
            why = [] if has_signoff(c["body"], worker_email) else ["no Signed-off-by: for the worker"]
            msg = msgcheck.problems(c["body"], worker_email, [c["author_email"]])
            if msg:
                why += msg
                res["message"].append(c["sha"])
            if require_signed and not web and c["sig"] != "G":
                why.append(SIG_WHY.get(c["sig"], f"%G? {c['sig']}"))
            res["own_bad" if why else "own_ok"].append((c["sha"], "; ".join(why) or "ok"))
        elif web and len(c["parents"]) > 1:
            res["skipped"].append((c["sha"], f"a merge commit GitHub made (web-flow) for {c['author']}"))
        else:
            res["foreign"].append((c["sha"], f"by {c['author']}, not the worker: reported, never re-signed"))
    return res


def check(run, base, head, worker_email, require_signed=True):
    return classify(commits(run, base, head), worker_email, require_signed)


def failed(res):
    return bool(res["own_bad"])


def message_faults(res):
    """Whether any failing own commit fails on its message (the repair is then reported as MESSAGE REPAIRED)."""
    return bool(res.get("message"))


def report(res, limit=8):
    """The check's findings, one line per commit that is not plainly fine."""
    lines = []
    for key, label in (("own_bad", "fails"), ("foreign", "other author"), ("skipped", "skipped")):
        for sha, why in res[key][:limit]:
            lines.append(f"- {sha[:12]} {label}: {why}")
        if len(res[key]) > limit:
            lines.append(f"- ... and {len(res[key]) - limit} more ({label})")
    return "\n".join(lines) or "- every commit carries the worker's Signed-off-by: and a good signature"


def failing_checks(checks):
    """The names of the failing CI checks in a gh pr checks list (bucket or state "fail")."""
    out = []
    for c in checks or []:
        if isinstance(c, dict) and str(c.get("bucket") or c.get("state") or "").lower() in ("fail", "failure"):
            out.append(str(c.get("name") or "?"))
    return out


def dco_only(res, checks, unresolved=0, other_reasons=()):
    """(True, why) when a failure is DCO-only: (1) the deterministic check fails on at least one commit,
    (2) every failing CI check is a DCO or signature check by name (/dco|sign/i), or CI is otherwise
    green, (3) there are no unresolved review comments and no other upkeep reason. Else (False, why)."""
    if not failed(res):
        return False, "the sign-off check passes"
    other_ci = [n for n in failing_checks(checks) if not DCO_CHECK.search(n)]
    why = []
    if other_ci:
        why.append("CI check(s) other than DCO/signature fail: " + ", ".join(other_ci[:5]))
    if unresolved:
        why.append(f"{unresolved} unresolved review item(s)")
    why += [str(r) for r in other_reasons if r]
    return (not why), ("DCO-only" if not why else "; ".join(why))


def repair(run, base, head, ident, key, signers, require_signed=True, tmp_parent=None):
    """Rewrite base..<head> with the same trees (see the module docstring). Returns the new head sha;
    raises Refused. `run(*args, cwd=None, check=True, env=None)` returns a CompletedProcess-like object
    (returncode, stdout, stderr) and runs git on the repository that holds both commits. Nothing is
    checked out: the commits are written with git commit-tree."""
    email = email_of(ident)
    if not email:
        raise Refused("no worker identity (git user.name and user.email) to sign off with")
    if not (key and os.path.isfile(key) and not os.path.islink(key)):
        raise Refused("no worker signing key to re-sign with")
    if require_signed and not (signers and os.path.isfile(signers)):
        raise Refused("no worker allowed_signers file to check the new signatures against")
    signers_conf = ["-c", "gpg.ssh.allowedSignersFile=" + signers] if signers else []
    res = check(lambda *a: run(*signers_conf, *a).stdout, base, head, email, require_signed)
    if res["foreign"] or res["skipped"]:
        raise Refused("the range holds commits the worker did not make, which a repair would rewrite:\n"
                      + report({"own_bad": [], "foreign": res["foreign"], "skipped": res["skipped"]}))
    bad = {sha for sha, _why in res["own_bad"]}
    name = ident[:ident.rindex("<")].strip()
    conf = ["-c", "user.name=" + name, "-c", "user.email=" + email, "-c", "gpg.format=ssh",
            "-c", "user.signingkey=" + key, "-c", "commit.gpgsign=true", "-c", "core.hooksPath=/dev/null"]
    if signers:
        conf += ["-c", "gpg.ssh.allowedSignersFile=" + signers]
    out = run("log", "--topo-order", "--reverse", "--date=raw", "--format=" + REWRITE_FMT, f"{base}..{head}").stdout
    mapped = {}
    fd, msg_file = tempfile.mkstemp(prefix=".signoff-repair-", suffix=".msg", dir=tmp_parent)
    os.close(fd)
    try:
        for rec in out.split("\x1e"):
            f = rec.strip("\n").split("\x1f")
            if len(f) < 7 or not f[0]:
                continue
            sha, parents, tree, an, ae, ad, body = f[0], f[1].split(), f[2], f[3], f[4], f[5], f[6]
            new_parents = [mapped.get(p, p) for p in parents]
            if sha not in bad and new_parents == parents:
                continue                                  # passes, and nothing under it moved: kept as it is
            if has_signoff(body, email) and not msgcheck.problems(body, email, [ae.lower()]):
                msg = body if body.endswith("\n") else body + "\n"
            else:
                msg = msgcheck.repair_message(body, ident, [ae.lower()])
            with open(msg_file, "w", encoding="utf-8") as fh:
                fh.write(msg)
            env = {"GIT_AUTHOR_NAME": an, "GIT_AUTHOR_EMAIL": ae, "GIT_AUTHOR_DATE": ad,
                   "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
            args = [*conf, "commit-tree", tree, "-S"]
            for p in new_parents:
                args += ["-p", p]
            r = run(*args, "-F", msg_file, check=False, env=env)
            new = (r.stdout or "").strip()
            if r.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", new):
                raise Refused(f"git commit-tree failed for {sha[:12]} (signing?): {(r.stderr or r.stdout).strip()[:300]}")
            mapped[sha] = new
    finally:
        try:
            os.remove(msg_file)
        except OSError:
            pass
    new = mapped.get(head, head)
    old_tree = run("rev-parse", head + "^{tree}").stdout.strip()
    new_tree = run("rev-parse", new + "^{tree}").stdout.strip()
    if not old_tree or old_tree != new_tree:
        raise Refused(f"the repaired tree {new_tree[:12]} would differ from the head's tree {old_tree[:12]}")
    after = check(lambda *a: run(*conf, *a).stdout, base, new, email, require_signed)
    if failed(after):
        raise Refused("the repaired commits still fail the check:\n" + report(after))
    return new
