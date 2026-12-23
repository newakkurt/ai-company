# Sales, BMC payments and product delivery

## Offer and BMC mapping

If the five products are listed in BMC under Shop, configure `BMC_EXTRA_PRODUCT_MAP` in Render. Each key is the Shop item's `extras[].id` from the webhook payload, mapped to one exact product release and USD unit price:

```json
{
  "EXTRA_ID": {
    "product_id": "prd-...",
    "product_code": "netcmd_pro",
    "product_name": "NetCmd PRO",
    "price_usd": "30.00"
  }
}
```

If those items are membership tiers instead, use `BMC_PRODUCT_LEVEL_MAP`; the legacy `BMC_PRO_MEMBERSHIP_LEVEL_ID` / `BMC_PRO_PRODUCT_ID` / `BMC_PRO_PRICE_USD` settings remain available for a single membership tier.

If the same tier also sells yearly, either set `BMC_PRO_YEARLY_PRICE_USD` (applies to every level) or add `yearly_price_usd` to that level's `BMC_PRODUCT_LEVEL_MAP` entry. Both the monthly and yearly USD amounts are then accepted for that level; any other amount or currency is still ignored and reported to the owner.
## Publish a product before selling it

Generated releases are stored with status `review_required`. They cannot be downloaded by buyers until the owner:
1. Inspects the ZIP and its checksum.
2. Creates a `publish_product` approval scoped to the exact `product_id` and `sha256`.
3. Approves the one-time request.
4. Calls `POST /api/factory/products/{product_id}/publish` with the approval ID.
5. Adds the resulting product ID to the BMC_EXTRA_PRODUCT_MAP.

Full procedure: [Product publishing and delivery](PRODUCT_PUBLISHING_AND_DELIVERY.md).

## Webhook and ledger

