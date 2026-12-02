import tempfile
from pathlib import Path
import unittest

from coordinator.core_v2 import CoreV2


class CoreV2Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = CoreV2(Path(self.temp.name) / "v2.sqlite3")
        self.core.init()
        self.core.create_week("week-2026-49", "2026-11-30")
        self.core.add_item("item-a", "week-2026-49", "2026-12-02", 1, "carousel", "A")
        self.core.add_item("item-b", "week-2026-49", "2026-12-03", 1, "reels", "B")

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def prepare(self, item="item-a"):
        text = self.core.revise_text(item, f"text for {item}", "test")
        self.core.approve(item, "text", text["revision"], "Tata")
        visual = self.core.revise_visual(item, text["revision"], {"files": ["cover.png"]})
        self.core.approve(item, "visual", text["revision"], "Tata", visual_revision=visual["revision"])
        self.core.approve(item, "release", text["revision"], "Tata", visual_revision=visual["revision"])
        return text, visual

    def test_revision_isolated_to_explicit_item(self):
        self.core.revise_text("item-a", "changed A", "Tata")
        a = self.core.item("item-a")
        b = self.core.item("item-b")
        self.assertEqual(len(a["texts"]), 1)
        self.assertEqual(b["texts"], [])
        with self.assertRaisesRegex(ValueError, "explicit item_id"):
            self.core.revise_text("latest", "must not guess", "Tata")

    def test_week_is_calendar_not_revision_container(self):
        self.core.revise_text("item-a", "A v1", "Tata")
        self.core.revise_text("item-a", "A v2", "Tata")
        week = self.core.week("week-2026-49")
        self.assertEqual([x["id"] for x in week["items"]], ["item-a", "item-b"])
        self.assertNotIn("content", week)

    def test_visual_must_match_exact_text_revision(self):
        first = self.core.revise_text("item-a", "A v1", "test")
        visual = self.core.revise_visual("item-a", first["revision"], {"files": ["a.png"]})
        second = self.core.revise_text("item-a", "A v2", "test")
        with self.assertRaisesRegex(ValueError, "does not belong"):
            self.core.approve("item-a", "visual", second["revision"], "Tata",
                              visual_revision=visual["revision"])

    def test_release_requires_exact_approvals(self):
        text = self.core.revise_text("item-a", "A", "test")
        with self.assertRaisesRegex(ValueError, "text approval"):
            self.core.queue_publication("pub-a", "item-a", text["revision"], None,
                                        ["instagram"], {"caption": "x"})

    def test_partial_failure_retries_only_failed_channel(self):
        text, visual = self.prepare()
        payload = {"channels": {name: {"media": ["cover.png"]}
                                 for name in ("instagram", "telegram", "facebook")}}
        self.core.queue_publication("pub-a", "item-a", text["revision"], visual["revision"],
                                    ["instagram", "telegram", "facebook"], payload)
        ig = self.core.claim_channel("pub-a", "instagram")
        self.assertEqual(ig.attempt, 1)
        self.core.finish_channel("pub-a", "instagram", True, "ig-1", "https://ig/1")
        tg = self.core.claim_channel("pub-a", "telegram")
        self.core.finish_channel("pub-a", "telegram", False, error="timeout")
        self.assertIsNone(self.core.claim_channel("pub-a", "instagram"))
        retry = self.core.claim_channel("pub-a", "telegram")
        self.assertEqual(retry.attempt, 2)
        self.core.finish_channel("pub-a", "telegram", True, "tg-1", "https://tg/1")
        fb = self.core.claim_channel("pub-a", "facebook")
        self.core.finish_channel("pub-a", "facebook", True, "fb-1", "https://fb/1")
        publication = self.core.publication("pub-a")
        self.assertTrue(all(x["status"] == "succeeded" for x in publication["channels"]))
        self.assertEqual(self.core.item("item-a")["state"], "published")

    def test_inbox_attachment_is_persisted_and_explicitly_linked(self):
        saved = self.core.save_inbox("inbox-1", "telegram", "42", "image",
                                     "reference", "/data/intake/ref.jpg")
        self.assertEqual(saved["attachment_path"], "/data/intake/ref.jpg")
        self.core.link_inbox("inbox-1", "item-b", "visual_reference")
        link = self.core.db.execute("SELECT * FROM inbox_links").fetchone()
        self.assertEqual(link["item_id"], "item-b")

    def test_schedule_requires_timezone_and_only_due_channels_are_returned(self):
        text, visual = self.prepare()
        with self.assertRaisesRegex(ValueError, "timezone"):
            self.core.queue_publication("bad-time", "item-a", text["revision"], visual["revision"],
                                        ["instagram"], {"channels": {"instagram": {}}},
                                        "2026-12-03T13:00:00")
        self.core.queue_publication("pub-later", "item-a", text["revision"], visual["revision"],
                                    ["instagram"], {"channels": {"instagram": {}}},
                                    "2026-12-03T13:00:00+03:00")
        self.assertEqual(self.core.due_channels("2026-12-03T09:59:59+00:00"), [])
        due = self.core.due_channels("2026-12-03T10:00:00+00:00")
        self.assertEqual([(x["publication_id"], x["channel"]) for x in due],
                         [("pub-later", "instagram")])

    def test_publication_cannot_swap_approved_visual_file(self):
        text, visual = self.prepare()
        with self.assertRaisesRegex(ValueError, "outside approved"):
            self.core.queue_publication("wrong-visual", "item-a", text["revision"],
                visual["revision"], ["instagram"], {"channels": {
                    "instagram": {"media": ["different-cover.png"]},
                }})

    def test_reply_binding_resolves_exact_material(self):
        text = self.core.revise_text("item-b", "B v1", "test")
        self.core.bind_message("telegram", "chat", "901", "item-b", "text_review",
                               text_revision=text["revision"])
        binding = self.core.resolve_reply("telegram", "chat", "901")
        self.assertEqual(binding["item_id"], "item-b")
        with self.assertRaisesRegex(ValueError, "not attached"):
            self.core.resolve_reply("telegram", "chat", "999")

    def test_work_order_rejects_whole_week_context(self):
        with self.assertRaisesRegex(ValueError, "unsupported"):
            self.core.queue_work("work-a", "item-a", "draft", "write A",
                                 {"all_materials": ["item-a", "item-b"]})

    def test_work_order_is_item_scoped_and_immutable_after_success(self):
        text = self.core.revise_text("item-a", "source A", "test")
        queued = self.core.queue_work("work-a", "item-a", "science", "check A",
                                      {"facts": ["claim"]}, text["revision"])
        self.assertEqual(queued["item_id"], "item-a")
        claimed = self.core.claim_work("work-a")
        self.assertEqual(claimed["attempts"], 1)
        done = self.core.finish_work("work-a", "checked A")
        self.assertEqual(done["status"], "succeeded")
        self.assertIsNone(self.core.claim_work("work-a"))

    def test_work_order_failure_retries_without_creating_new_item_revision(self):
        self.core.queue_work("work-b", "item-b", "draft", "write B", {})
        self.core.claim_work("work-b")
        failed = self.core.finish_work("work-b", error="temporary Gemini outage")
        self.assertEqual(failed["status"], "retry")
        self.assertEqual(self.core.item("item-b")["texts"], [])

    def test_state_machine_rejects_shortcuts_and_published_rewrites(self):
        with self.assertRaisesRegex(ValueError, "forbidden"):
            self.core.set_item_state("item-a", "published", "skip all approvals")
        self.core.set_item_state("item-a", "blocked", "needs source")
        self.core.set_item_state("item-a", "text_review", "source supplied")

    def test_rejection_is_scoped_to_exact_item(self):
        a = self.core.revise_text("item-a", "A", "test")
        self.core.reject("item-a", "text", a["revision"], "Tata", "rewrite A only")
        self.assertEqual(self.core.item("item-a")["state"], "blocked")
        self.assertEqual(self.core.item("item-b")["state"], "draft")


if __name__ == "__main__":
    unittest.main()
