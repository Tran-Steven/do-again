from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import socket
import struct
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable

from ..core.schema import unique_object
from .errors import BrowserError


class CdpError(BrowserError):
    pass


class CdpTimeoutError(CdpError):
    """A CDP command timed out; its side effects may be unknown."""


@dataclass(frozen=True)
class Target:
    id: str
    url: str
    title: str
    websocket_url: str


def http_json(port: int, path: str, *, timeout: float = 3.0) -> Any:
    if path not in ("/json/version", "/json/list") or type(port) is not int or not 0 < port <= 65535:
        raise CdpError("invalid browser discovery request")
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", path, headers={"Connection": "close"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise CdpError("browser discovery failed")
            raw = response.read(2**21 + 1)
            if not raw or len(raw) > 2**21:
                raise CdpError("invalid browser discovery size")
            return json.loads(raw.decode(), object_pairs_hook=unique_object)
    except TimeoutError:
        raise CdpTimeoutError("browser discovery timed out") from None
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise CdpError("invalid browser discovery response") from None
    finally:
        connection.close()


def verify_endpoint(port: int, ws: str, *, target_id: str | None = None) -> str:
    try:
        parsed = urllib.parse.urlsplit(ws)
        if (parsed.scheme == "ws" and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
                and parsed.port == port and parsed.username is None and not parsed.query and not parsed.fragment
                and not any(ch.isspace() for ch in ws)):
            if target_id is None:
                if re.fullmatch(r"/devtools/browser/[A-Za-z0-9_-]{1,160}", parsed.path):
                    return ws
            elif re.fullmatch(r"[A-Za-z0-9_-]{1,160}", target_id) and parsed.path == "/devtools/page/" + target_id:
                return ws
    except (ValueError, TypeError, AttributeError):
        pass
    raise CdpError("debugging endpoint differs from the selected browser or tab")


def endpoint_ready(port: int) -> bool:
    try:
        value = http_json(port, "/json/version", timeout=1.0)
    except CdpError:
        return False
    return isinstance(value, dict) and bool(value.get("Browser"))


def browser_websocket_url(port: int) -> str:
    value = http_json(port, "/json/version", timeout=2.0)
    if not isinstance(value, dict) or not value.get("Browser"):
        raise CdpError("missing browser identity")
    return verify_endpoint(port, value.get("webSocketDebuggerUrl"))


def targets(port: int) -> list[Target]:
    value = http_json(port, "/json/list", timeout=2.0)
    if not isinstance(value, list) or len(value) > 1024:
        raise CdpError("invalid browser tab list")
    rows = {}
    for item in value:
        if not isinstance(item, dict) or item.get("type") != "page":
            continue
        key = item.get("id")
        if not isinstance(key, str) or not key or key in rows:
            raise CdpError("ambiguous browser tab")
        ws = verify_endpoint(port, item.get("webSocketDebuggerUrl"), target_id=key)
        rows[key] = Target(key, str(item.get("url") or ""), str(item.get("title") or ""), ws)
    return list(rows.values())


