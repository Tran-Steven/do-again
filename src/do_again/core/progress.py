"""Shared interpretation of durable request order for liveness and browser handoff."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .schema import OperatorError, parse_utc


def record_time(path: Path, field: str, payload: dict | None = None) -> float:
    try:
        if payload is None:
            payload = json.loads(path.read_bytes())
        if isinstance(payload, dict):
            return parse_utc(payload.get(field)).timestamp()
    except (OSError, ValueError, OperatorError, OverflowError):
        pass
    return path.stat().st_mtime


def ordered_requests(control: Path, now: float) -> list[tuple[float, str, dict[str, Any]]]:
    """Oldest first. Legacy requests missing the timestamp retain the mtime fallback."""
    rows = []
    for path in (control / "automation/do_again/requests").glob("*.json"):
        try:
            if path.is_symlink():
                continue
            payload = json.loads(path.read_bytes())
            if not isinstance(payload, dict) or payload.get("request_id", path.stem) != path.stem:
                continue
            if "issued_at_utc" in payload:
                issued = parse_utc(payload["issued_at_utc"]).timestamp()
                if issued > now + 300:
                    continue
            else:
                issued = path.stat().st_mtime
        except (OSError, ValueError, OperatorError, OverflowError):
            continue
        rows.append((issued, path.stem, payload))
    return sorted(rows, key=lambda row: row[:2])
