from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from coordinator.core_v2 import CoreV2
from coordinator.publisher_v2 import PublisherV2, Receipt


class PublisherV2Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = CoreV2(Path(self.temp.name) / "v2.sqlite3"); self.core.init()
        self.core.create_week("w", "2026-11-30")
        self.core.add_item("a", "w", "2026-12-02", 1, "reels", "A")
        text = self.core.revise_text("a", "text", "test")
        self.core.approve("a", "text", text["revision"], "Tata")
        visual = self.core.revise_visual("a", text["revision"], {"files": ["video.mp4"]})
        self.core.approve("a", "visual", text["revision"], "Tata", visual_revision=visual["revision"])
        self.core.approve("a", "release", text["revision"], "Tata", visual_revision=visual["revision"])
        self.core.queue_publication("pub", "a", text["revision"], visual["revision"],
                                    ["instagram", "telegram"], {"channels": {
                                        "instagram": {"text": "caption", "media": ["video.mp4"]},
                                        "telegram": {"text": "caption", "media": ["video.mp4"]},
                                    }})

    def tearDown(self):
        self.core.close(); self.temp.cleanup()

    def test_successful_channel_is_not_called_when_other_channel_retries(self):
        calls = {"instagram": 0, "telegram": 0}
        def instagram(payload, item):
            calls["instagram"] += 1; return Receipt("ig-1", "https://ig/1")
        def telegram(payload, item):
            calls["telegram"] += 1
            if calls["telegram"] == 1: raise OSError("temporary")
            return Receipt("tg-1", "https://tg/1")
        worker = PublisherV2(self.core, {"instagram": instagram, "telegram": telegram})
        worker.run_due(); worker.run_due()
        self.assertEqual(calls, {"instagram": 1, "telegram": 2})
        self.assertTrue(all(x["status"] == "succeeded" for x in self.core.publication("pub")["channels"]))

    def test_unverified_receipt_is_not_success(self):
        worker = PublisherV2(self.core, {
            "instagram": lambda p, i: Receipt("container", verified=False),
            "telegram": lambda p, i: Receipt("tg-1"),
        })
        worker.run_due()
        states = {x["channel"]: x for x in self.core.publication("pub")["channels"]}
        self.assertEqual(states["instagram"]["status"], "retry")
        self.assertEqual(states["telegram"]["status"], "succeeded")

    def test_missing_adapter_is_failed_not_skipped(self):
        PublisherV2(self.core, {}).run_due()
        self.assertTrue(all(x["status"] == "failed" for x in self.core.publication("pub")["channels"]))

    def test_expired_running_claim_is_recovered(self):
        self.core.claim_channel("pub", "instagram", lease_seconds=1)
        future = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
        called = []
        worker = PublisherV2(self.core, {
            "instagram": lambda p, i: (called.append(i) or Receipt("ig-1")),
            "telegram": lambda p, i: Receipt("tg-1"),
        })
        worker.run_due(future)
        self.assertEqual(called, ["a"])
        channels = {x["channel"]: x for x in self.core.publication("pub")["channels"]}
        self.assertEqual(channels["instagram"]["attempts"], 2)


if __name__ == "__main__":
    unittest.main()
