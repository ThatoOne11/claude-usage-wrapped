#!/usr/bin/env python3
"""Claude Code usage hook.

Wired to Stop, PreCompact and SessionEnd. Reads the hook JSON from stdin,
detaches straight away (fork, exit 0, nothing on stdout) and in the
background:

  * reads only the transcript bytes since the last offset for this session
    (state under ~/.claude/usage-hook/state/);
  * works out per-turn token deltas, chat size, model, Claude Code version,
    cwd, git branch and prompts since the last compact;
  * builds `turn` / `compact` / `session_end` / `transcript_chunk` envelopes
    (docs/ingest-contract.md), with secrets stripped using the shared
    patterns (shared/secret-patterns.json, installed next to this script);
  * writes them to a local outbox and drains the outbox to the ingest
    function (10 s timeout per request).

Standard library only, Python 3.8+, so it runs on the Mac (Xcode or
python.org Python) and the cloud Linux image with no extra installs.
"""

import errno
import fcntl
import hashlib
import json
import os
import re
import sys
import time

HOOK_VERSION = "1.1.0"           # 1.1.0: subagent usage
CONTRACT_VERSION = 1

MAX_CHUNK_TEXT = 3 * 1024 * 1024     # JSON-encoded text per chunk (>= raw text): <= 3 MiB
MAX_BODY = 5000000                   # encoded envelope; under both 5 MB and 5 MiB
OUTBOX_MAX_BYTES = 50 * 1024 * 1024
OUTBOX_MAX_AGE = 14 * 24 * 3600
REJECTED_MAX_FILES = 200
HTTP_TIMEOUT = 10
DRAIN_MAX_SECONDS = 60
DRAIN_MAX_FILES = 500
DRAIN_LOCK_WAIT_SECONDS = 20
PAGE_BYTES = 20 * 1024 * 1024        # transcript bytes queued per page, so one run can't overflow the outbox
RUN_MAX_SECONDS = 300                # one detached run pages/drains for at most this long
CATCH_UP_SESSIONS = 5                # other sessions (e.g. ended ones) a run may catch up
MAX_CONSECUTIVE_5XX = 3              # this many 5xx in a row = an outage: stop the drain
FAIL_MOVE_COUNT = 5                  # an envelope that failed (5xx/network) this often...
FAIL_MOVE_AGE = 3600                 # ...over more than this many seconds goes to the back of the queue
MARKER = "[REDACTED:"
LOCK_WAIT_SECONDS = 30
COMPACT_WAIT_SECONDS = 180
COMPACT_POLL_SECONDS = 2
LOG_MAX_BYTES = 1024 * 1024
MSG_MEMORY = 64       # assistant message ids remembered for usage dedupe across runs
TOOL_MEMORY = 256
PROMPT_ID_MEMORY = 512        # promptId -> prompt, so subagent requests find their parent prompt
SUBAGENT_MID_MEMORY = 2048    # subagent message ids already sent (never sent twice)
SUBAGENT_STALE_SECONDS = 600  # an agent file untouched this long is finished, even without meta

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
CLOUD_SESSION_RE = re.compile(r"^session_[A-Za-z0-9]{6,}$")

# User lines whose text starts with one of these are written by Claude Code
# or the host app, not typed by the person.
NOT_A_PROMPT_PREFIXES = (
    "<command-name>", "<command-message>", "<command-args>",
    "<local-command-stdout>", "<local-command-stderr>", "<local-command-caveat>",
    "<bash-input>", "<bash-stdout>", "<bash-stderr>",
    "<system-reminder>", "<task-notification>", "<persisted-output>",
    "<tools-used-before-summary>", "<user-prompt-submit-hook>",
    "<cross-session-message", "<side-sessions-event", "<ci-monitor-event",
    "[Request interrupted by user",
)


# ---------------------------------------------------------------------------
# Paths, logging, small helpers
# ---------------------------------------------------------------------------

def base_dir():
    return os.path.join(os.path.expanduser("~"), ".claude", "usage-hook")


def path(*parts):
    return os.path.join(base_dir(), *parts)


def ensure_dirs():
    for d in (base_dir(), path("state"), path("outbox"), path("outbox", "rejected"), path("locks")):
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
        except OSError:
            pass


def log(msg):
    """One line to the local log. Never payload text."""
    try:
        p = path("hook.log")
        try:
            if os.path.getsize(p) > LOG_MAX_BYTES:
                os.replace(p, p + ".1")
        except OSError:
            pass
        line = "%s pid=%d %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S%z"), os.getpid(), msg)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except Exception:
        pass


def now_iso():
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".%03dZ" % int((t % 1) * 1000)


