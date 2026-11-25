"""One-to-one, owner-approved outreach for a single CRM offer.

Every send is gated, in this order:
  1. ``AI_COMPANY_OUTREACH_SEND=true`` (default off) and a configured mailbox;
  2. human-verified, qualified company; a contact with a recorded legal basis; not suppressed;
  3. a persisted per-recipient/day send cap;
  4. a one-time ``send_outreach_email`` approval bound to the offer id, the recipient and the
     SHA-256 of the exact subject+body (changing anything invalidates the approval).
There is no bulk path: one call sends one message to one contact. A failure never retries.
"""
from __future__ import annotations

import hashlib
import os
import uuid
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from .approvals import ApprovalError, consume_action_approval

ACTION = "send_outreach_email"
SALES_STAGES = {"qualified", "proposal", "negotiation"}
OPT_OUT_FOOTER = (
    "\n\nBu mesajı almak istemiyorsanız 'unsubscribe' yazarak yanıtlayın; iletişim listemizden çıkarılırsınız. "
    "/ Reply 'unsubscribe' to opt out of further contact."
)


class OutreachError(Exception):
    """Base class; the message is safe to show to the owner (no secrets, no PII beyond ids)."""


class OutreachDisabled(OutreachError):
    pass


class OutreachBlocked(OutreachError):
    pass


def outreach_enabled() -> bool:
    return os.getenv("AI_COMPANY_OUTREACH_SEND", "").strip().lower() == "true"


def content_digest(to: str, subject: str, body: str) -> str:
    return hashlib.sha256(f"{to}\n{subject}\n{body}".encode("utf-8")).hexdigest()


def approval_scope(offer_id: str, to: str, digest: str) -> dict:
    return {"offer_id": offer_id, "to": to, "content_sha256": digest}


def _first(db, table: str, **eq) -> dict | None:
    params = {"select": "*", "limit": "1", **{k: f"eq.{v}" for k, v in eq.items()}}
    rows = db._request(table, params=params)
    return rows[0] if rows else None


def preflight(offer_id: str, store=None) -> dict:
    """Read-only checks; returns the exact message that would be sent."""
    from . import crm
    db = crm._db(store)
    offer = _first(db, "crm_offers", offer_id=offer_id)
    if not offer:
        raise OutreachBlocked("Offer not found")
    if offer.get("status") != "draft":
        raise OutreachBlocked(f"Offer is not a draft (status: {offer.get('status')})")
    company = _first(db, "crm_companies", company_id=offer.get("company_id"))
    if not company:
        raise OutreachBlocked("Company not found")
    if company.get("source_type") != "human_verified" or company.get("stage") not in SALES_STAGES:
        raise OutreachBlocked("Company must be human-verified and in a sales stage")
    contact = _first(db, "crm_contacts", contact_id=offer.get("contact_id")) if offer.get("contact_id") else None
    if not contact or not contact.get("normalized_email"):
        raise OutreachBlocked("Offer has no contact with an e-mail address")
    if str(contact.get("legal_basis") or "unverified").lower() in {"", "unverified"}:
        raise OutreachBlocked("Contact has no recorded legal basis for business contact")
    if contact.get("do_not_contact") or str(contact.get("consent_status")).lower() == "withdrawn":
        raise OutreachBlocked("Contact opted out")
    to = crm.norm_email(contact["normalized_email"])
    if crm.is_suppressed(to, db):
        raise OutreachBlocked("Contact is suppressed")
    subject = str(offer.get("email_subject") or "").strip()
    body = str(offer.get("email_body") or "").strip()
    if not subject or not body:
        raise OutreachBlocked("Offer has no subject or body")
    lowered = body.lower()
    if not any(token in lowered for token in ("unsubscribe", "opt out", "opt-out", "iletişimden çıkabilirsiniz")):
        body += OPT_OUT_FOOTER
    return {"offer": offer, "company": company, "contact": contact, "to": to,
            "subject": subject[:200], "body": body, "digest": content_digest(to, subject[:200], body)}


