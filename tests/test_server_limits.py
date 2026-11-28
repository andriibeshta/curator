"""Request-boundary tests for the HTTP handler (no socket required)."""
from __future__ import annotations

import io
import json
import unittest
from typing import Any

from curator.server import MAX_BODY_BYTES, Handler


class BodyLimitTest(unittest.TestCase):
    def _handler(self, length: int, body: bytes = b"") -> Any:
        class Dummy:
            headers = {"Content-Length": str(length)}
            rfile = io.BytesIO(body)

            def __init__(self):
                self.sent = []

            def _send(self, code, payload):
                self.sent.append((code, payload))

        dummy = Dummy()
        dummy._body = Handler._body.__get__(dummy, Dummy)
        return dummy

    def test_rejects_oversized_body(self):
        handler = self._handler(MAX_BODY_BYTES + 1)
        self.assertIsNone(handler._body())
        self.assertEqual(handler.sent[0][0], 413)

    def test_rejects_invalid_json(self):
        handler = self._handler(4, b"{bad")
        self.assertIsNone(handler._body())
        self.assertEqual(handler.sent[0][0], 400)

    def test_accepts_json_object(self):
        payload = {"topic": "Ceph versus MinIO"}
        raw = json.dumps(payload).encode()
        handler = self._handler(len(raw), raw)
        self.assertEqual(handler._body(), payload)
        self.assertEqual(handler.sent, [])


if __name__ == "__main__":
    unittest.main()
