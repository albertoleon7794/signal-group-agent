"""Shared fixtures. Every test runs in a throwaway agent home (SIGNAL_AGENT_HOME) and a
throwaway HOME, with the scripts copied in as install.sh would; nothing touches the
real ~/.signal-agent or ~/.local/share/signal-cli."""
import grp, importlib.util, json, os, shutil, sys, tempfile, unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Strings that tie a tree to one site; built from fragments so no test file carries them in the clear
# (tests/test_no_site_strings.py is the guard). Rendered output and prompts must never contain them.
SHARED_ROOT = "/srv" + "/dev"
SITE_TOKENS = (SHARED_ROOT, "B" + "AM Bot", "P" + "ST", "dev" + "share", "bren" + "dan")
SCRIPTS = os.path.join(REPO, "scripts")

AGENT = "aaaaaaaa-0000-4000-8000-000000000001"
OWNER = "0b0b0b0b-1111-4111-8111-000000000002"
STRANGER = "5e5e5e5e-2222-4222-8222-000000000003"
GROUP = "QWxsb3dlZEdyb3VwSWQxMjM0NTY3ODkwMTIzNDU2Nzg5MDE="
OTHER_GROUP = "T3RoZXJHcm91cElkMTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM="
NEW_GROUP = "TmV3R3JvdXBJZDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU="
# The worker's git identity for the dispatcher's own sign-offs (merge commit bodies), so tests never read
# the real user's global git config.
os.environ.setdefault("SW_WORKER_IDENT", "Test Worker <worker@example.org>")
# The pre-rework sign-off check (worker/signoff.py) is off by default in tests: most fixtures commit as
# another identity without a worker key. tests/test_worker_signoff_check.py turns it on.
os.environ.setdefault("SW_TEST_MODE", "1")          # SW_SIGNOFF_CHECK=0 / SW_REQUIRE_SIGNED=0 count only in test mode
os.environ.setdefault("SW_SIGNOFF_CHECK", "0")
# The guardrail level fixtures run at unless they name one: everything except automatic enqueue (README: Guardrail levels).
DEFAULT_TEST_LEVEL = "merge"
FAKE_SYSTEMD = os.path.join(REPO, "tests", "fixtures", "fake-systemd")


def fake_systemd(base):
    """B9.1: worker tasks run as user units through systemd-run/systemctl. Every test gets the fakes in
    tests/fixtures/fake-systemd with its own state dir, so no test ever reaches a real user manager.
    Returns the environment to set."""
    d = os.path.join(base, "fake-systemd")
    os.makedirs(os.path.join(d, "units"), exist_ok=True)
    return {"SW_SYSTEMD_RUN": os.path.join(FAKE_SYSTEMD, "systemd-run"),
            "SW_SYSTEMCTL": os.path.join(FAKE_SYSTEMD, "systemctl"), "SW_FAKE_SYSTEMD_DIR": d,
            "SW_ALLOW_FOREGROUND": "1"}        # B9.3: tests run the dispatcher outside signal-worker.service


def stop_fake_units(d):
    """Kill whatever the fake systemd-run started that still runs (a test's leftovers)."""
    import signal
    try:
        names = os.listdir(os.path.join(d, "units"))
    except OSError:
        return
    for n in names:
        try:
            with open(os.path.join(d, "units", n)) as fh:
                os.killpg(json.load(fh)["pid"], signal.SIGKILL)
        except (OSError, ValueError, KeyError, TypeError):
            pass


def config(**over):
    c = {
        "account": "+14155550123",
        "agent_uuid": AGENT,
        "groups": {"main": GROUP},
        "direct": {"owner": OWNER},
        "admins": {OWNER: "owner"},
        "join_watch_group": "",
        "signal_cli": "/bin/true",
        "service_name": "signal-agent-test",
        "stale_hours": 24,
        "guard_extra_rules": [],
        "session_hardening": True,                 # the suite exercises the hardened behaviour unless a test turns it off
    }
    c.update(over)
    w = c.get("worker")
    if isinstance(w, dict) and w.get("repos") and "level" not in w:
        c["worker"] = dict(w, level=DEFAULT_TEST_LEVEL)       # a worker block that names repos is a worker that is on
    return c


