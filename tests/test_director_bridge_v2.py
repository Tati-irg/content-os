from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from coordinator.core_v2 import CoreV2
from coordinator.director_bridge_v2 import DirectorServiceV2
from coordinator.orchestrator import Orchestrator


class DirectorBridgeV2Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)
        self.core = CoreV2(self.root / "core.sqlite3"); self.core.init()
        self.core.create_week("w", "2026-11-30")
        self.core.add_item("a", "w", "2026-12-02", 1, "post", "A")
        file = self.root / "inbox_files" / "telegram-1.pdf"
        file.parent.mkdir(); file.write_bytes(b"pdf")
        self.core.save_inbox("tg_1", "telegram", "1", "document", "read", str(file))
        self.service = DirectorServiceV2(self.core, self.root)
        self.token = self.core.issue_director_token(
            "Klava", ["inbox:read", "inbox:write", "items:read", "files:read"]
        )

    def tearDown(self):
        self.core.close(); self.temp.cleanup()

    def test_inbox_exposes_download_without_server_path(self):
        item = self.service.list_inbox(self.token)[0]
        self.assertTrue(item["attachment_available"])
        self.assertNotIn("attachment_path", item)
        self.assertEqual(self.service.attachment(self.token, "tg_1").read_bytes(), b"pdf")

    def test_director_context_is_portable_and_contains_safety_boundary(self):
        context = self.service.director_context()
        self.assertIn("Клава", context)
        self.assertIn("Ничего не публиковать", context)

    def test_reads_live_legacy_inbox_during_reversible_migration(self):
        legacy = self.root / "orchestrator.sqlite3"
        db = sqlite3.connect(legacy)
        db.execute("""CREATE TABLE editorial_inbox(
            update_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL,
            thread_id INTEGER, topic TEXT NOT NULL, kind TEXT NOT NULL,
            text TEXT NOT NULL, local_path TEXT, status TEXT NOT NULL,
            metadata_json TEXT NOT NULL, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL)""")
        db.execute("""INSERT INTO editorial_inbox VALUES(
            42,7,11,'research','text','from telegram',NULL,'waiting_director',
            '{}','2026-12-03T14:21:00Z','2026-12-03T14:21:00Z')""")
        db.commit(); db.close()
        service = DirectorServiceV2(self.core, self.root, legacy_db_path=legacy)
        items = service.list_inbox(self.token)
        legacy_item = next(item for item in items if item["id"] == "legacy-42")
        self.assertEqual(legacy_item["text"], "from telegram")
        self.assertEqual(legacy_item["status"], "new")

    def test_legacy_attachment_gets_short_lived_download_grant(self):
        legacy = self.root / "orchestrator.sqlite3"
        attachment = self.root / "intake" / "voice.ogg"
        attachment.parent.mkdir(); attachment.write_bytes(b"voice")
        db = sqlite3.connect(legacy)
        db.execute("""CREATE TABLE editorial_inbox(
            update_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL,
            thread_id INTEGER, topic TEXT NOT NULL, kind TEXT NOT NULL,
            text TEXT NOT NULL, local_path TEXT, status TEXT NOT NULL,
            metadata_json TEXT NOT NULL, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL)""")
        db.execute("INSERT INTO editorial_inbox VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
            55, 5, 1, "research", "voice", "", str(attachment), "waiting_director",
            "{}", "2026-12-08T00:00:00Z", "2026-12-08T00:00:00Z"))
        db.commit(); db.close()
        service = DirectorServiceV2(self.core, self.root / "v2", legacy_db_path=legacy)
        link = service.attachment_link(self.token, "legacy-55")
        self.assertEqual(link["content_type"], "audio/ogg")
        grant = link["url"].rsplit("/", 1)[-1]
        path, content_type = service.granted_media(grant)
        self.assertEqual(path.read_bytes(), b"voice")
        self.assertEqual(content_type, "audio/ogg")

    def test_capabilities_report_guarded_full_route(self):
        value = self.service.capabilities(self.token)
        self.assertEqual(value["publishing"]["formats"], ["post", "carousel", "reels"])
        self.assertTrue(value["publishing"]["explicit_release_required"])

    def test_reads_live_legacy_items_when_v2_has_no_items(self):
        empty_core = CoreV2(self.root / "empty.sqlite3"); empty_core.init()
        token = empty_core.issue_director_token("reader", ["items:read"])
        legacy = self.root / "legacy-items.sqlite3"
        db = sqlite3.connect(legacy)
        db.executescript("""
            CREATE TABLE assets(id TEXT PRIMARY KEY,cycle_id TEXT,revision INTEGER,
                state TEXT,factcheck_required INTEGER,workspace TEXT,input_json TEXT,
                created_at TEXT,updated_at TEXT);
            CREATE TABLE decisions(id INTEGER PRIMARY KEY,asset_id TEXT,revision INTEGER,
                gate TEXT,decision TEXT,actor TEXT,note TEXT,created_at TEXT);
            CREATE TABLE publications(asset_id TEXT,revision INTEGER,slot_id TEXT,
                status TEXT,commit_sha TEXT,result_json TEXT,created_at TEXT,
                updated_at TEXT);
            CREATE TABLE artifacts(id INTEGER PRIMARY KEY,asset_id TEXT,revision INTEGER,
                stage TEXT,path TEXT,sha256 TEXT,status TEXT,created_at TEXT);
        """)
        db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?,?,?)", (
            "legacy-a", "cycle", 2, "waiting_gate2", 1, str(self.root),
            '{"brief":"real text"}', "2026-12-01", "2026-12-03"))
        db.execute("INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?)", (
            1, "legacy-a", 2, "gate1", "approved", "Tata", "ok", "2026-12-02"))
        db.commit(); db.close()
        try:
            service = DirectorServiceV2(empty_core, self.root, legacy_db_path=legacy)
            item = service.list_items(token)[0]
            self.assertEqual(item["id"], "legacy-a")
            self.assertEqual(item["state"], "waiting_gate2")
            self.assertEqual(item["decisions"][0]["gate"], "gate1")
        finally:
            empty_core.close()

    def test_link_and_archive_are_explicit(self):
        linked = self.service.link(self.token, "tg_1", "a", "research_source")
        self.assertEqual(linked["item_id"], "a")
        self.assertEqual(self.core.inbox(("linked",))[0]["id"], "tg_1")

    def test_scope_is_enforced(self):
        read_only = self.core.issue_director_token("reader", ["inbox:read"])
        with self.assertRaisesRegex(ValueError, "scope denied"):
            self.service.link(read_only, "tg_1", "a", "source")

    def test_revocation_and_expiration(self):
        revoked = self.core.issue_director_token("temporary", ["inbox:read"])
        self.core.revoke_director_token(revoked)
        with self.assertRaisesRegex(ValueError, "invalid"):
            self.service.list_inbox(revoked)
        expired = self.core.issue_director_token(
            "expired", ["inbox:read"],
            (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
        )
        with self.assertRaisesRegex(ValueError, "expired"):
            self.service.list_inbox(expired)

    def test_path_outside_storage_is_never_exposed(self):
        outside = Path("/tmp/outside-content-os-v2.txt"); outside.write_text("secret")
        try:
            self.core.save_inbox("tg_2", "telegram", "2", "document", "", str(outside))
            items = {x["id"]: x for x in self.service.list_inbox(self.token)}
            self.assertFalse(items["tg_2"]["attachment_available"])
            with self.assertRaisesRegex(ValueError, "unavailable"):
                self.service.attachment(self.token, "tg_2")
        finally:
            outside.unlink(missing_ok=True)

    def test_temporary_media_grant_serves_only_storage_file(self):
        future = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        file = self.root / "publish" / "video.mp4"; file.parent.mkdir(); file.write_bytes(b"video")
        grant = self.core.issue_media_grant(str(file), "video/mp4", future)
        path, content_type = self.service.granted_media(grant)
        self.assertEqual((path, content_type), (file.resolve(), "video/mp4"))
        outside = Path("/tmp/outside-media-v2.mp4"); outside.write_bytes(b"x")
        try:
            bad = self.core.issue_media_grant(str(outside), "video/mp4", future)
            with self.assertRaisesRegex(ValueError, "unavailable"):
                self.service.granted_media(bad)
        finally:
            outside.unlink(missing_ok=True)

    def test_director_actions_require_exact_item_and_release_scope(self):
        write = self.core.issue_director_token("writer", ["items:write"])
        release = self.core.issue_director_token("release", ["release:write"])
        self.service.action(write, {"action": "create_week", "week_id": "w2",
                                    "starts_on": "2026-12-07"})
        self.service.action(write, {"action": "create_item", "item_id": "exact",
            "week_id": "w2", "slot_date": "2026-12-07", "position": 1,
            "kind": "reels", "title": "Exact"})
        revision = self.service.action(write, {"action": "revise_text", "item_id": "exact",
                                                "content": "one", "source": "Klava"})
        with self.assertRaisesRegex(ValueError, "scope denied"):
            self.service.action(write, {"action": "approve", "item_id": "exact",
                                        "scope": "text", "text_revision": revision["revision"]})
        result = self.service.action(release, {"action": "approve", "item_id": "exact",
                                               "scope": "text", "text_revision": revision["revision"]})
        self.assertTrue(result["approval_id"].startswith("ap_"))
        with self.assertRaises((KeyError, ValueError)):
            self.service.action(write, {"action": "revise_text", "content": "ambiguous"})

    def test_live_mcp_token_can_start_item_but_cannot_publish_without_exact_phrase(self):
        legacy_root = self.root / "legacy"
        legacy = Orchestrator(legacy_root); legacy.init(); legacy.db.close()
        token = self.core.issue_director_token(
            "Content OS MCP", ["inbox:read", "items:read", "files:read"]
        )
        service = DirectorServiceV2(
            self.core, self.root, legacy_db_path=legacy_root / "orchestrator.sqlite3"
        )
        created = service.legacy_action(token, "start_production_item", {
            "item_id": "mcp-item", "cycle_id": "C2026-12-07",
            "brief": "Тестовая карточка без публикации", "kind": "post",
        })
        self.assertEqual(created["id"], "mcp-item")
        check = Orchestrator(legacy_root)
        try:
            self.assertEqual(check.status("mcp-item")["state"], "queued")
            self.assertEqual(check.db.execute("SELECT COUNT(*) FROM publications").fetchone()[0], 0)
        finally:
            check.db.close()
        with self.assertRaisesRegex(ValueError, "exact confirmation"):
            service.legacy_action(token, "publish_authorized_item", {
                "item_id": "mcp-item", "confirmation": "публикуй"
            })


if __name__ == "__main__":
    unittest.main()
