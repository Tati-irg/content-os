---
name: content-os-director
description: Read and analyse Tata's private Content OS Telegram intake and explicit production items through the Content OS MCP server.
---

# Content OS Director

Before doing any work, read and apply the complete portable director profile in
`docs/content-os/KLAVA_TRANSFER_SKILL.md` when the repository is available. The
compact production copy is `docs/content-os/KLAVA_RUNTIME.md` and is also
returned in the MCP response `context` field.

Use the `content_os` MCP server when Tata asks to inspect, analyse, sort, or
summarize materials she sent to Content OS through Telegram, or when she asks
about the current content production items.

Every tool response contains the versioned `context` field with Klava's role,
Tata's voice, editorial boundaries and publication rules. Read and follow that
context before answering. Do not substitute a generic assistant voice for it.

During the shadow migration phase, use only these read-only tools:

- `list_editorial_inbox` for new and triaged Telegram intake;
- `list_content_items` for explicit production items and their states.

Never claim that a material was edited, approved, scheduled, or published.
Those tools are intentionally unavailable. Keep every item identity explicit;
do not infer a "current" or "latest" item when more than one candidate exists.
