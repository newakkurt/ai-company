"""Central logging setup. Level comes from COMPANY_LOG_LEVEL (default INFO).

Messages keep the existing ``component: message`` line shape so Render log filters and
alerts that match those strings keep working.
"""
import logging
import os
import sys

_CONFIGURED = False


def _level() -> int:
    raw = os.getenv("COMPANY_LOG_LEVEL", "INFO").strip().upper()
    level = logging.getLevelName(raw)
    return level if isinstance(level, int) else logging.INFO


def configure_logging() -> None:
    """Idempotent; safe to call from app import and worker entry points."""
    global _CONFIGURED
    root = logging.getLogger("company")
    root.setLevel(_level())
    if _CONFIGURED:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(handler)
    root.propagate = False
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    configure_logging()
    return logging.getLogger(f"company.{name}")
