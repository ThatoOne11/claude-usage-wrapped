"""Behavioural tests for the backfill.

Run:  python3 -m unittest discover -s hook/tests -v

Everything runs against a temporary HOME, a temporary projects folder and a
local fake ingest server on 127.0.0.1; nothing leaves the machine.
"""

import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest

from test_usage_hook import FakeIngest, HOOK_DIR, PATTERNS, load_hook

A = "aaaaaaaa-0000-4000-8000-000000000001"     # a chat with a compaction
B = "bbbbbbbb-0000-4000-8000-000000000002"     # a fork of A: A's history, then one new turn
C = "cccccccc-0000-4000-8000-000000000003"     # an unrelated chat


def load_backfill():
    spec = importlib.util.spec_from_file_location("backfill", os.path.join(HOOK_DIR, "backfill.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def line(sid, typ, uuid, ts, **kw):
    o = {"cwd": "/tmp/fake/repo", "gitBranch": "main", "sessionId": sid, "type": typ, "uuid": uuid,
         "timestamp": ts, "version": "2.1.300", "isSidechain": False}
    o.update(kw)
    return json.dumps(o) + "\n"


def prompt(sid, uuid, ts, text):
    return line(sid, "user", uuid, ts, message={"role": "user", "content": text})


def reply(sid, uuid, ts, mid, inp=10, out=100, read=1000, write=200):
    return line(sid, "assistant", uuid, ts, requestId="req_" + mid, message={
        "id": mid, "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": read,
                  "cache_creation_input_tokens": write,
                  "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": write}}})


def boundary(sid, uuid, ts, pre):
    return line(sid, "system", uuid, ts, subtype="compact_boundary", content="Conversation compacted",
                compactMetadata={"trigger": "auto", "preTokens": pre, "postTokens": 900})


def chat_a():
    return "".join([
        prompt(A, "a-u1", "2026-11-02T09:00:00.000Z", "Plan the wave"),
        reply(A, "a-r1", "2026-11-02T09:00:05.000Z", "msg_a1"),
        prompt(A, "a-u2", "2026-11-02T09:01:00.000Z", "Next step"),
        reply(A, "a-r2", "2026-11-02T09:01:05.000Z", "msg_a2", read=5000),
        boundary(A, "a-cb1", "2026-11-02T09:02:00.000Z", 6406),
        prompt(A, "a-u3", "2026-11-02T09:03:00.000Z", "Carry on"),
        reply(A, "a-r3", "2026-11-02T09:03:05.000Z", "msg_a3"),
    ])


def chat_b():
    # A fork keeps the parent's lines (and their sessionId), then goes on.
    return chat_a() + "".join([
        prompt(B, "b-u1", "2026-11-03T10:00:00.000Z", "A new question in the fork"),
        reply(B, "b-r1", "2026-11-03T10:00:05.000Z", "msg_b1", inp=7, out=70, read=700, write=70),
    ])


def chat_c():
    return "".join([
        prompt(C, "c-u1", "2026-10-15T08:00:00.000Z", "Hello"),
        reply(C, "c-r1", "2026-10-15T08:00:03.000Z", "msg_c1"),
    ])


def sums(envs):
    keys = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens")
    return tuple(sum(r[k] for e in envs if e["kind"] == "turn" for r in e["data"]["requests"]) for k in keys)


