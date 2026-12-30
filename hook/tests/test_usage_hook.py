"""Behavioural tests for the usage hook and its installer.

Run:  python3 -m unittest discover -s hook/tests -v

Everything runs against a temporary HOME and a local fake ingest server on
127.0.0.1; nothing leaves the machine. The sample transcripts in fixtures/
are recorded shapes with fake secrets.
"""

import http.server
import importlib.util
import json
import os
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unittest


def readf(p, mode="r"):
    with open(p, mode) as f:
        return f.read()

HERE = os.path.dirname(os.path.abspath(__file__))
HOOK_DIR = os.path.dirname(HERE)
REPO = os.path.dirname(HOOK_DIR)
FIX = os.path.join(HERE, "fixtures")
PATTERNS = os.path.join(REPO, "shared", "secret-patterns.json")   # ticket #2's shared file, read in place
FAKE_SECRETS = (
    "sk-ant-api03-FAKEFAKEFAKEFAKEFAKE0000",
    "AKIAFAKEFAKEFAKE1234",
    "ghp_FAKEfakeFAKEfakeFAKEfakeFAKEfakeFAKE1234",
    "fakepassword",
    "FAKEfakeFAKEfake0123456",
    "b3BlbnNzaC1rZXktdjEAAAAFAKE",
)


def sums(turn):
    keys = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens")
    return tuple(sum(r[k] for r in turn["requests"]) for k in keys)
SID = "11111111-2222-3333-4444-555555555555"


def load_hook():
    spec = importlib.util.spec_from_file_location("usage_hook", os.path.join(HOOK_DIR, "usage_hook.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeIngest(object):
    """Records envelopes; replies like the contract (duplicate on a repeat key)."""

    def __init__(self):
        self.received = []
        self.attempts = 0
        self.fail_with = None
        self.fail_when = None
        self.delay = 0
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                outer.attempts += 1
                time.sleep(outer.delay)
                if outer.fail_when and outer.fail_when(json.loads(body)):
                    self.send_response(500)
                    self.end_headers()
                    return
                if outer.fail_with:
                    self.send_response(outer.fail_with)
                    self.end_headers()
                    return
                env = json.loads(body)
                dup = any(e["idempotency_key"] == env["idempotency_key"] for e, _ in outer.received)
                outer.received.append((env, self.headers.get("x-ingest-key")))
                out = json.dumps({"ok": True, "duplicate": dup}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d/functions/v1/ingest" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def kinds(self):
        return [e["kind"] for e, _ in self.received]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def closed_port_url():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return "http://127.0.0.1:%d/functions/v1/ingest" % port


class HookTestCase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="usage-hook-test-")
        self._old_home = os.environ.get("HOME")
        os.environ["HOME"] = self.home
        os.environ["USAGE_HOOK_PATTERNS"] = PATTERNS
        os.environ["USAGE_HOOK_COMPACT_WAIT"] = "0"
        self.hook = load_hook()
        self.hook.COMPACT_POLL_SECONDS = 0.05
        self.transcript = os.path.join(self.home, "transcript.jsonl")
        open(self.transcript, "w").close()
        self.server = None

    def tearDown(self):
        if self.server:
            self.server.close()
        os.environ["HOME"] = self._old_home
        for k in ("USAGE_HOOK_PATTERNS", "USAGE_HOOK_COMPACT_WAIT"):
            os.environ.pop(k, None)
        shutil.rmtree(self.home, ignore_errors=True)

    # helpers
    def configure(self, endpoint, key="test-key-not-real"):
        d = os.path.join(self.home, ".claude", "usage-hook")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "config.json"), "w") as f:
            json.dump({"endpoint": endpoint, "key_mode": "file"}, f)
        if key:
            with open(os.path.join(d, "ingest-key"), "w") as f:
                f.write(key)

    def serve(self):
        self.server = FakeIngest()
        self.configure(self.server.url)
        return self.server

    def append(self, fixture):
        with open(os.path.join(FIX, fixture), "rb") as src, open(self.transcript, "ab") as dst:
            dst.write(src.read())

    def fire(self, event, **extra):
        payload = {"session_id": SID, "transcript_path": self.transcript, "hook_event_name": event,
                   "cwd": "/tmp/fake/repo"}
        payload.update(extra)
        self.hook.run(json.dumps(payload).encode())

    def outbox(self):
        d = os.path.join(self.home, ".claude", "usage-hook", "outbox")
        out = []
        for n in sorted(os.listdir(d)):
            if n.endswith(".json"):
                with open(os.path.join(d, n)) as f:
                    out.append(json.load(f))
        return out

    def state(self):
        with open(os.path.join(self.home, ".claude", "usage-hook", "state", SID + ".json")) as f:
            return json.load(f)

    def logtext(self):
        p = os.path.join(self.home, ".claude", "usage-hook", "hook.log")
        return readf(p) if os.path.exists(p) else ""


