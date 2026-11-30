import json
import unittest

from coordinator.visual_production import parse_visual_payload


class VisualProductionTest(unittest.TestCase):
    def test_parses_plain_or_fenced_json(self):
        value = {"visual_specs": [{"name": "day-1", "spec": {}}]}
        raw = json.dumps(value)
        self.assertEqual(parse_visual_payload(raw), value)
        self.assertEqual(parse_visual_payload("```json\n" + raw + "\n```"), value)

    def test_requires_real_specs(self):
        with self.assertRaisesRegex(ValueError, "no visual_specs"):
            parse_visual_payload('{"visual_specs": []}')


if __name__ == "__main__":
    unittest.main()
