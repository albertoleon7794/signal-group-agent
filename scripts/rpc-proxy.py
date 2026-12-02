#!/usr/bin/env python3
"""The sealed send ledger: a JSON-RPC proxy between the agent and signal-cli's daemon socket.

daemon.sh starts it next to signal-cli, outside the agent's sandbox:

  signal-cli daemon --socket <home>/rpc/socket     private: the sandbox hides <home>/rpc
  rpc-proxy.py --listen <home>/socket              the path send.py and friends always used
               --upstream <home>/rpc/socket
               --ledger <home>/sent.jsonl          read-only to the agent (the home is)

Each client connection gets its own upstream connection, and bytes flow both ways as
line-delimited JSON-RPC, exactly as signal-cli speaks it, so inbound `receive` notifications
and every other method reach the client unchanged. Only `send` is looked at:

  - the request must carry an id (a `send` without one would get no response, so it could
    not be recorded) and must not reuse an id still waiting for its answer; otherwise the
    proxy answers with an error itself and does not forward it;
  - it is forwarded re-serialized from what the proxy parsed, so signal-cli acts on exactly
    the text that is recorded (no duplicate-key or other parser differences);
  - when its response has a result with an integer timestamp, one line is appended to the
    ledger: {"ts", "at", "recipients", "group", "message", "quote_ts", "edit_of", "results"}.

A batch (a JSON array) containing a `send` is refused for the same reason.

Work-order ids: a `send` to a direct chat (no group) whose text has a work-order line gets the next
WO-<n> (scripts/woledger.py): "WO-?" in the text becomes "WO-<n>", or a first line "WO-<n>" is added,
before it is forwarded, and the ledger line records "wo": n. An edit of a work order keeps its id. The worker's
dispatcher trusts the ledger as the record of what the agent showed the owner (a 👍 on that
message is an approval of its text); the agent's own outbound.log is not trusted for that.

If this process dies, daemon.sh stops signal-cli and the filter too and exits, and the service
manager restarts all three: the agent is never left talking to signal-cli unrecorded, and
never locked out for longer than a restart.
"""
import argparse, json, os, signal, socket, stat, sys, threading, time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import woledger  # noqa: E402  (pure: work-order ids in the ledger)

MAX_LINE = 64 << 20          # a line longer than this (64 MiB) ends the connection
DRAIN_SECONDS = 300          # after a client leaves, how long its forwarded sends may still be answered


def log(msg):
    try:
        sys.stderr.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} rpc-proxy: {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


def id_key(rid):
    return json.dumps(rid, sort_keys=True)


def entry(params, result):
    """The ledger line for a send that signal-cli answered with `result`, or None."""
    if not isinstance(result, dict):
        return None
    ts = result.get("timestamp")
    if isinstance(ts, bool) or not isinstance(ts, int):
        return None
    p = params if isinstance(params, dict) else {}
    rcpt = p.get("recipient")
    if isinstance(rcpt, str):
        rcpt = [rcpt]
    group = p.get("groupId")
    if isinstance(group, list):
        group = group[0] if len(group) == 1 else group
    results = []
    for r in result.get("results") or []:
        if isinstance(r, dict):
            a = r.get("recipientAddress") if isinstance(r.get("recipientAddress"), dict) else {}
            results.append({"uuid": a.get("uuid"), "number": a.get("number"), "type": r.get("type")})
    return {"ts": ts, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "recipients": rcpt if isinstance(rcpt, list) else [],
            "group": group, "note_to_self": bool(p.get("noteToSelf")),
            "message": p.get("message"), "quote_ts": p.get("quoteTimestamp"),
            "edit_of": p.get("editTimestamp"), "results": results}


class Ledger:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.next_wo = None

    def assign_wo(self, params):
        """Stamp a work-order DM with its WO id (in place) and return the id, or None for any other send."""
        if not isinstance(params, dict) or params.get("groupId") or not woledger.is_work_order(params.get("message")):
            return None
        edit = params.get("editTimestamp")
        with self.lock:
            n = woledger.id_of(self.path, edit) if isinstance(edit, int) and not isinstance(edit, bool) else None
            if n is None:
                if self.next_wo is None:
                    self.next_wo = woledger.max_id(self.path) + 1
                n, self.next_wo = self.next_wo, self.next_wo + 1
        params["message"] = woledger.stamp(params["message"], n)
        return n

    def append(self, obj):
        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        with self.lock:
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
                try:
                    os.write(fd, line)
                finally:
                    os.close(fd)
            except OSError as e:
                log(f"cannot append to {self.path} ({e}); send {obj.get('ts')} is unrecorded")


def lines(sock):
    """Yield raw lines (bytes, with their newline) from a socket until it closes."""
    buf = b""
    while True:
        try:
            chunk = sock.recv(1 << 16)
        except OSError:
            chunk = b""
        if not chunk:
            if buf:
                yield buf
            return
        buf += chunk
        while True:
            i = buf.find(b"\n")
            if i < 0:
                break
            yield buf[:i + 1]
            buf = buf[i + 1:]
        if len(buf) > MAX_LINE:
            log("line too long; closing the connection")
            return


class Connection:
    """One client and its own upstream connection."""

    def __init__(self, client, upstream_path, ledger):
        self.client, self.ledger = client, ledger
        self.pending = {}                    # id key -> send params, waiting for the response
        self.wos = {}                        # id key -> the WO id stamped into that send
        self.lock = threading.Lock()
        self.settled = threading.Condition(self.lock)   # signalled when a pending send is answered
        self.wlock = threading.Lock()        # writes to the client come from both directions
        self.client_gone = self.upstream_gone = False
        self.upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.upstream.connect(upstream_path)
        except OSError:
            self.upstream.close()
            raise

    def to_client(self, data):
        """Write to the client; once it has gone, drop the data (the upstream side keeps reading
        so that a send already forwarded is still recorded when its answer comes)."""
        with self.wlock:
            if self.client_gone:
                return
            try:
                self.client.sendall(data)
            except OSError:
                self.client_gone = True

    def refuse(self, rid, why):
        err = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32600, "message": f"rpc-proxy: {why}"}}
        self.to_client((json.dumps(err) + "\n").encode())

    def client_to_upstream(self):
        try:
            for raw in lines(self.client):
                try:
                    obj = json.loads(raw)
                except ValueError:
                    obj = None
                if isinstance(obj, list):
                    if any(isinstance(o, dict) and o.get("method") == "send" for o in obj):
                        self.refuse(None, "a batch may not contain send; send it on its own")
                        continue
                elif isinstance(obj, dict) and obj.get("method") == "send":
                    rid = obj.get("id")
                    if rid is None or isinstance(rid, (dict, list)):
                        self.refuse(rid if not isinstance(rid, (dict, list)) else None,
                                    "a send needs a string or number id (its response is recorded)")
                        continue
                    key = id_key(rid)
                    with self.lock:
                        if key in self.pending:
                            dup = True
                        else:
                            dup = False
                            self.pending[key] = obj.get("params")
                    if dup:
                        self.refuse(rid, "another send with this id is still waiting for its response")
                        continue
                    wo = self.ledger.assign_wo(obj.get("params"))
                    if wo is not None:
                        with self.lock:
                            self.wos[key] = wo
                    raw = (json.dumps(obj) + "\n").encode()
                self.upstream.sendall(raw)
        except OSError:
            pass
        finally:
            # A client that gives up (send.py stops waiting after 60 s) must not cost the record of
            # a send signal-cli may still carry out: wait a bounded time for pending answers.
            with self.settled:
                self.client_gone = True
                self.settled.wait_for(lambda: not self.pending or self.upstream_gone, DRAIN_SECONDS)
            self.close()

    def upstream_to_client(self):
        try:
            for raw in lines(self.upstream):
                if self.pending:
                    try:
                        obj = json.loads(raw)
                    except ValueError:
                        obj = None
                    if isinstance(obj, dict) and "id" in obj and "method" not in obj \
                            and not isinstance(obj.get("id"), (dict, list)):
                        key = id_key(obj.get("id"))
                        with self.settled:         # a send is registered before it is forwarded
                            found = key in self.pending
                            params = self.pending.pop(key, None)
                            wo = self.wos.pop(key, None)
                            self.settled.notify_all()
                        if found and "error" not in obj:
                            e = entry(params, obj.get("result"))
                            if e is not None:
                                if wo is not None:
                                    e["wo"] = wo
                                self.ledger.append(e)
                self.to_client(raw)
                if self.client_gone and not self.pending:
                    break
        except OSError:
            pass
        finally:
            with self.settled:
                self.upstream_gone = True
                self.settled.notify_all()
            self.close()

    def close(self):
        for s in (self.client, self.upstream):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass


