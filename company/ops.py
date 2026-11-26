"""Operator tools for failed work: redacted dead-letter listing and a guarded replay.

Replay is deliberately narrow: only a *failed*, *dry-run*, *non-approval-gated* task can be
re-queued, one explicit call grants one extra attempt, and every replay writes an audit event.
Approval-gated tasks are never replayed from here (they need the approval flow).
"""
from __future__ import annotations

import json

from .harness.privacy import redact

QUOTA_MARKERS = ("429", "RESOURCE_EXHAUSTED", "413", "quota")


class ReplayError(Exception):
    """Base class; messages are safe to return to the operator."""


class TaskNotFound(ReplayError):
    pass


class ReplayBlocked(ReplayError):
    pass


def _clean(text, limit: int = 160) -> str:
    return redact(str(text or ""))[0][:limit]


def _load_dead_rows(store, limit: int) -> list[dict]:
    if hasattr(store, "_request"):
        return store._request("dead_letter_tasks", params={
            "select": "task_id,description,retry_count,last_error,archived_at",
            "order": "archived_at.desc", "limit": str(limit)})
    with store._connect() as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dead_letter_tasks'").fetchone()
        if not exists:
            return []
        rows = db.execute(
            "SELECT task_id,description,retry_count,last_error,archived_at FROM dead_letter_tasks "
            "ORDER BY archived_at DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        try:
            item["last_error"] = json.loads(item["last_error"])
        except (TypeError, ValueError):
            item["last_error"] = {}
        out.append(item)
    return out


def replay_blocker(task: dict | None) -> str | None:
    """Why this task cannot be replayed, or None if it can."""
    if not task:
        return "task not found"
    if task.get("approval_required"):
        return "approval-gated task: use the approval flow, not replay"
    if task.get("execution_mode") != "dry_run":
        return "only dry-run tasks can be replayed"
    if task.get("status") != "failed":
        return f"task is not failed (status: {task.get('status')})"
    return None


def list_dead_letters(store, limit: int = 50) -> list[dict]:
    """Redacted view: no raw error text beyond a short scrubbed excerpt, no outputs, no PII."""
    items = []
    for row in _load_dead_rows(store, max(1, min(limit, 200))):
        task = store.get_task(row["task_id"])
        error = row.get("last_error") or {}
        message = str(error.get("error_summary") or error.get("message") or error.get("error") or "")
        items.append({
            "task_id": row["task_id"],
            "description": _clean(row.get("description"), 120),
            "retry_count": row.get("retry_count"),
            "archived_at": row.get("archived_at"),
            "error_type": _clean(error.get("error_type"), 60) or None,
            "quota_related": any(m.lower() in (message + str(error.get("error_type"))).lower()
                                 for m in QUOTA_MARKERS),
            "status": (task or {}).get("status"),
            "replayable": replay_blocker(task) is None,
            "blocked_reason": replay_blocker(task),
        })
    return items


def _record_event(store, task_id: str, details: dict) -> None:
    if hasattr(store, "_request"):
        store._event(task_id, "agent_task_replayed", "operator", details)
    else:
        with store._connect() as db:
            store._event(db, task_id, "agent_task_replayed", "operator", details)


def replay_task(store, task_id: str) -> dict:
    task = store.get_task(task_id)
    if task is None:
        raise TaskNotFound("task not found")
    blocker = replay_blocker(task)
    if blocker:
        raise ReplayBlocked(blocker)
    retries = sum(1 for e in task.get("events", []) if e.get("event_type") == "agent_task_retried")
    # One explicit operator replay = exactly one more attempt; the cool-down is skipped on purpose
    # (negative minutes puts the cutoff slightly in the future).
    if not store.requeue_failed_task(task_id, max_retries=retries + 1, min_age_minutes=-1):
        raise ReplayBlocked("task could not be re-queued (already changed?)")
    _record_event(store, task_id, {"previous_retries": retries})
    return {"task_id": task_id, "status": "planned", "previous_retries": retries}
