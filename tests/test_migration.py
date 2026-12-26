"""Exercise metadata-only inventories and opt-in, single-project batch migration."""
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
import json

from ai_bridge import links, scope
from tests import test_bridge


sql = test_bridge.sql


class MigrationTests(TestCase):
    def setUp(self):
        self.f = test_bridge.PairTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.profile = self.f.base / "config/sample.local.toml"

    def inventory(self, name, *args):
        return self.f.cli("project", "inventory", name, *args)

    def preview(self, *args):
        before = self.profile.read_bytes()
        result = self.f.cli("project", "migrate", *args)
        self.assertFalse(result["applied"])
        self.assertEqual(before, self.profile.read_bytes())
        return result

    def apply(self, *args):
        token = self.preview(*args)["plan"]
        result = self.f.cli("project", "migrate", *args, "--plan", token, "--apply")
        self.assertTrue(result["applied"])
        return result

    def test_inventory_is_metadata_only_and_binding_is_not_a_grant(self):
        f = self.f
        f.link()
        sql(f.adb, "UPDATE conversation_summaries SET title='example password=private'")
        sql(f.adb, """INSERT INTO conversation_summaries VALUES
            ('root',1,'',0,0,'',?,'',0,'project'),
            ('child',1,'root',0,1,'','[]','',0,'hidden'),
            ('killed',1,'',1,0,'','[]','',0,'hidden'),
            ('bad',1,'',0,0,'','["relative"]','',0,'hidden')""", (json.dumps([str(f.work)]),))
        with (patch("ai_bridge.adapters.codex._header", side_effect=AssertionError),
              patch("ai_bridge.adapters.antigravity.selected", side_effect=AssertionError)):
            cx = self.inventory("codex")
            self.assertEqual(cx["sessions"], [dict(id=f.c, location="home", history="none",
                                                   bound=True, available=True)])
            pages = [self.inventory("antigravity", "--limit", "1", "--offset", str(i)) for i in (0, 1)]
            self.assertEqual([p["next_offset"] for p in pages], [1, None])
            self.assertEqual(pages[0]["history"], {"workspace": 1, "none": 1})
            self.assertEqual(pages[1]["locations"], {"project": 1, "no_project": 1})
            self.assertNotIn("title", str(pages))
            shown = self.inventory("antigravity", "--show-titles")
            self.assertIn("example password=[REDACTED]", str(shown))
            self.assertNotIn("hidden", str(shown))
        self.assertFalse((f.state.parent / "index.sqlite3").exists())
        self.assertFalse(scope.Project.load(self.profile).selected)

    def test_atomic_mixed_provider_migration_and_inverse(self):
        f = self.f
        f.link()
        binding = f.state.read_bytes()
        original = self.profile.read_bytes().replace(b"include = []", b"include = [] # keep").replace(b"\n", b"\r\n")
        self.profile.write_bytes(original)
        with patch.object(links, "atomic_write", wraps=links.atomic_write) as publish:
            result = self.apply("--link", f.a, "--link", f.c)
            self.assertEqual(publish.call_count, 1)
        self.assertEqual(result["inverse"], dict(unlink=sorted([f.c, f.a]), link=[]))
        self.assertEqual(scope.Project.load(self.profile).verified_sessions, {f.a, f.c})
        self.assertEqual(self.inventory("codex")["history"], {"explicit": 1})
        self.assertTrue(f.cli("search", "old ag")["results"])
        self.apply("--unlink", f.c, "--unlink", f.a)
        self.assertEqual(self.profile.read_bytes(), original)
        self.assertEqual(f.state.read_bytes(), binding)
        with self.assertRaises(ValueError):
            f.cli("search", "old ag", "--cached")
        self.assertFalse(f.cli("search", "old ag")["results"])

    def test_batch_requires_matching_preview_and_rechecks_identity(self):
        f = self.f
        args = ("--link", f.a, "--link", f.c)
        before = self.profile.read_bytes()
        token = self.preview(*args)["plan"]
        self.assertEqual(token, self.preview("--link", f.c, "--link", f.a)["plan"])
        for argv in ((), ("--link", f.c, "--plan", token), (*args, "--plan", "bad"), args,
                     ("--link", f.c, "--link", f.c), ("--link", f.a, "--unlink", f.a)):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                f.cli("project", "migrate", *argv, "--apply")
        sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=?", (json.dumps([str(f.home)]),))
        with self.assertRaisesRegex(ValueError, "plan"):
            f.cli("project", "migrate", *args, "--plan", token, "--apply")
        sql(f.adb, "UPDATE conversation_summaries SET workspace_uris='[]'")
        backup = f.apath.rename(f.apath.with_suffix(".bak"))
        f.apath.write_bytes(backup.read_bytes())
        with self.assertRaisesRegex(ValueError, "plan"):
            f.cli("project", "migrate", *args, "--plan", token, "--apply")
        self.assertEqual(before, self.profile.read_bytes())
        token = self.preview(*args)["plan"]
        self.profile.write_bytes(before + b"# changed\n")
        with self.assertRaisesRegex(ValueError, "plan"):
            f.cli("project", "migrate", *args, "--plan", token, "--apply")
        self.assertEqual(self.profile.read_bytes(), before + b"# changed\n")

    def test_unlink_offline_sources_and_reject_stale_restore(self):
        f = self.f
        missing = ["antigravity@wsl:stale-" + str(i) for i in range(4)]
        original = self.profile.read_text()
        original = original.replace("include = []", "include = " + json.dumps(missing[:2]))
        self.profile.write_text("verified_sessions = " + json.dumps(missing[2:]) + "\n" + original)
        self.assertEqual(self.inventory("antigravity")["locations"]["unknown"], 4)
        f.adb.unlink()
        result = self.apply(*(part for i in missing for part in ("--unlink", i)))
        self.assertEqual(result["inverse"]["link"], missing)
        self.assertFalse(scope.Project.load(self.profile).selected)
        with self.assertRaises(ValueError):
            self.preview("--link", missing[0])

    def test_mixed_and_foreign_sources_stay_out_of_full_grants(self):
        f = self.f
        alt = f.home / "alt"
        alt.mkdir()
        with patch.object(Path, "cwd", return_value=alt):
            f.cli("project", "add", "other", "--apply")
            f.cli("bind", actor=f.c)
        self.assertNotIn(f.c, str(self.inventory("codex", "--show-titles")))
        with self.assertRaisesRegex(ValueError, "绑定其他项目"):
            self.preview("--link", f.a, "--link", f.c)
        sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=?", (json.dumps([str(alt)]),))
        self.assertNotIn(f.a, str(self.inventory("antigravity")))
        with self.assertRaises(ValueError):
            self.preview("--link", f.a)
        sql(f.adb, "UPDATE conversation_summaries SET workspace_uris='[]'")
        mark = f.a + "/0." + "a" * 32
        self.profile.write_text("bookmarks = " + json.dumps([mark]) + "\n" + self.profile.read_text())
        row, = self.inventory("antigravity", "--show-titles")["sessions"]
        self.assertEqual(row["history"], "messages")
        self.assertNotIn("title", row)
        with self.assertRaisesRegex(ValueError, "指定消息"):
            self.preview("--link", f.a)
        self.assertEqual(scope.Project.load(self.profile).bookmarks, {mark})

    def test_one_invalid_addition_cancels_a_removal_and_a_valid_addition(self):
        f = self.f
        self.apply("--link", f.a)
        before = self.profile.read_bytes()
        old = f.a
        f.antigravity()
        f.ag("question", "new")
        args = ("--unlink", old, "--link", f.c, "--link", f.a)
        token = self.preview(*args)["plan"]
        sql(f.cdb, "UPDATE threads SET archived=1")
        with self.assertRaises(ValueError):
            f.cli("project", "migrate", *args, "--plan", token, "--apply")
        self.assertEqual(before, self.profile.read_bytes())
        sql(f.cdb, "UPDATE threads SET archived=0")
        with patch("ai_bridge.store.os.replace", side_effect=OSError()), self.assertRaises(OSError):
            f.cli("project", "migrate", *args, "--plan", token, "--apply")
        self.assertEqual(before, self.profile.read_bytes())
        self.apply(*args)
        self.assertEqual(scope.Project.load(self.profile).selected, {f.c, f.a})

    def test_no_project_explicit_opt_in_and_full_revoke(self):
        f = self.f
        f.cli("project", "add", "general", "--no-project", "--apply")
        self.profile = f.base / "config/general.local.toml"
        base = self.profile.read_bytes()
        with patch.object(Path, "cwd", return_value=f.home):
            def call(*args):
                return f.cli("-p", "general", "project", *args)

            self.assertEqual(call("inventory", "antigravity")["history"], {"none": 1})
            for action in ("--link", "--unlink"):
                args = ("migrate", action, f.a, action, f.c)
                plan = call(*args)["plan"]
                call(*args, "--plan", plan, "--apply")
                self.assertFalse(scope.Project.load(self.profile).roots)
                self.assertEqual(call("inventory", "codex")["history"],
                                 {"explicit" if action == "--link" else "none": 1})
        self.assertEqual(self.profile.read_bytes(), base)

    def test_inventory_omits_titles_by_default_even_in_sql(self):
        f = self.f
        sql(f.adb, "ALTER TABLE conversation_summaries DROP COLUMN title")
        self.assertEqual(self.inventory("antigravity")["sessions"][0]["id"], f.a)
        self.apply("--link", f.a)
        sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=?", (json.dumps([str(f.work)]),))
        self.assertIn("工作区", self.apply("--unlink", f.a)["notice"])
        self.assertEqual(self.inventory("antigravity")["history"], {"workspace": 1})
        with self.assertRaisesRegex(ValueError, "工作区"):
            self.preview("--link", f.a)
