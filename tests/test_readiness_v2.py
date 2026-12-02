import tempfile
from pathlib import Path
import unittest

from coordinator.readiness_v2 import build_report


class ReadinessV2Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_report_never_exposes_secret_values(self):
        secret = "super-secret-token"
        env = {
            "TELEGRAM_BOT_TOKEN": secret,
            "CONTENT_OS_TELEGRAM_CONFIG_JSON":
                '{"control_chat_id":"-1001","allowed_user_ids":[42]}',
        }
        report = build_report(self.root, env)
        self.assertTrue(report["shadow_ready"])
        self.assertFalse(report["publish_config_ready"])
        self.assertNotIn(secret, str(report))

    def test_publish_ready_requires_https_and_all_channel_identity(self):
        env = {
            "TELEGRAM_BOT_TOKEN": "x", "TELEGRAM_CONTROL_CHAT_ID": "-1",
            "TELEGRAM_ALLOWED_USER_IDS": "42", "META_ACCESS_TOKEN": "m",
            "INSTAGRAM_USER_ID": "i", "FACEBOOK_PAGE_ID": "f",
            "TELEGRAM_PUBLISH_CHAT_ID": "p",
            "CONTENT_OS_V2_PUBLIC_URL": "https://content.example",
        }
        report = build_report(self.root, env)
        self.assertTrue(report["publish_config_ready"])
        self.assertFalse(report["live_cutover_authorized"])

    def test_live_flag_is_reported_but_does_not_replace_checks(self):
        report = build_report(self.root, {"CONTENT_OS_V2_LIVE": "YES"})
        self.assertTrue(report["live_cutover_authorized"])
        self.assertFalse(report["shadow_ready"])


if __name__ == "__main__":
    unittest.main()
