"""Cloud API and minimal dashboard for the 14-role AI Company."""
from __future__ import annotations

import asyncio
import base64
import hmac
import hashlib
import json
import os
import re
import secrets
import threading
import uuid
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from company.agents import agent_summary, load_agents
from company.approvals import (
    ApprovalError, action_requires_approval, consume_action_approval,
)
from company.mailbox import mail_status, run_mail_forever
from company.delivery import send_product_delivery_email
from company.notifier import (
    notifier_configured,
    notify_cancellation,
    notify_sale,
    notify_unexpected_payment,
    notify_owner,
)
from company.scheduler import auto_tasks_enabled
from company.store import TaskStore
from company.llm import GeminiProvider, GroqProvider
from company.worker import run_supervised, supervisor_status

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"
DB_PATH = Path(os.getenv("AI_COMPANY_DB_PATH", "/tmp/ai-company/company.db"))
store = TaskStore(DB_PATH)
app = FastAPI(title="New Akkurt AI Company", version="0.2.1")
app.mount("/assets", StaticFiles(directory=WEB_DIR), name="assets")

_worker_stop_event = threading.Event()
_worker_thread: threading.Thread | None = None
_worker_lock = threading.Lock()
_WORKER_POLL_SECONDS = 15

def worker_status() -> dict[str, Any]:
    enabled = os.getenv("AI_COMPANY_EMBEDDED_WORKER", "").strip().lower() == "true"
    running = bool(_worker_thread and _worker_thread.is_alive())
    return {
        "enabled": enabled,
        "running": running,
        "mode": "embedded_supabase_poll" if enabled else "disabled",
        "poll_seconds": _WORKER_POLL_SECONDS,
        **supervisor_status(),
    }


@app.on_event("startup")
def start_embedded_worker() -> None:
    global _worker_thread
    if os.getenv("AI_COMPANY_EMBEDDED_WORKER", "").strip().lower() != "true":
        # Make a silently disabled worker visible in the logs (queue would not drain on Render).
        print("agent_worker: WARNING embedded worker disabled; set AI_COMPANY_EMBEDDED_WORKER=true "
              "or rely on the GitHub Actions worker", flush=True)
        return
    with _worker_lock:
        if _worker_thread and _worker_thread.is_alive():
            return
        missing = [key for key in (
            "SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_DB_GATE_KEY"
        ) if not os.getenv(key)]
        if not (os.getenv("GEMINI_API_KEY") or os.getenv("GROQ_API_KEY")):
            missing.append("GEMINI_API_KEY or GROQ_API_KEY")
        if missing:
            print("agent_worker: startup blocked; missing environment keys: " + ", ".join(missing), flush=True)
            return
        _worker_stop_event.clear()
        _worker_thread = threading.Thread(
            target=run_supervised,
            kwargs={"stop_event": _worker_stop_event, "poll_seconds": _WORKER_POLL_SECONDS},
            name="ai-company-agent-worker",
            daemon=True,
        )
        _worker_thread.start()
        print("agent_worker: embedded worker started; analysis_only=true", flush=True)


@app.on_event("shutdown")
def stop_embedded_worker() -> None:
    _worker_stop_event.set()
    thread = _worker_thread
    if thread and thread.is_alive():
        thread.join(timeout=25)
    print("agent_worker: embedded worker shutdown requested", flush=True)


# --- Optional embedded services: owner mailbox loop and Telegram intake -------------
_services_stop_event = threading.Event()
_service_threads: dict[str, threading.Thread] = {}


def _flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() == "true"


def _run_telegram_intake(stop_event: threading.Event) -> None:
    from company.telegram import TelegramIntake
    try:
        TelegramIntake().poll_forever(stop_event=stop_event)
    except ValueError as exc:  # missing token / allow-list
        print(f"telegram: intake not started: {exc}", flush=True)


@app.on_event("startup")
def start_embedded_services() -> None:
    _services_stop_event.clear()
    targets = {
        "mail": (_flag("AI_COMPANY_EMBEDDED_MAIL"),
                 lambda: run_mail_forever(stop_event=_services_stop_event)),
        "telegram": (_flag("AI_COMPANY_EMBEDDED_TELEGRAM"),
                     lambda: _run_telegram_intake(_services_stop_event)),
    }
    for name, (enabled, target) in targets.items():
        existing = _service_threads.get(name)
        if not enabled or (existing and existing.is_alive()):
            continue
        thread = threading.Thread(target=target, name=f"ai-company-{name}", daemon=True)
        _service_threads[name] = thread
        thread.start()


@app.on_event("shutdown")
def stop_embedded_services() -> None:
    _services_stop_event.set()
    for thread in _service_threads.values():
        if thread.is_alive():
            thread.join(timeout=10)


def services_status() -> dict[str, Any]:
    return {
        "scheduler": {"enabled": auto_tasks_enabled()},
        "notifier": {"configured": notifier_configured()},
        "mail": {**mail_status(), "running": bool(
            _service_threads.get("mail") and _service_threads["mail"].is_alive())},
        "telegram": {"enabled": _flag("AI_COMPANY_EMBEDDED_TELEGRAM"), "running": bool(
            _service_threads.get("telegram") and _service_threads["telegram"].is_alive())},
    }


class TaskInput(BaseModel):
    description: str = Field(min_length=5, max_length=4000)


class ApprovalRequestInput(BaseModel):
    action: str = Field(min_length=1, max_length=80)
    scope: dict[str, Any] = Field(default_factory=dict)
    requested_by: str = Field(default="owner_api", min_length=1, max_length=80)
    expires_hours: int = Field(default=24, ge=1, le=168)


class ApprovalDecisionInput(BaseModel):
    decision: Literal["approved", "rejected"]
    note: str = Field(default="", max_length=1000)


class ProductPublishInput(BaseModel):
    approval_id: str = Field(min_length=8, max_length=160)


def require_api_key(authorization: str | None = Header(default=None)) -> None:
    expected = os.getenv("AI_COMPANY_API_KEY", "")
    if not expected:
        raise HTTPException(status_code=503, detail="AI Company API key is not configured on the server")
    supplied = authorization.removeprefix("Bearer ").strip() if authorization else ""
    # Compare bytes: compare_digest raises TypeError for non-ASCII str, which
    # would turn a malformed Authorization header into a 500 instead of a 401.
    if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid API key")


def provider_status() -> dict[str, Any]:
    gemini_configured = bool(os.getenv("GEMINI_API_KEY", "").strip())
    groq_configured = bool(os.getenv("GROQ_API_KEY", "").strip())
    small_local = bool(os.getenv("AI_COMPANY_LOCAL_SMALL_URL") and os.getenv("AI_COMPANY_LOCAL_SMALL_MODEL"))
    large_local = bool(os.getenv("AI_COMPANY_LOCAL_LARGE_URL") and os.getenv("AI_COMPANY_LOCAL_LARGE_MODEL"))
    tiered = os.getenv("AI_COMPANY_ROUTING", "").strip().lower() == "tiered" or small_local or large_local
    local_configured = bool(tiered and (small_local or large_local))
    gemini_model = os.getenv("AI_COMPANY_GEMINI_MODEL", GeminiProvider.DEFAULT_MODEL)
    groq_model = os.getenv("GROQ_MODEL", GroqProvider.DEFAULT_MODEL)
    primary_model = gemini_model if gemini_configured else (groq_model if groq_configured else (
        os.getenv("AI_COMPANY_LOCAL_LARGE_MODEL") if large_local else os.getenv("AI_COMPANY_LOCAL_SMALL_MODEL")
    ))
    return {
        "gemini": gemini_configured,
        "groq": groq_configured,
        "ollama": local_configured,
        "model": primary_model or "",
        "fallback_model": groq_model if gemini_configured and groq_configured else None,
        "ready": gemini_configured or groq_configured or local_configured,
    }



def commerce_status() -> dict[str, Any]:
    """Expose configuration presence only; never return secrets or customer data."""
    smtp_keys = ("MAIL_SMTP_HOST", "MAIL_USER", "MAIL_PASSWORD", "MAIL_FROM")
    return {
        "bmc_webhook_configured": bool(os.getenv("BMC_WEBHOOK_SECRET")),
        "bmc_shop_mapping_configured": bool(os.getenv("BMC_EXTRA_PRODUCT_MAP")),
        "bmc_membership_level_configured": bool(os.getenv("BMC_PRO_MEMBERSHIP_LEVEL_ID")),
        "bmc_product_mapping_configured": bool(os.getenv("BMC_PRODUCT_LEVEL_MAP")),
        "smtp_configured": all(os.getenv(key) for key in smtp_keys),
        "mail_mode": os.getenv("AI_COMPANY_MAIL_MODE", "draft").strip().lower() or "draft",
        "telegram_owner_notifications_configured": bool(
            os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_OWNER_CHAT_ID")
        ),
    }


