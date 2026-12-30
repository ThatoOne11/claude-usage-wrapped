"""laptop chats sent by the backfill must keep their folder,
repo, branch, title and last model; and the one-off fix for chats already
stored.

Run:  python3 -m unittest discover -s hook/tests -v

`RealPostgres` runs the generated SQL against the real schema (every
migration) in a throwaway Docker container. It is skipped when Docker or a
local supabase/postgres image isn't available (it never pulls one); set
FIX16_PG_IMAGE to choose the image.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest

from test_backfill import BackfillTestCase, A, C, prompt, reply, boundary

SCRATCH = "/Users/someone/Library/Application Support/Claude/scratch-workspaces/x/y/scratch-2026-10-27-abc"
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def meta_line(sid, typ, ts=None, **kw):
    o = {"type": typ, "sessionId": sid}
    if ts:
        o["timestamp"] = ts
    o.update(kw)
    return json.dumps(o) + "\n"


def at(cwd, branch, s, **kw):
    o = json.loads(s)
    o["cwd"], o["gitBranch"] = cwd, branch
    o.update(kw)
    return json.dumps(o) + "\n"


def with_model(s, model):
    o = json.loads(s)
    o["message"]["model"] = model
    return json.dumps(o) + "\n"


def chat_with_title(sid=A, cwd="/tmp/fake/repo", branch="main"):
    """A chat whose last line (an attachment) is later than its last turn, as
    in real transcripts, with a custom title."""
    return "".join([
        at(cwd, branch, prompt(sid, "u1", "2026-11-02T09:00:00.000Z", "Plan the wave")),
        at(cwd, branch, reply(sid, "r1", "2026-11-02T09:00:05.000Z", "msg_" + sid[:4] + "1")),
        meta_line(sid, "custom-title", customTitle="Wave planning"),
        at(cwd, branch, prompt(sid, "u2", "2026-11-02T09:01:00.000Z", "Next step")),
        at(cwd, branch, reply(sid, "r2", "2026-11-02T09:01:05.000Z", "msg_" + sid[:4] + "2")),
        at(cwd, branch, meta_line(sid, "attachment", "2026-11-02T09:01:07.500Z", uuid="att1")),
    ])


def chat_full(sid=A):
    """Model switch, a compaction, a `<synthetic>` reply and a sidechain on
    another model after the last real one, the branch moving, a custom
    title, and trailing lines later than the last turn."""
    cwd = "/tmp/fake/repo"
    return "".join([
        at(cwd, "main", prompt(sid, "u1", "2026-11-02T09:00:00.000Z", "Plan the wave")),
        at(cwd, "main", reply(sid, "r1", "2026-11-02T09:00:05.000Z", "msg_f1")),
        meta_line(sid, "custom-title", customTitle="Wave planning"),
        at(cwd, "main", prompt(sid, "u2", "2026-11-02T09:01:00.000Z", "Next step")),
        at(cwd, "main", reply(sid, "r2", "2026-11-02T09:01:05.000Z", "msg_f2", read=5000)),
        at(cwd, "main", boundary(sid, "cb1", "2026-11-02T09:02:00.000Z", 6406)),
        at(cwd, "feat/x", prompt(sid, "u3", "2026-11-02T09:03:00.000Z", "Carry on on sonnet")),
        at(cwd, "feat/x", with_model(reply(sid, "r3", "2026-11-02T09:03:05.000Z", "msg_f3"),
                                     "Claude-Sonnet-5-5-20261101")),
        at(cwd, "feat/x", with_model(reply(sid, "r4", "2026-11-02T09:03:06.000Z", "msg_f4", inp=0, out=0,
                                           read=0, write=0), "<synthetic>")),
        at(cwd, "feat/x", with_model(reply(sid, "r5", "2026-11-02T09:03:07.000Z", "msg_f5"),
                                     "claude-haiku-5-5"), isSidechain=True),
        at(cwd, "feat/x", meta_line(sid, "attachment", "2026-11-02T09:03:09.000Z", uuid="att1")),
        at(cwd, "feat/x", meta_line(sid, "attachment", "2026-11-02T09:03:10.000Z", uuid="att2")),
    ])


class Receiver(object):
    """Stand-in for the receiver's chat-metadata rule (private.ingest_chat,
    0003, called from ingest_apply as in 0010), applied in arrival order: the
    first envelope creates the chat with its fields; later ones overwrite
    (coalesce) only if their sent_at is at least meta_sent_at; every envelope
    moves meta_sent_at forward. The model passed is the turn's model (else its
    last request's) or the compaction's, normalised; a chunk passes none."""

    FIELDS = ("cwd", "repo", "git_branch", "title", "last_model")

    def __init__(self, bf):
        self.bf = bf

    def p_model(self, e):
        d = e["data"]
        if e["kind"] == "turn":
            m = d.get("model") or (d["requests"][-1]["model"] if d.get("requests") else None)
        elif e["kind"] == "compact":
            m = d.get("model")
        else:
            m = None
        return self.bf.normalize_model(m) or None

    def apply(self, envs):
        chat = None
        for e in envs:
            d, t = e["data"], self.bf.H.parse_ts(e["sent_at"])
            vals = {"cwd": d.get("cwd"), "repo": d.get("repo"), "git_branch": d.get("git_branch"),
                    "title": d.get("title"), "last_model": self.p_model(e)}
            if chat is None:
                chat = dict(vals, meta=t)
                continue
            if t >= chat["meta"]:
                for k in self.FIELDS:
                    chat[k] = vals[k] if vals[k] is not None else chat[k]
            chat["meta"] = max(chat["meta"], t)
        return chat


class MetadataReachesTheChat(BackfillTestCase):
    def send_and_apply(self, text, order=None):
        self.serve()
        self.write(A, text)
        rc, _ = self.backfill("--send", "--key-stdin")
        self.assertEqual(rc, 0)
        sent = self.sent()
        return sent, Receiver(self.bf).apply(order(sent) if order else sent)

    def assert_chunks_last(self, sent):
        kinds = [e["kind"] for e in sent]
        first = kinds.index("transcript_chunk")
        self.assertTrue(all(k == "transcript_chunk" for k in kinds[first:]))
        self.assertNotIn("transcript_chunk", kinds[:first])

    def test_folder_branch_title_and_model_survive_the_receivers_meta_rule(self):
        sent, chat = self.send_and_apply(chat_with_title())
        self.assertEqual((chat["cwd"], chat["git_branch"], chat["title"], chat["last_model"]),
                         ("/tmp/fake/repo", "main", "Wave planning", "claude-opus-5-5"))
        self.assert_chunks_last(sent)

    def test_with_a_compaction_and_a_model_switch(self):
        sent, chat = self.send_and_apply(chat_full())
        self.assertIn("compact", [e["kind"] for e in sent])
        self.assertEqual((chat["git_branch"], chat["title"], chat["last_model"]),
                         ("feat/x", "Wave planning", "claude-sonnet-5-5"))
        self.assert_chunks_last(sent)

    def test_over_several_pages(self):
        page, self.bf.H.PAGE_BYTES = self.bf.H.PAGE_BYTES, 900
        try:
            sent, chat = self.send_and_apply(chat_full())
        finally:
            self.bf.H.PAGE_BYTES = page
        self.assertGreater(sum(1 for e in sent if e["kind"] == "transcript_chunk"), 2)
        self.assertEqual((chat["cwd"], chat["git_branch"], chat["title"], chat["last_model"]),
                         ("/tmp/fake/repo", "feat/x", "Wave planning", "claude-sonnet-5-5"))
        self.assert_chunks_last(sent)
        times = [self.bf.H.parse_ts(e["sent_at"]) for e in sent if e["kind"] != "transcript_chunk"]
        self.assertEqual(times, sorted(times))

    def test_the_old_order_lost_the_metadata(self):
        # Guards the tests above: chunks first, as before #16, lose it.
        def old(sent):
            return [e for e in sent if e["kind"] == "transcript_chunk"] + \
                   [e for e in sent if e["kind"] != "transcript_chunk"]
        _, chat = self.send_and_apply(chat_full(), old)
        self.assertEqual((chat["cwd"], chat["title"], chat["last_model"]), (None, None, None))

    def test_rerun_builds_byte_identical_envelopes_in_the_same_order(self):
        p = self.write(A, chat_full())
        H = self.bf.H
        one = [H.encoded(e) for e in self.bf.build(A, p, {}, H.load_patterns()).envs]
        two = [H.encoded(e) for e in self.bf.build(A, p, {}, H.load_patterns()).envs]
        self.assertEqual(one, two)


class TranscriptMetadata(BackfillTestCase):
    def meta(self, text, sid=A):
        p = self.write(sid, text)
        return self.bf.transcript_metadata(sid, p, self.bf.H.load_patterns())

    def test_last_folder_and_branch_and_custom_title(self):
        text = chat_with_title(cwd="/tmp/old", branch="old") + chat_with_title(cwd="/tmp/new", branch="feat/x").replace(
            "msg_aaaa", "msg_bbbb").replace('"u1"', '"u3"').replace('"u2"', '"u4"')
        m = self.meta(text)
        self.assertEqual((m["cwd"], m["git_branch"], m["title"]), ("/tmp/new", "feat/x", "Wave planning"))

    def test_last_main_chain_model_normalised_like_the_receiver(self):
        # Switch to sonnet (dated, mixed case), then <synthetic> and a sidechain on haiku: sonnet wins.
        self.assertEqual(self.meta(chat_full())["last_model"], "claude-sonnet-5-5")
        self.assertIsNone(self.meta(prompt(A, "u1", "2026-11-02T09:00:00.000Z", "hi"))["last_model"])
        self.assertEqual(self.bf.normalize_model("claude-opus-5-5[1m]"), "claude-opus-5-5")

    def test_summary_is_the_title_when_there_is_no_custom_title(self):
        m = self.meta(meta_line(A, "summary", summary="Fix the login bug") + prompt(A, "u1", "2026-11-02T09:00:00.000Z", "hi"))
        self.assertEqual(m["title"], "Fix the login bug")
        m = self.meta(meta_line(A, "summary", summary="Old") + meta_line(A, "custom-title", customTitle="Mine"))
        self.assertEqual(m["title"], "Mine")

    def test_no_title_line_means_no_title(self):
        m = self.meta(prompt(A, "u1", "2026-11-02T09:00:00.000Z", "hi"))
        self.assertIsNone(m["title"])
        self.assertEqual(m["cwd"], "/tmp/fake/repo")

    def test_a_secret_in_the_title_is_redacted(self):
        m = self.meta(meta_line(A, "custom-title", customTitle="key AKIAFAKEFAKEFAKEFAKE here"))
        self.assertNotIn("AKIAFAKEFAKEFAKEFAKE", m["title"])
        self.assertIn("[REDACTED:", m["title"])

    def test_repo_comes_from_the_folders_git_remote(self):
        d = tempfile.mkdtemp(prefix="fix16-repo-")
        try:
            os.makedirs(os.path.join(d, ".git"))
            with open(os.path.join(d, ".git", "config"), "w") as f:
                f.write('[remote "origin"]\n\turl = https://github.com/acme/widgets.git\n')
            os.makedirs(os.path.join(d, "sub dir"))
            m = self.meta(chat_with_title(cwd=os.path.join(d, "sub dir")))
            self.assertEqual(m["repo"], "acme/widgets")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_scratch_folders_are_recognised_and_have_no_repo(self):
        m = self.meta(chat_with_title(cwd=SCRATCH, branch="HEAD"))
        self.assertTrue(self.bf.is_scratch(m["cwd"]))
        self.assertIsNone(m["repo"])
        self.assertFalse(self.bf.is_scratch("/Users/someone/code/scratch-workspace-notes"))
        self.assertFalse(self.bf.is_scratch(None))


COLS = ("cwd", "repo", "git_branch", "title", "last_model")


def rows(*items):
    return [(sid, dict(zip(COLS, flags))) for sid, flags in items]


def export_row(sid, *flags):
    r = {"cli_session_id": sid}
    r.update(dict((k + "_null", v) for k, v in zip(COLS, flags)))
    return r


class FixMetadataDryRun(BackfillTestCase):
    def test_fills_only_null_columns_and_reports_scratch_and_missing(self):
        self.write(A, chat_with_title(sid=A))
        self.write(C, chat_with_title(sid=C, cwd=SCRATCH, branch="HEAD"))
        missing = "dddddddd-0000-4000-8000-000000000004"
        rep, fills = self.bf.fix_metadata(self.projects, rows(
            (A, (False, True, True, True, False)),                # cwd and last_model already set: kept
            (C, (True, True, True, True, True)),
            (missing, (True, True, True, True, True))), self.bf.H.load_patterns())
        by = dict((f["cli_session_id"], f) for f in fills)
        self.assertEqual(by[A], {"cli_session_id": A, "cwd": None, "repo": None, "git_branch": "main",
                                 "title": "Wave planning", "last_model": None})
        self.assertEqual((by[C]["cwd"], by[C]["repo"], by[C]["last_model"]), (SCRATCH, None, "claude-opus-5-5"))
        self.assertEqual(rep["fixable"], 2)
        self.assertEqual(rep["fill_by_column"], {"cwd": 1, "repo": 0, "git_branch": 2, "title": 2, "last_model": 1})
        self.assertEqual(rep["scratch"], [C])
        self.assertEqual(rep["no_transcript"], [missing])
        # A's /tmp/fake/repo isn't a git repo: reported, not filled.
        self.assertEqual([x["cli_session_id"] for x in rep["repo_not_found"]], [A])

    def test_cli_reads_a_json_export_writes_the_sql_and_sends_nothing(self):
        srv = self.serve()
        self.write(A, chat_with_title())
        export = os.path.join(self.home, "rows.json")
        with open(export, "w") as f:
            f.write("Target: project x\n" + json.dumps({"rows": [export_row(A, True, True, True, True, True)]}))
        sql_out = os.path.join(self.home, "out", "fix.sql")
        state_dir = os.path.join(self.home, ".claude", "usage-hook")
        before = sorted(os.listdir(state_dir))
        rc, text = self.backfill_text("--fix-metadata", "--db-json", export, "--sql-out", sql_out)
        self.assertEqual(rc, 0)
        self.assertIn("chats the SQL fills: 1", text)
        self.assertIn("last_model 1", text)
        self.assertIn("scratch-folder chats", text)
        with open(sql_out) as f:
            sql = f.read()
        self.assertIn("v_expected constant integer := 1;", sql)
        self.assertIn("'Wave planning', 'claude-opus-5-5')", sql)
        self.assertEqual(srv.attempts, 0)
        self.assertEqual(sorted(os.listdir(state_dir)), before)

    def test_cannot_be_combined_with_send(self):
        rc, text = self.backfill_text("--fix-metadata", "--db-json", "x", "--send", "--key-stdin")
        self.assertEqual(rc, 2)
        self.assertIn("dry run", text)

    def test_bad_exports_are_refused(self):
        P = self.bf.parse_db_rows
        self.assertEqual(P(json.dumps([export_row(A, True, False, False, True, False)])),
                         rows((A, (True, False, False, True, False))))
        no_model = export_row(A, True, False, False, True, False)
        del no_model["last_model_null"]
        not_bool = export_row(A, True, False, False, True, False)
        not_bool["cwd_null"] = "yes"
        for bad in ('nothing here', '{"rows": 3}', '[{"cli_session_id": "x", "cwd_null": true}]',
                    json.dumps([no_model]), json.dumps([not_bool])):
            with self.assertRaises(ValueError):
                P(bad)


def fill(sid=A, **kw):
    f = dict((k, None) for k in COLS)
    f["cli_session_id"] = sid
    f.update(kw)
    return f


class FixSql(BackfillTestCase):
    def test_quotes_backslashes_spaces_and_dollar_quotes_stay_inside_one_literal(self):
        L = self.bf.sql_literal
        self.assertEqual(L("/Users/me/Library/Application Support/x"), "'/Users/me/Library/Application Support/x'")
        self.assertEqual(L("it's"), "'it''s'")
        self.assertEqual(L("a\\b"), "'a\\b'")
        self.assertEqual(L("$fix16$; drop table x; --"), "'$fix16$; drop table x; --'")
        self.assertEqual(L(None), "NULL")
        with self.assertRaises(ValueError):
            L("nul\x00byte")

    def test_one_guarded_transaction_on_null_columns_of_laptop_chats(self):
        sql = self.bf.fix_sql([
            fill(A, cwd="/Users/me/Application Support/it's here", git_branch="main", title="O'Brien \\ notes",
                 last_model="claude-opus-5-5"),
            fill(C, title="Second")])
        self.assertTrue(sql.splitlines()[5] == "begin;" and sql.rstrip().endswith("commit;"))
        self.assertEqual(sql.count("begin;"), 1)
        self.assertIn("set local standard_conforming_strings = on;", sql)
        self.assertIn("v_expected constant integer := 2;", sql)
        self.assertIn("'/Users/me/Application Support/it''s here'", sql)
        self.assertIn("'O''Brien \\ notes'", sql)
        for k in COLS:
            self.assertIn("%s = coalesce(c.%s, f.%s)" % (k, k, k), sql)
            self.assertIn("(c.%s is null and f.%s is not null)" % (k, k), sql)
        self.assertEqual(sql.count("s.name = 'laptop'"), 2)
        values = sql[sql.index("values\n"):sql.index(";\ndo $fix16$")]
        self.assertNotIn("'", re.sub(r"'(?:[^']|'')*'", "", values))
        self.assertNotIn("%%", sql)

    def test_a_bad_session_id_is_refused(self):
        with self.assertRaises(ValueError):
            self.bf.fix_sql([fill("x'; drop table chats; --", title="t")])


# ---------------------------------------------------------------------------
# The generated SQL on real Postgres, real schema (every migration)
# ---------------------------------------------------------------------------

def _pg_image():
    img = os.environ.get("FIX16_PG_IMAGE")
    if img:
        return img
    try:
        out = subprocess.run(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    imgs = [x for x in out.stdout.decode().split() if "supabase/postgres:" in x]
    return sorted(imgs)[-1] if imgs else None


# The migrations expect Supabase's storage tables, which a bare database image lacks.
STORAGE_STUB = ("create table if not exists storage.buckets (id text primary key, name text, public boolean);\n"
                "create table if not exists storage.objects (id uuid primary key default gen_random_uuid(), "
                "bucket_id text, name text);\n"
                "alter table storage.objects enable row level security;\n")

SEED = """
truncate public.chats cascade;
delete from public.sources;
insert into public.sources (name, key_hash) values ('laptop', repeat('a', 64)), ('cloud-default', repeat('b', 64));
insert into public.chats (cli_session_id, source_id, title, cwd, repo, git_branch, last_model, receipt_source)
select v.sid, s.id, v.title, v.cwd, v.repo, v.br, v.model, 'hook'
  from (values
    ('aaaaaaaa-0000-4000-8000-000000000001', 'laptop', 'keep me', null, null, null, null),
    ('cccccccc-0000-4000-8000-000000000003', 'laptop', null, '/kept', null, null, 'claude-opus-5'),
    ('dddddddd-0000-4000-8000-000000000004', 'cloud-default', null, null, null, null, null),
    ('eeeeeeee-0000-4000-8000-000000000005', 'laptop', null, null, null, null, null)
  ) as v(sid, src, title, cwd, repo, br, model)
  join public.sources s on s.name = v.src;
