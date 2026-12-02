import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

from coordinator import gemini_role


class GeminiRole(unittest.TestCase):
    def test_protocols_exist_for_every_stage(self):
        for stage, names in gemini_role.ROLE_FILES.items():
            text = gemini_role.stage_instructions(stage)
            self.assertTrue(text.strip(), stage)
            for name in names:
                self.assertIn(name, text)

    def test_missing_key_is_blocked(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "GEMINI_API_KEY"):
                gemini_role.call_gemini("test", "hello", False)

    def test_artifacts_are_read(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.txt"
            path.write_text("prior result", encoding="utf-8")
            value = gemini_role.prior_artifacts({"artifacts": [{"stage": "x", "path": str(path)}]})
            self.assertIn("prior result", value)

    def test_visual_references_are_attached_as_images(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "intake" / "visual" / "references"
            directory.mkdir(parents=True)
            (directory / "cover.jpg").write_bytes(b"jpeg-reference")
            with mock.patch.dict(os.environ, {"CONTENT_OS_STATE_DIR": tmp}):
                parts = gemini_role.visual_reference_parts()
            self.assertEqual(parts[0]["text"], "ВИЗУАЛЬНЫЙ РЕФЕРЕНС: cover.jpg")
            self.assertEqual(parts[1]["inline_data"]["mime_type"], "image/jpeg")
            self.assertTrue(parts[1]["inline_data"]["data"])

    def test_caption_nonduplication_is_a_permanent_decision(self):
        decisions = (gemini_role.ROOT / "docs" / "content-os" / "DECISIONS.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("CAPTION-01", decisions)
        self.assertIn("не пересказывает", decisions)

    def test_case_style_is_loaded_for_content_roles(self):
        for stage in ("plan06", "text07", "factcheck08", "text07_final"):
            instructions = gemini_role.stage_instructions(stage)
            self.assertIn("CASE_STYLE.md", instructions)
            self.assertIn("живая история", instructions)

        decisions = (gemini_role.ROOT / "docs" / "content-os" / "DECISIONS.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("CASE-STYLE-01", decisions)

    def test_living_voice_rules_are_permanent(self):
        profile = (gemini_role.ROOT / "docs" / "content-os" / "VOICE_PROFILE.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("Сначала живой человек", profile)
        self.assertIn("любого психолога", profile)

        decisions = (gemini_role.ROOT / "docs" / "content-os" / "DECISIONS.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("LIVING-VOICE-01", decisions)

    def test_text_roles_allow_remaining_week_after_dates_have_passed(self):
        source = (gemini_role.ROOT / "coordinator" / "gemini_role.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("Уже прошедшие даты не восстанавливай", source)
        self.assertIn("Не требуй ровно", source)


if __name__ == "__main__":
    unittest.main()
