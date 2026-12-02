import unittest

from coordinator.contracts_v2 import build_prompt


class ContractsV2Test(unittest.TestCase):
    def test_prompt_contains_only_addressed_item(self):
        item = {"id": "a", "slot_date": "2026-12-02", "kind": "carousel", "title": "A"}
        work = {"stage": "draft", "instruction": "write it", "context": {"voice_rules": ["live"]}}
        prompt = build_prompt(item, work)
        self.assertIn("ONE ITEM ONLY", prompt)
        self.assertIn('"id": "a"', prompt)
        self.assertNotIn("item-b", prompt)

    def test_unknown_stage_is_blocked(self):
        with self.assertRaisesRegex(ValueError, "unsupported"):
            build_prompt({"id": "a"}, {"stage": "weekly_rewrite"})
