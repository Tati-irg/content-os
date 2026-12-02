from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from coordinator.channel_adapters_v2 import MediaURLs, TelegramAdapter, InstagramAdapter, FacebookAdapter
from coordinator.core_v2 import CoreV2


class FakeTelegram:
    def call(self, method, payload): return {"message_id": 10}
    def upload(self, method, fields, files):
        self.upload_fields = fields
        return {"message_id": 11}


class FakeMeta:
    def __init__(self): self.posts = []; self.counter = 0
    def post(self, path, **fields):
        self.posts.append((path, fields)); self.counter += 1
        if path.endswith("/media_publish"): return {"id": "ig-media"}
        if path.endswith("/videos"): return {"id": "fb-video"}
        if path.endswith("/feed"): return {"id": "fb-carousel"}
        return {"id": f"container-{self.counter}", "post_id": "fb-post"}
    def get(self, path, **fields):
        if path.startswith("/container-"): return {"status_code": "FINISHED"}
        if path == "/ig-media": return {"id": "ig-media", "permalink": "https://ig/post"}
        return {"id": path.strip("/"), "permalink_url": "https://fb/post"}


class ChannelAdaptersV2Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)
        self.core = CoreV2(self.root / "core.sqlite3"); self.core.init()
        self.video = self.root / "publish" / "video.mp4"; self.video.parent.mkdir(); self.video.write_bytes(b"video")
        self.cover = self.root / "publish" / "cover.jpg"; self.cover.write_bytes(b"jpg")
        self.urls = MediaURLs(self.core, self.root, "https://content.example")

    def tearDown(self): self.core.close(); self.temp.cleanup()

    def test_media_url_uses_temporary_grant_not_github(self):
        url = self.urls.create(str(self.video))
        self.assertTrue(url.startswith("https://content.example/v2/media/"))
        self.assertNotIn("github", url)

    def test_telegram_upload_returns_message_receipt(self):
        api = FakeTelegram(); adapter = TelegramAdapter(api, "chat")
        receipt = adapter({"channels": {"telegram": {"text": "x", "media": [str(self.video)]}}}, "a")
        self.assertEqual(receipt.external_id, "11")
        self.assertEqual(api.upload_fields["supports_streaming"], "true")

    def test_instagram_reel_is_verified_after_publish(self):
        meta = FakeMeta(); adapter = InstagramAdapter(meta, "ig", self.urls, wait_seconds=0)
        receipt = adapter({"channels": {"instagram": {"text": "x", "media": [str(self.video)],
                          "cover": str(self.cover)}}}, "a")
        self.assertEqual((receipt.external_id, receipt.public_url), ("ig-media", "https://ig/post"))
        self.assertTrue(any("cover_url" in fields for _, fields in meta.posts))

    def test_facebook_video_is_verified(self):
        receipt = FacebookAdapter(FakeMeta(), "page", self.urls)(
            {"channels": {"facebook": {"text": "x", "media": [str(self.video)]}}}, "a")
        self.assertEqual(receipt.external_id, "fb-video")

    def test_facebook_image_carousel_is_verified(self):
        first = self.root / "publish" / "one.png"; first.write_bytes(b"png")
        second = self.root / "publish" / "two.png"; second.write_bytes(b"png")
        api = FakeMeta()
        receipt = FacebookAdapter(api, "page", self.urls)(
            {"channels": {"facebook": {"text": "x", "media": [str(first), str(second)]}}}, "a")
        self.assertTrue(receipt.verified)
        self.assertTrue(any(path == "/page/feed" for path, _ in api.posts))

    def test_media_outside_storage_is_rejected(self):
        outside = Path("/tmp/outside-adapter-v2.mp4"); outside.write_bytes(b"x")
        try:
            with self.assertRaisesRegex(ValueError, "outside"):
                self.urls.create(str(outside))
        finally: outside.unlink(missing_ok=True)


if __name__ == "__main__": unittest.main()
