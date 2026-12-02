#!/usr/bin/env python3
"""Read-only deployment readiness report for the isolated Core v2 stack."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys

try:
    from core_v2 import CoreV2
except ModuleNotFoundError:
    from .core_v2 import CoreV2


REQUIRED_SHADOW = (
    "TELEGRAM_BOT_TOKEN",
)
REQUIRED_PUBLISH = (
    "META_ACCESS_TOKEN",
    "INSTAGRAM_USER_ID",
    "FACEBOOK_PAGE_ID",
    "TELEGRAM_PUBLISH_CHAT_ID",
    "CONTENT_OS_V2_PUBLIC_URL",
)


def build_report(root: Path, environ: dict[str, str] | None = None) -> dict:
    """Inspect configuration and local state without any external API calls."""
    env = os.environ if environ is None else environ
    root = Path(root)
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    try:
        root.mkdir(parents=True, exist_ok=True)
        probe = root / ".write-probe"
        probe.write_bytes(b"ok")
        probe.unlink()
        add("state_storage", True, "v2 state directory is writable")
    except OSError as exc:
        add("state_storage", False, f"v2 state directory is not writable: {exc.__class__.__name__}")

    try:
        core = CoreV2(root / "core.sqlite3")
        core.init()
        integrity = core.db.execute("PRAGMA integrity_check").fetchone()[0]
        add("database", integrity == "ok", f"SQLite integrity: {integrity}")
        due_without_approval = core.db.execute(
            """SELECT COUNT(DISTINCT p.id) FROM publications p
               JOIN publication_channels pc ON pc.publication_id=p.id
               LEFT JOIN approvals a
                 ON a.item_id=p.item_id AND a.scope='release'
                AND a.text_revision=p.text_revision
                AND COALESCE(a.visual_revision,-1)=COALESCE(p.visual_revision,-1)
                AND a.decision='approved'
               WHERE a.id IS NULL AND pc.status IN ('pending','running','retry')"""
        ).fetchone()[0]
        add("release_guard", due_without_approval == 0,
            f"unapproved scheduled publications: {due_without_approval}")
        core.close()
    except (sqlite3.Error, OSError, ValueError) as exc:
        add("database", False, f"database initialization failed: {exc.__class__.__name__}")
        add("release_guard", False, "release guard could not be inspected")

    for name in REQUIRED_SHADOW:
        add(f"env:{name}", bool(str(env.get(name, "")).strip()),
            "configured" if str(env.get(name, "")).strip() else "missing")
    telegram_configured = bool(str(env.get("TELEGRAM_CONTROL_CHAT_ID", "")).strip()) and bool(
        str(env.get("TELEGRAM_ALLOWED_USER_IDS", "")).strip()
    )
    if not telegram_configured and str(env.get("CONTENT_OS_TELEGRAM_CONFIG_JSON", "")).strip():
        try:
            telegram = json.loads(str(env["CONTENT_OS_TELEGRAM_CONFIG_JSON"]))
            telegram_configured = bool(telegram.get("control_chat_id")) and bool(
                telegram.get("allowed_user_ids")
            )
        except (ValueError, TypeError):
            telegram_configured = False
    add("telegram_control", telegram_configured,
        "configured" if telegram_configured else "missing or invalid")
    for name in REQUIRED_PUBLISH:
        value = str(env.get(name, "")).strip()
        valid = bool(value)
        if name == "CONTENT_OS_V2_PUBLIC_URL" and valid:
            valid = value.startswith("https://")
        add(f"env:{name}", valid, "configured" if valid else "missing or invalid")

    shadow_names = {"state_storage", "database", "release_guard"} | {
        f"env:{name}" for name in REQUIRED_SHADOW
    } | {"telegram_control"}
    shadow_ready = all(c["ok"] for c in checks if c["name"] in shadow_names)
    publish_ready = shadow_ready and all(c["ok"] for c in checks)
    return {
        "version": 2,
        "mode": "read_only_readiness",
        "shadow_ready": shadow_ready,
        "publish_config_ready": publish_ready,
        "live_cutover_authorized": env.get("CONTENT_OS_V2_LIVE") == "YES",
        "checks": checks,
    }


def main() -> None:
    root = Path(os.environ.get("CONTENT_OS_V2_STATE_DIR", "/data/v2"))
    report = build_report(root)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if "--strict" in sys.argv and not report["publish_config_ready"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
