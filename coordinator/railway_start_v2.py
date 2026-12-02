#!/usr/bin/env python3
"""Explicit, reversible production entrypoint for Content OS Core v2."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time

try:
    from channel_adapters_v2 import (FacebookAdapter, InstagramAdapter, MediaURLs,
                                     MetaHTTP, TelegramAdapter, TelegramHTTP)
    from core_v2 import CoreV2
    from publisher_v2 import PublisherV2
    from readiness_v2 import build_report
    from telegram_runtime_v2 import from_environment
except ModuleNotFoundError:
    from .channel_adapters_v2 import (FacebookAdapter, InstagramAdapter, MediaURLs,
                                      MetaHTTP, TelegramAdapter, TelegramHTTP)
    from .core_v2 import CoreV2
    from .publisher_v2 import PublisherV2
    from .readiness_v2 import build_report
    from .telegram_runtime_v2 import from_environment


def required(env: dict[str, str], name: str) -> str:
    value = str(env.get(name, "")).strip()
    if not value:
        raise ValueError(f"missing required environment variable: {name}")
    return value


def build_adapters(core: CoreV2, root: Path, env: dict[str, str]) -> dict:
    media = MediaURLs(core, root, required(env, "CONTENT_OS_V2_PUBLIC_URL"))
    meta = MetaHTTP(required(env, "META_ACCESS_TOKEN"), env.get("META_GRAPH_VERSION", "v21.0"))
    return {
        "telegram": TelegramAdapter(TelegramHTTP(required(env, "TELEGRAM_BOT_TOKEN")),
                                    required(env, "TELEGRAM_PUBLISH_CHAT_ID")),
        "instagram": InstagramAdapter(meta, required(env, "INSTAGRAM_USER_ID"), media),
        "facebook": FacebookAdapter(meta, required(env, "FACEBOOK_PAGE_ID"), media),
    }


def main() -> None:
    env = dict(os.environ)
    if env.get("CONTENT_OS_V2_LIVE") != "YES":
        raise SystemExit("Core v2 is locked; CONTENT_OS_V2_LIVE=YES is required for cutover")
    root = Path(env.get("CONTENT_OS_V2_STATE_DIR", "/data/v2"))
    report = build_report(root, env)
    if not report["publish_config_ready"]:
        failed = ", ".join(c["name"] for c in report["checks"] if not c["ok"])
        raise SystemExit("Core v2 readiness failed: " + failed)

    core = CoreV2(root / "core.sqlite3"); core.init()
    telegram = from_environment(core, root / "inbox")
    publisher = PublisherV2(core, build_adapters(core, root, env))
    bridge_env = dict(env)
    bridge_env.setdefault("CONTENT_OS_V2_DIRECTOR_PORT", env.get("PORT", "8080"))
    bridge = subprocess.Popen(
        [sys.executable, str(Path(__file__).with_name("director_bridge_v2.py"))], env=bridge_env
    )
    offset = 0
    try:
        while True:
            if bridge.poll() is not None:
                raise SystemExit(f"Core v2 director bridge stopped: {bridge.returncode}")
            try:
                updates = telegram.api.call("getUpdates", {
                    "offset": offset, "timeout": 20,
                    "allowed_updates": ["message", "edited_message"],
                })
                for update in updates:
                    offset = max(offset, int(update.get("update_id", 0)) + 1)
                    try:
                        telegram.handle_update(update)
                    except ValueError as exc:
                        print(f"Core v2 rejected Telegram update: {exc}", flush=True)
                publisher.run_due()
            except Exception as exc:
                print(f"Core v2 transient loop error: {exc.__class__.__name__}: {exc}", flush=True)
                time.sleep(5)
    finally:
        bridge.terminate()
        core.close()


if __name__ == "__main__":
    main()
