# Core v2 cutover and rollback

The deployed image defaults to the legacy worker. Merely deploying this code
does not activate v2.

## Preflight (no external writes)

Run in the Railway service console:

```bash
python3 coordinator/readiness_v2.py --strict
```

Do not continue unless both `shadow_ready` and `publish_config_ready` are true.
This verifies presence, not validity, of external credentials. The report never
prints their values.

Required v2-only variables:

- `CONTENT_OS_V2_STATE_DIR=/data/v2`
- `CONTENT_OS_V2_PUBLIC_URL=https://<the stable Railway domain>`
- `TELEGRAM_PUBLISH_CHAT_ID=<destination channel, not the review group>`
- `META_ACCESS_TOKEN`, `INSTAGRAM_USER_ID`, `FACEBOOK_PAGE_ID`

Existing `TELEGRAM_BOT_TOKEN` and `CONTENT_OS_TELEGRAM_CONFIG_JSON` are reused
for intake. Separate `TELEGRAM_CONTROL_CHAT_ID` and `TELEGRAM_ALLOWED_USER_IDS`
remain supported but are not required when the JSON configuration contains
both values.

## Sandbox drill

Use test destinations and one disposable item. Confirm all three returned
receipts open the intended Instagram, Facebook and Telegram posts. A container
ID without a public permalink is not a successful receipt. Confirm a forced
single-channel failure retries only that channel.

## Cutover

Only after explicit approval, set both variables in one Railway change:

```text
CONTENT_OS_CORE_VERSION=2
CONTENT_OS_V2_LIVE=YES
```

There must be only one replica because Telegram `getUpdates` permits one active
consumer. Do not run legacy and v2 polling with the same bot token concurrently.

## Immediate rollback

Set `CONTENT_OS_CORE_VERSION=legacy` and redeploy. Do not delete `/data/v2`;
its database and receipts are the audit trail and allow diagnosis or a later
resume. The selector fails closed for unknown values and v2 without the live
lock.