class Proxy:
    def __init__(self, listen, upstream, ledger):
        self.listen_path, self.upstream_path = listen, upstream
        self.ledger = Ledger(ledger)
        self.srv = None
        self.stopping = False

    def bind(self):
        p = self.listen_path
        if os.path.lexists(p):
            st = os.lstat(p)
            if not stat.S_ISSOCK(st.st_mode):
                raise SystemExit(f"rpc-proxy: {p} exists and is not a socket; not replacing it")
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.settimeout(1)
                probe.connect(p)
                raise SystemExit(f"rpc-proxy: something already listens on {p}")
            except OSError:
                os.unlink(p)                 # a stale socket from a crash
            finally:
                probe.close()
        old = os.umask(0o077)
        try:
            self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.srv.bind(p)
            os.chmod(p, 0o600)               # a default ACL on the home overrides the umask: only dev connects
        finally:
            os.umask(old)
        self.srv.listen(16)

    def handle(self, client):
        try:
            conn = Connection(client, self.upstream_path, self.ledger)
        except OSError as e:
            log(f"upstream {self.upstream_path} unavailable ({e.__class__.__name__}); closing the client")
            try:
                client.close()
            except OSError:
                pass
            return
        threading.Thread(target=conn.upstream_to_client, daemon=True).start()
        conn.client_to_upstream()

    def serve(self):
        while not self.stopping:
            try:
                client, _ = self.srv.accept()
            except OSError:
                if self.stopping:
                    return
                raise
            threading.Thread(target=self.handle, args=(client,), daemon=True).start()

    def stop(self):
        self.stopping = True
        try:
            self.srv.close()
        except OSError:
            pass
        try:
            if os.path.lexists(self.listen_path) and stat.S_ISSOCK(os.lstat(self.listen_path).st_mode):
                os.unlink(self.listen_path)
        except OSError:
            pass


def main():
    home = os.path.expanduser(os.environ.get("SIGNAL_AGENT_HOME", "~/.signal-agent"))
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--listen", default=os.path.join(home, "socket"))
    ap.add_argument("--upstream", default=os.path.join(home, "rpc", "socket"))
    ap.add_argument("--ledger", default=os.path.join(home, "sent.jsonl"))
    a = ap.parse_args()
    proxy = Proxy(a.listen, a.upstream, a.ledger)
    proxy.bind()

    def on_signal(*_):
        proxy.stop()
        sys.exit(0)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    log(f"listening on {a.listen}, forwarding to {a.upstream}, ledger {a.ledger}")
    try:
        proxy.serve()
    finally:
        proxy.stop()


if __name__ == "__main__":
    main()