class TranscriptParsing(HookTestCase):
    def test_turns_chat_size_prompts_model_version_and_deltas(self):
        srv = self.serve()
        self.append("chat_basic.jsonl")
        self.fire("Stop", stop_hook_active=False)
        turns = [e for e, _ in srv.received if e["kind"] == "turn"]
        self.assertEqual([t["data"]["turn_key"] for t in turns], ["u1", "u2"])
        t1, t2 = turns[0]["data"], turns[1]["data"]
        # msg_A is streamed as two lines (thinking, tool_use) with the same id: one request, final usage
        self.assertEqual(len(t1["requests"]), 2)
        self.assertEqual(t1["requests"][0], {"model": "claude-opus-5-5", "input_tokens": 10, "output_tokens": 120,
                                             "cache_read_tokens": 5000, "cache_write_5m_tokens": 0,
                                             "cache_write_1h_tokens": 1000})
        self.assertEqual(sums(t1), (15, 150, 11000, 200, 1000))
        self.assertEqual(t1["tool_calls"], 1)
        self.assertEqual(t1["context_tokens"], 5 + 6000 + 200)
        self.assertEqual(sums(t2), (3, 40, 6200, 100, 0))
        self.assertEqual(t2["context_tokens"], 6303)          # chat size = input + cache_read + cache_creation
        self.assertEqual(t2["model"], "claude-opus-5-5")
        self.assertEqual(turns[1]["client"]["cc_version"], "2.1.301")   # the receiver takes cc_version from client
        self.assertEqual(turns[0]["client"]["cc_version"], "2.1.300")
        self.assertEqual(t2["git_branch"], "feat/login")
        self.assertEqual(t2["cwd"], "/tmp/fake/repo")
        self.assertEqual(t2["title"], "Login bug fix")
        self.assertEqual((t1["turn_index"], t2["turn_index"]), (0, 1))     # 0-based
        # tool results, slash command lines, meta lines and task notifications are not prompts
        st = self.state()
        self.assertEqual(st["turn_index"], 2)
        self.assertEqual(st["prompts_since_compact"], 2)
        self.assertEqual(turns[0]["idempotency_key"], "turn:%s:u1" % SID)
        self.assertEqual(turns[0]["v"], 1)

    def test_desktop_app_prompts_with_a_leading_reminder_are_user_turns(self):
        srv = self.serve()
        rem = "<system-reminder>\nThe user is in the desktop app.\n</system-reminder>"
        def desktop(uuid, content):
            return jl(type="user", uuid=uuid, entrypoint="claude-desktop", origin={"kind": "human"},
                      message={"role": "user", "content": content})
        with open(self.transcript, "a") as f:
            f.write(desktop("d1", [{"type": "text", "text": rem}, {"type": "text", "text": "what is 2+2"}]))
            f.write(reply("a1", "msg_1", 5))
            f.write(desktop("d2", rem + "\nand 3+3?"))                                   # same, as one string
            f.write(reply("a2", "msg_2", 6))
            f.write(desktop("r1", [{"type": "text", "text": rem}]))                     # reminder only: not a prompt
            f.write(desktop("t1", [{"type": "text", "text": rem},
                                   {"type": "text", "text": "<task-notification>x</task-notification>"}]))
            f.write(reply("a3", "msg_3", 7))
        self.fire("Stop")
        turns = [e["data"] for e, _ in srv.received if e["kind"] == "turn"]
        self.assertEqual([(t["turn_key"], t["turn_index"], t.get("continuation_of")) for t in turns],
                         [("d1", 0, None), ("d2", 1, None)])
        self.assertEqual(turns[0]["user_prompt_chars"], len("what is 2+2"))   # the reminder isn't counted
        self.assertEqual(sums(turns[1])[1], 6 + 7)                             # notification work stays in d2

    def test_reads_only_new_bytes_and_never_double_counts(self):
        srv = self.serve()
        self.append("chat_compact_before.jsonl")
        self.fire("Stop")
        first = len(srv.received)
        self.fire("Stop")                       # nothing new
        self.assertEqual(len(srv.received), first)
        self.append("chat_compact_after.jsonl")
        self.fire("Stop")
        turn_keys = [e["data"]["turn_key"] for e, _ in srv.received if e["kind"] == "turn"]
        self.assertEqual(turn_keys, ["u1", "u2", "u3"])
        chunks = [e["data"] for e, _ in srv.received if e["kind"] == "transcript_chunk"]
        self.assertEqual(chunks[0]["start_offset"], 0)
        self.assertEqual(chunks[1]["start_offset"], chunks[0]["end_offset"])
        self.assertEqual(chunks[1]["end_offset"], os.path.getsize(self.transcript))
        self.assertEqual(self.state()["offset"], os.path.getsize(self.transcript))

    def test_partial_last_line_waits_for_next_run(self):
        srv = self.serve()
        self.append("chat_compact_before.jsonl")
        with open(self.transcript, "ab") as f:
            f.write(b'{"type":"user","uuid":"half"')
        self.fire("Stop")
        self.assertEqual(self.state()["offset"], os.path.getsize(self.transcript) - len(b'{"type":"user","uuid":"half"'))
        self.assertEqual(len([1 for e, _ in srv.received if e["kind"] == "turn"]), 2)

    def test_shrunk_transcript_resets_offset_and_flags_it(self):
        srv = self.serve()
        self.append("chat_basic.jsonl")
        self.fire("Stop")
        with open(self.transcript, "wb") as f:
            with open(os.path.join(FIX, "chat_compact_before.jsonl"), "rb") as src:
                f.write(src.read()[:400].rsplit(b"\n", 1)[0] + b"\n")
        self.fire("Stop")
        self.assertEqual(self.state()["resets"], 1)
        chunk = [e["data"] for e, _ in srv.received if e["kind"] == "transcript_chunk"][-1]
        self.assertEqual(chunk["start_offset"], 0)
        last_turn = [e["data"] for e, _ in srv.received if e["kind"] == "turn"][-1]
        self.assertTrue(last_turn["offset_reset"])
        self.assertIn("state rebuilt from 0", self.logtext())


class Compaction(HookTestCase):
    def test_precompact_then_boundary_sends_one_compact_with_boundary_pre_tokens(self):
        srv = self.serve()
        self.append("chat_compact_before.jsonl")
        self.fire("Stop")
        os.environ["USAGE_HOOK_COMPACT_WAIT"] = "5"
        # Claude Code writes the boundary while the PreCompact child waits for it.
        timer = threading.Timer(0.3, self.append, ("chat_compact_after.jsonl",))
        timer.start()
        self.fire("PreCompact", trigger="auto", custom_instructions="")
        timer.join()
        compacts = [e for e, _ in srv.received if e["kind"] == "compact"]
        self.assertEqual(len(compacts), 1)
        c = compacts[0]["data"]
        self.assertEqual(c["trigger"], "auto")
        self.assertEqual(c["pre_tokens_estimate"], 6 + 63000 + 1000)   # chat size from the last usage
        self.assertEqual(c["pre_tokens"], 64706)                       # Claude Code's own preTokens
        self.assertEqual(c["pre_tokens_source"], "compact_boundary")
        self.assertLess(abs(c["pre_tokens_estimate"] - c["pre_tokens"]) / c["pre_tokens"], 0.02)
        self.assertEqual(c["user_prompts_since_last"], 2)
        self.assertEqual(c["model"], "claude-opus-5-5")
        self.assertEqual(compacts[0]["client"]["cc_version"], "2.1.300")
        self.assertEqual(c["dedupe_key"], "cb1")                          # the boundary line's uuid
        self.assertEqual(compacts[0]["idempotency_key"], "compact:%s:cb1" % SID)
        # The following Stop sees the boundary line but does not send it again.
        self.fire("Stop")
        self.assertEqual(len([1 for e, _ in srv.received if e["kind"] == "compact"]), 1)
        self.assertEqual(self.state()["prompts_since_compact"], 1)      # u3 after the compact
        self.assertIsNone(self.state()["pending_compact"])

    def test_manual_compact_without_boundary_in_time_uses_the_estimate(self):
        srv = self.serve()
        self.append("chat_compact_before.jsonl")
        self.fire("PreCompact", trigger="manual")
        c = [e["data"] for e, _ in srv.received if e["kind"] == "compact"][0]
        self.assertEqual((c["trigger"], c["pre_tokens"], c["pre_tokens_source"]), ("manual", 64006, "last_usage"))
        self.assertEqual(c["user_prompts_since_last"], 2)
        # PreCompact is read-only for the offset: the turns still go out on the next Stop.
        self.assertEqual(self.state()["offset"], 0)
        self.append("chat_compact_after.jsonl")
        self.fire("Stop")
        self.assertEqual(len([1 for e, _ in srv.received if e["kind"] == "compact"]), 1)
        self.assertEqual([e["data"]["turn_key"] for e, _ in srv.received if e["kind"] == "turn"], ["u1", "u2", "u3"])

    def test_boundary_without_precompact_still_records_the_compaction(self):
        srv = self.serve()
        self.append("chat_compact_before.jsonl")
        self.append("chat_compact_after.jsonl")
        self.fire("Stop")
        c = [e["data"] for e, _ in srv.received if e["kind"] == "compact"]
        self.assertEqual(len(c), 1)
        self.assertEqual((c[0]["trigger"], c[0]["pre_tokens"], c[0]["user_prompts_since_last"]), ("auto", 64706, 2))
        self.assertEqual(c[0]["dedupe_key"], "cb1")


