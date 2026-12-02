"""The live task log (2026-11-29, proposal "worker status tracking and agent-initiated restart", item 1.4).

Each worker run's output goes to <agent data>/tasks/logs/<task id>.log while it runs, so the agent can
follow it (task.py tail <id>) and an interrupted or killed run still leaves a record. The worker runs
`claude -p --output-format stream-json --verbose` under wkrun, which writes the stream to a file (B9.1);
the dispatcher follows that file line by line (follow()) and
writes a readable rendering here (the assistant's text, each tool call with a short summary of its
input, the start of each tool result, the final result), flushed after every event, so the file's
mtime is the worker's last output (the heartbeat's "last output", and the stall alarm, item 1.3).
A stdout line that is not JSON (an older claude, a stand-in in tests) is logged as it is and counts
as report text.

Nothing secret is written: every block goes through redact() first, which removes the run's own
token values (the GH_TOKEN the worker gets), the token shapes the outgoing-commit secret scan knows
(secretscan.TOKENS: GitHub, Anthropic, OpenAI, AWS, Slack, Google), private key blocks, and
high-entropy values assigned to names like token, secret or password. Tool results are cut to
RESULT_CHARS, so whole files the worker reads are never copied in.

Size: a log over CAP bytes is rotated once (<id>.log.1, replacing an older one), so a task keeps at
most 2 x CAP and the newest output is always in <id>.log. Retention: prune() removes logs not
written for KEEP_DAYS days, except those of running tasks (the dispatcher's housekeeping, hourly).
Files are 0640 in a 0750 dir, like the rest of tasks/."""
import json, os, re, threading, time

import secretscan

CAP = 4 * 1024 * 1024
KEEP_DAYS = 14
RESULT_CHARS = 600                         # of each tool result
INPUT_CHARS = 300                          # of each tool call's input summary
REDACTED = "[REDACTED]"
LOG_NAME = re.compile(r"^(T[0-9]{14}-[0-9a-f]{6})\.log(\.1)?$")
KEY_BLOCK = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----.*?"
                       r"(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----|\Z)", re.S)


def path(logs_dir, tid):
    return os.path.join(logs_dir, tid + ".log")


def redact(text, secrets=()):
    """`text` with the given secret values and anything shaped like a secret replaced."""
    for s in secrets:
        if s and len(s) >= 8:
            text = text.replace(s, REDACTED)
    text = KEY_BLOCK.sub("[REDACTED private key block]", text)
    for _kind, rx in secretscan.TOKENS:
        text = rx.sub(REDACTED, text)

    def assign(m):
        v = m.group(2)
        if secretscan.PLACEHOLDER.search(v) or not (re.search(r"[A-Za-z]", v) and re.search(r"[0-9]", v)
                                                    and secretscan.entropy(v) > 4.2):
            return m.group(0)
        return m.group(0)[:m.start(2) - m.start(0)] + REDACTED + m.group(0)[m.end(2) - m.start(0):]
    return secretscan.ASSIGN.sub(assign, text)


def _cut(s, n):
    s = str(s)
    return s if len(s) <= n else s[:n] + f" ... ({len(s) - n} more characters)"


def _tool_input(name, inp):
    if not isinstance(inp, dict):
        return _cut(inp, INPUT_CHARS)
    for k in ("command", "file_path", "path", "pattern", "url", "description", "prompt"):
        if isinstance(inp.get(k), str):
            return _cut(" ".join(inp[k].split()) if k == "command" else inp[k], INPUT_CHARS)
    return _cut(json.dumps(inp, ensure_ascii=False), INPUT_CHARS)


def _result_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") if isinstance(c, dict) and c.get("type") == "text" else
                         (f"[{c.get('type')}]" if isinstance(c, dict) else str(c)) for c in content)
    return "" if content is None else str(content)


def render(event):
    """[(label, text)] for one stream-json event; [] for those not worth a line."""
    if not isinstance(event, dict):
        return []
    t = event.get("type")
    if t == "system" and event.get("subtype") == "init":
        return [("session", f"started (model {event.get('model')}, cwd {event.get('cwd')})")]
    msg = event.get("message") if isinstance(event.get("message"), dict) else {}
    content = msg.get("content") if isinstance(msg.get("content"), list) else []
    out = []
    if t == "assistant":
        for c in content:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "text" and str(c.get("text") or "").strip():
                out.append(("assistant", str(c["text"]).rstrip()))
            elif c.get("type") == "tool_use":
                out.append(("tool", f"{c.get('name')}: {_tool_input(c.get('name'), c.get('input'))}"))
    elif t == "user":
        for c in content:
            if isinstance(c, dict) and c.get("type") == "tool_result":
                txt = _cut(_result_text(c.get("content")).rstrip(), RESULT_CHARS)
                out.append(("error" if c.get("is_error") else "result", txt or "(empty)"))
    elif t == "result":
        out.append(("finished", f"{event.get('subtype')}{' (error)' if event.get('is_error') else ''}, "
                                f"{event.get('num_turns')} turns, {round((event.get('duration_ms') or 0) / 1000)} s"))
    return out


