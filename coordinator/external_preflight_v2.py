#!/usr/bin/env python3
"""Read-only credential and destination checks for Core v2."""
from __future__ import annotations

import json
import os

try:
    from channel_adapters_v2 import MetaHTTP, TelegramHTTP
except ModuleNotFoundError:
    from .channel_adapters_v2 import MetaHTTP, TelegramHTTP


def run(meta, telegram, page_id: str, instagram_id: str, telegram_chat_id: str) -> dict:
    checks = []
    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    page = meta.get(f"/{page_id}", fields="id,name,instagram_business_account")
    linked = str((page.get("instagram_business_account") or {}).get("id") or "")
    add("facebook_page", str(page.get("id")) == str(page_id),
        "page identity verified" if str(page.get("id")) == str(page_id) else "page id mismatch")
    add("instagram_link", linked == str(instagram_id),
        "linked Instagram identity verified" if linked == str(instagram_id) else "Instagram id mismatch")
    instagram = meta.get(f"/{instagram_id}", fields="id,username")
    add("instagram_account", str(instagram.get("id")) == str(instagram_id),
        "Instagram account is readable" if str(instagram.get("id")) == str(instagram_id)
        else "Instagram account is unavailable")
    bot = telegram.call("getMe", {})
    add("telegram_bot", bool(bot.get("id")), "bot identity verified" if bot.get("id") else "bot unavailable")
    chat = telegram.call("getChat", {"chat_id": str(telegram_chat_id)})
    add("telegram_destination", str(chat.get("id")) == str(telegram_chat_id),
        "publish destination verified" if str(chat.get("id")) == str(telegram_chat_id)
        else "publish destination mismatch")
    return {"mode": "read_only_external_preflight", "ready": all(x["ok"] for x in checks),
            "checks": checks}


def main() -> None:
    result = run(
        MetaHTTP(os.environ["META_ACCESS_TOKEN"], os.environ.get("META_GRAPH_VERSION", "v21.0")),
        TelegramHTTP(os.environ["TELEGRAM_BOT_TOKEN"]), os.environ["FACEBOOK_PAGE_ID"],
        os.environ["INSTAGRAM_USER_ID"], os.environ["TELEGRAM_PUBLISH_CHAT_ID"],
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result["ready"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
