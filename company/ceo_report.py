"""Daily CEO report for the owner (Telegram).

Evidence-only: every number comes from a database row or the live readiness
endpoint. Revenue is split exactly as OWNER_DELEGATION_AND_AUTONOMY.md demands:
recorded sales (webhook) are never presented as collected revenue; only bank
settlements count as verified. No buyer e-mail/name ever appears in the report.
Each section fails independently so one broken table never hides the rest.
"""
from __future__ import annotations

import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.request import Request, urlopen

TR_TZ = timezone(timedelta(hours=3))  # Türkiye: fixed UTC+3 (no DST since 2016)
MAX_REPORT_LEN = 3600  # notify_owner trims at 3800; keep headroom
TWO = Decimal("0.01")


def _parse(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _since(value, since: datetime) -> bool:
    parsed = _parse(value)
    return bool(parsed and parsed >= since)


def _fetch(store, table: str, params: dict) -> list[dict]:
    if not hasattr(store, "_request"):
        raise LookupError("sqlite_mode")  # hosted (Supabase) data only
    rows = store._request(table, params=params)
    return rows if isinstance(rows, list) else []


def _money(value) -> Decimal:
    try:
        return Decimal(str(value if value is not None else 0))
    except InvalidOperation:
        return Decimal("0")


def _by_currency(rows: list[dict], key: str) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    for row in rows:
        totals[str(row.get("currency") or "USD").upper()] += _money(row.get(key))
    return dict(totals)


def _fmt(totals: dict[str, Decimal]) -> str:
    if not totals:
        return "0.00"
    return ", ".join(f"{v.quantize(TWO)} {cur}" for cur, v in sorted(totals.items()))


def _section(fn, *args) -> dict:
    try:
        return {"available": True, **fn(*args)}
    except Exception as exc:  # noqa: BLE001 - report must survive any single failure
        return {"available": False, "error": type(exc).__name__}


# ---------------------------------------------------------------- collectors

def _collect_tasks(store, since: datetime) -> dict:
    from .harness.privacy import redact

    rows = _fetch(store, "tasks", {
        "select": "task_id,description,status,created_at,updated_at",
        "order": "updated_at.desc", "limit": "500"})
    by_status = Counter(str(r.get("status")) for r in rows)
    completed = [r for r in rows if r.get("status") == "completed" and _since(r.get("updated_at"), since)]
    failed = [r for r in rows if r.get("status") == "failed" and _since(r.get("updated_at"), since)]
    outputs = _fetch(store, "agent_outputs", {
        "select": "output_id", "created_at": f"gte.{since.isoformat()}", "limit": "1000"})
    errors = Counter()
    for event in _fetch(store, "events", {
            "select": "task_id,details_json", "event_type": "eq.agent_task_failed",
            "created_at": f"gte.{since.isoformat()}", "limit": "200"}):
        details = event.get("details_json") or {}
        errors[str(details.get("error_type") or "unknown")] += 1
    try:
        dead = len(_fetch(store, "dead_letter_tasks", {"select": "task_id", "limit": "1000"}))
    except Exception:  # noqa: BLE001
        dead = None
    return {
        "by_status": dict(by_status),
        "created_window": sum(1 for r in rows if _since(r.get("created_at"), since)),
        "completed_window": len(completed),
        "failed_window": len(failed),
        "outputs_window": len(outputs),
        "dead_letter_total": dead,
        "error_types": dict(errors),
        "recent_completed": [
            redact(str(r.get("description") or ""))[0][:70] for r in completed[:3]],
    }


def _collect_agents(store, now: datetime, days: int = 7) -> dict:
    """Which of the configured roles actually produced a persisted output in the last ``days`` days."""
    from .agents import load_agents
    roster = [a.id for a in load_agents()]
    cutoff = (now - timedelta(days=days)).isoformat()
    rows = _fetch(store, "agent_outputs", {
        "select": "agent_id,created_at", "created_at": f"gte.{cutoff}", "limit": "2000"})
    active = {str(r.get("agent_id")) for r in rows if r.get("agent_id")}
    return {
        "days": days, "roster": len(roster),
        "active": sorted(a for a in roster if a in active),
        "silent": sorted(a for a in roster if a not in active),
    }


def _collect_llm(store, now: datetime) -> dict:
    """Month-to-date LLM tokens from recorded llm_usage events (counts only)."""
    from . import usage
    totals = usage.month_totals(store, now, use_cache=False)
    if not totals.get("available"):
        raise LookupError("llm_usage_unavailable")
    return totals


def _collect_crm(store, now: datetime, since: datetime) -> dict:
    companies = _fetch(store, "crm_companies", {
        "select": "company_id,stage,source_type,source_validation_status", "limit": "1000"})
    reviewable = ("reachable_match", "reachable_unparsed")
    offers = _fetch(store, "crm_offers", {"select": "status,created_at", "limit": "500"})
    followups = _fetch(store, "crm_followups", {
        "select": "due_at", "status": "eq.pending", "limit": "500"})
    mail = _fetch(store, "crm_mail_log", {
        "select": "category,direction", "created_at": f"gte.{since.isoformat()}", "limit": "500"})
    return {
        "companies": len(companies),
        "by_stage": dict(Counter(str(c.get("stage") or "new") for c in companies)),
        "human_verified": sum(1 for c in companies if c.get("source_type") == "human_verified"),
        "awaiting_review": sum(
            1 for c in companies
            if c.get("source_type") != "human_verified"
            and c.get("source_validation_status") in reviewable),
        "offers_by_status": dict(Counter(str(o.get("status")) for o in offers)),
        "followups_pending": len(followups),
        "followups_overdue": sum(
            1 for f in followups if (_parse(f.get("due_at")) or now) < now),
        "inbound_mail_window": dict(Counter(
            str(m.get("category")) for m in mail if m.get("direction") == "inbound")),
    }


def _collect_payments(store, since: datetime) -> dict:
    ledger = _fetch(store, "payment_ledger", {"select": "*", "limit": "2000"})
    payouts = _fetch(store, "provider_payouts", {"select": "*", "limit": "500"})
    settlements = _fetch(store, "bank_settlements", {"select": "*", "limit": "500"})
    memberships = _fetch(store, "memberships", {"select": "status", "limit": "1000"})
    paid = [p for p in payouts if str(p.get("status", "")).lower() == "paid"]
    recent = [r for r in ledger if _since(r.get("received_at"), since)]
    net = _by_currency(ledger, "net_estimate")
    provider_paid = _by_currency(paid, "amount")
    bank = _by_currency(settlements, "amount")
    zero = Decimal("0")
    return {
        "ledger_entries": len(ledger),
        "ledger_entries_window": len(recent),
        "gross_recorded": _by_currency(ledger, "gross_amount"),
        "gross_window": _by_currency(recent, "gross_amount"),
        "net_estimate": net,
        "provider_paid": provider_paid,
        "bank_received": bank,  # the only figure that counts as verified revenue
        "awaiting_payout": {c: max(zero, net[c] - provider_paid.get(c, zero)) for c in net},
        "awaiting_bank": {c: max(zero, provider_paid[c] - bank.get(c, zero)) for c in provider_paid},
        "refunds": sum(1 for r in ledger if r.get("entry_status") == "refund_reported"),
        "memberships": dict(Counter(str(m.get("status")) for m in memberships)),
    }


def _collect_products(store, since: datetime) -> dict:
    releases = _fetch(store, "product_releases", {
        "select": "product_id,release_status,created_at", "limit": "100"})
    entitlements = _fetch(store, "product_entitlements", {
        "select": "status,delivery_status", "limit": "1000"})
    return {
        "releases": dict(Counter(str(r.get("release_status")) for r in releases)),
        "releases_window": sum(1 for r in releases if _since(r.get("created_at"), since)),
        "delivery_pending": sum(
            1 for e in entitlements
            if e.get("status") == "active" and e.get("delivery_status") != "sent"),
    }


def _collect_readiness(url: str | None) -> dict:
    if not url:
        raise LookupError("no_readyz_url")
    request = Request(url, headers={"Accept": "application/json"})
    with urlopen(request, timeout=20) as response:  # noqa: S310 - fixed https URL from workflow
        data = json.loads(response.read().decode("utf-8"))
    commerce = data.get("commerce") or {}
    return {
        "commerce": {k: commerce.get(k) for k in (
            "bmc_webhook_configured", "bmc_membership_level_configured",
            "bmc_product_mapping_configured", "smtp_configured", "mail_mode",
            "telegram_owner_notifications_configured")},
        "worker_mode": "embedded" if (data.get("worker") or {}).get("enabled") else "actions",
        "database_ok": (data.get("database") or {}).get("connected") is True,
        "provider_ready": (data.get("provider") or {}).get("ready") is True,
    }


def collect(store, hours: int = 24, readyz_url: str | None = None,
            now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(hours=max(1, min(int(hours), 168)))
    return {
        "generated_at": now.isoformat(), "hours": int(hours),
        "tasks": _section(_collect_tasks, store, since),
        "agents": _section(_collect_agents, store, now),
        "llm": _section(_collect_llm, store, now),
        "crm": _section(_collect_crm, store, now, since),
        "payments": _section(_collect_payments, store, since),
        "products": _section(_collect_products, store, since),
        "readiness": _section(_collect_readiness, readyz_url),
    }


# ----------------------------------------------------------------- rendering

def _pairs(mapping: dict) -> str:
    return ", ".join(f"{k} {v}" for k, v in sorted(mapping.items())) or "yok"


def _na(section: dict) -> str:
    return f"(veri alınamadı: {section.get('error')})"


def attention_items(data: dict) -> list[str]:
    items: list[str] = []
    t, c, p, pr, r = (data[k] for k in ("tasks", "crm", "payments", "products", "readiness"))
    if t.get("available"):
        if t["failed_window"]:
            items.append(f"{t['failed_window']} görev son {data['hours']} saatte başarısız oldu")
        if t.get("dead_letter_total"):
            items.append(f"{t['dead_letter_total']} dead-letter kaydı incelenmeyi bekliyor")
    if c.get("available"):
        if c["awaiting_review"]:
            items.append(f"{c['awaiting_review']} şirket kaynağı insan incelemesi bekliyor")
        if c["followups_overdue"]:
            items.append(f"{c['followups_overdue']} takip gecikmiş")
    if p.get("available"):
        if p["awaiting_bank"] and any(v > 0 for v in p["awaiting_bank"].values()):
            items.append("Provider payout ödenmiş ama bankaya geçtiği kayıtlı değil")
        if p["refunds"]:
            items.append(f"{p['refunds']} iade kaydı var; BMC bakiyesiyle mutabakat yapın")
    if pr.get("available") and pr["delivery_pending"]:
        items.append(f"{pr['delivery_pending']} aktif hak sahibine ürün teslimatı bekliyor")
    if r.get("available"):
        cm = r["commerce"]
        labels = {
            "bmc_webhook_configured": "BMC webhook secret tanımsız",
            "bmc_membership_level_configured": "BMC_PRO_MEMBERSHIP_LEVEL_ID tanımsız",
            "bmc_product_mapping_configured": "BMC ürün eşlemesi (BMC_PRODUCT_LEVEL_MAP) tanımsız",
            "smtp_configured": "SMTP/destek mailbox tanımsız",
            "telegram_owner_notifications_configured": "Render'da Telegram satış bildirimi tanımsız",
        }
        items += [text for key, text in labels.items() if cm.get(key) is not True]
        if not r["database_ok"]:
            items.append("Render veritabanı bağlantısı sağlıksız")
        if not r["provider_ready"]:
            items.append("LLM sağlayıcısı hazır değil")
    for name in ("tasks", "crm", "payments", "products", "readiness"):
        if not data[name].get("available"):
            items.append(f"{name} bölümü okunamadı ({data[name].get('error')})")
    return items


def format_report(data: dict) -> str:
    local = (_parse(data["generated_at"]) or datetime.now(timezone.utc)).astimezone(TR_TZ)
    t, c, p, pr = data["tasks"], data["crm"], data["payments"], data["products"]
    lines = [f"📊 AI Company günlük rapor — {local:%d.%m.%Y %H:%M} (son {data['hours']} saat)", ""]

    lines.append("🛠 İşler")
    if t.get("available"):
        s = t["by_status"]
        lines += [
            f"Tamamlanan {t['completed_window']} | Başarısız {t['failed_window']} | "
            f"Yeni {t['created_window']} | Kuyrukta {s.get('planned', 0)} | Çalışan {s.get('running', 0)}",
            f"Ajan çıktısı {t['outputs_window']} | Dead-letter toplam "
            f"{t['dead_letter_total'] if t['dead_letter_total'] is not None else '?'}",
        ]
        if t["error_types"]:
            lines.append("Hata türleri: " + ", ".join(f"{k}×{v}" for k, v in sorted(t["error_types"].items())))
        lines += [f"• {d}" for d in t["recent_completed"]]
    else:
        lines.append(_na(t))

    a = data.get("agents") or {}
    if a.get("available"):
        line = f"🤖 Ajanlar (son {a['days']} gün): {len(a['active'])}/{a['roster']} rol çıktı üretti"
        if a["silent"]:
            line += " | sessiz: " + ", ".join(a["silent"])
        lines += ["", line]

    m = data.get("llm") or {}
    if m.get("available") and m.get("agent_calls"):
        line = f"🧮 LLM token (bu ay): {m['total_tokens']}"
        if m.get("budget"):
            line += f" / {m['budget']} bütçe"
        if m.get("unknown_calls"):
            line += f" | {m['unknown_calls']} çağrıda kullanım verisi yok"
        lines += ["", line]
    elif m.get("available"):
        lines += ["", "🧮 LLM token (bu ay): yok (kayıt yok)"]

    lines += ["", "👥 CRM / müşteri kazanımı"]
    if c.get("available"):
        lines += [
            f"Şirket {c['companies']} ({_pairs(c['by_stage'])}) | İnsan onaylı {c['human_verified']} "
            f"| İnceleme bekleyen {c['awaiting_review']}",
            f"Teklif taslağı: {_pairs(c['offers_by_status'])} | Takip bekleyen {c['followups_pending']} "
            f"(gecikmiş {c['followups_overdue']})",
            f"Gelen mail: {_pairs(c['inbound_mail_window'])}",
        ]
    else:
        lines.append(_na(c))

    lines += ["", "💳 Gelir"]
    if p.get("available"):
        lines += [
            f"Doğrulanmış gelir (banka girişi): {_fmt(p['bank_received'])}",
            f"Kayıtlı satış (webhook, brüt): {_fmt(p['gross_recorded'])} — {p['ledger_entries']} kayıt, "
            f"son dönemde {p['ledger_entries_window']} ({_fmt(p['gross_window'])})",
            f"Provider ödemesi (paid): {_fmt(p['provider_paid'])} | Payout bekleyen (tahmini net): "
            f"{_fmt(p['awaiting_payout'])} | Bankaya geçmeyen: {_fmt(p['awaiting_bank'])}",
            f"Üyelik: {_pairs(p['memberships'])} | İade kaydı {p['refunds']}",
            "Not: banka girişi doğrulanmadan gelir sayılmaz.",
        ]
    else:
        lines.append(_na(p))

    lines += ["", "📦 Ürün"]
    if pr.get("available"):
        lines.append(f"Release: {_pairs(pr['releases'])} (yeni {pr['releases_window']}) | "
                     f"Teslimat bekleyen {pr['delivery_pending']}")
    else:
        lines.append(_na(pr))

    attention = attention_items(data)
    lines += ["", "⚠️ Dikkat" if attention else "✅ Dikkat gerektiren madde yok"]
    lines += [f"• {a}" for a in attention]
    lines += ["", "(Rakamlar veritabanı kayıtlarıdır; ajan çıktıları doğrulanmamış öneridir.)"]
    text = "\n".join(lines)
    return text if len(text) <= MAX_REPORT_LEN else text[: MAX_REPORT_LEN - 1] + "…"


def build_report(store=None, hours: int = 24, readyz_url: str | None = None,
                 now: datetime | None = None) -> str:
    if store is None:
        from .store import TaskStore
        store = TaskStore()
    return format_report(collect(store, hours, readyz_url or os.getenv("AI_COMPANY_READYZ_URL"), now))
