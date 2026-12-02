"""rpc-proxy.py, the sealed send ledger: it forwards line-delimited JSON-RPC between the agent and
signal-cli's private socket, and records every successful `send` in <home>/sent.jsonl. signal-cli
is a fake upstream socket server in the temp agent home."""
import importlib.util, json, os, signal, socket, stat, subprocess, sys, threading, time, unittest

from common import AGENT, GROUP, OWNER, AgentHome, config, env_line, group_msg

FIRST_TS = 1_790_000_000_000


class FakeSignalCli:
    """A JSON-RPC daemon socket: answers every request on its own connection (send with a timestamp
    and per-recipient results, anything else with a version), records the raw lines it received,
    and can push a `receive` notification to every connection."""

    def __init__(self, path, delay=0.0):
        self.path, self.delay = path, delay
        self.raw, self.conns, self.lock = [], [], threading.Lock()
        self.ts = FIRST_TS
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(32)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            with self.lock:
                self.conns.append(c)
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        buf = b""
        while True:
            try:
                chunk = c.recv(65536)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                with self.lock:
                    self.raw.append(raw)
                req = json.loads(raw)
                if "id" not in req:
                    continue
                if req["method"] == "send" and req.get("params", {}).get("message") == "FAIL":
                    resp = {"jsonrpc": "2.0", "id": req["id"], "error": {"code": -1, "message": "failed"}}
                elif req["method"] == "send":
                    with self.lock:
                        self.ts += 1
                        ts = self.ts
                    rcpt = req["params"].get("recipient") or []
                    resp = {"jsonrpc": "2.0", "id": req["id"], "result": {
                        "timestamp": ts,
                        "results": [{"recipientAddress": {"uuid": r, "number": None}, "type": "SUCCESS"}
                                    for r in rcpt]}}
                else:
                    resp = {"jsonrpc": "2.0", "id": req["id"], "result": {"version": "0.14.0"}}
                if self.delay:
                    time.sleep(self.delay)
                try:
                    c.sendall((json.dumps(resp) + "\n").encode())
                except OSError:
                    return

    def notify(self, env):
        line = (json.dumps({"jsonrpc": "2.0", "method": "receive", "params": {"envelope": env}}) + "\n").encode()
        with self.lock:
            for c in self.conns:
                try:
                    c.sendall(line)
                except OSError:
                    pass

    def close(self):
        try:
            self.srv.shutdown(socket.SHUT_RDWR)                     # wakes the blocked accept()
        except OSError:
            pass
        self.srv.close()
        with self.lock:
            for c in self.conns:
                try:
                    c.shutdown(socket.SHUT_RDWR)
                    c.close()
                except OSError:
                    pass


