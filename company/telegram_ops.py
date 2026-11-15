"""Read-only Telegram operations reports and approval-gated CRM source review."""
from __future__ import annotations

import json
import os
from collections import Counter
from urllib.request import Request, urlopen


def _rows(store, table, **params):
    return store._request(table, params={"select": "*", **params})


def _money(value, currency):
    try:
        return f"{float(value or 0):,.2f} {currency or 'USD'}"
    except (TypeError, ValueError):
        return f"0.00 {currency or 'USD'}"


def income_report(store):
    ledger = _rows(store, "payment_ledger", order="received_at.desc", limit="500")
    payouts = _rows(store, "provider_payouts", order="created_at.desc", limit="200")
    banks = _rows(store, "bank_settlements", order="received_at.desc", limit="200")

    def totals(rows, field):
        result = Counter()
        for row in rows:
            result[str(row.get("currency") or "USD")] += float(row.get(field) or 0)
        return result

    gross = totals(ledger, "gross_amount")
    bank_total = totals(banks, "amount")
    paid_rows = [
        row for row in payouts
        if str(row.get("status") or "").lower() in {"paid", "completed", "succeeded"}
    ]
    provider_paid = totals(paid_rows, "amount")
    bank_by_payout = Counter()
    for row in banks:
        payout_id = str(row.get("provider_payout_id") or "").strip()
        if payout_id:
            currency = str(row.get("currency") or "USD")
            bank_by_payout[(currency, payout_id)] += float(row.get("amount") or 0)

    matched_paid_ids = set()
    waiting_by_id = Counter()
    payout_without_id = Counter()
    for row in paid_rows:
        currency = str(row.get("currency") or "USD")
        amount = float(row.get("amount") or 0)
        payout_id = str(row.get("provider_payout_id") or "").strip()
        if not payout_id:
            payout_without_id[currency] += amount
            continue
        matched_paid_ids.add((currency, payout_id))
        waiting_by_id[currency] += max(amount - bank_by_payout[(currency, payout_id)], 0)

    bank_unmatched = Counter()
    for row in banks:
        currency = str(row.get("currency") or "USD")
        amount = float(row.get("amount") or 0)
        payout_id = str(row.get("provider_payout_id") or "").strip()
        if not payout_id or (currency, payout_id) not in matched_paid_ids:
            bank_unmatched[currency] += amount
    for currency, payout_id in matched_paid_ids:
        excess = max(bank_by_payout[(currency, payout_id)] - next(
            float(row.get("amount") or 0) for row in paid_rows
            if str(row.get("currency") or "USD") == currency
            and str(row.get("provider_payout_id") or "").strip() == payout_id
        ), 0)
        bank_unmatched[currency] += excess

    currencies = sorted(
        set(gross) | set(provider_paid) | set(bank_total) | set(waiting_by_id)
        | set(payout_without_id) | set(bank_unmatched)
    ) or ["USD"]
    lines = ["💰 GELİR RAPORU", "Banka girişi doğrulanmadan gelir sayılmaz."]
    for cur in currencies:
        aggregate_gap = max(provider_paid[cur] - bank_total[cur], 0)
        lines += [
            f"{cur} — Ledger kayıtlı satış (brüt): {_money(gross[cur], cur)}",
            f"{cur} — Provider payout (paid): {_money(provider_paid[cur], cur)}",
            f"{cur} — ID eşleşmesine göre bankaya geçmeyen payout: {_money(waiting_by_id[cur], cur)}",
            f"{cur} — Payout ID bulunmayan paid payout: {_money(payout_without_id[cur], cur)}",
            f"{cur} — Banka girişi: {_money(bank_total[cur], cur)}",
            f"{cur} — Payout ID ile eşleşmeyen/fazla banka girişi: {_money(bank_unmatched[cur], cur)}",
            f"{cur} — Toplam tutar farkı (yaklaşık): {_money(aggregate_gap, cur)}",
        ]
    lines.append(
        f"Kayıt: {len(ledger)} ledger / {len(payouts)} payout / {len(banks)} banka satırı"
    )
    lines.append(
        "Not: Bankaya geçmeyen payout yalnızca aynı currency ve provider_payout_id ile "
        "eşleşen kayıtlar üzerinden hesaplanır. ID'siz payout ve eşleşmeyen banka satırları "
        "ayrı gösterilir; toplam tutar farkı tek başına transfer mutabakatı değildir."
    )
    return "\n".join(lines)


