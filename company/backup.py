"""Backup export, verification and restore planning for the company's durable records.

The export is read-only against the database. It writes one JSONL file per table plus a manifest
(row counts and SHA-256 per file) so a later drill can prove the copy is complete and untampered.
Secret-bearing columns (token / secret / password / api key) are dropped and the download-token
table is excluded entirely: delivery links are re-issued after a restore, never restored.
The result still contains personal data (buyer e-mails, CRM contacts): keep it private/encrypted
and never commit it (``backups/`` is git-ignored).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

FORMAT_VERSION = 1
PAGE_SIZE = 1000

# Parent tables first, so the order doubles as a foreign-key-safe restore order.
TABLE_KEYS: dict[str, str] = {
    "tasks": "task_id", "assignments": "assignment_id", "events": "event_id",
    "agent_outputs": "output_id", "dead_letter_tasks": "task_id",
    "approval_requests": "approval_id", "knowledge_notes": "note_id",
    "crm_companies": "company_id", "crm_contacts": "contact_id", "crm_offers": "offer_id",
    "crm_followups": "followup_id", "crm_activities": "activity_id", "crm_mail_log": "mail_id",
    "crm_suppressions": "suppression_id", "mail_send_log": "message_id",
    "product_releases": "product_id", "product_inventory": "product_id",
    "memberships": "subscription_id", "payment_events": "event_id", "payment_ledger": "event_id",
    "product_entitlements": "entitlement_id", "provider_payouts": "payout_id",
    "bank_settlements": "settlement_id",
}
EXCLUDED_TABLES = {"product_download_tokens": "token hashes are secret material; re-issue links after restore"}
SECRET_COLUMN = re.compile(r"(token|secret|passw(or)?d|api[_-]?key|private[_-]?key)", re.I)


class BackupError(Exception):
    pass


def _fetch_hosted(store, table: str, key: str) -> list[dict]:
    rows, offset = [], 0
    while True:
        page = store._request(table, params={
            "select": "*", "order": key, "limit": str(PAGE_SIZE), "offset": str(offset)})
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows
        offset += PAGE_SIZE


def _fetch_sqlite(store, table: str, key: str) -> list[dict] | None:
    with store._connect() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        if not exists:
            return None
        return [dict(r) for r in db.execute(f'SELECT * FROM "{table}" ORDER BY "{key}"').fetchall()]


def _scrub(rows: list[dict]) -> tuple[list[dict], list[str]]:
    dropped = sorted({c for r in rows for c in r if SECRET_COLUMN.search(c)})
    if not dropped:
        return rows, []
    return [{k: v for k, v in r.items() if k not in dropped} for r in rows], dropped


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def export_backup(store, out_dir, now: datetime | None = None) -> dict:
    """Write the backup; returns the manifest. ``complete`` is False if any table failed."""
    now = now or datetime.now(timezone.utc)
    out = Path(out_dir)
    if out.exists() and any(out.iterdir()):
        raise BackupError("output directory is not empty; use a new directory per backup")
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    hosted = hasattr(store, "_request")
    tables, errors, missing = {}, {}, []
    for table, key in TABLE_KEYS.items():
        try:
            rows = _fetch_hosted(store, table, key) if hosted else _fetch_sqlite(store, table, key)
        except Exception as exc:  # noqa: BLE001 - one broken table must not hide the others
            errors[table] = type(exc).__name__
            continue
        if rows is None:
            missing.append(table)
            continue
        rows, dropped = _scrub(rows)
        blob = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True, default=str) + "\n" for r in rows).encode()
        _write_private(out / f"{table}.jsonl", blob)
        tables[table] = {"rows": len(rows), "sha256": hashlib.sha256(blob).hexdigest(),
                         "key": key, "dropped_columns": dropped}
    manifest = {
        "format_version": FORMAT_VERSION, "created_at": now.isoformat(),
        "source": "supabase" if hosted else "sqlite", "complete": not errors,
        "contains_personal_data": True, "tables": tables, "excluded_tables": EXCLUDED_TABLES,
        "missing_tables": missing, "errors": errors,
    }
    _write_private(out / "manifest.json", json.dumps(manifest, indent=2, sort_keys=True).encode())
    return manifest


def verify_backup(backup_dir) -> dict:
    """Re-hash every file and re-count rows. Detects missing, altered or truncated files."""
    root = Path(backup_dir)
    problems: list[str] = []
    try:
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ok": False, "problems": ["manifest.json missing or unreadable"], "tables": 0, "rows": 0}
    if manifest.get("format_version") != FORMAT_VERSION:
        problems.append(f"unsupported format_version: {manifest.get('format_version')}")
    if not manifest.get("complete"):
        problems.append(f"backup was incomplete: {sorted((manifest.get('errors') or {}))}")
    total = 0
    for table, meta in (manifest.get("tables") or {}).items():
        path = root / f"{table}.jsonl"
        try:
            blob = path.read_bytes()
        except OSError:
            problems.append(f"{table}: file missing")
            continue
        if hashlib.sha256(blob).hexdigest() != meta.get("sha256"):
            problems.append(f"{table}: checksum mismatch")
            continue
        lines = [ln for ln in blob.decode("utf-8").split("\n") if ln]
        if len(lines) != meta.get("rows"):
            problems.append(f"{table}: row count {len(lines)} != manifest {meta.get('rows')}")
            continue
        key = meta.get("key")
        for number, line in enumerate(lines, 1):
            try:
                row = json.loads(line)
            except ValueError:
                problems.append(f"{table}: line {number} is not valid JSON")
                break
            if not isinstance(row, dict) or key not in row:
                problems.append(f"{table}: line {number} lacks key '{key}'")
                break
        total += len(lines)
    return {"ok": not problems, "problems": problems,
            "tables": len(manifest.get("tables") or {}), "rows": total}


def restore_plan(backup_dir) -> dict:
    """Dry-run: verify, then list the foreign-key-safe load order and what must be regenerated."""
    report = verify_backup(backup_dir)
    manifest = {}
    try:
        manifest = json.loads((Path(backup_dir) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    tables = manifest.get("tables") or {}
    order = [t for t in TABLE_KEYS if t in tables]
    notes = [f"{t}: {why}" for t, why in (manifest.get("excluded_tables") or {}).items()]
    notes += [f"{t}: dropped secret columns {meta['dropped_columns']}" for t, meta in tables.items()
              if meta.get("dropped_columns")]
    notes += [f"{t}: not present in this backup" for t in manifest.get("missing_tables", [])]
    return {"ok": report["ok"], "problems": report["problems"], "load_order": order,
            "rows": {t: tables[t]["rows"] for t in order}, "notes": notes}
