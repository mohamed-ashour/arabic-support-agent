import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent.gemini import Gemini, ProviderError, cost_usd

SYSTEM = "system prompt"
FUNCTIONS = [{"name": "course_offer", "parameters": {"type": "object"}}]
CONTENTS = [{"role": "user", "parts": [{"text": "سؤال"}]}]


class FakeGemini(BaseHTTPRequestHandler):
    """cachedContents create and generateContent, with switchable failures."""

    requests: list = []
    create_status = 200
    cached_status = 200
    live: set = set()

    def log_message(self, *args):
        pass

    def _send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeGemini.requests.append((self.path, body))
        if self.path.endswith("/cachedContents"):
            if FakeGemini.create_status != 200:
                return self._send(FakeGemini.create_status, {"error": {"message": "no"}})
            name = f"cachedContents/c{len(FakeGemini.live) + 1}"
            FakeGemini.live.add(name)
            return self._send(200, {"name": name, "usageMetadata": {"totalTokenCount": 2000}})
        if "cachedContent" in body:
            if any(k in body for k in ("systemInstruction", "tools", "toolConfig")):
                return self._send(400, {"error": {"message": "CachedContent can not be used with ..."}})
            if FakeGemini.cached_status != 200 or body["cachedContent"] not in FakeGemini.live:
                return self._send(FakeGemini.cached_status if FakeGemini.cached_status != 200 else 403,
                                  {"error": {"message": "CachedContent not found"}})
        usage = {"promptTokenCount": 2010, "cachedContentTokenCount": 2000 if "cachedContent" in body else 0}
        self._send(200, {"candidates": [{"content": {"role": "model", "parts": [{"text": "تم"}]},
                                         "finishReason": "STOP"}], "usageMetadata": usage})


class GeminiCacheTest(unittest.TestCase):
    def setUp(self):
        FakeGemini.requests, FakeGemini.live = [], set()
        FakeGemini.create_status = FakeGemini.cached_status = 200
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGemini)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        key = tempfile.NamedTemporaryFile("w", delete=False)
        key.write("test-key")
        key.close()
        self.addCleanup(os.unlink, key.name)
        self.now = [1000.0]
        self.logged = []
        self.model = Gemini(key_file=key.name, retries=0, cache_ttl=3600,
                            api=f"http://127.0.0.1:{server.server_address[1]}/v1beta",
                            clock=lambda: self.now[0], log=lambda event, **f: self.logged.append((event, f)))

    def paths(self):
        return [("create" if p.endswith("/cachedContents") else "cached" if "cachedContent" in b else "plain")
                for p, b in FakeGemini.requests]

    def test_the_prompt_and_tools_are_cached_once_and_named_by_later_calls(self):
        first = self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        self.assertEqual(self.paths(), ["create", "cached", "cached"])
        created = FakeGemini.requests[0][1]
        self.assertEqual(created["systemInstruction"]["parts"][0]["text"], SYSTEM)
        self.assertEqual(created["tools"], [{"functionDeclarations": FUNCTIONS}])
        self.assertEqual(created["ttl"], "3600s")
        self.assertEqual(FakeGemini.requests[1][1]["contents"], CONTENTS)
        self.assertEqual(first.usage["cachedContentTokenCount"], 2000)

    def test_a_changed_prompt_gets_its_own_cache(self):
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        self.model.generate(SYSTEM + " with a newly published policy", CONTENTS, FUNCTIONS)
        self.assertEqual(self.paths(), ["create", "cached", "create", "cached"])
        self.assertNotEqual(FakeGemini.requests[1][1]["cachedContent"], FakeGemini.requests[3][1]["cachedContent"])

    def test_a_call_without_tools_is_never_cached(self):
        self.model.generate(SYSTEM, CONTENTS, [])
        self.assertEqual(self.paths(), ["plain"])
        self.assertNotIn("tools", FakeGemini.requests[0][1])

    def test_an_expired_cache_is_replaced(self):
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        self.now[0] += 3600 - 30  # inside the last minute: not used any more
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        self.assertEqual(self.paths(), ["create", "cached", "create", "cached"])

    def test_a_cache_nearing_expiry_is_renewed_in_the_background(self):
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        self.now[0] += 3600 - 600  # last quarter of its life
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        for _ in range(100):
            if not self.model._renewing:
                break
            threading.Event().wait(0.01)
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        names = [b["cachedContent"] for p, b in FakeGemini.requests if "cachedContent" in b]
        self.assertEqual(self.paths().count("create"), 2)
        self.assertEqual(names[:2], ["cachedContents/c1", "cachedContents/c1"])  # the turn did not wait
        self.assertEqual(names[2], "cachedContents/c2")

    def test_a_cache_the_api_no_longer_knows_falls_back_to_the_plain_call(self):
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        FakeGemini.live.clear()  # deleted or evicted on Google's side
        response = self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        self.assertEqual(response.content["parts"][0]["text"], "تم")
        self.assertEqual(self.paths(), ["create", "cached", "cached", "plain"])
        self.assertEqual([a.status for a in response.attempts], [403, 200])
        self.assertEqual(self.logged, [("gemini_cache_rejected", {"status": 403})])
        # Not recreated straight away: five minutes uncached, then cached again.
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        self.now[0] += 301
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        self.assertEqual(self.paths()[4:], ["plain", "create", "cached"])

    def test_a_failed_create_answers_uncached_and_is_not_retried_for_five_minutes(self):
        FakeGemini.create_status = 400
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        self.assertEqual(self.paths(), ["create", "plain", "plain"])
        self.assertEqual(self.logged, [("gemini_cache_create_failed", {"status": 400})])
        FakeGemini.create_status = 200
        self.now[0] += 301
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        self.assertEqual(self.paths()[3:], ["create", "cached"])

    def test_a_provider_outage_is_not_hidden_by_the_fallback(self):
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        FakeGemini.cached_status = 503
        with self.assertRaises(ProviderError):
            self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        self.assertEqual(self.paths(), ["create", "cached", "cached"])

    def test_caching_is_off_by_default(self):
        self.model.cache_ttl = 0
        self.model.generate(SYSTEM, CONTENTS, FUNCTIONS)
        self.assertEqual(self.paths(), ["plain"])


class CostTest(unittest.TestCase):
    def test_cached_input_bills_at_a_tenth_of_the_input_rate(self):
        plain = cost_usd({"promptTokenCount": 10_000, "candidatesTokenCount": 100})
        cached = cost_usd({"promptTokenCount": 10_000, "cachedContentTokenCount": 9_000, "candidatesTokenCount": 100})
        self.assertAlmostEqual(plain, 10_000 * 0.75e-6 + 100 * 3.75e-6)
        self.assertAlmostEqual(cached, 1_000 * 0.75e-6 + 9_000 * 0.075e-6 + 100 * 3.75e-6)


if __name__ == "__main__":
    unittest.main()