class SecretsAndSessionEnd(HookTestCase):
    def test_secrets_are_stripped_before_anything_is_queued_or_sent(self):
        self.configure(closed_port_url())   # network down: everything stays in the outbox
        self.append("chat_basic.jsonl")
        self.fire("Stop")
        d = os.path.join(self.home, ".claude", "usage-hook")
        blob = ""
        for root, _, files in os.walk(d):
            for n in files:
                with open(os.path.join(root, n), errors="replace") as f:
                    blob += f.read()
        for s in FAKE_SECRETS:
            self.assertNotIn(s, blob)
        chunk = [e["data"] for e in self.outbox() if e["kind"] == "transcript_chunk"][0]
        self.assertIn("[REDACTED:", chunk["text"])
        self.assertGreaterEqual(chunk["redaction_count"], 6)
        self.assertIn("postgresql://postgres:[REDACTED:connection_string]@db.example.test", chunk["text"])
        self.assertIn("Bearer [REDACTED:bearer]", chunk["text"])
        import hashlib
        self.assertEqual(chunk["sha256"], hashlib.sha256(chunk["text"].encode()).hexdigest())

    def test_no_patterns_means_no_transcript_text_is_sent(self):
        os.environ["USAGE_HOOK_PATTERNS"] = os.path.join(self.home, "missing.json")
        srv = self.serve()
        self.append("chat_basic.jsonl")
        self.fire("Stop")
        self.assertNotIn("transcript_chunk", srv.kinds())
        self.assertIn("turn", srv.kinds())
        self.assertTrue(all(e["data"].get("title") is None for e, _ in srv.received))

    def test_session_end_carries_reason_and_totals(self):
        srv = self.serve()
        self.append("chat_basic.jsonl")
        self.fire("Stop")
        self.fire("SessionEnd", reason="prompt_input_exit")
        se = [e["data"] for e, _ in srv.received if e["kind"] == "session_end"][0]
        self.assertEqual(se["end_reason"], "prompt_input_exit")
        self.assertEqual((se["totals"]["input_tokens"], se["totals"]["output_tokens"], se["totals"]["user_turns"]),
                         (18, 190, 2))
        self.assertEqual(se["context_tokens"], 6303)

    def test_large_transcript_is_split_into_chunks_under_the_limit(self):
        self.hook.MAX_CHUNK_TEXT = 4000
        srv = self.serve()
        for _ in range(10):
            self.append("chat_basic.jsonl")
        self.fire("Stop")
        chunks = [e["data"] for e, _ in srv.received if e["kind"] == "transcript_chunk"]
        self.assertGreater(len(chunks), 3)
        for a, b in zip(chunks, chunks[1:]):
            self.assertEqual(a["end_offset"], b["start_offset"])
        self.assertEqual(chunks[-1]["end_offset"], os.path.getsize(self.transcript))
        self.assertTrue(all(len(json.dumps(c["text"])) <= 4000 for c in chunks))


