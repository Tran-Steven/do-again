from __future__ import annotations
from contextlib import contextmanager
import json
import socket
import select
from pathlib import Path
from .authority import project_identity
from .macos_execution import ExecutionBlocked, MAX_PACKET, MAX_OUTPUT, SOCKET_ROOT, peer_uid
from ..core.schema import canonical_json, unique_object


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
        connection.settimeout(timeout if timeout is not None else
                              600 if packet == {'operation':'qualify_capabilities'}
                              else float(packet.get('timeout', 60)) + 30)
        try:
            connection.connect(str(path))
            if peer_uid(connection) != 0:
                raise ExecutionBlocked('broker peer is not root')
            connection.sendall(payload)
            data = bytearray()
            while b'\n' not in data:
                part = connection.recv(65536)
                if not part or len(data) + len(part) > 12 * MAX_OUTPUT + 65536:
                    raise ExecutionBlocked('invalid or incomplete broker response')
                data.extend(part)
            response = json.loads(bytes(data).split(b'\n', 1)[0], object_pairs_hook=unique_object)
        except (OSError, ValueError) as exc:
            raise ExecutionBlocked('supervisor unavailable; execution remains blocked') from exc
        if not isinstance(response, dict) or response.get('ok') is not True or 'result' not in response:
            raise ExecutionBlocked(response.get('error', 'supervisor refused execution')
                                   if isinstance(response, dict) else 'invalid supervisor response')
        if watch:
            yield response["result"], lambda: not select.select([connection], [], [], 0)[0]
        else:
            yield response["result"]
