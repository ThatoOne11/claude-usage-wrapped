"""Subagent usage: the hook and `backfill.py --subagents-only`.

Run:  python3 -m unittest discover -s hook/tests -v

A subagent's requests live in <chat>/subagents/agent-<id>.jsonl. They are
sent once, as usage-only turns on the parent chat (continuation_of = the
parent prompt), keyed by message id. Temporary HOME and a local fake ingest
server only.
"""

import json
import os
import time
import unittest

from test_backfill import BackfillTestCase, line, prompt, reply, load_backfill
from test_usage_hook import load_hook

P = "dddddddd-0000-4000-8000-000000000004"     # a parent chat that runs a subagent
F = "eeeeeeee-0000-4000-8000-000000000005"     # a fork of P (copies P's lines and agent file)
AGENT = "a1b2c3d4e5f600001"


def main_lines(sid=P):
    # The prompt line carries promptId "pid-1"; the tool result after the
    # Agent call carries "pid-2". The subagent's lines name one of them.
    return "".join([
        line(sid, "user", "p-u1", "2026-12-01T10:00:00.000Z", promptId="pid-1",
             message={"role": "user", "content": "Review the branch"}),
        reply(sid, "p-r1", "2026-12-01T10:00:05.000Z", "msg_main1"),
        line(sid, "user", "p-t1", "2026-12-01T10:00:06.000Z", promptId="pid-2", toolUseResult={},
             message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}),
        line(sid, "user", "p-u2", "2026-12-01T10:05:00.000Z", promptId="pid-3",
             message={"role": "user", "content": "Thanks"}),
        reply(sid, "p-r2", "2026-12-01T10:05:05.000Z", "msg_main2"),
    ])


def agent_reply(sid, uuid, ts, mid, inp=5, out=50, read=500, write=100, model="claude-haiku-5-5", **kw):
    o = json.loads(reply(sid, uuid, ts, mid, inp, out, read, write))
    o["isSidechain"] = True
    o["agentId"] = AGENT
    o["message"]["model"] = model
    o.update(kw)
    return json.dumps(o) + "\n"


def agent_user(sid, uuid, ts, pid):
    return line(sid, "user", uuid, ts, isSidechain=True, agentId=AGENT, promptId=pid,
                message={"role": "user", "content": "do the review"})


def agent_lines(sid=P):
    # Two requests; the first is written twice (streaming repeats usage).
    return "".join([
        agent_user(sid, "s-u1", "2026-12-01T10:00:07.000Z", "pid-2"),
        agent_reply(sid, "s-r1a", "2026-12-01T10:00:08.000Z", "msg_sub1"),
        agent_reply(sid, "s-r1b", "2026-12-01T10:00:09.000Z", "msg_sub1"),
        agent_user(sid, "s-u2", "2026-12-01T10:00:10.000Z", "pid-2"),
        agent_reply(sid, "s-r2", "2026-12-01T10:00:11.000Z", "msg_sub2", inp=7, out=70, read=700, write=0),
    ])


class Base(BackfillTestCase):
    def chat(self, sid, text):
        return self.write(sid, text)

    def agent_file(self, chat_sid, text, finished=True, mode="w"):
        d = os.path.join(self.projects, "-tmp-fake-repo", chat_sid, "subagents")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "agent-%s.jsonl" % AGENT)
        with open(p, mode) as f:
            f.write(text)
        with open(p[:-len(".jsonl")] + ".meta.json", "w") as f:
            json.dump({"agentType": "general-purpose", "finished": finished}, f)
        return p

    def hook_event(self, sid, p, event="Stop", **extra):
        hook = load_hook()
        payload = {"session_id": sid, "transcript_path": p, "hook_event_name": event}
        payload.update(extra)
        hook.run(json.dumps(payload).encode())

    def sub_turns(self, envs=None):
        envs = self.sent() if envs is None else envs
        return [e for e in envs if e["kind"] == "turn" and str(e["data"]["turn_key"]).startswith("agent-")]


