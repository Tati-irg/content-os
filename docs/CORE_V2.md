# Content OS Core v2

Core v2 is built beside the legacy coordinator. It is not connected to the live
Railway worker until a staged migration and an explicit production cutover.

## Non-negotiable boundaries

1. A week is a calendar containing references to independent content items.
2. Every edit addresses an explicit `item_id`; there is no "latest material"
   fallback in the domain core.
3. Text and visual revisions are immutable. A visual revision names the exact
   text revision it represents.
4. Approvals cover an exact item and exact revisions. A later revision never
   inherits an earlier approval.
5. Publication state is stored per channel. A successful channel is never
   claimed again when another channel retries.
6. Telegram and other inbox attachments are first-class records and are linked
   explicitly to a content item before production starts.
7. Legacy migration is review-only by default. Blocked and superseded legacy
   workflows are never imported automatically.

## Current implementation

- `coordinator/core_v2.py`: SQLite domain store and state guards.
- `coordinator/migrate_v2.py`: read-only legacy inventory for human selection.
- `tests/test_core_v2.py`: isolation, approvals and per-channel retry tests.
- `tests/test_migrate_v2.py`: no-mutation migration test.

## Staged cutover

1. Build and test the v2 domain core (current stage).
2. Add Telegram intake/download adapter and explicit item cards.
3. Split the LLM work into bounded contracts per content item.
4. Add renderer adapter and immutable visual manifests.
5. Add channel publishers with durable receipts and verification URLs.
6. Import only human-selected active materials.
7. Run a sandbox week and failure drills.
8. Switch Railway only after explicit approval; keep a rollback snapshot.