def request_send_approval(offer_id: str, store=None, notify=None) -> dict:
    """Create the one-time approval request for exactly this message and notify the owner."""
    from . import crm
    db = crm._db(store)
    ctx = preflight(offer_id, db)
    item = db.create_approval_request(
        ACTION, approval_scope(offer_id, ctx["to"], ctx["digest"]), "outreach", 24)
    if notify is None:
        from .notifier import notify_approval_request
        notify = notify_approval_request
    try:
        notify(item, extra=f"Konu: {ctx['subject']}\n\n{ctx['body'][:600]}")
    except Exception:  # noqa: BLE001 - notification is best effort
        pass
    return item


def _build_message(cfg, ctx: dict) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = ctx["subject"]
    msg["From"] = cfg.from_addr
    msg["To"] = ctx["to"]
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid()
    msg["List-Unsubscribe"] = f"<mailto:{cfg.from_addr}?subject=unsubscribe>"
    msg.set_content(ctx["body"])
    return msg


def send_offer(offer_id: str, approval_id: str | None, store=None, cfg=None, smtp_factory=None) -> dict:
    from . import crm
    from .mailbox import MailConfig, PersistentRateLimiter, _default_smtp
    if not outreach_enabled():
        raise OutreachDisabled("Outbound outreach is disabled (AI_COMPANY_OUTREACH_SEND is not 'true')")
    cfg = cfg or MailConfig.from_env()
    if not (cfg.smtp_host and cfg.user and cfg.password and cfg.from_addr):
        raise OutreachBlocked("Mailbox is not configured")
    db = crm._db(store)
    ctx = preflight(offer_id, db)
    msg = _build_message(cfg, ctx)
    message_id = str(msg["Message-ID"])

    limiter = PersistentRateLimiter(db, cfg)
    if not limiter.reserve(ctx["to"], message_id):
        raise OutreachBlocked("Daily send limit reached for this recipient or overall")

    # Atomically claim the draft so two concurrent calls cannot both send it.
    claimed = db._request("crm_offers", "PATCH", {"offer_id": f"eq.{offer_id}", "status": "eq.draft"},
                          {"status": "approved", "updated_at": crm.now()}, "return=representation")
    if not claimed:
        limiter.failed(message_id, "ClaimLost")
        raise OutreachBlocked("Offer was already claimed or sent")

    def release(error_type: str):
        db._request("crm_offers", "PATCH", {"offer_id": f"eq.{offer_id}", "status": "eq.approved"},
                    {"status": "draft", "updated_at": crm.now()}, "return=minimal")
        limiter.failed(message_id, error_type)

    try:
        consume_action_approval(db, ACTION, approval_id,
                                approval_scope(offer_id, ctx["to"], ctx["digest"]))
    except ApprovalError as exc:
        release(type(exc).__name__)
        raise
    except Exception as exc:  # noqa: BLE001
        release(type(exc).__name__)
        raise OutreachBlocked("Approval check failed") from exc

    try:
        smtp = (smtp_factory or _default_smtp)(cfg)
        try:
            smtp.send_message(msg)
        finally:
            try:
                smtp.quit()
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001 - approval is spent; a new approval is needed to retry
        release(type(exc).__name__)
        raise OutreachError(f"SMTP send failed ({type(exc).__name__}); approval consumed, request a new one") from exc

    db._request("crm_offers", "PATCH", {"offer_id": f"eq.{offer_id}"},
                {"status": "sent", "updated_at": crm.now()}, "return=minimal")
    limiter.sent(message_id)
    crm.record_mail(ctx["to"], "outbound", ctx["subject"], ctx["body"], external_id=message_id, store=db)
    try:
        if ctx["company"].get("stage") == "qualified":
            crm.update_company_stage(ctx["company"]["company_id"], "proposal", db)
    except Exception:  # noqa: BLE001 - stage bookkeeping must not undo a sent message
        pass
    return {"offer_id": offer_id, "to": ctx["to"], "status": "sent", "message_id": message_id}
