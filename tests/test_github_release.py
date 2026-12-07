import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from coordinator.github_release import queue_autopost, queue_autopost_bundle


class GithubRelease(unittest.TestCase):
    def test_default_repository_matches_media_queue_owner(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / "reel.mp4"; video.write_bytes(b"video")
            cover = root / "cover.jpg"; cover.write_bytes(b"cover")
            replies = [
                {"object": {"sha": "parent"}}, {"tree": {"sha": "base"}},
                {"sha": "v"}, {"sha": "c"}, {"sha": "m"}, {"sha": "tree"},
                {"sha": "commit"}, {}, {},
            ]
            with patch.dict(os.environ, {}, clear=True), \
                 patch("coordinator.github_release._call", side_effect=replies) as call:
                queue_autopost("slot", video, cover, "caption", "gate", token="secret")
            self.assertIn("/repos/redkova13-ai/content-os/", call.call_args_list[0].args[1])

    def test_commits_atomic_bundle_then_dispatches(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / "reel.mp4"; video.write_bytes(b"video")
            cover = root / "cover.jpg"; cover.write_bytes(b"cover")
            replies = [
                {"object": {"sha": "parent"}}, {"tree": {"sha": "base"}},
                {"sha": "blob-video"}, {"sha": "blob-cover"}, {"sha": "blob-manifest"},
                {"sha": "tree"}, {"sha": "commit"}, {}, {},
            ]
            with patch("coordinator.github_release._call", side_effect=replies) as call:
                result = queue_autopost("slot-1", video, cover, "caption", "gate-2",
                                        token="secret", repository="owner/repo")
            self.assertEqual(result["commit"], "commit")
            self.assertEqual(result["manifest"]["networks"]["ig"]["cover"], "cover.jpg")
            self.assertEqual(set(result["manifest"]["networks"]), {"ig", "tg", "fb"})
            tree_body = call.call_args_list[5].args[3]
            paths = {item["path"] for item in tree_body["tree"]}
            self.assertEqual(paths, {"queue/slot-1/reel.mp4", "queue/slot-1/cover.jpg",
                                     "queue/slot-1/manifest.json"})
            self.assertIn("/actions/workflows/autopost.yml/dispatches",
                          call.call_args_list[-1].args[1])

    def test_carousel_bundle_preserves_order_and_has_no_reels_cover(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            first = root / "01.jpg"; first.write_bytes(b"one")
            second = root / "02.jpg"; second.write_bytes(b"two")
            replies = [
                {"object": {"sha": "parent"}}, {"tree": {"sha": "base"}},
                {"sha": "one"}, {"sha": "two"}, {"sha": "manifest"},
                {"sha": "tree"}, {"sha": "commit"}, {}, {},
            ]
            with patch("coordinator.github_release._call", side_effect=replies):
                result = queue_autopost_bundle(
                    "carousel", [first, second], "caption", "gate-2",
                    networks=["ig", "tg"], token="secret", repository="owner/repo",
                )
            manifest = result["manifest"]
            self.assertEqual(manifest["networks"]["ig"]["media"], ["01.jpg", "02.jpg"])
            self.assertNotIn("cover", manifest["networks"]["ig"])
            self.assertEqual(set(manifest["networks"]), {"ig", "tg"})


if __name__ == "__main__":
    unittest.main()
