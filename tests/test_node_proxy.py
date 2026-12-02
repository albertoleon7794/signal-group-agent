"""The Node fetch() proxy preload (worker/bin/node-proxy-preload.cjs) and its wiring in toolenv.py.

On Node versions whose fetch ignores HTTP(S)_PROXY (20.x, which example-wallet pins), the native
library installers (askar, anoncreds, indy-vdr: fetch() from GitHub releases) failed in the sandbox.
The preload is tested against a stub proxy with every Node found (nvm's, and the one on PATH)."""
import glob, http.server, json, os, shutil, socketserver, subprocess, sys, tempfile, threading, unittest

from common import REPO

BIN = os.path.join(REPO, "worker", "bin")
sys.path.insert(0, BIN)
import toolenv  # noqa: E402

PRELOAD = os.path.join(BIN, "node-proxy-preload.cjs")


def nodes():
    """Distinct Node binaries to test with: one per major version found, newest first."""
    cands = glob.glob(os.path.expanduser("~/.nvm/versions/node/v*/bin/node"))
    if shutil.which("node"):
        cands.append(shutil.which("node"))
    seen = {}
    for n in cands:
        try:
            v = subprocess.run([n, "--version"], capture_output=True, text=True, timeout=20).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            continue
        if v.startswith("v"):
            seen.setdefault(v.split(".")[0], (v, n))
    return sorted(seen.values(), reverse=True)


class Origin(http.server.BaseHTTPRequestHandler):
    """The 'download host': /redirect -> /file, which returns a small body."""
    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/file")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"binary-bytes" if self.path == "/file" else b"other"
        self.send_response(200 if self.path == "/file" else 404)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Seen-Ua", self.headers.get("user-agent", ""))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_HEAD = do_GET

    def log_message(self, *a):
        pass


class Proxy(http.server.BaseHTTPRequestHandler):
    """A stub forward proxy: relays absolute-URI GETs, refuses CONNECT with 403; records both."""
    seen = []

    def do_GET(self):
        Proxy.seen.append((self.command, self.path))
        import urllib.error, urllib.request

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        try:
            with opener.open(urllib.request.Request(self.path, method=self.command,
                             headers={"User-Agent": self.headers.get("user-agent", "")}), timeout=10) as r:
                body, status, headers = r.read(), r.status, r.getheaders()
        except urllib.error.HTTPError as e:
            body, status, headers = e.read(), e.code, e.headers.items()
        self.send_response(status)
        for k, v in headers:
            if k.lower() not in ("transfer-encoding", "connection", "server", "date"):
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_HEAD = do_GET

    def do_CONNECT(self):
        Proxy.seen.append(("CONNECT", self.path))
        self.send_response(403)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


def serve(handler):
    s = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


JS = r"""
const [url, method] = process.argv.slice(1)
fetch(url, { method: method || 'GET', headers: { 'user-agent': 'wk-test' } }).then(async (r) => {
  const t = await r.text()
  console.log(JSON.stringify({ ok: true, status: r.status, body: t, url: r.url, redirected: r.redirected,
    ua: r.headers.get('x-seen-ua'), wrapped: !!fetch.__wkProxied }))
}, (e) => console.log(JSON.stringify({ ok: false, err: String(e), cause: String(e.cause || '') })))
"""