def database_status() -> dict[str, Any]:
    required = ("SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_DB_GATE_KEY")
    configured = {key: bool(os.getenv(key)) for key in required}
    backend = "supabase" if all(configured.values()) else "sqlite_ephemeral"
    try:
        store.list_tasks(limit=1)
        return {"backend": backend, "connected": True, "configured": configured, "error": None}
    except Exception as exc:  # expose safe diagnostic text, never credentials
        message = str(exc)
        safe_message = message[:240] if message else type(exc).__name__
        for key in required + ("GEMINI_API_KEY",):
            secret = os.getenv(key, "")
            if secret:
                safe_message = safe_message.replace(secret, "[redacted]")
        return {
            "backend": backend,
            "connected": False,
            "configured": configured,
            "error": safe_message,
        }


def _parse_activity_time(value: Any) -> datetime | None:
    """Parse Supabase ISO timestamps and SQLite 'YYYY-MM-DD HH:MM:SS' (naive UTC) values."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def queue_activity(now: datetime | None = None) -> dict[str, Any]:
    """Liveness evidence for the queue consumer: age of the newest task update.

    Informational only (never changes `ready`); the scheduled readiness monitor
    decides whether the age is too old. Exposes timestamps/ages, no task content.
    """
    now = now or datetime.now(timezone.utc)
    try:
        rows = store.list_tasks(limit=100)
    except Exception as exc:  # noqa: BLE001 - diagnostics must not break /readyz
        return {"last_task_activity_at": None, "age_minutes": None,
                "error": type(exc).__name__}
    times = [t for t in (_parse_activity_time(r.get("updated_at") or r.get("created_at"))
                         for r in rows) if t]
    if not times:
        return {"last_task_activity_at": None, "age_minutes": None, "error": None}
    latest = max(times)
    return {
        "last_task_activity_at": latest.isoformat(),
        "age_minutes": max(0, int((now - latest).total_seconds() // 60)),
        "error": None,
    }


@app.get("/healthz")
def healthz():
    return {"ok": True, "service": "ai-company", "agents": len(load_agents())}


@app.get("/readyz")
def readiness():
    provider = provider_status()
    database = database_status()
    worker = worker_status()
    worker_ready = not worker["enabled"] or worker["running"]
    return {
        "ok": True,
        "ready": bool(provider["ready"] and database["connected"] and worker_ready),
        "service": "ai-company",
        "agents": len(load_agents()),
        "provider": provider,
        "database": database,
        "worker": worker,
        "queue": queue_activity(),
        "services": services_status(),
        "commerce": commerce_status(),
        "mode": "analysis_only",
        "external_actions_enabled": False,
    }


@app.api_route("/", methods=["GET", "HEAD"])
def storefront():
    return FileResponse(WEB_DIR / "sales.html")


@app.get("/sales")
def sales_page():
    return FileResponse(WEB_DIR / "sales.html")


@app.get("/admin")
def dashboard():
    return FileResponse(WEB_DIR / "index.html")

@app.get("/payments")
def payments_dashboard():
    return FileResponse(WEB_DIR / "payments.html")


@app.get("/checkout")
def checkout():
    target = os.getenv("BMC_PRO_CHECKOUT_URL", "https://buymeacoffee.com/sevketkaynar").strip()
    if not target.startswith("https://buymeacoffee.com/"):
        raise HTTPException(status_code=503, detail="Secure checkout URL is not configured.")
    return RedirectResponse(target, status_code=303)


@app.get("/api/status", dependencies=[Depends(require_api_key)])
def status():
    return {
        "service": "New Akkurt AI Company",
        "agents": len(load_agents()),
        "provider": provider_status(),
        "mode": "analysis_only",
        "external_actions_enabled": False,
        "database": database_status(),
        "worker": worker_status(),
    }


@app.get("/api/agents", dependencies=[Depends(require_api_key)])
def agents():
    return {"agents": agent_summary()}


@app.get("/api/tasks", dependencies=[Depends(require_api_key)])
def tasks():
    return {"tasks": store.list_tasks(limit=50)}


@app.get("/api/tasks/{task_id}", dependencies=[Depends(require_api_key)])
def task_detail(task_id: str):
    item = store.get_task(task_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return item


@app.post("/api/tasks", dependencies=[Depends(require_api_key)])
def create_task(payload: TaskInput):
    item = store.create_task(payload.description)
    store.assign_agents(item["task_id"], [agent.id for agent in load_agents()])
    return {"task_id": item["task_id"], "status": "planned", "assigned_agents": len(load_agents())}


@app.post("/api/tasks/{task_id}/run", dependencies=[Depends(require_api_key)])
def start_analysis(task_id: str):
    item = store.get_task(task_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Task not found")
    if not provider_status()["ready"]:
        raise HTTPException(status_code=503, detail="No AI provider (GEMINI_API_KEY / GROQ_API_KEY) is configured.")
    if item["status"] == "running":
        return {"task_id": task_id, "status": "running"}
    if item["status"] == "completed":
        return {"task_id": task_id, "status": "completed"}
    if item["status"] == "failed":
        raise HTTPException(status_code=409, detail="Task failed; inspect persisted events before retrying.")
    return {"task_id": task_id, "status": "queued", "worker": worker_status()}


@app.get("/api/tasks/{task_id}/run-status", dependencies=[Depends(require_api_key)])
def analysis_status(task_id: str):
    item = store.get_task(task_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return {
        "task_id": task_id,
        "status": item["status"],
        "output_count": len(item.get("agent_outputs", [])),
        "worker": worker_status(),
    }


@app.get("/api/approvals", dependencies=[Depends(require_api_key)])
def list_approvals():
    return {"approvals": store.list_approval_requests(limit=100)}


@app.post("/api/approvals", dependencies=[Depends(require_api_key)])
def create_approval(payload: ApprovalRequestInput):
    try:
        if not action_requires_approval(payload.action):
            raise HTTPException(status_code=400, detail="This action does not require an approval request.")
        item = store.create_approval_request(
            payload.action, payload.scope, payload.requested_by, payload.expires_hours
        )
        from company.notifier import notify_approval_request
        notify_approval_request(item)  # best-effort one-tap Telegram buttons
        return item
    except ApprovalError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/approvals/{approval_id}/decision", dependencies=[Depends(require_api_key)])
def decide_approval(approval_id: str, payload: ApprovalDecisionInput):
    try:
        return store.decide_approval_request(
            approval_id, payload.decision, "owner_api", payload.note
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def require_action_approval(action: str, approval_id: str | None, scope: dict[str, Any] | None = None):
    """Call immediately before any external side effect (publish, deploy, send, spend, etc.)."""
    try:
        return consume_action_approval(store, action, approval_id, scope or {})
    except ApprovalError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _verify_bmc_signature(raw_body: bytes, secret: str, signature: str) -> bool:
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


def _iso_timestamp(value: Any) -> str | None:
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)) or str(value).strip().isdigit():
            return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def _load_bmc_extra_product_map() -> dict:
    raw = os.getenv("BMC_EXTRA_PRODUCT_MAP", "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=503, detail="BMC_EXTRA_PRODUCT_MAP is invalid JSON.") from exc
    if not isinstance(value, dict):
        raise HTTPException(status_code=503, detail="BMC_EXTRA_PRODUCT_MAP must be a JSON object.")
    return value


def _bmc_extra_reference(payment_id: Any, extra_id: Any, index: int) -> str:
    safe_payment = re.sub(r"[^A-Za-z0-9_-]", "-", str(payment_id or "unknown"))[:45]
    safe_extra = re.sub(r"[^A-Za-z0-9_-]", "-", str(extra_id or "unknown"))[:30]
    return f"bmc-extra-{safe_payment}-{safe_extra}-{index}"[:120]


def _write_payment_ledger_row(ledger_row: dict) -> bool:
    if hasattr(store, "_request"):
        rows = store._request(
            "payment_ledger", "POST", {"on_conflict": "event_id"}, ledger_row,
            "resolution=ignore-duplicates,return=representation"
        )
        return bool(rows)
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS payment_ledger (
            event_id TEXT PRIMARY KEY,event_type TEXT NOT NULL,subscription_id TEXT,
            product_code TEXT NOT NULL,gross_amount REAL NOT NULL,currency TEXT NOT NULL,
            platform_fee_amount REAL NOT NULL,processing_fee_estimate REAL NOT NULL,
            net_estimate REAL NOT NULL,entry_status TEXT NOT NULL,provider_created_at TEXT,
            received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,raw_event TEXT NOT NULL)""")
        cur = db.execute("""INSERT OR IGNORE INTO payment_ledger
            (event_id,event_type,subscription_id,product_code,gross_amount,currency,
             platform_fee_amount,processing_fee_estimate,net_estimate,entry_status,
             provider_created_at,raw_event) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ledger_row["event_id"], ledger_row["event_type"], ledger_row.get("subscription_id"),
             ledger_row["product_code"], float(ledger_row["gross_amount"]), ledger_row["currency"],
             float(ledger_row["platform_fee_amount"]), float(ledger_row["processing_fee_estimate"]),
             float(ledger_row["net_estimate"]), ledger_row["entry_status"],
             ledger_row.get("provider_created_at"), json.dumps(ledger_row["raw_event"])))
    return cur.rowcount == 1


async def _handle_bmc_extra_purchase(event: dict, event_key: str, data: dict):
    extra_map = _load_bmc_extra_product_map()
    if not extra_map:
        raise HTTPException(status_code=503, detail="BMC_EXTRA_PRODUCT_MAP is not configured.")
    extras = data.get("extras")
    if not isinstance(extras, list) or not extras:
        raise HTTPException(status_code=400, detail="BMC extra purchase contains no shop items.")

    payment_id = data.get("id") or data.get("transaction_id") or data.get("psp_id")
    if not payment_id:
        raise HTTPException(status_code=400, detail="BMC extra purchase has no payment identifier.")
    statuses = []
    for index, extra in enumerate(extras):
        if not isinstance(extra, dict):
            raise HTTPException(status_code=400, detail="Invalid BMC extra item.")
        extra_id = str(extra.get("id") or "").strip()
        mapping = extra_map.get(extra_id)
        if isinstance(mapping, str):
            mapping = {"product_id": mapping}
        if not extra_id or not isinstance(mapping, dict):
            await asyncio.to_thread(
                notify_owner,
                f"⚠️ BMC shop item eşlemesi eksik. Extra ID: {extra_id or 'missing'}; "
                "BMC_EXTRA_PRODUCT_MAP ayarını tamamlayın.",
                category="alert",
            )
            raise HTTPException(status_code=503, detail=f"BMC shop item {extra_id or 'unknown'} is not mapped.")

        product_id = str(mapping.get("product_id") or "").strip()
        if not product_id:
            raise HTTPException(status_code=503, detail=f"BMC shop item {extra_id} has no product_id mapping.")
        try:
            quantity = int(extra.get("quantity", 1))
            item_amount = Decimal(str(extra.get("amount", "0")))
            expected_unit_price = Decimal(str(mapping.get("price_usd", "0")))
        except (ValueError, InvalidOperation):
            raise HTTPException(status_code=400, detail=f"Invalid price or quantity for BMC shop item {extra_id}.")
        if quantity < 1 or quantity > 100 or item_amount <= 0 or expected_unit_price <= 0:
            raise HTTPException(status_code=400, detail=f"Invalid price or quantity for BMC shop item {extra_id}.")
        currency = str(extra.get("currency") or data.get("currency") or "").upper()
        expected_total = expected_unit_price * quantity
        if currency != "USD" or item_amount not in {expected_unit_price, expected_total}:
            await asyncio.to_thread(
                notify_owner,
                f"⚠️ BMC shop item fiyat/para birimi eşleşmedi. Extra ID: {extra_id}; "
                f"gelen: {item_amount} {currency}; beklenen birim: {expected_unit_price} USD."
            )
            raise HTTPException(status_code=503, detail=f"Price/currency mismatch for BMC shop item {extra_id}.")
        gross = item_amount * quantity if item_amount == expected_unit_price else item_amount

        release = store.get_product_release(product_id)
        if not release:
            await asyncio.to_thread(
                notify_owner,
                f"⚠️ BMC shop item {extra_id} için product_id bulunamadı: {product_id}"
            )
            raise HTTPException(status_code=503, detail=f"Mapped product release {product_id} was not found.")

        extra_ref = _bmc_extra_reference(payment_id, extra_id, index)
        item_event_key = "bmc-extra-" + hashlib.sha256(
            f"{payment_id}|{extra_id}|{index}".encode("utf-8")
        ).hexdigest()
        ledger_exists = store.get_payment_event(item_event_key)
        if not ledger_exists:
            order_total = Decimal(str(data.get("amount", gross)))
            application_fee = Decimal(str(data.get("application_fee", "0") or "0"))
            reported_fee = None
            if order_total > 0 and application_fee > 0:
                reported_fee = (application_fee * gross / order_total).quantize(Decimal("0.01"))
            platform_fee, processing_fee, payout_fee = estimate_fees(gross, reported_fee)
            product_code = str(mapping.get("product_code") or product_id)[:80]
            ledger_row = {
                "event_id": item_event_key, "event_type": "extra_purchase.created",
                "subscription_id": extra_ref, "product_code": product_code,
                "gross_amount": str(gross), "currency": currency,
                "platform_fee_amount": str(platform_fee),
                "processing_fee_estimate": str(processing_fee),
                "net_estimate": str(gross - platform_fee - processing_fee - payout_fee),
                "entry_status": "recognized_estimate",
                "provider_created_at": _iso_timestamp(data.get("created_at") or event.get("created")),
                "raw_event": {"event": event, "extra": extra},
            }
            try:
                _write_payment_ledger_row(ledger_row)
            except Exception as exc:
                print(f"payment_ledger: extra write failed; error_type={type(exc).__name__}", flush=True)
                raise HTTPException(status_code=503, detail="Payment ledger temporarily unavailable.")

        entitlement_result = store.create_product_entitlement(
            item_event_key, extra_ref, product_id,
            data.get("supporter_email"), data.get("supporter_name"),
        )
        entitlement = entitlement_result.get("entitlement") if entitlement_result else None
        if not entitlement:
            raise HTTPException(status_code=503, detail="Could not create product entitlement.")
        status = await _deliver_product_entitlement(entitlement, release)
        store.record_payment_event(item_event_key, "extra_purchase.created", extra_ref)
        statuses.append({"extra_id": extra_id, "product_id": product_id, "delivery_status": status})
        await asyncio.to_thread(notify_sale, "extra_purchase.created", {
            "supporter_email": data.get("supporter_email"),
            "supporter_name": data.get("supporter_name"),
            "membership_level_name": str(mapping.get("product_name") or extra.get("title") or release["name"]),
            "amount": str(gross), "currency": currency, "delivery_status": status,
        })

    store.record_payment_event(event_key, "extra_purchase.created", str(payment_id))
    return {"ok": True, "items_processed": len(statuses), "items": statuses}


def _load_bmc_product_level_map() -> dict:
    raw = os.getenv("BMC_PRODUCT_LEVEL_MAP", "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=503, detail="BMC_PRODUCT_LEVEL_MAP is invalid JSON.") from exc
    if not isinstance(value, dict):
        raise HTTPException(status_code=503, detail="BMC_PRODUCT_LEVEL_MAP must be a JSON object.")
    return value


SUMMARY_PAGE_SIZE = 1000   # Supabase API max-rows defaults to 1000: larger pages are silently cut
SUMMARY_ROW_CAP = 20000


def _fetch_all_rows(table: str, order: str, cap: int = SUMMARY_ROW_CAP) -> tuple[list[dict], bool]:
    """Page through a table so totals are not silently computed from a truncated slice.

    Returns (rows, truncated). `truncated` is True when the safety cap stopped the scan.
    """
    rows: list[dict] = []
    while len(rows) < cap:
        want = min(SUMMARY_PAGE_SIZE, cap - len(rows))
        batch = store._request(table, params={
            "select": "*", "order": order, "limit": str(want), "offset": str(len(rows)),
        })
        if not isinstance(batch, list) or not batch:
            return rows, False
        rows.extend(batch)
        if len(batch) < want:
            return rows, False
    return rows, True  # cap reached: totals may be incomplete (also when exactly `cap` rows exist)


def _env_decimal(name: str, default: str) -> Decimal:
    try:
        value = Decimal(os.getenv(name, "").strip() or default)
        return value if value >= 0 else Decimal(default)
    except (InvalidOperation, ValueError):
        return Decimal(default)


def fee_assumptions() -> dict:
    """Fee model used for ledger *estimates*; override per account via env (defaults = BMC list prices)."""
    return {
        "platform_fee_rate": _env_decimal("BMC_PLATFORM_FEE_RATE", "0.05"),
        "processing_fee_rate": _env_decimal("BMC_PROCESSING_FEE_RATE", "0.034"),
        "processing_fee_fixed": _env_decimal("BMC_PROCESSING_FEE_FIXED", "0.30"),
        "payout_fee_rate": _env_decimal("BMC_PAYOUT_FEE_RATE", "0.005"),
    }


def estimate_fees(gross: Decimal, platform_fee: Decimal | None = None) -> tuple[Decimal, Decimal, Decimal]:
    """(platform_fee, processing_fee, payout_fee), each rounded to cents. Estimates, not bank facts."""
    model = fee_assumptions()
    cents = Decimal("0.01")
    if platform_fee is None:
        platform_fee = (gross * model["platform_fee_rate"]).quantize(cents)
    processing = (gross * model["processing_fee_rate"] + model["processing_fee_fixed"]).quantize(cents)
    payout = (gross * model["payout_fee_rate"]).quantize(cents)
    return platform_fee, processing, payout


async def _deliver_product_entitlement(entitlement: dict, release: dict) -> str:
    entitlement_id = entitlement["entitlement_id"]
    if release.get("release_status") != "approved_for_sale":
        return "pending"
    recipient = str(entitlement.get("buyer_email") or "").strip()
    if not recipient:
        store.update_product_entitlement_delivery(entitlement_id, "manual_required")
        await asyncio.to_thread(
            notify_owner,
            f"💳 Ürün satın alımı bekliyor; alıcı e-postası yok.\n"
            f"Ürün: {release['name']}\nAbonelik: {entitlement['subscription_id']}"
        )
        return "manual_required"

    existing_token = store.get_product_download_token_for_entitlement(entitlement_id)
    if existing_token:
        return entitlement.get("delivery_status") or "token_exists"

    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    expires_at = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    token_created = store.create_product_download_token(
        entitlement_id, token_hash, expires_at, max_downloads=5
    )
    if not token_created:
        return "token_exists"

    download_url = (
        os.getenv("APP_PUBLIC_URL", "https://ai-company-ferd.onrender.com").rstrip("/")
        + "/download/" + token
    )
    try:
        sent = await asyncio.to_thread(
            send_product_delivery_email, recipient,
            entitlement.get("buyer_name") or "", release["name"], download_url,
        )
    except Exception as exc:
        print(f"product_delivery: email failed; error_type={type(exc).__name__}", flush=True)
        sent = False
    status = "sent" if sent else "manual_required"
    store.update_product_entitlement_delivery(entitlement_id, status)
    if not sent:
        await asyncio.to_thread(
            notify_owner,
            f"💳 Ürün satışı alındı; e-posta gönderilemedi.\n"
            f"Alıcı: {recipient}\nÜrün: {release['name']}\n"
            f"Teslimat bağlantısı (7 gün / 5 indirme):\n{download_url}",
            category="alert",
        )
    return status


@app.post("/api/payments/entitlements/{subscription_id}/deliver",
          dependencies=[Depends(require_api_key)])
async def deliver_pending_product_entitlement(subscription_id: str):
    entitlement = store.get_product_entitlement_by_subscription(subscription_id)
    if not entitlement:
        raise HTTPException(status_code=404, detail="Product entitlement not found.")
    release = store.get_product_release(entitlement["product_id"])
    if not release:
        raise HTTPException(status_code=404, detail="Product release not found.")
    status = await _deliver_product_entitlement(entitlement, release)
    return {"ok": status in {"sent", "pending", "manual_required", "token_exists"},
            "delivery_status": status, "entitlement_id": entitlement["entitlement_id"]}


@app.post("/webhooks/buymeacoffee")
async def buymeacoffee_webhook(request: Request,
                               signature: str | None = Header(default=None, alias="x-signature-sha256")):
    secret = os.getenv("BMC_WEBHOOK_SECRET", "")
    if not secret:
        raise HTTPException(status_code=503, detail="Buy Me a Coffee webhook is not configured.")
    raw_body = await request.body()
    if not _verify_bmc_signature(raw_body, secret, signature or ""):
        raise HTTPException(status_code=401, detail="Invalid webhook signature.")
    try:
        event = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")

    event_id = str(event.get("event_id", "")).strip()
    event_type = str(event.get("type", "")).strip()
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    if not event_id or not event_type:
        raise HTTPException(status_code=400, detail="Missing event_id or type.")
    if event.get("live_mode") is not True:
        return {"ok": True, "ignored": "test_event"}

    identity = data.get("transaction_id") or data.get("psp_id") or data.get("id") or event_id
    cycle = data.get("current_period_start") or data.get("started_at") or data.get("refunded_at") or event.get("created") or ""
    stable_material = "|".join(str(v or "") for v in (
        event_type, identity, cycle, data.get("amount"), data.get("currency"),
        data.get("status"), data.get("membership_level_id"),
        json.dumps(data.get("extras") or [], sort_keys=True, default=str)
    ))
    event_key = "bmc-" + hashlib.sha256(stable_material.encode("utf-8")).hexdigest()
    if store.get_payment_event(event_key):
        return {"ok": True, "duplicate": True}

    if event_type.endswith(".refunded"):
        try:
            refund_amount = Decimal(str(data.get("amount", "0")))
            refund_currency = str(data.get("currency", "")).upper()
            if refund_amount <= 0 or not refund_currency:
                raise ValueError("missing refund amount/currency")
            refund_subscription = str(data.get("subscription_id") or data.get("psp_id") or "").strip() or None
            if hasattr(store, "_request"):
                inserted = store._request("payment_ledger", "POST", {"on_conflict": "event_id"}, {
                    "event_id": event_key, "event_type": event_type,
                    "subscription_id": refund_subscription, "product_code": "bmc_refund",
                    "gross_amount": str(-refund_amount), "currency": refund_currency,
                    "platform_fee_amount": "0", "processing_fee_estimate": "0",
                    "net_estimate": str(-refund_amount), "entry_status": "refund_reported",
                    "provider_created_at": _iso_timestamp(event.get("created")), "raw_event": event,
                }, "resolution=ignore-duplicates,return=representation")
                first_refund_record = bool(inserted)
            else:
                with store._connect() as db:
                    cur = db.execute("""INSERT OR IGNORE INTO payment_ledger
                        (event_id,event_type,subscription_id,product_code,gross_amount,currency,
                         platform_fee_amount,processing_fee_estimate,net_estimate,entry_status,
                         provider_created_at,raw_event) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (event_key,event_type,refund_subscription,"bmc_refund",float(-refund_amount),
                         refund_currency,0,0,float(-refund_amount),"refund_reported",
                         _iso_timestamp(event.get("created")),json.dumps(event)))
                    first_refund_record = cur.rowcount == 1
            store.record_payment_event(event_key, event_type, refund_subscription)
            if refund_subscription:
                store.update_product_entitlement_status(refund_subscription, "refunded")
            if event_type == "extra_purchase.refunded":
                payment_id = data.get("id") or data.get("transaction_id") or data.get("psp_id")
                for index, extra in enumerate(data.get("extras") or []):
                    if isinstance(extra, dict):
                        extra_ref = _bmc_extra_reference(payment_id, extra.get("id"), index)
                        store.update_product_entitlement_status(extra_ref, "refunded")
            if first_refund_record:
                await asyncio.to_thread(notify_unexpected_payment, event_type,
                    "İade olayı kaydedildi; BMC panelindeki gerçek iade tutarı ve bakiyeyle mutabakat yapın", data)
            return {"ok": True, "refund_recorded": first_refund_record}
        except (ValueError, InvalidOperation):
            raise HTTPException(status_code=400, detail="Invalid refund amount or currency.")

    if event_type == "extra_purchase.created":
        return await _handle_bmc_extra_purchase(event, event_key, data)
    if event_type == "extra_purchase.updated":
        store.record_payment_event(event_key, event_type, str(data.get("id") or data.get("transaction_id") or ""))
        return {"ok": True, "order_updated": True}

    supported = {"membership.started", "membership.updated", "membership.cancelled", "membership.paused"}
    if event_type not in supported:
        store.record_payment_event(event_key, event_type, None)
        await asyncio.to_thread(notify_unexpected_payment, event_type, "desteklenmeyen olay türü", data)
        return {"ok": True, "ignored": "unsupported_event"}

    subscription_id = str(data.get("id") or data.get("psp_id") or "").strip()
    if not subscription_id or len(subscription_id) > 120:
        raise HTTPException(status_code=400, detail="Missing or invalid subscription identifier.")
    safe_subscription_id = re.sub(r"[^A-Za-z0-9_-]", "-", subscription_id)[:100]
    task_id = f"bmc-sub-{safe_subscription_id}"
    existing = store.get_membership(subscription_id)

    if event_type in {"membership.cancelled", "membership.paused"}:
        if existing:
            status = "canceled" if event_type.endswith("cancelled") else "paused"
            updated = {**existing, "status": status, "updated_at": datetime.now(timezone.utc).isoformat()}
            store.upsert_membership(updated)
            store.update_product_entitlement_status(
                subscription_id, "cancelled" if status == "canceled" else "paused"
            )
        store.record_payment_event(event_key, event_type, subscription_id)
        if existing:
            await asyncio.to_thread(notify_cancellation, safe_subscription_id, status)
        return {"ok": True, "membership_status": "updated" if existing else "not_found"}

    product_map = _load_bmc_product_level_map()
    expected_level = os.getenv("BMC_PRO_MEMBERSHIP_LEVEL_ID", "").strip()
    if not expected_level and not product_map:
        raise HTTPException(status_code=503, detail="BMC product level mapping is not configured.")
    try:
        level_id = int(data.get("membership_level_id", -1))
        mapping = product_map.get(str(level_id))
        if isinstance(mapping, str):
            mapping = {"product_id": mapping}
        if mapping is None and expected_level and str(level_id) == expected_level:
            mapping = {
                "product_id": os.getenv("BMC_PRO_PRODUCT_ID", "").strip(),
                "product_code": "netcmd_pro",
                "price_usd": os.getenv("BMC_PRO_PRICE_USD", "69"),
                "product_name": "NetCmd PRO",
            }
        if not isinstance(mapping, dict):
            store.record_payment_event(event_key, event_type, subscription_id)
            return {"ok": True, "ignored": "unmapped_product_level"}
        expected_price = Decimal(str(mapping.get("price_usd", os.getenv("BMC_PRO_PRICE_USD", "69"))))
        amount = Decimal(str(data.get("amount", "0")))
    except (ValueError, InvalidOperation):
        raise HTTPException(status_code=400, detail="Invalid membership price or level.")

    currency = str(data.get("currency", "")).upper()
    if currency != "USD" or amount != expected_price:
        store.record_payment_event(event_key, event_type, subscription_id)
        await asyncio.to_thread(
            notify_unexpected_payment, event_type,
            "plan/fiyat/para birimi BMC_PRODUCT_LEVEL_MAP ile eşleşmiyor", data,
        )
        return {"ok": True, "ignored": "product_or_price_mismatch"}
    if str(data.get("status", "active")).lower() not in {"active", "succeeded"}:
        store.record_payment_event(event_key, event_type, subscription_id)
        await asyncio.to_thread(notify_unexpected_payment, event_type, "üyelik durumu aktif değil", data)
        return {"ok": True, "ignored": "membership_not_active"}

    product_id = str(mapping.get("product_id") or "").strip()
    product_code = str(mapping.get("product_code") or product_id or "netcmd_pro")[:80]
    product_name = str(mapping.get("product_name") or "NetCmd PRO")[:120]
    period_start = _iso_timestamp(data.get("current_period_start") or data.get("started_at"))
    period_end = _iso_timestamp(data.get("current_period_end"))
    is_new_payment = (
        event_type == "membership.started" or existing is None
        or bool(period_start and period_start != existing.get("current_period_start"))
    )

    if existing is None:
        store.create_task(
            f"Paid customer onboarding for {product_name}: prepare a safe, evidence-led product onboarding workflow. "
            "No customer credentials, direct device access, configuration changes, or external actions are permitted.",
            task_id=task_id,
        )
        store.assign_agents(task_id, ["ceo", "product_business", "network_infrastructure", "qa_testing"])

    membership = {
        "subscription_id": subscription_id,
        "supporter_email": data.get("supporter_email"),
        "supporter_name": data.get("supporter_name"),
        "membership_level_id": level_id,
        "membership_level_name": data.get("membership_level_name"),
        "amount": float(amount), "currency": currency, "status": "active",
        "current_period_start": period_start, "current_period_end": period_end,
        "task_id": task_id, "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    store.upsert_membership(membership)

    if not is_new_payment:
        store.record_payment_event(event_key, event_type, subscription_id)
        return {"ok": True, "membership_status": "updated", "payment_recorded": False}

    gross = amount
    platform_fee, processing_fee, payout_fee_estimate = estimate_fees(gross)
    ledger_row = {
        "event_id": event_key, "event_type": event_type,
        "subscription_id": subscription_id, "product_code": product_code,
        "gross_amount": str(gross), "currency": currency,
        "platform_fee_amount": str(platform_fee),
        "processing_fee_estimate": str(processing_fee),
        "net_estimate": str(gross - platform_fee - processing_fee - payout_fee_estimate),
        "entry_status": "recognized_estimate",
        "provider_created_at": _iso_timestamp(event.get("created")), "raw_event": event,
    }
    try:
        if hasattr(store, "_request"):
            inserted = store._request(
                "payment_ledger", "POST", {"on_conflict": "event_id"}, ledger_row,
                "resolution=ignore-duplicates,return=representation"
            )
            first_financial_record = bool(inserted)
        else:
            with store._connect() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS payment_ledger (
                    event_id TEXT PRIMARY KEY,event_type TEXT NOT NULL,subscription_id TEXT,
                    product_code TEXT NOT NULL,gross_amount REAL NOT NULL,currency TEXT NOT NULL,
                    platform_fee_amount REAL NOT NULL,processing_fee_estimate REAL NOT NULL,
                    net_estimate REAL NOT NULL,entry_status TEXT NOT NULL,provider_created_at TEXT,
                    received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,raw_event TEXT NOT NULL)""")
                cur = db.execute("""INSERT OR IGNORE INTO payment_ledger
                    (event_id,event_type,subscription_id,product_code,gross_amount,currency,
                     platform_fee_amount,processing_fee_estimate,net_estimate,entry_status,
                     provider_created_at,raw_event) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (event_key,event_type,subscription_id,product_code,float(gross),currency,
                     float(platform_fee),float(processing_fee),
                     float(gross-platform_fee-processing_fee-payout_fee_estimate),
                     "recognized_estimate",_iso_timestamp(event.get("created")),json.dumps(event)))
                first_financial_record = cur.rowcount == 1
    except Exception as exc:
        print(f"payment_ledger: write failed; error_type={type(exc).__name__}", flush=True)
        raise HTTPException(status_code=503, detail="Payment ledger temporarily unavailable.")

    # Record the event only after the ledger write succeeds, so a transient ledger
    # failure can be retried by the provider without losing the financial event.
    store.record_payment_event(event_key, event_type, subscription_id)

    delivery_status = "no_product_mapping"
    if product_id:
        release = store.get_product_release(product_id)
        if not release:
            delivery_status = "blocked_missing_release"
            await asyncio.to_thread(
                notify_owner,
                f"💳 Ödeme alındı ancak BMC eşlemesindeki ürün bulunamadı.\nÜrün ID: {product_id}"
            )
        else:
            entitlement_result = store.create_product_entitlement(
                event_key, subscription_id, product_id,
                membership.get("supporter_email"), membership.get("supporter_name"),
            )
            entitlement = entitlement_result.get("entitlement") if entitlement_result else None
            if entitlement:
                delivery_status = await _deliver_product_entitlement(entitlement, release)
                if delivery_status == "pending":
                    await asyncio.to_thread(
                        notify_owner,
                        f"💳 Ödeme alındı; ürün teslimatı yayın onayını bekliyor.\n"
                        f"Ürün: {release['name']}\nAbonelik: {subscription_id}\n"
                        f"Ürünü yayınladıktan sonra /api/payments/entitlements/{subscription_id}/deliver çağrısını yapın."
                    )
    else:
        await asyncio.to_thread(
            notify_owner,
            f"💳 BMC ödemesi alındı ancak BMC_PRODUCT_LEVEL_MAP içinde ürün ID eşlemesi yok.\n"
            f"Level ID: {level_id}\nAlıcı: {membership.get('supporter_email') or 'e-posta yok'}"
        )

    if first_financial_record:
        membership["delivery_status"] = delivery_status
        await asyncio.to_thread(notify_sale, event_type, membership)

    return {"ok": True, "membership_status": "active", "task_id": task_id,
            "assigned_agents": 4, "delivery_status": delivery_status}


