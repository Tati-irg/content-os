import tempfile
from pathlib import Path
import unittest

from coordinator.core_v2 import CoreV2
from coordinator.telegram_runtime_v2 import TelegramRuntimeV2, media_from_message


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def download(self, file_id, target):
        target.write_bytes(b"video")
        return target

    def send_message(self, chat_id, text, thread_id=None):
        self.sent.append((chat_id, text, thread_id))
        return 700


class TelegramRuntimeV2Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.core = CoreV2(root / "v2.sqlite3"); self.core.init()
        self.core.create_week("w", "2026-11-30")
        self.core.add_item("a", "w", "2026-12-02", 1, "reels", "A")
        self.text = self.core.revise_text("a", "text", "Klava")
        self.api = FakeTelegram()
        self.runtime = TelegramRuntimeV2(self.core, self.api, root, "-100", {"42"})

    def tearDown(self):
        self.core.close(); self.temp.cleanup()

    def update(self, update_id=1, **message):
        value = {"message_id": 10, "chat": {"id": -100}, "from": {"id": 42}, **message}
        return {"update_id": update_id, "message": value}

    def test_unbound_video_is_downloaded_and_saved_for_director(self):
        result = self.runtime.handle_update(self.update(
            video={"file_id": "file", "file_name": "reel.mp4"}, caption="готовый Reels"
        ))
        self.assertEqual(result["action"], "inbox_saved")
        row = self.core.db.execute("SELECT * FROM inbox_items").fetchone()
        self.assertTrue(Path(row["attachment_path"]).is_file())
        self.assertEqual(row["text"], "готовый Reels")

    def test_duplicate_update_does_not_download_or_create_again(self):
        first = self.runtime.handle_update(self.update(text="idea"))
        second = self.runtime.handle_update(self.update(text="idea"))
        self.assertEqual(first["inbox_id"], second["inbox_id"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(self.core.db.execute("SELECT COUNT(*) FROM inbox_items").fetchone()[0], 1)

    def test_unauthorized_sender_is_rejected_without_checkpoint(self):
        update = self.update(text="idea"); update["message"]["from"]["id"] = 99
        with self.assertRaisesRegex(ValueError, "not authorized"):
            self.runtime.handle_update(update)
        self.assertIsNone(self.core.update_result("telegram", "1"))

    def test_card_reply_targets_bound_item(self):
        message_id = self.runtime.send_item_card("a", 12, self.text["revision"])
        result = self.runtime.handle_update(self.update(
            2, message_id=11, text="Утверждаю", reply_to_message={"message_id": message_id}
        ))
        self.assertEqual(result["item_id"], "a")
        self.assertEqual(result["action"], "approved")

    def test_attachment_reply_links_file_to_bound_item(self):
        message_id = self.runtime.send_item_card("a", 12, self.text["revision"])
        result = self.runtime.handle_update(self.update(
            3, message_id=12, document={"file_id": "doc", "file_name": "notes.pdf"},
            caption="источник", reply_to_message={"message_id": message_id}
        ))
        self.assertEqual(result["action"], "attachment_linked")
        link = self.core.db.execute("SELECT * FROM inbox_links").fetchone()
        self.assertEqual(link["item_id"], "a")

    def test_largest_photo_is_selected(self):
        kind, item = media_from_message({"photo": [{"file_id": "small"}, {"file_id": "large"}]})
        self.assertEqual((kind, item["file_id"]), ("image", "large"))


if __name__ == "__main__":
    unittest.main()
