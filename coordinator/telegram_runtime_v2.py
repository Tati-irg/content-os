#!/usr/bin/env python3
"""Authenticated Telegram transport for Core v2.

The runtime is wired only through the guarded v2 entrypoint. The default
Railway selector remains on legacy until an explicit, two-flag cutover.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import urllib.parse
import urllib.request

try:
    from core_v2 import CoreV2
    from telegram_v2 import material_card, route_reply, safe_attachment_target
except ModuleNotFoundError:
    from .core_v2 import CoreV2
    from .telegram_v2 import material_card, route_reply, safe_attachment_target


MAX_FILE_BYTES = 100 * 1024 * 1024


class TelegramAPI:
    def __init__(self, token: str):
        token = token.strip()
        if not token:
            raise ValueError("Telegram token is missing")
        self.token = token
        self.base = f"https://api.telegram.org/bot{token}"

    def call(self, method: str, payload: dict) -> dict:
        request = urllib.request.Request(
            f"{self.base}/{method}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(request, timeout=120) as response:
            result = json.loads(response.read())
        if not result.get("ok"):
            raise ValueError(f"Telegram {method} failed")
        return result["result"]

    def download(self, file_id: str, target: Path) -> Path:
        info = self.call("getFile", {"file_id": file_id})
        remote = str(info.get("file_path") or "")
        if not remote or remote.startswith("/") or ".." in Path(remote).parts:
            raise ValueError("Telegram returned an unsafe file path")
        url = f"https://api.telegram.org/file/bot{self.token}/{urllib.parse.quote(remote, safe='/')}"
        temporary = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with urllib.request.urlopen(url, timeout=180) as response:
                with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as output:
                    temporary = Path(output.name)
                    total = 0
                    while chunk := response.read(64 * 1024):
                        total += len(chunk)
                        if total > MAX_FILE_BYTES:
                            raise ValueError("Telegram file exceeds 100 MB")
                        output.write(chunk)
            temporary.replace(target)
            temporary = None
            return target
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)

    def send_message(self, chat_id: str, text: str, thread_id: int | None = None) -> int:
        payload = {"chat_id": chat_id, "text": text}
        if thread_id is not None:
            payload["message_thread_id"] = thread_id
        result = self.call("sendMessage", payload)
        return int(result["message_id"])


def media_from_message(message: dict) -> tuple[str, dict] | None:
    if message.get("photo"):
        return "image", message["photo"][-1]
    for key, kind in (("video", "video"), ("video_note", "video"),
                      ("voice", "voice"), ("audio", "audio"),
                      ("document", "document"), ("animation", "animation")):
        if message.get(key):
            return kind, message[key]
    return None


class TelegramRuntimeV2:
    def __init__(self, core: CoreV2, api: TelegramAPI, storage: Path,
                 allowed_chat_id: str, allowed_user_ids: set[str]):
        self.core, self.api = core, api
        self.storage = Path(storage)
        self.allowed_chat_id = str(allowed_chat_id)
        self.allowed_user_ids = {str(value) for value in allowed_user_ids}

    def handle_update(self, update: dict) -> dict:
        update_id = str(update.get("update_id", ""))
        if not update_id:
            raise ValueError("Telegram update has no update_id")
        previous = self.core.update_result("telegram", update_id)
        if previous:
            return {"duplicate": True, **previous["result"]}
        message = update.get("message") or update.get("edited_message")
        if not isinstance(message, dict):
            result = {"action": "ignored", "reason": "unsupported_update"}
            self.core.record_update("telegram", update_id, "ignored", result)
            return result
        chat_id = str((message.get("chat") or {}).get("id", ""))
        user_id = str((message.get("from") or {}).get("id", ""))
        if chat_id != self.allowed_chat_id or user_id not in self.allowed_user_ids:
            raise ValueError("Telegram sender is not authorized")
        message_id = str(message.get("message_id", ""))
        text = str(message.get("text") or message.get("caption") or "").strip()
        media = media_from_message(message)
        attachment = None
        media_kind = "text"
        if media:
            media_kind, item = media
            file_id = str(item.get("file_id") or "")
            if not file_id:
                raise ValueError("Telegram media has no file_id")
            filename = str(item.get("file_name") or item.get("file_unique_id") or file_id)
            attachment = safe_attachment_target(self.storage, message_id, filename)
            self.api.download(file_id, attachment)
        reply = message.get("reply_to_message") or {}
        reply_id = str(reply.get("message_id") or "")
        if reply_id:
            binding = self.core.resolve_reply("telegram", chat_id, reply_id)
            if attachment:
                inbox_id = f"tg_{update_id}"
                self.core.save_inbox(inbox_id, "telegram", message_id, media_kind, text,
                                     str(attachment))
                self.core.link_inbox(inbox_id, binding["item_id"], "reply_attachment")
                result = {"action": "attachment_linked", "item_id": binding["item_id"],
                          "inbox_id": inbox_id}
            else:
                result = route_reply(self.core, chat_id, reply_id, text, f"telegram:{user_id}")
        else:
            inbox_id = f"tg_{update_id}"
            self.core.save_inbox(inbox_id, "telegram", message_id, media_kind, text,
                                 str(attachment) if attachment else None)
            result = {"action": "inbox_saved", "inbox_id": inbox_id,
                      "has_attachment": bool(attachment)}
        self.core.record_update("telegram", update_id, "handled", result)
        return result

    def send_item_card(self, item_id: str, thread_id: int | None = None,
                       text_revision: int | None = None) -> int:
        item = self.core.item(item_id)
        message_id = self.api.send_message(
            self.allowed_chat_id, material_card(item, text_revision), thread_id
        )
        self.core.bind_message("telegram", self.allowed_chat_id, str(message_id), item_id,
                               "text_review" if text_revision else "item",
                               text_revision=text_revision)
        return message_id


def from_environment(core: CoreV2, storage: Path) -> TelegramRuntimeV2:
    config = {}
    if os.environ.get("CONTENT_OS_TELEGRAM_CONFIG_JSON", "").strip():
        config = json.loads(os.environ["CONTENT_OS_TELEGRAM_CONFIG_JSON"])
    chat_id = os.environ.get("TELEGRAM_CONTROL_CHAT_ID") or config.get("control_chat_id")
    raw_users = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "")
    configured_users = config.get("allowed_user_ids") or []
    users = {value.strip() for value in raw_users.split(",") if value.strip()}
    users.update(str(value) for value in configured_users)
    if not chat_id or not users:
        raise ValueError("Telegram control chat and allowed users are missing")
    return TelegramRuntimeV2(
        core, TelegramAPI(os.environ["TELEGRAM_BOT_TOKEN"]), storage,
        str(chat_id), users,
    )
