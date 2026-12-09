"""Strict timestamp parsing for external signal, bar, and directive data."""
from __future__ import annotations

from datetime import datetime, timezone
import math
import re
from typing import Any

_ISO8601_AWARE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


def parse_aware_iso8601(value: Any) -> datetime:
    """Parse only explicit extended ISO-8601 timestamps with a UTC offset."""
    if not isinstance(value, str) or not _ISO8601_AWARE.fullmatch(value):
        raise ValueError("explicit timezone-aware ISO-8601 timestamp required")
    parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timezone-aware ISO-8601 timestamp required")
    return parsed


def parse_timestamp(value: Any, *, allow_epoch: bool = False) -> datetime:
    """Parse an aware datetime/ISO string, optionally accepting native epoch numbers."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timezone-aware timestamp required")
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        return parse_aware_iso8601(value).astimezone(timezone.utc)
    if allow_epoch and isinstance(value, (int, float)) and not isinstance(value, bool):
        numeric = float(value)
        if not math.isfinite(numeric):
            raise ValueError("finite epoch timestamp required")
        try:
            return datetime.fromtimestamp(numeric, timezone.utc)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError("epoch timestamp out of range") from exc
    raise ValueError("unsupported timestamp value")
