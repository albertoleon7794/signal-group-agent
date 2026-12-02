"""One JSON-RPC call to the running daemon over its socket.

The daemon multiplexes inbound-message notifications onto every connection, so the
first line back is not necessarily the answer. Read until the response carrying our
request id arrives, and give up after `timeout` seconds in total.

  python3 daemonrpc.py version      # prints the result as JSON (used by resume.sh)
"""
import json, os, socket, sys, time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from agentcfg import SOCKET


class RPCError(Exception):
    pass


def call(method, params=None, timeout=30, rid="rpc-1", path=SOCKET):
    """Return the response object (with "result" or "error") for one request."""
    deadline = time.monotonic() + timeout
    req = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        req["params"] = params
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(path)
        s.sendall((json.dumps(req) + "\n").encode())
        buf = b""
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise RPCError(f"no response to {method} within {timeout:g}s")
            s.settimeout(left)
            try:
                chunk = s.recv(1 << 20)
            except socket.timeout:
                raise RPCError(f"no response to {method} within {timeout:g}s") from None
            if not chunk:
                raise RPCError(f"socket closed before the response to {method}")
            buf += chunk
            *complete, buf = buf.split(b"\n")
            for raw in complete:
                try:
                    r = json.loads(raw)
                except Exception:
                    continue
                if isinstance(r, dict) and r.get("id") == rid and "method" not in r:
                    return r


if __name__ == "__main__":
    r = call(sys.argv[1], timeout=8)
    if "error" in r:
        sys.exit("error: " + json.dumps(r["error"])[:400])
    print(json.dumps(r.get("result")))
