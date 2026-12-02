"""Small, inspectable contracts for one-item AI calls."""
from __future__ import annotations

import json


STAGE_RULES = {
    "research": "Extract evidence, uncertainty, audience language and possible angles. Cite sources.",
    "draft": "Write only this material in Tata's living voice. Do not create a weekly plan.",
    "science": "Check only factual claims. Separate fact, observation, metaphor and opinion.",
    "final_edit": "Apply the science notes without changing the approved topic or neighbouring items.",
    "visual_brief": "Create a visual brief from the exact approved text; do not invent missing meaning.",
}


def build_prompt(item: dict, work: dict, current_text: str | None = None) -> str:
    """Generate a bounded prompt that cannot silently contain another item."""
    stage = work["stage"]
    if stage not in STAGE_RULES:
        raise ValueError("unsupported v2 work stage")
    payload = {
        "item": {
            "id": item["id"], "date": item["slot_date"], "kind": item["kind"],
            "title": item["title"],
        },
        "instruction": work["instruction"],
        "context": work["context"],
        "current_text": current_text,
    }
    return (
        "CONTENT OS V2 — ONE ITEM ONLY\n"
        f"Stage: {stage}\n"
        f"Rule: {STAGE_RULES[stage]}\n"
        "Never create, rewrite or mention another calendar item. If the task requires "
        "another item, return BLOCKED: CROSS_ITEM_REQUEST.\n"
        "Return a complete Russian-language result for the addressed item.\n\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )
