"""Telegram publication keeps the phone video's visible aspect ratio."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from publisher_gh import publish


class Completed:
    stdout = json.dumps({
        "streams": [{"width": 1920, "height": 1080,
                     "side_data_list": [{"rotation": -90}]}],
        "format": {"duration": "61.2"},
    })


class TelegramVideo(unittest.TestCase):
    def test_rotated_phone_video_sends_visible_dimensions(self):
        with TemporaryDirectory() as tmp:
            video = Path(tmp) / "reels.mp4"
            video.write_bytes(b"video")
            with patch.object(publish.subprocess, "run", return_value=Completed()), \
                 patch.object(publish, "http_post_form", return_value={
                     "ok": True, "result": {"message_id": 7},
                 }) as send, \
                 patch.dict(publish.os.environ, {
                     "TG_BOT_TOKEN": "token", "TG_CHAT_ID": "chat",
                 }, clear=False):
                self.assertEqual(publish.pub_tg("caption", [str(video)]), "OK message_id=7")
            fields = send.call_args.args[1]
            self.assertEqual((fields["width"], fields["height"]), ("1080", "1920"))
            self.assertEqual(fields["duration"], "61")
            self.assertEqual(fields["supports_streaming"], "true")


if __name__ == "__main__":
    unittest.main()
