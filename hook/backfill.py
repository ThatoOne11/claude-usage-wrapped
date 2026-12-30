#!/usr/bin/env python3
"""Backfill old chats into the usage dashboard.

Two inputs, one sender:

  * laptop transcripts under ~/.claude/projects/**/*.jsonl, parsed with the
    usage hook's own parser (hook/usage_hook.py, imported, not copied) into
    `turn`, `compact` and `transcript_chunk` envelopes, exactly as the hook
    would send them the first time it saw the chat;
  * receipts files (`--receipts FILE`, JSON lines, one complete `receipt`
    envelope per line) written by the cloud backfill (Part A).

`--subagents-only` sends only subagent usage
(<chat>/subagents/agent-*.jsonl) for chats already sent, as usage-only turns
on the parent chat; see `subagent_backfill()`.

`--fix-metadata` is a dry run for laptop chats already stored
with a null cwd / repo / git_branch / title / last_model: it reads what the transcripts
hold and writes a guarded one-off SQL file (never run here); see
`fix_metadata()` and `fix_sql()`.

Dry run by default: it reads, prints a report and writes nothing. Sending
needs `--send` and the `backfill` ingest key on stdin (`--key-stdin`).

Never double counts:
  * chats the hook already tracks (a state file in ~/.claude/usage-hook/state/)
    are skipped: the hook sent them, with its own chunk boundaries;
  * a forked or resumed chat repeats its parent's history in its own file.
    Each API request (message id), prompt (uuid) and compaction (uuid) is
    sent only by the one chat that owns it (see `owners()`);
  * envelopes are deterministic (sent_at = the event's own time), so a re-run
    resends byte-identical envelopes with the same idempotency keys, and the
    receiver answers `duplicate`;
  * after a chat is fully acknowledged, the hook's state file is written for
    it (offset = end of file), so the hook carries on from there if the chat
    is ever resumed, and a re-run of the backfill skips it.

Standard library only, Python 3.8+.
"""

import argparse
import bisect
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import usage_hook as H  # noqa: E402  (the hook's parser, reused)

BACKFILL_VERSION = "backfill-1.0.0"
LAPTOP_SOURCE = "laptop"
SEND_ATTEMPTS = 3            # per envelope, on 5xx / network error
RETRY_SLEEP = 2.0            # seconds, doubled per attempt
STATE_LOCK_WAIT = 30

# A laptop backfill must never pick up a cloud session id from the shell it
# runs in (the receiver would merge every old chat into that cloud chat).
H.cloud_session_id = lambda: None

_log_lines = []


def _quiet_log(msg):
    """The hook's log() writes to hook.log; the backfill keeps its own lines."""
    _log_lines.append(msg)


H.log = _quiet_log


# ---------------------------------------------------------------------------
# Finding transcripts and who owns each line
# ---------------------------------------------------------------------------

def find_transcripts(root):
    """(main transcripts [(sid, path)], subagent files, bad names)."""
    mains, subagents, bad = [], 0, []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            if not name.endswith(".jsonl"):
                continue
            p = os.path.join(dirpath, name)
            if os.sep + "subagents" + os.sep in p:
                subagents += 1          # the hook doesn't count these either
                continue
            sid = name[:-6]
            if H.SESSION_ID_RE.match(sid):
                mains.append((sid, p))
            else:
                bad.append(p)
    return mains, subagents, bad


class Scan(object):
    """One cheap pass over a transcript: timestamps and the keys it holds."""

    def __init__(self, sid, p):
        self.sid = sid
        self.path = p
        self.first_ts = None
        self.last_ts = None
        self.keys = []          # (key, line sessionId)
        try:
            st = os.stat(p)
            self.birth = getattr(st, "st_birthtime", st.st_mtime)
        except OSError:
            self.birth = 0
        with open(p, "rb") as f:
            data = f.read()
        for _, _, o in H.iter_lines(data, 0):
            if not o:
                continue
            ts = o.get("timestamp") if isinstance(o.get("timestamp"), str) else None
            if ts and H.parse_ts(ts) is not None:
                if self.first_ts is None or H.parse_ts(ts) < H.parse_ts(self.first_ts):
                    self.first_ts = ts
                if self.last_ts is None or H.parse_ts(ts) > H.parse_ts(self.last_ts):
                    self.last_ts = ts
            for k in line_keys(o):
                self.keys.append((k, o.get("sessionId")))


def line_keys(o):
    """The keys that identify the countable things on one line."""
    t = o.get("type")
    out = []
    if t == "assistant" and isinstance(o.get("message"), dict):
        mid = o["message"].get("id")
        if isinstance(mid, str) and isinstance(o["message"].get("usage"), dict):
            out.append(("m", mid))
    elif t == "user" and isinstance(o.get("uuid"), str):
        out.append(("u", o["uuid"]))
    elif t == "system" and o.get("subtype") == "compact_boundary" and isinstance(o.get("uuid"), str):
        out.append(("c", o["uuid"]))
    return out


def owners(scans, tracked):
    """key -> the sid of the one chat that sends it.

    A forked/resumed chat's file repeats its parent's lines. The owner is, in
    order: a chat the hook already tracks (it was sent from there); else the
    chat the line's own `sessionId` names (copies keep the original's id);
    else the earliest chat (first timestamp, then file creation time, then id).
    """
    rank = {}
    for i, s in enumerate(sorted(scans, key=lambda s: (H.parse_ts(s.first_ts) or float("inf"), s.birth, s.sid))):
        rank[s.sid] = i
    best = {}
    for s in scans:
        for k, line_sid in s.keys:
            score = (0 if s.sid in tracked else 1, 0 if line_sid == s.sid else 1, rank[s.sid])
            cur = best.get(k)
            if cur is None or score < cur[0]:
                best[k] = (score, s.sid)
    return dict((k, v[1]) for k, v in best.items())


def tracked_sessions():
    """Sessions the hook has a state file for (it sent them itself)."""
    try:
        names = os.listdir(H.path("state"))
    except OSError:
        return set()
    return set(n[:-5] for n in names if n.endswith(".json"))


# ---------------------------------------------------------------------------
# Building one chat's envelopes (the hook's first-sight path, filtered)
# ---------------------------------------------------------------------------

class Built(object):
    def __init__(self, sid, p):
        self.sid = sid
        self.path = p
        self.envs = []
        self.state = None
        self.turns = 0
        self.continuations = 0
        self.compactions = 0
        self.chunks = 0
        self.chunk_bytes = 0
        self.requests = 0
        self.dropped_requests = 0
        self.dropped_prompts = 0
        self.dropped_compactions = 0
        self.tokens = {}        # model -> [in, out, cache_read, write_5m, write_1h]
        self.first_ts = None
        self.last_ts = None


def _iso_mtime(p):
    try:
        t = os.path.getmtime(p)
    except OSError:
        t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".000Z"


def _line_times(data, start):
    """Sorted line start offsets and the latest timestamp up to each line."""
    starts, latest = [], []
    best = None
    for off, _, o in H.iter_lines(data, start):
        ts = o.get("timestamp") if o and isinstance(o.get("timestamp"), str) else None
        if ts and H.parse_ts(ts) is not None and (best is None or H.parse_ts(ts) > H.parse_ts(best)):
            best = ts
        starts.append(off)
        latest.append(best)
    return starts, latest


def _finish(env, sent_at):
    """Make the envelope deterministic: sent_at is the event's own time, so a
    re-run produces byte-identical envelopes (the contract's retry rule)."""
    env["sent_at"] = sent_at
    env["client"]["hook_version"] = BACKFILL_VERSION
    env["data"]["source"] = LAPTOP_SOURCE
    return env


def _filter_requests(reqs, sid, own, b):
    """Drop requests another chat owns (copied history); count them."""
    for mid in list(reqs.keys()):
        if own.get(("m", mid), sid) != sid:
            tokens = reqs.pop(mid)[1]
            b.dropped_requests += 1
            b.state["totals"] = [max(a - t, 0) for a, t in zip(b.state["totals"], tokens)]


def send_order(envs):
    """The order one chat's envelopes go in.

    The receiver only takes a chat's title / cwd / repo / git_branch from an
    envelope whose sent_at is at least the chat's meta_sent_at, and every
    envelope moves meta_sent_at forward, chunks included. A transcript chunk
    carries no chat identity, and its sent_at is the time of its last line,
    i.e. the end of the chat. Sent first (as before #16), the chunks pushed
    meta_sent_at to the chat's last moment and every turn after them lost its
    metadata. So: identity-bearing envelopes oldest first, then the chunks in
    file order. The envelopes themselves are unchanged (same bytes, same
    keys), so a re-run is still answered `duplicate`."""
    idx = dict((id(e), i) for i, e in enumerate(envs))
    ident = [e for e in envs if e["kind"] != "transcript_chunk"]
    chunks = [e for e in envs if e["kind"] == "transcript_chunk"]
    ident.sort(key=lambda e: (H.parse_ts(e["sent_at"]) or 0, idx[id(e)]))
    return ident + chunks


def build(sid, p, own, patterns):
    """Envelopes for one chat, as the hook would send them on first sight,
    minus anything another chat owns. Also returns the hook state to save."""
    b = Built(sid, p)
    st = H.new_state(sid)
    st["transcript_path"] = p
    b.state = st
    fallback_ts = _iso_mtime(p)
    while True:
        data, start, _, caught_up = H.read_new_bytes(p, st["offset"], H.PAGE_BYTES)
        segments, boundaries = H.apply_lines(st, data, start, True)
        starts, latest = _line_times(data, start)

        def time_before(end_offset):
            i = bisect.bisect_left(starts, end_offset) - 1
            return (latest[i] if i >= 0 and latest[i] else None) or fallback_ts

        ident = H.chat_identity(st, patterns)

        for env in H.chunk_envelopes(st, data, start, patterns):
            b.chunks += 1
            b.chunk_bytes += env["data"]["end_offset"] - env["data"]["start_offset"]
            b.envs.append(_finish(env, time_before(env["data"]["end_offset"])))

        kept = []
        for seg in segments:
            _filter_requests(seg["requests"], sid, own, b)
            if own.get(("u", seg["turn_key"]), sid) != sid and not seg["requests"]:
                b.dropped_prompts += 1      # a copied prompt with nothing new in it
                continue
            kept.append(seg)
        for env in H.turn_envelopes(st, kept, ident, False):
            d = env["data"]
            b.turns += 1
            b.envs.append(_finish(env, d.get("ended_at") or d.get("started_at") or fallback_ts))

        for bd in boundaries:
            if bd.get("uuid") and own.get(("c", bd["uuid"]), sid) != sid:
                b.dropped_compactions += 1
                continue
            env = H.compact_envelope(st, ident, None, bd)
            if not bd.get("timestamp"):
                env["data"]["occurred_at"] = time_before(bd["offset"] + 1)
            st["compactions"] += 1
            b.compactions += 1
            b.envs.append(_finish(env, env["data"]["occurred_at"]))

        st["offset"] = start + len(data)
        st["behind"] = not caught_up
        if caught_up or not data:
            carry = st.get("carry")
            if carry:
                _filter_requests(carry["requests"], sid, own, b)
                if not carry["requests"]:
                    st["carry"] = None
                elif not H.latest(carry.get("ended_at"), carry.get("started_at"), st.get("last_turn_ended_at")):
                    # No timestamp anywhere: use the file's own time, never the
                    # time of the run, so a re-run stays byte-identical.
                    carry["ended_at"] = fallback_ts
            env = H.carry_turn_envelope(st, ident)
            if env:
                b.continuations += 1
                b.envs.append(_finish(env, env["data"]["ended_at"]))
            st["behind"] = False
            break

    b.envs = send_order(b.envs)
    for env in b.envs:
        if env["kind"] != "turn":
            continue
        for r in env["data"]["requests"]:
            b.requests += 1
            acc = b.tokens.setdefault(r["model"], [0, 0, 0, 0, 0])
            for i, k in enumerate(("input_tokens", "output_tokens", "cache_read_tokens",
                                   "cache_write_5m_tokens", "cache_write_1h_tokens")):
                acc[i] += r[k]
    # Nothing was sent at the end of the chat: the hook mustn't send one later.
    st["end_reason"] = None
    st["end_sent"] = True
    return b


# ---------------------------------------------------------------------------
# Subagents only
# ---------------------------------------------------------------------------