class SharedPatterns(HookTestCase):
    def test_every_shared_test_vector_behaves_in_the_hook(self):
        pats = self.hook.load_patterns()
        self.assertTrue(pats)
        with open(PATTERNS) as f:
            spec = json.load(f)["patterns"]
        self.assertEqual(len(pats), len(spec))
        for item in spec:
            for m in item["tests"]["match"]:
                out, n = self.hook.redact(m, pats)
                self.assertIn("[REDACTED:%s]" % item["type"], out, m)
                self.assertGreater(n, 0)
            for m in item["tests"]["no_match"]:
                out, n = self.hook.redact(m, pats)
                self.assertEqual((out, n), (m, 0))      # unchanged, incl. already-redacted text

    def test_every_stress_fragment_at_1_mib_redacts_under_2_seconds(self):
        pats = self.hook.load_patterns()
        with open(PATTERNS) as f:
            frags = json.load(f)["stress_fragments"]
        self.assertTrue(frags)
        slow = []
        for frag in frags:
            text = (frag * (1048576 // max(len(frag), 1) + 1))[:1048576]
            t0 = time.perf_counter()
            self.hook.redact(text, pats)
            took = time.perf_counter() - t0
            if took >= 2.0:
                slow.append((frag[:30], round(took, 2)))
        self.assertEqual(slow, [])

    def test_a_pattern_python_cannot_compile_disables_text_sending(self):
        bad = os.path.join(self.home, "bad.json")
        with open(bad, "w") as f:
            json.dump({"patterns": [{"type": "x", "regex": "(", "flags": ""}]}, f)
        os.environ["USAGE_HOOK_PATTERNS"] = bad
        self.assertIsNone(self.hook.load_patterns())


class ChunkBodySize(HookTestCase):
    def test_escape_heavy_text_stays_under_the_body_limit(self):
        # Quotes and backslashes double when JSON-encoded; the encoded envelope must still fit.
        self.hook.MAX_CHUNK_TEXT = 60000
        self.hook.MAX_BODY = 40000
        srv = self.serve()
        line = json.dumps({"type": "user", "uuid": "q", "message": {"role": "user", "content": '"\\' * 3000}}) + "\n"
        with open(self.transcript, "w") as f:
            f.write(line * 12)
        self.fire("Stop")
        chunks = [e for e, _ in srv.received if e["kind"] == "transcript_chunk"]
        self.assertGreater(len(chunks), 1)
        for env in chunks:
            self.assertLessEqual(len(self.hook.encoded(env)), 40000)
        self.assertEqual(chunks[0]["data"]["start_offset"], 0)
        for a, b in zip(chunks, chunks[1:]):
            self.assertEqual(a["data"]["end_offset"], b["data"]["start_offset"])
        self.assertEqual(chunks[-1]["data"]["end_offset"], os.path.getsize(self.transcript))


def jl(**k):
    base = {"cwd": "/tmp/fake/repo", "gitBranch": "main", "sessionId": SID, "isSidechain": False,
            "version": "2.1.300", "timestamp": "2026-12-06T12:00:00.000Z"}
    base.update(k)
    return json.dumps(base, separators=(",", ":")) + "\n"


def prompt(uuid, text):
    return jl(type="user", uuid=uuid, message={"role": "user", "content": text})


def reply(uuid, mid, out_tokens, cache_read=1000):
    return jl(type="assistant", uuid=uuid, message={
        "id": mid, "role": "assistant", "model": "claude-opus-5-5",
        "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 1, "output_tokens": out_tokens, "cache_read_input_tokens": cache_read,
                  "cache_creation_input_tokens": 0}})


class FixRound1(HookTestCase):
    def write(self, *lines):
        with open(self.transcript, "a") as f:
            f.write("".join(lines))

    # 1. secrets are stripped before a chunk is split
    def test_secret_cut_by_a_chunk_boundary_does_not_leak(self):
        self.hook.MAX_CHUNK_TEXT = 2000
        srv = self.serve()
        head = jl(type="user", uuid="big1", message={"role": "user", "content": "PAD"})
        pad = 1000 - len(head) + 20
        # The space keeps the URL where it was and lets the connection_string
        # lookbehind see a word boundary (padding glued to the scheme isn't a URL).
        conn = "x" * (pad - 1) + " postgresql://postgres:pa,ssWORDfake@db.example.test/x " + "y" * 3000
        pem = ("-----BEGIN RSA PRIVATE KEY-----\n" + "QUJD" * 700 + "TAILFAKEKEYBODY" +
               "\n-----END RSA PRIVATE KEY-----" + " z" * 10)
        self.write(jl(type="user", uuid="big1", message={"role": "user", "content": conn}),
                   jl(type="user", uuid="big2", message={"role": "user", "content": pem}))
        self.fire("Stop")
        chunks = [e["data"] for e, _ in srv.received if e["kind"] == "transcript_chunk"]
        self.assertGreater(len(chunks), 2)
        texts = "".join(c["text"] for c in chunks)
        for leak in ("ssWORDfake", "TAILFAKEKEYBODY", "QUJDQUJD"):
            for c in chunks:
                self.assertNotIn(leak, c["text"])
        self.assertIn("[REDACTED:connection_string]", texts)
        self.assertIn("[REDACTED:private_key]", texts)
        import re
        for c in chunks:                                   # never cut inside a marker
            self.assertTrue(all(re.findall(r"\[REDACTED:[a-z0-9_]*(\]?)", c["text"])))
            self.assertIsNone(re.match(r"^[a-z0-9_]*\]", c["text"]))
        for a, b in zip(chunks, chunks[1:]):
            self.assertEqual(a["end_offset"], b["start_offset"])
        self.assertEqual(chunks[-1]["end_offset"], os.path.getsize(self.transcript))

    def test_nul_characters_are_stripped_before_redaction(self):
        srv = self.serve()
        with open(self.transcript, "ab") as f:
            f.write(b'{"type":"user","uuid":"nul","note":"sk-ant-\x00api03-FAKEFAKEFAKEFAKEFAKE0000 \x00x"}\n')
        self.fire("Stop")
        chunk = [e["data"] for e, _ in srv.received if e["kind"] == "transcript_chunk"][0]
        self.assertNotIn("\x00", chunk["text"])
        self.assertNotIn("FAKEFAKEFAKE", chunk["text"])          # the NUL can't hide a secret from the patterns
        self.assertIn("[REDACTED:anthropic_key]", chunk["text"])

    def test_cut_never_lands_inside_a_marker_that_straddles_it(self):
        k = 500
        text = "a" * k + "[REDACTED:bearer]" + "b" * k
        for shift in range(0, 12):                     # cut positions inside "[REDACTED:" itself
            pieces = self.hook.split_text(text, 2 * (k + shift))
            self.assertEqual("".join(pieces), text)
            self.assertTrue(any("[REDACTED:bearer]" in p for p in pieces), (shift, [p[-12:] for p in pieces]))

    def test_multibyte_line_splits_cleanly_and_stays_inside_the_file(self):
        self.hook.MAX_CHUNK_TEXT = 2000
        srv = self.serve()
        line = jl(type="user", uuid="mb", message={"role": "user", "content": "é漢🙂" * 900})
        self.write(line)
        with open(self.transcript, "ab") as f:
            f.write(b'{"bad":"\xff\xfe\xfd' + b"\xc3" * 900 + b'"}\n')       # comma-free invalid UTF-8
        self.fire("Stop")
        chunks = [e["data"] for e, _ in srv.received if e["kind"] == "transcript_chunk"]
        size = os.path.getsize(self.transcript)
        self.assertGreater(len(chunks), 2)
        self.assertEqual(chunks[0]["start_offset"], 0)
        for a, b in zip(chunks, chunks[1:]):
            self.assertEqual(a["end_offset"], b["start_offset"])
            self.assertLess(a["start_offset"], a["end_offset"])
        self.assertEqual(chunks[-1]["end_offset"], size)
        joined = "".join(c["text"] for c in chunks)
        self.assertTrue(joined.startswith(line))           # pieces concatenate back to the line
        for c in chunks:
            c["text"].encode("utf-8")                       # every piece is valid text

    # 2. a big first run is paged and nothing is pruned unsent
    def big_history(self, copies=40):
        for _ in range(copies):
            self.append("chat_basic.jsonl")

    def test_big_first_run_sends_all_history_without_gaps(self):
        self.hook.PAGE_BYTES = 6000
        self.hook.OUTBOX_MAX_BYTES = 30000
        srv = self.serve()
        self.big_history()
        self.assertGreater(os.path.getsize(self.transcript), 3 * 30000)
        self.fire("Stop")
        chunks = sorted((e["data"] for e, _ in srv.received if e["kind"] == "transcript_chunk"),
                        key=lambda c: c["start_offset"])
        self.assertEqual(chunks[0]["start_offset"], 0)
        for a, b in zip(chunks, chunks[1:]):
            self.assertEqual(a["end_offset"], b["start_offset"])
        self.assertEqual(chunks[-1]["end_offset"], os.path.getsize(self.transcript))
        self.assertNotIn("dropped", self.logtext())

    def test_offline_big_chat_that_ended_is_finished_by_a_later_run(self):
        self.hook.PAGE_BYTES = 6000
        self.hook.OUTBOX_MAX_BYTES = 30000
        srv = FakeIngest()
        self.server = srv
        self.configure(closed_port_url())
        self.big_history()
        self.fire("SessionEnd", reason="logout")
        self.assertLess(self.state()["offset"], os.path.getsize(self.transcript))   # one page queued, rest waits
        self.assertNotIn("dropped", self.logtext())
        self.configure(srv.url)
        other = os.path.join(self.home, "other.jsonl")
        with open(other, "w") as f:
            f.write(prompt("o1", "hello") + reply("o2", "msg_o", 5))
        self.hook.run(json.dumps({"session_id": "22222222-3333-4444-5555-666666666666",
                                  "transcript_path": other, "hook_event_name": "Stop"}).encode())
        mine = [e for e, _ in srv.received if e["data"]["cli_session_id"] == SID]
        chunks = sorted((e["data"] for e in mine if e["kind"] == "transcript_chunk"), key=lambda c: c["start_offset"])
        for a, b in zip(chunks, chunks[1:]):
            self.assertEqual(a["end_offset"], b["start_offset"])
        self.assertEqual(chunks[-1]["end_offset"], os.path.getsize(self.transcript))
        ends = [e["data"] for e in mine if e["kind"] == "session_end"]
        self.assertEqual(len(ends), 1)
        self.assertEqual((ends[0]["end_reason"], ends[0]["totals"]["user_turns"]), ("logout", 80))

    # 3. work with no prompt is not a turn of its own
    def test_background_work_after_stop_is_sent_at_the_next_stop_as_a_continuation(self):
        srv = self.serve()
        self.write(prompt("p1", "first"), reply("a1", "msg_1", 10))
        self.fire("Stop")
        self.write(jl(type="user", uuid="n1", message={"role": "user", "content": "<task-notification>done</task-notification>"}),
                   reply("a2", "msg_2", 20))
        self.fire("Stop")
        turns = [e["data"] for e, _ in srv.received if e["kind"] == "turn"]
        self.assertEqual([t["turn_key"].split("@")[0] for t in turns], ["p1", "p1"])
        self.assertEqual(turns[1]["continuation_of"], "p1")
        self.assertEqual(turns[1]["turn_index"], 0)
        self.assertEqual([r["output_tokens"] for r in turns[1]["requests"]], [20])
        self.write(prompt("p2", "second"), reply("a3", "msg_3", 30))
        self.fire("Stop")
        turns = [e["data"] for e, _ in srv.received if e["kind"] == "turn"]
        self.assertEqual([(t["turn_key"], t["turn_index"]) for t in turns if not t.get("continuation_of")],
                         [("p1", 0), ("p2", 1)])
        self.assertEqual([r["output_tokens"] for r in turns[-1]["requests"]], [30])
        self.fire("SessionEnd", reason="other")
        se = [e["data"] for e, _ in srv.received if e["kind"] == "session_end"][0]
        self.assertEqual(se["totals"]["user_turns"], 2)
        self.assertEqual(se["totals"]["output_tokens"], 60)

    def test_late_flushed_tail_is_sent_without_a_session_end(self):
        # p1 -> m1 (5 output), Stop -> m1's tail flushed later (500 output), Stop -> container dies.
        srv = self.serve()
        self.write(prompt("p1", "first"), reply("a1", "msg_m1", 5))
        self.fire("Stop")
        self.write(reply("a1b", "msg_m1", 500))
        self.fire("Stop")
        turns = [e["data"] for e, _ in srv.received if e["kind"] == "turn"]
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[1]["continuation_of"], "p1")
        self.assertEqual([r["output_tokens"] for r in turns[1]["requests"]], [495])   # only the new part of m1
        self.assertEqual(sum(r["output_tokens"] for t in turns for r in t["requests"]), 500)
        self.assertIsNone(self.state()["carry"])

    def test_carry_before_a_prompt_in_the_same_run_folds_into_that_prompt(self):
        srv = self.serve()
        self.write(reply("a0", "msg_0", 3), prompt("p1", "first"), reply("a1", "msg_1", 10))
        self.fire("Stop")
        turns = [e["data"] for e, _ in srv.received if e["kind"] == "turn"]
        self.assertEqual([t["turn_key"] for t in turns], ["p1"])
        self.assertEqual(turns[0]["carried_requests"], 1)

    # round 2: paging waits for the outbox; a stuck envelope moves to the back
    def test_no_new_page_while_behind_and_the_outbox_is_stuck(self):
        self.hook.PAGE_BYTES = 6000
        self.hook.OUTBOX_MAX_BYTES = 30000
        self.hook.FAIL_MOVE_COUNT = 10 ** 6            # isolate: the stuck envelope never moves
        srv = self.serve()
        srv.fail_when = lambda env: env["kind"] == "transcript_chunk" and env["data"]["start_offset"] == 0
        self.big_history()
        for _ in range(8):
            self.fire("Stop")
        self.assertNotIn("dropped", self.logtext())
        self.assertTrue(self.state()["behind"])
        queued = [e["data"]["start_offset"] for e in self.outbox() if e["kind"] == "transcript_chunk"]
        self.assertEqual(queued, [0])                  # only the stuck chunk; no further pages read
        srv.fail_when = None
        self.fire("Stop")
        chunks = sorted((e["data"] for e, _ in srv.received if e["kind"] == "transcript_chunk"),
                        key=lambda c: c["start_offset"])
        for a, b in zip(chunks, chunks[1:]):
            self.assertEqual(a["end_offset"], b["start_offset"])
        self.assertEqual(chunks[-1]["end_offset"], os.path.getsize(self.transcript))

    def test_an_always_500_envelope_does_not_delay_turns_behind_it(self):
        self.hook.FAIL_MOVE_COUNT = 2
        self.hook.FAIL_MOVE_AGE = 0
        srv = self.serve()
        bad = lambda env: env["kind"] == "transcript_chunk" and env["data"]["start_offset"] == 0
        srv.fail_when = bad
        for i in range(1, 5):
            self.write(prompt("p%d" % i, "q"), reply("a%d" % i, "msg_%d" % i, 10))
            self.fire("Stop")
            keys = [e["data"]["turn_key"] for e, _ in srv.received if e["kind"] == "turn"]
            self.assertEqual(keys, ["p%d" % k for k in range(1, i + 1)])   # delivered at the same Stop
        left = [e for e in self.outbox() if e["kind"] == "transcript_chunk"]
        self.assertEqual([e["data"]["start_offset"] for e in left], [0])   # still queued, still retried
        with open(os.path.join(self.home, ".claude", "usage-hook", "outbox", "failures.state")) as f:
            self.assertEqual(list(json.load(f).values())[0]["count"], 4)   # not reset by the moves
        srv.fail_when = None
        self.fire("Stop")
        self.assertEqual(self.outbox(), [])

    def queue_offline(self, n):
        """Queue n turns (plus their chunks) while the endpoint is down."""
        self.configure(closed_port_url())
        for i in range(1, n + 1):
            self.write(prompt("p%d" % i, "q"), reply("a%d" % i, "msg_%d" % i, 10))
            self.fire("Stop")
        return len(self.outbox())

    def test_429_stops_the_drain_at_once(self):
        queued = self.queue_offline(3)
        self.assertGreaterEqual(queued, 6)
        srv = self.serve()
        srv.fail_with = 429
        self.hook.drain(self.hook.load_config())
        self.assertEqual(srv.attempts, 1)                  # the rate limit is per key: stop, don't hammer
        self.assertEqual(len(self.outbox()), queued)
        self.assertIn("send stopped (HTTP 429)", self.logtext())
        srv.fail_with = None
        self.hook.drain(self.hook.load_config())
        self.assertEqual(self.outbox(), [])

    def test_three_5xx_in_a_row_stop_the_drain(self):
        queued = self.queue_offline(3)
        self.assertGreaterEqual(queued, 6)
        srv = self.serve()
        srv.fail_with = 503
        self.hook.drain(self.hook.load_config())
        self.assertEqual(srv.attempts, 3)
        self.assertEqual(len(self.outbox()), queued)
        self.assertIn("send stopped (3 consecutive 5xx)", self.logtext())

    def test_a_success_between_5xx_resets_the_count(self):
        queued = self.queue_offline(3)
        srv = self.serve()
        seen = []
        def every_other(env):                              # 500, ok, 500, ok, ...
            seen.append(1)
            return len(seen) % 2 == 1
        srv.fail_when = every_other
        self.hook.drain(self.hook.load_config())
        self.assertEqual(srv.attempts, queued)             # never 3 in a row, so every envelope was tried
        self.assertNotIn("consecutive 5xx", self.logtext())

    def test_network_error_still_stops_the_drain(self):
        self.configure(closed_port_url())
        self.write(prompt("p1", "q"), reply("a1", "msg_1", 10))
        self.fire("Stop")
        self.assertEqual(self.logtext().count("send stopped (network error)"), 1)

    def test_continuation_turns_carry_the_last_usage_timestamp(self):
        srv = self.serve()
        def at(line, ts):
            o = json.loads(line)
            o["timestamp"] = ts
            return json.dumps(o) + "\n"
        self.write(at(reply("a0", "msg_0", 4), "2026-12-06T09:00:01.000Z"),          # before the first prompt
                   at(reply("a0b", "msg_0b", 4), "2026-12-06T09:00:05.000Z"))
        self.fire("Stop")
        self.write(at(prompt("p1", "q"), "2026-12-06T09:01:00.000Z"), at(reply("a1", "msg_1", 5), "2026-12-06T09:01:02.000Z"))
        self.fire("Stop")
        self.write(at(jl(type="user", uuid="n1", message={"role": "user", "content": "<task-notification>x</task-notification>"}),
                      "2026-12-06T09:05:00.000Z"),
                   at(reply("a2", "msg_2", 6), "2026-12-06T09:05:03.000Z"),
                   at(reply("a3", "msg_3", 7), "2026-12-06T09:05:09.000Z"))
        self.fire("Stop")
        conts = [e["data"] for e, _ in srv.received if e["kind"] == "turn" and e["data"].get("continuation_of")]
        self.assertEqual([(c["continuation_of"], c["started_at"], c["ended_at"]) for c in conts], [
            ("start", "2026-12-06T09:00:01.000Z", "2026-12-06T09:00:05.000Z"),
            ("p1", "2026-12-06T09:05:03.000Z", "2026-12-06T09:05:09.000Z"),
        ])

    def test_continuation_without_timestamps_still_has_ended_at(self):
        srv = self.serve()
        line = json.loads(reply("a0", "msg_0", 4))
        del line["timestamp"]
        self.write(json.dumps(line) + "\n")
        self.fire("Stop")
        cont = [e["data"] for e, _ in srv.received if e["kind"] == "turn"][0]
        self.assertEqual(cont["continuation_of"], "start")
        self.assertTrue(cont["ended_at"])

    def test_continuation_ended_at_never_goes_before_the_previous_turn(self):
        srv = self.serve()
        def at(line, ts):
            o = json.loads(line)
            if ts is None:
                o.pop("timestamp", None)
            else:
                o["timestamp"] = ts
            return json.dumps(o) + "\n"
        self.write(at(prompt("p1", "q"), "2026-12-06T09:01:00.000Z"), at(reply("a1", "msg_1", 5), "2026-12-06T09:01:30.000Z"))
        self.fire("Stop")
        self.write(at(reply("a2", "msg_2", 6), None))                       # no timestamp at all
        self.fire("Stop")
        self.write(at(reply("a3", "msg_3", 7), "2026-12-06T08:59:00.000Z"))  # clock went backwards
        self.fire("Stop")
        self.write(at(reply("a4", "msg_4", 8), "2026-12-06T09:02:00.000Z"))  # later: its own time
        self.fire("Stop")
        conts = [e["data"]["ended_at"] for e, _ in srv.received
                 if e["kind"] == "turn" and e["data"].get("continuation_of")]
        self.assertEqual(conts, ["2026-12-06T09:01:30.000Z", "2026-12-06T09:01:30.000Z",
                                 "2026-12-06T09:02:00.000Z"])

    def test_usage_before_the_first_prompt_is_never_a_user_turn(self):
        srv = self.serve()
        self.write(jl(type="user", uuid="c1", message={"role": "user", "content":
                      "<command-name>/review</command-name>\n<command-message>review</command-message>"}),
                   reply("a0", "msg_0", 40))
        self.fire("Stop")
        self.write(prompt("p1", "first real prompt"), reply("a1", "msg_1", 10))
        self.fire("Stop")
        self.write(prompt("p2", "second"), reply("a2", "msg_2", 10))
        self.fire("Stop")
        turns = [e["data"] for e, _ in srv.received if e["kind"] == "turn"]
        self.assertEqual(len(turns), 3)
        self.assertEqual(turns[0]["continuation_of"], "start")
        self.assertTrue(turns[0]["turn_key"].startswith("start@"))
        self.assertEqual([(t["turn_key"], t["turn_index"]) for t in turns[1:]], [("p1", 0), ("p2", 1)])
        self.assertTrue(all(t.get("continuation_of") for t in turns if t["turn_key"] not in ("p1", "p2")))

    # 4. a reset rebuilds the state
    def test_reset_rebuilds_counters_and_totals(self):
        srv = self.serve()
        self.append("chat_basic.jsonl")
        self.fire("Stop")
        with open(self.transcript, "w") as f:
            f.write(prompt("r1", "again") + reply("ra", "msg_A", 5))     # shorter; reuses an old message id
        self.fire("SessionEnd", reason="clear")
        st = self.state()
        self.assertEqual((st["turn_index"], st["prompts_since_compact"], st["resets"]), (1, 1, 1))
        se = [e["data"] for e, _ in srv.received if e["kind"] == "session_end"][0]
        self.assertEqual(se["totals"]["user_turns"], 1)
        self.assertEqual(se["totals"]["output_tokens"], 5)
        last = [e["data"] for e, _ in srv.received if e["kind"] == "turn"][-1]
        self.assertEqual((last["turn_key"], last["turn_index"], last["requests"][0]["output_tokens"]), ("r1", 0, 5))