class TaskLog:
    """One run's log. feed() takes the worker's stdout lines (bytes); report() is the run's report:
    the final result event's text, else the plain (non-JSON) lines, as `--output-format text` gave."""

    def __init__(self, file, secrets=(), cap=CAP, clock=time.time):
        self.file, self.secrets, self.cap, self.clock = file, [s for s in secrets if s], cap, clock
        self.offset = 0                    # bytes of a followed stream file fed so far (follow())
        self.detach = False                # B9.2: a handover: follow() leaves a partial last line unread
        os.makedirs(os.path.dirname(file), mode=0o750, exist_ok=True)
        self._lock = threading.Lock()
        self.result, self.plain, self.fh = None, [], None
        self._open()

    def _open(self):
        self.fh = open(os.open(self.file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640), "a", encoding="utf-8")
        self.size = self.fh.tell()

    def _rotate(self):
        self.fh.close()
        os.replace(self.file, self.file + ".1")
        self._open()
        self._put(f"{self._stamp()} (log rotated at {self.cap} bytes: earlier output is in "
                  f"{os.path.basename(self.file)}.1)\n")

    def _stamp(self):
        return time.strftime("%H:%M:%SZ", time.gmtime(self.clock()))

    def _put(self, s):
        self.fh.write(s)
        self.size += len(s.encode("utf-8", "replace"))

    def write(self, label, text):
        text = redact(str(text), self.secrets)
        lines = text.split("\n")
        block = f"{self._stamp()} {label}: {lines[0]}\n" + "".join(f"    {ln}\n" for ln in lines[1:])
        with self._lock:
            if self.fh is None:
                return
            try:
                if self.size and self.size + len(block) > self.cap:
                    self._rotate()
                self._put(block)
                self.fh.flush()
            except (OSError, ValueError):
                pass                       # never fail a run over its log

    def note(self, text):
        self.write("dispatcher", text)

    def feed(self, raw):
        line = raw.decode("utf-8", "replace").rstrip("\r\n") if isinstance(raw, bytes) else str(raw).rstrip("\n")
        if not line.strip():
            return
        try:
            ev = json.loads(line)
        except ValueError:
            ev = None
        if not isinstance(ev, dict) or "type" not in ev:
            self.plain.append(line)
            self.write("output", line)
            return
        if ev.get("type") == "result" and isinstance(ev.get("result"), str):
            self.result = ev["result"]
        for label, text in render(ev):
            self.write(label, text)

    def replay(self, file, upto):
        """B9.2, an adopted run: rebuild the report's state (the result event, the plain lines) from the
        first `upto` bytes of the stream, which an earlier dispatcher already logged; nothing is written."""
        try:
            with open(file, "rb") as fh:
                data = fh.read(max(0, upto))
        except OSError:
            return
        for raw in data.split(b"\n"):
            line = raw.decode("utf-8", "replace").rstrip("\r")
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                ev = None
            if not isinstance(ev, dict) or "type" not in ev:
                self.plain.append(line)
            elif ev.get("type") == "result" and isinstance(ev.get("result"), str):
                self.result = ev["result"]

    def pump(self, stream):
        """Read `stream` (the worker's stdout) to its end; for a thread."""
        try:
            for raw in iter(stream.readline, b""):
                try:
                    self.feed(raw)
                except Exception:          # one bad line never stops the reading (the pipe must drain)
                    pass
        except (OSError, ValueError):
            pass

    def _feed_one(self, raw, size):
        self.offset += size
        try:
            self.feed(raw)
        except Exception:                  # one bad line never stops the reading
            pass

    def _feed_lines(self, buf, final=False):
        """Feed the whole lines in `buf` (and, when `final`, a last one without a newline); returns
        what is left."""
        *lines, rest = buf.split(b"\n")
        for raw in lines:
            self._feed_one(raw, len(raw) + 1)
        if final and rest:
            self._feed_one(rest, len(rest))
            rest = b""
        return rest

    def follow(self, file, done, offset=0, poll=0.25):
        """Follow `file` (the stream wkrun writes, B9.1: the worker no longer writes to a pipe) from
        byte `offset` until `done` (a threading.Event) is set and nothing more is there; for a thread.
        Whole lines are fed as they come; a last line without a newline is fed at the end. self.offset
        is the byte offset of everything fed so far (B9.2 persists it, so the next dispatcher resumes
        there)."""
        self.offset, buf, fh = offset, b"", None
        try:
            while True:
                if fh is None:
                    try:
                        fh = open(file, "rb")
                        fh.seek(self.offset)
                    except OSError:
                        fh = None
                chunk = fh.read(65536) if fh is not None else b""
                if chunk:
                    buf = self._feed_lines(buf + chunk)
                    continue
                if done.is_set():
                    if fh is not None:
                        buf += fh.read()
                    self._feed_lines(buf, final=not self.detach)
                    return
                done.wait(poll)
        except (OSError, ValueError):
            pass
        finally:
            if fh is not None:
                fh.close()

    def report(self):
        if self.result is not None:
            return self.result if self.result.endswith("\n") or not self.result else self.result + "\n"
        return "".join(p + "\n" for p in self.plain)

    def close(self):
        with self._lock:
            if self.fh is not None:
                try:
                    self.fh.close()
                except OSError:
                    pass
                self.fh = None


def prune(logs_dir, running=(), now=None, keep_days=KEEP_DAYS):
    """Remove task logs not written for `keep_days` days, except running tasks'. Returns the names removed."""
    now = time.time() if now is None else now
    gone = []
    try:
        names = os.listdir(logs_dir)
    except OSError:
        return gone
    for n in sorted(names):
        m = LOG_NAME.match(n)
        if not m or m.group(1) in running:
            continue
        p = os.path.join(logs_dir, n)
        try:
            if now - os.lstat(p).st_mtime > keep_days * 86400:
                os.unlink(p)
                gone.append(n)
        except OSError:
            continue
    return gone
