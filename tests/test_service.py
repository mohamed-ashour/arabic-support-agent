import hashlib
import hmac
import json
import threading
import time
import unittest
import urllib.error
import urllib.request

from agent.service import Dispatcher, WebhookServer, _conversation_id, public_account_tools

SECRET = "bot-signing-secret"


def signed(body: bytes, secret=SECRET, ts=None):
    ts = str(int(time.time()) if ts is None else ts)
    sig = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return {"X-Chatwoot-Timestamp": ts, "X-Chatwoot-Signature": f"sha256={sig}", "Content-Type": "application/json"}


class ServiceTest(unittest.TestCase):
    def start(self, handle, workers=2, queue_size=10):
        dispatcher = Dispatcher(handle, workers=workers, queue_size=queue_size)
        server = WebhookServer(("127.0.0.1", 0), SECRET, dispatcher, version="abc1234",
                               store_ok=lambda: self.store_ok)
        self.store_ok = True
        self.server = server
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(dispatcher.stop)
        return f"http://127.0.0.1:{server.server_address[1]}", dispatcher

    def post(self, url, body: bytes, headers):
        request = urllib.request.Request(url + "/chatwoot/webhook", data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code

    def test_signed_event_is_acknowledged_before_the_slow_turn_runs(self):
        seen, release = [], threading.Event()

        def slow(event):
            release.wait(5)
            seen.append(event["id"])

        url, dispatcher = self.start(slow)
        body = json.dumps({"event": "message_created", "id": 5, "conversation": {"id": 7}}).encode()
        started = time.monotonic()
        self.assertEqual(self.post(url, body, signed(body)), 200)
        self.assertLess(time.monotonic() - started, 1)
        release.set()
        dispatcher.drain()
        self.assertEqual(seen, [5])

    def test_bad_missing_or_stale_signature_is_refused(self):
        seen = []
        url, _ = self.start(lambda e: seen.append(e))
        body = b'{"event":"message_created","id":5,"conversation":{"id":7}}'
        self.assertEqual(self.post(url, body, signed(body, secret="wrong")), 401)
        self.assertEqual(self.post(url, body, {"Content-Type": "application/json"}), 401)
        self.assertEqual(self.post(url, body, signed(body, ts=int(time.time()) - 3600)), 401)
        tampered = signed(body)
        self.assertEqual(self.post(url, body.replace(b"5", b"6"), tampered), 401)
        self.assertEqual(seen, [])

    def test_garbage_headers_are_refused_not_crashed_on(self):
        seen = []
        url, _ = self.start(lambda e: seen.append(e))
        body = b'{"event":"message_created","id":5,"conversation":{"id":7}}'
        headers = signed(body)
        headers["X-Chatwoot-Signature"] = "sha256=" + "\u00e9" * 64
        request = urllib.request.Request(url + "/chatwoot/webhook", data=body, method="POST")
        for k, v in headers.items():
            request.add_header(k, v.encode("utf-8").decode("latin-1"))
        try:
            urllib.request.urlopen(request, timeout=5)
            code = 200
        except urllib.error.HTTPError as e:
            e.close()
            code = e.code
        self.assertEqual(code, 401)
        self.assertEqual(seen, [])

    def test_full_queue_fails_so_chatwoot_opens_the_case_for_humans(self):
        # Chatwoot moves a pending conversation to open when a bot webhook fails with a
        # non-retryable status; 503 is not in its retry list (429, 500).
        block = threading.Event()
        url, _ = self.start(lambda e: block.wait(5), workers=1, queue_size=1)
        self.addCleanup(block.set)
        codes = []
        for i in range(4):
            body = json.dumps({"event": "message_created", "id": i, "conversation": {"id": i}}).encode()
            codes.append(self.post(url, body, signed(body)))
        self.assertIn(503, codes)

    def test_messages_in_one_conversation_are_handled_in_order(self):
        order = []

        def handle(event):
            time.sleep(0.05 if event["id"] == 1 else 0)
            order.append(event["id"])

        url, dispatcher = self.start(handle, workers=4)
        for i in (1, 2, 3):
            body = json.dumps({"event": "message_created", "id": i, "conversation": {"id": 7}}).encode()
            self.post(url, body, signed(body))
        dispatcher.drain()
        self.assertEqual(order, [1, 2, 3])

    def test_a_resolve_event_shares_its_conversation_lane_with_the_messages(self):
        # Conversation events carry the conversation at the top level, not under "conversation".
        self.assertEqual(_conversation_id({"event": "conversation_resolved", "id": 7}), 7)
        self.assertEqual(_conversation_id({"event": "message_created", "id": 100, "conversation": {"id": 7}}), 7)
        self.assertIsNone(_conversation_id({"event": "webwidget_triggered", "id": 3}))

    def test_public_account_tools_are_refused_outside_staging(self):
        staging, prod = "https://staging.example.com", "https://example.com"
        self.assertEqual(public_account_tools("", prod), frozenset())
        self.assertEqual(public_account_tools("course_schedule, placement_status", staging),
                         frozenset({"course_schedule", "placement_status"}))
        self.assertIn("invoice_retrieval", public_account_tools("all", staging))
        self.assertNotIn("course_offer", public_account_tools("all", staging))
        for raw, url in [("all", prod), ("course_schedule", prod), ("all", "https://staging.example.com.evil.test"),
                         ("course_schedul", staging), ("course_offer", staging)]:
            with self.assertRaises(ValueError, msg=(raw, url)):
                public_account_tools(raw, url)

    def test_health_reports_the_running_version(self):
        url, _ = self.start(lambda e: None)
        with urllib.request.urlopen(url + "/healthz", timeout=5) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(json.load(r), {"status": "ok", "version": "abc1234", "store": "ok"})
        self.store_ok = False  # still alive (default-safe: the bot is off), but the deploy refuses it
        with urllib.request.urlopen(url + "/healthz", timeout=5) as r:
            self.assertEqual(json.load(r)["store"], "unreachable")

    def test_stopping_refuses_new_events_and_finishes_the_ones_in_flight(self):
        seen, started, release = [], threading.Event(), threading.Event()

        def slow(event):
            started.set()
            release.wait(5)
            seen.append(event["id"])

        url, _ = self.start(slow, workers=1)
        body = json.dumps({"event": "message_created", "id": 1, "conversation": {"id": 7}}).encode()
        self.assertEqual(self.post(url, body, signed(body)), 200)
        started.wait(5)
        stopper = threading.Thread(target=self.server.stop_accepting_and_drain, args=(5,))
        stopper.start()
        time.sleep(0.1)
        late = json.dumps({"event": "message_created", "id": 2, "conversation": {"id": 8}}).encode()
        self.assertEqual(self.post(url, late, signed(late)), 503)  # Chatwoot opens it for people
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(url + "/healthz", timeout=5)
        self.assertEqual(caught.exception.code, 503)
        caught.exception.close()
        release.set()
        stopper.join(5)
        self.assertFalse(stopper.is_alive())
        self.assertEqual(seen, [1])


if __name__ == "__main__":
    unittest.main()