"""

D = "dddddddd-0000-4000-8000-000000000004"
E = "eeeeeeee-0000-4000-8000-000000000005"
TRICKY = "/Users/me/Application Support/it's $fix16$ here; \\n -- end"


@unittest.skipUnless(_pg_image(), "Docker with a local supabase/postgres image (or FIX16_PG_IMAGE)")
class RealPostgres(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name = "fix16-test-%d-%d" % (os.getpid(), int(time.time()))
        r = subprocess.run(["docker", "run", "-d", "--rm", "--name", cls.name, "-e", "POSTGRES_PASSWORD=x",
                            _pg_image()], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        if r.returncode != 0:
            raise unittest.SkipTest("docker run failed: %s" % r.stderr.decode()[-200:])
        # The image restarts once after its init scripts: wait for two good
        # connections in a row, a second apart.
        deadline, good = time.time() + 90, 0
        while time.time() < deadline and good < 2:
            ok = subprocess.run(["docker", "exec", cls.name, "psql", "-U", "supabase_admin", "-d", "postgres",
                                 "-c", "select 1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
            good = good + 1 if ok else 0
            time.sleep(1)
        mig_dir = os.path.join(REPO_ROOT, "supabase", "migrations")
        sql = STORAGE_STUB
        for n in sorted(os.listdir(mig_dir)):
            if n.endswith(".sql"):
                with open(os.path.join(mig_dir, n), encoding="utf-8") as f:
                    sql += f.read() + "\n"
        rc, out = cls.psql(sql)
        if rc != 0:
            cls.tearDownClass()
            raise AssertionError("migrations failed: %s" % out[-800:])

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["docker", "stop", cls.name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @classmethod
    def psql(cls, sql):
        r = subprocess.run(["docker", "exec", "-i", cls.name, "psql", "-U", "supabase_admin", "-d", "postgres",
                            "-v", "ON_ERROR_STOP=1", "-q", "-At"], input=sql.encode(),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
        return r.returncode, r.stdout.decode("utf-8", "replace")

    def setUp(self):
        from test_backfill import load_backfill
        self.bf = load_backfill()
        rc, out = self.psql(SEED)
        self.assertEqual(rc, 0, out)

    def chats(self):
        rc, out = self.psql("select json_agg(row_to_json(c) order by c.cli_session_id) from (select cli_session_id, "
                            "cwd, repo, git_branch, title, last_model from public.chats) c;")
        self.assertEqual(rc, 0, out)
        return dict((r["cli_session_id"], r) for r in json.loads(out.strip().splitlines()[-1]))

    def sql(self):
        return self.bf.fix_sql([
            fill(A, cwd=TRICKY, git_branch="main", title="#16 O'Brien \\ notes", last_model="claude-opus-5-5"),
            fill(C, cwd="/never", repo="acme/widgets", title="Ticket #7 work", last_model="claude-sonnet-5-5"),
            fill(E, cwd=SCRATCH, git_branch="HEAD", title="Scratch", last_model="claude-haiku-5-5")])

    def test_fills_only_null_columns_of_laptop_chats_and_the_trigger_runs(self):
        before = self.chats()
        rc, out = self.psql(self.sql())
        self.assertEqual(rc, 0, out)
        self.assertIn("fix-16: 3 chats updated", out)
        after = self.chats()
        self.assertEqual(after[A], {"cli_session_id": A, "cwd": TRICKY, "repo": None, "git_branch": "main",
                                    "title": "keep me", "last_model": "claude-opus-5-5"})
        self.assertEqual(after[C], {"cli_session_id": C, "cwd": "/kept", "repo": "acme/widgets", "git_branch": None,
                                    "title": "Ticket #7 work", "last_model": "claude-opus-5"})
        self.assertEqual(after[E]["cwd"], SCRATCH)
        self.assertEqual(after[D], before[D])                      # not a laptop chat
        # Updating title fires chats_chat_tickets_sync (0008).
        rc, out = self.psql("select ct.parsed_from from public.chat_tickets ct join public.chats c on c.id = ct.chat_id "
                            "where c.cli_session_id = '%s';" % C)
        self.assertEqual(out.strip(), "Ticket #7 work")

    def test_a_second_run_aborts_and_changes_nothing(self):
        self.assertEqual(self.psql(self.sql())[0], 0)
        once = self.chats()
        rc, out = self.psql(self.sql())
        self.assertNotEqual(rc, 0)
        self.assertIn("fix-16: expected 3 chats to change, found 0; nothing changed", out)
        self.assertEqual(self.chats(), once)

    def test_a_count_mismatch_rolls_everything_back(self):
        before = self.chats()
        sql = self.sql().replace("v_expected constant integer := 3;", "v_expected constant integer := 4;")
        rc, out = self.psql(sql)
        self.assertNotEqual(rc, 0)
        self.assertIn("found 3; nothing changed", out)
        self.assertEqual(self.chats(), before)
        # A non-laptop chat in the file doesn't match: the guard aborts too.
        sql = self.bf.fix_sql([fill(A, cwd="/x"), fill(D, cwd="/y")])
        rc, out = self.psql(sql)
        self.assertNotEqual(rc, 0)
        self.assertIn("expected 2 chats to change, found 1", out)
        self.assertEqual(self.chats(), before)

    def test_python_model_normalising_matches_the_receivers(self):
        cases = ["Claude-Opus-5-5-20261101", "claude-opus-5-5[1m]", "  claude-sonnet-5 ", "qwen3.5-9b-mlx", "", "   "]
        rc, out = self.psql("select coalesce(private.normalize_model(m), '<null>') from unnest(array[%s]) "
                            "with ordinality as t(m, i) order by i;" % ", ".join(self.bf.sql_literal(c) for c in cases))
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.strip().split("\n"), [self.bf.normalize_model(c) or "<null>" for c in cases])


if __name__ == "__main__":
    unittest.main()
