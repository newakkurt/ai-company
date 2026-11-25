"""Read-only sales funnel: every stage is counted separately and honestly.

A stage with no data source reports ``available: False`` instead of a zero, and money stages
never imply each other (a webhook is not a payout, a payout is not a bank receipt).
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone

from .ceo_report import _collect_crm, _collect_payments, _fetch, _fmt, _section

STAGES = (
    "candidates", "source_checked", "human_verified", "offers_drafted", "outreach_sent",
    "replies", "checkout_started", "paid_webhook", "provider_paid", "bank_received",
)


def _stage(key: str, label: str, count=None, note: str = "", available: bool = True) -> dict:
    return {"key": key, "label": label, "available": available and count is not None,
            "count": count if available else None, "note": note}


def _collect_outbound(store) -> dict:
    rows = _fetch(store, "crm_mail_log", {"select": "direction,category", "limit": "2000"})
    directions = Counter(str(r.get("direction")) for r in rows)
    return {"outbound": directions.get("outbound", 0), "inbound": directions.get("inbound", 0)}


def _collect_checked(store) -> dict:
    rows = _fetch(store, "crm_companies", {"select": "source_validation_status", "limit": "1000"})
    checked = sum(1 for r in rows if r.get("source_validation_status") not in (None, "", "unchecked"))
    return {"checked": checked}


def build_funnel(store, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    crm = _section(_collect_crm, store, now, now)
    pay = _section(_collect_payments, store, now)
    mail = _section(_collect_outbound, store)
    checked = _section(_collect_checked, store)

    def pick(section, key):
        return section.get(key) if section.get("available") else None

    offers = pick(crm, "offers_by_status")
    stages = [
        _stage("candidates", "Aday firma", pick(crm, "companies")),
        _stage("source_checked", "Kaynağı kontrol edilen", pick(checked, "checked"),
               "Erişilebilir kaynak, kimlik/hukuki onay değildir."),
        _stage("human_verified", "İnsan onaylı", pick(crm, "human_verified")),
        _stage("offers_drafted", "Teklif taslağı", sum(offers.values()) if offers is not None else None,
               "Taslak; gönderilmiş değildir."),
        _stage("outreach_sent", "Gönderilen iletişim", pick(mail, "outbound")),
        _stage("replies", "Gelen yanıt", pick(mail, "inbound")),
        _stage("checkout_started", "Checkout başlatan", None,
               "İzlenmiyor: sağlayıcı checkout başlangıcını iletmiyor.", available=False),
        _stage("paid_webhook", "Ödeme webhook kaydı", pick(pay, "ledger_entries"),
               "Webhook kaydı; banka girişi değildir."),
        _stage("provider_paid", "Sağlayıcı ödemesi", _money_marker(pick(pay, "provider_paid"))),
        _stage("bank_received", "Banka girişi (doğrulanmış gelir)", _money_marker(pick(pay, "bank_received")),
               "Yalnızca bu aşama doğrulanmış gelirdir."),
    ]
    for stage in stages:
        if stage["key"] in ("provider_paid", "bank_received") and stage["available"]:
            totals = pick(pay, stage["key"])
            stage["amount"] = _fmt(totals)
    return {"generated_at": now.isoformat(), "stages": stages,
            "errors": {n: s["error"] for n, s in
                       (("crm", crm), ("payments", pay), ("mail", mail), ("checked", checked))
                       if not s.get("available")}}


def _money_marker(totals):
    """Count of currencies with a non-zero amount; None when the source is unavailable."""
    if totals is None:
        return None
    return sum(1 for v in totals.values() if v)
