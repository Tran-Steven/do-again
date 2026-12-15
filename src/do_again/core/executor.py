"""Compatibility error for callers of the retired direct host executor."""
from __future__ import annotations

from pathlib import Path

from .schema import OperatorError


class LocalExecutor:
    def __init__(self, *, repo: Path, policy_path: Path, state_dir: Path):
        raise OperatorError("LocalExecutor is retired. Use the authenticated project broker.")