class Parser(unittest.TestCase):
    def setUp(self):
        self.H = load_hook()

    def test_one_request_per_message_id_max_usage_and_the_prompt_in_effect(self):
        data = agent_lines().encode() + b"not json\n"
        reqs, resume, pid, corrupt = self.H.parse_subagent(data, 100, None, hold=False)
        self.assertEqual([r["mid"] for r in reqs], ["msg_sub1", "msg_sub2"])
        self.assertEqual(reqs[0]["tokens"], [5, 50, 500, 0, 100])
        self.assertEqual(reqs[1]["tokens"], [7, 70, 700, 0, 0])
        self.assertEqual((reqs[0]["agent_id"], reqs[0]["session_id"], reqs[0]["prompt_id"]), (AGENT, P, "pid-2"))
        self.assertEqual((reqs[0]["started_at"], reqs[0]["ended_at"]),
                         ("2026-12-01T10:00:08.000Z", "2026-12-01T10:00:09.000Z"))
        self.assertEqual((resume, pid, corrupt), (100 + len(data), "pid-2", 1))

    def test_hold_keeps_back_a_message_that_may_still_be_streaming(self):
        head = agent_user(P, "s-u1", "2026-12-01T10:00:07.000Z", "pid-2").encode()
        part = agent_reply(P, "s-r1a", "2026-12-01T10:00:08.000Z", "msg_sub1").encode()
        reqs, resume, pid, _ = self.H.parse_subagent(head + part, 0, None, hold=True)
        self.assertEqual((reqs, resume, pid), ([], len(head), "pid-2"))
        # Read again from there once more lines exist: sent whole, once.
        rest = agent_lines().encode()[len(head):]
        reqs, resume, _, _ = self.H.parse_subagent(rest, len(head), pid, hold=True)
        self.assertEqual([r["mid"] for r in reqs], ["msg_sub1"])    # msg_sub2 is now the open one
        self.assertEqual(reqs[0]["prompt_id"], "pid-2")

    def test_the_key_is_the_same_whoever_builds_it_and_fits_the_contract(self):
        r = {"agent_id": AGENT, "mid": "msg_sub1"}
        self.assertEqual(self.H.subagent_key(r), "agent-%s@msg_sub1" % AGENT)
        self.assertLessEqual(len(self.H.subagent_key({"agent_id": "x" * 300, "mid": "m"})), 200)