class Outbox(HookTestCase):
    def test_network_down_for_three_turns_then_all_arrive_once(self):
        srv = FakeIngest()
        self.server = srv
        self.configure(closed_port_url())
        lines = readf(os.path.join(FIX, "chat_compact_before.jsonl"), "rb").splitlines(True)
        extra = readf(os.path.join(FIX, "chat_compact_after.jsonl"), "rb").splitlines(True)
        for part in (lines[:2], lines[2:], extra):           # three turns while offline
            with open(self.transcript, "ab") as f:
                f.writelines(part)
            self.fire("Stop")
        self.assertEqual(srv.received, [])
        self.assertEqual(len([e for e in self.outbox() if e["kind"] == "turn"]), 3)
        self.assertIn("network error", self.logtext())
        self.configure(srv.url)                                # network back
        self.fire("Stop")
        self.fire("Stop")
        keys = [e["idempotency_key"] for e, _ in srv.received]
        self.assertEqual(len(keys), len(set(keys)))            # no duplicates
        self.assertEqual([e["data"]["turn_key"] for e, _ in srv.received if e["kind"] == "turn"], ["u1", "u2", "u3"])
        self.assertEqual(self.outbox(), [])

    def test_missing_key_queues_and_logs_without_sending(self):
        srv = FakeIngest()
        self.server = srv
        self.configure(srv.url, key=None)
        self.append("chat_basic.jsonl")
        self.fire("Stop")
        self.assertEqual(srv.received, [])
        self.assertGreater(len(self.outbox()), 0)
        self.assertIn("no ingest key", self.logtext())

    def test_placeholder_mode_sends_the_placeholder_header(self):
        srv = FakeIngest()
        self.server = srv
        d = os.path.join(self.home, ".claude", "usage-hook")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "config.json"), "w") as f:
            json.dump({"endpoint": srv.url, "key_mode": "placeholder"}, f)
        self.append("chat_basic.jsonl")
        self.fire("Stop")
        self.assertTrue(srv.received)
        self.assertEqual({k for _, k in srv.received}, {"proxy-injected"})

    def test_rejected_envelope_is_parked_not_retried_forever(self):
        srv = self.serve()
        srv.fail_with = 400
        self.append("chat_basic.jsonl")
        self.fire("Stop")
        self.assertEqual(self.outbox(), [])
        self.assertTrue(os.listdir(os.path.join(self.home, ".claude", "usage-hook", "outbox", "rejected")))

    def test_outbox_caps_drop_oldest_first(self):
        self.configure(closed_port_url())
        self.hook.ensure_dirs()
        ob = os.path.join(self.home, ".claude", "usage-hook", "outbox")
        old = os.path.join(ob, "%020d-old.json" % 1)
        with open(old, "w") as f:
            f.write("{}")
        os.utime(old, (time.time() - 15 * 86400,) * 2)
        self.hook.OUTBOX_MAX_BYTES = 3000
        for i in range(5):
            with open(os.path.join(ob, "%020d-n%d.json" % (10 + i, i)), "w") as f:
                f.write("x" * 1000)
        self.hook.prune_outbox()
        left = sorted(os.listdir(ob))
        self.assertNotIn("%020d-old.json" % 1, left)
        self.assertEqual([n for n in left if n.endswith(".json")],
                         ["%020d-n%d.json" % (12, 2), "%020d-n%d.json" % (13, 3), "%020d-n%d.json" % (14, 4)])


