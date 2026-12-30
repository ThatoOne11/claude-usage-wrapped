"""End-to-end proof against a real ingest function.

Skipped unless BACKFILL_LIVE=1. Point it at a LOCAL stack only:

  eval "$(supabase status -o env | grep -E '^(API_URL|SERVICE_ROLE_KEY)=')"
  (supabase functions serve ingest &)
  BACKFILL_LIVE=1 API_URL=$API_URL SERVICE_ROLE_KEY=$SERVICE_ROLE_KEY \
    python3 -m unittest discover -s hook/tests -p 'test_backfill_live.py' -v

It (re)keys the `laptop` and `backfill` sources in that database, has the
hook send one chat in two Stops (so its chunks differ from a first-sight
read), then runs the backfill over that chat plus a fork of it, twice, and
reads the tables back over the REST API with the service-role key.
"""

import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
import urllib.parse
import urllib.request
import uuid

from test_backfill import load_backfill, prompt, reply, boundary
from test_usage_hook import PATTERNS, load_hook

LIVE = os.environ.get("BACKFILL_LIVE") == "1"
API = (os.environ.get("API_URL") or "").rstrip("/")
SRK = os.environ.get("SERVICE_ROLE_KEY") or ""


def rest(method, path, body=None, prefer=None):
    headers = {"apikey": SRK, "authorization": "Bearer " + SRK, "content-type": "application/json"}
    if prefer:
        headers["prefer"] = prefer
    req = urllib.request.Request(API + "/rest/v1/" + path, method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def rekey(name):
    key = "cudik_test_" + uuid.uuid4().hex
    rows = rest("POST", "sources?on_conflict=name",
                [{"name": name, "key_hash": hashlib.sha256(key.encode()).hexdigest(), "revoked_at": None}],
                prefer="resolution=merge-duplicates,return=representation")
    return key, rows[0]["id"]


@unittest.skipUnless(LIVE and API.startswith("http://127.0.0.1") and SRK, "BACKFILL_LIVE=1 with a local API_URL")
class LiveNoDuplicates(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="backfill-live-")
        self._old_home = os.environ["HOME"]
        os.environ["HOME"] = self.home
        os.environ["USAGE_HOOK_PATTERNS"] = PATTERNS
        self.laptop_key, self.laptop_id = rekey("laptop")
        self.backfill_key, self.backfill_id = rekey("backfill")
        d = os.path.join(self.home, ".claude", "usage-hook")
        os.makedirs(d)
        with open(os.path.join(d, "config.json"), "w") as f:
            json.dump({"endpoint": API + "/functions/v1/ingest", "key_mode": "file"}, f)
        with open(os.path.join(d, "ingest-key"), "w") as f:
            f.write(self.laptop_key)
        self.projects = os.path.join(self.home, ".claude", "projects", "-tmp-fake-repo")
        os.makedirs(self.projects)

    def tearDown(self):
        os.environ["HOME"] = self._old_home
        os.environ.pop("USAGE_HOOK_PATTERNS", None)
        shutil.rmtree(self.home, ignore_errors=True)

    def backfill(self):
        bf = load_backfill()
        out = io.StringIO()
        args = bf.parse_args(["--projects", os.path.dirname(self.projects), "--json", "--send", "--key-stdin"])
        rc = bf.run(args, stdin=io.StringIO(self.backfill_key), out=out)
        return rc, json.loads(out.getvalue())

    def chat_rows(self, sid):
        chats = rest("GET", "chats?select=id,source_id,user_turns,output_tokens&cli_session_id=eq." + sid)
        if not chats:
            return None
        cid = chats[0]["id"]
        n = lambda t: len(rest("GET", "%s?select=id&chat_id=eq.%s" % (t, cid)))
        return dict(chats[0], turns=n("turns"), compactions=n("compactions"), chunks=n("transcript_chunks"))

    def test_hook_sent_chat_plus_fork_backfilled_twice_stores_everything_once(self):
        a, b = str(uuid.uuid4()), str(uuid.uuid4())
        part1 = (prompt(a, a + "-u1", "2026-11-02T09:00:00.000Z", "Plan the wave")
                 + reply(a, a + "-r1", "2026-11-02T09:00:05.000Z", "msg_" + a[:8] + "1"))
        part2 = (prompt(a, a + "-u2", "2026-11-02T09:01:00.000Z", "Next")
                 + reply(a, a + "-r2", "2026-11-02T09:01:05.000Z", "msg_" + a[:8] + "2", read=5000)
                 + boundary(a, a + "-cb", "2026-11-02T09:02:00.000Z", 6406)
                 + prompt(a, a + "-u3", "2026-11-02T09:03:00.000Z", "Carry on")
                 + reply(a, a + "-r3", "2026-11-02T09:03:05.000Z", "msg_" + a[:8] + "3"))
        pa = os.path.join(self.projects, a + ".jsonl")
        hook = load_hook()
        stop = lambda: hook.run(json.dumps({"session_id": a, "transcript_path": pa, "hook_event_name": "Stop"}).encode())
        with open(pa, "w") as f:
            f.write(part1)
        stop()
        with open(pa, "a") as f:
            f.write(part2)
        stop()
        sent_by_hook = self.chat_rows(a)
        self.assertEqual((sent_by_hook["turns"], sent_by_hook["compactions"], sent_by_hook["chunks"]), (3, 1, 2))

        # A fork of A, never seen by the hook: A's lines, then one new turn.
        with open(os.path.join(self.projects, b + ".jsonl"), "w") as f:
            f.write(part1 + part2 + prompt(b, b + "-u1", "2026-11-03T10:00:00.000Z", "In the fork")
                    + reply(b, b + "-r1", "2026-11-03T10:00:05.000Z", "msg_" + b[:8], inp=7, out=70, read=700, write=70))

        rc, rep = self.backfill()
        self.assertEqual(rc, 0, rep)
        self.assertEqual((rep["laptop"]["tracked"], rep["laptop"]["chats"]), (1, 1))
        after_first = (self.chat_rows(a), self.chat_rows(b))
        self.assertEqual(after_first[0], sent_by_hook)                     # A untouched
        self.assertEqual((after_first[1]["turns"], after_first[1]["compactions"]), (1, 0))
        self.assertEqual(after_first[1]["source_id"], self.laptop_id)      # labelled laptop, sent with the backfill key
        self.assertEqual(after_first[1]["output_tokens"], 70)              # only the fork's own work

        # Re-run, then a re-run with the state lost: nothing new stored.
        rc, rep = self.backfill()
        self.assertEqual((rc, rep["laptop"]["chats"]), (0, 0))
        # Lose the fork's state (A stays tracked by the hook): the same envelopes again.
        os.unlink(os.path.join(self.home, ".claude", "usage-hook", "state", b + ".json"))
        rc, rep = self.backfill()
        self.assertEqual(rc, 0, rep)
        self.assertEqual(rep["sent"]["processed"], 0, rep["sent"])
        self.assertGreater(rep["sent"]["duplicate"], 0)
        self.assertEqual((self.chat_rows(a), self.chat_rows(b)), after_first)

        # Hand-check B's computed cost from model_prices.
        price = rest("GET", "model_prices?select=*&model=eq.claude-opus-5-5&effective_from=lte.2026-11-03&order=effective_from.desc&limit=1")[0]
        turn = rest("GET", "turns?select=cost_usd&chat_id=eq." + rest(
            "GET", "chats?select=id&cli_session_id=eq." + b)[0]["id"])[0]
        expected = sum(n * float(price[col]) for n, col in (
            (7, "input_usd_per_mtok"), (70, "output_usd_per_mtok"), (700, "cache_read_usd_per_mtok"),
            (70, "cache_write_1h_usd_per_mtok"))) / 1e6
        self.assertAlmostEqual(float(turn["cost_usd"]), expected, places=9)


@unittest.skipUnless(LIVE and API.startswith("http://127.0.0.1") and SRK, "BACKFILL_LIVE=1 with a local API_URL")
class LiveSubagents(LiveNoDuplicates):
    """Ticket #8: --subagents-only against the real receiver."""

    test_hook_sent_chat_plus_fork_backfilled_twice_stores_everything_once = None   # runs in the parent class

    def chat(self, sid):
        return rest("GET", "chats?select=id,user_turns,output_tokens,cost_usd&cli_session_id=eq." + sid)[0]

    def test_subagent_turns_add_cost_not_prompts_and_a_rerun_is_all_duplicate(self):
        from test_subagents import AGENT, agent_reply, agent_user
        hook = load_hook()
        rows = {}
        for sid, end in ((str(uuid.uuid4()), True), (str(uuid.uuid4()), False)):
            p = os.path.join(self.projects, sid + ".jsonl")
            with open(p, "w") as f:
                f.write(prompt(sid, sid + "-u1", "2026-12-01T10:00:00.000Z", "Review it")
                        + reply(sid, sid + "-r1", "2026-12-01T10:00:05.000Z", "msg_" + sid[:8] + "m"))
            ev = lambda name, **k: hook.run(json.dumps(dict(
                {"session_id": sid, "transcript_path": p, "hook_event_name": name}, **k)).encode())
            ev("Stop")                      # sent before #8: no agent file yet
            if end:
                ev("SessionEnd", reason="other")
            rows[sid] = (end, self.chat(sid))
            d = os.path.join(self.projects, sid, "subagents")
            os.makedirs(d)
            with open(os.path.join(d, "agent-%s.jsonl" % AGENT), "w") as f:
                f.write(agent_user(sid, sid + "-s0", "2026-12-01T10:00:06.000Z", "x")
                        + agent_reply(sid, sid + "-s1", "2026-12-01T10:00:07.000Z", "msg_" + sid[:8] + "s1")
                        + agent_reply(sid, sid + "-s2", "2026-12-01T10:00:08.000Z", "msg_" + sid[:8] + "s2",
                                      model="claude-opus-5-5"))
            with open(os.path.join(d, "agent-%s.meta.json" % AGENT), "w") as f:
                json.dump({"finished": True, "agentType": "general-purpose"}, f)

        bf = load_backfill()
        run = lambda: bf.run(bf.parse_args(["--projects", os.path.dirname(self.projects), "--json", "--subagents-only",
                                            "--send", "--key-stdin"]), stdin=io.StringIO(self.backfill_key),
                             out=io.StringIO())
        self.assertEqual(run(), 0)
        haiku = rest("GET", "model_prices?select=*&model=eq.claude-haiku-5-5")[0]
        opus = rest("GET", "model_prices?select=*&model=eq.claude-opus-5-5")[0]
        cost = lambda pr: (5 * float(pr["input_usd_per_mtok"]) + 50 * float(pr["output_usd_per_mtok"])
                           + 500 * float(pr["cache_read_usd_per_mtok"]) + 100 * float(pr["cache_write_1h_usd_per_mtok"])) / 1e6
        added = cost(haiku) + cost(opus)
        for sid, (end, before) in rows.items():
            after = self.chat(sid)
            turns = rest("GET", "turns?select=turn_key,continuation_of,model&chat_id=eq." + after["id"] + "&order=turn_key")
            self.assertEqual(sorted(t["turn_key"] for t in turns),
                             sorted([sid + "-u1", "agent-%s@msg_%ss1" % (AGENT, sid[:8]), "agent-%s@msg_%ss2" % (AGENT, sid[:8])]))
            self.assertEqual({t["continuation_of"] for t in turns if t["turn_key"].startswith("agent-")}, {sid + "-u1"})
            self.assertEqual(after["user_turns"], before["user_turns"])
            self.assertAlmostEqual(float(after["cost_usd"]), float(before["cost_usd"]) + added, places=9)
            # Token columns: the session_end baseline (sent before #8) doesn't cover them.
            self.assertEqual(after["output_tokens"], before["output_tokens"] + (0 if end else 100))
        # Re-run: nothing new.
        stored = dict((sid, self.chat(sid)) for sid in rows)
        out = io.StringIO()
        bf.run(bf.parse_args(["--projects", os.path.dirname(self.projects), "--json", "--subagents-only",
                              "--send", "--key-stdin"]), stdin=io.StringIO(self.backfill_key), out=out)
        sent = json.loads(out.getvalue())["sent"]
        self.assertEqual((sent["processed"], sent["duplicate"]), (0, 4))
        self.assertEqual(dict((sid, self.chat(sid)) for sid in rows), stored)