def write_json_atomic(p, obj, mode=0o600):
    tmp = "%s.tmp.%d" % (p, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as f:
        f.write(encoded(obj))
    os.replace(tmp, p)


def read_json(p, default=None):
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


class FileLock(object):
    """flock on a file under locks/. wait=0 means try once."""

    def __init__(self, name, wait):
        self.p = path("locks", name + ".lock")
        self.wait = wait
        self.fd = None

    def __enter__(self):
        self.fd = os.open(self.p, os.O_WRONLY | os.O_CREAT, 0o600)
        deadline = time.time() + self.wait
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise
                if time.time() >= deadline:
                    os.close(self.fd)
                    self.fd = None
                    return False
                time.sleep(0.1)

    def __exit__(self, *a):
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None


# ---------------------------------------------------------------------------
# Config, key, secret patterns
# ---------------------------------------------------------------------------

def load_config():
    cfg = read_json(path("config.json"), {}) or {}
    cfg.setdefault("endpoint", "")
    cfg.setdefault("key_mode", "file")             # "file" (laptop) or "placeholder" (cloud: proxy injects)
    cfg.setdefault("placeholder_key", "proxy-injected")
    cfg.setdefault("enabled", True)
    env_wait = os.environ.get("USAGE_HOOK_COMPACT_WAIT")
    if env_wait is not None:
        try:
            cfg["compact_wait_seconds"] = float(env_wait)
        except ValueError:
            pass
    cfg.setdefault("compact_wait_seconds", COMPACT_WAIT_SECONDS)
    return cfg


def load_key(cfg):
    if cfg.get("key_mode") == "placeholder":
        return cfg.get("placeholder_key") or "proxy-injected"
    try:
        with open(path("ingest-key"), "r", encoding="utf-8") as f:
            k = f.read().strip()
        return k or None
    except OSError:
        return None


_PATTERNS = None


def load_patterns():
    """Compile shared/secret-patterns.json (installed as secret-patterns.json).

    Returns a list of (type, compiled) or None if the file is missing or
    unusable (then no transcript text is sent).
    """
    global _PATTERNS
    if _PATTERNS is not None:
        return _PATTERNS or None
    p = os.environ.get("USAGE_HOOK_PATTERNS") or path("secret-patterns.json")
    data = read_json(p)
    if isinstance(data, dict):
        data = data.get("patterns")
    out = []
    if isinstance(data, list):
        for item in data:
            try:
                flags = 0
                for ch in str(item.get("flags") or ""):
                    if ch == "i":
                        flags |= re.IGNORECASE
                    elif ch not in "gu":          # g/u mean nothing to Python's re.sub
                        raise ValueError("flag %r" % ch)
                out.append((str(item["type"]), re.compile(str(item["regex"]), flags), bool(item.get("keep_group1"))))
            except Exception:
                log("secret patterns unusable: no transcript text will be sent")
                out = []   # a partly loaded pattern set is not a safe pattern set
                break
    _PATTERNS = out
    return out or None


def redact(text, patterns):
    """Drop NUL characters, then apply the shared patterns in order (docs/ingest-contract.md, Secrets):
    each match becomes [REDACTED:<type>], keeping group 1 when keep_group1.
    Returns (text, count)."""
    text = text.replace("\x00", "")     # NULs are stripped before redaction (and never stored)
    total = 0
    for typ, rx, keep in patterns:
        marker = "[REDACTED:%s]" % typ
        if keep:
            text, n = rx.subn(lambda m, mk=marker: (m.group(1) or "") + mk, text)
        else:
            text, n = rx.subn(lambda m, mk=marker: mk, text)
        total += n
    return text, total


# ---------------------------------------------------------------------------
# Transcript parsing
# ---------------------------------------------------------------------------

def usage_tuple(u):
    """(input, output, cache_read, cache_write_5m, cache_write_1h, chat_size)."""
    def n(k, src=None):
        v = (src if src is not None else u).get(k)
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0
    inp = n("input_tokens")
    out = n("output_tokens")
    cr = n("cache_read_input_tokens")
    cc = n("cache_creation_input_tokens")
    split = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else None
    if split:
        c5 = n("ephemeral_5m_input_tokens", split)
        c1 = n("ephemeral_1h_input_tokens", split)
        if c5 + c1 != cc:
            c5 = max(cc - c1, 0)
    else:
        c5, c1 = cc, 0
    return [inp, out, cr, c5, c1], inp + cr + cc


def strip_reminders(text):
    """Drop leading <system-reminder> blocks. The desktop app puts one in front
    of what the user typed, in the same message."""
    s = text
    while s.lstrip().startswith("<system-reminder>"):
        end = s.find("</system-reminder>")
        if end < 0:
            return ""
        s = s[end + len("</system-reminder>"):]
    return s


def prompt_text(msg):
    """Text of a real typed prompt, or None for tool results / meta / commands."""
    c = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(c, str):
        text = strip_reminders(c)
    elif isinstance(c, list):
        parts = []
        has_media = False
        for b in c:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "tool_result":
                return None
            if t == "text":
                part = strip_reminders(str(b.get("text") or ""))
                if part.strip():
                    parts.append(part)
            elif t in ("image", "document"):
                has_media = True
        text = "\n".join(parts)
        if not text.strip() and has_media:
            return ""
    else:
        return None
    s = text.lstrip()
    if not s:
        return None
    for p in NOT_A_PROMPT_PREFIXES:
        if s.startswith(p):
            return None
    return text


def is_real_prompt(o):
    if o.get("type") != "user":
        return None
    if o.get("isMeta") or o.get("isCompactSummary") or o.get("isSidechain") or o.get("isVisibleInTranscriptOnly"):
        return None
    if "toolUseResult" in o:
        return None
    return prompt_text(o.get("message"))


def iter_lines(data, base_offset):
    """Yield (start_offset, end_offset, obj_or_None) for each complete line."""
    pos = 0
    n = len(data)
    while pos < n:
        nl = data.find(b"\n", pos)
        if nl < 0:
            break
        raw = data[pos:nl]
        obj = None
        if raw.strip():
            try:
                obj = json.loads(raw.decode("utf-8"))
                if not isinstance(obj, dict):
                    obj = None
            except Exception:
                obj = False   # corrupt line
        yield base_offset + pos, base_offset + nl + 1, obj
        pos = nl + 1


def read_new_bytes(transcript, offset, max_bytes=None):
    """Return (complete_lines, start_offset, reset_flag, caught_up).

    With max_bytes, reads at most that much (more only if a single line is
    longer). caught_up is False when complete lines remain after the page.
    """
    try:
        size = os.path.getsize(transcript)
    except OSError:
        return b"", offset, False, True
    reset = False
    if size < offset:
        offset, reset = 0, True
    if size == offset:
        return b"", offset, reset, True
    want = size - offset
    paged = bool(max_bytes) and want > max_bytes
    with open(transcript, "rb") as f:
        f.seek(offset)
        data = f.read(max_bytes if paged else want)
        if paged and b"\n" not in data:
            # one line longer than a page: read on to its end
            while True:
                more = f.read(1024 * 1024)
                if not more:
                    break
                data += more
                if b"\n" in more:
                    break
    cut = data.rfind(b"\n")
    data = data[:cut + 1] if cut >= 0 else b""
    caught_up = True
    if paged and offset + len(data) < size:
        with open(transcript, "rb") as f:
            f.seek(offset + len(data))
            caught_up = b"\n" not in f.read(size - offset - len(data))
    return data, offset, reset, caught_up


def new_state(session_id):
    return {
        "v": 1,
        "session_id": session_id,
        "transcript_path": None,
        "offset": 0,
        "resets": 0,
        "corrupt_lines": 0,
        "turn_index": 0,             # real prompts seen since chat start
        "prompts_since_compact": 0,
        "last_prompt_uuid": None,
        "context_tokens": None,      # chat size after the last main-chain assistant message
        "model": None,
        "cc_version": None,
        "cwd": None,
        "git_branch": None,
        "title": None,
        "totals": [0, 0, 0, 0, 0],
        "tool_calls": 0,
        "msg_usage": {},
        "tool_ids": [],
        "pending_compact": None,
        "compactions": 0,
        "carry": None,               # usage with no open prompt turn yet (goes into the next prompt's turn)
        "behind": False,             # complete lines left unread after the last page
        "end_reason": None,          # SessionEnd seen; session_end goes once caught up
        "end_sent": True,
        "last_turn_ended_at": None,  # latest ended_at sent for this chat (continuation fallback)
        "prompt_ids": {},            # promptId seen in the main transcript -> [prompt uuid, turn_index]
        "subagents": {},             # agent file name -> {"offset", "prompt_id"}
        "subagent_mids": [],         # subagent message ids already sent
    }


def apply_lines(state, data, start, collect):
    """Walk complete lines, updating state. When collect is True also return
    the turn segments and boundary compactions found (Stop / SessionEnd);
    when False it is a read-only peek (PreCompact) on a copy of state.
    """
    segments = []
    boundaries = []
    cur = None
    msg_usage = state["msg_usage"]
    tool_ids = set(state["tool_ids"])
    tool_order = list(state["tool_ids"])

    def open_segment(off, ts, prompt_uuid, chars):
        seg = {
            "start_offset": off,
            "turn_key": prompt_uuid,
            "turn_index": state["turn_index"] - 1,   # 0-based position of the prompt
            "requests": {},                          # message id -> [model, tokens]
            "carried_requests": 0,
            "started_at": ts,
            "ended_at": ts,
            "tool_calls": 0,
            "user_prompt_chars": chars,
            "model": state["model"],
            "cc_version": state["cc_version"],
            "context_tokens": state["context_tokens"],
        }
        carry = state.get("carry")
        if carry:
            # Work that had no open prompt turn (a background task finishing
            # after the last Stop, lines written after Stop fired, work before
            # the first prompt) is billed to this turn, so turns = real prompts.
            for mid, req in carry["requests"].items():
                seg["requests"][mid] = req
            seg["carried_requests"] = len(carry["requests"])
            seg["tool_calls"] += carry.get("tool_calls", 0)
            state["carry"] = None
        segments.append(seg)
        return seg

    def add_usage(target, mid, model, delta, tools):
        if any(delta):
            req = target["requests"].setdefault(mid, [model, [0, 0, 0, 0, 0]])
            req[1] = [a + b for a, b in zip(req[1], delta)]
        target["tool_calls"] = target.get("tool_calls", 0) + tools

    for off, end, o in iter_lines(data, start):
        if o is False:
            state["corrupt_lines"] += 1
            continue
        if not o:
            continue
        ts = o.get("timestamp") if isinstance(o.get("timestamp"), str) else None
        for k_src, k_dst in (("version", "cc_version"), ("cwd", "cwd"), ("gitBranch", "git_branch")):
            v = o.get(k_src)
            if isinstance(v, str) and v:
                state[k_dst] = v
        t = o.get("type")

        if t == "custom-title" and isinstance(o.get("customTitle"), str):
            state["title"] = o["customTitle"]
        elif t == "summary" and isinstance(o.get("summary"), str) and not state.get("title"):
            state["title"] = o["summary"]

        elif t == "user":
            text = is_real_prompt(o)
            if text is not None:
                state["turn_index"] += 1
                state["prompts_since_compact"] += 1
                uid = o.get("uuid") if isinstance(o.get("uuid"), str) else "prompt@%d" % off
                state["last_prompt_uuid"] = uid
                cur = open_segment(off, ts, uid, len(text))
            elif cur is not None and ts:
                cur["ended_at"] = ts

        elif t == "assistant" and isinstance(o.get("message"), dict):
            msg = o["message"]
            model = msg.get("model")
            sidechain = bool(o.get("isSidechain"))
            if isinstance(model, str) and model and not model.startswith("<") and not sidechain:
                state["model"] = model
            u = msg.get("usage")
            delta = [0, 0, 0, 0, 0]
            mid = msg.get("id") if isinstance(msg.get("id"), str) else "line@%d" % off
            if isinstance(u, dict):
                tup, size = usage_tuple(u)
                prev = msg_usage.get(mid, [0, 0, 0, 0, 0])
                delta = [max(a - b, 0) for a, b in zip(tup, prev)]
                msg_usage.pop(mid, None)       # re-insert so the most recent id is last
                msg_usage[mid] = [max(a, b) for a, b in zip(tup, prev)]
                while len(msg_usage) > MSG_MEMORY:
                    msg_usage.pop(next(iter(msg_usage)))
                if not sidechain and size > 0:
                    state["context_tokens"] = size
            tools = 0
            for b in msg.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    bid = b.get("id") or "tool@%d" % off
                    if bid not in tool_ids:
                        tool_ids.add(bid)
                        tool_order.append(bid)
                        tools += 1
            if any(delta) or tools:
                req_model = model if isinstance(model, str) and model else (state["model"] or "unknown")
                if cur is not None:
                    add_usage(cur, mid, req_model, delta, tools)
                else:
                    if not state.get("carry"):
                        state["carry"] = {"requests": {}, "tool_calls": 0, "first_offset": off,
                                          "started_at": ts, "ended_at": ts}
                    if ts and not state["carry"].get("started_at"):
                        state["carry"]["started_at"] = ts
                    add_usage(state["carry"], mid, req_model, delta, tools)
                    if ts:
                        state["carry"]["ended_at"] = ts
                state["totals"] = [a + b for a, b in zip(state["totals"], delta)]
                state["tool_calls"] += tools
            if cur is not None:
                if ts:
                    cur["ended_at"] = ts
                cur["model"] = state["model"]
                cur["cc_version"] = state["cc_version"]
                cur["context_tokens"] = state["context_tokens"]

        elif t == "system" and o.get("subtype") == "compact_boundary":
            meta = o.get("compactMetadata") if isinstance(o.get("compactMetadata"), dict) else {}
            pre = meta.get("preTokens")
            boundaries.append({
                "offset": off,
                "uuid": o.get("uuid") if isinstance(o.get("uuid"), str) else None,
                "trigger": meta.get("trigger") if meta.get("trigger") in ("auto", "manual") else None,
                "pre_tokens": int(pre) if isinstance(pre, (int, float)) and not isinstance(pre, bool) else None,
                "timestamp": ts,
                "prompts_since_last": state["prompts_since_compact"],
                "model": state["model"],
                "cc_version": state["cc_version"],
            })
            state["prompts_since_compact"] = 0
            post = meta.get("postTokens")
            if isinstance(post, (int, float)) and not isinstance(post, bool):
                state["context_tokens"] = int(post)
            # An auto-compact mid-turn doesn't end the turn: keep cur open.

        pid = o.get("promptId")
        if isinstance(pid, str) and pid and pid not in state["prompt_ids"]:
            # A subagent's lines carry the promptId of the parent's line that
            # was current when it wrote them; map it to the real prompt then.
            state["prompt_ids"][pid] = [state.get("last_prompt_uuid") or "start", max(state["turn_index"] - 1, 0)]

    while len(tool_order) > TOOL_MEMORY:
        tool_order.pop(0)
    state["tool_ids"] = tool_order
    return segments, boundaries


# ---------------------------------------------------------------------------
# Chat identity
# ---------------------------------------------------------------------------

def cloud_session_id():
    """The cloud session id (session_...) if the environment exposes one."""
    for k in sorted(os.environ):
        if k.startswith("CLAUDE") or k.startswith("ANTHROPIC"):
            v = os.environ.get(k) or ""
            if CLOUD_SESSION_RE.match(v):
                return v
    return None


def repo_from_cwd(cwd):
    """owner/name from the git remote 'origin', read from .git/config without
    running git. Credentials in the URL are never kept."""
    if not cwd:
        return None
    d = cwd
    gitdir = None
    for _ in range(40):
        g = os.path.join(d, ".git")
        if os.path.isdir(g):
            gitdir = g
            break
        if os.path.isfile(g):
            try:
                with open(g, "r", encoding="utf-8") as f:
                    line = f.read().strip()
                if line.startswith("gitdir:"):
                    gd = line[7:].strip()
                    gitdir = gd if os.path.isabs(gd) else os.path.normpath(os.path.join(d, gd))
                    cd = os.path.join(gitdir, "commondir")
                    if os.path.isfile(cd):
                        with open(cd, "r", encoding="utf-8") as f:
                            c = f.read().strip()
                        gitdir = c if os.path.isabs(c) else os.path.normpath(os.path.join(gitdir, c))
            except OSError:
                return None
            break
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent
    if not gitdir:
        return None
    try:
        with open(os.path.join(gitdir, "config"), "r", encoding="utf-8") as f:
            cfg = f.read()
    except OSError:
        return None
    m = re.search(r'\[remote "origin"\][^\[]*?\burl\s*=\s*(\S+)', cfg)
    if not m:
        return None
    url = m.group(1)
    m2 = re.search(r"[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", url)
    return "%s/%s" % (m2.group(1), m2.group(2)) if m2 else None


def chat_identity(state, patterns):
    title = state.get("title")
    if title and patterns:
        title, _ = redact(title, patterns)
    elif title:
        title = None   # no patterns: don't send free text
    return {
        "cli_session_id": state["session_id"],
        "cloud_session_id": cloud_session_id(),
        "title": title,
        "cwd": state.get("cwd"),
        "repo": repo_from_cwd(state.get("cwd")),
        "git_branch": state.get("git_branch"),
        "model": state.get("model"),
    }


# ---------------------------------------------------------------------------
# Envelopes
# ---------------------------------------------------------------------------

def envelope(kind, idem, data, state, cc_version=None):
    return {
        "v": CONTRACT_VERSION,
        "kind": kind,
        "idempotency_key": idem,
        "sent_at": now_iso(),
        "client": {
            "cc_version": cc_version or state.get("cc_version"),
            "hook_version": HOOK_VERSION,
            "os": sys.platform,
        },
        "data": data,
    }


def turn_envelopes(state, segments, ident, reset):
    out = []
    for s in segments:
        data = dict(ident)
        data.update({
            "turn_key": s["turn_key"],
            "turn_index": s["turn_index"],
            "started_at": s["started_at"],
            "ended_at": s["ended_at"],
            "model": s["model"],
            "requests": [
                {"model": m, "input_tokens": r[0], "output_tokens": r[1], "cache_read_tokens": r[2],
                 "cache_write_5m_tokens": r[3], "cache_write_1h_tokens": r[4]}
                for m, r in s["requests"].values()
            ],
            "context_tokens": s["context_tokens"],
            "user_prompt_chars": s["user_prompt_chars"],
            "tool_calls": s["tool_calls"],
            "start_offset": s["start_offset"],
            "carried_requests": s["carried_requests"],
            "offset_reset": reset,
        })
        out.append(envelope("turn", "turn:%s:%s" % (state["session_id"], s["turn_key"]), data, state, s["cc_version"]))
        state["last_turn_ended_at"] = latest(state.get("last_turn_ended_at"), s["ended_at"]) or state.get("last_turn_ended_at")
    return out


def parse_ts(ts):
    """Seconds since the epoch for an ISO-8601 timestamp, or None."""
    if not isinstance(ts, str) or len(ts) < 19:
        return None
    try:
        import calendar
        base = time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S")
        secs = calendar.timegm(base)
        rest = ts[19:]
        frac = 0.0
        if rest.startswith("."):
            digits = ""
            for ch in rest[1:]:
                if not ch.isdigit():
                    break
                digits += ch
            rest = rest[1 + len(digits):]
            frac = float("0." + digits) if digits else 0.0
        if rest in ("Z", "", "+00:00"):
            off = 0
        else:
            sign = -1 if rest[0] == "-" else 1
            hh, mm = rest[1:].replace(":", "")[:2], rest[1:].replace(":", "")[2:4]
            off = sign * (int(hh) * 3600 + int(mm or 0) * 60)
        return secs - off + frac
    except Exception:
        return None


def latest(*stamps):
    """The latest of the given ISO timestamps (unparseable ones ignored)."""
    best, best_t = None, None
    for ts in stamps:
        t = parse_ts(ts)
        if t is not None and (best_t is None or t > best_t):
            best, best_t = ts, t
    return best


def carry_turn_envelope(state, ident):
    """At the end of a chat, usage still waiting for a next prompt goes as
    one turn marked continuation_of (the only case of a turn without a prompt)."""
    carry = state.get("carry")
    if not carry or not carry.get("requests"):
        return None
    # Before the first real prompt (e.g. a chat that opens with /review) the
    # parent is "start": still a continuation, never a user turn.
    parent = state.get("last_prompt_uuid") or "start"
    key = "%s@%d" % (parent, carry["first_offset"])
    ended = latest(carry.get("ended_at"), carry.get("started_at"), state.get("last_turn_ended_at")) or now_iso()
    state["last_turn_ended_at"] = ended
    data = dict(ident)
    data.update({
        "turn_key": key,
        "turn_index": max(state["turn_index"] - 1, 0),
        "continuation_of": parent,
        "started_at": carry.get("started_at"),
        # Required by the receiver for continuation turns:
        # max(last usage line's timestamp, the chat's previous turn ended_at),
        # so it never depends on this machine's clock against a session_end.
        "ended_at": ended,
        "model": state.get("model"),
        "requests": [
            {"model": m, "input_tokens": r[0], "output_tokens": r[1], "cache_read_tokens": r[2],
             "cache_write_5m_tokens": r[3], "cache_write_1h_tokens": r[4]}
            for m, r in carry["requests"].values()
        ],
        "context_tokens": state.get("context_tokens"),
        "tool_calls": carry.get("tool_calls", 0),
        "start_offset": carry["first_offset"],
    })
    state["carry"] = None
    return envelope("turn", "turn:%s:%s" % (state["session_id"], key), data, state)


# ---------------------------------------------------------------------------
# Subagents
#
# A subagent's API requests are written to their own file,
# <transcript without .jsonl>/subagents/agent-<agentId>.jsonl, never to the
# main transcript. Each request is sent as one usage-only turn on the parent
# chat (continuation_of = the parent prompt), keyed by its message id, so the
# hook and the backfill name it the same way and the receiver keeps it once.
# ---------------------------------------------------------------------------

def subagent_files(transcript):
    """[(file name, path)] of the chat's subagent transcripts, sorted."""
    if not transcript or not transcript.endswith(".jsonl"):
        return []
    d = os.path.join(transcript[:-len(".jsonl")], "subagents")
    try:
        names = sorted(n for n in os.listdir(d) if n.startswith("agent-") and n.endswith(".jsonl"))
    except OSError:
        return []
    return [(n, os.path.join(d, n)) for n in names]


def subagent_finished(p, now=None):
    """True when the agent wrote its last line: its .meta.json says finished,
    or the file hasn't changed for SUBAGENT_STALE_SECONDS."""
    meta = read_json(p[:-len(".jsonl")] + ".meta.json") if p.endswith(".jsonl") else None
    if isinstance(meta, dict) and meta.get("finished") is True:
        return True
    try:
        return (now or time.time()) - os.path.getmtime(p) >= SUBAGENT_STALE_SECONDS
    except OSError:
        return True


def subagent_meta(p):
    meta = read_json(p[:-len(".jsonl")] + ".meta.json") if p.endswith(".jsonl") else None
    return meta if isinstance(meta, dict) else {}


def parse_subagent(data, start, prompt_id=None, hold=False, default_agent=None):
    """Parse complete lines of one subagent file.

    Returns (requests, resume_offset, prompt_id, corrupt). Each request:
    {mid, agent_id, session_id (the line's sessionId: copies under a forked
    chat keep the original's), model, tokens [in, out, cache read, 5m, 1h],
    tool_calls, started_at, ended_at, prompt_id, first_offset}. Usage is the
    max per field over the message's lines (streaming repeats it).

    hold=True keeps back the last message: it is complete only once an
    assistant line with a DIFFERENT message id follows (streaming tool
    execution writes tool_use, tool_result, tool_use under one id), so
    resume_offset is then its first line and the next read sees it whole.
    """
    reqs = {}
    order = []
    cur_pid = prompt_id
    corrupt = 0
    last_mid = None
    end_pos = start
    for off, end, o in iter_lines(data, start):
        end_pos = end
        if o is False:
            corrupt += 1
            continue
        if not o:
            continue
        pid = o.get("promptId")
        if isinstance(pid, str) and pid:
            cur_pid = pid
        msg = o.get("message")
        if o.get("type") != "assistant" or not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
            continue
        mid = msg.get("id") if isinstance(msg.get("id"), str) and msg.get("id") else None
        if mid is None:
            continue                     # no message id: can't be deduped, so never sent
        tup, _ = usage_tuple(msg["usage"])
        ts = o.get("timestamp") if isinstance(o.get("timestamp"), str) else None
        tools = sum(1 for b in msg.get("content") or [] if isinstance(b, dict) and b.get("type") == "tool_use")
        r = reqs.get(mid)
        if r is None:
            model = msg.get("model")
            agent = o.get("agentId") if isinstance(o.get("agentId"), str) and o.get("agentId") else default_agent
            sess = o.get("sessionId") if isinstance(o.get("sessionId"), str) else None
            r = reqs[mid] = {"mid": mid, "agent_id": agent or "unknown", "session_id": sess,
                             "model": model if isinstance(model, str) and model else None,
                             "tokens": tup, "tool_calls": tools, "started_at": ts, "ended_at": ts,
                             "prompt_id": cur_pid, "first_offset": off}
            order.append(mid)
        else:
            r["tokens"] = [max(a, b) for a, b in zip(r["tokens"], tup)]
            r["tool_calls"] = max(r["tool_calls"], tools)
            if ts:
                r["started_at"] = r["started_at"] or ts
                r["ended_at"] = ts
        last_mid = mid
    resume = end_pos
    out_pid = cur_pid
    if hold and last_mid is not None:
        held = reqs[last_mid]
        resume = held["first_offset"]
        out_pid = held["prompt_id"]       # in effect at its first line, where the next read starts
        order = [m for m in order if reqs[m]["first_offset"] < resume]
    return [reqs[m] for m in order], resume, out_pid, corrupt


def subagent_key(req):
    """turn_key for one subagent request: unique per chat, and the same from
    the hook and the backfill (contract: 1-200 chars)."""
    key = "agent-%s@%s" % (req["agent_id"], req["mid"])
    if len(key) > 200:
        key = "agent@" + hashlib.sha256(key.encode("utf-8")).hexdigest()
    return key


def subagent_turn_envelope(state, ident, req, parent, turn_index, ended_fallback, agent_type=None):
    """One subagent request as a usage-only turn on the parent chat."""
    t = req["tokens"]
    data = dict(ident)
    data.update({
        "turn_key": subagent_key(req),
        "turn_index": max(int(turn_index or 0), 0),
        "continuation_of": parent or "start",
        "started_at": req.get("started_at"),
        # Required for continuation turns; the request's own last line.
        "ended_at": req.get("ended_at") or req.get("started_at") or ended_fallback,
        "model": req.get("model") or state.get("model") or "unknown",
        "requests": [{"model": req.get("model") or state.get("model") or "unknown",
                      "input_tokens": t[0], "output_tokens": t[1], "cache_read_tokens": t[2],
                      "cache_write_5m_tokens": t[3], "cache_write_1h_tokens": t[4]}],
        "tool_calls": req.get("tool_calls", 0),
        "subagent": {"agent_id": req["agent_id"], "agent_type": agent_type, "message_id": req["mid"]},
    })
    data.pop("context_tokens", None)   # the subagent's context isn't the chat's size
    return envelope("turn", "turn:%s:%s" % (state["session_id"], data["turn_key"]), data, state)


def subagent_parent(state, req):
    """(parent prompt uuid, turn_index) for a subagent request."""
    hit = state.get("prompt_ids", {}).get(req.get("prompt_id")) if req.get("prompt_id") else None
    if hit:
        return hit[0], hit[1]
    return state.get("last_prompt_uuid") or "start", max(state.get("turn_index", 0) - 1, 0)


def subagent_envelopes(state, transcript, ident, final):
    """Hook side: new requests from this chat's subagent files. Only lines
    whose sessionId is this chat's count (a forked chat's copies of its
    parent's agent files are the parent's). Returns (envelopes, caught_up)."""
    sid = state["session_id"]
    files = state.setdefault("subagents", {})
    sent = state.setdefault("subagent_mids", [])
    sent_set = set(sent)
    envs = []
    caught_up = True
    # Only the chat's identity: a subagent turn must not move the chat's
    # title / cwd / repo / branch (the receiver ignores them too, 0010).
    sub_ident = {"cli_session_id": ident["cli_session_id"], "cloud_session_id": ident.get("cloud_session_id")}
    for name, p in subagent_files(transcript):
        try:
            f_envs, f_tokens, f_mids, f_state, f_corrupt, f_caught_up = _subagent_file(
                state, sub_ident, name, p, files.get(name) or {"offset": 0, "prompt_id": None}, final, sent_set)
        except Exception as e:
            # One unreadable agent file (deleted, a directory, bad bytes)
            # never stops the main chat: skip it, try again next run.
            log("%s: subagent file %s skipped: %s: %s" % (sid, name, type(e).__name__, str(e)[:120]))
            continue
        envs.extend(f_envs)
        state["totals"] = [a + b for a, b in zip(state["totals"], f_tokens)]
        sent.extend(f_mids)
        sent_set.update(f_mids)
        files[name] = f_state
        state["corrupt_lines"] += f_corrupt
        if not f_caught_up:
            caught_up = False
    del sent[:max(len(sent) - SUBAGENT_MID_MEMORY, 0)]
    return envs, caught_up


def _subagent_file(state, ident, name, p, fs, final, sent_set):
    """One agent file's new requests. Changes nothing in state: the caller
    applies the result only if this returns."""
    sid = state["session_id"]
    data, start, reset, file_caught_up = read_new_bytes(p, fs.get("offset", 0), PAGE_BYTES)
    if not os.path.isfile(p):
        raise OSError("not a file")
    pid0 = fs.get("prompt_id")
    if reset:
        log("%s: subagent file %s shrank, read again from 0" % (sid, name))
        pid0 = None
    # Keep back the last message: always when this page stopped early, else
    # unless the agent (or the chat) is done.
    hold = not file_caught_up or not (final or subagent_finished(p))
    reqs, resume, pid, corrupt = parse_subagent(data, start, pid0, hold, name[len("agent-"):-len(".jsonl")])
    agent_type = subagent_meta(p).get("agentType")
    envs, tokens, mids = [], [0, 0, 0, 0, 0], []
    for r in reqs:
        if r["session_id"] not in (sid, None) or r["mid"] in sent_set or r["mid"] in mids:
            continue
        parent, idx = subagent_parent(state, r)
        envs.append(subagent_turn_envelope(state, ident, r, parent, idx, now_iso(),
                                           agent_type if isinstance(agent_type, str) else None))
        tokens = [a + b for a, b in zip(tokens, r["tokens"])]
        mids.append(r["mid"])
    return envs, tokens, mids, {"offset": resume, "prompt_id": pid}, corrupt, file_caught_up


def compact_envelope(state, ident, pending, boundary):
    """pending: the PreCompact snapshot (or None); boundary: the
    compact_boundary line (or None). At least one is set."""
    estimate = pending.get("pre_tokens_estimate") if pending else None
    b_pre = boundary.get("pre_tokens") if boundary else None
    pre = b_pre if b_pre is not None else estimate
    src = "compact_boundary" if b_pre is not None else ("last_usage" if estimate is not None else None)
    if pending:
        # The boundary line's uuid when we saw it, so the PreCompact path and
        # the boundary-only path name the same compaction the same way.
        dedupe = (boundary or {}).get("uuid") or "precompact:%d" % pending["at_offset"]
        trigger = pending.get("trigger") or (boundary or {}).get("trigger")
        prompts = pending.get("prompts_since_last")
        occurred = pending.get("occurred_at")
        model = pending.get("model")
        ver = pending.get("cc_version")
    else:
        dedupe = boundary.get("uuid") or "boundary:%d" % boundary["offset"]
        trigger = boundary.get("trigger")
        prompts = boundary.get("prompts_since_last")
        occurred = boundary.get("timestamp") or now_iso()
        model = boundary.get("model")
        ver = boundary.get("cc_version")
    data = {
        "cli_session_id": ident["cli_session_id"],
        "cloud_session_id": ident["cloud_session_id"],
        "title": ident["title"],
        "cwd": ident["cwd"],
        "repo": ident["repo"],
        "git_branch": ident["git_branch"],
        "trigger": trigger if trigger in ("auto", "manual") else "auto",
        "occurred_at": occurred,
        "pre_tokens": pre,
        "pre_tokens_source": src,
        "pre_tokens_estimate": estimate,
        "pre_tokens_boundary": b_pre,
        "model": model or state.get("model"),
        "user_prompts_since_last": prompts,
        "dedupe_key": dedupe,
    }
    return envelope("compact", "compact:%s:%s" % (state["session_id"], dedupe), data, state, ver)


def encoded(env):
    """The exact bytes the outbox stores and drain() sends."""
    return json.dumps(env, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def json_len(text):
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8"))


def split_text(text, max_text):
    """Split one (already redacted) line into pieces whose JSON-encoded size
    is <= max_text. Cuts after a ',' when there is one, never inside a
    [REDACTED:...] marker; works on str so a UTF-8 sequence is never cut."""
    pieces = []
    pos = 0
    n = len(text)
    while pos < n:
        span = max(max_text // 2, 16)
        while True:
            end = min(pos + span, n)
            if end < n:
                c = text.rfind(",", pos + 1, end)
                if c > pos:
                    end = c + 1
                # Look past `end` by len(MARKER)-1 so a marker that straddles
                # the cut ("[REDACT|ED:...]") is found too.
                m = text.rfind(MARKER, pos, min(end + len(MARKER) - 1, n))
                if m >= 0 and m < end:
                    close = text.find("]", m)
                    if close < 0 or close >= end:
                        end = m if m > pos else (close + 1 if close >= 0 else n)
            if json_len(text[pos:end]) <= max_text or span <= 16:
                break
            span //= 2
        pieces.append(text[pos:end])
        pos = end
    return pieces


def chunk_pieces(data, start, patterns, max_text):
    """Redact each whole line FIRST, then group lines into chunks (or split
    an over-size line). Returns [(start_offset, end_offset, text, count)].
    Offsets are the original byte ranges; text is what is sent."""
    out = []
    cur_s = None
    cur_e = None
    cur_parts = []
    cur_cost = 0
    cur_count = 0

    def flush():
        if cur_parts:
            out.append((cur_s, cur_e, "".join(cur_parts), cur_count))

    pos = 0
    n = len(data)
    while pos < n:
        nl = data.find(b"\n", pos)
        end = n if nl < 0 else nl + 1
        line_s, line_e = start + pos, start + end
        text, count = redact(data[pos:end].decode("utf-8", "replace"), patterns)
        cost = json_len(text)
        if cost > max_text:
            flush()
            cur_parts, cur_cost, cur_count, cur_s = [], 0, 0, None
            parts = split_text(text, max_text)
            total = float(len(text))
            raw_len = line_e - line_s
            consumed = 0
            prev = line_s
            for i, part in enumerate(parts):
                consumed += len(part)
                if i == len(parts) - 1:
                    b = line_e
                else:
                    # byte range of a piece of a split line: proportional, strictly increasing, inside the line
                    b = line_s + int(raw_len * consumed / total)
                    b = min(max(b, prev + 1), line_e - (len(parts) - 1 - i))
                out.append((prev, b, part, count if i == 0 else 0))
                prev = b
        else:
            if cur_parts and cur_cost + cost > max_text:
                flush()
                cur_parts, cur_cost, cur_count, cur_s = [], 0, 0, None
            if cur_s is None:
                cur_s = line_s
            cur_parts.append(text)
            cur_cost += cost
            cur_count += count
            cur_e = line_e
        pos = end
    flush()
    return out


def chunk_envelopes(state, data, start, patterns):
    if not data:
        return []
    if not patterns:
        log("secret patterns missing or invalid: transcript chunk %d-%d not sent" % (start, start + len(data)))
        return []
    limit = MAX_CHUNK_TEXT
    while True:
        out = []
        for s, e, text, count in chunk_pieces(data, start, patterns, limit):
            payload = {
                "cli_session_id": state["session_id"],
                "cloud_session_id": cloud_session_id(),
                "start_offset": s,
                "end_offset": e,
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "redaction_count": count,
                "text": text,
            }
            out.append(envelope("transcript_chunk", "chunk:%s:%d:%s" % (state["session_id"], s, payload["sha256"]),
                                payload, state))
        if all(len(encoded(env)) <= MAX_BODY for env in out) or limit <= 4096:
            return out
        limit //= 2


def session_end_envelope(state, ident, reason, offset):
    t = state["totals"]
    data = dict(ident)
    data.update({
        "end_reason": reason if isinstance(reason, str) and reason else "other",
        "ended_at": now_iso(),
        "totals": {
            "input_tokens": t[0],
            "output_tokens": t[1],
            "cache_read_tokens": t[2],
            "cache_write_5m_tokens": t[3],
            "cache_write_1h_tokens": t[4],
            "user_turns": state.get("turn_index", 0),
        },
        "context_tokens": state.get("context_tokens"),
        "tool_calls": state.get("tool_calls", 0),
        "compactions": state.get("compactions", 0),
    })
    return envelope("session_end", "session_end:%s:%d" % (state["session_id"], offset), data, state)


# ---------------------------------------------------------------------------
# Outbox
# ---------------------------------------------------------------------------

def idem_hash(idem):
    return hashlib.sha256(idem.encode("utf-8")).hexdigest()[:24]


def enqueue(envs):
    ob = path("outbox")
    existing = set()
    try:
        for name in os.listdir(ob):
            if name.endswith(".json"):
                existing.add(name.rsplit("-", 1)[-1][:-5])
    except OSError:
        pass
    for env in envs:
        h = idem_hash(env["idempotency_key"])
        if h in existing:
            continue
        name = "%020d-%s.json" % (time.time_ns() if hasattr(time, "time_ns") else int(time.time() * 1e9), h)
        write_json_atomic(os.path.join(ob, name), env)
        existing.add(h)


def outbox_files():
    ob = path("outbox")
    try:
        names = sorted(n for n in os.listdir(ob) if n.endswith(".json") and not n.startswith("."))
    except OSError:
        return []
    return [os.path.join(ob, n) for n in names]


def prune_outbox(size_cap=True):
    """Drop envelopes older than 14 days; with size_cap, then drop the oldest
    until the outbox is under 50 MB. drain() applies the size cap only after
    it has tried to send, so nothing is dropped unsent while the network is up."""
    files = outbox_files()
    now = time.time()
    keep = []
    for f in files:
        try:
            st = os.stat(f)
        except OSError:
            continue
        if now - st.st_mtime > OUTBOX_MAX_AGE:
            _unlink(f)
            log("outbox: dropped %s (older than 14 days)" % os.path.basename(f))
        else:
            keep.append((f, st.st_size))
    total = sum(s for _, s in keep)
    while size_cap and keep and total > OUTBOX_MAX_BYTES:
        f, s = keep.pop(0)
        _unlink(f)
        total -= s
        log("outbox: dropped %s (outbox over 50 MB)" % os.path.basename(f))
    rej = path("outbox", "rejected")
    try:
        names = sorted(os.listdir(rej))
        for n in names[:max(len(names) - REJECTED_MAX_FILES, 0)]:
            _unlink(os.path.join(rej, n))
    except OSError:
        pass


def _unlink(f):
    try:
        os.unlink(f)
    except OSError:
        pass


def post(endpoint, key, body):
    """Returns HTTP status, or 0 for a network error."""
    import urllib.request
    import urllib.error
    req = urllib.request.Request(endpoint, data=body, method="POST", headers={
        "content-type": "application/json",
        "x-ingest-key": key,
        "user-agent": "claude-usage-hook/%s" % HOOK_VERSION,
    })
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            r.read(4096)
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


def drain(cfg):
    """Send the outbox oldest first. Returns True if the outbox is empty after."""
    # Wait a little for another run's drain to finish, so the last event of a
    # chat (session_end) doesn't sit in the outbox until the next chat.
    with FileLock("outbox", DRAIN_LOCK_WAIT_SECONDS) as got:
        if not got:
            return False   # another hook run is draining
        try:
            return _drain(cfg)
        finally:
            prune_outbox(size_cap=True)   # after sending, never before


def _drain(cfg):
    prune_outbox(size_cap=False)
    files = outbox_files()
    if not files:
        return True
    endpoint = cfg.get("endpoint")
    key = load_key(cfg)
    if not cfg.get("enabled", True):
        return False
    if not endpoint or not key:
        log("not sent: %s; %d queued" % ("no endpoint configured" if not endpoint else "no ingest key", len(files)))
        return False
    started = time.time()
    sent = 0
    failed = 0
    in_a_row = 0
    stopped = False
    for f in files[:DRAIN_MAX_FILES]:
        if time.time() - started > DRAIN_MAX_SECONDS:
            stopped = True
            break
        try:
            with open(f, "rb") as fh:
                body = fh.read()
        except OSError:
            continue
        if len(body) > MAX_BODY:
            status = 413          # never send an over-size body; park it
        else:
            status = post(endpoint, key, body)
        if status != 0 and status < 500:
            in_a_row = 0
        if 200 <= status < 300:
            _unlink(f)
            sent += 1
        elif status in (400, 405, 413, 422):
            try:
                os.replace(f, os.path.join(path("outbox", "rejected"), os.path.basename(f)))
            except OSError:
                pass
            log("outbox: %s rejected with %d, moved to rejected/" % (os.path.basename(f), status))
        elif status >= 500:
            # One bad envelope never blocks the ones behind it, but several
            # 5xx in a row is an outage: stop and retry next run.
            note_failure(f)
            failed += 1
            in_a_row += 1
            if in_a_row >= MAX_CONSECUTIVE_5XX:
                log("outbox: send stopped (%d consecutive 5xx); %d left" % (in_a_row, len(outbox_files())))
                stopped = True
                break
        else:
            # Network error, 401/403, or 429 (rate limits apply to the whole
            # key): nothing else will get through either.
            reason = "network error" if status == 0 else "HTTP %d" % status
            log("outbox: send stopped (%s); %d left" % (reason, len(outbox_files())))
            stopped = True
            break
    if failed:
        log("outbox: %d envelope(s) refused with 5xx, kept for retry" % failed)
    if sent:
        log("outbox: sent %d" % sent)
        forget_failures()
    return not stopped and not outbox_files()


def failures_path():
    return path("outbox", "failures.state")


def note_failure(f):
    """Count a 5xx failure for one envelope. Once it has failed
    FAIL_MOVE_COUNT times over more than FAIL_MOVE_AGE seconds, rename it to
    the back of the queue (still retried; the count is kept, and the 14-day
    limit still applies because the move keeps its mtime). Returns True if moved."""
    name = os.path.basename(f)
    h = name.rsplit("-", 1)[-1]
    fails = read_json(failures_path(), {}) or {}
    rec = fails.get(h) or {"count": 0, "first": time.time()}
    rec["count"] += 1
    moved = False
    if rec["count"] >= FAIL_MOVE_COUNT and time.time() - rec["first"] >= FAIL_MOVE_AGE:
        newname = "%020d-%s" % (time.time_ns() if hasattr(time, "time_ns") else int(time.time() * 1e9), h)
        try:
            os.replace(f, os.path.join(path("outbox"), newname))
            moved = True
            log("outbox: %s failed %d times since %s, moved to the back" % (
                name, rec["count"], time.strftime("%H:%M", time.localtime(rec["first"]))))
        except OSError:
            pass
    fails[h] = rec
    live = set(n.rsplit("-", 1)[-1] for n in os.listdir(path("outbox")) if n.endswith(".json"))
    fails = dict((k, v) for k, v in fails.items() if k in live)
    write_json_atomic(failures_path(), fails)
    return moved


def forget_failures():
    fails = read_json(failures_path(), None)
    if fails:
        try:
            live = set(n.rsplit("-", 1)[-1] for n in os.listdir(path("outbox")) if n.endswith(".json"))
        except OSError:
            return
        kept = dict((k, v) for k, v in fails.items() if k in live)
        if kept != fails:
            write_json_atomic(failures_path(), kept)


# ---------------------------------------------------------------------------
# Hook events
# ---------------------------------------------------------------------------

def state_path(sid):
    return path("state", sid + ".json")


def fresh_state(st, sid, transcript):
    """Start a session's state over (transcript shrank or moved): every
    counter and the dedupe memory go back to zero; only `resets` is kept."""
    new = new_state(sid)
    new["resets"] = st.get("resets", 0) + 1
    new["transcript_path"] = transcript
    return new


def load_state(sid, transcript):
    st = read_json(state_path(sid))
    if not isinstance(st, dict) or st.get("v") != 1:
        st = new_state(sid)
    base = new_state(sid)
    for k, v in base.items():
        st.setdefault(k, v)
    if transcript and st.get("transcript_path") not in (None, transcript):
        log("%s: transcript path changed, state rebuilt from 0" % sid)
        st = fresh_state(st, sid, transcript)
    if transcript:
        st["transcript_path"] = transcript
    return st


def process(sid, transcript, event, hook, cfg):
    """Stop / SessionEnd: consume one page of new bytes, enqueue events.
    Returns True when the session is caught up (nothing left to read)."""
    patterns = load_patterns()
    with FileLock("session-" + sid, LOCK_WAIT_SECONDS) as got:
        if not got:
            log("%s: session lock busy, skipped (next run catches up)" % event)
            return True
        st = load_state(sid, transcript)
        if transcript:
            data, start, reset, caught_up = read_new_bytes(transcript, st["offset"], PAGE_BYTES)
        else:
            data, start, reset, caught_up = b"", st["offset"], False, True
        if reset:
            st = fresh_state(st, sid, transcript)
            log("%s: transcript smaller than offset, state rebuilt from 0" % sid)
        if event == "SessionEnd":
            st["end_reason"] = hook.get("reason") if isinstance(hook.get("reason"), str) and hook.get("reason") else "other"
            st["end_sent"] = False
        corrupt_before = st["corrupt_lines"]
        segments, boundaries = apply_lines(st, data, start, True)
        if st["corrupt_lines"] > corrupt_before:
            log("%s: skipped %d corrupt line(s)" % (sid, st["corrupt_lines"] - corrupt_before))
        ident = chat_identity(st, patterns)
        envs = []
        sub_caught_up = True
        if caught_up:
            # Subagent requests, once the main transcript is read
            # so their parent prompts are known. Built first: a turn's model
            # also sets the chat's last_model when it is the newest envelope,
            # and that should stay the main chat's model. Their tokens go into
            # the totals a session_end reports.
            final = bool(st.get("end_reason")) and not st.get("end_sent")
            try:
                sub_envs, sub_caught_up = subagent_envelopes(st, transcript, ident, final)
                envs.extend(sub_envs)
            except Exception as e:      # never let subagents stop the main chat
                log("%s: subagents skipped: %s: %s" % (sid, type(e).__name__, str(e)[:120]))
        envs.extend(chunk_envelopes(st, data, start, patterns))
        envs.extend(turn_envelopes(st, segments, ident, reset))
        for b in boundaries:
            pending = st.get("pending_compact")
            if pending and pending.get("at_offset", -1) <= b["offset"]:
                if not pending.get("sent"):
                    envs.append(compact_envelope(st, ident, pending, b))
                st["pending_compact"] = None
            else:
                envs.append(compact_envelope(st, ident, None, b))
            st["compactions"] += 1
        new_offset = start + len(data)
        st["offset"] = new_offset
        if caught_up:
            # Usage with no new prompt after it (a background task's work, the
            # late-flushed tail of a message) goes now as a continuation_of
            # turn: cloud containers often die without a SessionEnd.
            carry = carry_turn_envelope(st, ident)
            if carry:
                envs.append(carry)
        caught_up = caught_up and sub_caught_up
        trim_prompt_ids(st)
        st["behind"] = not caught_up
        if caught_up and st.get("end_reason") and not st.get("end_sent"):
            envs.append(session_end_envelope(st, ident, st["end_reason"], new_offset))
            st["end_sent"] = True
        enqueue(envs)                       # outbox first, then state: a crash re-sends, never loses
        write_json_atomic(state_path(sid), st)
        return caught_up


def trim_prompt_ids(st):
    ids = st.get("prompt_ids") or {}
    while len(ids) > PROMPT_ID_MEMORY:
        ids.pop(next(iter(ids)))


def precompact(sid, transcript, hook, cfg):
    """Record the chat size before compacting, then wait (detached) for the
    compact_boundary line so the row carries Claude Code's own preTokens."""
    trigger = hook.get("trigger") if hook.get("trigger") in ("auto", "manual") else None
    with FileLock("session-" + sid, LOCK_WAIT_SECONDS) as got:
        if not got:
            log("PreCompact: session lock busy, skipped")
            return
        st = load_state(sid, transcript)
        data, start, _, _ = read_new_bytes(transcript, st["offset"]) if transcript else (b"", st["offset"], False, True)
        peek = json.loads(json.dumps(st))
        apply_lines(peek, data, start, False)   # read-only: state offset does not move
        at = start + len(data)
        st["pending_compact"] = {
            "at_offset": at,
            "trigger": trigger,
            "occurred_at": now_iso(),
            "pre_tokens_estimate": peek.get("context_tokens"),
            "prompts_since_last": peek.get("prompts_since_compact"),
            "model": peek.get("model"),
            "cc_version": peek.get("cc_version"),
            "sent": False,
        }
        write_json_atomic(state_path(sid), st)

    boundary = wait_for_boundary(transcript, at, float(cfg.get("compact_wait_seconds") or 0))

    with FileLock("session-" + sid, LOCK_WAIT_SECONDS) as got:
        if not got:
            return   # the next Stop will send it from the boundary line
        st = load_state(sid, transcript)
        pending = st.get("pending_compact")
        if not pending or pending.get("at_offset") != at or pending.get("sent"):
            return   # a later run already handled it
        ident = chat_identity(st, load_patterns())
        enqueue([compact_envelope(st, ident, pending, boundary)])
        pending["sent"] = True
        write_json_atomic(state_path(sid), st)


def wait_for_boundary(transcript, at, wait):
    deadline = time.time() + wait
    pos = at
    while True:
        try:
            data, start, reset, _ = read_new_bytes(transcript, pos)
        except OSError:
            data, start, reset = b"", pos, False
        if reset:
            return None
        if data:
            for off, end, o in iter_lines(data, start):
                if o and o.get("type") == "system" and o.get("subtype") == "compact_boundary":
                    meta = o.get("compactMetadata") or {}
                    pre = meta.get("preTokens")
                    return {
                        "offset": off,
                        "uuid": o.get("uuid") if isinstance(o.get("uuid"), str) else None,
                        "trigger": meta.get("trigger"),
                        "pre_tokens": int(pre) if isinstance(pre, (int, float)) and not isinstance(pre, bool) else None,
                        "timestamp": o.get("timestamp"),
                    }
            pos = start + len(data)
        if time.time() >= deadline:
            return None
        time.sleep(COMPACT_POLL_SECONDS)


def run(raw):
    ensure_dirs()
    try:
        hook = json.loads(raw.decode("utf-8") or "{}")
    except Exception:
        log("bad hook input (not JSON)")
        return
    if not isinstance(hook, dict):
        return
    event = hook.get("hook_event_name")
    sid = hook.get("session_id")
    transcript = hook.get("transcript_path")
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        log("hook input without a usable session_id (%s)" % event)
        return
    if transcript is not None and not isinstance(transcript, str):
        transcript = None
    if transcript:
        transcript = os.path.expanduser(transcript)
    cfg = load_config()
    if event == "PreCompact":
        precompact(sid, transcript, hook, cfg)
        drain(cfg)
    elif event in ("Stop", "SessionEnd"):
        deadline = time.time() + RUN_MAX_SECONDS
        if catch_up(sid, transcript, event, hook, cfg, deadline):
            catch_up_others(sid, cfg, deadline)
    else:
        log("ignored event %s" % event)


def catch_up(sid, transcript, event, hook, cfg, deadline):
    """Page through a session's new bytes: queue one page, send it, and go on
    only while the outbox empties. Returns False if sending stalled."""
    st = read_json(state_path(sid)) or {}
    if st.get("behind") and outbox_files() and not drain(cfg):
        # Behind on history and the outbox won't empty: don't queue another
        # page (that is how a stuck outbox overflows). Record a SessionEnd.
        if event == "SessionEnd":
            mark_session_end(sid, transcript, hook)
        return False
    while True:
        caught_up = process(sid, transcript, event, hook, cfg)
        event = "Stop"          # SessionEnd is recorded once; later pages are plain reads
        empty = drain(cfg)
        if caught_up:
            return empty
        if not empty or time.time() >= deadline:
            return False


def mark_session_end(sid, transcript, hook):
    with FileLock("session-" + sid, LOCK_WAIT_SECONDS) as got:
        if not got:
            return
        st = load_state(sid, transcript)
        reason = hook.get("reason")
        st["end_reason"] = reason if isinstance(reason, str) and reason else "other"
        st["end_sent"] = False
        write_json_atomic(state_path(sid), st)


def catch_up_others(sid, cfg, deadline):
    """Finish sessions an earlier run left behind (e.g. a big chat that ended
    while offline), since they will never fire a hook again."""
    try:
        names = sorted(os.listdir(path("state")))
    except OSError:
        return
    done = 0
    for name in names:
        if done >= CATCH_UP_SESSIONS or time.time() >= deadline:
            return
        other = name[:-5]
        if not name.endswith(".json") or other == sid or not SESSION_ID_RE.match(other):
            continue
        st = read_json(path("state", name)) or {}
        if not (st.get("behind") or (st.get("end_reason") and not st.get("end_sent"))):
            continue
        tp = st.get("transcript_path")
        if not tp or not os.path.exists(tp):
            continue
        done += 1
        if not catch_up(other, tp, "Stop", {}, cfg, deadline):
            return


def detach_stdio():
    try:
        fd = os.open(os.devnull, os.O_RDWR)
        for target in (0, 1, 2):
            os.dup2(fd, target)
        if fd > 2:
            os.close(fd)
    except OSError:
        pass


def main():
    try:
        raw = sys.stdin.buffer.read(1024 * 1024)
    except Exception:
        raw = b""
    # Nothing ever goes to Claude Code: stdout/stderr point at /dev/null
    # before anything else can print, and the parent exits 0 at once.
    detach_stdio()
    if os.environ.get("USAGE_HOOK_FOREGROUND") != "1":
        try:
            pid = os.fork()
        except OSError:
            os._exit(0)    # no fork: skip this run; the next one reads from the same offset
        if pid > 0:
            os._exit(0)
        try:
            os.setsid()
        except OSError:
            pass
    try:
        run(raw)
    except BaseException as e:   # never let anything escape
        try:
            log("error: %s: %s" % (type(e).__name__, str(e)[:200]))
        except Exception:
            pass
    os._exit(0)


if __name__ == "__main__":
    main()