Configure:
- `BMC_WEBHOOK_SECRET`
- `BMC_PRODUCT_LEVEL_MAP` or the legacy level variables
- `APP_PUBLIC_URL`
- BMC webhook endpoint: `https://ai-company-ferd.onrender.com/webhooks/buymeacoffee

The application verifies the raw webhook body using HMAC-SHA256 and the `x-signature-sha256` header. For Shop products, `extra_purchase.created` creates one ledger line and entitlement per mapped Shop item; `extra_purchase.updated` does not create a second sale; `extra_purchase.refunded` revokes the matching entitlement. Membership start creates a financial ledger event; an update is treated as a new payment only when the billing-cycle start changes. Cancellation, pause and refund events update membership access.
Ledger values are provider event amounts and estimated fees; they are not a confirmed payout or bank deposit. The BMC dashboard and bank statement remain the source of truth for settlement.

## Buyer delivery

When a valid live payment maps to an existing product release:
- A product entitlement is created for the BMC subscription.
- If the release is not yet published, the entitlement remains pending; after publication, the owner calls `POST /api/payments/entitlements/{subscription_id}/deliver`.
- A random download token is generated; only its SHA-256 hash is stored.
- The download link expires after 7 days and permits up to 5 downloads.
- The download RPC checks token expiry, download count, entitlement status and release publication status.
- If SMTP is configured, the buyer receives a transactional delivery email. Otherwise the owner receives the secure link for manual delivery.
- Refund, cancellation or pause revokes the entitlement.

## Mail delivery configuration

Use a dedicated support mailbox and configure:
- `MAIL_IMAP_HOST`, `MAIL_SMTP_HOST`, `MAIL_USER`, `MAIL_PASSWORD`, `MAIL_FROM`
- Keep `AI_COMPANY_MAIL_MODE=draft` for support auto-replies until sender authentication is verified.
- Transactional purchase delivery uses SMTP configuration independently of the auto-reply mode.

## Required live tests

1. A BMC test event with `live_mode=false` must not create a sale.
2. One controlled live membership must create exactly one payment ledger row and one entitlement.
3. Re-delivery of the same webhook must not create a second entitlement or duplicate email.
4. A pending entitlement must become deliverable after product publication.
5. Expired or exhausted download links must return 404.
6. Refund/cancel/pause must revoke access.
7. Confirm BMC payout and bank credit separately; record fees, FX, tax and settlement references with the accounting provider.

## Current verified state (2026-11-13)

Live Supabase, Render and GitHub Actions inspection found:

- One product release: **NetCmd ConfigGuard Lite 1.0.0**, status `review_required`; the persisted ZIP SHA-256 now matches the download checksum metadata. Runtime ZIP QA and owner publication approval are still pending.
- No payment event, payment ledger entry, membership, entitlement, bank settlement or proven buyer delivery.
- CRM contains 16 company candidates, all still in `new`: 10 source pages are `reachable_match`, 2 `reachable_no_match`, 2 `too_large`, and 2 `unreachable`. A reachable match is not human identity/legal approval; no candidate is automatically qualified.
- The historical dead-letter queue contains 15 quota-failed tasks. Render's embedded worker is disabled; GitHub Actions is the sole worker and selects Groq directly. A real CEO-agent smoke task completed and persisted output. Two new SEO/email recovery drafts are queued.
- `/readyz` currently reports BMC webhook secret, Shop item map, membership level/product map, SMTP and Telegram owner notifications as not configured. Mail mode remains `draft`.
- Python tests pass on 3.10, 3.11 and 3.12; Supabase security advisor reports zero lints. The 10 foreign-key index and 12 RLS policy performance warnings have been addressed.

The software pipeline is running, but the business is **not yet approved for sale**. The owner must supply real BMC membership/webhook values and the Shop item-to-product mapping; dedicated SMTP must be configured for automatic delivery. Do not create fake payments, contacts, source verification or revenue to make the dashboard appear complete.

## Owner Telegram noise policy (`TELEGRAM_NOTIFY_MODE`)

- `all` (default): unchanged behaviour; task digests, failures, mailbox notices and reports are delivered.
- `sales_only`: the owner chat receives only (1) sale notices ("Satış tamamlandı — hesabınızı kontrol edin"), (2) approval requests with the one-tap buttons, and (3) payment/delivery alerts (cancellation/refund, unexpected live payment, missing shop-item mapping, delivery e-mail failed with manual link).
- Approval requests and payment alerts are deliberately **never** silenced: the human gate must stay reachable. Suppressing them would hide pending approvals and manual-delivery links.
- `ceo-report --send` is skipped in `sales_only` mode unless `--force` is given. The daily report workflow reads the repository variable `TELEGRAM_NOTIFY_MODE`.
- A sale notice is a webhook record, not bank settlement; the message says so and contains no buyer name or e-mail.

## Approved one-to-one outreach (`AI_COMPANY_OUTREACH_SEND`, default off)

Flow for one CRM offer: human-verified qualified company → contact with a recorded legal basis → offer draft →
`POST /api/crm/offers/{offer_id}/request-send` (creates a `send_outreach_email` approval bound to the offer id,
the recipient and the SHA-256 of the exact subject+body, and sends the owner the Telegram buttons) → owner approves →
`POST /api/crm/offers/{offer_id}/send` with `{"approval_id": ...}`.

Safeguards enforced in code (`company/outreach.py`, tests in `tests/test_outreach.py`):
- disabled unless `AI_COMPANY_OUTREACH_SEND=true` and the mailbox is configured;
- suppressed, opted-out, unverified-company and unverified-legal-basis contacts are blocked;
- approval is one-time, content-bound and single-recipient; any edit invalidates it; there is no bulk send;
- persisted daily cap per recipient and overall (the same limiter as mail replies); an opt-out line is always present;
- the offer is claimed atomically (`draft` → `approved` → `sent`), a failure restores `draft`, spends the approval and is never retried automatically;
- inbound replies are logged by the mailbox loop; "unsubscribe"/"iletişimden çık…" creates a suppression.

Enabling it is an owner decision that also depends on the KVKK/ETK/GDPR review (ROADMAP item 9).
