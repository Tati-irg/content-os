import tempfile
from pathlib import Path
import unittest

from coordinator.core_v2 import CoreV2
from coordinator.railway_start_v2 import build_adapters, required


class RailwayStartV2Test(unittest.TestCase):
    def test_required_rejects_empty_values(self):
        with self.assertRaisesRegex(ValueError, "MISSING"):
            required({"MISSING": "  "}, "MISSING")

    def test_adapter_factory_requires_separate_publish_destination(self):
        with tempfile.TemporaryDirectory() as value:
            root = Path(value)
            core = CoreV2(root / "core.sqlite3"); core.init()
            env = {
                "CONTENT_OS_V2_PUBLIC_URL": "https://example.test",
                "META_ACCESS_TOKEN": "meta", "INSTAGRAM_USER_ID": "ig",
                "FACEBOOK_PAGE_ID": "fb", "TELEGRAM_BOT_TOKEN": "tg",
                "TELEGRAM_CONTROL_CHAT_ID": "control",
            }
            with self.assertRaisesRegex(ValueError, "TELEGRAM_PUBLISH_CHAT_ID"):
                build_adapters(core, root, env)
            env["TELEGRAM_PUBLISH_CHAT_ID"] = "publish"
            self.assertEqual(set(build_adapters(core, root, env)),
                             {"telegram", "instagram", "facebook"})
            core.close()


if __name__ == "__main__":
    unittest.main()