class Preload(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nodes = nodes()
        cls.origin = serve(Origin)
        cls.proxy = serve(Proxy)
        cls.o = f"http://127.0.0.1:{cls.origin.server_address[1]}"
        cls.p = f"http://127.0.0.1:{cls.proxy.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        for s in (cls.origin, cls.proxy):
            s.shutdown()
            s.server_close()

    def setUp(self):
        if not self.nodes:
            self.skipTest("no node binary found")
        Proxy.seen.clear()

    def run_node(self, node, url, method="GET", **env):
        e = {k: v for k, v in os.environ.items() if "proxy" not in k.lower() and k != "NODE_OPTIONS"}
        e.update(HTTP_PROXY=self.p, HTTPS_PROXY=self.p, NODE_OPTIONS="--require " + PRELOAD)
        e.update(env)
        r = subprocess.run([node, "-e", JS, url, method], capture_output=True, text=True, timeout=60, env=e)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_get_goes_through_the_proxy_with_redirects(self):
        for v, node in self.nodes:
            with self.subTest(node=v):
                Proxy.seen.clear()
                out = self.run_node(node, self.o + "/redirect")
                native = int(v[1:].split(".")[0]) >= 24
                self.assertTrue(out["ok"], out)
                self.assertEqual((out["status"], out["body"]), (200, "binary-bytes"))
                self.assertTrue(out["redirected"])
                self.assertEqual(out["url"], self.o + "/file")
                self.assertEqual(out["ua"], "wk-test")                       # request headers pass through
                self.assertIn(("GET", self.o + "/file"), Proxy.seen)          # through the proxy, not direct
                if not native:
                    self.assertTrue(out["wrapped"])

    def test_https_uses_connect(self):
        for v, node in self.nodes:
            with self.subTest(node=v):
                Proxy.seen.clear()
                out = self.run_node(node, "https://example.invalid/x.tar.gz")
                self.assertFalse(out["ok"])                                  # the stub refuses the tunnel
                self.assertIn(("CONNECT", "example.invalid:443"), Proxy.seen)

    def test_no_proxy_head_and_404_behave_like_fetch(self):
        for v, node in self.nodes:
            with self.subTest(node=v):
                Proxy.seen.clear()
                out = self.run_node(node, self.o + "/file", NO_PROXY="127.0.0.1")
                self.assertEqual(out["body"], "binary-bytes")
                self.assertEqual(Proxy.seen, [])                             # direct
                out = self.run_node(node, self.o + "/missing")
                self.assertEqual((out["ok"], out["status"]), (True, 404))   # an HTTP error is a response
                out = self.run_node(node, self.o + "/file", "HEAD")
                self.assertEqual((out["status"], out["body"]), (200, ""))

    def test_native_env_proxy_is_left_to_node(self):
        """Node 24+ with NODE_USE_ENV_PROXY=1 proxies fetch itself: the preload stays out."""
        for v, node in self.nodes:
            if int(v[1:].split(".")[0]) < 24:
                continue
            with self.subTest(node=v):
                Proxy.seen.clear()
                out = self.run_node(node, self.o + "/file", NODE_USE_ENV_PROXY="1")
                self.assertNotIn("wrapped", out)          # Node's own proxy agent tunnels; the stub refuses
                host = self.o.split("//")[1]
                self.assertIn(("CONNECT", host), Proxy.seen)                 # Node's own agent, not ours

    def test_inert_without_a_proxy(self):
        v, node = self.nodes[0]
        e = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        e["NODE_OPTIONS"] = "--require " + PRELOAD
        r = subprocess.run([node, "-e", "console.log(!!fetch.__wkProxied)"], capture_output=True, text=True,
                           timeout=60, env=e)
        self.assertEqual(r.stdout.strip(), "false")


class Wiring(unittest.TestCase):
    def test_node_options_gets_the_preload_once(self):
        out = toolenv.proxy_env({"HTTPS_PROXY": "http://localhost:1"})
        self.assertEqual(out["NODE_OPTIONS"], "--require " + toolenv.PRELOAD)
        out = toolenv.proxy_env({"HTTPS_PROXY": "http://localhost:1", "NODE_OPTIONS": "--max-old-space-size=4096"})
        self.assertEqual(out["NODE_OPTIONS"], "--max-old-space-size=4096 --require " + toolenv.PRELOAD)
        again = toolenv.proxy_env({"HTTPS_PROXY": "http://localhost:1", "NODE_OPTIONS": out["NODE_OPTIONS"]})
        self.assertNotIn("NODE_OPTIONS", again)
        self.assertNotIn("NODE_OPTIONS", toolenv.proxy_env({}))                     # outside the sandbox: none
        self.assertTrue(os.path.isfile(toolenv.PRELOAD))


if __name__ == "__main__":
    unittest.main()
