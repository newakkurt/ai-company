"""LLM token telemetry (counts only, never prompt or response text) and a monthly token budget.

Providers report token counts into a per-call collector (context-local, thread-safe). The task runner
persists one ``llm_usage`` event per agent call and, when ``AI_COMPANY_MONTHLY_TOKEN_BUDGET`` is a
positive number, refuses to start a new agent call once the month's recorded tokens reach it.
Scope: the task runner (scheduled/manual tasks). Mail replies and the product factory call providers
directly and are not metered or capped yet. Calls whose provider returned no usage data are counted as
``unknown_calls``; tokens are never estimated.
"""
from __future__ import annotations

import contextvars
import json
import os
import time
from datetime import datetime, timezone

EVENT_TYPE = "llm_usage"
CACHE_SECONDS = 60

_collector: contextvars.ContextVar[list | None] = contextvars.ContextVar("llm_usage_collector", default=None)
_cache: dict = {}


class BudgetExceeded(RuntimeError):
    """Monthly token budget reached; the task fails without automatic retry."""


def _int(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def begin() -> None:
    _collector.set([])


def add(provider: str, model: str | None, prompt_tokens=None, completion_tokens=None, total_tokens=None) -> None:
    records = _collector.get()
    if records is None:
        return
    prompt, completion, total = _int(prompt_tokens), _int(completion_tokens), _int(total_tokens)
    if total is None and prompt is not None and completion is not None:
        total = prompt + completion
    records.append({"provider": provider, "model": str(model or "")[:60],
                    "prompt": prompt, "completion": completion, "total": total})


def add_from_gemini(model, data: dict) -> None:
    meta = (data or {}).get("usageMetadata") or {}
    add("gemini", model, meta.get("promptTokenCount"), meta.get("candidatesTokenCount"), meta.get("totalTokenCount"))


def add_from_groq(model, data: dict) -> None:
    meta = (data or {}).get("usage") or {}
    add("groq", model, meta.get("prompt_tokens"), meta.get("completion_tokens"), meta.get("total_tokens"))


def collect() -> dict | None:
    """Aggregate and clear the collector; None when nothing was reported."""
    records = _collector.get()
    _collector.set(None)
    if not records:
        return None
    return {
        "calls": len(records),
        "unknown_calls": sum(1 for r in records if r["total"] is None),
        "prompt_tokens": sum(r["prompt"] or 0 for r in records),
        "completion_tokens": sum(r["completion"] or 0 for r in records),
        "total_tokens": sum(r["total"] or 0 for r in records),
        "providers": sorted({r["provider"] for r in records}),
        "models": sorted({r["model"] for r in records if r["model"]}),
    }


def monthly_budget() -> int:
    return _int(os.getenv("AI_COMPANY_MONTHLY_TOKEN_BUDGET", "0")) or 0


def month_start(now: datetime | None = None) -> str:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def _load_events(store, start: str) -> list:
    if hasattr(store, "_request"):
        rows = store._request("events", params={
            "select": "details_json", "event_type": f"eq.{EVENT_TYPE}",
            "created_at": f"gte.{start}", "limit": "5000"})
        return [r.get("details_json") or {} for r in rows]
    with store._connect() as db:
        rows = db.execute("SELECT details_json FROM events WHERE event_type=? AND created_at>=?",
                          (EVENT_TYPE, start)).fetchall()
    out = []
    for row in rows:
        try:
            out.append(json.loads(row["details_json"]))
        except (TypeError, ValueError):
            continue
    return out


def month_totals(store, now: datetime | None = None, use_cache: bool = True) -> dict:
    start = month_start(now)
    key = (id(store), start)
    cached = _cache.get(key)
    if use_cache and cached and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]
    try:
        events = _load_events(store, start)
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "error": type(exc).__name__}
    by_provider: dict[str, int] = {}
    for details in events:
        for provider in details.get("providers") or []:
            by_provider[provider] = by_provider.get(provider, 0) + int(details.get("total_tokens") or 0)
    result = {
        "available": True, "since": start, "agent_calls": len(events),
        "calls": sum(int(d.get("calls") or 0) for d in events),
        "unknown_calls": sum(int(d.get("unknown_calls") or 0) for d in events),
        "total_tokens": sum(int(d.get("total_tokens") or 0) for d in events),
        "by_provider": by_provider, "budget": monthly_budget(),
    }
    _cache[key] = (time.monotonic(), result)
    return result


def reset_cache() -> None:
    _cache.clear()


def check_budget(store, now: datetime | None = None) -> None:
    """Raise BudgetExceeded when the monthly cap is set and reached. Fails open if usage is unreadable."""
    budget = monthly_budget()
    if budget <= 0:
        return
    totals = month_totals(store, now)
    if not totals.get("available"):
        print("usage: budget check skipped; usage data unavailable", flush=True)
        return
    if totals["total_tokens"] >= budget:
        raise BudgetExceeded(
            f"monthly token budget reached: {totals['total_tokens']} of {budget} tokens used")


def log_usage(store, task_id: str, agent_id: str, summary: dict) -> None:
    details = {"agent_id": agent_id, **summary}
    if hasattr(store, "_request"):
        store._event(task_id, EVENT_TYPE, "worker", details)
    else:
        with store._connect() as db:
            store._event(db, task_id, EVENT_TYPE, "worker", details)
    reset_cache()
