"""Tests for the allow-listed Google Drive photobank downloader."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from coordinator.drive_assets import download_image, load_catalog


class Response:
    def __init__(self, data):
        self.data = data
        self.offset = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        if self.offset >= len(self.data):
            return b""
        end = len(self.data) if size < 0 else self.offset + size
        chunk = self.data[self.offset:end]
        self.offset += len(chunk)
        return chunk


class DriveAssetsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.catalog = self.root / "catalog.json"
        self.catalog.write_text(json.dumps({"files": [{
            "id": "approved_file_123", "name": "photo.png", "mime_type": "image/png"
        }]}), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_downloads_approved_png_atomically(self):
        target = self.root / "cache" / "photo.png"
        with patch("coordinator.drive_assets.urllib.request.urlopen",
                   return_value=Response(b"\x89PNG\r\n\x1a\ncontents")):
            self.assertEqual(download_image("approved_file_123", self.catalog, target), target)
        self.assertTrue(target.read_bytes().startswith(b"\x89PNG"))

    def test_rejects_unlisted_file_without_network(self):
        with patch("coordinator.drive_assets.urllib.request.urlopen") as opener:
            with self.assertRaisesRegex(ValueError, "not in the approved"):
                download_image("unknown_file_123", self.catalog, self.root / "no.png")
        opener.assert_not_called()

    def test_rejects_non_image_response(self):
        with patch("coordinator.drive_assets.urllib.request.urlopen",
                   return_value=Response(b"<html>permission denied</html>")):
            with self.assertRaisesRegex(ValueError, "not a PNG or JPEG"):
                download_image("approved_file_123", self.catalog, self.root / "bad.png")

    def test_catalog_rejects_malformed_ids(self):
        self.catalog.write_text(json.dumps({"files": [{
            "id": "../bad", "mime_type": "image/png"
        }]}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "invalid file id"):
            load_catalog(self.catalog)


if __name__ == "__main__":
    unittest.main()