class NeverBlocks(HookTestCase):
    """The real script, as Claude Code runs it: own process, forks, exit 0, empty stdout."""

    def run_script(self, stdin_bytes):
        env = dict(os.environ)
        env["HOME"] = self.home
        t0 = time.perf_counter()
        p = subprocess.run([sys.executable, "-I", "-S", os.path.join(HOOK_DIR, "usage_hook.py")],
                           input=stdin_bytes, capture_output=True, env=env, timeout=10)
        return p, time.perf_counter() - t0

    def stop_payload(self, path=None):
        return json.dumps({"session_id": SID, "transcript_path": path or self.transcript,
                           "hook_event_name": "Stop"}).encode()

    def assert_clean(self, p):
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stdout, b"")
        self.assertEqual(p.stderr, b"")

    def test_exit_0_and_silent_in_every_failure_case(self):
        self.append("chat_basic.jsonl")
        with open(self.transcript, "ab") as f:
            f.write(b'{"type":"assistant","message": {broken\n')       # corrupt line
        cases = [
            b"",                                                         # no input
            b"not json",                                                 # garbage
            json.dumps({"hook_event_name": "Stop"}).encode(),            # no session id
            self.stop_payload("/nonexistent/x.jsonl"),                   # missing transcript
            self.stop_payload(),                                         # no config / no key / no network
        ]
        for c in cases:
            p, _ = self.run_script(c)
            self.assert_clean(p)
        self.configure(closed_port_url())                                 # key present, network down
        p, _ = self.run_script(self.stop_payload())
        self.assert_clean(p)
        deadline = time.time() + 5
        while time.time() < deadline and "corrupt" not in self.logtext():
            time.sleep(0.05)
        self.assertIn("skipped 1 corrupt line", self.logtext())

    def test_wall_time_under_200ms_and_work_happens_after_exit(self):
        srv = self.serve()
        srv.delay = 0.5                       # a slow ingest must not slow the turn
        times = []
        for _ in range(5):
            for _ in range(20):
                self.append("chat_basic.jsonl")   # new bytes every run, so every run has real work
            p, dt = self.run_script(self.stop_payload())
            self.assert_clean(p)
            times.append(dt)
        sys.stderr.write("\n  hook wall time (ms): %s\n" % ", ".join("%.0f" % (t * 1000) for t in times))
        self.assertLess(statistics.median(times), 0.2)
        self.assertLess(max(times), 0.2)
        deadline = time.time() + 15
        while time.time() < deadline and "turn" not in srv.kinds():
            time.sleep(0.05)
        self.assertIn("turn", srv.kinds())


