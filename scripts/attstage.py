"""Stage attachments of in-scope messages into <home>/attachments/ (host side, never the agent).

signal-cli keeps every attachment it downloads in its own store
(~/.local/share/signal-cli/attachments), which the agent's sandbox cannot read. scope-filter.py
calls stage_line() for each line it has just written to messages.jsonl, so only the configured
chats (the allowlist scope-filter decided on) ever reach this module. Each acceptable attachment
is copied to <home>/attachments/<msg ts>-<n>-<sanitised name><ext> (mode 0444) with a
<file>.meta.json sidecar: sender uuid, whether the sender is the owner, chat, message ts,
content type, size and sha256. The home is read-only to the agent's session, so the agent can
read these files but never write or replace them.

Refused attachments are not copied; each refusal is appended to <home>/attachments/refused.jsonl
with its reason. Limits (config.json "attachments", all optional, clamped to hard ceilings):
  max_bytes        per file, checked against the real size on disk   (default 10 MB)
  max_total_bytes  oldest staged files are pruned beyond this        (default 200 MB)
  max_files        and beyond this many files                        (default 500)
  enabled          false turns staging off                           (default true)

Only these content types are staged, under the extension this module picks (never the sender's):
text/plain, text/markdown, application/json (UTF-8 text without NUL bytes), application/pdf,
image/jpeg, image/png, image/gif, image/webp (magic bytes must match). Everything else (video,
archives, HEIC, executables, scripts) is refused, as is any file name with a script or
executable extension.

Nothing here may break capture: stage_line() never raises, and scope-filter.py has already
written the message line before calling it.
"""
import hashlib, json, os, re, stat, time

MB = 1024 * 1024
DEFAULTS = {"enabled": True, "max_bytes": 10 * MB, "max_total_bytes": 200 * MB, "max_files": 500}
CEILINGS = {"max_bytes": 50 * MB, "max_total_bytes": 2048 * MB, "max_files": 5000}
REFUSED_LOG_MAX = 1 * MB                 # refused.jsonl is trimmed to its newest lines beyond this

