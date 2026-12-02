"""B9.13: the environment a systemd user unit gives the dispatcher, read from the unit file and its drop-ins, and
the dirs that environment makes worker/start.sh use. worker-deploy compares them with its own before it acts: it
reads status.json, leader.json and worker.log from its own dirs, so a unit that runs the dispatcher on other
dirs would make it watch the wrong files (docs/OPERATING.md "Deploying with worker-deploy", B9.13).

Only what this harness writes is read: `Environment=` lines in the [Service] section of the unit file, then of
`<unit file>.d/*.conf` in lexical order of the file name. Per systemd: an assignment line may hold several
space-separated assignments, each double- or single-quoted (or not) with C escapes; a later assignment of a
variable overrides an earlier one; an empty `Environment=` drops every earlier assignment; `%%` is `%` and `%h`
the home dir; a trailing backslash continues the line. `EnvironmentFile=`, other specifiers and drop-in dirs
elsewhere are not read; each is reported as a note. Stdlib only, no side effects."""
import glob, os, re

KEYS = ("SIGNAL_AGENT_HOME", "SIGNAL_AGENT_DATA", "SW_STATE_DIR", "SW_RO_DIR", "SW_UNIT_PREFIX",
        "SW_HANDOVER_DEFER_SECONDS")
PATH_KEYS = KEYS[:4]
DEFER_DEFAULT = 600                             # worker/dispatch.py HANDOVER_DEFER
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ESC = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "s": " ", "\\": "\\",
        '"': '"', "'": "'"}


def _specifiers(value, home, notes):
    out, i = [], 0
    while i < len(value):
        c = value[i]
        if c == "%" and i + 1 < len(value):
            n = value[i + 1]
            if n == "%":
                out.append("%")
            elif n == "h" and home:
                out.append(home)
            else:
                notes.append(f"specifier %{n} not expanded")
                out.append(c + n)
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def split_words(value):
    """systemd's extract_first_word(UNQUOTE | CUNESCAPE) over a whole rvalue. ValueError on an open quote."""
    words, cur, quote, inword, i = [], [], None, False, 0
    while i < len(value):
        c = value[i]
        if c == "\\" and i + 1 < len(value):
            n = value[i + 1]
            if n == "x" and re.fullmatch(r"[0-9A-Fa-f]{2}", value[i + 2:i + 4]):
                cur.append(chr(int(value[i + 2:i + 4], 16)))
                i += 4
            else:
                cur.append(_ESC.get(n, n))
                i += 2
            inword = True
            continue
        if quote:
            if c == quote:
                quote = None
            else:
                cur.append(c)
        elif c in "\"'":
            quote, inword = c, True
        elif c.isspace():
            if inword:
                words.append("".join(cur))
                cur, inword = [], False
        else:
            cur.append(c)
            inword = True
        i += 1
    if quote:
        raise ValueError(f"unterminated {quote} quote")
    if inword:
        words.append("".join(cur))
    return words


def _lines(text):
    """(key, value) of every assignment in [Service], continuation lines joined, comments skipped."""
    section, pending = None, ""
    for raw in text.splitlines():
        line = pending + raw.strip() if pending else raw.strip()
        pending = ""
        if line.endswith("\\"):
            pending = line[:-1] + " "
            continue
        if not line or line[0] in "#;":
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        if section == "Service" and "=" in line:
            k, v = line.split("=", 1)
            yield k.strip(), v.strip()
    if pending.strip() and section == "Service" and "=" in pending:
        k, v = pending.split("=", 1)
        yield k.strip(), v.strip()


def apply(text, env, home=None, notes=None, source="", sources=None):
    """Apply one file's [Service] Environment= lines to `env` (in place); note what is not read."""
    notes = [] if notes is None else notes
    for k, v in _lines(text):
        if k == "EnvironmentFile":
            notes.append(f"{source}: EnvironmentFile={v} is not read")
            continue
        if k != "Environment":
            continue
        if not v:                                  # an empty assignment resets the list
            env.clear()
            if sources is not None:
                sources.clear()
            continue
        try:
            words = split_words(_specifiers(v, home, notes))
        except ValueError as e:
            notes.append(f"{source}: Environment={v[:60]} ignored ({e})")
            continue
        for w in words:
            name, eq, val = w.partition("=")
            if not eq or not _NAME.fullmatch(name):
                notes.append(f"{source}: {w[:60]!r} is not an assignment, ignored")
                continue
            env[name] = val
            if sources is not None:
                sources[name] = source
    return env


def dropins(unit_file):
    return sorted(glob.glob(os.path.join(glob.escape(unit_file + ".d"), "*.conf")), key=os.path.basename)


def unit_env(unit_file, text=None, home=None):
    """(env, sources, notes, files): the unit's own Environment= (from `text` when given, as for a unit about to
    be written, else the file) and then every drop-in's. `sources[name]` is the file that set it last."""
    env, sources, notes = {}, {}, []
    if text is None:
        with open(unit_file, encoding="utf-8") as fh:
            text = fh.read()
    name = os.path.basename(unit_file)
    apply(text, env, home, notes, name, sources)
    files = [unit_file]
    for p in dropins(unit_file):
        with open(p, encoding="utf-8") as fh:
            apply(fh.read(), env, home, notes, os.path.join(name + ".d", os.path.basename(p)), sources)
        files.append(p)
    return env, sources, notes, files


def normalize(key, value):
    if key in PATH_KEYS:
        return os.path.normpath(value) if value else ""
    if key == "SW_HANDOVER_DEFER_SECONDS":
        try:
            return f"{float(value):g}"
        except (TypeError, ValueError):
            return str(value)
    return value or ""


def effective(env, home):
    """What worker/start.sh (and dispatch.py, for the defer) makes of `env`: an unset or empty variable is its
    default, exactly as `${VAR:-default}` there."""
    agent_home = env.get("SIGNAL_AGENT_HOME") or os.path.join(home, ".signal-agent")
    out = {"SIGNAL_AGENT_HOME": agent_home,
           "SIGNAL_AGENT_DATA": env.get("SIGNAL_AGENT_DATA") or agent_home + "-data",
           "SW_STATE_DIR": env.get("SW_STATE_DIR") or os.path.join(home, ".local", "state", "signal-worker"),
           "SW_RO_DIR": env.get("SW_RO_DIR") or os.path.join(home, ".signal-worker-ro"),
           "SW_UNIT_PREFIX": env.get("SW_UNIT_PREFIX") or "",
           "SW_HANDOVER_DEFER_SECONDS": env.get("SW_HANDOVER_DEFER_SECONDS") or DEFER_DEFAULT}
    return {k: normalize(k, v) for k, v in out.items()}


def differences(unit_eff, own):
    """[(key, unit value, own value)] for every key whose normalized values differ."""
    return [(k, unit_eff.get(k, ""), normalize(k, own.get(k))) for k in KEYS
            if unit_eff.get(k, "") != normalize(k, own.get(k))]
