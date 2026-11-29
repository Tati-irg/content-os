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


if __name__ == "__main__":
    unittest.main()
