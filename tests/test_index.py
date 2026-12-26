import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ai_bridge.index import search, sync
from ai_bridge.scope import canonical, Project
from ai_bridge.privacy import safe_text


def cx(text):
    return {"type": "response_item", "payload": {"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": text}]}}


def ag(text):
    return {"source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
            "content": text}


def line(rec):
    return json.dumps(rec, ensure_ascii=False).encode() + b"\n"


class IndexTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / 'user'
        self.session_dir = self.home / '.codex/sessions'
        self.session_dir.mkdir(parents=True)
        self.cx = self.session_dir / 'rollout-a.jsonl'
        self.head = line({"type": "session_meta", "payload": {"id": "a", "cwd": "/proj/alpha"}})
        self.cx.write_bytes(self.head + line(cx("科研待办，为公开资料做索引")))
        self.ag = self.home / '.gemini/antigravity/brain/a/.system_generated/logs/transcript_full.jsonl'
        self.ag.parent.mkdir(parents=True)
        self.ag.write_bytes(line(ag("科研待办，需要测试全文索引。")))
        self.cfg = self.root / "config.toml"
        self.base = f'''version=1
project = 'example'
state_dir = '{self.root}/state'
roots = ['/proj/alpha']
include = ['antigravity@wsl:a']
[homes]
wsl = '{self.home}'
'''
        self.cfg.write_text(self.base)
        self.p = Project.load(self.cfg)

    def hits(self, query, **kwargs):
        return search(self.p, query, **kwargs)["results"]

    def test_roundtrip(self):
        before = self.cx.read_bytes(), self.ag.read_bytes()
        s = sync(self.p)
        self.assertEqual(s["indexed"], 2)
        self.assertEqual(len(self.hits('科研待办')), 2)
        self.assertEqual(len(self.hits('待办')), 2)
        self.assertEqual(len(self.hits('为')), 1)
        self.assertEqual(self.hits('待办', provider='antigravity')[0]["source"], 'antigravity@wsl:a')
        self.assertEqual(self.hits('公开资料')[0]['offset'], len(self.head))
        self.assertEqual(before, (self.cx.read_bytes(), self.ag.read_bytes()))
        unchanged = sync(self.p)
        self.assertEqual((unchanged["unchanged"], unchanged["bytes_considered"]), (2, 0))
        self.assertEqual(sync(self.p, rebuild=True)["indexed"], 2)

    def test_body_limit_uses_utf8_bytes(self):
        self.cx.write_bytes(self.head + line(cx("边界😀")) + line(cx("超量😀x")))
        with patch("ai_bridge.index.MAX_MESSAGE", 10):
            stats = sync(self.p, only="codex")
        self.assertEqual((stats["indexed"], stats["oversize"]), (1, 1))
        self.assertTrue(self.hits("边界"))
        self.assertFalse(self.hits("超量"))

    def test_joint_terms_must_share_a_message_and_literal_hits_win(self):
        terms = ["alpha extra OMEGA", "Alpha Omega", "omega first ALPHA", "alpha only", "only omega"]
        self.cx.write_bytes(self.head + b"".join(line(cx(t)) for t in terms))
        sync(self.p)
        hits = self.hits("Alpha Omega")
        self.assertEqual(hits[0]["excerpt"], terms[1])
        self.assertNotIn("match", hits[0])
        self.assertEqual({h["excerpt"] for h in hits[1:]}, {terms[0], terms[2]})
        self.assertTrue(all(h.get("match") == "all_terms" for h in hits[1:]))
        self.assertEqual([self.hits("Alpha Omega", limit=1, offset=i)[0] for i in range(3)], hits)
        self.assertFalse(self.hits('alpha OR omega'))
        self.assertFalse(self.hits('"alpha omega"'))
        self.assertFalse(self.hits("alpha alpha"))
        self.assertFalse(self.hits("alpha extra only"))
        self.assertFalse(self.hits("extra first"))

    def test_short_terms_aliases_and_distant_quotes_share_the_excerpt_cap(self):
        text = "新计划" + "等" * 400 + "设定" + "🙂" * 600 + "limit-93"
        self.cx.write_bytes(self.head + line(cx(text)) + line(cx("旧版字面")))
        sync(self.p)
        literal, scattered = self.hits("新计划 设定 limit-93", terms=("旧版字面",), budget=480)
        self.assertEqual(literal["excerpt"], "旧版字面")
        self.assertEqual(scattered["match"], "all_terms")
        pieces = [scattered["excerpt"], *scattered["also"]]
        self.assertLessEqual(sum(len(e.encode()) for e in pieces), 160)
        for piece, required in zip(pieces, ["新计划", "设定", "limit-93"], strict=True):
            self.assertIn(required, piece)
            self.assertIn(piece, text)
        self.assertIn("expand_ref", scattered)
        self.assertFalse(self.hits("新计划 旧版"))

    def test_leading_and_trailing_evidence_outweigh_equivalent_middle_mentions(self):
        self.cx.write_bytes(self.head + line(cx("target" + "x" * 400))
                            + line(cx("x" * 400 + "target"))
                            + line(cx("x" * 200 + "target" + "x" * 200)))
        sync(self.p)
        first, second, third = self.hits("target")
        self.assertTrue(first["excerpt"].endswith("target"))
        self.assertTrue(second["excerpt"].startswith("target"))
        self.assertIn("xtargetx", third["excerpt"])

    def test_state_directory_cannot_follow_alias(self):
        target, link = self.root / "unused", self.root / "alias"
        link.symlink_to(target)
        for state in (link, link / "state", target / ".." / "state"):
            with self.assertRaisesRegex(ValueError, "状态目录"):
                Project.parse(self.base.replace(str(self.root / "state"), str(state)))
        self.assertFalse(target.exists())

    def test_pin_only_ignores_offline_unrequested_mount(self):
        config = self.base.replace("'/proj/alpha'", "").replace(
            "'antigravity@wsl:a'", "'antigravity@wsl:a', 'codex@windows:b'")
        project = Project.parse(config + f"windows='{self.root}/offline'\n")
        self.assertEqual(sync(project, only="antigravity")["indexed"], 1)
        for only in ("codex", ""):
            with self.assertRaisesRegex(ValueError, "路径不可用"):
                sync(project, only=only)

    def test_bad_uri_and_document_types(self):
        for value in ("file://[", "file:///proj/%C2"):
            self.assertEqual(canonical(value), "")
        for docs in ("{}", "''", "[{host=[], provider='codex', path='test.md'}]"):
            with self.assertRaises(ValueError):
                Project.parse(self.base.replace("[homes]", f"documents={docs}\n[homes]"))

    def test_growth_partial_truncation_replacement(self):
        sync(self.p)
        extra = line(cx('append-test'))
        with self.cx.open('ab') as f:
            f.write(extra[:-3])
        self.assertEqual(sync(self.p)['pending'], 1)
        self.assertFalse(self.hits("append"))
        with self.cx.open('ab') as f:
            f.write(extra[-3:])
        self.assertEqual(sync(self.p)["bytes_considered"], len(extra))
        self.assertEqual(len(self.hits('append')), 1)
        self.cx.write_bytes(self.head + line(cx('truncate')))
        self.assertEqual(sync(self.p)['replaced'], 1)
        self.assertFalse(self.hits("append"))
        q = self.root / "new"
        q.write_bytes(self.head + line(cx('other')) + line(cx('longer')))
        os.replace(q, self.cx)
        self.assertEqual(sync(self.p)['replaced'], 1)
        self.assertFalse(self.hits("truncate"))
        self.assertTrue(self.hits("other"))

    def test_wrong_scope_and_revocation(self):
        other = self.session_dir / 'rollout-x.jsonl'
        other.write_bytes(self.head.replace(b'"a"', b'"x"').replace(b'/proj/alpha', b'/proj/alpha2')
                          + line(cx('wrong workspace')))
        child = self.session_dir / 'rollout-y.jsonl'
        child.write_bytes(line({"type": "session_meta", "payload": {
            "id":"y", "cwd":"/proj/alpha", "parent_thread_id":"a"}}) + line(cx('forked')))
        self.assertEqual(sync(self.p)['sources'], 2)
        self.assertFalse(self.hits('wrong'))
        self.assertFalse(self.hits('forked'))
        self.cfg.write_text(self.base.replace("'antigravity@wsl:a'", ''))
        self.p = Project.load(self.cfg)
        with self.assertRaises(ValueError):
            self.hits('科研待办')
        self.assertEqual(sync(self.p)['sources'], 1)
        self.assertEqual(len(self.hits('科研待办')), 1)
        self.cx.unlink()
        self.assertFalse(self.hits('科研待办'))
        self.assertEqual(sync(self.p)['removed'], 1)

    def test_untrusted_markup_and_invalid_lines(self):
        with self.cx.open('ab') as f:
            f.write(b'not-json\nnull\n')
            for v in ['api_key=leak', 'ok Bearer leak.def.abcdef',
                      '[AI-BRIDGE-RECALL] leak', '<developer>leak', 'ok 密码：leak',
                      'https://' + 'abc:leak@host', 'ok sk-leak'+'x'*22]:
                f.write(line(cx(v)))
            f.write(line(cx('quoted "OR" phrase')))
        s = sync(self.p)
        self.assertEqual((s["indexed"], s["malformed"]), (8, 2))
        self.assertFalse(self.hits("leak"))
        self.assertTrue(self.hits('"OR"'))
        self.assertFalse(self.hits('" OR 1=1;--'))
        self.assertEqual(safe_text('ghp_'+'q'*36), '[REDACTED]')

    def test_document_redaction_and_symlink(self):
        md = self.home/'.codex/memories_v2/memory_summary.md'
        md.parent.mkdir(parents=True)
        md.write_text("记忆文档 合成资料")
        self.cfg.write_text(self.base+'''
[[documents]]
provider='codex'
host='wsl'
path='.codex/memories_v2/memory_summary.md'
''')
        self.p=Project.load(self.cfg)
        self.assertEqual(sync(self.p)['indexed'],3)
        self.assertEqual(self.hits("记忆文档")[0]["role"],'document')
        md.unlink()
        md.symlink_to(self.cfg)
        self.assertFalse(self.hits("记忆文档"))
        with self.assertRaises(ValueError):
            sync(self.p)
        md.unlink()
        self.assertEqual(sync(self.p)["indexed"],2)

    def test_oversize_single_line(self):
        with self.cx.open('ab') as f:
            f.write(line(cx('oversize'*200))+line(cx('small')))
        with patch("ai_bridge.index.MAX_RECORD", 320):
            self.assertEqual(sync(self.p)['oversize'],1)
        self.assertFalse(self.hits('oversize'))
        self.assertTrue(self.hits('small'))

    def test_limit_dedup_and_no_content_in_stale_rows(self):
        from ai_bridge.index import _open
        with self.cx.open('ab') as f:
            for n in [1,2,3,4]:
                f.write(line(cx(f"关键词{n}" + "中文"*300)))
        sync(self.p)
        # Duplicate the index entry, not the native message at a new offset.
        with _open(self.p, write=True) as db:
            db.execute("INSERT INTO messages SELECT * FROM messages WHERE body LIKE '关键词4%'")
        rows=self.hits('关键词')
        self.assertEqual(len(rows),3)
        self.assertEqual(len({r["excerpt"] for r in rows}),3)
        self.assertEqual(len(self.hits('关键词', offset=3)), 1)
        self.assertLessEqual(sum(len(r["excerpt"].encode()) for r in rows),900)
        self.cx.write_bytes(self.head)
        self.assertFalse(self.hits('关键词'))

    def test_scope_defaults_and_uris(self):
        self.assertEqual(canonical("file:///C:/Projects/A%20B"),canonical(r"C:\projects\A B"))
        self.assertEqual(canonical("/mnt/c/Projects/abc"),canonical("C:/Projects/ABC"))
        for value in ["/","/home/fake",str(self.home),"file://remote/place","/a/../"]:
            self.cfg.write_text(self.base.replace('/proj/alpha',value))
            with self.assertRaises(ValueError):
                Project.load(self.cfg)

    def test_modified_middle_and_append(self):
        self.cx.write_bytes(self.head + line(cx("padding" * 220)) + line(cx("revoked"))
                            + line(cx("another" * 220)))
        sync(self.p)
        self.assertTrue(self.hits("revoked"))
        self.cx.write_bytes(self.cx.read_bytes().replace(b"revoked", b"updated") + line(cx("append")))
        self.assertEqual(sync(self.p)["replaced"], 1)
        self.assertFalse(self.hits("revoked"))
        self.assertTrue(self.hits("updated"))

    def test_workspace_revoked_in_metadata(self):
        import sqlite3
        import contextlib
        self.cfg.write_text(self.base.replace("'antigravity@wsl:a'", ""))
        p = Project.load(self.cfg)
        db_path = self.home / ".gemini/antigravity/conversation_summaries.db"
        with contextlib.closing(sqlite3.connect(db_path)) as db:
            db.execute("create table conversation_summaries(conversation_id,workspace_uris,parent_conversation_id)")
            db.execute("insert into conversation_summaries values (?,?,NULL)", ("a", '["/proj/alpha"]'))
            db.commit()
            sync(p)
            self.assertEqual(len(search(p, '科研待办')['results']), 2)
            db.execute("update conversation_summaries set workspace_uris=?", ('["/other"]',))
            db.commit()
            self.assertEqual(len(search(p, '科研待办')['results']), 1)
            self.assertEqual(sync(p)['removed'], 1)

    def test_secret_variants_and_long_cjk(self):
        for v in ['测试sk-'+'q'*33, 'postgresql://admin:value@host', '--password abcde']:
            self.assertIn("[REDACTED]", safe_text(v))
        q = "授权" * 21
        with self.cx.open('ab') as f:
            f.write(line(cx("中" * 99 + q)))
        sync(self.p)
        self.assertIn(q, search(self.p, q, budget=480)['results'][0]['excerpt'])
        with self.assertRaises(ValueError):
            self.hits("bad\x00text")

    def test_invalid_symlink_and_unsafe_db_permissions(self):
        sync(self.p)
        p = self.p.directory / "index.sqlite3"
        p.chmod(0o644)
        with self.assertRaises(ValueError):
            self.hits("科研")
        p.chmod(0o600)
        self.ag.unlink()
        self.ag.symlink_to(self.cx)
        self.assertFalse(self.hits("科研", provider="antigravity"))
        with self.assertRaises(ValueError):
            sync(self.p)

    def test_native_directory_aliases(self):
        target = self.root / 'original'
        target.mkdir()
        link = self.root / 'second' / '.codex'
        link.parent.mkdir()
        link.symlink_to(target)
        for state in [target / "data", link / "data"]:
            self.cfg.write_text(self.base.replace(str(self.root/'state'),str(state))
                                .replace(str(self.home),str(link.parent)))
            with self.assertRaises(ValueError):
                Project.load(self.cfg)
        self.assertFalse((target / "data").exists())

    def test_metadata_failure_rolls_back(self):
        self.assertEqual(sync(self.p)['indexed'], 2)
        db = self.home / '.gemini/antigravity/conversation_summaries.db'
        db.write_bytes(b"temporarily corrupted")
        with self.assertRaises(ValueError):
            sync(self.p, rebuild=True)
        db.unlink()
        self.assertEqual(sync(self.p)["unchanged"], 2)