def crm_report(store):
    companies = _rows(store, "crm_companies", order="updated_at.desc", limit="500")
    stages = Counter(str(x.get("stage") or "new") for x in companies)
    pending = [x for x in companies if x.get("source_validation_status") in ("reachable_match", "reachable_unparsed")
               and x.get("source_type") != "human_verified"]
    lines = ["👥 CRM HUNİSİ", f"Toplam şirket: {len(companies)}"]
    lines += [f"• {stage}: {count}" for stage, count in sorted(stages.items())]
    lines.append(f"İnsan incelemesi bekleyen kaynak: {len(pending)}")
    for item in pending[:10]:
        lines.append(f"• {item.get('company_name','(isimsiz)')} | {item.get('company_id')} | {item.get('source_validation_status')} | {item.get('source_url')}")
    if not pending:
        lines.append("İnceleme bekleyen şirket yok.")
    lines.append("Adaylar salt okunur listelenir; satış aşamasına otomatik geçirilmez.")
    return "\n".join(lines)[:3900]


def errors_report(store):
    failed = _rows(store, "tasks", status="eq.failed", order="updated_at.desc", limit="100")
    dead = _rows(store, "dead_letter_tasks", order="archived_at.desc", limit="100")
    counts = Counter()
    for row in dead:
        err = row.get("last_error") or {}
        if isinstance(err, str):
            try: err = json.loads(err)
            except ValueError: err = {"error_type": err[:100]}
        counts[str((err or {}).get("error_type") or "unknown")] += 1
    lines = [f"🧯 HATALAR — failed: {len(failed)} | dead-letter: {len(dead)}"]
    lines += [f"• {kind}: {count}" for kind, count in counts.most_common()]
    for row in dead[:8]:
        err = row.get("last_error") or {}
        if isinstance(err, str):
            try: err = json.loads(err)
            except ValueError: err = {"error_summary": err}
        lines.append(f"• {row.get('task_id')} | {((err or {}).get('error_summary') or 'Ayrıntı yok')[:180]}")
    lines.append("Bu komut salt okunurdur; tekrar kuyruğa alma veya görev çalıştırma yapmaz.")
    return "\n".join(lines)[:3900]


def live_status():
    url = os.getenv("AI_COMPANY_READYZ_URL", "https://ai-company-ferd.onrender.com/readyz").strip()
    if not url.startswith("https://"):
        return "🔴 /readyz URL HTTPS olmalı; canlı kontrol yapılmadı."
    try:
        req = Request(url, headers={"Accept": "application/json"})
        with urlopen(req, timeout=12) as response:
            data = json.loads(response.read().decode("utf-8"))
            code = response.status
        db = (data.get("database") or {}).get("connected")
        worker = (data.get("worker") or {})
        provider = (data.get("provider") or {}).get("ready")
        worker_ok = not worker.get("enabled") or worker.get("running") is True
        ready = data.get("ready") is True or (db is True and provider is True and worker_ok)
        return "\n".join([
            f"🩺 CANLI SERVİS DURUMU — HTTP {code}",
            f"Veritabanı: {'✅' if db is True else '❌' if db is False else 'bilinmiyor'}",
            f"Worker: {'çalışıyor' if worker.get('running') else 'açık' if worker.get('enabled') else 'kapalı'}",
            f"AI sağlayıcısı: {'hazır' if provider is True else 'hazır değil / bilinmiyor'}",
            f"Durum: {'✅ READY' if code == 200 and ready else '⚠️ KONTROL GEREKLİ'}",
        ])
    except Exception as exc:
        return f"🔴 Canlı /readyz kontrolü başarısız: {type(exc).__name__}"


def pending_company_reviews(store, limit=8):
    rows = _rows(store, "crm_companies", source_validation_status="in.(reachable_match,reachable_unparsed)",
                 source_type="neq.human_verified", order="updated_at.desc", limit=str(max(1, min(limit, 10))))
    return rows