def find_subagent_files(root):
    """[(session id of the folder, path)] for <root>/<project>/<sid>/subagents/agent-*.jsonl."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        if os.path.basename(dirpath) != "subagents":
            continue
        sid = os.path.basename(os.path.dirname(dirpath))
        if not H.SESSION_ID_RE.match(sid):
            continue
        for name in sorted(filenames):
            if name.startswith("agent-") and name.endswith(".jsonl"):
                out.append((sid, os.path.join(dirpath, name)))
    return out


PRICE_ROW = re.compile(r"\(\s*'([^']+)',\s*'\d{4}-\d{2}-\d{2}',\s*([\d.]+),\s*([\d.]+),\s*([\d.]+),\s*([\d.]+),\s*([\d.]+)\s*,")


def load_prices():
    """model -> USD per Mtok [input, output, cache read, write 5m, write 1h],
    from the seed in the first migration (the receiver's own table). For the
    dry run's estimate only: the receiver prices what is stored."""
    p = os.path.join(os.path.dirname(HERE), "supabase", "migrations", "0001_collect_schema.sql")
    try:
        with open(p, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return {}
    return dict((m.group(1), [float(m.group(i)) for i in range(2, 7)]) for m in PRICE_ROW.finditer(text))


def normalize_model(m):
    """As the receiver (private.normalize_model): spaces trimmed, lower case,
    no trailing [..] or -YYYYMMDD. '' where the receiver stores null."""
    m = (m or "").strip(" ").lower()
    m = re.sub(r"\[[^\]]*\]$", "", m)
    return re.sub(r"-\d{8}$", "", m)


def est_cost(prices, model, tokens):
    p = prices.get(normalize_model(model))
    if p is None:
        return None
    return sum(t * u for t, u in zip(tokens, p)) / 1e6


def chat_prompts(sid, p):
    """(hook state after reading the whole main transcript, [(started_at, uuid, turn_index)])."""
    st = H.new_state(sid)
    st["transcript_path"] = p
    prompts = []
    if not p:
        return st, prompts
    while True:
        data, start, _, caught_up = H.read_new_bytes(p, st["offset"], H.PAGE_BYTES)
        segments, _ = H.apply_lines(st, data, start, True)
        prompts.extend((s["started_at"], s["turn_key"], s["turn_index"]) for s in segments)
        st["offset"] = start + len(data)
        if caught_up or not data:
            return st, prompts


def parent_of(st, prompts, req):
    """The parent prompt: the one the request's promptId maps to; else the
    last prompt that started before it; else `start`."""
    hit = st["prompt_ids"].get(req.get("prompt_id")) if req.get("prompt_id") else None
    if hit:
        return hit[0], hit[1]
    t = H.parse_ts(req.get("started_at") or req.get("ended_at"))
    best = None
    for ts, uuid, idx in prompts:
        pt = H.parse_ts(ts)
        if t is not None and pt is not None and pt <= t and (best is None or pt >= best[0]):
            best = (pt, uuid, idx)
    return (best[1], best[2]) if best else ("start", 0)


SUBAGENT_HOOK_VERSION = (1, 1, 0)


def installed_hook_version():
    """The installed hook's HOOK_VERSION as a tuple, or None if no hook is
    installed in ~/.claude/usage-hook/ (or it names no version)."""
    try:
        with open(H.path("usage_hook.py"), "r", encoding="utf-8") as f:
            m = re.search(r'^HOOK_VERSION = "(\d+)\.(\d+)\.(\d+)"', f.read(), re.M)
    except OSError:
        return None
    return tuple(int(x) for x in m.groups()) if m else ()


def subagent_backfill(root, tracked, prices, sender=None):
    """Subagent usage for chats already sent. Never writes hook state: the
    hook keys the same requests the same way (subagent_key), so whatever it
    sends later for these files is answered `duplicate`."""
    mains = dict(find_transcripts(root)[0])
    files = find_subagent_files(root)
    now = time.time()
    rep = {"root": root, "files": len(files), "still_running": 0, "copies": 0, "chats": 0,
           "requests": 0, "tokens": {}, "est_cost_usd": 0.0, "est_cost_by_model": {}, "unpriced_requests": 0,
           "not_sent_chat_unknown": {"chats": 0, "requests": 0}, "chats_with_session_end": 0,
           "by_chat": {}}
    best = {}       # message id -> (owner sid, request, agent type, path)
    for dir_sid, p in files:
        try:
            with open(p, "rb") as f:
                data = f.read()
        except OSError:
            continue
        hold = not H.subagent_finished(p, now)
        if hold:
            rep["still_running"] += 1
        name = os.path.basename(p)
        reqs, _, _, _ = H.parse_subagent(data, 0, None, hold, name[len("agent-"):-len(".jsonl")])
        agent_type = H.subagent_meta(p).get("agentType")
        for r in reqs:
            # A forked/resumed chat copies its parent's agent files; the line's
            # sessionId still names the parent, which owns the request.
            owner = r["session_id"] if r["session_id"] in mains else dir_sid
            prev = best.get(r["mid"])
            if prev is not None:
                rep["copies"] += 1
                # Counted once: a copy may be cut short, so keep the max.
                prev[1]["tokens"] = [max(a, b) for a, b in zip(prev[1]["tokens"], r["tokens"])]
                if prev[1]["session_id"] != prev[0] and r["session_id"] == owner:
                    best[r["mid"]] = (owner, prev[1], prev[2], p)   # a line that names its chat wins
                continue
            best[r["mid"]] = (owner, r, agent_type if isinstance(agent_type, str) else None, p)

    by_owner = {}
    for mid in sorted(best):
        owner, r, agent_type, p = best[mid]
        by_owner.setdefault(owner, []).append((r, agent_type, p))

    envs = []
    for owner in sorted(by_owner):
        items = by_owner[owner]
        if owner not in tracked:
            rep["not_sent_chat_unknown"]["chats"] += 1
            rep["not_sent_chat_unknown"]["requests"] += len(items)
            continue
        st, prompts = chat_prompts(owner, mains.get(owner))
        hook_state = H.read_json(H.state_path(owner)) or {}
        ident = {"cli_session_id": owner, "cloud_session_id": None}
        chat = {"requests": 0, "est_cost_usd": 0.0}
        for r, agent_type, p in items:
            parent, idx = parent_of(st, prompts, r)
            env = H.subagent_turn_envelope(st, ident, r, parent, idx, _iso_mtime(p), agent_type)
            envs.append(_finish(env, env["data"]["ended_at"]))
            req = env["data"]["requests"][0]
            tokens = [req[k] for k in ("input_tokens", "output_tokens", "cache_read_tokens",
                                       "cache_write_5m_tokens", "cache_write_1h_tokens")]
            acc = rep["tokens"].setdefault(req["model"], [0, 0, 0, 0, 0])
            rep["tokens"][req["model"]] = [a + t for a, t in zip(acc, tokens)]
            c = est_cost(prices, req["model"], tokens)
            if c is None:
                rep["unpriced_requests"] += 1
            else:
                rep["est_cost_usd"] += c
                chat["est_cost_usd"] += c
                rep["est_cost_by_model"][req["model"]] = rep["est_cost_by_model"].get(req["model"], 0.0) + c
            chat["requests"] += 1
        rep["chats"] += 1
        rep["requests"] += chat["requests"]
        if hook_state.get("end_reason"):
            # Its session_end totals (the baseline) were sent without these
            # tokens: cost still counts them, the token columns won't.
            rep["chats_with_session_end"] += 1
            chat["session_end_sent"] = True
        rep["by_chat"][owner] = chat

    envs.sort(key=lambda e: (e["data"]["cli_session_id"], H.parse_ts(e["data"]["ended_at"]) or 0,
                             e["idempotency_key"]))
    if sender:
        for env in envs:
            sender.send(H.encoded(env), env["idempotency_key"])
            if sender.stopped:
                break
    return rep, envs


# ---------------------------------------------------------------------------
# Metadata fix for chats already stored
# ---------------------------------------------------------------------------

META_COLUMNS = ("cwd", "repo", "git_branch", "title", "last_model")
DEFAULT_SQL_OUT = os.path.join(os.path.dirname(HERE), "backfill", "fix-16-metadata.sql")

# Laptop chats with a null metadata column. Read-only; flags only, no text.
# Run it yourself and pass the output with --db-json, or let --fix-metadata
# run it through `supabase db query --remote --read-only`.
FIX_QUERY = (
    "select c.cli_session_id, c.cwd is null as cwd_null, c.repo is null as repo_null, "
    "c.git_branch is null as git_branch_null, c.title is null as title_null, "
    "c.last_model is null as last_model_null "
    "from public.chats c join public.sources s on s.id = c.source_id "
    "where s.name = 'laptop' and c.cli_session_id is not null "
    "and (c.cwd is null or c.repo is null or c.git_branch is null or c.title is null "
    "or c.last_model is null) "
    "order by c.cli_session_id"
)


def is_scratch(cwd):
    """A Claude Desktop scratch folder (…/Claude/scratch-workspaces/…): never a
    git repo, so no repo is the right answer there."""
    return isinstance(cwd, str) and "/scratch-workspaces/" in cwd.replace("\\", "/")


def transcript_metadata(sid, p, patterns):
    """{cwd, repo, git_branch, title, last_model} exactly as the hook would send
    them after reading the whole transcript: the last cwd / gitBranch on any
    line, the custom title (else the summary) redacted with the secret
    patterns, the repo read from the folder's .git/config, and the last
    main-chain model (the hook skips `<synthetic>` and sidechain lines),
    normalised as the receiver stores it (private.normalize_model). None where
    there is nothing."""
    st, _ = chat_prompts(sid, p)
    ident = H.chat_identity(st, patterns)
    out = dict((k, ident.get(k) or None) for k in META_COLUMNS if k != "last_model")
    out["last_model"] = normalize_model(ident.get("model")) or None
    return out


def parse_db_rows(text):
    """Rows from a JSON export: a list of rows, or the CLI's {"rows": [...]}
    (anything before the first '{' or '[' is ignored, e.g. a "Target:" line).
    Each row: cli_session_id plus <column>_null booleans."""
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        raise ValueError("no JSON in the DB export")
    obj, _ = json.JSONDecoder().raw_decode(text[min(starts):])
    rows = obj.get("rows") if isinstance(obj, dict) else obj
    if not isinstance(rows, list):
        raise ValueError("the DB export has no rows list")
    out = []
    for r in rows:
        sid = r.get("cli_session_id") if isinstance(r, dict) else None
        if not isinstance(sid, str) or not H.SESSION_ID_RE.match(sid):
            raise ValueError("bad row in the DB export: %r" % (r,))
        flags = {}
        for k in META_COLUMNS:
            v = r.get(k + "_null")
            if not isinstance(v, bool):
                raise ValueError("row %s: %s_null is not true/false" % (sid, k))
            flags[k] = v
        out.append((sid, flags))
    return out


def db_rows_from_cli(workdir):
    """Run FIX_QUERY read-only against the linked (remote) project."""
    import subprocess
    if not os.path.isfile(os.path.join(workdir, "supabase", ".temp", "project-ref")):
        raise ValueError("%s is not linked to a Supabase project (pass --supabase-workdir <main checkout> "
                         "or --db-json FILE)" % workdir)
    try:
        r = subprocess.run(["supabase", "--workdir", workdir, "db", "query", "--remote", "--read-only", FIX_QUERY],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    except subprocess.TimeoutExpired:
        raise ValueError("supabase db query timed out (120 s)")
    if r.returncode != 0:
        raise ValueError("supabase db query failed: %s" % r.stderr.decode("utf-8", "replace")[-400:])
    return parse_db_rows(r.stdout.decode("utf-8"))


def fix_metadata(root, rows, patterns):
    """Dry run: what can be filled for stored laptop chats with null metadata.
    Returns (report, fills); fills = [{cli_session_id, cwd, repo, git_branch,
    title, last_model}] with a value only where the DB column is null and the transcript
    has one (None elsewhere: the SQL never overwrites a value)."""
    mains = dict(find_transcripts(root)[0])
    rep = {"root": root, "db_chats": len(rows), "no_transcript": [], "fixable": 0,
           "fill_by_column": dict((k, 0) for k in META_COLUMNS),
           "still_null_by_column": dict((k, 0) for k in META_COLUMNS),
           "scratch": [], "repo_not_found": [], "no_title_in_transcript": [], "chats": []}
    fills = []
    for sid, nulls in rows:
        p = mains.get(sid)
        if not p:
            rep["no_transcript"].append(sid)
            for k in META_COLUMNS:
                rep["still_null_by_column"][k] += 1 if nulls[k] else 0
            continue
        meta = transcript_metadata(sid, p, patterns)
        fill = dict((k, meta[k] if nulls[k] else None) for k in META_COLUMNS)
        scratch = is_scratch(meta["cwd"])
        if scratch:
            rep["scratch"].append(sid)
        for k in META_COLUMNS:
            if fill[k] is not None:
                rep["fill_by_column"][k] += 1
            elif nulls[k]:
                rep["still_null_by_column"][k] += 1
        if nulls["repo"] and meta["repo"] is None and not scratch:
            why = "folder no longer on disk" if meta["cwd"] and not os.path.isdir(meta["cwd"]) else \
                  ("no cwd in transcript" if not meta["cwd"] else "not a git repo with an origin remote")
            rep["repo_not_found"].append({"cli_session_id": sid, "cwd": meta["cwd"], "why": why})
        if nulls["title"] and meta["title"] is None:
            rep["no_title_in_transcript"].append(sid)
        changes = [k for k in META_COLUMNS if fill[k] is not None]
        rep["chats"].append({"cli_session_id": sid, "fills": changes, "scratch": scratch,
                             "cwd": meta["cwd"], "repo": meta["repo"], "git_branch": meta["git_branch"],
                             "has_title": meta["title"] is not None})
        if changes:
            rep["fixable"] += 1
            fill["cli_session_id"] = sid
            fills.append(fill)
    rep["scratch_count"] = len(rep["scratch"])
    return rep, fills


def sql_literal(v):
    """A standard SQL string literal (standard_conforming_strings on: a
    backslash is an ordinary character, a quote is doubled)."""
    if v is None:
        return "NULL"
    if not isinstance(v, str):
        raise ValueError("not text: %r" % (v,))
    if "\x00" in v:
        raise ValueError("NUL character can't be stored in a text column")
    return "'" + v.replace("'", "''") + "'"


def fix_sql(fills, note=""):
    """One-off SQL for the fills: one transaction; only null columns change
    (coalesce keeps any value); matched by cli_session_id on the laptop source
    only; aborts (nothing changes) unless exactly len(fills) chats match before
    the update and exactly that many are updated."""
    for f in fills:
        if not H.SESSION_ID_RE.match(f["cli_session_id"]):
            raise ValueError("bad cli_session_id %r" % f["cli_session_id"])
    n = len(fills)
    pred = " or ".join("(c.%s is null and f.%s is not null)" % (k, k) for k in META_COLUMNS)
    L = []
    L.append("-- Ticket #16: fill null chat metadata for laptop chats sent by hook/backfill.py.")
    L.append("-- Generated by `python3 hook/backfill.py --fix-metadata` (dry run). %s" % note)
    L.append("-- Changes %d chats. Only columns that are null now are filled; nothing else moves." % n)
    L.append("-- Aborts with no change if the number of chats to change differs from %d" % n)
    L.append("-- (e.g. the hook filled one meanwhile): re-run the dry run then.")
    L.append("begin;")
    L.append("set local standard_conforming_strings = on;")
    L.append("create temp table fix16 (cli_session_id text primary key, cwd text, repo text, "
             "git_branch text, title text, last_model text) on commit drop;")
    if fills:
        L.append("insert into fix16 (cli_session_id, %s) values" % ", ".join(META_COLUMNS))
        L.append(",\n".join("  (%s)" % ", ".join(sql_literal(f[k]) for k in ("cli_session_id",) + META_COLUMNS)
                            for f in fills) + ";")
    L.append("do $fix16$")
    L.append("declare")
    L.append("  v_expected constant integer := %d;" % n)
    L.append("  v_found integer;")
    L.append("  v_updated integer;")
    L.append("begin")
    L.append("  select count(*) into v_found")
    L.append("    from public.chats c")
    L.append("    join public.sources s on s.id = c.source_id and s.name = 'laptop'")
    L.append("    join fix16 f on f.cli_session_id = c.cli_session_id")
    L.append("   where %s;" % pred)
    L.append("  if v_found <> v_expected then")
    L.append("    raise exception 'fix-16: expected % chats to change, found %; nothing changed', v_expected, v_found;")
    L.append("  end if;")
    L.append("  update public.chats c set")
    L.append(",\n".join("         %s = coalesce(c.%s, f.%s)" % (k, k, k) for k in META_COLUMNS))
    L.append("    from fix16 f, public.sources s")
    L.append("   where s.id = c.source_id and s.name = 'laptop' and f.cli_session_id = c.cli_session_id")
    L.append("     and (%s);" % pred)
    L.append("  get diagnostics v_updated = row_count;")
    L.append("  if v_updated <> v_expected then")
    L.append("    raise exception 'fix-16: updated % chats, expected %; rolled back', v_updated, v_expected;")
    L.append("  end if;")
    L.append("  raise notice 'fix-16: % chats updated', v_updated;")
    L.append("end")
    L.append("$fix16$;")
    L.append("commit;")
    return "\n".join(L) + "\n"


def fix_report_text(r, sql_out):
    L = ["Metadata fix: DRY RUN, nothing sent, the database is not changed",
         "", "Laptop transcripts: %s" % r["root"],
         "  laptop chats in the DB with a null cwd / repo / git_branch / title / last_model: %d" % r["db_chats"],
         "  no transcript on this laptop (left as they are): %d" % len(r["no_transcript"]),
         "  chats the SQL fills: %d" % r["fixable"],
         "  filled by column: %s" % ", ".join("%s %d" % (k, r["fill_by_column"][k]) for k in META_COLUMNS),
         "  still null after it: %s" % ", ".join("%s %d" % (k, r["still_null_by_column"][k]) for k in META_COLUMNS),
         "  scratch-folder chats (Claude Desktop scratch-workspaces, no git, so no repo is correct): %d"
         % r["scratch_count"]]
    if r["repo_not_found"]:
        L.append("  repo not found outside scratch folders: %d" % len(r["repo_not_found"]))
        for x in r["repo_not_found"]:
            L.append("    %s  %s  (%s)" % (x["cli_session_id"], x["cwd"], x["why"]))
    if r["no_title_in_transcript"]:
        L.append("  no title in the transcript (no custom-title or summary line): %d"
                 % len(r["no_title_in_transcript"]))
    for sid in r["no_transcript"]:
        L.append("  no transcript: %s" % sid)
    L.append("")
    L.append("  by chat (columns filled; folder):")
    for c in r["chats"]:
        where = "scratch folder" if c["scratch"] else (c["repo"] or c["cwd"] or "no cwd")
        L.append("    %s  %-41s %s" % (c["cli_session_id"], ",".join(c["fills"]) or "-", where))
    L.append("")
    L.append("SQL written to %s (not run). Run it only after approval." % sql_out if sql_out else
             "Nothing to fill: no SQL written.")
    return "\n".join(L)


def run_fix_metadata(args, patterns, out):
    try:
        if args.db_json:
            with open(args.db_json, "r", encoding="utf-8") as f:
                rows = parse_db_rows(f.read())
        else:
            rows = db_rows_from_cli(os.path.expanduser(args.supabase_workdir or os.path.dirname(HERE)))
    except (OSError, ValueError) as e:
        out.write("error: %s\n" % e)
        return 2
    root = os.path.expanduser(args.projects)
    rep, fills = fix_metadata(root, rows, patterns)
    sql_out = None
    if fills:
        sql_out = os.path.expanduser(args.sql_out or DEFAULT_SQL_OUT)
        os.makedirs(os.path.dirname(sql_out) or ".", exist_ok=True)
        with open(sql_out, "w", encoding="utf-8") as f:
            f.write(fix_sql(fills, "Expected rows: %d." % len(fills)))
    rep["sql_out"] = sql_out
    out.write((json.dumps(rep, indent=2) if args.json else fix_report_text(rep, sql_out)) + "\n")
    return 0


# ---------------------------------------------------------------------------
# Receipts files (Part A writes them; this sends them)
# ---------------------------------------------------------------------------

def read_receipts(p):
    """[(line_no, raw bytes, envelope)] and [(line_no, reason)] for bad lines."""
    good, bad = [], []
    with open(p, "rb") as f:
        for i, raw in enumerate(f, 1):
            raw = raw.rstrip(b"\r\n")
            if not raw.strip():
                continue
            try:
                env = json.loads(raw.decode("utf-8"))
            except Exception:
                bad.append((i, "not JSON"))
                continue
            reason = receipt_problem(env) or (len(raw) > H.MAX_BODY and "over the body limit") or None
            if reason:
                bad.append((i, reason))
            else:
                good.append((i, raw, env))
    return good, bad


def receipt_problem(env):
    if not isinstance(env, dict):
        return "not an object"
    if env.get("v") != 1:
        return "v is not 1"
    if env.get("kind") != "receipt":
        return "kind is not receipt"
    k = env.get("idempotency_key")
    if not isinstance(k, str) or not 8 <= len(k) <= 256:
        return "bad idempotency_key"
    if H.parse_ts(env.get("sent_at")) is None:
        return "bad sent_at"
    d = env.get("data")
    if not isinstance(d, dict):
        return "no data"
    if not isinstance(d.get("cli_session_id"), str) or not H.SESSION_ID_RE.match(d["cli_session_id"]):
        return "bad cli_session_id"
    if not isinstance(d.get("totals"), dict):
        return "no totals"
    src = d.get("source")
    if not isinstance(src, str) or not src or src == "backfill":
        return "no data.source (the session's environment, e.g. cloud-default)"
    return None


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------

class Sender(object):
    def __init__(self, endpoint, key, sleep=time.sleep):
        self.endpoint = endpoint
        self.key = key
        self.sleep = sleep
        self.counts = {"processed": 0, "duplicate": 0, "conflict": 0, "rejected": 0, "failed": 0}
        self.rejected = []      # (idempotency key, status)
        self.stopped = None     # reason the whole run stopped

    def send(self, body, idem):
        """True if the receiver has the envelope (2xx)."""
        if self.stopped:
            return False
        delay = RETRY_SLEEP
        for attempt in range(SEND_ATTEMPTS):
            status, reply = post(self.endpoint, self.key, body)
            if 200 <= status < 300:
                if reply.get("duplicate"):
                    self.counts["duplicate"] += 1
                elif reply.get("conflict"):
                    self.counts["conflict"] += 1
                else:
                    self.counts["processed"] += 1
                return True
            if status in (400, 405, 413, 422):
                self.counts["rejected"] += 1
                self.rejected.append((idem, status))
                return False
            if status in (401, 403, 429):
                self.stopped = "HTTP %d" % status
                return False
            if attempt + 1 < SEND_ATTEMPTS:
                self.sleep(delay)
                delay *= 2
        self.counts["failed"] += 1
        self.stopped = "network error" if status == 0 else "HTTP %d" % status
        return False


def post(endpoint, key, body):
    """(status, reply JSON or {}); status 0 = no reply."""
    import urllib.request
    import urllib.error
    req = urllib.request.Request(endpoint, data=body, method="POST", headers={
        "content-type": "application/json",
        "x-ingest-key": key,
        "user-agent": "claude-usage-backfill/%s" % BACKFILL_VERSION,
    })
    try:
        with urllib.request.urlopen(req, timeout=H.HTTP_TIMEOUT * 3) as r:
            raw = r.read(65536)
            status = r.status
    except urllib.error.HTTPError as e:
        return e.code, {}
    except Exception:
        return 0, {}
    try:
        reply = json.loads(raw.decode("utf-8"))
    except Exception:
        reply = {}
    return status, reply if isinstance(reply, dict) else {}


def save_state(b):
    """Hand the chat to the hook: write its state as if the hook had read the
    whole file. Only if the hook hasn't started tracking it meanwhile."""
    H.ensure_dirs()
    with H.FileLock("session-" + b.sid, STATE_LOCK_WAIT) as got:
        if not got or os.path.exists(H.state_path(b.sid)):
            return False
        H.write_json_atomic(H.state_path(b.sid), b.state)
        return True


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def day(ts):
    return ts[:10] if isinstance(ts, str) else None


def report_text(r):
    L = []
    L.append("Backfill %s" % ("SEND" if r["mode"] == "send" else "DRY RUN (nothing sent, nothing written)"))
    if r.get("laptop"):
        lp = r["laptop"]
        L.append("")
        L.append("Laptop transcripts: %s" % lp["root"])
        L.append("  transcript files:              %d (+ %d subagent files: send them with --subagents-only)"
                 % (lp["files"], lp["subagent_files"]))
        if lp["bad_names"]:
            L.append("  skipped, name isn't a session id: %d" % lp["bad_names"])
        L.append("  already tracked by the hook:   %d chats (skipped: the hook sent them)" % lp["tracked"])
        L.append("  earliest date found:           %s (latest %s)" % (lp["earliest"], lp["latest"]))
        L.append("  to send:")
        L.append("    chats:                       %d" % lp["chats"])
        L.append("    turns:                       %d user turns + %d continuation turns"
                 % (lp["turns"], lp["continuations"]))
        L.append("    compactions:                 %d" % lp["compactions"])
        L.append("    transcript chunks:           %d (%.1f MB)" % (lp["chunks"], lp["chunk_bytes"] / 1e6))
        L.append("    API requests:                %d" % lp["requests"])
        L.append("  not sent (copied from a parent/forked chat): %d requests, %d prompts, %d compactions"
                 % (lp["dropped_requests"], lp["dropped_prompts"], lp["dropped_compactions"]))
        if lp["empty"]:
            L.append("  chats with no turns (sent as transcript only): %d" % lp["empty"])
        L.append("  chats by month: %s" % ", ".join("%s %d" % kv for kv in sorted(lp["by_month"].items())))
        L.append("  tokens by model (input / output / cache read / cache write 5m / 1h):")
        for m, t in sorted(lp["tokens"].items()):
            L.append("    %-34s %s" % (m, " / ".join("{:,}".format(x) for x in t)))
    if r.get("subagents"):
        sa = r["subagents"]
        L.append("")
        L.append("Subagent usage only: %s" % sa["root"])
        L.append("  subagent files:                %d (%d still running: their last message waits for a re-run)"
                 % (sa["files"], sa["still_running"]))
        L.append("  requests in more than one file (copied into a forked chat, counted once): %d" % sa["copies"])
        L.append("  to send:")
        L.append("    chats:                       %d" % sa["chats"])
        L.append("    API requests:                %d (usage-only turns on the parent chat)" % sa["requests"])
        L.append("    est. cost added:             $%.2f (base prices; %d unpriced requests)"
                 % (sa["est_cost_usd"], sa["unpriced_requests"]))
        nu = sa["not_sent_chat_unknown"]
        if nu["chats"]:
            L.append("  not sent, chat not sent yet (run the normal backfill first): %d chats, %d requests"
                     % (nu["chats"], nu["requests"]))
        if sa["chats_with_session_end"]:
            L.append("  chats that already sent a session_end: %d (cost rises; their token totals don't)"
                     % sa["chats_with_session_end"])
        L.append("  tokens by model (input / output / cache read / cache write 5m / 1h), est. cost:")
        for m, t in sorted(sa["tokens"].items()):
            c = sa["est_cost_by_model"].get(m)
            L.append("    %-34s %s  %s" % (m, " / ".join("{:,}".format(x) for x in t),
                                          "$%.2f" % c if c is not None else "unpriced"))
        L.append("  install the new hook (laptop) and paste the regenerated cloud block BEFORE sending this")
        L.append("  by chat (requests, est. cost):")
        for sid, c in sorted(sa["by_chat"].items()):
            L.append("    %s  %d  $%.2f%s" % (sid, c["requests"], c["est_cost_usd"],
                                             "  (session_end sent)" if c.get("session_end_sent") else ""))
    for rc in r.get("receipts", []):
        L.append("")
        L.append("Receipts file: %s" % rc["path"])
        L.append("  receipts: %d valid, %d invalid" % (rc["valid"], len(rc["invalid"])))
        for line_no, why in rc["invalid"][:50]:
            L.append("    line %d: %s" % (line_no, why))
        if rc.get("not_sent"):
            L.append("  NOT SENT: %d receipts" % len(rc["not_sent"]))
            for line_no, why in rc["not_sent"][:50]:
                L.append("    line %d: %s" % (line_no, why))
        if rc["valid"]:
            L.append("  by source: %s" % ", ".join("%s %d" % kv for kv in sorted(rc["by_source"].items())))
            L.append("  earliest first_seen_at: %s" % rc["earliest"])
    if r.get("sent"):
        s = r["sent"]
        L.append("")
        L.append("Sent: %d processed, %d duplicate (already stored), %d conflict, %d rejected, %d failed"
                 % (s["processed"], s["duplicate"], s["conflict"], s["rejected"], s["failed"]))
        L.append("  chats handed to the hook (state written): %d" % s["handed_over"])
        for idem, status in s["rejected_keys"][:20]:
            L.append("  rejected %d: %s" % (status, idem))
        if s["stopped"]:
            L.append("  STOPPED: %s. Fix it and re-run: what was stored is answered `duplicate`." % s["stopped"])
    if _log_lines:
        L.append("")
        L.extend("note: %s" % x for x in _log_lines[:20])
    return "\n".join(L)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run(args, stdin=None, out=None):
    out = out or sys.stdout
    stdin = stdin if stdin is not None else sys.stdin
    if not os.environ.get("USAGE_HOOK_PATTERNS"):
        repo_patterns = os.path.join(os.path.dirname(HERE), "shared", "secret-patterns.json")
        if os.path.exists(repo_patterns):
            os.environ["USAGE_HOOK_PATTERNS"] = repo_patterns
    H._PATTERNS = None
    patterns = H.load_patterns()
    if not patterns:
        out.write("error: secret patterns missing or unusable (shared/secret-patterns.json); nothing done\n")
        return 2

    if args.fix_metadata:
        if args.send or args.subagents_only or args.receipts or args.skip_laptop:
            out.write("error: --fix-metadata is a dry run on its own; it can't be combined with "
                      "--send, --subagents-only, --receipts or --skip-laptop\n")
            return 2
        return run_fix_metadata(args, patterns, out)

    sender = None
    if args.send:
        if not args.key_stdin:
            out.write("error: --send needs the backfill key on stdin (--key-stdin)\n")
            return 2
        key = stdin.read().strip()
        if not key:
            out.write("error: no key on stdin\n")
            return 2
        endpoint = args.endpoint or (H.read_json(H.path("config.json"), {}) or {}).get("endpoint")
        if not endpoint:
            out.write("error: no endpoint (pass --endpoint or install the hook)\n")
            return 2
        sender = Sender(endpoint, key)

    rep = {"mode": "send" if sender else "dry-run"}
    handed = 0

    if args.subagents_only:
        if args.receipts or args.skip_laptop:
            out.write("error: --subagents-only can't be combined with --receipts or --skip-laptop\n")
            return 2
        # Order matters: a pre-#8 hook's next session_end reports totals
        # without subagent tokens, and as the newest baseline it would hide
        # the tokens sent here. Install the new hook first.
        ver = installed_hook_version()
        if ver is not None and ver < SUBAGENT_HOOK_VERSION:
            msg = ("the installed hook (%s) predates subagent counting (needs %s): run `python3 hook/install.py` "
                   "and paste the regenerated cloud block first" % (".".join(map(str, ver)) or "unknown version",
                                                                     ".".join(map(str, SUBAGENT_HOOK_VERSION))))
            if sender:
                out.write("error: %s; nothing sent\n" % msg)
                return 2
            _log_lines.append("WARNING: " + msg)
        root = os.path.expanduser(args.projects)
        rep["subagents"], _ = subagent_backfill(root, tracked_sessions(), load_prices(), sender)
        if sender:
            rep["sent"] = dict(sender.counts, handed_over=0, rejected_keys=sender.rejected, stopped=sender.stopped)
        out.write((json.dumps(rep, indent=2, default=str) if args.json else report_text(rep)) + "\n")
        return 1 if sender and (sender.stopped or sender.counts["rejected"]) else 0

    if not args.skip_laptop:
        root = os.path.expanduser(args.projects)
        mains, subagents, bad = find_transcripts(root)
        tracked = tracked_sessions()
        scans = [Scan(sid, p) for sid, p in mains]
        own = owners(scans, tracked)
        firsts = [s.first_ts for s in scans if s.first_ts]
        lasts = [s.last_ts for s in scans if s.last_ts]
        lp = {
            "root": root, "files": len(mains), "subagent_files": subagents, "bad_names": len(bad),
            "tracked": sum(1 for s in scans if s.sid in tracked),
            "earliest": day(min(firsts, key=H.parse_ts)) if firsts else None,
            "latest": day(max(lasts, key=H.parse_ts)) if lasts else None,
            "chats": 0, "turns": 0, "continuations": 0, "compactions": 0, "chunks": 0, "chunk_bytes": 0,
            "requests": 0, "dropped_requests": 0, "dropped_prompts": 0, "dropped_compactions": 0,
            "empty": 0, "by_month": {}, "tokens": {},
        }
        for s in sorted(scans, key=lambda s: (H.parse_ts(s.first_ts) or 0, s.sid)):
            if s.sid in tracked:
                continue
            b = build(s.sid, s.path, own, patterns)
            if not b.envs:
                continue
            lp["chats"] += 1
            for k in ("turns", "continuations", "compactions", "chunks", "chunk_bytes", "requests",
                      "dropped_requests", "dropped_prompts", "dropped_compactions"):
                lp[k] += getattr(b, k)
            if not b.turns and not b.continuations:
                lp["empty"] += 1
            month = (s.first_ts or "unknown")[:7]
            lp["by_month"][month] = lp["by_month"].get(month, 0) + 1
            for m, t in b.tokens.items():
                acc = lp["tokens"].setdefault(m, [0, 0, 0, 0, 0])
                lp["tokens"][m] = [a + x for a, x in zip(acc, t)]
            if sender:
                sys.stderr.write("sending %s (%d envelopes)\n" % (s.sid, len(b.envs)))
                ok = True
                for env in b.envs:
                    if not sender.send(H.encoded(env), env["idempotency_key"]):
                        ok = False
                        if sender.stopped:
                            break
                if ok and save_state(b):
                    handed += 1
                if sender.stopped:
                    break
        rep["laptop"] = lp

    rep["receipts"] = []
    failed_receipts = False
    for p in args.receipts or []:
        good, bad = read_receipts(p)
        firsts = [e["data"].get("first_seen_at") for _, _, e in good if H.parse_ts(e["data"].get("first_seen_at"))]
        by_source = {}
        for _, _, e in good:
            src = e["data"]["source"]
            by_source[src] = by_source.get(src, 0) + 1
        not_sent = []
        if sender:
            for line_no, raw, env in good:
                if sender.stopped:
                    not_sent.append((line_no, "not attempted: run stopped (%s)" % sender.stopped))
                    continue
                before = sender.counts["rejected"]
                if not sender.send(raw, env["idempotency_key"]):
                    if sender.counts["rejected"] > before:
                        not_sent.append((line_no, "rejected with HTTP %d" % sender.rejected[-1][1]))
                    else:
                        not_sent.append((line_no, "not sent: %s" % (sender.stopped or "failed")))
        rep["receipts"].append({"path": p, "valid": len(good), "invalid": bad, "not_sent": not_sent,
                                "by_source": by_source,
                                "earliest": min(firsts, key=H.parse_ts) if firsts else None})
        if bad or not_sent:
            failed_receipts = True

    if sender:
        rep["sent"] = dict(sender.counts, handed_over=handed, rejected_keys=sender.rejected,
                           stopped=sender.stopped)

    if args.json:
        out.write(json.dumps(rep, indent=2, default=str) + "\n")
    else:
        out.write(report_text(rep) + "\n")
    if failed_receipts:
        return 1          # a receipt line was invalid or not sent (dry run too)
    if sender and (sender.stopped or sender.counts["rejected"]):
        return 1
    return 0


def parse_args(argv):
    ap = argparse.ArgumentParser(description="Backfill old chats into the usage dashboard (dry run by default).")
    ap.add_argument("--projects", default="~/.claude/projects", help="laptop transcripts root (default %(default)s)")
    ap.add_argument("--skip-laptop", action="store_true", help="don't read laptop transcripts (send receipts only)")
    ap.add_argument("--receipts", action="append", metavar="FILE",
                    help="a receipts JSON-lines file (one receipt envelope per line); repeatable")
    ap.add_argument("--send", action="store_true", help="really send (default: dry run)")
    ap.add_argument("--key-stdin", action="store_true", help="read the backfill ingest key from stdin")
    ap.add_argument("--endpoint", help="ingest URL (default: the installed hook's endpoint)")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    ap.add_argument("--subagents-only", action="store_true",
                    help="send only subagent usage (<chat>/subagents/agent-*.jsonl) for chats already sent")
    ap.add_argument("--fix-metadata", action="store_true",
                    help="dry run: for stored laptop chats with a null cwd/repo/git_branch/title/last_model, "
                         "report what the transcripts can fill and write a guarded one-off SQL file (not run)")
    ap.add_argument("--db-json", metavar="FILE",
                    help="with --fix-metadata: the output of FIX_QUERY (see backfill.py) as JSON, instead of "
                         "running it with `supabase db query --remote --read-only`")
    ap.add_argument("--supabase-workdir", metavar="DIR",
                    help="with --fix-metadata: the linked checkout to run the read-only query from "
                         "(default: this repo; a worktree isn't linked, so pass the main checkout)")
    ap.add_argument("--sql-out", metavar="FILE",
                    help="with --fix-metadata: where to write the SQL (default backfill/fix-16-metadata.sql)")
    return ap.parse_args(argv)


def main(argv=None):
    sys.exit(run(parse_args(sys.argv[1:] if argv is None else argv)))


if __name__ == "__main__":
    main()