class ProviderPayoutInput(BaseModel):
    provider_payout_id: str = Field(min_length=2, max_length=180)
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    status: str = Field(default="paid", pattern="^(pending|paid|failed|reversed)$")
    paid_at: datetime | None = None
    note: str = Field(default="", max_length=500)


class BankSettlementInput(BaseModel):
    provider_payout_id: str = Field(min_length=2, max_length=180)
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    bank_reference: str = Field(default="", max_length=180)
    received_at: datetime
    note: str = Field(default="", max_length=500)


@app.get("/api/payments/status", dependencies=[Depends(require_api_key)])
def payments_status():
    webhook_secret = bool(os.getenv("BMC_WEBHOOK_SECRET", "").strip())
    membership_level = bool(os.getenv("BMC_PRO_MEMBERSHIP_LEVEL_ID", "").strip())
    checkout = os.getenv("BMC_PRO_CHECKOUT_URL", "https://buymeacoffee.com/sevketkaynar").strip()
    return {
        "provider":"Buy Me a Coffee",
        "price_usd":os.getenv("BMC_PRO_PRICE_USD","69"),
        "checkout_configured":checkout.startswith("https://buymeacoffee.com/"),
        "webhook_secret_configured":webhook_secret,
        "membership_level_configured":membership_level,
        "ready_for_live_membership":bool(webhook_secret and membership_level and checkout.startswith("https://buymeacoffee.com/")),
        "webhook_endpoint":"https://ai-company-ferd.onrender.com/webhooks/buymeacoffee",
        "mode":"live_events_only; test events ignored"
    }


