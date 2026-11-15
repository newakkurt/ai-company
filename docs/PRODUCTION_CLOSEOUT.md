# AI Company — Production closeout runbook

This runbook separates code that is already present from live operations that still need owner-controlled credentials, configuration, approval, or evidence. Do not mark a gate complete because a variable merely exists: verify the corresponding live transaction or persisted result.

## Current architecture truth

- The product has 14 specialist role definitions. They are routed by the task runner and produce persisted analysis outputs; they are **not 14 independent autonomous tool-using agents**.
- The worker is a durable Supabase queue consumer with leases/heartbeats, bounded retries, stale-lease recovery, and a supervisor loop. Keep exactly one active consumer. Render embedded worker is primary when `/readyz` reports it enabled/running; GitHub Actions must remain fail-closed while it owns the queue.
- Gemini/Groq provider fallback exists, but quota, model availability, and successful calls must be verified from a real task and persisted outputs.
- Telegram owner operations, approval callbacks, CEO reports, product packaging, CRM drafts, BMC webhook processing, and inbound-mail draft/reply handling are implemented in code. Their live configuration is separate from code merge status.
- Product publishing, customer contact, external publishing, refunds, infrastructure changes, and spend remain approval-gated.

## P0 — finish before calling the company production-ready

### 1. Worker and queue recovery

1. Open `/readyz` and verify `ready=true`, `database.connected=true`, the intended provider is ready, and exactly one worker consumer is active.
2. Inspect Render logs for a fresh worker heartbeat/claim/completion and verify a newly submitted harmless smoke task reaches `completed` with persisted `agent_outputs`.
3. Inspect failed tasks and `dead_letter_tasks`. Retry only tasks that are safe, still relevant, and `approval_required=false`; never bulk-retry approval-gated work.
4. Verify the retry event history, attempt count, and that an existing persisted specialist output is not duplicated on resume.
5. If Render Free sleeps/restarts or provider quotas are exhausted, report the interruption honestly. Do not claim 24/7 availability.

### 2. Specialist routing and QA

1. Submit one representative task per specialist domain and inspect the routed agent IDs and persisted outputs.
2. Submit one cross-functional task and verify CEO coordination, relevant specialists only, QA review, and a consolidated final report.
3. Verify each output distinguishes evidence, assumptions, risks, and next steps.
4. Keep agent external tools disabled until scoped credentials, audit logging, and human approval are implemented and tested. Registry entries are role definitions, not proof of live tool access.

### 3. Product factory and ConfigGuard Lite

1. Inspect the exact release ZIP and checksum in the product release record.
2. Run the documented offline QA and security scan on the exact artifact; record the result.
3. Owner creates and consumes a one-time `publish_product` approval scoped to the exact `product_id` and SHA-256.
4. Publish only after review. Do not create a fake approval or mark the release published from a test.
5. Confirm the product's BMC Shop item ID maps to the exact release and price in `BMC_EXTRA_PRODUCT_MAP`.

### 4. BMC payments and fulfilment

Configure these in Render Environment (never commit values):
- `BMC_WEBHOOK_SECRET`
- `BMC_EXTRA_PRODUCT_MAP` for Shop products, and/or `BMC_PRODUCT_LEVEL_MAP` for membership levels
- `BMC_PRO_MEMBERSHIP_LEVEL_ID` only if the recurring PRO membership is actually used
- `APP_PUBLIC_URL`

Then verify, using the provider's supported test/live procedures:
- A test/non-live webhook creates no sale.
- One controlled valid live event creates exactly one ledger entry and one entitlement.
- Replaying the same event is idempotent and does not duplicate the sale, entitlement, or email.
- Refund/cancel/pause revokes access.
- A buyer receives a working expiring, download-limited link only for a published release.
- Provider payout and bank settlement are reconciled separately. A webhook is not proof of bank receipt.

Do not invent BMC item IDs, membership IDs, secrets, test sales, or bank settlements.

### 5. Telegram operations

Configure `TELEGRAM_BOT_TOKEN`, the owner chat ID / allow-list variables documented in `.env.example`, and `AI_COMPANY_EMBEDDED_TELEGRAM=true` only after verifying the allow-list.

From the owner chat, verify `/start`, `/help`, `/ceo`, `/rapor`, `/approvals`, and the read-only operations reports. Verify approval buttons record a decision but do not themselves execute the protected action. Confirm an unauthorized chat receives no sensitive data.

### 6. Customer support mailbox

Use a dedicated support mailbox, not the owner's personal mailbox. Configure:
- `MAIL_IMAP_HOST`, `MAIL_SMTP_HOST`, `MAIL_USER`, `MAIL_PASSWORD`, `MAIL_FROM`
- `AI_COMPANY_EMBEDDED_MAIL=true`
- Keep `AI_COMPANY_MAIL_MODE=draft` until sender authentication and the test suite are verified.

Test duplicate Message-ID handling, automated/bulk sender suppression, sensitive-topic escalation, prompt-injection resistance, rate limits, and SMTP failure handling. Enable `auto_reply` only by explicit owner decision after these checks. Never enable cold outreach or bulk prospect mail.

### 7. CRM and customer acquisition

- Verify each prospect from its public source; source reachability alone does not establish legal identity, contact permission, or qualification.
- Keep unverified companies in review/new stages. Record source URL, checked date, fit rationale, lawful contact basis, and opt-out/suppression state.
- Offers and follow-ups remain drafts until a human verifies the prospect and approves the communication.
- Measure qualified leads, replies, demos, checkout starts, paid webhook events, provider payouts, and bank settlements as separate funnel stages.

## P1 — evidence and reporting

- Run the full test suite on Python 3.10, 3.11, and 3.12 and inspect the latest CI run (not just the local result).
- Verify daily CEO report sections independently: tasks, CRM, payments, products, and readiness. Missing data must be reported as unavailable, not zero.
- Keep recorded webhook sales, provider-paid payouts, and bank-verified receipts separate.
- Confirm the spend remains $0 and no paid service is enabled without explicit authorization.
- Update the README/roadmap only after each live acceptance criterion has evidence.

## Owner-only inputs that cannot be fabricated by an agent

The following require the owner's own provider/account access: BMC webhook secret and exact product/membership IDs; dedicated mailbox credentials or OAuth authorization; Telegram bot token and owner chat ID; and human publication/communication approvals. An agent must never guess these values or claim the integrations are live without a successful end-to-end test.