def env_line(env, shape="plain"):
    """A daemon stdout line (bytes) for an envelope, in either shape signal-cli uses."""
    if shape == "plain":
        o = {"envelope": env, "account": "+14155550123"}
    else:
        o = {"jsonrpc": "2.0", "method": "receive", "params": {"envelope": env, "account": "+14155550123"}}
    return (json.dumps(o) + "\n").encode()


def group_msg(gid, src=STRANGER, text="hello", ts=1, mentions=()):
    """A group message; `mentions` are uuids @mentioned (signal-cli's dataMessage.mentions)."""
    dm = {"timestamp": ts, "message": text, "groupInfo": {"groupId": gid, "type": "DELIVER"}}
    if mentions:
        dm["mentions"] = [{"name": "+14155550123", "number": None, "uuid": u, "start": i, "length": 1}
                          for i, u in enumerate(mentions)]
    return {"source": src, "sourceUuid": src, "sourceName": "Someone", "timestamp": ts, "dataMessage": dm}


def reaction_msg(src, emoji, target_ts, target_author=AGENT, ts=3, gid=None, remove=False):
    """A reaction envelope as signal-cli emits it (dataMessage.reaction, no body)."""
    dm = {"timestamp": ts, "message": None,
          "reaction": {"emoji": emoji, "targetAuthor": target_author, "targetAuthorNumber": None,
                       "targetAuthorUuid": target_author, "targetSentTimestamp": target_ts,
                       "isRemove": remove}}
    if gid:
        dm["groupInfo"] = {"groupId": gid, "type": "DELIVER"}
    return {"source": src, "sourceUuid": src, "sourceName": "Someone", "timestamp": ts, "dataMessage": dm}


def direct_msg(src, text="hi there", ts=2):
    return {"source": src, "sourceUuid": src, "sourceName": "Someone", "timestamp": ts,
            "dataMessage": {"timestamp": ts, "message": text}}


