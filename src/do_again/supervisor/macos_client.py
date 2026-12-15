from __future__ import annotations
from contextlib import contextmanager
import time
import socket
import select
from pathlib import Path
from .authority import project_identity
from .macos_execution import (ExecutionBlocked, MAX_PACKET, MAX_OUTPUT, SOCKET_ROOT, peer_uid,
                              receive_packet, remaining_time)
from ..core.schema import canonical_json


def broker_request(repo: Path, packet: dict, *, timeout: float | None = None) -> dict:
    """Project is selected by the trusted daemon's socket, never packet content."""
    with project_channel(repo, packet, timeout=timeout) as result:
        return result


def project_channel(repo, packet, *, timeout, watch=False):
    return _channel(SOCKET_ROOT / f'{project_identity(repo)[:24]}.sock', packet, timeout=timeout, watch=watch)


def operator_request(repo: Path, intent: str) -> dict:
    return _request(SOCKET_ROOT / 'operator.sock', {'operation':'set_intent',
                    'project':project_identity(repo),'intent':intent})


def enroll_github_credential(repo: Path, token: str) -> dict:
    """Trusted operator only; caller must never print or journal the token."""
    return _request(SOCKET_ROOT/'operator.sock',{'operation':'set_github_token',
                    'project':project_identity(repo),'token':token})


def _request(path: Path, packet: dict, *, timeout: float | None = None) -> dict:
    with _channel(path, packet, timeout=timeout) as result:
        return result


@contextmanager
def _channel(path, packet, *, timeout, watch=False):
    payload = canonical_json(packet) + b'\n'
    if len(payload) > MAX_PACKET:
        raise ExecutionBlocked('request exceeds broker limit')
    with socket.socket(socket.AF_UNIX) as connection:
        budget = timeout if timeout is not None else (
            600 if packet == {'operation':'qualify_capabilities'} else float(packet.get('timeout', 60)) + 30)
        deadline = time.monotonic() + budget
        connection.settimeout(remaining_time(deadline))
        try:
            connection.connect(str(path))
            if peer_uid(connection) != 0:
                raise ExecutionBlocked('broker peer is not root')
            connection.settimeout(remaining_time(deadline))
            connection.sendall(payload)
            response = receive_packet(connection, deadline=deadline, limit=12 * MAX_OUTPUT + 65536)
        except (OSError, ValueError) as exc:
            raise ExecutionBlocked('supervisor unavailable; execution remains blocked') from exc
        if set(response) != {"ok", "result"} or response["ok"] is not True:
            raise ExecutionBlocked(response.get("error", "invalid supervisor response"))
        if watch:
            yield response["result"], lambda: not select.select([connection], [], [], 0)[0]
        else:
            yield response["result"]
