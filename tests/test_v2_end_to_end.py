from pathlib import Path
import tempfile
import unittest

from coordinator.core_v2 import CoreV2
from coordinator.publisher_v2 import PublisherV2, Receipt


class CoreV2EndToEndDrill(unittest.TestCase):
    """One restart/failure drill covering the complete deterministic spine."""

    def test_exact_revision_survives_restart_and_partial_channel_failure(self):
        with tempfile.TemporaryDirectory() as value:
            db = Path(value) / "core.sqlite3"
            core = CoreV2(db); core.init()
            core.create_week("week", "2026-12-07")
            core.add_item("case", "week", "2026-12-08", 1, "carousel", "Кейс")
            source = Path(value) / "inbox" / "voice.ogg"
            source.parent.mkdir(); source.write_bytes(b"voice")
            core.save_inbox("source", "telegram", "700", "voice", "идея", str(source))
            core.link_inbox("source", "case", "source")
            text = core.revise_text("case", "Живой текст", "Klava")
            core.approve("case", "text", text["revision"], "Tata")
            visual = core.revise_visual("case", text["revision"], {
                "files": ["slide-1.png", "slide-2.png"], "quality": "passed",
            })
            core.approve("case", "visual", text["revision"], "Tata",
                         visual_revision=visual["revision"])
            core.approve("case", "release", text["revision"], "Tata",
                         visual_revision=visual["revision"])
            core.queue_publication("release", "case", text["revision"], visual["revision"],
                ["instagram", "facebook", "telegram"], {"channels": {
                    name: {"text": "новый слой", "media": ["slide-1.png", "slide-2.png"]}
                    for name in ("instagram", "facebook", "telegram")
                }})
            core.close()

            core = CoreV2(db); core.init()
            calls = {name: 0 for name in ("instagram", "facebook", "telegram")}
            def adapter(name):
                def publish(payload, item_id):
                    calls[name] += 1
                    if name == "facebook" and calls[name] == 1:
                        raise OSError("temporary Meta failure")
                    self.assertEqual(item_id, "case")
                    self.assertIn(name, payload["channels"])
                    return Receipt(f"{name}-id", f"https://example/{name}")
                return publish
            worker = PublisherV2(core, {name: adapter(name) for name in calls})
            worker.run_due()
            first = {row["channel"]: row["status"] for row in core.publication("release")["channels"]}
            self.assertEqual(first, {"facebook": "retry", "instagram": "succeeded",
                                     "telegram": "succeeded"})
            worker.run_due()
            self.assertEqual(calls, {"instagram": 1, "facebook": 2, "telegram": 1})
            self.assertEqual(core.item("case")["state"], "published")
            self.assertEqual(core.inbox(("linked",))[0]["id"], "source")
            core.close()


if __name__ == "__main__":
    unittest.main()