class BackfillTestCase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="backfill-test-")
        self._old_home = os.environ.get("HOME")
        os.environ["HOME"] = self.home
        os.environ["USAGE_HOOK_PATTERNS"] = PATTERNS
        os.environ["USAGE_HOOK_COMPACT_WAIT"] = "0"
        self.projects = os.path.join(self.home, ".claude", "projects")
        os.makedirs(os.path.join(self.projects, "-tmp-fake-repo"))
        self.bf = load_backfill()
        self.bf.RETRY_SLEEP = 0
        self.server = None

    def tearDown(self):
        if self.server:
            self.server.close()
        os.environ["HOME"] = self._old_home
        for k in ("USAGE_HOOK_PATTERNS", "USAGE_HOOK_COMPACT_WAIT", "CLAUDE_TEST_CLOUD_SESSION"):
            os.environ.pop(k, None)
        shutil.rmtree(self.home, ignore_errors=True)

    def write(self, sid, text, mode="w"):
        p = os.path.join(self.projects, "-tmp-fake-repo", sid + ".jsonl")
        with open(p, mode) as f:
            f.write(text)
        return p

    def serve(self):
        self.server = FakeIngest()
        # The installed hook's config gives the default endpoint (as on the laptop).
        d = os.path.join(self.home, ".claude", "usage-hook")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "config.json"), "w") as f:
            json.dump({"endpoint": self.server.url, "key_mode": "file"}, f)
        with open(os.path.join(d, "ingest-key"), "w") as f:
            f.write("laptop-key-not-real")
        return self.server

    def backfill(self, *argv, key="backfill-key-not-real"):
        out = io.StringIO()
        args = self.bf.parse_args(["--projects", self.projects, "--json"] + list(argv))
        rc = self.bf.run(args, stdin=io.StringIO(key + "\n"), out=out)
        return rc, json.loads(out.getvalue()) if out.getvalue().startswith("{") else out.getvalue()

    def backfill_text(self, *argv, key="backfill-key-not-real"):
        out = io.StringIO()
        args = self.bf.parse_args(["--projects", self.projects] + list(argv))
        rc = self.bf.run(args, stdin=io.StringIO(key + "\n"), out=out)
        return rc, out.getvalue()

    def hook_stop(self, sid, p):
        hook = load_hook()
        hook.run(json.dumps({"session_id": sid, "transcript_path": p, "hook_event_name": "Stop"}).encode())

    def sent(self):
        return [e for e, _ in self.server.received]

    def state_file(self, sid):
        return os.path.join(self.home, ".claude", "usage-hook", "state", sid + ".json")


class DryRun(BackfillTestCase):
    def test_dry_run_is_the_default_reports_counts_and_writes_nothing(self):
        srv = self.serve()
        self.write(A, chat_a())
        self.write(C, chat_c())
        before = sorted(os.listdir(os.path.join(self.home, ".claude", "usage-hook")))
        rc, rep = self.backfill()
        self.assertEqual(rc, 0)
        self.assertEqual(rep["mode"], "dry-run")
        lp = rep["laptop"]
        self.assertEqual((lp["files"], lp["tracked"], lp["chats"]), (2, 0, 2))
        self.assertEqual((lp["turns"], lp["continuations"], lp["compactions"]), (4, 0, 1))
        self.assertEqual(lp["earliest"], "2026-10-15")
        self.assertEqual(lp["latest"], "2026-11-02")
        self.assertEqual(lp["by_month"], {"2026-10": 1, "2026-11": 1})
        self.assertEqual(srv.attempts, 0)
        self.assertEqual(sorted(os.listdir(os.path.join(self.home, ".claude", "usage-hook"))), before)

    def test_send_needs_the_key_on_stdin(self):
        srv = self.serve()
        self.write(A, chat_a())
        rc, msg = self.backfill("--send")
        self.assertEqual(rc, 2)
        self.assertIn("--key-stdin", msg)
        rc, msg = self.backfill("--send", "--key-stdin", key="")
        self.assertEqual(rc, 2)
        self.assertEqual(srv.attempts, 0)

    def test_subagent_files_are_not_counted(self):
        self.write(A, chat_a())
        sub = os.path.join(self.projects, "-tmp-fake-repo", A, "subagents")
        os.makedirs(sub)
        with open(os.path.join(sub, "agent-1.jsonl"), "w") as f:
            f.write(chat_c())
        rc, rep = self.backfill()
        self.assertEqual((rep["laptop"]["files"], rep["laptop"]["subagent_files"], rep["laptop"]["turns"]), (1, 1, 3))