class Installer(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="usage-hook-install-")
        self.claude = os.path.join(self.home, ".claude")
        os.makedirs(self.claude)
        self.settings = os.path.join(self.claude, "settings.json")
        self.env = dict(os.environ, HOME=self.home)

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def install(self, *args, stdin=None):
        return subprocess.run([sys.executable, os.path.join(HOOK_DIR, "install.py"), "--patterns", PATTERNS] + list(args),
                              input=stdin, capture_output=True, text=True, env=self.env, timeout=30)

    def read(self):
        with open(self.settings) as f:
            return json.load(f)

    def test_merges_without_touching_other_settings_or_hooks_and_is_idempotent(self):
        original = {
            "model": "opus", "cleanupPeriodDays": 99999,
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "say done"}]}],
                      "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "guard.sh"}]}]},
        }
        with open(self.settings, "w") as f:
            json.dump(original, f)
        p = self.install("--key-stdin", stdin="test-key-not-real\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("test-key-not-real", p.stdout + p.stderr)
        s = self.read()
        self.assertEqual(s["cleanupPeriodDays"], 99999)
        self.assertEqual(s["model"], "opus")
        self.assertEqual(s["hooks"]["PreToolUse"], original["hooks"]["PreToolUse"])
        self.assertEqual(s["hooks"]["Stop"][0], original["hooks"]["Stop"][0])
        for ev in ("Stop", "PreCompact", "SessionEnd"):
            ours = [g for g in s["hooks"][ev] if "usage-hook/usage_hook.py" in g["hooks"][0]["command"]]
            self.assertEqual(len(ours), 1, ev)
            self.assertTrue(ours[0]["hooks"][0]["command"].endswith("; true"))
        self.assertEqual(self.install().returncode, 0)                # re-run: still one entry each
        s2 = self.read()
        self.assertEqual(s2, s)
        key = os.path.join(self.claude, "usage-hook", "ingest-key")
        self.assertEqual(oct(os.stat(key).st_mode & 0o777), "0o600")
        self.assertEqual(readf(key).strip(), "test-key-not-real")
        self.assertEqual(oct(os.stat(os.path.join(self.claude, "usage-hook")).st_mode & 0o777), "0o700")
        self.assertTrue([n for n in os.listdir(self.claude) if n.startswith("settings.json.bak-usage-hook-")])
        self.assertEqual(self.install("--uninstall").returncode, 0)
        self.assertEqual(self.read(), original)

    def test_installed_command_runs_and_exits_clean(self):
        self.assertEqual(self.install().returncode, 0)
        cmd = self.read()["hooks"]["Stop"][0]["hooks"][0]["command"]
        p = subprocess.run(["/bin/sh", "-c", cmd], input=b'{"hook_event_name":"Stop"}',
                           capture_output=True, env=self.env, timeout=10)
        self.assertEqual((p.returncode, p.stdout), (0, b""))

    def test_missing_pinned_python_logs_one_line_and_still_exits_clean(self):
        self.assertEqual(self.install().returncode, 0)
        cmd = self.read()["hooks"]["Stop"][0]["hooks"][0]["command"]
        real = cmd.split()[2]                                   # "[ -x <python> ] && ..."
        cmd = cmd.replace(real, os.path.join(self.home, "gone", "python3"))
        p = subprocess.run(["/bin/sh", "-c", cmd], input=b'{"hook_event_name":"Stop"}',
                           capture_output=True, env=self.env, timeout=10)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""))
        log = readf(os.path.join(self.claude, "usage-hook", "hook.log"))
        self.assertIn("pinned python", log)
        self.assertIn("re-run hook/install.py", log)
        self.assertEqual(log.count("\n"), 1)

    def test_refuses_invalid_settings_and_leaves_it_alone(self):
        with open(self.settings, "w") as f:
            f.write("{ not json")
        p = self.install()
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(readf(self.settings), "{ not json")

    def test_cloud_setup_block_installs_in_placeholder_mode(self):
        block = subprocess.run([sys.executable, os.path.join(HOOK_DIR, "make_cloud_setup.py"), "--patterns", PATTERNS],
                               capture_output=True, text=True, check=True).stdout
        self.assertNotIn("test-key", block)
        p = subprocess.run(["bash", "-c", block], capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        cfg = json.loads(readf(os.path.join(self.claude, "usage-hook", "config.json")))
        self.assertEqual(cfg["key_mode"], "placeholder")
        self.assertFalse(os.path.exists(os.path.join(self.claude, "usage-hook", "ingest-key")))
        self.assertIn("PreCompact", self.read()["hooks"])


if __name__ == "__main__":
    unittest.main()