class AgentHome(unittest.TestCase):
    def setUp(self):
        base = tempfile.mkdtemp(prefix="sga-")
        if len(base) > 80:                        # AF_UNIX paths are short; keep the socket bindable
            shutil.rmtree(base)
            base = tempfile.mkdtemp(prefix="sga-", dir="/tmp")
        self.addCleanup(shutil.rmtree, base, True)
        self.home = os.path.join(base, "home")
        self.dir = os.path.join(base, "agent")
        os.makedirs(self.home)
        os.makedirs(self.dir, mode=0o700)
        self.data = self.dir + "-data"                              # agentcfg's default sibling
        os.makedirs(self.data, mode=0o700)                          # as install.sh creates it
        for f in os.listdir(SCRIPTS):
            if f.endswith((".py", ".sh")) and os.path.isfile(os.path.join(SCRIPTS, f)):
                shutil.copy(os.path.join(SCRIPTS, f), self.dir)
        self.write_config(config())
        self.env = dict(os.environ, HOME=self.home, SIGNAL_AGENT_HOME=self.dir, SIGNAL_AGENT_READ_USER="")  # no read ACLs from the harness scripts (tests/test_read_access.py covers them)
        # Never the real shared tree: a throwaway scratch dir and conventions file.
        self.scratch = os.path.join(base, "scratch")
        self.bot_dir = os.path.join(self.scratch, "agent_notes")
        self.dev_claude_md = os.path.join(base, "CLAUDE.md")
        os.makedirs(self.scratch)
        with open(self.dev_claude_md, "w") as fh:
            fh.write("# shared conventions\n")
        # Never a real shared config tree either: a shared config source path that does not exist.
        self.env.update(SAS_SCRATCH=self.scratch, SAS_DEV_CLAUDE_MD=self.dev_claude_md, SAS_BOT_DIR=self.bot_dir, SAS_BOT_GROUP=grp.getgrgid(os.getgid()).gr_name,
                        SAS_SRV_CONFIG=os.path.join(base, "no-srv", "config", "signal-agent"))
        self.env.pop("SIGNAL_AGENT_DATA", None)
        self.systemd = fake_systemd(base)
        self.env.update(self.systemd)
        self.addCleanup(stop_fake_units, self.systemd["SW_FAKE_SYSTEMD_DIR"])
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update(HOME=self.home, SIGNAL_AGENT_HOME=self.dir, **self.systemd)
        os.environ.pop("SIGNAL_AGENT_DATA", None)

    def path(self, name):
        return os.path.join(self.dir, name)

    def dpath(self, name):
        """A file in the agent's data dir (the home's sibling)."""
        return os.path.join(self.data, name)

    def dread(self, name, mode="rb"):
        return self.read(self.dpath(name), mode)

    def write_config(self, cfg, raw=None):
        p = self.path("config.json")
        with open(p, "w") as fh:
            fh.write(raw if raw is not None else json.dumps(cfg))
        # Make the change visible even within one mtime tick.
        st = os.stat(p)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    def read(self, name, mode="rb"):
        p = self.path(name)
        if not os.path.exists(p):
            return b"" if "b" in mode else ""
        with open(p, mode) as fh:
            return fh.read()

    def write_messages(self, *envs, mode="ab"):
        with open(self.path("messages.jsonl"), mode) as fh:
            for i, e in enumerate(envs):
                fh.write(env_line(e, "rpc" if i % 2 else "plain"))

    def sent_log(self, recipient, ts, text="question"):
        """An outbound.log SENT entry, as send.py records a delivered direct message."""
        with open(self.dpath("outbound.log"), "a") as fh:
            fh.write(json.dumps({"status": "SENT", "to": "direct:owner", "recipient": recipient,
                                 "note": "", "text": text, "ts": ts}) + "\n")

    def load(self, name, filename=None):
        """Import a script from the agent home as a module, with a fresh agentcfg."""
        for m in ("agentcfg", "workercfg", "msglookup", "guard", name):
            sys.modules.pop(m, None)
        sys.path.insert(0, self.dir)
        self.addCleanup(lambda: sys.path.remove(self.dir) if self.dir in sys.path else None)
        spec = importlib.util.spec_from_file_location(name, self.path(filename or name + ".py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def fixture_line(name, ts=None):
    """A daemon stdout line (bytes) from tests/fixtures/<name>; `ts` replaces every
    timestamp of the message, so a recorded mention can be made recent."""
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as fh:
        o = json.loads(fh.readline())
    if ts is not None:
        env = o["envelope"]
        old = env["timestamp"]
        for d in (env, env.get("dataMessage") or {}):
            for k in ("timestamp", "serverReceivedTimestamp", "serverDeliveredTimestamp"):
                if k in d:
                    d[k] = ts + (d[k] - old)
    return (json.dumps(o) + "\n").encode()


class FakeRPCDaemon:
    """A daemon socket for JSON-RPC clients: `results` maps method -> result. Before each
    response it sends an inbound notification and a response to some other id, as the real
    daemon multiplexes them, and it splits the response across writes. `silent` never answers."""

    def __init__(self, path, results, silent=False):
        import socket, threading
        self.results, self.silent, self.requests = results, silent, []
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(4)
        self.srv.settimeout(0.2)
        self.stopping = False
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        import socket
        while not self.stopping:
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                if b"\n" not in buf:
                    continue
                req = json.loads(buf.split(b"\n")[0])
                self.requests.append(req)
                note = {"jsonrpc": "2.0", "method": "receive",
                        "params": {"envelope": {"sourceUuid": STRANGER, "timestamp": 1}}}
                conn.sendall((json.dumps(note) + "\n").encode())
                if self.silent:
                    while not self.stopping:      # hold the line open, answer nothing
                        try:
                            if not conn.recv(1):
                                break
                        except OSError:
                            break
                    continue
                conn.sendall((json.dumps({"jsonrpc": "2.0", "id": "someone-else", "result": {}}) + "\n").encode())
                resp = (json.dumps({"jsonrpc": "2.0", "id": req.get("id"),
                                    "result": self.results.get(req.get("method"))}) + "\n").encode()
                conn.sendall(resp[:10])
                conn.sendall(resp[10:])

    def close(self):
        self.stopping = True
        self.srv.close()
        self.thread.join(5)