@app.get("/api/payments/summary", dependencies=[Depends(require_api_key)])
def payments_summary(months: int = 12):
    months = max(1, min(months, 24))
    try:
        ledger, ledger_truncated = _fetch_all_rows("payment_ledger", "received_at.desc")
        payouts, payouts_truncated = _fetch_all_rows("provider_payouts", "created_at.desc")
        settlements, settlements_truncated = _fetch_all_rows("bank_settlements", "received_at.desc")
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Payment report unavailable: {type(exc).__name__}")
    from collections import defaultdict
    monthly = defaultdict(lambda: {"gross": Decimal("0"), "platform_fees": Decimal("0"),
                                   "processing_fee_estimate": Decimal("0"), "net_estimate": Decimal("0"),
                                   "events": 0})
    currency_totals = defaultdict(lambda: {"gross": Decimal("0"), "platform_fees": Decimal("0"),
                                           "processing_fee_estimate": Decimal("0"), "net_estimate": Decimal("0")})
    for row in ledger:
        month = str(row.get("received_at",""))[:7]
        currency = str(row.get("currency","USD")).upper()
        if not month: continue
        key = f"{month}|{currency}"
        bucket = monthly[key]
        totals = currency_totals[currency]
        bucket["gross"] += Decimal(str(row.get("gross_amount",0)))
        bucket["platform_fees"] += Decimal(str(row.get("platform_fee_amount",0)))
        bucket["processing_fee_estimate"] += Decimal(str(row.get("processing_fee_estimate",0)))
        bucket["net_estimate"] += Decimal(str(row.get("net_estimate",0)))
        bucket["events"] += 1
        totals["gross"] += Decimal(str(row.get("gross_amount",0)))
        totals["platform_fees"] += Decimal(str(row.get("platform_fee_amount",0)))
        totals["processing_fee_estimate"] += Decimal(str(row.get("processing_fee_estimate",0)))
        totals["net_estimate"] += Decimal(str(row.get("net_estimate",0)))
    def by_currency(rows, key):
        totals = defaultdict(lambda: Decimal("0.00"))
        for row in rows:
            totals[str(row.get("currency","USD")).upper()] += Decimal(str(row.get(key,0)))
        return {cur:str(val.quantize(Decimal("0.01"))) for cur,val in totals.items()}
    paid_payouts = [p for p in payouts if str(p.get("status","")).lower() == "paid"]
    recent_months = set(sorted({k.split("|",1)[0] for k in monthly})[-months:])
    return {
        "currency_note":"All totals are separated by currency; currencies are never added together.",
        "ledger_entries":len(ledger),
        "truncated":{"ledger":ledger_truncated,"provider_payouts":payouts_truncated,
                     "bank_settlements":settlements_truncated},
        "fee_assumptions":{k:str(v) for k,v in fee_assumptions().items()},
        "totals_by_currency":{cur:{k:str(v.quantize(Decimal("0.01"))) for k,v in vals.items()}
                              for cur,vals in currency_totals.items()},
        "gross_recorded":by_currency(ledger,"gross_amount"),
        "platform_fees_recorded_or_estimated":by_currency(ledger,"platform_fee_amount"),
        "processing_fees_estimated":by_currency(ledger,"processing_fee_estimate"),
        "provider_payouts":payouts,
        "provider_payout_total_paid":by_currency(paid_payouts,"amount"),
        "bank_settlements":settlements,
        "bank_received_total":by_currency(settlements,"amount"),
        "monthly":[{"month":k.split("|",1)[0],"currency":k.split("|",1)[1],
                    **{n:(str(v) if isinstance(v,Decimal) else v) for n,v in val.items()}}
                   for k,val in sorted(monthly.items()) if k.split("|",1)[0] in recent_months],
        "reconciliation":"Provider payouts and bank settlements are separate manual/provider records; bank receipt is never inferred from a sale webhook."
    }


