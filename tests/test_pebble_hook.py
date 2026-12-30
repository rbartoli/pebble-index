import hashlib
import hmac
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import pebble_hook
from pebble_hook import Handler, build_agent_payload, check_signature, parse_multipart
from ring_state import Deliveries


def multipart(fields: dict[str, str], boundary: str = "b0undary") -> tuple[str, bytes]:
    parts = b""
    for name, value in fields.items():
        parts += (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n"
        ).encode()
    parts += f"--{boundary}--\r\n".encode()
    return f"multipart/form-data; boundary={boundary}", parts


class ParseMultipart(unittest.TestCase):
    def test_text_fields_extracted(self):
        ct, body = multipart({"transcription": "what did I decide about X?", "recordedAt": "1", "client": "ring"})
        self.assertEqual(
            parse_multipart(ct, body),
            {"transcription": "what did I decide about X?", "recordedAt": "1", "client": "ring"},
        )

    def test_file_parts_skipped(self):
        ct = "multipart/form-data; boundary=b"
        body = (
            b"--b\r\nContent-Disposition: form-data; name=\"audio\"; filename=\"r.m4a\"\r\n"
            b"Content-Type: audio/mp4\r\n\r\n\x00\x01\r\n"
            b"--b\r\nContent-Disposition: form-data; name=\"transcription\"\r\n\r\nhi\r\n--b--\r\n"
        )
        self.assertEqual(parse_multipart(ct, body), {"transcription": "hi"})

    def test_non_multipart_is_empty(self):
        self.assertEqual(parse_multipart("application/json", b"{}"), {})


class AgentPayload(unittest.TestCase):
    def test_message_only_routing_is_gateway_side(self):
        p = build_agent_payload("  hello ", "double-click-hold")
        self.assertEqual(set(p), {"message"})
        self.assertTrue(p["message"].endswith("hello"))
        self.assertNotIn("test event", p["message"])

    def test_marker_recent_replies_keys_on(self):
        p = build_agent_payload("hello", "double-click-hold")
        self.assertIn("from the Pebble Index ring", p["message"])

    def test_test_event_is_marked(self):
        p = build_agent_payload("x", "test-event")
        self.assertTrue(p["message"].startswith("[Pebble test event]"))


SECRET = b"s3cret"
NOW = 1_800_000_000


def signed(
    body: bytes, ts: int, delivery: str = "d1", secret: bytes = SECRET, trigger: str = "double-click-hold"
) -> dict[str, str]:
    prefix = f"v1\n{ts}\n{delivery}\n{trigger}\n0\n".encode()
    return {
        "X-Index-Webhook-Version": "1",
        "X-Index-Timestamp": str(ts),
        "X-Index-Delivery": delivery,
        "X-Index-Trigger": trigger,
        "X-Index-Signature": hmac.new(secret, prefix + body, hashlib.sha256).hexdigest(),
    }


class Signature(unittest.TestCase):
    def test_valid_request_accepted_once(self):
        seen: dict[str, float] = {}
        h = signed(b"body", NOW)
        self.assertIsNone(check_signature(h, b"body", SECRET, seen, NOW))
        self.assertEqual(check_signature(h, b"body", SECRET, seen, NOW + 1), "replayed delivery")

    def test_tampered_body_or_wrong_secret_refused(self):
        h = signed(b"body", NOW)
        self.assertEqual(check_signature(h, b"bodx", SECRET, {}, NOW), "bad signature")
        self.assertEqual(check_signature(h, b"body", b"other", {}, NOW), "bad signature")

    def test_stale_or_malformed_refused(self):
        self.assertEqual(check_signature(signed(b"b", NOW - 301), b"b", SECRET, {}, NOW), "stale timestamp")
        h = signed(b"b", NOW)
        h["X-Index-Timestamp"] = "soon"
        self.assertEqual(check_signature(h, b"b", SECRET, {}, NOW), "bad timestamp")
        h = signed(b"b", NOW)
        h["X-Index-Webhook-Version"] = "2"
        self.assertEqual(check_signature(h, b"b", SECRET, {}, NOW), "unsupported webhook version")

    def test_old_deliveries_expire_from_the_cache(self):
        seen = {"d1": NOW - 301.0}
        self.assertIsNone(check_signature(signed(b"b", NOW), b"b", SECRET, seen, NOW))


class Store(unittest.TestCase):
    """A single-click-hold is kept for index_to_daily.py and never reaches the agent."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp.name}))
        self.enterContext(mock.patch.dict(pebble_hook._seen_deliveries, clear=True))
        self.forward = self.enterContext(mock.patch("pebble_hook.forward", return_value=(500, "down")))
        self.deliveries = Deliveries(Path(tmp.name) / "pebble-index")

        class Bridge(Handler):
            env = {"PEBBLE_HOOK_TOKEN": "t", "PEBBLE_HOOK_SECRET": SECRET.decode()}

        server = ThreadingHTTPServer(("127.0.0.1", 0), Bridge)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{server.server_port}/index"

    def post(self, delivery="d1", trigger="single-click-hold", token="t", **fields):
        content_type, body = multipart(fields)
        headers = signed(body, int(time.time()), delivery, trigger=trigger)
        headers |= {"Authorization": f"Bearer {token}", "Content-Type": content_type}
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url, data=body, headers=headers)) as response:
                return response.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code

    def test_recording_is_stored(self):
        self.assertEqual(self.post(transcription="Buy milk.", recordedAt="1798626512510"), 200)
        [(_, delivery)] = self.deliveries.waiting()
        self.assertEqual((delivery["text"], delivery["recorded"]), ("Buy milk.", 1798626512.51))
        self.forward.assert_not_called()

    def test_wrong_token_or_no_text_stores_nothing(self):
        self.assertEqual(self.post(token="x", transcription="Buy milk.", recordedAt="1"), 401)
        self.assertEqual(self.post(recordedAt="1"), 400)
        self.assertEqual(self.deliveries.waiting(), [])

    def test_a_signed_retry_is_accepted_after_a_failure(self):
        with mock.patch.object(Deliveries, "add", side_effect=OSError("disk full")):
            self.assertEqual(self.post(transcription="Buy milk.", recordedAt="1"), 503)
        self.assertEqual(self.post(transcription="Buy milk.", recordedAt="1"), 200)
        self.assertEqual(len(self.deliveries.waiting()), 1)
        for _ in range(2):  # the agent being down must not turn the retry into a replay
            self.assertEqual(self.post("d2", "double-click-hold", transcription="Hi", recordedAt="1"), 502)


if __name__ == "__main__":
    unittest.main()
