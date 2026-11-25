# Owner-only actions (an agent cannot do these)

These need your own accounts, secrets or legal decisions. The code is ready; each item names the exact switch.
Never paste secret values into chat, Git or PRs — set them only in Render / GitHub secrets.

## A. Make the autonomous loop run (GitHub)
1. Add repository secret `CLAUDE_CODE_OAUTH_TOKEN` (or `ANTHROPIC_API_KEY`). Without one, `auto-claude.yml` skips with a warning.
2. Settings → Actions → General → enable "Allow GitHub Actions to create and approve pull requests" (otherwise the loop still pushes to `ai/claude/autonomous-sales-loop`, but cannot open the PR itself).
3. Merge the PR (see D). GitHub runs `schedule` triggers only from the default branch, so the 2-hourly loop starts after the workflow file is on `main`.
4. Cost: each loop run uses your Claude quota/API credit (up to ~95 min per run, every 2 h). Stop it any time by creating `.gorev_tamamlandi` or disabling the workflow.
5. Optional repository variable `TELEGRAM_NOTIFY_MODE=sales_only` (daily report workflow) — and the same variable in Render (see C).

## B. Make sales possible (Buy Me a Coffee + mail)
1. Render env: `BMC_WEBHOOK_SECRET` (same value as in the BMC webhook settings), `APP_PUBLIC_URL`.
2. Render env: `BMC_EXTRA_PRODUCT_MAP` (Shop item id → published product id/price) and/or `BMC_PRODUCT_LEVEL_MAP` / `BMC_PRO_MEMBERSHIP_LEVEL_ID`. Values come from your BMC dashboard; they cannot be guessed.
3. Product `prd-1cdfbb2727ef` is `approved_for_sale`; confirm its BMC Shop item mapping, then make one controlled live purchase and check: one ledger row, one entitlement, working download link.
4. Dedicated support mailbox: `MAIL_IMAP_HOST`, `MAIL_SMTP_HOST`, `MAIL_USER`, `MAIL_PASSWORD`, `MAIL_FROM`, `AI_COMPANY_EMBEDDED_MAIL=true`; keep `AI_COMPANY_MAIL_MODE=draft` until sender authentication is verified.
5. Publish seller identity, contact, privacy, refund/cancellation, tax/invoice terms before paid promotion (backlog P0).

## C. Telegram: only "sale completed — check your account"
- Render env: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_OWNER_CHAT_ID` (or `TELEGRAM_ALLOWED_CHAT_IDS`), `TELEGRAM_NOTIFY_MODE=sales_only`.
- In `sales_only` you still receive approval requests and payment/delivery alerts on purpose (otherwise approvals would be invisible).

## D. Merging (merge = deploy)
1. PR `ai/claude/autonomous-sales-loop` → `main`: check CI is green, merge, wait until Render shows the deploy `live` (AGENTS.md rule 5).
2. After deploy, confirm `/readyz`: embedded worker still enabled/running (rule 12). This work changes no runtime flags.

## E. Optional, legal decision — outbound outreach
`AI_COMPANY_OUTREACH_SEND` is `false`. Turning it on lets the owner send **one approved offer to one contact at a time**
(see docs/SALES_AND_BILLING.md). Decide only after the KVKK / ETK / GDPR review (ROADMAP item 9). Each contact also
needs a recorded `legal_basis`, and each message needs its own approval.

## F. What "fully automatic selling" can and cannot mean here
Agents research, draft, score and prepare; checkout, payment webhook, entitlement, delivery e-mail and the sale
notification are automatic. First contact with a prospect, product publication, spending and refunds stay behind your approval
by design (ANAYASA.md, AGENTS.md rules 6/8/11). Bank settlement is never inferred from a webhook.
