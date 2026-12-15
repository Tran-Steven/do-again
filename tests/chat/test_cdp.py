from __future__ import annotations

import json
import socket
import struct
import unittest
from unittest.mock import Mock, patch

from do_again.browser import cdp


class WebSocketTests(unittest.TestCase):
    def connection(self):
        client, server = socket.socketpair()
        client.settimeout(1)
        server.settimeout(1)
        self.addCleanup(client.close)
        self.addCleanup(server.close)
        ws = cdp.WebSocket.__new__(cdp.WebSocket)
        ws.sock = client
        ws._buffer = bytearray()
        return ws, server

    def frame(self, opcode, payload, final=True):
        return bytes([(0x80 if final else 0) | opcode, len(payload)]) + payload

    def test_fragmented_utf8_response_with_interleaved_ping(self):
        ws, server = self.connection()
        payload = json.dumps({"result": "音楽"}, ensure_ascii=False).encode()
        split = payload.index("音".encode()) + 1
        server.sendall(self.frame(1, payload[:split], final=False) + self.frame(9, b"ping") + self.frame(0, payload[split:]))
        self.assertEqual(json.loads(ws.recv_text()), {"result": "音楽"})
        pong = server.recv(100)
        self.assertEqual(pong[0] & 0xF, 0xA)
        self.assertTrue(pong[1] & 0x80)

    def test_large_frame_limit_rejects_before_reading_payload(self):
        ws, server = self.connection()
        server.sendall(bytes([0x81, 127]) + struct.pack("!Q", 16 * 1024 * 1024 + 1))
        with self.assertRaises(cdp.CdpError):
            ws.recv_text()

    def test_orphan_continuation_frame_is_rejected(self):
        ws, server = self.connection()
        server.sendall(self.frame(0, b"fragment"))
        with self.assertRaises(cdp.CdpError):
            ws.recv_text()

    def test_partial_frames_and_keepalives_share_one_deadline(self):
        ws, server = self.connection()
        ws.deadline = 1
        server.sendall(self.frame(9, b"x") + self.frame(1, b"stale"))
        with patch.object(cdp.time, "monotonic", side_effect=[0.4, 0.7, 1.1]):
            with self.assertRaises(TimeoutError):
                ws.recv_text()

    def test_discovery_requires_the_owned_port_and_exact_tab_once(self):
        row = dict(type="page", url="about:blank", id="id", webSocketDebuggerUrl="ws://127.0.0.1:9223/devtools/page/id")
        with patch.object(cdp, "http_json", return_value=[row]) as discovery:
            target, = cdp.targets(9223)
            self.assertEqual(target.id, "id")
            discovery.return_value = [row, row]
            with self.assertRaises(cdp.CdpError):
                cdp.targets(9223)
            for url in ("ws://127.0.0.1:9224/devtools/page/id", "ws://127.0.0.1:9223/devtools/page/other",
                        "ws://localhost:9223/devtools/browser/id", "ws://127.0.0.1:9223/devtools/page/id?query"):
                discovery.return_value = [dict(row, webSocketDebuggerUrl=url)]
                with self.assertRaises(cdp.CdpError):
                    cdp.targets(9223)

    def test_discovery_does_not_follow_redirects_or_accept_excessive_responses(self):
        with patch.object(cdp.http.client, "HTTPConnection") as http:
            response = http.return_value.getresponse.return_value.__enter__.return_value
            response.status = 302
            with self.assertRaises(cdp.CdpError):
                cdp.http_json(9223, "/json/list")
            response.read.assert_not_called()
            response.status = 200
            response.read.return_value = b" " * (2**21 + 1)
            with self.assertRaises(cdp.CdpError):
                cdp.http_json(9223, "/json/list")
            response.read.assert_called_once_with(2**21 + 1)
            self.assertEqual(http.return_value.close.call_count, 2)

    def test_background_target_and_positive_close_confirmation(self):
        target = cdp.Target("first", "about:blank", "", "ws://localhost:9223/devtools/page/first")
        with patch.object(cdp, "browser_call", return_value={"targetId":"first"}) as call, patch.object(
                cdp, "targets", return_value=[target]):
            self.assertEqual(cdp.create_target(9223, "about:blank"), target)
            call.assert_called_once_with(9223, "Target.createTarget",
                                         {"url": "about:blank", "background": True, "focus": False}, timeout=10.0)
            self.assertFalse(cdp.close_target(9223, "first"))
            call.return_value = {"success": True}
            self.assertTrue(cdp.close_target(9223, "first"))

    def test_embedded_keydown_rechecks_permit_after_socket_handshake(self):
        from do_again.supervisor.admission import DispatchWindow
        target = cdp.Target("tab", "about:blank", "", "ws://127.0.0.1:9223/devtools/page/tab")
        for expired, connected in ((True, True), (False, False)):
            with self.subTest(expired=expired), patch.object(cdp.time, "time", return_value=100), patch.object(
                    cdp.time, "monotonic", return_value=10) as monotonic, patch.object(
                    cdp.socket, "create_connection") as connect:
                live = Mock(return_value=True)
                window = DispatchWindow(12, 100, 120, live)
                def delay(*args):
                    live.return_value = connected
                    monotonic.return_value = 12.5 if expired else 10.5
                with patch.object(cdp.WebSocket, "_handshake", side_effect=delay):
                    with self.assertRaisesRegex(cdp.CdpError, "expired"):
                        cdp.press_enter(target, permit=window)
                connect.assert_called_once_with(("127.0.0.1", 9223), timeout=2)
                connect.return_value.sendall.assert_not_called()
                connect.return_value.close.assert_called_once()

    def test_event_stream_cannot_extend_call_deadline(self):
        ws = Mock()
        ws.recv_text.return_value = json.dumps({"method": "event"})
        with patch.object(cdp, "WebSocket", return_value=ws), patch.object(cdp.time, "monotonic", side_effect=[0, 0.5, 2]):
            with self.assertRaises(cdp.CdpError):
                cdp.call("ws://127.0.0.1/test", "Runtime.evaluate", timeout=1)
        ws.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