# content type -> (staged extension, check of the first bytes / whole content)
TYPES = {
    "text/plain": ".txt",
    "text/markdown": ".md",
    "application/json": ".json",
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
ALIASES = {"image/jpg": "image/jpeg", "text/x-markdown": "text/markdown"}
TEXT_TYPES = {"text/plain", "text/markdown", "application/json"}

# A file NAME carrying any of these extensions (anywhere after the first dot) is refused,
# whatever content type it claims.
BAD_EXT = set("""
sh bash zsh ksh csh fish command exe com bat cmd ps1 psm1 psd1 vbs vbe js mjs cjs jse ts wsf wsh
hta msi msp mst scr pif cpl dll so dylib sys drv apk aab xapk jar war ear class dex bin elf run
out app dmg pkg deb rpm snap flatpak appimage iso img py pyc pyo pyw pyz pl pm rb php phtml lua
tcl jsp asp aspx cgi html htm xhtml shtml svg svgz lnk url desktop reg inf scf gadget msc ws
""".split())

ID_RE = re.compile(r"[A-Za-z0-9._-]{1,200}")


def limits(cfg):
    """The "attachments" block of config.json -> limits dict. Bad values fall back to defaults."""
    out = dict(DEFAULTS)
    block = cfg.get("attachments") if isinstance(cfg, dict) else None
    if not isinstance(block, dict):
        return out
    if block.get("enabled") is False:
        out["enabled"] = False
    for k, ceiling in CEILINGS.items():
        v = block.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            out[k] = min(v, ceiling)
    return out


def store_dir():
    return os.path.expanduser("~/.local/share/signal-cli/attachments")


def norm_type(ctype):
    t = str(ctype or "").split(";", 1)[0].strip().lower()
    return ALIASES.get(t, t)


def name_exts(filename):
    """Every dot-separated suffix of a file name, lower-case ("a.tar.gz" -> {"tar", "gz"})."""
    base = re.split(r"[/\\]", str(filename or ""))[-1]
    parts = base.strip().strip(".").lower().split(".")
    return {p.strip() for p in parts[1:] if p.strip()}


def safe_stem(filename):
    """A short, inert stem from the sender's file name: [A-Za-z0-9_-] only, no dots at all."""
    base = re.split(r"[/\\]", str(filename or ""))[-1]
    stem = base.split(".", 1)[0] if not base.startswith(".") else base.lstrip(".").split(".", 1)[0]
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_-")[:60]
    return stem or "attachment"


def content_ok(ctype, head, data=None):
    """Does the content match its claimed type? `head` is the first bytes, `data` the whole file."""
    if ctype == "application/pdf":
        return head.startswith(b"%PDF-")
    if ctype == "image/png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if ctype == "image/jpeg":
        return head.startswith(b"\xff\xd8\xff")
    if ctype == "image/gif":
        return head.startswith((b"GIF87a", b"GIF89a"))
    if ctype == "image/webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if ctype in TEXT_TYPES:
        if data is None or b"\x00" in data:
            return False
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return False
        if ctype == "application/json":
            try:
                json.loads(text)
            except ValueError:
                return False
        return True
    return False


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _attachment_sets(env):
    """(dataMessage-like dict, destination uuid or None) for each part that can carry attachments."""
    out = []
    dm = env.get("dataMessage")
    if isinstance(dm, dict):
        out.append((dm, None))
    edit = (env.get("editMessage") or {}).get("dataMessage") if isinstance(env.get("editMessage"), dict) else None
    if isinstance(edit, dict):
        out.append((edit, None))
    sync = env.get("syncMessage")
    sent = sync.get("sentMessage") if isinstance(sync, dict) else None
    if isinstance(sent, dict):
        out.append((sent, str(sent.get("destinationUuid") or sent.get("destination") or "").lower()))
    return out


def _chat(part, dest, src, scope):
    labels = scope.get("labels") or {}
    gid = (part.get("groupInfo") or {}).get("groupId") if isinstance(part.get("groupInfo"), dict) else None
    if gid:
        return labels.get(gid, "group")
    return labels.get(dest or src, "direct")


class Refused(Exception):
    pass


def _read_source(aid, lim):
    """Open attachment `aid` in signal-cli's store safely and return its bytes."""
    if not isinstance(aid, str) or not ID_RE.fullmatch(aid) or aid.startswith(".") or ".." in aid:
        raise Refused("attachment id is not a plain file name")
    try:
        dfd = os.open(store_dir(), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        raise Refused("attachment store not found")
    try:
        try:
            fd = os.open(aid, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
        except FileNotFoundError:
            raise Refused("not in the store (not downloaded)")
        except OSError as e:
            raise Refused(f"cannot open in the store ({e.__class__.__name__}; symlink?)")
    finally:
        os.close(dfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Refused("not a regular file")
        if st.st_size > lim["max_bytes"]:
            raise Refused(f"too large ({st.st_size} bytes on disk, cap {lim['max_bytes']})")
        chunks, total = [], 0
        while True:
            b = os.read(fd, 1 << 20)
            if not b:
                break
            total += len(b)
            if total > lim["max_bytes"]:
                raise Refused(f"too large (over {lim['max_bytes']} bytes read)")
            chunks.append(b)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _write_new(path, data, mode):
    """Create `path` (must not exist, never through a symlink) with `data`, then set `mode`."""
    tmp = os.path.join(os.path.dirname(path), f".tmp-{os.getpid()}-{os.path.basename(path)}")
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fchmod(fd, mode)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _dest_dir(home):
    d = os.path.join(home, "attachments")
    try:
        os.mkdir(d, 0o750)
    except FileExistsError:
        pass
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(f"{d} is not a directory")
    return d


def _log_refusal(d, rec):
    p = os.path.join(d, "refused.jsonl")
    try:
        if os.lstat(p).st_size > REFUSED_LOG_MAX:
            with open(p, "rb") as fh:
                keep = fh.read().splitlines(keepends=True)[-500:]
            _write_new(p, b"".join(keep), 0o640)
    except FileNotFoundError:
        pass
    fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o640)
    try:
        os.write(fd, (json.dumps(rec, sort_keys=True) + "\n").encode())
    finally:
        os.close(fd)


def staged_files(d):
    """[(mtime_ns, name, size)] of the staged files in `d` (not sidecars or logs), oldest first."""
    out = []
    for n in os.listdir(d):
        if n.startswith(".") or n.endswith(".meta.json") or n == "refused.jsonl":
            continue
        try:
            st = os.lstat(os.path.join(d, n))
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            out.append((st.st_mtime_ns, n, st.st_size))
    return sorted(out)


def prune(d, lim):
    files = staged_files(d)
    total = sum(f[2] for f in files)
    while files and (len(files) > lim["max_files"] or total > lim["max_total_bytes"]):
        _, n, size = files.pop(0)
        for p in (os.path.join(d, n), os.path.join(d, n + ".meta.json")):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass
        total -= size


def stage_envelope(env, scope, home, log=lambda m: None):
    """Stage the attachments of one in-scope envelope. Returns a list of (status, detail)."""
    lim = scope.get("attach") or DEFAULTS
    if not lim.get("enabled", True):
        return []
    src = str(env.get("sourceUuid") or env.get("source") or "").lower()
    owners = scope.get("owners") or frozenset()
    results, d, staged = [], None, False
    for part, dest in _attachment_sets(env):
        atts = part.get("attachments")
        if not isinstance(atts, list) or not atts:
            continue
        ts = _int(part.get("timestamp")) or _int(env.get("timestamp")) or 0
        chat = _chat(part, dest, src, scope)
        for n, att in enumerate(atts):
            if d is None:
                d = _dest_dir(home)
            rec = {"sender_uuid": src, "sender_is_owner": src in owners, "chat": chat, "msg_ts": ts,
                   "index": n, "staged_at": int(time.time() * 1000)}
            try:
                if not isinstance(att, dict):
                    raise Refused("malformed attachment entry")
                rec["attachment_id"] = str(att.get("id") or "")[:200]
                rec["filename"] = str(att.get("filename") or "")[:200]
                ctype = norm_type(att.get("contentType"))
                rec["content_type"] = ctype
                if ctype not in TYPES:
                    raise Refused(f"content type {ctype or 'missing'!r} is not allowed")
                bad = name_exts(att.get("filename")) & BAD_EXT
                bad |= name_exts(att.get("id")) & BAD_EXT
                if bad:
                    raise Refused(f"file name has a disallowed extension ({', '.join(sorted(bad))})")
                claimed = _int(att.get("size"))
                if claimed is not None and claimed > lim["max_bytes"]:
                    raise Refused(f"too large (claims {claimed} bytes, cap {lim['max_bytes']})")
                data = _read_source(att.get("id"), lim)
                if not content_ok(ctype, data[:16], data):
                    raise Refused(f"content does not match {ctype}")
                name = f"{ts}-{n}-{safe_stem(att.get('filename') or att.get('id'))}{TYPES[ctype]}"
                path = os.path.join(d, name)
                rec.update(file=name, size=len(data), sha256=hashlib.sha256(data).hexdigest())
                if os.path.lexists(path):
                    results.append(("exists", name))     # the same line seen again: keep the first copy
                    continue
                _write_new(path, data, 0o444)
                _write_new(path + ".meta.json", (json.dumps(rec, indent=1, sort_keys=True) + "\n").encode(), 0o444)
                staged = True
                results.append(("staged", name))
            except Refused as e:
                rec["refused"] = str(e)
                rec.pop("file", None)
                _log_refusal(d, rec)
                results.append(("refused", str(e)))
    if staged:
        prune(d, lim)
    return results


def stage_line(line, scope, home, log=lambda m: None):
    """scope-filter.py's entry point: a raw in-scope line (bytes). Never raises."""
    try:
        obj = json.loads(line)
        env = obj.get("envelope") or (obj.get("params") or {}).get("envelope")
        if not isinstance(env, dict):
            return []
        results = stage_envelope(env, scope, home, log)
        for status, detail in results:
            if status != "exists":
                log(f"attachment {status}: {detail}")
        return results
    except Exception as e:
        log(f"attachment staging failed ({e.__class__.__name__}: {e}); message kept")
        return []