@app.post("/api/payments/payouts", dependencies=[Depends(require_api_key)])
def record_provider_payout(payload: ProviderPayoutInput):
    try:
        rows=store._request("provider_payouts","POST",{"on_conflict":"provider_payout_id"},{
            "provider":"buymeacoffee","provider_payout_id":payload.provider_payout_id,
            "amount":str(payload.amount),"currency":payload.currency.upper(),
            "status":payload.status,"paid_at":payload.paid_at.isoformat() if payload.paid_at else None,
            "note":payload.note
        },"resolution=merge-duplicates,return=representation")
        return {"ok":True,"payout":rows[0] if rows else None}
    except Exception as exc:
        raise HTTPException(status_code=503,detail=f"Payout record failed: {type(exc).__name__}")


@app.post("/api/payments/bank-settlements", dependencies=[Depends(require_api_key)])
def record_bank_settlement(payload: BankSettlementInput):
    try:
        rows=store._request("bank_settlements","POST",
            {"on_conflict":"provider_payout_id,bank_reference"},
            {"provider_payout_id":payload.provider_payout_id,
             "amount":str(payload.amount),"currency":payload.currency.upper(),
             "bank_reference":payload.bank_reference or None,
             "received_at":payload.received_at.isoformat(),"note":payload.note},
            "resolution=ignore-duplicates,return=representation")
        return {"ok":True,"duplicate":not bool(rows),"bank_settlement":rows[0] if rows else None}
    except Exception as exc:
        raise HTTPException(status_code=503,detail=f"Bank settlement record failed: {type(exc).__name__}")