class WebSocket:
    deadline = None

    def __init__(self, url: str, *, timeout: float = 30.0) -> None:
        self.deadline = time.monotonic() + timeout
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "ws":
            raise CdpError(f"unsupported websocket scheme: {parsed.scheme!r}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise CdpError("CDP websocket must be on loopback")
        try:
            self.sock = socket.create_connection((host, port), timeout=timeout)
        except TimeoutError:
            raise
        except OSError:
            raise CdpError("browser socket connection failed") from None
        try:
            self._handshake(host, port, path, timeout)
        except TimeoutError:
            self.sock.close()
            raise
        except OSError:
            self.sock.close()
            raise CdpError("browser socket handshake failed") from None
        except Exception:
            self.sock.close()
            raise

    def _handshake(self, host: str, port: int, path: str, timeout: float) -> None:
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"Origin: http://{host}:{port}\r\n"
            "\r\n"
        )
        self.sock.sendall(request.encode("ascii"))

        header = bytearray()
        while b"\r\n\r\n" not in header:
            chunk = self._receive(4096)
            if not chunk:
                raise CdpError("CDP websocket handshake closed unexpectedly")
            header.extend(chunk)
            if len(header) > 65536:
                raise CdpError("CDP websocket handshake response is too large")
        head, remainder = bytes(header).split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            raise CdpError(f"CDP websocket handshake failed: {status.decode('latin1', 'replace')}")

        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        headers: dict[str, str] = {}
        for line in head.split(b"\r\n")[1:]:
            if b":" not in line:
                continue
            name, value = line.split(b":", 1)
            headers[name.decode("latin1").lower()] = value.decode("latin1").strip()
        if headers.get("sec-websocket-accept") != expected:
            raise CdpError("CDP websocket handshake returned an invalid accept value")

        self._buffer = bytearray(remainder)

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass

    def _receive(self, size):
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("browser socket deadline reached")
            self.sock.settimeout(remaining)
        return self.sock.recv(size)

    def _read(self, length: int) -> bytes:
        while len(self._buffer) < length:
            chunk = self._receive(length - len(self._buffer))
            if not chunk:
                raise CdpError("CDP websocket closed unexpectedly")
            self._buffer.extend(chunk)
        data = bytes(self._buffer[:length])
        del self._buffer[:length]
        return data

    def send_text(self, text: str, *, permit=None) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        length = len(payload)
        frame = bytearray([0x81])
        if length < 126:
            frame.append(0x80 | length)
        elif length <= 0xFFFF:
            frame.append(0x80 | 126)
            frame.extend(struct.pack("!H", length))
        else:
            frame.append(0x80 | 127)
            frame.extend(struct.pack("!Q", length))
        frame.extend(mask)
        frame.extend(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        if permit is not None:
            self.sock.settimeout(_write_window(permit, self.deadline - time.monotonic()))
        self.sock.sendall(frame)

    def recv_text(self) -> str:
        chunks = bytearray()
        fragmented = False
        while True:
            first, second = self._read(2)
            final = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read(8))[0]
            if length + len(chunks) > 16 * 1024 * 1024:
                raise CdpError("CDP websocket message exceeds 16 MiB")
            mask = self._read(4) if masked else b""
            payload = self._read(length)
            if masked:
                payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))

            if opcode == 0x8:
                raise CdpError("CDP websocket closed")
            if opcode == 0x9:
                self._send_control(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x1:
                if fragmented:
                    raise CdpError("CDP websocket started a second fragmented message")
                chunks.extend(payload)
                fragmented = not final
            elif opcode == 0x0 and fragmented:
                chunks.extend(payload)
            else:
                raise CdpError(f"unexpected CDP websocket opcode: {opcode}")
            if final:
                return chunks.decode("utf-8")

    def _send_control(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        frame = bytearray([0x80 | opcode, 0x80 | len(payload)])
        frame.extend(mask)
        frame.extend(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.sock.sendall(frame)


def _write_window(permit, timeout):
    remaining = min(permit.remaining(), timeout)
    if not 0 < remaining <= 4:
        raise CdpError("embedded admission expired before key dispatch")
    return remaining


def call(url: str, method: str, params: dict[str, Any] | None = None, *,
         timeout: float = 30.0, permit=None) -> dict[str, Any]:
    if permit is not None:
        timeout = _write_window(permit, timeout)
    deadline = time.monotonic() + timeout
    try:
        ws = WebSocket(url, timeout=timeout)
    except TimeoutError as exc:
        raise CdpTimeoutError(f"CDP {method} connection timed out") from exc
    try:
        ws.deadline = deadline
        return _request(ws, method, params, permit=permit)
    finally:
        ws.close()


def _request(ws: WebSocket, method: str, params: dict[str, Any] | None = None, *, permit=None) -> dict[str, Any]:
    try:
        message_id = int.from_bytes(os.urandom(4), "big") & 0x7FFFFFFF
        ws.send_text(json.dumps({"id": message_id, "method": method, "params": params or {}}), permit=permit)
        while True:
            remaining = ws.deadline - time.monotonic()
            if remaining <= 0:
                raise CdpTimeoutError(f"CDP {method} timed out")
            ws.sock.settimeout(remaining)
            payload = json.loads(ws.recv_text(), object_pairs_hook=unique_object)
            if not isinstance(payload, dict):
                raise CdpError("invalid browser response")
            if type(payload.get("id")) is not int or payload["id"] != message_id:
                continue
            if "error" in payload:
                raise CdpError(f"CDP {method} failed")
            result = payload.get("result")
            if not isinstance(result, dict):
                raise CdpError(f"CDP {method} returned no result")
            return result
    except (ValueError, RecursionError):
        raise CdpError(f"CDP {method} returned malformed data") from None
    except TimeoutError as exc:
        raise CdpTimeoutError(f"CDP {method} response timed out") from exc


def browser_call(port: int, method: str, params: dict[str, Any] | None = None, *, timeout: float = 30.0) -> dict[str, Any]:
    return call(browser_websocket_url(port), method, params, timeout=timeout)


def target_call(target: Target | str, method: str, params: dict[str, Any] | None = None, *, port: int | None = None, timeout: float = 30.0) -> dict[str, Any]:
    if isinstance(target, Target):
        url = target.websocket_url
    else:
        if port is None:
            raise CdpError("port is required when targeting by id")
        matches = [item for item in targets(port) if item.id == target]
        if not matches:
            raise CdpError(f"CDP target not found: {target}")
        url = matches[0].websocket_url
    return call(url, method, params, timeout=timeout)


def create_target(port: int, url: str, *, background: bool = True) -> Target:
    result = browser_call(
        port,
        "Target.createTarget",
        {"url": url, "background": bool(background), **({"focus": False} if background else {})},
        timeout=10.0,
    )
    target_id = str(result.get("targetId") or "")
    if not target_id:
        raise CdpError("CDP Target.createTarget returned no targetId")
    for _ in range(50):
        for item in targets(port):
            if item.id == target_id:
                return item
        time.sleep(0.1)
    raise CdpError(f"CDP target did not appear: {target_id}")


def close_target(port: int, target_id: str) -> bool:
    try:
        result = browser_call(
            port,
            "Target.closeTarget",
            {"targetId": target_id},
            timeout=5.0,
        )
        return result.get("success") is True
    except Exception:
        return False


def _browser_instance(port: int, endpoint: str, *, pid: int, profile: str, instance: str,
                      binary: str | None = None, before_close: Callable[[], None] | None = None) -> None:
    if ((binary is not None and before_close is not None)
            or not endpoint.startswith(f"ws://127.0.0.1:{port}/devtools/browser/")
            or browser_websocket_url(port) != endpoint):
        raise CdpError("browser endpoint changed")
    ws = WebSocket(endpoint, timeout=5.0)
    try:
        rows = _request(ws, "SystemInfo.getProcessInfo").get("processInfo")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise CdpError("invalid browser process list")
        ids = [row.get("id") for row in rows if row.get("type") == "browser"]
        if len(ids) != 1 or type(ids[0]) is not int or ids[0] != pid:
            raise CdpError("browser process changed")
        args = _request(ws, "Browser.getBrowserCommandLine").get("arguments")
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise CdpError("invalid browser launch arguments")
        if binary is not None and (not args or args[0] != binary):
            raise CdpError("browser executable changed")
        expected = {"user-data-dir": profile, "remote-debugging-port": str(port),
                    "remote-debugging-address": "127.0.0.1", "do-again-instance": instance}
        observed = []
        for arg in args:
            if arg == "--":
                break
            key = arg.partition("=")[0].lstrip("-/").lower()
            if binary is not None and key in {"headless", "no-startup-window"}:
                raise CdpError("dedicated browser is not visible")
            if key in expected:
                observed.append(arg)
        if sorted(observed) != sorted(f"--{key}={value}" for key, value in expected.items()):
            raise CdpError("browser launch identity changed")
        if binary is not None or before_close is not None:
            if browser_websocket_url(port) != endpoint or time.monotonic() >= ws.deadline:
                raise CdpError("browser endpoint changed during verification")
        if before_close is not None:
            before_close()
            _request(ws, "Browser.close")
    finally:
        ws.close()


def evaluate(target: Target | str, expression: str, *, timeout: float = 30.0,
             user_gesture: bool = False, port: int | None = None) -> Any:
    result = target_call(
        target,
        "Runtime.evaluate",
        {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
            "userGesture": bool(user_gesture),
        },
        port=port, timeout=timeout,
    )
    if result.get("exceptionDetails"):
        raise CdpError("browser observation failed")
    remote = result.get("result")
    if not isinstance(remote, dict):
        return None
    return remote.get("value")


def insert_text(target: Target, text: str) -> None:
    target_call(target, "Input.insertText", {"text": text}, timeout=30.0)


def press_enter(target: Target, *, permit=None) -> None:
    for event in ("keyDown", "keyUp"):
        call(target.websocket_url, "Input.dispatchKeyEvent",
             dict(type=event, key="Enter", code="Enter", windowsVirtualKeyCode=13, nativeVirtualKeyCode=13),
             timeout=10.0 if permit is None else 4.0, permit=permit if event == "keyDown" else None)
