#!/usr/bin/env python3
"""Direct publication adapters for Core v2 (no GitHub Raw media hosting)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import mimetypes
from pathlib import Path
import subprocess
import time
import urllib.parse
import urllib.request
import uuid

try:
    from core_v2 import CoreV2
    from publisher_v2 import Receipt
except ModuleNotFoundError:
    from .core_v2 import CoreV2
    from .publisher_v2 import Receipt


def channel_payload(payload: dict, channel: str) -> dict:
    value = (payload.get("channels") or {}).get(channel)
    if not isinstance(value, dict):
        raise ValueError(f"publication payload has no {channel} contract")
    return value


class MediaURLs:
    def __init__(self, core: CoreV2, storage: Path, public_base: str):
        self.core, self.storage = core, Path(storage).resolve()
        self.public_base = public_base.rstrip("/")
        if not self.public_base.startswith("https://"):
            raise ValueError("public media base must use HTTPS")

    def create(self, value: str, minutes: int = 60) -> str:
        path = Path(value).resolve()
        if self.storage not in path.parents or not path.is_file():
            raise ValueError("publication media is outside v2 storage")
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        expires = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
        token = self.core.issue_media_grant(str(path), content_type, expires)
        return f"{self.public_base}/v2/media/{token}"


class TelegramAdapter:
    """Upload local approved media directly to Telegram."""
    def __init__(self, api, chat_id: str):
        self.api, self.chat_id = api, str(chat_id)

    def __call__(self, payload: dict, item_id: str) -> Receipt:
        spec = channel_payload(payload, "telegram")
        text = str(spec.get("text") or "")
        media = [Path(value) for value in spec.get("media") or []]
        if not media:
            result = self.api.call("sendMessage", {"chat_id": self.chat_id, "text": text})
        elif len(media) == 1:
            if not media[0].is_file():
                raise ValueError("Telegram media file is missing")
            method = "sendVideo" if media[0].suffix.lower() in {".mp4", ".mov", ".m4v"} else "sendPhoto"
            field = "video" if method == "sendVideo" else "photo"
            fields = {"chat_id": self.chat_id, "caption": text}
            if method == "sendVideo":
                fields["supports_streaming"] = "true"
                dimensions = video_dimensions(media[0])
                if dimensions:
                    fields.update({"width": str(dimensions[0]), "height": str(dimensions[1])})
            result = self.api.upload(method, fields, {field: media[0]})
        else:
            if any(not path.is_file() for path in media):
                raise ValueError("Telegram album file is missing")
            group = [{"type": "photo", "media": f"attach://f{i}", **({"caption": text} if i == 0 else {})}
                     for i in range(len(media))]
            result = self.api.upload("sendMediaGroup", {"chat_id": self.chat_id,
                                     "media": json.dumps(group, ensure_ascii=False)},
                                     {f"f{i}": path for i, path in enumerate(media)})
        if isinstance(result, list):
            ids = [str(item.get("message_id")) for item in result if item.get("message_id")]
            if not ids: raise ValueError("Telegram returned no message receipt")
            return Receipt(",".join(ids))
        message_id = str((result or {}).get("message_id") or "")
        if not message_id: raise ValueError("Telegram returned no message receipt")
        return Receipt(message_id)


def video_dimensions(path: Path) -> tuple[int, int] | None:
    """Read display dimensions without transcoding or changing aspect ratio."""
    try:
        run = subprocess.run([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path),
        ], capture_output=True, text=True, timeout=15, check=False)
        width, height = run.stdout.strip().split("x", 1)
        parsed = int(width), int(height)
        return parsed if min(parsed) > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


class TelegramHTTP:
    def __init__(self, token: str):
        self.base = f"https://api.telegram.org/bot{token.strip()}"

    def call(self, method: str, payload: dict) -> object:
        request = urllib.request.Request(f"{self.base}/{method}",
            data=json.dumps(payload, ensure_ascii=False).encode(), method="POST",
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=120) as response:
            result = json.loads(response.read())
        if not result.get("ok"): raise ValueError(f"Telegram {method} failed")
        return result["result"]

    def upload(self, method: str, fields: dict, files: dict[str, Path]) -> object:
        boundary = "----contentos" + uuid.uuid4().hex
        chunks = []
        for key, value in fields.items():
            chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode())
        for key, path in files.items():
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"; filename=\"{path.name}\"\r\nContent-Type: {ctype}\r\n\r\n".encode())
            chunks.extend([path.read_bytes(), b"\r\n"])
        chunks.append(f"--{boundary}--\r\n".encode())
        request = urllib.request.Request(f"{self.base}/{method}", data=b"".join(chunks), method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(request, timeout=180) as response:
            result = json.loads(response.read())
        if not result.get("ok"): raise ValueError(f"Telegram {method} failed")
        return result["result"]


class MetaHTTP:
    def __init__(self, token: str, version: str = "v21.0"):
        self.token, self.base = token, f"https://graph.facebook.com/{version}"

    def post(self, path: str, **fields) -> dict:
        fields["access_token"] = self.token
        request = urllib.request.Request(self.base + path,
            data=urllib.parse.urlencode(fields).encode(), method="POST")
        with urllib.request.urlopen(request, timeout=180) as response:
            result = json.loads(response.read())
        if result.get("error"): raise ValueError(str(result["error"].get("message")))
        return result

    def get(self, path: str, **fields) -> dict:
        fields["access_token"] = self.token
        url = self.base + path + "?" + urllib.parse.urlencode(fields)
        with urllib.request.urlopen(url, timeout=120) as response:
            result = json.loads(response.read())
        if result.get("error"): raise ValueError(str(result["error"].get("message")))
        return result


class InstagramAdapter:
    def __init__(self, api: MetaHTTP, ig_user_id: str, media_urls: MediaURLs,
                 wait_seconds: float = 5, max_polls: int = 48):
        self.api, self.ig_user_id, self.media_urls = api, str(ig_user_id), media_urls
        self.wait_seconds, self.max_polls = wait_seconds, max_polls

    def _wait(self, container: str) -> None:
        for _ in range(self.max_polls):
            status = self.api.get(f"/{container}", fields="status_code").get("status_code")
            if status == "FINISHED": return
            if status == "ERROR": raise ValueError("Instagram container failed")
            time.sleep(self.wait_seconds)
        raise TimeoutError("Instagram container timed out")

    def __call__(self, payload: dict, item_id: str) -> Receipt:
        spec = channel_payload(payload, "instagram")
        text = str(spec.get("text") or "")
        media = [str(x) for x in spec.get("media") or []]
        if not media: raise ValueError("Instagram media is missing")
        urls = [self.media_urls.create(value) for value in media]
        if len(urls) > 1:
            children = [self.api.post(f"/{self.ig_user_id}/media", image_url=url,
                                      is_carousel_item="true")["id"] for url in urls]
            container = self.api.post(f"/{self.ig_user_id}/media", media_type="CAROUSEL",
                                      children=",".join(children), caption=text)["id"]
        elif Path(media[0]).suffix.lower() in {".mp4", ".mov", ".m4v"}:
            fields = {"media_type": "REELS", "video_url": urls[0], "caption": text,
                      "share_to_feed": "true"}
            if spec.get("cover"):
                fields["cover_url"] = self.media_urls.create(str(spec["cover"]))
            container = self.api.post(f"/{self.ig_user_id}/media", **fields)["id"]
        else:
            container = self.api.post(f"/{self.ig_user_id}/media", image_url=urls[0], caption=text)["id"]
        self._wait(container)
        media_id = str(self.api.post(f"/{self.ig_user_id}/media_publish", creation_id=container)["id"])
        verified = self.api.get(f"/{media_id}", fields="id,permalink")
        if str(verified.get("id")) != media_id:
            raise ValueError("Instagram receipt verification failed")
        return Receipt(media_id, verified.get("permalink"), True)


class FacebookAdapter:
    def __init__(self, api: MetaHTTP, page_id: str, media_urls: MediaURLs):
        self.api, self.page_id, self.media_urls = api, str(page_id), media_urls

    def __call__(self, payload: dict, item_id: str) -> Receipt:
        spec = channel_payload(payload, "facebook")
        text = str(spec.get("text") or "")
        media = [str(x) for x in spec.get("media") or []]
        if not media:
            raise ValueError("Facebook media is missing")
        urls = [self.media_urls.create(value) for value in media]
        if len(media) > 1:
            if any(Path(value).suffix.lower() in {".mp4", ".mov", ".m4v"} for value in media):
                raise ValueError("Facebook mixed/video carousel is not supported")
            photo_ids = [str(self.api.post(f"/{self.page_id}/photos", url=url,
                                           published="false")["id"]) for url in urls]
            attached = json.dumps([{"media_fbid": value} for value in photo_ids])
            result = self.api.post(f"/{self.page_id}/feed", message=text, attached_media=attached)
            external_id = str(result.get("id") or "")
        elif Path(media[0]).suffix.lower() in {".mp4", ".mov", ".m4v"}:
            result = self.api.post(f"/{self.page_id}/videos", file_url=urls[0], description=text)
            external_id = str(result.get("id") or "")
        else:
            result = self.api.post(f"/{self.page_id}/photos", url=urls[0], caption=text, published="true")
            external_id = str(result.get("post_id") or result.get("id") or "")
        if not external_id: raise ValueError("Facebook returned no publication receipt")
        verified = self.api.get(f"/{external_id}", fields="id,permalink_url")
        if not verified.get("id"): raise ValueError("Facebook receipt verification failed")
        return Receipt(external_id, verified.get("permalink_url"), True)