def load_proxy():
    spec = importlib.util.spec_from_file_location("rpc_proxy_under_test",
                                                  os.path.join(os.path.dirname(os.path.dirname(
                                                      os.path.abspath(__file__))), "scripts", "rpc-proxy.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Client:
    def __init__(self, path):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(5)
        try:
            self.s.connect(path)
        except OSError:
            self.s.close()
            raise
        self.buf = b""

    def send_raw(self, raw):
        self.s.sendall(raw)

    def call(self, method, params=None, rid="1"):
        req = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            req["params"] = params
        self.send_raw((json.dumps(req) + "\n").encode())
        return self.until(lambda o: o.get("id") == rid and "method" not in o)

    def line(self):
        while b"\n" not in self.buf:
            chunk = self.s.recv(65536)
            if not chunk:
                raise EOFError
            self.buf += chunk
        raw, self.buf = self.buf.split(b"\n", 1)
        return raw

    def until(self, pred):
        while True:
            o = json.loads(self.line())
            if pred(o):
                return o

    def eof(self, timeout=5):
        self.s.settimeout(timeout)
        try:
            while True:
                if not self.s.recv(65536):
                    return True
        except (socket.timeout, OSError):
            return False

    def close(self):
        self.s.close()


class ProxyHome(AgentHome):
    def setUp(self):
        super().setUp()
        self.mod = load_proxy()
        os.makedirs(self.path("rpc"), mode=0o700)
        self.upstream_path = self.path("rpc/socket")
        self.listen = self.path("socket")
        self.ledger = self.path("sent.jsonl")

    def start(self, delay=0.0, upstream=True):
        if upstream:
            self.up = FakeSignalCli(self.upstream_path, delay)
            self.addCleanup(self.up.close)
        self.proxy = self.mod.Proxy(self.listen, self.upstream_path, self.ledger)
        self.proxy.bind()
        threading.Thread(target=self.proxy.serve, daemon=True).start()
        self.addCleanup(self.proxy.stop)

    def client(self):
        c = Client(self.listen)
        self.addCleanup(c.close)
        return c

    def entries(self):
        if not os.path.exists(self.ledger):
            return []
        with open(self.ledger) as fh:
            return [json.loads(l) for l in fh]


class Forwarding(ProxyHome):
    def test_other_methods_pass_through_byte_for_byte(self):
        self.start()
        c = self.client()
        raw = b'{"jsonrpc":"2.0","method":"listGroups","id":"g-1",  "params":{"get-members":false}}\n'
        c.send_raw(raw)
        r = c.until(lambda o: o.get("id") == "g-1")
        self.assertEqual(r["result"], {"version": "0.14.0"})
        self.assertEqual(self.up.raw, [raw.rstrip(b"\n")])
        self.assertEqual(self.entries(), [])

    def test_notifications_reach_the_client(self):
        self.start()
        c = self.client()
        self.assertEqual(c.call("subscribeReceive")["result"], {"version": "0.14.0"})
        env = {"sourceUuid": OWNER, "timestamp": 7, "dataMessage": {"message": "hi"}}
        self.up.notify(env)
        n = c.until(lambda o: o.get("method") == "receive")
        self.assertEqual(n["params"]["envelope"], env)

    def test_direct_group_and_edit_sends_are_recorded(self):
        self.start()
        c = self.client()
        r1 = c.call("send", {"recipient": [OWNER], "message": "Work order: fix it", "quoteTimestamp": 5}, rid="s1")
        r2 = c.call("send", {"groupId": GROUP, "message": "hello group"}, rid="s2")
        r3 = c.call("send", {"recipient": OWNER, "message": "Work order: fix it properly",
                             "editTimestamp": r1["result"]["timestamp"]}, rid=3)
        e = self.entries()
        self.assertEqual([x["ts"] for x in e], [r1["result"]["timestamp"], r2["result"]["timestamp"],
                                                 r3["result"]["timestamp"]])
        self.assertEqual((e[0]["recipients"], e[0]["group"], e[0]["message"], e[0]["quote_ts"], e[0]["edit_of"]),
                         ([OWNER], None, "WO-1\nWork order: fix it", 5, None))     # its id, stamped in
        self.assertEqual(e[0]["results"], [{"uuid": OWNER, "number": None, "type": "SUCCESS"}])
        self.assertEqual((e[1]["recipients"], e[1]["group"], e[1]["message"]), ([], GROUP, "hello group"))
        self.assertEqual((e[2]["recipients"], e[2]["edit_of"]), ([OWNER], r1["result"]["timestamp"]))
        self.assertEqual((e[0]["wo"], e[2]["wo"], e[2]["message"]), (1, 1, "WO-1\nWork order: fix it properly"))
        self.assertNotIn("wo", e[1])
        self.assertEqual(stat.S_IMODE(os.stat(self.ledger).st_mode), 0o640)

    def test_failed_sends_are_not_recorded(self):
        self.start()
        c = self.client()
        self.assertIn("error", c.call("send", {"recipient": [OWNER], "message": "FAIL"}, rid="f"))
        self.assertEqual(self.entries(), [])

    def test_send_without_id_or_with_a_pending_id_is_refused(self):
        self.start(delay=0.5)
        c = self.client()
        c.send_raw(b'{"jsonrpc":"2.0","method":"send","params":{"recipient":["x"],"message":"no id"}}\n')
        r = c.until(lambda o: "error" in o)
        self.assertIn("needs a string or number id", r["error"]["message"])
        req = json.dumps({"jsonrpc": "2.0", "id": "dup", "method": "send",
                          "params": {"recipient": [OWNER], "message": "one"}}) + "\n"
        c.send_raw(req.encode() + req.replace("one", "two").encode())
        errs = c.until(lambda o: o.get("id") == "dup" and "error" in o)
        self.assertIn("still waiting", errs["error"]["message"])
        ok = c.until(lambda o: o.get("id") == "dup" and "result" in o)
        self.assertEqual([x["message"] for x in self.entries()], ["one"])
        self.assertEqual(self.entries()[0]["ts"], ok["result"]["timestamp"])
        self.assertEqual(len(self.up.raw), 1)                        # neither refused send was forwarded
        c.send_raw(b'[{"jsonrpc":"2.0","id":"b","method":"send","params":{"message":"batched"}}]\n')
        self.assertIn("batch", c.until(lambda o: "error" in o)["error"]["message"])

    def test_send_answered_after_the_client_left_is_still_recorded(self):
        self.start(delay=0.5)
        c = self.client()
        c.send_raw((json.dumps({"jsonrpc": "2.0", "id": "late", "method": "send",
                                "params": {"recipient": [OWNER], "message": "slow"}}) + "\n").encode())
        time.sleep(0.1)
        c.close()                                                    # gave up before the answer
        deadline = time.time() + 10
        while time.time() < deadline and not self.entries():
            time.sleep(0.05)
        self.assertEqual([e["message"] for e in self.entries()], ["slow"])

    def test_upstream_sees_exactly_the_recorded_text(self):
        # Duplicate keys: the proxy forwards what it parsed, so signal-cli cannot act on another value.
        self.start()
        c = self.client()
        c.send_raw(b'{"jsonrpc":"2.0","id":"d","method":"send","params":{"recipient":["' + OWNER.encode()
                   + b'"],"message":"shown","message":"recorded"}}\n')
        c.until(lambda o: o.get("id") == "d")
        sent = json.loads(self.up.raw[0])
        self.assertEqual(sent["params"]["message"], "recorded")
        self.assertEqual(self.entries()[0]["message"], "recorded")
        self.assertEqual(self.up.raw[0].count(b'"message"'), 1)

    def test_concurrent_clients(self):
        self.start()
        watcher = self.client()
        watcher.call("subscribeReceive", rid="w")
        errors = []

        def worker(i):
            try:
                c = Client(self.listen)
                for j in range(5):
                    r = c.call("send", {"recipient": [OWNER], "message": f"m{i}-{j}"}, rid=f"{i}-{j}")
                    assert "result" in r, r
                c.close()
            except Exception as e:                                   # pragma: no cover - reported below
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        self.up.notify({"sourceUuid": OWNER, "timestamp": 9})
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        e = self.entries()
        self.assertEqual(sorted(x["message"] for x in e), sorted(f"m{i}-{j}" for i in range(8) for j in range(5)))
        self.assertEqual(len({x["ts"] for x in e}), 40)
        self.assertEqual(watcher.until(lambda o: o.get("method") == "receive")["params"]["envelope"]["timestamp"], 9)

    def test_dead_upstream_closes_the_client(self):
        self.start(upstream=False)                                   # signal-cli not listening
        self.assertTrue(self.client().eof())
        self.up = FakeSignalCli(self.upstream_path)
        self.addCleanup(self.up.close)
        c = self.client()
        self.assertIn("result", c.call("version"))
        self.up.close()                                              # signal-cli dies mid-connection
        self.assertTrue(c.eof())
        self.assertTrue(self.client().eof())                         # and new clients are closed too

    def test_send_py_and_daemonrpc_work_through_the_proxy(self):
        self.start()
        r = subprocess.run([sys.executable, "-B", self.path("send.py"), "Work order: via send.py", "--to", "owner"],
                           env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        [e] = self.entries()
        self.assertIn(f"sent, timestamp {e['ts']}", r.stdout)
        self.assertEqual((e["recipients"], e["message"]), ([OWNER], "WO-1\nWork order: via send.py"))
        r = subprocess.run([sys.executable, "-B", self.path("daemonrpc.py"), "version"], env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(json.loads(r.stdout), {"version": "0.14.0"})


class Process(ProxyHome):
    def run_proxy(self):
        p = subprocess.Popen([sys.executable, "-B", self.path("rpc-proxy.py")], env=self.env,
                             stderr=subprocess.PIPE, text=True)
        self.addCleanup(p.stderr.close)
        self.addCleanup(lambda: p.poll() is None and (p.kill(), p.wait()))
        return p

    def wait_socket(self, p):
        deadline = time.time() + 10
        while time.time() < deadline and p.poll() is None:
            try:
                Client(self.listen).close()
                return
            except OSError:
                time.sleep(0.05)
        self.fail("the proxy did not start listening")

    def test_defaults_stale_socket_and_sigterm(self):
        self.up = FakeSignalCli(self.upstream_path)
        self.addCleanup(self.up.close)
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(self.listen)                                     # left behind by a crash
        stale.close()
        p = self.run_proxy()
        self.wait_socket(p)
        c = self.client()
        c.call("send", {"recipient": [OWNER], "message": "hello"}, rid="x")
        self.assertEqual([e["message"] for e in self.entries()], ["hello"])
        second = self.run_proxy()                                    # a live proxy keeps its socket
        self.assertEqual(second.wait(10), 1)
        self.assertIn("already listens", second.stderr.read())
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(10), 0)
        self.assertFalse(os.path.exists(self.listen))


class DaemonWithProxy(AgentHome):
    """daemon.sh starts signal-cli on the private socket and the proxy on <home>/socket, and stops
    everything when any of the three exits."""

    def setUp(self):
        super().setUp()
        fake = self.path("fake-signal-cli")
        with open(fake, "w") as fh:
            fh.write("#!/usr/bin/env bash\n"
                     'echo "$@" > "$SIGNAL_AGENT_HOME/fake-args"\n'
                     f"echo '{env_line(group_msg(GROUP)).decode().strip()}'\n"
                     'echo $$ > "$SIGNAL_AGENT_HOME/fake-started"\n'
                     "exec sleep 300\n")
        os.chmod(fake, 0o755)
        self.write_config(config(signal_cli=fake))

    def start(self):
        p = subprocess.Popen(["bash", self.path("daemon.sh")], env=self.env, start_new_session=True)
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, signal.SIGKILL))
        deadline = time.time() + 10
        while time.time() < deadline and not (self.read("fake-started").strip() and self.proxy_pids()
                                              and os.path.exists(self.path("socket"))):
            time.sleep(0.05)
        return p

    def proxy_pids(self):
        r = subprocess.run(["pgrep", "-f", self.path("rpc-proxy.py")], capture_output=True, text=True)
        return [int(x) for x in r.stdout.split()]

    def test_private_socket_and_proxy(self):
        p = self.start()
        args = self.read("fake-args", "r")
        self.assertIn(f"--socket {self.path('rpc/socket')}", args)
        self.assertEqual(stat.S_IMODE(os.stat(self.path("rpc")).st_mode), 0o700)
        self.assertTrue(stat.S_ISSOCK(os.stat(self.path("socket")).st_mode))
        with open(f"/proc/{self.proxy_pids()[0]}/cmdline") as fh:
            cmd = fh.read().split("\0")
        for a in ("--listen", self.path("socket"), "--upstream", self.path("rpc/socket"),
                  "--ledger", self.path("sent.jsonl")):
            self.assertIn(a, cmd)
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertEqual(self.proxy_pids(), [])

    def test_proxy_death_stops_signal_cli_and_exits_nonzero(self):
        p = self.start()
        for pid in self.proxy_pids():
            os.kill(pid, signal.SIGKILL)
        self.assertEqual(p.wait(timeout=30), 1)
        cli = int(self.read("fake-started", "r"))
        self.assertFalse(os.path.exists(f"/proc/{cli}"), "signal-cli left running")
        self.assertIn("rpc-proxy exited", self.read("daemon.log", "r"))


if __name__ == "__main__":
    unittest.main()