class Hook(Base):
    def setUp(self):
        super().setUp()
        self.srv = self.serve()

    def test_stop_sends_each_subagent_request_once_as_a_usage_only_turn(self):
        p = self.chat(P, main_lines())
        self.agent_file(P, agent_lines())
        self.hook_event(P, p)
        subs = self.sub_turns()
        self.assertEqual([e["data"]["turn_key"] for e in subs],
                         ["agent-%s@msg_sub1" % AGENT, "agent-%s@msg_sub2" % AGENT])
        d = subs[0]["data"]
        self.assertEqual(d["continuation_of"], "p-u1")       # promptId pid-2 -> the prompt in effect, p-u1
        self.assertEqual(d["turn_index"], 0)
        self.assertEqual(d["ended_at"], "2026-12-01T10:00:09.000Z")
        self.assertEqual(d["model"], "claude-haiku-5-5")
        self.assertEqual(d["requests"], [{"model": "claude-haiku-5-5", "input_tokens": 5, "output_tokens": 50,
                                          "cache_read_tokens": 500, "cache_write_5m_tokens": 0,
                                          "cache_write_1h_tokens": 100}])
        self.assertNotIn("context_tokens", d)
        # Main turns are still the two real prompts; the last envelope is a main one.
        mains = [e for e in self.sent() if e["kind"] == "turn" and not e["data"].get("continuation_of")]
        self.assertEqual([e["data"]["turn_key"] for e in mains], ["p-u1", "p-u2"])
        # Re-running Stop sends nothing new.
        n = len(self.sent())
        self.hook_event(P, p)
        self.assertEqual(len(self.sent()), n)

    def test_a_running_agent_s_open_message_waits_then_goes_once_with_its_full_usage(self):
        p = self.chat(P, main_lines())
        head = agent_user(P, "s-u1", "2026-12-01T10:00:07.000Z", "pid-2")
        ap = self.agent_file(P, head + agent_reply(P, "s-r1a", "2026-12-01T10:00:08.000Z", "msg_sub1", out=10),
                             finished=False)
        self.hook_event(P, p)
        self.assertEqual(self.sub_turns(), [])
        with open(ap, "a") as f:
            f.write(agent_reply(P, "s-r1b", "2026-12-01T10:00:09.000Z", "msg_sub1", out=50))
            f.write(agent_user(P, "s-u2", "2026-12-01T10:00:10.000Z", "pid-2"))
        self.hook_event(P, p)
        self.assertEqual(self.sub_turns(), [])          # no other message id after it yet
        with open(ap, "a") as f:
            f.write(agent_reply(P, "s-r2", "2026-12-01T10:00:11.000Z", "msg_sub2"))
        self.hook_event(P, p)
        subs = self.sub_turns()
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["data"]["requests"][0]["output_tokens"], 50)

    def test_session_end_flushes_an_open_message_and_its_totals_include_subagents(self):
        p = self.chat(P, main_lines())
        self.agent_file(P, agent_lines(), finished=False)
        self.hook_event(P, p)
        self.assertEqual(len(self.sub_turns()), 1)          # msg_sub2 still open
        self.hook_event(P, p, "SessionEnd", reason="prompt_input_exit")
        self.assertEqual(len(self.sub_turns()), 2)
        end = [e for e in self.sent() if e["kind"] == "session_end"][0]
        t = end["data"]["totals"]
        # main: 2 x (10, 100, 1000, 0, 200); subagent: (5, 50, 500, 0, 100) + (7, 70, 700, 0, 0)
        self.assertEqual((t["input_tokens"], t["output_tokens"], t["cache_read_tokens"],
                          t["cache_write_1h_tokens"], t["user_turns"]), (32, 320, 3200, 500, 2))

    def test_a_forked_chat_does_not_send_its_parent_s_copied_agent_file(self):
        self.chat(P, main_lines())
        self.agent_file(P, agent_lines())
        fp = self.chat(F, main_lines(P) + prompt(F, "f-u1", "2026-12-02T09:00:00.000Z", "Go on"))
        self.agent_file(F, agent_lines(P))                   # copy: lines keep P's sessionId
        self.hook_event(F, fp)
        self.assertEqual(self.sub_turns(), [])
        # The fork's own new agent is sent.
        d = os.path.join(self.projects, "-tmp-fake-repo", F, "subagents")
        with open(os.path.join(d, "agent-f00000000000000001.jsonl"), "w") as f:
            f.write(agent_reply(F, "f-s1", "2026-12-02T09:00:05.000Z", "msg_fork1", agentId="f00000000000000001"))
            f.write(agent_user(F, "f-s2", "2026-12-02T09:00:06.000Z", "x"))
        with open(os.path.join(d, "agent-f00000000000000001.meta.json"), "w") as f:
            json.dump({"finished": True}, f)
        self.hook_event(F, fp)
        self.assertEqual([e["data"]["turn_key"] for e in self.sub_turns()], ["agent-f00000000000000001@msg_fork1"])


    def test_streaming_tool_execution_waits_for_another_message_id_and_takes_the_max(self):
        # The real pattern (agent-ab708b17015255057.jsonl): one message id
        # writes tool_use, then a tool_result arrives, then more tool_use
        # lines of the same id with larger usage.
        p = self.chat(P, main_lines())
        tr = lambda u, ts: line(P, "user", u, ts, isSidechain=True, agentId=AGENT, promptId="pid-2", toolUseResult={},
                                message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": u}]})
        ap = self.agent_file(P, agent_user(P, "s-u1", "2026-12-01T10:00:07.000Z", "pid-2")
                             + agent_reply(P, "s-x1", "2026-12-01T10:00:08.000Z", "msg_x", out=10)
                             + tr("s-t1", "2026-12-01T10:00:09.000Z"), finished=False)
        self.hook_event(P, p)
        with open(ap, "a") as f:
            f.write(agent_reply(P, "s-x2", "2026-12-01T10:00:10.000Z", "msg_x", out=40)
                    + tr("s-t2", "2026-12-01T10:00:11.000Z"))
        self.hook_event(P, p)
        self.assertEqual(self.sub_turns(), [])
        with open(ap, "a") as f:
            f.write(agent_reply(P, "s-y1", "2026-12-01T10:00:12.000Z", "msg_y", out=5))
        self.hook_event(P, p)
        subs = self.sub_turns()
        self.assertEqual([e["data"]["requests"][0]["output_tokens"] for e in subs], [40])
        # The backfill reads the same file whole and agrees.
        H = load_hook()
        with open(ap, "rb") as f:
            reqs, _, _, _ = H.parse_subagent(f.read(), 0, None, hold=False)
        self.assertEqual([(r["mid"], r["tokens"][1]) for r in reqs], [("msg_x", 40), ("msg_y", 5)])

    def test_an_unreadable_agent_file_never_stops_the_main_chat(self):
        p = self.chat(P, main_lines())
        os.makedirs(os.path.join(self.projects, "-tmp-fake-repo", P, "subagents", "agent-broken.jsonl"))
        self.agent_file(P, agent_lines())
        self.hook_event(P, p)
        self.hook_event(P, p, "SessionEnd", reason="other")
        kinds = [e["kind"] for e in self.sent()]
        self.assertIn("transcript_chunk", kinds)
        self.assertIn("session_end", kinds)
        mains = [e for e in self.sent() if e["kind"] == "turn" and not e["data"].get("continuation_of")]
        self.assertEqual(len(mains), 2)
        self.assertEqual(len(self.sub_turns()), 2)          # the readable agent file still goes
        with open(os.path.join(self.home, ".claude", "usage-hook", "hook.log")) as f:
            self.assertIn("subagent file agent-broken.jsonl skipped", f.read())

    def test_a_failing_subagent_reader_never_stops_the_main_chat(self):
        p = self.chat(P, main_lines())
        self.agent_file(P, agent_lines())
        hook = load_hook()
        def boom(*a, **k):
            raise RuntimeError("boom")
        hook.subagent_envelopes = boom
        hook.run(json.dumps({"session_id": P, "transcript_path": p, "hook_event_name": "SessionEnd",
                             "reason": "other"}).encode())
        kinds = [e["kind"] for e in self.sent()]
        self.assertEqual((kinds.count("turn"), kinds.count("session_end")), (2, 1))

    def test_subagent_turns_carry_only_the_chat_identity(self):
        p = self.chat(P, main_lines())
        self.agent_file(P, agent_lines())
        self.hook_event(P, p)
        d = self.sub_turns()[0]["data"]
        for k in ("title", "cwd", "repo", "git_branch"):
            self.assertNotIn(k, d)
        self.assertEqual(d["cli_session_id"], P)


class SubagentsOnlyBackfill(Base):
    def track(self, *sids):
        d = os.path.join(self.home, ".claude", "usage-hook", "state")
        os.makedirs(d, exist_ok=True)
        for sid in sids:
            with open(os.path.join(d, sid + ".json"), "w") as f:
                json.dump({"v": 1, "session_id": sid, "end_reason": None}, f)

    def test_dry_run_lists_files_requests_tokens_and_cost_and_sends_nothing(self):
        srv = self.serve()
        self.chat(P, main_lines())
        self.agent_file(P, agent_lines())
        self.track(P)
        rc, rep = self.backfill("--subagents-only")
        self.assertEqual(rc, 0)
        sa = rep["subagents"]
        self.assertEqual((sa["files"], sa["chats"], sa["requests"], sa["copies"]), (1, 1, 2, 0))
        self.assertEqual(sa["tokens"], {"claude-haiku-5-5": [12, 120, 1200, 0, 100]})
        # Haiku 5.5: $0.10 in, $0.50 out, $0.01 read, $0.20 1h write per Mtok.
        self.assertAlmostEqual(sa["est_cost_usd"], (12 * 0.10 + 120 * 0.50 + 1200 * 0.01 + 100 * 0.20) / 1e6)
        self.assertEqual(srv.attempts, 0)
        rc, text = self.backfill_text("--subagents-only")
        self.assertIn("est. cost added", text)

    def test_send_is_idempotent_and_copies_under_a_fork_count_once(self):
        srv = self.serve()
        self.chat(P, main_lines())
        self.agent_file(P, agent_lines())
        self.chat(F, main_lines(P) + prompt(F, "f-u1", "2026-12-02T09:00:00.000Z", "Go on"))
        self.agent_file(F, agent_lines(P))
        self.track(P, F)
        rc, rep = self.backfill("--subagents-only", "--send", "--key-stdin")
        self.assertEqual(rc, 0)
        self.assertEqual(rep["subagents"]["copies"], 2)
        subs = self.sub_turns()
        self.assertEqual(len(subs), 2)
        self.assertEqual({e["data"]["cli_session_id"] for e in subs}, {P})
        self.assertEqual({e["data"]["source"] for e in subs}, {"laptop"})
        self.assertEqual({e["data"]["continuation_of"] for e in subs}, {"p-u1"})
        self.assertEqual([e["sent_at"] for e in subs], [e["data"]["ended_at"] for e in subs])
        self.assertEqual(rep["sent"]["processed"], 2)
        # No hook state is written.
        self.assertEqual(sorted(os.listdir(os.path.join(self.home, ".claude", "usage-hook", "state"))),
                         sorted([P + ".json", F + ".json"]))
        first = [json.dumps(e, sort_keys=True) for e in subs]
        rc, rep = self.backfill("--subagents-only", "--send", "--key-stdin")
        self.assertEqual((rep["sent"]["processed"], rep["sent"]["duplicate"]), (0, 2))
        self.assertEqual([json.dumps(e, sort_keys=True) for e in self.sub_turns()[2:]], first)

    def test_an_old_installed_hook_blocks_the_send(self):
        srv = self.serve()
        self.chat(P, main_lines())
        self.agent_file(P, agent_lines())
        self.track(P)
        with open(os.path.join(self.home, ".claude", "usage-hook", "usage_hook.py"), "w") as f:
            f.write('HOOK_VERSION = "1.0.0"\n')
        rc, msg = self.backfill_text("--subagents-only", "--send", "--key-stdin")
        self.assertEqual(rc, 2)
        self.assertIn("hook/install.py", msg)
        self.assertEqual(srv.attempts, 0)
        rc, text = self.backfill_text("--subagents-only")
        self.assertEqual(rc, 0)
        self.assertIn("WARNING", text)
        with open(os.path.join(self.home, ".claude", "usage-hook", "usage_hook.py"), "w") as f:
            f.write(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "usage_hook.py")).read())
        rc, rep = self.backfill("--subagents-only", "--send", "--key-stdin")
        self.assertEqual((rc, rep["sent"]["processed"]), (0, 2))

    def test_chats_not_sent_yet_are_left_out(self):
        srv = self.serve()
        self.chat(P, main_lines())
        self.agent_file(P, agent_lines())
        rc, rep = self.backfill("--subagents-only", "--send", "--key-stdin")
        self.assertEqual(rep["subagents"]["not_sent_chat_unknown"], {"chats": 1, "requests": 2})
        self.assertEqual(srv.attempts, 0)

    def test_the_hook_and_the_backfill_name_the_same_requests_the_same_way(self):
        srv = self.serve()
        p = self.chat(P, main_lines())
        self.agent_file(P, agent_lines())
        self.hook_event(P, p)                    # the hook sends them (and tracks the chat)
        hook_keys = [e["idempotency_key"] for e in self.sub_turns()]
        rc, rep = self.backfill("--subagents-only", "--send", "--key-stdin")
        self.assertEqual(rep["sent"]["duplicate"], 2)
        self.assertEqual([e["idempotency_key"] for e in self.sub_turns()[2:]], hook_keys)

    def test_a_session_end_already_sent_is_reported(self):
        self.serve()
        self.chat(P, main_lines())
        self.agent_file(P, agent_lines())
        d = os.path.join(self.home, ".claude", "usage-hook", "state")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, P + ".json"), "w") as f:
            json.dump({"v": 1, "session_id": P, "end_reason": "other", "end_sent": True}, f)
        rc, rep = self.backfill("--subagents-only")
        self.assertEqual(rep["subagents"]["chats_with_session_end"], 1)


if __name__ == "__main__":
    unittest.main()