@app.get("/api/health", dependencies=[Depends(require_api_key)])
def private_health():
    return {"ok": True, "provider": provider_status(), "agent_count": len(load_agents()), "worker": worker_status()}

# --- Digital product factory ---------------------------------------------------------
from fastapi.responses import FileResponse as DownloadFileResponse
from company.product_factory import (
    build_product, create_research_task, product_metadata, product_zip_path, score_idea,
)


class ProductResearchInput(BaseModel):
    description: str = Field(min_length=20, max_length=4000)


class ProductScoreInput(BaseModel):
    problem_urgency: int = Field(default=3, ge=1, le=5)
    willingness_to_pay: int = Field(default=3, ge=1, le=5)
    market_access: int = Field(default=3, ge=1, le=5)
    feasibility: int = Field(default=3, ge=1, le=5)
    differentiation: int = Field(default=3, ge=1, le=5)
    time_to_revenue: int = Field(default=3, ge=1, le=5)
    supportability: int = Field(default=3, ge=1, le=5)
    security_risk: int = Field(default=1, ge=1, le=5)


class ProductBuildInput(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    description: str = Field(min_length=20, max_length=4000)
    product_type: str = Field(default="python_api", pattern="^(python_api|web_app|python_cli)$")
    version: str = Field(default="0.1.0", pattern="^\\d+\\.\\d+\\.\\d+$")


@app.get("/api/factory/status", dependencies=[Depends(require_api_key)])
def product_factory_status():
    return {
        "enabled": True,
        "pipeline": ["market_research", "problem_discovery", "weighted_scoring",
                     "product_generation", "documentation", "sample_data", "static_qa",
                     "security_scan", "versioned_zip", "checksum", "backup_copy"],
        "generation_requires_provider": provider_status()["ready"],
        "source_execution": False,
        "release_status": "review_required",
        "artifact_storage": "Supabase/SQLite database with a 1.5 MB per-release cap",
    }


@app.post("/api/factory/research", dependencies=[Depends(require_api_key)])
def product_factory_research(payload: ProductResearchInput):
    return create_research_task(payload.description, store=store)


@app.post("/api/factory/score", dependencies=[Depends(require_api_key)])
def product_factory_score(payload: ProductScoreInput):
    return score_idea(payload.model_dump())


@app.post("/api/factory/build", dependencies=[Depends(require_api_key)])
def product_factory_build(payload: ProductBuildInput):
    if not provider_status()["ready"]:
        raise HTTPException(status_code=503, detail="No AI provider is configured.")
    try:
        release = build_product(payload.name, payload.description,
                                payload.product_type, payload.version)
        with open(release["download_path"], "rb") as artifact_file:
            store.save_product_release(release, artifact_file.read())
        return {k: v for k, v in release.items()
                if k not in {"download_path", "checksum_path", "backup_path"}}
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/factory/products/{product_id}/publish", dependencies=[Depends(require_api_key)])
def product_factory_publish(product_id: str, payload: ProductPublishInput):
    release = store.get_product_release(product_id)
    if not release:
        raise HTTPException(status_code=404, detail="Product release not found.")
    scope = {"product_id": product_id, "sha256": release["sha256"]}
    require_action_approval("publish_product", payload.approval_id, scope)
    updated = store.update_product_release_status(product_id, "approved_for_sale")
    if not updated:
        raise HTTPException(status_code=503, detail="Could not update product release status.")
    return {"ok": True, "product_id": product_id, "release_status": "approved_for_sale"}


@app.get("/download/{token}")
def download_product(token: str):
    if not token or len(token) > 160:
        raise HTTPException(status_code=404, detail="Download not found or expired.")
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    item = store.consume_product_download(token_hash)
    if not item:
        raise HTTPException(status_code=404, detail="Download not found, expired, or exhausted.")
    try:
        artifact = base64.b64decode(item["artifact_base64"], validate=True)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=503, detail="Stored product artifact is corrupt.") from exc
    if hashlib.sha256(artifact).hexdigest() != item["sha256"] or len(artifact) != item["artifact_bytes"]:
        raise HTTPException(status_code=503, detail="Stored product artifact failed integrity verification.")
    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "-", str(item["name"]))[:60] or "product"
    filename = f"{safe_name}-v{item['version']}.zip"
    return Response(
        content=artifact,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/factory/products", dependencies=[Depends(require_api_key)])
def product_factory_list():
    return {"products": store.list_product_releases(limit=50)}


class ProductInventoryUpdate(BaseModel):
    category: str | None = Field(default=None, min_length=2, max_length=40)
    catalog_status: Literal["draft", "review", "ready", "listed", "archived"] | None = None
    price_minor: int | None = Field(default=None, ge=0, le=100000000)
    currency: str | None = Field(default=None, pattern="^[A-Z]{3}$")
    stock_policy: Literal["unlimited_digital", "limited"] | None = None
    quantity: int | None = Field(default=None, ge=0, le=1000000)
    internal_notes: str | None = Field(default=None, max_length=2000)


@app.get("/api/inventory", dependencies=[Depends(require_api_key)])
def product_inventory_list():
    try:
        return {"products": store.list_product_inventory(limit=200)}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Inventory unavailable: {type(exc).__name__}") from exc


@app.patch("/api/inventory/{product_id}", dependencies=[Depends(require_api_key)])
def product_inventory_update(product_id: str, payload: ProductInventoryUpdate):
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=400, detail="No inventory fields supplied.")
    try:
        updated = store.update_product_inventory(product_id, changes)
        if not updated:
            raise HTTPException(status_code=404, detail="Inventory product not found.")
        return {"ok": True, "product": updated}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Inventory update failed: {type(exc).__name__}") from exc


