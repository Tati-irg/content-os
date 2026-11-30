import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from coordinator.visual_production import parse_visual_payload, produce_visuals


class VisualProductionTest(unittest.TestCase):
    def test_parses_plain_or_fenced_json(self):
        value = {"visual_specs": [{"name": "day-1", "spec": {}}]}
        raw = json.dumps(value)
        self.assertEqual(parse_visual_payload(raw), value)
        self.assertEqual(parse_visual_payload("```json\n" + raw + "\n```"), value)

    def test_requires_real_specs(self):
        with self.assertRaisesRegex(ValueError, "no visual_specs"):
            parse_visual_payload('{"visual_specs": []}')

    def test_failed_render_removes_partial_visual_set(self):
        payload = json.dumps({"visual_specs": [{"name": "day-1", "spec": {
            "template": "T02", "slides": [{"layout": "cover", "title": "x", "photo": "p1"}]
        }}]})
        with TemporaryDirectory() as tmp, \
             patch("coordinator.visual_production.load_catalog", return_value={"p1": {"mime_type": "image/jpeg"}}), \
             patch("coordinator.visual_production.download_image", side_effect=lambda _id, _cat, target: Path(target).write_bytes(b"photo")), \
             patch("coordinator.visual_production.subprocess.run") as run:
            run.return_value.returncode = 1
            run.return_value.stderr = "bad visual"
            run.return_value.stdout = ""
            with self.assertRaisesRegex(ValueError, "renderer failed"):
                produce_visuals(payload, Path(tmp), Path(tmp) / "catalog.json")
            self.assertFalse((Path(tmp) / "visual_files").exists())


if __name__ == "__main__":
    unittest.main()