class Sending(BackfillTestCase):
    def test_sends_what_the_hook_would_send_on_first_sight_with_the_backfill_key(self):
        srv = self.serve()
        p = self.write(A, chat_a())
        rc, rep = self.backfill("--send", "--key-stdin")
        self.assertEqual(rc, 0)
        mine = self.sent()
        self.assertTrue(all(k == "backfill-key-not-real" for _, k in srv.received))
        # The same file through the hook itself, in another HOME.
        srv.close()
        hook_home = tempfile.mkdtemp(prefix="backfill-hook-")
        try:
            os.environ["HOME"] = hook_home
            hsrv = FakeIngest()
            self.server = hsrv
            d = os.path.join(hook_home, ".claude", "usage-hook")
            os.makedirs(d)
            with open(os.path.join(d, "config.json"), "w") as f:
                json.dump({"endpoint": hsrv.url, "key_mode": "file"}, f)
            with open(os.path.join(d, "ingest-key"), "w") as f:
                f.write("k")
            self.hook_stop(A, p)
            hooks = [e for e, _ in hsrv.received]
        finally:
            os.environ["HOME"] = self.home
            shutil.rmtree(hook_home, ignore_errors=True)
        # Same envelopes as the hook (the order differs on purpose: #16, send_order()).
        self.assertEqual(sorted(e["idempotency_key"] for e in mine), sorted(e["idempotency_key"] for e in hooks))
        by_key = dict((e["idempotency_key"], e) for e in hooks)
        for m in mine:
            h = by_key[m["idempotency_key"]]
            m_data = dict(m["data"])
            self.assertEqual(m_data.pop("source"), "laptop")
            self.assertEqual(m_data, h["data"])
            self.assertEqual(m["client"]["hook_version"], "backfill-1.0.0")
        # Contents: 3 turns, 1 compaction with Claude Code's preTokens, chunks covering the file.
        turns = [e["data"] for e in mine if e["kind"] == "turn"]
        self.assertEqual([t["turn_key"] for t in turns], ["a-u1", "a-u2", "a-u3"])
        c = [e["data"] for e in mine if e["kind"] == "compact"]
        self.assertEqual((len(c), c[0]["pre_tokens"], c[0]["dedupe_key"]), (1, 6406, "a-cb1"))
        chunks = sorted((e["data"] for e in mine if e["kind"] == "transcript_chunk"), key=lambda d: d["start_offset"])
        self.assertEqual((chunks[0]["start_offset"], chunks[-1]["end_offset"]), (0, os.path.getsize(p)))
        # sent_at is the event's own time, not the time of the run.
        self.assertEqual([e["sent_at"] for e in mine if e["kind"] == "turn"],
                         ["2026-11-02T09:00:05.000Z", "2026-11-02T09:01:05.000Z", "2026-11-02T09:03:05.000Z"])
        self.assertEqual(rep["sent"]["processed"], len(mine))

    def test_a_cloud_session_id_in_the_shell_is_never_sent(self):
        os.environ["CLAUDE_TEST_CLOUD_SESSION"] = "session_01AbCdEfGhIj"
        self.serve()
        self.write(A, chat_a())
        self.backfill("--send", "--key-stdin")
        self.assertTrue(self.sent())
        self.assertTrue(all(e["data"].get("cloud_session_id") is None for e in self.sent()))

    def test_401_stops_at_once_and_hands_nothing_to_the_hook(self):
        srv = self.serve()
        srv.fail_with = 401
        self.write(A, chat_a())
        self.write(C, chat_c())
        rc, rep = self.backfill("--send", "--key-stdin")
        self.assertEqual(rc, 1)
        self.assertEqual(srv.attempts, 1)
        self.assertEqual(rep["sent"]["stopped"], "HTTP 401")
        self.assertFalse(os.path.exists(self.state_file(A)))
        self.assertFalse(os.path.exists(self.state_file(C)))

    def test_5xx_is_retried_then_the_run_stops_and_resumes_cleanly(self):
        srv = self.serve()
        srv.fail_with = 503
        self.write(A, chat_a())
        rc, rep = self.backfill("--send", "--key-stdin")
        self.assertEqual(rc, 1)
        self.assertEqual(srv.attempts, self.bf.SEND_ATTEMPTS)
        self.assertEqual(rep["sent"]["failed"], 1)
        self.assertFalse(os.path.exists(self.state_file(A)))
        srv.fail_with = None
        rc, rep = self.backfill("--send", "--key-stdin")
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(self.state_file(A)))


class Deterministic(BackfillTestCase):
    def test_usage_with_no_timestamps_anywhere_is_dated_by_the_file_not_the_run(self):
        self.serve()
        o = json.loads(reply(A, "a-r1", "x", "msg_nots"))
        del o["timestamp"]                       # usage before any prompt, no time on the line
        p = self.write(A, json.dumps(o) + "\n")
        os.utime(p, (1764000000, 1764000000))   # 2025-11-24T16:00:00Z
        self.backfill("--send", "--key-stdin")
        first = [json.dumps(e, sort_keys=True) for e in self.sent()]
        turns = [e for e in self.sent() if e["kind"] == "turn"]
        self.assertEqual([(t["data"]["continuation_of"], t["data"]["ended_at"], t["sent_at"]) for t in turns],
                         [("start", "2025-11-24T16:00:00.000Z", "2025-11-24T16:00:00.000Z")])
        os.unlink(self.state_file(A))
        self.backfill("--send", "--key-stdin")
        self.assertEqual([json.dumps(e, sort_keys=True) for e in self.sent()[len(first):]], first)


