import tempfile
from pathlib import Path
import unittest

from coordinator.core_v2 import CoreV2
from coordinator.telegram_v2 import material_card, route_reply, safe_attachment_target


class TelegramV2Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = CoreV2(Path(self.temp.name) / "v2.sqlite3")
        self.core.init(); self.core.create_week("w", "2026-11-30")
        self.core.add_item("a", "w", "2026-12-02", 1, "carousel", "First")
        self.core.add_item("b", "w", "2026-12-03", 1, "reels", "Second")
        self.text = self.core.revise_text("b", "B text", "Klava")
        self.core.bind_message("telegram", "42", "100", "b", "text_review",
                               text_revision=self.text["revision"])

    def tearDown(self):
        self.core.close(); self.temp.cleanup()

    def test_approval_reply_cannot_touch_other_item(self):
        result = route_reply(self.core, "42", "100", "Утверждаю", "Tata")
        self.assertEqual(result["item_id"], "b")
        self.assertEqual(self.core.item("a")["approvals"], [])

    def test_revision_request_is_scoped(self):
        result = route_reply(self.core, "42", "100", "Перепиши начало живее", "Tata")
        self.assertEqual(result["action"], "revision_requested")
        self.assertEqual(self.core.item("b")["state"], "blocked")

    def test_unbound_reply_is_discouraged(self):
        with self.assertRaisesRegex(ValueError, "not attached"):
            route_reply(self.core, "42", "999", "Утверждаю", "Tata")

    def test_card_exposes_stable_identity(self):
        card = material_card(self.core.item("b"), self.text["revision"])
        self.assertIn("МАТЕРИАЛ b", card)
        self.assertIn("Версия текста: 1", card)

    def test_attachment_name_cannot_escape_storage(self):
        target = safe_attachment_target(Path(self.temp.name), "42", "../../secret.mp4")
        self.assertEqual(target.suffix, ".mp4")
        self.assertEqual(target.parent.name, "inbox_files")