@app.get("/api/factory/products/{product_id}", dependencies=[Depends(require_api_key)])
def product_factory_detail(product_id: str):
    item = store.get_product_release(product_id)
    if item:
        manifest = item.get("manifest_json") or {}
        return {**manifest, "release_status": item["release_status"],
                "checksum": item["sha256"], "artifact_bytes": item["artifact_bytes"]}
    try:
        return product_metadata(product_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Product release not found.")


@app.get("/api/factory/products/{product_id}/download", dependencies=[Depends(require_api_key)])
def product_factory_download(product_id: str):
    item = store.get_product_release(product_id)
    if item:
        try:
            artifact = base64.b64decode(item["artifact_base64"], validate=True)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=503, detail="Stored product artifact is corrupt.") from exc
        digest = hashlib.sha256(artifact).hexdigest()
        if digest != item["sha256"] or len(artifact) != item["artifact_bytes"]:
            raise HTTPException(status_code=503, detail="Stored product artifact failed integrity verification.")
        filename = f"{item['product_id']}-v{item['version']}.zip"
        return Response(
            content=artifact,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    try:
        path = product_zip_path(product_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Product ZIP not found.")
    return DownloadFileResponse(path, media_type="application/zip", filename=path.name)


# --- CRM: research-backed customer pipeline -----------------------------------------
from company.crm import (
    upsert_company as crm_upsert_company, list_companies as crm_list_companies,
    upsert_contact as crm_upsert_contact, create_offer as crm_create_offer,
    suppress_contact as crm_suppress_contact, list_followups as crm_list_followups,
    record_mail as crm_record_mail, list_contacts as crm_list_contacts,
    update_company_stage as crm_update_company_stage, verify_company as crm_verify_company,
)

class CRMCompanyInput(BaseModel):
    company_name: str = Field(min_length=2, max_length=180)
    country: str = Field(default="Unknown", max_length=80)
    website: str | None = Field(default=None, max_length=500)
    industry: str | None = Field(default=None, max_length=120)
    company_size: str | None = Field(default=None, max_length=80)
    source_name: str = Field(min_length=2, max_length=120)
    source_url: str = Field(min_length=8, max_length=1000)
    source_type: str = Field(default="public_web", max_length=60)
    public_contact_channel: str | None = Field(default=None, max_length=300)
    business_email: str | None = Field(default=None, max_length=254)
    need_summary: str | None = Field(default=None, max_length=1500)
    fit_reason: str | None = Field(default=None, max_length=1500)

class CRMContactInput(BaseModel):
    full_name: str | None = Field(default=None, max_length=160)
    role: str | None = Field(default=None, max_length=120)
    email: str = Field(min_length=5, max_length=254)
    source_name: str = Field(min_length=2, max_length=120)
    source_url: str = Field(min_length=8, max_length=1000)
    legal_basis: str = Field(default="unverified", max_length=80)
    consent_status: str = Field(default="unknown", pattern="^(unknown|consented|withdrawn|not_required_verified)$")

class CRMStageInput(BaseModel):
    stage: str = Field(pattern="^(new|qualified|proposal|negotiation|won|lost|nurture|suppressed)$")

class CRMSuppressInput(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    reason: str = Field(min_length=3, max_length=300)

class CRMFollowupInput(BaseModel):
    company_id: str
    contact_id: str | None = None
    offer_id: str | None = None
    due_at: datetime
    note: str = Field(default="", max_length=500)

class CRMEmailInput(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    subject: str = Field(default="", max_length=200)
    body: str = Field(min_length=1, max_length=10000)
    external_message_id: str = ""
    thread_id: str = ""

@app.get("/crm")
def crm_dashboard():
    return FileResponse(WEB_DIR / "crm.html")

@app.get("/api/crm/status", dependencies=[Depends(require_api_key)])
def crm_status():
    return {
        "enabled": True,
        "database": "supabase" if database_status()["backend"] == "supabase" else "sqlite",
        "pipeline": ["TR+global research", "SSRF-safe public source check", "lead dedupe",
                     "human source verification", "fit scoring", "needs analysis",
                     "qualified proposal draft+followup",
                     "inbound classification", "approved-facts replies", "suppression list"],
        "outbound_sending": __import__("company.outreach", fromlist=["x"]).outreach_enabled(),
        "human_approval_required": True,
        "privacy": "public business sources only; no private personal-data scraping",
        "mailbox": services_status()["mail"],
    }

@app.get("/api/sales/funnel", dependencies=[Depends(require_api_key)])
def sales_funnel():
    """Read-only funnel with each stage counted separately (missing data is not shown as zero)."""
    from company.funnel import build_funnel
    return build_funnel(store)

@app.get("/api/crm/companies", dependencies=[Depends(require_api_key)])
def crm_companies(q: str = "", stage: str | None = None, limit: int = 100):
    try:
        return {"companies": crm_list_companies(store, limit, q, stage)}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"CRM database unavailable: {type(exc).__name__}")

@app.post("/api/crm/companies", dependencies=[Depends(require_api_key)])
def crm_add_company(payload: CRMCompanyInput):
    try:
        return crm_upsert_company(payload.model_dump(), store)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)[:240])

@app.get("/api/crm/contacts", dependencies=[Depends(require_api_key)])
def crm_contacts(company_id: str | None = None):
    return {"contacts": crm_list_contacts(company_id, store)}

@app.post("/api/crm/companies/{company_id}/contacts", dependencies=[Depends(require_api_key)])
def crm_add_contact(company_id: str, payload: CRMContactInput):
    try:
        return crm_upsert_contact(company_id, payload.model_dump(), store)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

@app.post("/api/crm/companies/{company_id}/verify", dependencies=[Depends(require_api_key)])
def crm_verify(company_id: str):
    try:
        return crm_verify_company(company_id, store)
    except KeyError:
        raise HTTPException(status_code=404, detail="Company not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.patch("/api/crm/companies/{company_id}/stage", dependencies=[Depends(require_api_key)])
def crm_set_stage(company_id: str, payload: CRMStageInput):
    try:
        return crm_update_company_stage(company_id, payload.stage, store)
    except KeyError:
        raise HTTPException(status_code=404, detail="Company not found")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

@app.post("/api/crm/companies/{company_id}/offer", dependencies=[Depends(require_api_key)])
def crm_offer(company_id: str, product_name: str = "NetCmd PRO"):
    try:
        return crm_create_offer(company_id, product_name, store)
    except KeyError:
        raise HTTPException(status_code=404, detail="Company not found")
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

class OutreachSendInput(BaseModel):
    approval_id: str


@app.post("/api/crm/offers/{offer_id}/request-send", dependencies=[Depends(require_api_key)])
def crm_offer_request_send(offer_id: str):
    """Create the one-time approval request (bound to recipient + exact content) and notify the owner."""
    from company import outreach
    try:
        return outreach.request_send_approval(offer_id, store)
    except outreach.OutreachBlocked as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/crm/offers/{offer_id}/send", dependencies=[Depends(require_api_key)])
def crm_offer_send(offer_id: str, payload: OutreachSendInput):
    """Send ONE approved offer to ONE contact. Disabled unless AI_COMPANY_OUTREACH_SEND=true."""
    from company import outreach
    try:
        return outreach.send_offer(offer_id, payload.approval_id, store)
    except outreach.OutreachDisabled as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except outreach.OutreachBlocked as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ApprovalError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except outreach.OutreachError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/crm/offers", dependencies=[Depends(require_api_key)])
def crm_offers(limit: int = 100):
    return {"offers": store._request("crm_offers", params={
        "select":"*", "order":"created_at.desc", "limit":str(max(1,min(limit,250)))
    })}

@app.post("/api/crm/suppress", dependencies=[Depends(require_api_key)])
def crm_suppress(payload: CRMSuppressInput):
    try:
        return crm_suppress_contact(payload.email, payload.reason, "owner_manual", store)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

@app.get("/api/crm/followups", dependencies=[Depends(require_api_key)])
def crm_followups():
    return {"followups": crm_list_followups(store)}

@app.post("/api/crm/followups", dependencies=[Depends(require_api_key)])
def crm_add_followup(payload: CRMFollowupInput):
    row = {"followup_id":"fu-"+uuid.uuid4().hex[:12], **payload.model_dump(),
           "due_at":payload.due_at.astimezone(timezone.utc).isoformat(),
           "status":"pending", "created_at":datetime.now(timezone.utc).isoformat()}
    store._request("crm_followups","POST",body=row,prefer="return=minimal")
    return row

@app.get("/api/crm/mail", dependencies=[Depends(require_api_key)])
def crm_mail(limit: int = 100):
    return {"messages":store._request("crm_mail_log",params={
        "select":"*", "order":"created_at.desc", "limit":str(max(1,min(limit,250)))
    })}

@app.post("/api/crm/mail/classify", dependencies=[Depends(require_api_key)])
def crm_classify_mail(payload: CRMEmailInput):
    return crm_record_mail(payload.email, "inbound", payload.subject, payload.body,
                           payload.external_message_id, payload.thread_id, store)

@app.post("/api/crm/research", dependencies=[Depends(require_api_key)])
def crm_research(country: str = "both"):
    if country not in {"both","TR","global"}:
        raise HTTPException(status_code=422, detail="country must be both, TR or global")
    description = (
        "Research qualified B2B companies for NetCmd PRO. Target region: "
        + ("Turkey and global" if country == "both" else "Turkey" if country == "TR" else "outside Turkey")
        + ". Use public company sources only. Return up to 10 companies in a clearly delimited "
        "CRM_LEADS_JSON: [ ... ] block. Each item: company_name,country,website,industry,"
        "source_name,source_url,public_contact_channel,need_summary,fit_reason. "
        "No personal emails, no private individuals, no invented facts, no outreach. "
        "Only cite URLs actually used; if evidence is insufficient, return an empty array."
    )
    task = store.create_task(description, task_id="crm-research-" + uuid.uuid4().hex[:10])
    agents = [a.id for a in load_agents() if a.id in {
        "ceo","research_intelligence","marketing_growth","product_business","network_infrastructure"
    }]
    store.assign_agents(task["task_id"], agents)
    return {"task_id":task["task_id"],"status":"queued","assigned_agents":agents}


# --- Marketing workspace -------------------------------------------------------------
class MarketingTaskInput(BaseModel):
    channel: str = Field(pattern="^(seo|linkedin|youtube|instagram|telegram|visual|email|conversion|opportunity)$")
    objective: str = Field(min_length=8, max_length=600)
    audience: str = Field(default="Network engineers, IT managers, MSPs and system integrators", max_length=300)
    language: str = Field(default="tr+en", pattern="^(tr|en|tr\\+en)$")


_MARKETING_CHANNELS = {
    "seo": ("SEO article", ["marketing_growth", "content_communications", "research_intelligence", "network_infrastructure", "qa_testing"]),
    "linkedin": ("LinkedIn post", ["marketing_growth", "content_communications", "network_infrastructure", "qa_testing"]),
    "youtube": ("YouTube video package", ["marketing_growth", "content_communications", "network_infrastructure", "qa_testing"]),
    "instagram": ("Instagram carousel/Reel", ["marketing_growth", "content_communications", "network_infrastructure"]),
    "telegram": ("Telegram announcement", ["marketing_growth", "content_communications", "product_business"]),
    "visual": ("Product promotional visual brief", ["marketing_growth", "content_communications", "technology_architect", "qa_testing"]),
    "email": ("Permission-based email campaign", ["marketing_growth", "content_communications", "product_business", "security_compliance"]),
    "conversion": ("Marketing conversion analysis", ["data_analytics", "marketing_growth", "product_business", "finance_revenue_ops"]),
    "opportunity": ("Market opportunity research", ["research_intelligence", "marketing_growth", "product_business", "data_analytics"]),
}


@app.get("/marketing")
def marketing_dashboard():
    return FileResponse(WEB_DIR / "marketing.html")


@app.get("/api/marketing/status", dependencies=[Depends(require_api_key)])
def marketing_status():
    tasks = [t for t in store.list_tasks(100) if str(t.get("task_id", "")).startswith(("auto-marketing-", "marketing-"))]
    counts = {"planned": 0, "running": 0, "completed": 0, "failed": 0}
    for task in tasks:
        status = task.get("status")
        if status in counts:
            counts[status] += 1
    return {
        "enabled": auto_tasks_enabled(),
        "worker": worker_status(),
        "provider": provider_status(),
        "scheduled_playbooks": ["SEO", "LinkedIn", "YouTube", "Instagram", "Telegram", "visual briefs", "email", "conversion analysis", "weekly growth opportunities"],
        "publishing_integrations": {"linkedin": False, "youtube": False, "instagram": False, "telegram": services_status()["telegram"]["running"], "email": services_status()["mail"]["running"]},
        "publishing_mode": "draft_only_requires_owner_approval",
        "counts": counts,
        "recent_tasks": tasks[:30],
    }


@app.get("/api/marketing/tasks/{task_id}", dependencies=[Depends(require_api_key)])
def marketing_task_detail(task_id: str):
    if not task_id.startswith(("auto-marketing-", "marketing-")):
        raise HTTPException(status_code=404, detail="Marketing task not found")
    task = store.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Marketing task not found")
    return task


@app.post("/api/marketing/campaign", dependencies=[Depends(require_api_key)])
def create_marketing_campaign(payload: MarketingTaskInput):
    title, agents = _MARKETING_CHANNELS[payload.channel]
    task_id = "marketing-" + uuid.uuid4().hex[:12]
    description = (
        f"MARKETING CAMPAIGN: {title}\\nProduct: NetCmd PRO ($69/month target price; treat as a hypothesis, not validated willingness to pay).\\n"
        f"Objective: {payload.objective}\\nAudience: {payload.audience}\\nLanguages: {payload.language}.\\n"
        "Create a complete, publish-ready draft with headline/hook, body/script, CTA to https://netcmd-site.onrender.com/en/, "
        "source URLs for factual claims, accessibility notes and measurable success KPI. "
        "Use only verified product capabilities. No fabricated customer proof, metrics, endorsements or guarantees. "
        "For email, require a documented lawful basis/consent and unsubscribe. Draft only: do not publish, send, spend or contact anyone."
    )
    store.create_task(description, task_id=task_id)
    store.assign_agents(task_id, ["ceo", *agents])
    return {"ok": True, "task_id": task_id, "status": "planned", "execution": "draft_only", "assigned_agents": agents}


@app.get("/api/marketing/tasks", dependencies=[Depends(require_api_key)])
def list_marketing_tasks(limit: int = 50):
    tasks = [t for t in store.list_tasks(max(1, min(limit, 100))) if str(t.get("task_id", "")).startswith(("auto-marketing-", "marketing-"))]
    return {"tasks": tasks}
