"""Trusted production entrypoints fail closed before preparation or claiming."""
from __future__ import annotations

import sys
from pathlib import Path

from ..core.schema import OperatorError
from .macos_client import broker_request


def require_active(repo: Path, *, timeout: float | None = None, canary: tuple | None = None) -> dict:
    if sys.platform != 'darwin':
        raise OperatorError('verified native project admission is unavailable; no fallback')
    if canary is not None and repo != Path.home().resolve() / ".do-again-read-fixture/fixture":
        raise OperatorError("canary requires the dedicated fixture")
    status = broker_request(repo, {'operation': 'status'}, timeout=timeout)
    if status.get('operator_intent') != 'active' or status.get('enforcement_verified') is not True:
        raise OperatorError('operator or enforcement gate is closed')
    if canary is not None:
        from .fixture import validate_client
        validate_client(repo, canary, status)
    elif status.get('production_ready') is not True or 'fixture' in status:
        raise OperatorError('project admission is closed by operator intent or incomplete production migration')
    return status


def reject_legacy_runtime(repo: Path) -> None:
    # Legacy installers copy writable source and start an unrestricted operator
    # daemon. They must remain unavailable even after broker execution is ready.
    require_active(repo)
    raise OperatorError('legacy runtime preparation is disabled; use guarded immutable deployment')