class NoDuplicates(BackfillTestCase):
    def test_chats_the_hook_already_sent_are_not_sent_again(self):
        srv = self.serve()
        p = self.write(A, chat_a())
        self.hook_stop(A, p)                 # the installed hook sent this chat
        by_hook = len(srv.received)
        self.assertGreater(by_hook, 0)
        rc, rep = self.backfill("--send", "--key-stdin")
        self.assertEqual(rc, 0)
        self.assertEqual(rep["laptop"]["tracked"], 1)
        self.assertEqual(rep["laptop"]["chats"], 0)
        self.assertEqual(len(srv.received), by_hook)

    def test_a_rerun_sends_nothing_and_a_forced_rerun_is_byte_identical(self):
        srv = self.serve()
        self.write(A, chat_a())
        self.write(C, chat_c())
        self.backfill("--send", "--key-stdin")
        first = [json.dumps(e, sort_keys=True) for e in self.sent()]
        self.assertTrue(os.path.exists(self.state_file(A)))
        # Re-run: both chats are now tracked, nothing is sent.
        rc, rep = self.backfill("--send", "--key-stdin")
        self.assertEqual((rc, rep["laptop"]["tracked"], len(srv.received)), (0, 2, len(first)))
        # Lose the state (worst case): the same envelopes again, byte for byte, all duplicates.
        shutil.rmtree(os.path.join(self.home, ".claude", "usage-hook", "state"))
        rc, rep = self.backfill("--send", "--key-stdin")
        second = [json.dumps(e, sort_keys=True) for e in self.sent()[len(first):]]
        self.assertEqual(second, first)
        self.assertEqual((rep["sent"]["duplicate"], rep["sent"]["processed"]), (len(first), 0))

    def test_the_hook_carries_on_after_a_backfilled_chat_without_overlap(self):
        srv = self.serve()
        p = self.write(A, chat_a())
        self.backfill("--send", "--key-stdin")
        size = os.path.getsize(p)
        n = len(srv.received)
        # The chat is resumed later and the hook fires.
        self.write(A, prompt(A, "a-u4", "2026-12-07T09:00:00.000Z", "Back again")
                   + reply(A, "a-r4", "2026-12-07T09:00:05.000Z", "msg_a4"), mode="a")
        self.hook_stop(A, p)
        new = [e for e, _ in srv.received[n:]]
        self.assertEqual([e["data"]["turn_key"] for e in new if e["kind"] == "turn"], ["a-u4"])
        self.assertEqual([e["data"]["turn_index"] for e in new if e["kind"] == "turn"], [3])
        self.assertEqual([e["data"]["start_offset"] for e in new if e["kind"] == "transcript_chunk"], [size])
        self.assertEqual([e for e in new if e["kind"] in ("compact", "session_end")], [])

    def test_a_forked_chat_sends_only_its_own_new_work(self):
        self.serve()
        self.write(A, chat_a())
        self.write(B, chat_b())
        rc, rep = self.backfill("--send", "--key-stdin")
        sent = self.sent()
        by_chat = {}
        for e in sent:
            by_chat.setdefault(e["data"]["cli_session_id"], []).append(e)
        self.assertEqual([e["data"]["turn_key"] for e in by_chat[A] if e["kind"] == "turn"], ["a-u1", "a-u2", "a-u3"])
        self.assertEqual([e["data"]["turn_key"] for e in by_chat[B] if e["kind"] == "turn"], ["b-u1"])
        self.assertEqual(len([e for e in sent if e["kind"] == "compact"]), 1)
        # Every token counted once: A's three requests + B's one.
        self.assertEqual(sums(sent), (10 * 3 + 7, 100 * 3 + 70, 1000 * 2 + 5000 + 700, 0, 200 * 3 + 70))
        lp = rep["laptop"]
        self.assertEqual((lp["dropped_requests"], lp["dropped_prompts"], lp["dropped_compactions"]), (3, 3, 1))
        # The fork's transcript is still stored whole.
        chunks = [e["data"] for e in by_chat[B] if e["kind"] == "transcript_chunk"]
        self.assertEqual(sum(c["end_offset"] - c["start_offset"] for c in chunks), len(chat_b().encode()))

    def test_history_the_hook_sent_in_a_fork_is_not_sent_again_from_the_parent(self):
        srv = self.serve()
        self.write(A, chat_a())
        pb = self.write(B, chat_b())
        self.hook_stop(B, pb)               # the hook sent the fork, copied history included
        n = len(srv.received)
        self.backfill("--send", "--key-stdin")
        from_a = [e for e, _ in srv.received[n:]]
        self.assertEqual([e for e in from_a if e["kind"] in ("turn", "compact")], [])
        self.assertTrue([e for e in from_a if e["kind"] == "transcript_chunk"])


