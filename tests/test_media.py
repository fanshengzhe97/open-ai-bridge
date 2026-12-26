"""Tests for on-demand image attachment references and lazy media caching."""
import base64
import hashlib
import json
import os
from pathlib import Path
import stat
import unittest

from ai_bridge import media
from tests import test_bridge, test_handoff
from tests.test_automatic import decoded


# Minimal valid 1x1 PNG
_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)
_PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(_PNG_BYTES).decode("ascii")
_PNG_SHA256 = hashlib.sha256(_PNG_BYTES).hexdigest()


class MediaAttachmentTests(unittest.TestCase):
    def setUp(self):
        self.h = h = test_handoff.HandoffTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.f = h.f
        self.f.link()
        self.f.cli("bind", "--history", actor=self.f.a)
        self.f.cli("bind", "--history", actor=self.f.c)

    def _ag_upload(self, name: str, data: bytes = _PNG_BYTES) -> Path:
        up = self.f.home / ".gemini" / "antigravity" / "brain" / self.f.aid / ".user_uploaded"
        up.mkdir(parents=True, exist_ok=True)
        path = up / name
        path.write_bytes(data)
        return path

    def _codex_image_turn(self, text: str, image_url: str, answer: str = "looked at image"):
        content = []
        kinds = []
        meta_items = []
        if text:
            content.append({"type": "input_text", "text": text})
            kinds.append("user.text")
            meta_items.append({"provenance": {"type": "user"}})
        content.append({"type": "input_image", "image_url": image_url})
        kinds.append("user.image")
        meta_items.append({"provenance": {"type": "user"}})
        tid = f"t-img-{self.f.step}"
        self.f.step += 1
        self.f.cx("event_msg", type="task_started", turn_id=tid)
        self.f.cx("response_item", type="message", role="user", content=content,
                  internal_chat_message_metadata_passthrough={
                      "turn_id": tid,
                      "content_item_kinds": kinds,
                      "content_item_metadata": meta_items,
                  })
        self.f.cx("response_item", type="message", role="assistant", phase="final_answer",
                  content=[{"type": "output_text", "text": answer}],
                  internal_chat_message_metadata_passthrough={"turn_id": tid})
        self.f.cx("event_msg", type="task_complete", turn_id=tid)

    def test_antigravity_media_sync_and_zero_copy_expand(self):
        img = self._ag_upload("loss_curve.png")
        self.f.ag("question", "看下这条训练曲线", media=[{"mime_type": "image/png", "uri": str(img)}])
        self.f.ag("reply", "曲线收敛正常。")

        pulled = decoded(self.h.chat("#tb 看下", "codex"))
        self.assertEqual(pulled["status"], "ok")
        req = pulled["turns"][-1]["request"]
        self.assertEqual(req["text"], "看下这条训练曲线")
        self.assertEqual(len(req["media"]), 1)
        mref = req["media"][0]["media_ref"]
        self.assertTrue(mref.startswith("bma1."))
        self.assertNotIn(str(img), json.dumps(pulled, ensure_ascii=False))

        expanded = self.f.cli("expand", mref, actor=self.f.c)
        self.assertEqual(expanded["status"], "ok")
        self.assertFalse(expanded["cached"])
        self.assertEqual(expanded["path"], str(img.resolve()))
        self.assertEqual(expanded["sha256"], _PNG_SHA256)
        self.assertEqual(expanded["bytes"], len(_PNG_BYTES))

    def test_antigravity_image_only_prompt_not_dropped(self):
        img = self._ag_upload("only_pic.png")
        self.f.ag("question", "", media=[{"mime_type": "image/png", "uri": str(img)}])
        self.f.ag("reply", "看到了这张图。")

        pulled = decoded(self.h.chat("#tb 看下", "codex"))
        req = pulled["turns"][-1]["request"]
        self.assertEqual(req["text"], "[用户通过图片提问]")
        self.assertEqual(len(req["media"]), 1)
        expanded = self.f.cli("expand", req["media"][0]["media_ref"], actor=self.f.c)
        self.assertEqual(expanded["status"], "ok")
        self.assertEqual(expanded["sha256"], _PNG_SHA256)

    def test_codex_data_url_image_sync_display_and_lazy_cache_expand(self):
        self._codex_image_turn("排查这个报错截图", _PNG_DATA_URL, answer="这是过滤逻辑问题。")
        raw_out = self.h.chat("#tb 看下", "antigravity")
        rendered = raw_out["injectSteps"][0]["userMessage"]
        self.assertIn("图片 │ [1] image/png · media_ref=bmc1.", rendered)
        # Base64 blob must NEVER be injected into the prompt
        self.assertNotIn("data:image/png;base64", rendered)

        rec = self.f.cli("recover", "peer", "--turns", "2", actor=self.f.a)
        mref = rec["turns"][-1]["request"]["media"][0]["media_ref"]
        # Cache dir does not exist before expand
        cache_dir = self.f.home / ".ai-shared" / "data" / "media_cache"
        self.assertFalse(cache_dir.exists())

        expanded = self.f.cli("expand", mref, actor=self.f.a)
        self.assertEqual(expanded["status"], "ok")
        self.assertTrue(expanded["cached"])
        self.assertEqual(expanded["sha256"], _PNG_SHA256)
        cached_path = Path(expanded["path"])
        self.assertEqual(cached_path.parent, cache_dir)
        self.assertTrue(cached_path.is_file())
        self.assertEqual(cached_path.read_bytes(), _PNG_BYTES)
        self.assertEqual(stat.S_IMODE(cached_path.stat().st_mode), 0o600)

        # Expired cache entry (>72h) gets opportunistically GC'd on next write
        stale = cache_dir / "old_stale.png"
        stale.write_bytes(_PNG_BYTES)
        old_ts = os.path.getmtime(stale) - (media.CACHE_TTL_S + 3600)
        os.utime(stale, (old_ts, old_ts))
        self.f.cli("expand", mref, actor=self.f.a)
        self.assertFalse(stale.exists())

    def test_codex_image_only_prompt_supported(self):
        self._codex_image_turn("", _PNG_DATA_URL, answer="纯图提问已分析。")
        rec = self.f.cli("recover", "peer", "--turns", "2", actor=self.f.a)
        req = rec["turns"][-1]["request"]
        self.assertEqual(req["text"], "[用户通过图片提问]")
        self.assertEqual(len(req["media"]), 1)
        expanded = self.f.cli("expand", req["media"][0]["media_ref"], actor=self.f.a)
        self.assertEqual(expanded["status"], "ok")
        self.assertEqual(expanded["sha256"], _PNG_SHA256)

    def test_index_search_returns_xm_media_ref_and_expands(self):
        img = self._ag_upload("ablation_plot.png")
        self.f.ag("question", "唯一关键词消融图XYZ", media=[{"mime_type": "image/png", "uri": str(img)}])
        self.f.ag("reply", "消融实验图已确认。")

        res = self.f.cli("search", "唯一关键词消融图XYZ", actor=self.f.c)
        self.assertTrue(res["results"])
        hit = res["results"][0]
        self.assertIn("media", hit)
        xmref = hit["media"][0]["media_ref"]
        self.assertTrue(xmref.startswith("xm"))

        expanded = self.f.cli("expand", xmref, actor=self.f.c)
        self.assertEqual(expanded["result"]["status"], "ok")
        self.assertEqual(expanded["result"]["sha256"], _PNG_SHA256)
        self.assertFalse(expanded["result"]["cached"])

    def test_security_boundaries_missing_symlink_outside_magic_and_independent(self):
        # 1. Independent turn with image excluded
        img_priv = self._ag_upload("priv.png")
        self.f.ag("question", "【独立】私密截图XYZ", media=[{"mime_type": "image/png", "uri": str(img_priv)}])
        self.f.ag("reply", "私密分析")
        self.assertEqual(decoded(self.h.chat("#tb 看下", "codex"))["status"], "empty")
        res = self.f.cli("search", "私密截图XYZ", actor=self.f.c)
        for h in res.get("results", []):
            self.assertNotIn("media", h)

        # 2. Missing image file returns status="missing" gracefully
        img_gone = self._ag_upload("gone.png")
        self.f.ag("question", "将被删除的图", media=[{"mime_type": "image/png", "uri": str(img_gone)}])
        self.f.ag("reply", "收到")
        rec = self.f.cli("recover", "peer", "--turns", "2", actor=self.f.c)
        mref_gone = rec["turns"][-1]["request"]["media"][0]["media_ref"]
        img_gone.unlink()
        out_missing = self.f.cli("expand", mref_gone, actor=self.f.c)
        self.assertEqual(out_missing["status"], "missing")

        # 3. Symlink file rejected
        target_file = self._ag_upload("real.png")
        sym_file = target_file.with_name("sym.png")
        os.symlink(str(target_file), str(sym_file))
        self.f.ag("question", "符号链接图", media=[{"mime_type": "image/png", "uri": str(sym_file)}])
        self.f.ag("reply", "收到")
        rec = self.f.cli("recover", "peer", "--turns", "2", actor=self.f.c)
        mref_sym = rec["turns"][-1]["request"]["media"][0]["media_ref"]
        with self.assertRaises(ValueError):
            self.f.cli("expand", mref_sym, actor=self.f.c)

        # 4. File outside allowed roots rejected
        outside = self.f.home / "outside_secret.png"
        outside.write_bytes(_PNG_BYTES)
        self.f.ag("question", "越权路径图", media=[{"mime_type": "image/png", "uri": str(outside)}])
        self.f.ag("reply", "收到")
        rec = self.f.cli("recover", "peer", "--turns", "2", actor=self.f.c)
        mref_out = rec["turns"][-1]["request"]["media"][0]["media_ref"]
        with self.assertRaises(ValueError):
            self.f.cli("expand", mref_out, actor=self.f.c)

        # 5. Fake magic bytes rejected
        bad_data = "data:image/png;base64," + base64.b64encode(b"NOT_A_PNG_HEADER").decode("ascii")
        self._codex_image_turn("伪造魔数图", bad_data)
        rec_c = self.f.cli("recover", "peer", "--turns", "2", actor=self.f.a)
        mref_bad = rec_c["turns"][-1]["request"]["media"][0]["media_ref"]
        with self.assertRaises(ValueError):
            self.f.cli("expand", mref_bad, actor=self.f.a)

        # 6. --tail rejected on media ref
        with self.assertRaises(ValueError):
            self.f.cli("expand", "--tail", mref_bad, actor=self.f.a)

    def test_index_sync_rebuild_clears_stale_media_meta(self):
        img = self._ag_upload("rebuild_plot.png")
        self.f.ag("question", "重建索引图文XYZ", media=[{"mime_type": "image/png", "uri": str(img)}])
        self.f.ag("reply", "已记录。")
        res1 = self.f.cli("search", "重建索引图文XYZ", actor=self.f.c)
        self.assertTrue(res1["results"] and res1["results"][0].get("media"))
        # Rebuild index cleanly without stale duplicate/phantom media_meta rows
        self.f.cli("project", "sync", "--rebuild", actor=self.f.c)
        res2 = self.f.cli("search", "重建索引图文XYZ", actor=self.f.c)
        self.assertTrue(res2["results"] and len(res2["results"][0].get("media", [])) == 1)
        exp = self.f.cli("expand", res2["results"][0]["media"][0]["media_ref"], actor=self.f.c)
        self.assertEqual(exp["result"]["status"], "ok")

    def test_replaced_image_after_rebuild_invalidates_old_xm_ref(self):
        img1 = self._ag_upload("orig_img.png")
        img2 = self._ag_upload("new_img.png", _PNG_BYTES + b"replaced-bytes")
        key = "替换图片失效核验XYZ"
        self.f.ag("question", key, media=[{"mime_type": "image/png", "uri": str(img1)}])
        self.f.ag("reply", "已记录。")
        ref1 = self.f.cli("search", key, actor=self.f.c)["results"][0]["media"][0]["media_ref"]
        exp1 = self.f.cli("expand", ref1, actor=self.f.c)["result"]
        self.assertEqual(exp1["sha256"], _PNG_SHA256)

        # Replace URI in transcript and rebuild index -> ref must change and old ref must fail!
        self.f.apath.write_bytes(self.f.apath.read_bytes().replace(str(img1).encode(), str(img2).encode()))
        self.f.cli("project", "sync", "--rebuild", actor=self.f.c)
        ref2 = self.f.cli("search", key, actor=self.f.c)["results"][0]["media"][0]["media_ref"]
        self.assertNotEqual(ref1, ref2)
        with self.assertRaises(ValueError):
            self.f.cli("expand", ref1, actor=self.f.c)
        exp2 = self.f.cli("expand", ref2, actor=self.f.c)["result"]
        self.assertEqual(exp2["status"], "ok")
        self.assertEqual(Path(exp2["path"]).name, "new_img.png")
        self.assertNotEqual(exp2["sha256"], exp1["sha256"])

        # Removing image completely and rebuilding clears media metadata
        rows = [json.loads(ln) for ln in self.f.apath.read_text(encoding="utf-8").splitlines()]
        for r in rows:
            r.pop("media", None)
        self.f.apath.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        self.f.cli("project", "sync", "--rebuild", actor=self.f.c)
        self.assertNotIn("media", self.f.cli("search", key, actor=self.f.c)["results"][0])

    def test_authorized_bookmark_media_expands_and_revocation_blocks(self):
        from ai_bridge import index
        from tests import test_bookmarks as books
        bh = books.BookmarkTests()
        self.addCleanup(bh.doCleanups)
        bh.setUp()
        pic = bh.log.parents[2] / ".user_uploaded" / "book_pic.png"
        pic.parent.mkdir(parents=True, exist_ok=True)
        pic.write_bytes(_PNG_BYTES)
        bh.rows[3]["media"] = [{"mime_type": "image/png", "uri": str(pic)}]
        bh.write()
        prof = bh.grant(*bh.refs())
        hit = index.search(prof, "second proof", refresh=True)["results"][0]
        self.assertTrue(hit.get("media"))
        mref = hit["media"][0]["media_ref"]
        expanded = index.expand_media(prof, mref)["result"]
        self.assertEqual(expanded["status"], "ok")
        self.assertTrue(expanded.get("bookmark"))
        self.assertEqual(expanded["sha256"], _PNG_SHA256)

        # Tampering the attachment after indexing invalidates the ref
        pic2 = bh.log.parents[2] / ".user_uploaded" / "other_pic.png"
        pic2.write_bytes(_PNG_BYTES + b"tampered")
        bh.rows[3]["media"] = [{"mime_type": "image/png", "uri": str(pic2)}]
        bh.write()
        with self.assertRaises(ValueError):
            index.expand_media(prof, mref)

    def test_bookmark_does_not_inherit_newly_added_or_replaced_attachments(self):
        from ai_bridge import index
        from tests import test_bookmarks as books

        # Case 1: text-only bookmark later gains an image -> text remains allowed, image NOT granted
        bh1 = books.BookmarkTests()
        self.addCleanup(bh1.doCleanups)
        bh1.setUp()
        root1 = bh1.log.parents[2] / ".user_uploaded"
        root1.mkdir(parents=True, exist_ok=True)
        img_b = root1 / "added_later.png"
        img_b.write_bytes(_PNG_BYTES + b"B")
        pin1 = bh1.refs()[1]
        prof1 = bh1.grant(pin1)
        bh1.rows[3]["media"] = [{"mime_type": "image/png", "uri": str(img_b)}]
        bh1.write()
        for rebuild in (False, True):
            if rebuild:
                index.sync(prof1, rebuild=True)
            res = index.search(prof1, "second proof", refresh=not rebuild)["results"]
            self.assertEqual(len(res), 1)
            self.assertNotIn("media", res[0])

        # Case 2: image-bearing bookmark replaces image A with image B -> old grant invalidated
        bh2 = books.BookmarkTests()
        self.addCleanup(bh2.doCleanups)
        bh2.setUp()
        root2 = bh2.log.parents[2] / ".user_uploaded"
        root2.mkdir(parents=True, exist_ok=True)
        img_a = root2 / "imgA.png"
        img_z = root2 / "imgB.png"
        img_a.write_bytes(_PNG_BYTES)
        img_z.write_bytes(_PNG_BYTES + b"Z")
        bh2.rows[3]["media"] = [{"mime_type": "image/png", "uri": str(img_a)}]
        bh2.write()
        pin2 = bh2.refs()[1]
        prof2 = bh2.grant(pin2)
        old_hit = index.search(prof2, "second proof", refresh=True)["results"][0]
        old_mref = old_hit["media"][0]["media_ref"]
        bh2.rows[3]["media"] = [{"mime_type": "image/png", "uri": str(img_z)}]
        bh2.write()
        self.assertEqual(index.search(prof2, "second proof", refresh=True)["results"], [])
        index.sync(prof2, rebuild=True)
        self.assertEqual(index.search(prof2, "second proof", refresh=False)["results"], [])
        with self.assertRaises(ValueError):
            index.expand_media(prof2, old_mref)

    def test_inline_cache_same_size_corruption_is_detected_and_repaired(self):
        self._codex_image_turn("InlineCacheCorruptXYZ", _PNG_DATA_URL)
        bm = self.f.cli("recover", "peer", "--turns", "2", actor=self.f.a)["turns"][-1]["request"]["media"][0]["media_ref"]
        xm = self.f.cli("search", "InlineCacheCorruptXYZ", actor=self.f.a)["results"][0]["media"][0]["media_ref"]
        first = self.f.cli("expand", bm, actor=self.f.a)
        cache_file = Path(first["path"])
        # Corrupt with exact same byte length
        cache_file.write_bytes(b"X" * len(_PNG_BYTES))
        for ref in (xm, bm):
            out = self.f.cli("expand", ref, actor=self.f.a)
            item = out.get("result", out)
            self.assertEqual(item["status"], "ok")
            self.assertEqual(item["sha256"], _PNG_SHA256)
            self.assertEqual(Path(item["path"]).read_bytes(), _PNG_BYTES)

    def test_same_uri_file_overwrite_invalidates_old_xm_and_bm_refs(self):
        img = self._ag_upload("same_uri_demo.png")
        key = "同路径换图核验XYZ"
        self.f.ag("question", key, media=[{"mime_type": "image/png", "uri": str(img)}])
        self.f.ag("reply", "已收到")

        xm1 = self.f.cli("search", key, actor=self.f.c)["results"][0]["media"][0]["media_ref"]
        bm1 = self.f.cli("recover", "peer", "--turns", "2", actor=self.f.c)["turns"][-1]["request"]["media"][0]["media_ref"]
        self.assertEqual(self.f.cli("expand", xm1, actor=self.f.c)["result"]["sha256"], _PNG_SHA256)
        self.assertEqual(self.f.cli("expand", bm1, actor=self.f.c)["sha256"], _PNG_SHA256)

        new_bytes = _PNG_BYTES + b"changed-in-place"
        new_sha = hashlib.sha256(new_bytes).hexdigest()
        img.write_bytes(new_bytes)

        # Even before rebuild, old xm1 and bm1 must reject the mutated bytes
        with self.assertRaises(ValueError):
            self.f.cli("expand", xm1, actor=self.f.c)
        with self.assertRaises(ValueError):
            self.f.cli("expand", bm1, actor=self.f.c)

        # After rebuild, xm2 differs from xm1, xm1 stays rejected, and xm2 opens the new bytes
        self.f.cli("project", "sync", "--rebuild", actor=self.f.c)
        xm2 = self.f.cli("search", key, actor=self.f.c)["results"][0]["media"][0]["media_ref"]
        self.assertNotEqual(xm1, xm2)
        with self.assertRaises(ValueError):
            self.f.cli("expand", xm1, actor=self.f.c)
        exp2 = self.f.cli("expand", xm2, actor=self.f.c)["result"]
        self.assertEqual(exp2["status"], "ok")
        self.assertEqual(exp2["sha256"], new_sha)

    def test_bm_sha_suffix_is_signed_codex_local_image_binds_hash_and_sender_peer_ref_rejected(self):
        # 1. Stripping or forging _<sha16> suffix on bm* ref is cryptographically rejected
        img = self._ag_upload("signed_suffix.png")
        self.f.ag("question", "签名后缀核验", media=[{"mime_type": "image/png", "uri": str(img)}])
        self.f.ag("reply", "收到")
        pulled = decoded(self.h.chat("#tb 看下", "codex"))
        bm_live = pulled["turns"][-1]["request"]["media"][0]["media_ref"]
        self.assertIn("_", bm_live)
        stripped = bm_live.partition("_")[0]
        forged = stripped + "_" + ("0" * 16)
        for tampered in (stripped, forged):
            with self.assertRaises(ValueError):
                self.f.cli("expand", tampered, actor=self.f.c)

        # 2. Sender trying to expand flagless peer sync bm* ref gets clear peer-only error
        with self.assertRaisesRegex(ValueError, "对端"):
            self.f.cli("expand", bm_live, actor=self.f.a)

        # 3. Codex local_image binds content_sha256 in both bm* and xm*
        cx_img = self.f.home / ".codex" / "local_pic.png"
        cx_img.parent.mkdir(parents=True, exist_ok=True)
        cx_img.write_bytes(_PNG_BYTES)
        tid = f"t-limg-{self.f.step}"
        self.f.step += 1
        self.f.cx("event_msg", type="task_started", turn_id=tid)
        self.f.cx(
            "response_item", type="message", role="user",
            content=[
                {"type": "input_text", "text": "CodexLocalImgHashXYZ"},
                {"type": "local_image", "path": str(cx_img)},
            ],
            internal_chat_message_metadata_passthrough={
                "turn_id": tid,
                "content_item_kinds": ["user.text", "local_image"],
                "content_item_metadata": [{"provenance": {"type": "user"}}, {"provenance": {"type": "user"}}],
            },
        )
        self.f.cx(
            "response_item", type="message", role="assistant", phase="final_answer",
            content=[{"type": "output_text", "text": "已查看本地图片。"}],
            internal_chat_message_metadata_passthrough={"turn_id": tid},
        )
        self.f.cx("event_msg", type="task_complete", turn_id=tid)

        cx_bm = self.f.cli("recover", "peer", "--turns", "2", actor=self.f.a)["turns"][-1]["request"]["media"][0]["media_ref"]
        cx_xm = self.f.cli("search", "CodexLocalImgHashXYZ", actor=self.f.a)["results"][0]["media"][0]["media_ref"]
        self.assertIn("_", cx_bm)
        self.assertEqual(self.f.cli("expand", cx_bm, actor=self.f.a)["sha256"], _PNG_SHA256)
        self.assertEqual(self.f.cli("expand", cx_xm, actor=self.f.a)["result"]["sha256"], _PNG_SHA256)

        cx_img.write_bytes(_PNG_BYTES + b"codex-mutated")
        with self.assertRaises(ValueError):
            self.f.cli("expand", cx_bm, actor=self.f.a)
        with self.assertRaises(ValueError):
            self.f.cli("expand", cx_xm, actor=self.f.a)

    def test_bookmark_same_uri_overwrite_revokes_grant_across_append_and_rebuild(self):
        from ai_bridge import index
        from tests import test_bookmarks as books

        bh = books.BookmarkTests()
        self.addCleanup(bh.doCleanups)
        bh.setUp()
        pic = bh.log.parents[2] / ".user_uploaded" / "same_uri_book.png"
        pic.parent.mkdir(parents=True, exist_ok=True)
        # Same length (or different bytes) PNGs at the exact same URI
        red_bytes = _PNG_BYTES + b"RED0"
        blue_bytes = _PNG_BYTES + b"BLUE"
        self.assertEqual(len(red_bytes), len(blue_bytes))
        red_sha = hashlib.sha256(red_bytes).hexdigest()
        pic.write_bytes(red_bytes)
        bh.rows[3]["media"] = [{"mime_type": "image/png", "uri": str(pic)}]
        bh.write()

        pin = bh.refs()[1]
        prof = bh.grant(pin)
        hit0 = index.search(prof, "second proof", refresh=True)["results"][0]
        mref0 = hit0["media"][0]["media_ref"]
        exp0 = index.expand_media(prof, mref0)["result"]
        self.assertEqual(exp0["status"], "ok")
        self.assertEqual(exp0["sha256"], red_sha)

        # Overwrite same URI in place with blue PNG
        pic.write_bytes(blue_bytes)
        with self.assertRaises(ValueError):
            index.expand_media(prof, mref0)

        # Append an unrelated message so the log grows & refresh runs -> bookmark MUST NOT re-authorize blue PNG!
        bh.rows.append({
            "step_index": len(bh.rows),
            "source": "USER",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-20T09:05:00Z",
            "user_response": "unrelated trailing message",
        })
        bh.write()
        after_refresh = index.search(prof, "second proof", refresh=True)
        self.assertEqual(after_refresh["results"], [])
        self.assertGreaterEqual(after_refresh.get("inactive_bookmarks", 0) + after_refresh.get("unindexed_bookmarks", 0), 1)
        with self.assertRaises(ValueError):
            index.expand_media(prof, mref0)

        # Rebuild also must NOT re-authorize the replaced image
        index.sync(prof, rebuild=True)
        self.assertEqual(index.search(prof, "second proof", refresh=False)["results"], [])
        with self.assertRaises(ValueError):
            index.expand_media(prof, mref0)

    def test_whole_session_media_late_arrival_and_same_uri_overwrite_recover_on_normal_refresh(self):
        img = self.f.home / ".gemini" / "antigravity" / "brain" / self.f.aid / ".user_uploaded" / "late_arrive.png"
        img.parent.mkdir(parents=True, exist_ok=True)
        key = "整会话图片晚到与覆写XYZ"
        self.f.ag("question", key, media=[{"mime_type": "image/png", "uri": str(img)}])
        self.f.ag("reply", "已记录")

        # 1. File does not exist yet -> missing on expand
        xm1 = self.f.cli("search", key, actor=self.f.c)["results"][0]["media"][0]["media_ref"]
        self.assertEqual(self.f.cli("expand", xm1, actor=self.f.c)["result"]["status"], "missing")

        # 2. File arrives on disk -> old xm1 rejects, normal search refresh (NO --rebuild) mints valid xm2
        v1 = _PNG_BYTES + b"arrived-v1"
        sha_v1 = hashlib.sha256(v1).hexdigest()
        img.write_bytes(v1)
        with self.assertRaises(ValueError):
            self.f.cli("expand", xm1, actor=self.f.c)
        xm2 = self.f.cli("search", key, actor=self.f.c)["results"][0]["media"][0]["media_ref"]
        self.assertNotEqual(xm1, xm2)
        exp2 = self.f.cli("expand", xm2, actor=self.f.c)["result"]
        self.assertEqual(exp2["status"], "ok")
        self.assertEqual(exp2["sha256"], sha_v1)

        # 3. File replaced in place at same URI -> old xm2 rejects, normal search refresh mints valid xm3
        v2 = _PNG_BYTES + b"replaced-v2"
        sha_v2 = hashlib.sha256(v2).hexdigest()
        img.write_bytes(v2)
        with self.assertRaises(ValueError):
            self.f.cli("expand", xm2, actor=self.f.c)
        xm3 = self.f.cli("search", key, actor=self.f.c)["results"][0]["media"][0]["media_ref"]
        self.assertNotEqual(xm2, xm3)
        exp3 = self.f.cli("expand", xm3, actor=self.f.c)["result"]
        self.assertEqual(exp3["status"], "ok")
        self.assertEqual(exp3["sha256"], sha_v2)

    def test_upgrade_from_bookmarks_v1_blocks_stale_search_and_direct_expand_without_rebuilding_sessions(self):
        from contextlib import closing
        import sqlite3
        from ai_bridge import index
        from tests import test_bookmarks as books

        bh = books.BookmarkTests()
        self.addCleanup(bh.doCleanups)
        bh.setUp()
        pic = bh.log.parents[2] / ".user_uploaded" / "upgrade_pic.png"
        pic.parent.mkdir(parents=True, exist_ok=True)
        red_bytes = _PNG_BYTES + b"RED1"
        blue_bytes = _PNG_BYTES + b"BLUE"
        pic.write_bytes(red_bytes)
        bh.rows[3]["media"] = [{"mime_type": "image/png", "uri": str(pic)}]
        bh.write()

        # Also add an ordinary project-owned session to confirm it is NOT rebuilt on upgrade refresh
        ord_dir = bh.home / ".gemini/antigravity/brain/ord1/.system_generated/logs"
        ord_dir.mkdir(parents=True)
        ord_log = ord_dir / "transcript_full.jsonl"
        ord_rows = [
            books.step(0, "ordinary session question alpha", type="USER_INPUT", source="USER_EXPLICIT"),
            books.step(1, "ordinary session answer alpha"),
        ]
        ord_log.write_text("".join(json.dumps(r) + "\n" for r in ord_rows), encoding="utf-8")
        bh.update(
            "INSERT INTO conversation_summaries VALUES ('ord1','proj-alpha',?,2,'CASCADE_RUN_STATUS_IDLE',0,0,0,NULL)",
            (json.dumps([bh.alpha.as_uri()]),),
        )

        pin = bh.refs()[1]
        prof = bh.grant(pin)
        hit0 = index.search(prof, "second proof", refresh=True)["results"][0]
        old_xm = hit0["media"][0]["media_ref"]
        self.assertTrue(index.search(prof, "ordinary session answer alpha", refresh=False)["results"])

        # Simulate a 1.8.3 on-disk DB: replace image in place AND downgrade bookmark guard to bookmarks-v1:
        pic.write_bytes(blue_bytes)
        db_path = prof.directory / "index.sqlite3"
        with closing(sqlite3.connect(db_path)) as db, db:
            ord_rowid_before = db.execute("SELECT rowid FROM messages WHERE body LIKE '%ordinary session answer alpha%'").fetchone()[0]
            db.execute("UPDATE files SET guard = replace(guard, 'bookmarks-v2:', 'bookmarks-v1:') WHERE guard LIKE 'bookmarks-v2:%'")

        # 1. BEFORE any refresh/rebuild: cached search returns [] AND direct expand_media raises ValueError
        cached = index.search(prof, "second proof", refresh=False)
        self.assertEqual(cached["results"], [])
        self.assertGreaterEqual(cached.get("unindexed_bookmarks", 0), 1)
        with self.assertRaises(ValueError):
            index.expand_media(prof, old_xm)

        # 2. Normal refresh removes poisoned bookmark WITHOUT rebuilding ordinary session
        refreshed = index.search(prof, "second proof", refresh=True)
        self.assertEqual(refreshed["results"], [])
        with self.assertRaises(ValueError):
            index.expand_media(prof, old_xm)
        with closing(sqlite3.connect(db_path)) as db:
            ord_rowid_after = db.execute("SELECT rowid FROM messages WHERE body LIKE '%ordinary session answer alpha%'").fetchone()[0]
        self.assertEqual(ord_rowid_before, ord_rowid_after)
        self.assertTrue(index.search(prof, "ordinary session answer alpha", refresh=False)["results"])

        # 3. Current v2 bookmark whose image is overwritten in place WITHOUT log growth is also dropped on refresh search
        bh2 = books.BookmarkTests()
        self.addCleanup(bh2.doCleanups)
        bh2.setUp()
        pic2 = bh2.log.parents[2] / ".user_uploaded" / "inplace_v2.png"
        pic2.parent.mkdir(parents=True, exist_ok=True)
        pic2.write_bytes(red_bytes)
        bh2.rows[3]["media"] = [{"mime_type": "image/png", "uri": str(pic2)}]
        bh2.write()
        prof2 = bh2.grant(bh2.refs()[1])
        hit2 = index.search(prof2, "second proof", refresh=True)["results"][0]
        self.assertTrue(hit2.get("media"))
        # Overwrite image in place WITHOUT modifying bh2.log
        pic2.write_bytes(blue_bytes)
        after_inplace = index.search(prof2, "second proof", refresh=True)
        self.assertEqual(after_inplace["results"], [])

    def test_hot_text_only_search_skips_unrelated_media_reads_and_deduplicates_hit_reads(self):
        from unittest.mock import patch

        big_png = _PNG_BYTES + (b"\x00" * (4 * 1024 * 1024 - len(_PNG_BYTES)))
        shared_img = self._ag_upload("shared_4mib.png", big_png)
        for i in range(12):
            img_i = shared_img if i < 6 else self._ag_upload(f"img_{i}.png", big_png)
            self.f.ag("question", f"图文记录第{i}条 MediaTurnMarker{i}", media=[{"mime_type": "image/png", "uri": str(img_i)}])
            self.f.ag("reply", f"已处理第{i}条。")
        # Also a single turn referencing the SAME 4 MiB image 4 times
        self.f.ag(
            "question",
            "四重同图引用DedupMarkerXYZ",
            media=[{"mime_type": "image/png", "uri": str(shared_img)} for _ in range(4)],
        )
        self.f.ag("reply", "四重同图已收到。")
        # And a plain text-only turn
        self.f.ag("question", "纯文字热检索目标TextOnlyMarkerXYZ")
        self.f.ag("reply", "纯文字回复确认。")

        # Warm index once
        warm = self.f.cli("search", "TextOnlyMarkerXYZ", actor=self.f.c)
        self.assertEqual(len(warm["results"]), 1)

        calls = []
        real_fn = media.safe_file_sha256

        def _counting_sha(item, *, roots):
            calls.append(item.get("uri"))
            return real_fn(item, roots=roots)

        with patch.object(media, "safe_file_sha256", side_effect=_counting_sha):
            # 1. Hot text-only search (refresh=True) must perform ZERO image reads
            res_txt = self.f.cli("search", "TextOnlyMarkerXYZ", actor=self.f.c)
            self.assertEqual(len(res_txt["results"]), 1)
            self.assertEqual(len(calls), 0, f"Unexpected image reads on text-only search: {calls}")

            # 2. Hot zero-hit search (refresh=True) must perform ZERO image reads
            res_miss = self.f.cli("search", "NoSuchKeywordAnywhere999", actor=self.f.c)
            self.assertEqual(res_miss["results"], [])
            self.assertEqual(len(calls), 0, f"Unexpected image reads on 0-hit search: {calls}")

            # 3. Hot search hitting a turn with 4 identical image refs hashes the file AT MOST ONCE
            res_dup = self.f.cli("search", "DedupMarkerXYZ", actor=self.f.c)
            self.assertEqual(len(res_dup["results"]), 1)
            self.assertEqual(len(res_dup["results"][0]["media"]), 4)
            self.assertEqual(len(calls), 1, f"Expected deduplicated 1 read, got {len(calls)}: {calls}")

    def test_bookmark_image_restore_recovers_on_normal_refresh_and_replacement_hit_refreshes_immediately(self):
        from ai_bridge import index
        from tests import test_bookmarks as books

        bh = books.BookmarkTests()
        self.addCleanup(bh.doCleanups)
        bh.setUp()
        pic_bm = bh.log.parents[2] / ".user_uploaded" / "restore_bm.png"
        pic_bm.parent.mkdir(parents=True, exist_ok=True)
        orig_bytes = _PNG_BYTES + b"ORIGINAL_BM"
        orig_sha = hashlib.sha256(orig_bytes).hexdigest()
        bad_bytes = _PNG_BYTES + b"TAMPERED_BM"
        pic_bm.write_bytes(orig_bytes)
        bh.rows[3]["media"] = [{"mime_type": "image/png", "uri": str(pic_bm)}]
        bh.rows[3]["created_at"] = "2026-12-20T09:05:00Z"
        bh.write()

        # Ordinary session with the same keyword and a file-backed image (older timestamp so bookmark ranks first)
        ord_dir = bh.home / ".gemini/antigravity/brain/ord_rep/.system_generated/logs"
        ord_dir.mkdir(parents=True)
        pic_ord = bh.home / ".gemini/antigravity/brain/ord_rep/.user_uploaded/ord_pic.png"
        pic_ord.parent.mkdir(parents=True, exist_ok=True)
        ord_v1 = _PNG_BYTES + b"ORD_V1"
        ord_v2 = _PNG_BYTES + b"ORD_V2"
        ord_v2_sha = hashlib.sha256(ord_v2).hexdigest()
        pic_ord.write_bytes(ord_v1)
        ord_rows = [
            {
                **books.step(0, "padding context words " * 30 + "second proof replacement question",
                             type="USER_INPUT", source="USER_EXPLICIT", at="2026-01-01T00:00:01Z"),
                "media": [{"mime_type": "image/png", "uri": str(pic_ord)}],
            },
            books.step(1, "ordinary reply acknowledged", at="2026-01-01T00:00:02Z"),
        ]
        (ord_dir / "transcript_full.jsonl").write_text("".join(json.dumps(r) + "\n" for r in ord_rows), encoding="utf-8")
        bh.update(
            "INSERT INTO conversation_summaries VALUES ('ord_rep','proj-alpha',?,2,'CASCADE_RUN_STATUS_IDLE',0,0,0,NULL)",
            (json.dumps([bh.alpha.as_uri()]),),
        )

        prof = bh.grant(bh.refs()[1])
        # Initial index: both bookmark and ordinary session indexed; bookmark ranks #1
        self.assertEqual(index.sync(prof)["bookmarks"], 1)
        top0 = index.search(prof, "second proof", refresh=False, limit=1)["results"]
        self.assertEqual(len(top0), 1)
        self.assertTrue(top0[0].get("bookmark"))

        # Part 1: Temporarily delete bookmarked image -> search(refresh=True) evicts it (total=0);
        # restoring different bytes stays rejected; restoring EXACT original bytes recovers on normal refresh (NO rebuild!)
        pic_bm.unlink()
        res_gone = index.search(prof, "second proof", refresh=True, limit=1)
        self.assertEqual(len(res_gone["results"]), 1)
        self.assertFalse(res_gone["results"][0].get("bookmark"))

        pic_bm.write_bytes(bad_bytes)
        self.assertEqual(index.sync(prof)["bookmarks"], 0)

        pic_bm.write_bytes(orig_bytes)
        st_rec = index.sync(prof)
        self.assertEqual(st_rec["bookmarks"], 1)
        hits_rec = index.search(prof, "second proof", refresh=True, limit=3)["results"]
        bm_hit = next(h for h in hits_rec if h.get("bookmark"))
        exp_bm = index.expand_media(prof, bm_hit["media"][0]["media_ref"])["result"]
        self.assertEqual(exp_bm["status"], "ok")
        self.assertEqual(exp_bm["sha256"], orig_sha)

        # Part 2: Replacement-hit refresh on FIRST query (limit=1):
        # Bookmark hit #1 becomes stale (image replaced) AND ordinary replacement hit #2 also updated on disk.
        # One single search(refresh=True, limit=1) must evict stale bookmark AND immediately refresh hit #2!
        pic_bm.write_bytes(bad_bytes)
        pic_ord.write_bytes(ord_v2)
        first_search = index.search(prof, "second proof", refresh=True, limit=1)
        self.assertEqual(len(first_search["results"]), 1)
        rep_hit = first_search["results"][0]
        self.assertFalse(rep_hit.get("bookmark"))
        exp_rep = index.expand_media(prof, rep_hit["media"][0]["media_ref"])["result"]
        self.assertEqual(exp_rep["status"], "ok")
        self.assertEqual(exp_rep["sha256"], ord_v2_sha)

    def test_invalid_bookmarks_skip_repeated_reads_and_deep_stale_chain_never_returns_unverified_ref(self):
        from unittest.mock import patch
        from ai_bridge import index
        from tests import test_bookmarks as books

        bh = books.BookmarkTests()
        self.addCleanup(bh.doCleanups)
        bh.setUp()

        red_bytes = _PNG_BYTES + b"RED_ORIG_1234"
        blue_bytes = _PNG_BYTES + b"BLUE_NEW_1234"
        red_sha = hashlib.sha256(red_bytes).hexdigest()
        blue_sha = hashlib.sha256(blue_bytes).hexdigest()

        # Build 19 separate bookmarked sessions with the same keyword (matching limit=3, 19-stale-chain case)
        # plus 1 extra stale-bookmark + 1 ordinary session in a second sub-check.
        pics: list[Path] = []
        pin_refs: list[str] = []
        for i in range(19):
            sid = f"bm{i:03d}"
            log_dir = bh.home / ".gemini/antigravity/brain" / sid / ".system_generated/logs"
            log_dir.mkdir(parents=True)
            pic = bh.home / ".gemini/antigravity/brain" / sid / ".user_uploaded" / f"pic_{i:03d}.png"
            pic.parent.mkdir(parents=True, exist_ok=True)
            pic.write_bytes(red_bytes)
            pics.append(pic)
            ts = f"2026-12-20T09:{i:02d}:00Z"
            rows = [
                {
                    **books.step(0, f"deep chain bookmark probe {bh.alpha}/f{i}.py",
                                 type="USER_INPUT", source="USER_EXPLICIT", at=ts),
                    "media": [{"mime_type": "image/png", "uri": str(pic)}],
                },
                books.step(1, f"ack {i}", at=f"2026-12-20T09:{i:02d}:05Z"),
            ]
            (log_dir / "transcript_full.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
            )
            bh.update(
                "INSERT INTO conversation_summaries VALUES (?,'outside-of-project','[]',2,'CASCADE_RUN_STATUS_IDLE',0,0,0,NULL)",
                (sid,),
            )
            cand = bh.command("messages", f"antigravity@wsl:{sid}")
            self.assertEqual(len(cand["candidates"]), 1)
            pin_refs.append(cand["candidates"][0]["ref"])

        prof = bh.grant(*pin_refs)
        self.assertEqual(index.sync(prof)["bookmarks"], 19)

        # Replace ALL 19 bookmarked images in place with blue_bytes (same length!)
        for pic in pics:
            pic.write_bytes(blue_bytes)

        # 1. First search with limit=3 must NEVER return an unverified stale bookmark ref
        first = index.search(prof, "deep chain bookmark probe", refresh=True, limit=3)
        self.assertEqual(first["results"], [])
        self.assertEqual(first.get("unindexed_bookmarks"), 19)

        # 2. Subsequent unrelated searches and sync must perform ZERO safe_file_sha256 reads
        calls: list[str] = []
        real_fn = media.safe_file_sha256

        def _counting_sha(item, *, roots):
            calls.append(str(item.get("uri") or ""))
            return real_fn(item, roots=roots)

        with patch.object(media, "safe_file_sha256", side_effect=_counting_sha):
            miss1 = index.search(prof, "CompletelyUnrelatedQueryAAA", refresh=True)
            self.assertEqual(miss1["results"], [])
            miss2 = index.search(prof, "CompletelyUnrelatedQueryBBB", refresh=True)
            self.assertEqual(miss2["results"], [])
            st_sync = index.sync(prof)
            self.assertEqual(st_sync["bookmarks"], 0)
            self.assertEqual(len(calls), 0, f"Unexpected reads of unchanged invalid bookmarks: {calls}")

            # 3. Restore ONE bookmark's exact original image -> only that 1 file is re-read and recovers!
            pics[0].write_bytes(red_bytes)
            st_rec = index.sync(prof)
            self.assertEqual(st_rec["bookmarks"], 1)
            self.assertEqual(len(calls), 1, f"Expected exactly 1 read for restored file, got {calls}")
            rec_hits = index.search(prof, "deep chain bookmark probe", refresh=True, limit=3)["results"]
            self.assertEqual(len(rec_hits), 1)
            exp = index.expand_media(prof, rec_hits[0]["media"][0]["media_ref"])["result"]
            self.assertEqual(exp["status"], "ok")
            self.assertEqual(exp["sha256"], red_sha)

        # 4. 18 stale bookmarks + 1 updated ordinary session -> first search(limit=3) refreshes ordinary hit immediately
        ord_dir = bh.home / ".gemini/antigravity/brain/ord_deep/.system_generated/logs"
        ord_dir.mkdir(parents=True)
        pic_ord = bh.home / ".gemini/antigravity/brain/ord_deep/.user_uploaded/ord_deep.png"
        pic_ord.parent.mkdir(parents=True, exist_ok=True)
        pic_ord.write_bytes(red_bytes)
        ord_rows = [
            {
                **books.step(0, "padding " * 40 + "deep chain bookmark probe ordinary tail",
                             type="USER_INPUT", source="USER_EXPLICIT", at="2026-01-01T00:00:01Z"),
                "media": [{"mime_type": "image/png", "uri": str(pic_ord)}],
            },
            books.step(1, "ordinary ack", at="2026-01-01T00:00:02Z"),
        ]
        (ord_dir / "transcript_full.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in ord_rows), encoding="utf-8"
        )
        bh.update(
            "INSERT INTO conversation_summaries VALUES ('ord_deep','proj-alpha',?,2,'CASCADE_RUN_STATUS_IDLE',0,0,0,NULL)",
            (json.dumps([bh.alpha.as_uri()]),),
        )
        # Restore first 18 bookmarks to red, rebuild so all 18 + ord_deep are indexed fresh, then tamper all 18 + update ord_deep
        for pic in pics[:18]:
            pic.write_bytes(red_bytes)
        pics[18].write_bytes(blue_bytes)
        self.assertEqual(index.sync(prof, rebuild=True)["bookmarks"], 18)
        for pic in pics[:18]:
            pic.write_bytes(blue_bytes)
        pic_ord.write_bytes(blue_bytes)

        first_ord = index.search(prof, "deep chain bookmark probe", refresh=True, limit=3)
        self.assertEqual(len(first_ord["results"]), 1)
        self.assertFalse(first_ord["results"][0].get("bookmark"))
        exp_ord = index.expand_media(prof, first_ord["results"][0]["media"][0]["media_ref"])["result"]
        self.assertEqual(exp_ord["status"], "ok")
        self.assertEqual(exp_ord["sha256"], blue_sha)

    def test_percent_encoded_null_byte_uri_never_crashes_sync_or_turns_scan(self):
        # High-3 regression: file:///...%00.png must be rejected cleanly by _local_path, not crash lstat().
        from ai_bridge import index, turns
        from ai_bridge.adapters import codex as codex_ad

        bad_uri = "file:///tmp/evil%00pic.png"
        roots = media.allowed_roots(self.f.home, "antigravity", "s1", (str(self.f.home),))
        item = {"kind": "file", "mime": "image/png", "uri": bad_uri}
        self.assertIsNone(media._local_path(bad_uri))
        self.assertEqual(media.file_stat_token(item, roots=roots), "badpath")
        self.assertIsNone(media.safe_file_sha256(item, roots=roots))
        with self.assertRaises(ValueError):
            media.resolve_attachment(item, roots=roots)

        # Inject a message with %00 URI into Antigravity log -> neither index.sync nor turns.scan crashes
        self.f.ag("question", "包含空字节URI的测试消息 NullUriMarker", media=[{"mime_type": "image/png", "uri": bad_uri}])
        self.f.ag("reply", "已收到空字节测试。")
        res = self.f.cli("search", "NullUriMarker", actor=self.f.c)
        self.assertEqual(len(res["results"]), 1)
        pulled = self.f.pull()
        self.assertEqual(pulled["status"], "ok")
        self.assertIn("已收到空字节测试", str(pulled))

        # Low-4 regression: codex.extract_media strips leading whitespace before checking data:
        b64_png = base64.b64encode(_PNG_BYTES).decode("ascii")
        rec = {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_image", "image_url": f"  data:image/png;base64,{b64_png}  "}],
            },
        }
        extracted = codex_ad.extract_media(rec)
        self.assertEqual(len(extracted), 1)
        self.assertEqual(extracted[0]["kind"], "data_url")
        self.assertTrue(extracted[0]["uri"].startswith("data:image/png;base64,"))

    def test_nested_foreign_roots_block_parent_media_access_while_allowing_child_own_media(self):
        # M-2 regression: nearest-ancestor foreign_roots isolation in media.allowed_roots / _under_roots.
        from ai_bridge import index, scope

        parent_dir = self.f.home / "nested_proj"
        child_dir = parent_dir / "secret_child"
        child_dir.mkdir(parents=True)
        parent_img = parent_dir / "parent_ok.png"
        child_img = child_dir / "child_secret.png"
        parent_img.write_bytes(_PNG_BYTES + b"PARENT")
        child_img.write_bytes(_PNG_BYTES + b"CHILD")

        p_roots = media.allowed_roots(
            self.f.home, "antigravity", "s_parent", (str(parent_dir),), foreign_roots=(str(child_dir),)
        )
        c_roots = media.allowed_roots(
            self.f.home, "antigravity", "s_child", (str(child_dir),), foreign_roots=(str(parent_dir),)
        )
        p_item = {"kind": "file", "mime": "image/png", "uri": str(parent_img)}
        c_item = {"kind": "file", "mime": "image/png", "uri": str(child_img)}

        # Parent can read its own image, NEVER child's image
        self.assertIsNotNone(media.safe_file_sha256(p_item, roots=p_roots))
        self.assertIsNone(media.safe_file_sha256(c_item, roots=p_roots))
        self.assertEqual(media.file_stat_token(c_item, roots=p_roots), "outside")
        with self.assertRaises(ValueError):
            media.resolve_attachment(c_item, roots=p_roots)

        # Child can read its OWN image even though parent is in child's foreign_roots, NEVER parent's image
        self.assertIsNotNone(media.safe_file_sha256(c_item, roots=c_roots))
        self.assertIsNone(media.safe_file_sha256(p_item, roots=c_roots))
        resolved_child = media.resolve_attachment(c_item, roots=c_roots)
        self.assertEqual(resolved_child["status"], "ok")

    def test_refill_cap_preserves_valid_sibling_bookmark_in_same_session_with_fresh_ref(self):
        # M-8 regression: when refill cap lands on a session containing BOTH 1 valid and 1 stale bookmark,
        # first search must drop only the stale bookmark and keep the valid sibling with a fresh expandable ref.
        from ai_bridge import index
        from tests import test_bookmarks as books

        bh = books.BookmarkTests()
        self.addCleanup(bh.doCleanups)
        bh.setUp()

        red_bytes = _PNG_BYTES + b"RED_SIB_1234"
        blue_bytes = _PNG_BYTES + b"BLUE_SIB_1234"
        valid_bytes = _PNG_BYTES + b"VALID_SIB_99"
        valid_sha = hashlib.sha256(valid_bytes).hexdigest()

        # 6 stale single-bookmark sessions + 1 bottom session bm_shared with 1 stale + 1 valid bookmark
        # With limit=1 -> max_refills=4 (5 batches), so bm_shared lands at the refill cap!
        # Use limit=1, 4 stale top sessions + bm_shared (stale at newer ts, valid at older ts):
        # attempt=0..3 evict 4 top stale sessions; attempt=4 (refill cap) hits bm_shared with limit=2?
        # Even better: limit=2 (max_refills=5 -> 6 batches = 10 top stale + cap batch hitting [bm_shared_stale, bm_shared_valid])!
        stale_pics: list[Path] = []
        pin_refs: list[str] = []
        for i in range(10):
            sid = f"top{i:02d}"
            log_dir = bh.home / ".gemini/antigravity/brain" / sid / ".system_generated/logs"
            log_dir.mkdir(parents=True)
            pic = bh.home / ".gemini/antigravity/brain" / sid / ".user_uploaded" / f"t_{i:02d}.png"
            pic.parent.mkdir(parents=True, exist_ok=True)
            pic.write_bytes(red_bytes)
            stale_pics.append(pic)
            ts = f"2026-12-20T10:{i:02d}:00Z"
            rows = [
                {
                    **books.step(0, f"sibling cap probe {bh.alpha}/f{i}.py",
                                 type="USER_INPUT", source="USER_EXPLICIT", at=ts),
                    "media": [{"mime_type": "image/png", "uri": str(pic)}],
                },
                books.step(1, f"ack {i}", at=f"2026-12-20T10:{i:02d}:05Z"),
            ]
            (log_dir / "transcript_full.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
            )
            bh.update(
                "INSERT INTO conversation_summaries VALUES (?,'outside-of-project','[]',2,'CASCADE_RUN_STATUS_IDLE',0,0,0,NULL)",
                (sid,),
            )
            pin_refs.append(bh.command("messages", f"antigravity@wsl:{sid}")["candidates"][0]["ref"])

        # Shared session with 1 stale bookmark + 1 valid bookmark (both older than top00..top09)
        sh_dir = bh.home / ".gemini/antigravity/brain/bm_shared/.system_generated/logs"
        sh_dir.mkdir(parents=True)
        sh_stale = bh.home / ".gemini/antigravity/brain/bm_shared/.user_uploaded/sh_stale.png"
        sh_valid = bh.home / ".gemini/antigravity/brain/bm_shared/.user_uploaded/sh_valid.png"
        sh_stale.parent.mkdir(parents=True, exist_ok=True)
        sh_stale.write_bytes(red_bytes)
        sh_valid.write_bytes(valid_bytes)
        stale_pics.append(sh_stale)
        sh_rows = [
            {
                **books.step(0, f"sibling cap probe {bh.alpha}/shared_stale.py",
                             type="USER_INPUT", source="USER_EXPLICIT", at="2026-12-20T08:02:00Z"),
                "media": [{"mime_type": "image/png", "uri": str(sh_stale)}],
            },
            books.step(1, "ack stale", at="2026-12-20T08:02:05Z"),
            {
                **books.step(2, f"sibling cap probe {bh.alpha}/shared_valid.py " + ("详情" * 200),
                             type="USER_INPUT", source="USER_EXPLICIT", at="2026-12-20T08:01:00Z"),
                "media": [{"mime_type": "image/png", "uri": str(sh_valid)}],
            },
            books.step(3, "ack valid", at="2026-12-20T08:01:05Z"),
        ]
        (sh_dir / "transcript_full.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in sh_rows), encoding="utf-8"
        )
        bh.update(
            "INSERT INTO conversation_summaries VALUES ('bm_shared','outside-of-project','[]',4,'CASCADE_RUN_STATUS_IDLE',0,0,0,NULL)"
        )
        sh_cands = bh.command("messages", "antigravity@wsl:bm_shared")["candidates"]
        self.assertEqual(len(sh_cands), 2)
        pin_refs.extend(c["ref"] for c in sh_cands)

        prof = bh.grant(*pin_refs)
        self.assertEqual(index.sync(prof)["bookmarks"], 12)

        # Tamper all 11 stale pics while leaving sh_valid untouched
        for p in stale_pics:
            p.write_bytes(blue_bytes)

        # First search with limit=2 (max_refills=5): attempts 0..4 evict top09..top00 (10),
        # attempt 5 (cap) lands on [bm_shared(stale), bm_shared(valid)]!
        first = index.search(prof, "sibling cap probe", refresh=True, limit=2)
        self.assertEqual(len(first["results"]), 1, f"Expected valid sibling preserved, got: {first}")
        kept = first["results"][0]
        self.assertEqual(kept["source"], "antigravity@wsl:bm_shared")
        self.assertIn("shared_valid.py", kept["excerpt"])
        self.assertEqual(first.get("unindexed_bookmarks"), 11)
        # Re-minted media_ref and expand_ref MUST both work immediately on first search!
        exp_m = index.expand_media(prof, kept["media"][0]["media_ref"])["result"]
        self.assertEqual(exp_m["status"], "ok")
        self.assertEqual(exp_m["sha256"], valid_sha)
        if "expand_ref" in kept:
            exp_t = index.expand(prof, kept["expand_ref"])["result"]
            self.assertIn("详情", exp_t["excerpt"])


if __name__ == "__main__":
    unittest.main()
