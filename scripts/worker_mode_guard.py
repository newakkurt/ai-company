"""Fail-closed selector for the single AI Company queue consumer.

The embedded Render worker is the primary consumer. GitHub Actions is a
recovery/fallback consumer and may run only when /readyz confirms that the
embedded worker is disabled. An unavailable or malformed readiness endpoint
never authorizes a second consumer.
"""
from __future__ import annotations

import json
import os
import sys
from urllib.error import URLError
from urllib.request import Request, urlopen


def should_run_actions_worker(ready_url: str, timeout: float = 8.0) -> tuple[bool, str]:
    if not ready_url:
        return False, "readiness_url_missing"
    request = Request(
        ready_url,
        headers={"Accept": "application/json", "User-Agent": "ai-company-worker-guard"},
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                return False, f"readiness_http_{response.status}"
            data = json.loads(response.read().decode("utf-8"))
    except (URLError, TimeoutError, ValueError, OSError):
        return False, "readiness_unavailable_or_invalid"

    worker = data.get("worker")
    if not isinstance(worker, dict):
        return False, "worker_status_missing"
    if worker.get("enabled") is True or worker.get("running") is True:
        return False, "embedded_worker_is_owner"
    if worker.get("enabled") is not False:
        return False, "embedded_worker_state_unknown"
    return True, "embedded_worker_disabled"


def main() -> int:
    should_run, reason = should_run_actions_worker(os.getenv("READY_URL", ""))
    output_path = os.getenv("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as output:
            output.write(f"run={'true' if should_run else 'false'}\n")
            output.write(f"reason={reason}\n")
    print(
        "GitHub Actions worker: " + ("authorized" if should_run else "paused")
        + f" ({reason})",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