class Receipts(BackfillTestCase):
    def receipt(self, sid, src):
        return {"v": 1, "kind": "receipt", "idempotency_key": "receipt:%s:session_01X:msg" % sid,
                "sent_at": "2026-12-07T08:00:00.000Z",
                "client": {"cc_version": None, "hook_version": "backfill-1.0.0", "os": "linux"},
                "data": {"cli_session_id": sid, "cloud_session_id": "session_01AbCdEfGhIjKl", "source": src,
                         "first_seen_at": "2026-11-20T09:00:00Z", "last_seen_at": "2026-11-20T11:42:00Z",
                         "totals": {"input_tokens": 1, "output_tokens": 2, "cache_read_tokens": 3,
                                    "cache_write_5m_tokens": 0, "cache_write_1h_tokens": 4, "user_turns": 5,
                                    "cost_usd": 0.5, "cost_basis": "list"}}}

    def test_a_receipts_file_is_checked_in_the_dry_run_and_sent_as_is(self):
        srv = self.serve()
        f = os.path.join(self.home, "receipts.jsonl")
        r1, r2 = self.receipt(A, "cloud-default"), self.receipt(C, "cloud-side")
        bad = dict(self.receipt(B, "cloud-default"), kind="turn")
        with open(f, "w") as fh:
            fh.write(json.dumps(r1) + "\n" + json.dumps(bad) + "\n\n" + json.dumps(r2) + "\n")
        rc, rep = self.backfill("--skip-laptop", "--receipts", f)
        self.assertEqual(rc, 1)                       # a bad line fails the run, dry run too
        rc_ = rep["receipts"][0]
        self.assertEqual((rc_["valid"], rc_["invalid"]), (2, [[2, "kind is not receipt"]]))
        self.assertEqual(rc_["by_source"], {"cloud-default": 1, "cloud-side": 1})
        self.assertEqual(rc_["earliest"], "2026-11-20T09:00:00Z")
        self.assertEqual(srv.attempts, 0)
        rc, rep = self.backfill("--skip-laptop", "--receipts", f, "--send", "--key-stdin")
        self.assertEqual(self.sent(), [r1, r2])        # the good lines still go
        self.assertNotIn("laptop", rep)
        self.assertEqual((rc, rep["receipts"][0]["not_sent"]), (1, []))

    def write_receipts(self, *envs):
        f = os.path.join(self.home, "receipts.jsonl")
        with open(f, "w") as fh:
            fh.write("".join(json.dumps(e) + "\n" for e in envs))
        return f

    def test_a_receipt_without_data_source_is_rejected_with_its_reason(self):
        srv = self.serve()
        no_src = self.receipt(B, "cloud-default")
        del no_src["data"]["source"]
        f = self.write_receipts(self.receipt(A, "cloud-default"), no_src, self.receipt(C, "backfill"))
        rc, rep = self.backfill("--skip-laptop", "--receipts", f, "--send", "--key-stdin")
        self.assertEqual(rc, 1)
        why = "no data.source (the session's environment, e.g. cloud-default)"
        self.assertEqual(rep["receipts"][0]["invalid"], [[2, why], [3, why]])
        self.assertEqual([e["data"]["cli_session_id"] for e in self.sent()], [A])
        rc, text = self.backfill_text("--skip-laptop", "--receipts", f)
        self.assertIn("line 2: " + why, text)

    def test_receipts_refused_by_the_receiver_fail_the_run_and_are_listed(self):
        srv = self.serve()
        srv.fail_with = 400
        f = self.write_receipts(self.receipt(A, "cloud-default"), self.receipt(C, "cloud-default"))
        rc, rep = self.backfill("--skip-laptop", "--receipts", f, "--send", "--key-stdin")
        self.assertEqual(rc, 1)
        self.assertEqual(rep["receipts"][0]["not_sent"], [[1, "rejected with HTTP 400"], [2, "rejected with HTTP 400"]])
        srv.fail_with = 401
        rc, rep = self.backfill("--skip-laptop", "--receipts", f, "--send", "--key-stdin")
        self.assertEqual(rc, 1)
        self.assertEqual(rep["receipts"][0]["not_sent"],
                         [[1, "not sent: HTTP 401"], [2, "not attempted: run stopped (HTTP 401)"]])
        rc, text = self.backfill_text("--skip-laptop", "--receipts", f, "--send", "--key-stdin")
        self.assertIn("NOT SENT: 2 receipts", text)
        self.assertIn("line 2: not attempted: run stopped (HTTP 401)", text)


if __name__ == "__main__":
    unittest.main()
