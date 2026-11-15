"""In-memory PostgREST stand-in for tests.

Implements only what the company code uses: eq/neq/in/gte/lte/is filters,
``on_conflict`` upserts (ignore/merge duplicates), PATCH and Prefer return modes.
``select``, ``order`` and ``or`` params are accepted and ignored; ``limit`` is honoured.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone

# Natural/unique keys the real database enforces, used when no on_conflict is given.
DEFAULTS = {
    "crm_companies": {"stage": "new", "source_type": "public_web",
                      "source_validation_status": "not_checked"},
}


def _matches(row: dict, params: dict) -> bool:
    for key, expr in (params or {}).items():
        if key in {"select", "order", "limit", "offset", "or", "on_conflict"}:
            continue
        expr = str(expr)
        cell = row.get(key)
        if expr.startswith("eq."):
            if str(cell) != expr[3:] and not (isinstance(cell, bool) and str(cell).lower() == expr[3:]):
                return False
        elif expr.startswith("neq."):
            if str(cell) == expr[4:]:
                return False
        elif expr.startswith("in.("):
            if str(cell) not in expr[4:-1].split(","):
                return False
        elif expr.startswith("gte."):
            if cell is None or str(cell) < expr[4:]:
                return False
        elif expr.startswith("lte."):
            if cell is None or str(cell) > expr[4:]:
                return False
        elif expr == "is.null":
            if cell is not None:
                return False
        elif expr == "not.is.null":
            if cell is None:
                return False
    return True


class MemoryPostgrest:
    """Mixin providing ``_request`` backed by dicts. Use ``self.tables``."""

    def _init_memory(self):
        self.tables: dict[str, list[dict]] = {}
        self.request_log: list[tuple] = []

    def rows(self, table: str) -> list[dict]:
        return self.tables.setdefault(table, [])

    def _request(self, table, method="GET", params=None, body=None, prefer=None):
        self.request_log.append((table, method, dict(params or {})))
        prefer = prefer or ""
        rows = self.rows(table)
        if table.startswith("rpc/"):
            return []
        if method == "GET":
            found = [copy.deepcopy(r) for r in rows if _matches(r, params)]
            limit = (params or {}).get("limit")
            return found[: int(limit)] if limit else found
        if method == "POST":
            items = body if isinstance(body, list) else [body]
            conflict = [c for c in str((params or {}).get("on_conflict", "")).split(",") if c]
            out = []
            for item in items:
                item = {**DEFAULTS.get(table, {}), **copy.deepcopy(item)}
                existing = None
                if conflict:
                    existing = next((r for r in rows
                                     if all(r.get(c) == item.get(c) for c in conflict)), None)
                if existing is not None:
                    if "merge-duplicates" in prefer:
                        existing.update(item)
                        out.append(copy.deepcopy(existing))
                    # ignore-duplicates: nothing inserted, nothing returned
                    continue
                item.setdefault("created_at", datetime.now(timezone.utc).isoformat())
                if table == "payment_ledger":
                    item.setdefault("received_at", datetime.now(timezone.utc).isoformat())
                rows.append(item)
                out.append(copy.deepcopy(item))
            return out if "return=representation" in prefer else []
        if method == "PATCH":
            hit = [r for r in rows if _matches(r, params)]
            for row in hit:
                row.update(copy.deepcopy(body or {}))
            return [copy.deepcopy(r) for r in hit] if "return=representation" in prefer else []
        raise AssertionError(f"unsupported method {method}")
