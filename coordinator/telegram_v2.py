#!/usr/bin/env python3
"""Pure Telegram adapter helpers for Content OS Core v2.

No natural-language message may alter production unless it replies to a bound
material card. New, unbound messages are saved to the inbox for later triage.
"""
from __future__ import annotations

from pathlib import Path
import re

try:
    from core_v2 import CoreV2
except ModuleNotFoundError:
    from .core_v2 import CoreV2


APPROVE = re.compile(r"(?i)^\s*(утверждаю|одобряю|согласна|подходит)\s*[.!]?\s*$")
REJECT = re.compile(r"(?i)\b(исправ|измени|передел|замени|убери|добав|перепиши|не подходит)\w*")


def material_card(item: dict, text_revision: int | None = None) -> str:
    """Visible stable identity that survives forwarding and long Telegram threads."""
    lines = [
        f"📌 МАТЕРИАЛ {item['id']}",
        f"Дата: {item['slot_date']}",
        f"Формат: {item['kind']}",
        f"Тема: {item['title']}",
    ]
    if text_revision is not None:
        lines.append(f"Версия текста: {text_revision}")
    lines.append("Ответь именно на эту карточку — тогда правка не затронет другие материалы.")
    return "\n".join(lines)


def route_reply(core: CoreV2, chat_id: str, reply_to_message_id: str, text: str,
                actor: str) -> dict:
    """Route a reply by durable card binding, never by newest workflow."""
    binding = core.resolve_reply("telegram", chat_id, reply_to_message_id)
    item_id = binding["item_id"]
    text_revision = binding["text_revision"]
    if APPROVE.fullmatch(text or ""):
        if text_revision is None:
            raise ValueError("this card has no text revision to approve")
        approval = core.approve(item_id, "text", int(text_revision), actor, text.strip())
        return {"action": "approved", "item_id": item_id, "approval_id": approval}
    if REJECT.search(text or ""):
        if text_revision is None:
            raise ValueError("this card has no text revision to revise")
        decision = core.reject(item_id, "text", int(text_revision), actor, text.strip())
        return {"action": "revision_requested", "item_id": item_id,
                "decision_id": decision, "instruction": text.strip()}
    return {"action": "discussion", "item_id": item_id, "text": (text or "").strip()}


def safe_attachment_target(root: Path, source_message_id: str, filename: str) -> Path:
    """Keep the original file available to the director without trusting its path."""
    suffix = Path(filename).suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4", ".mov",
                      ".m4v", ".mp3", ".m4a", ".ogg", ".wav", ".pdf", ".docx", ".txt"}:
        suffix = ".bin"
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(source_message_id))[:80]
    target = (Path(root).resolve() / "inbox_files" / f"telegram-{safe_id}{suffix}").resolve()
    if Path(root).resolve() not in target.parents:
        raise ValueError("unsafe attachment target")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target
