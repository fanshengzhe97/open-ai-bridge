"""A sealed Codex page may move from JSONL to JSONL.ZST after binding."""
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import binding, compatibility, index, turns
from ai_bridge.adapters import current, rollout
from tests import test_bridge, test_handoff, test_pages


def frame(data):
    try:
        from compression import zstd
    except ImportError:
        # Single segment, 4-byte length, final raw block. Needs no test encoder.
        assert len(data) <= 128 * 1024
        return (bytes.fromhex("28b52ffda0") + len(data).to_bytes(4, "little") +
                (len(data) * 8 + 1).to_bytes(3, "little") + data)
    return zstd.compress(data)


def seal(path, *, keep=False):
    archive = Path(str(path) + ".zst")
    archive.write_bytes(frame(path.read_bytes()))
    if not keep:
        path.unlink()
    return archive


class CompressedPageTests(TestCase):
    def fixture(self, cls):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def test_existing_binding_references_and_both_directions_survive_compression(self):
        f = self.fixture(test_bridge.PairTests)
        f.link()
        root = f.cpath
        answer = "原文🙂" * 1800
        f.turn("first", answer)
        row, = f.pull(actor=f.a)["turns"]
        ref = row["answers"][0]["expand_ref"]
        f.page()
        middle = f.cpath
        f.turn("second", "middle")
        f.page()
        f.turn("third", "tip")
        before = current._codex(f.home, f.sid)
        events = turns.scan(before, None)[0]
        seal(root)
        seal(middle)
        active = current._codex(f.home, f.sid)
        self.assertEqual(current._codex(f.home, middle.stem[-36:]), active)
        self.assertEqual(binding._origin(active), binding._origin(before))
        self.assertEqual(turns.scan(active, None)[0], events)
        for event in events:
            self.assertEqual(turns.verified_record(active, event.point)[1], event.point)
        self.assertTrue(answer.startswith(f.cli("expand", ref, actor=f.a)["text"]))
        rows = f.pull(actor=f.a)["turns"]
        self.assertEqual([r["request"]["text"] for r in rows], ["second", "third"])
        self.assertEqual(f.pull(actor=f.a)["status"], "empty")
        f.ag("question", "other direction")
        f.ag("reply", "response")
        self.assertEqual(f.pull()["turns"][0]["answers"][0]["text"], "response")

    def test_hook_acknowledges_on_archived_page_without_replaying(self):
        h = self.fixture(test_handoff.HandoffTests)
        f = h.f
        f.link()
        f.ag("question", "one")
        f.ag("reply", "before-compression")
        self.assertIn("before-compression", str(h.chat("[同步]")))
        first = f.cpath
        f.page()
        seal(first)
        self.assertIn('"status":"empty"', str(h.chat("[同步]")).replace(" ", ""))
        f.ag("question", "two")
        f.ag("reply", "after-compression")
        self.assertIn("after-compression", str(h.chat("【同步】")))
        self.assertEqual(f.pull()["status"], "empty")

    def test_discovery_index_export_and_rewind_obey_logical_cutoffs(self):
        f = self.fixture(test_pages.PageTests)
        f.check_active("第一页", "第二页", "第三页")
        root = seal(f.path(1))
        seal(f.path(2))
        f.check_active("第一页", "第二页", "第三页")
        self.assertEqual(index.sync(f.project)["bytes_considered"], 0)
        self.assertEqual(compatibility.probe(f.project, "codex")["visible"], 3)
        src = current._codex(f.project.homes["wsl"], test_pages.uid(1))
        self.assertEqual(src.pages[0].path, root)
        with patch.object(Path, "home", return_value=f.project.homes["wsl"]):
            self.assertEqual(len(list(index.export(f.project, src))), 3)
        f.check_hidden("已撤回")
        f.point_to(4)
        f.check_active("第一页", "旁支")
        f.check_hidden("第二页")

    def test_ambiguous_invalid_or_missing_archive_never_consumes_a_turn(self):
        f = self.fixture(test_bridge.PairTests)
        f.link()
        root = f.cpath
        f.page()
        f.turn("waiting", "must survive")
        original = f.state.read_bytes()
        archive = seal(root, keep=True)
        good = archive.read_bytes()
        for condition in ("duplicate", "broken", "short", "link", "missing"):
            with self.subTest(condition=condition):
                if condition == "broken":
                    root.unlink()
                    archive.write_bytes(b"invalid")
                elif condition == "short":
                    archive.write_bytes(good[:len(good)//2])
                elif condition == "link":
                    archive.write_bytes(good)
                    root.hardlink_to(archive)
                    root.rename(root.with_suffix(".other"))
                elif condition == "missing":
                    archive.unlink()
                with self.assertRaises((ValueError, OSError)):
                    f.pull(actor=f.a)
                self.assertEqual(f.state.read_bytes(), original)
        archive.write_bytes(good)
        self.assertEqual(f.pull(actor=f.a)["turns"][0]["request"]["text"], "waiting")

    def test_streaming_and_seeking_across_blocks(self):
        f = self.fixture(test_pages.PageTests)
        root = f.path(1)
        data = b"".join(bytes([i]) * 90000 for i in range(4))
        root.write_bytes(b"".join(frame(data[i:i+90000]) for i in range(0, len(data), 90000)))
        archive = root.rename(root.with_suffix(".jsonl.zst"))
        with rollout.open_log(archive) as fd:
            for pos in (30000, 80000, 240000, 0, 340000):
                self.assertEqual(fd.seek(pos), pos)
                self.assertEqual(fd.read(75000), data[pos:pos+75000])
