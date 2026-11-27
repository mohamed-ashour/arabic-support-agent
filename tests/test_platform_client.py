import hashlib
import hmac
import json
import unittest
import urllib.error
from unittest.mock import patch

from agent.platform_client import PolicyCache, PlatformClient
from agent.tools import ACCOUNT_TOOLS, LOOKUPS, Customer


class Response:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return json.dumps(self.data).encode()


class PlatformClientTest(unittest.TestCase):
    def setUp(self):
        self.client = PlatformClient("https://example.com", "test-secret", "abc1234")

    def test_signed_quote_uses_exact_body_and_version(self):
        captured = []

        def send(request, timeout):
            captured.append((request, timeout))
            return Response({"outcome": "answered", "answer": "السعر النهائي الآن 240 ر.س", "checked_at": "now"})

        with patch("agent.platform_client.urllib.request.urlopen", side_effect=send):
            result = self.client.execute("course_offer", {"mode": "quote", "course": "دورة"})
        self.assertEqual(result["outcome"], "answered")
        request, timeout = captured[0]
        self.assertEqual(timeout, 3)
        self.assertEqual(request.get_header("X-agent-version"), "abc1234")
        body = request.data
        timestamp = request.get_header("X-agent-timestamp")
        payload = "\n".join(["POST", "/api/agent/v1/course-offer", timestamp, "abc1234", hashlib.sha256(body).hexdigest()])
        expected = hmac.new(b"test-secret", payload.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(request.get_header("X-agent-signature"), expected)

    def test_connection_failure_retries_once_but_http_failure_does_not(self):
        with patch("agent.platform_client.urllib.request.urlopen", side_effect=[
            urllib.error.URLError("disconnected"), Response({"outcome": "needs_selection", "answer": "اختر الدورة", "checked_at": "now"}),
        ]) as send:
            self.assertEqual(self.client.execute("course_offer", {"mode": "quote"})["outcome"], "needs_selection")
            self.assertEqual(send.call_count, 2)
        with patch("agent.platform_client.urllib.request.urlopen", side_effect=urllib.error.HTTPError(
            "https://example.com", 500, "error", {}, None,
        )) as send:
            self.assertEqual(self.client.execute("course_offer", {"mode": "browse"})["outcome"], "unavailable")
            self.assertEqual(send.call_count, 1)

    def test_policy_is_fetched_each_time_and_unpublished_entries_are_absent(self):
        with patch("agent.platform_client.urllib.request.urlopen", side_effect=[
            Response({"outcome": "answered", "entries": [{"id": 2, "title": "Refunds", "text": "سياسة معتمدة"}]}),
            Response({"outcome": "answered", "entries": []}),
        ]) as send:
            first = self.client.policies()
            second = self.client.policies()
        self.assertEqual(first[0].text, "سياسة معتمدة")
        self.assertEqual(first[0].policy_id, "2")
        self.assertEqual(second, [])
        self.assertEqual(send.call_count, 2)

    def test_policy_questions_and_exclusions_are_read_and_optional(self):
        with patch("agent.platform_client.urllib.request.urlopen", return_value=Response({"outcome": "answered", "entries": [
            {"id": 2, "title": "Refunds", "text": "سياسة", "questions": [" متى يرجع المبلغ؟ ", "", 5], "not_for": " طلب فعلي "},
            {"id": 3, "title": "Online", "text": "أونلاين"},
        ]})):
            refunds, online = self.client.policies()
        self.assertEqual(refunds.questions, ("متى يرجع المبلغ؟",))
        self.assertEqual(refunds.not_for, "طلب فعلي")
        self.assertEqual((online.questions, online.not_for), ((), ""))

    def test_course_schedule_forwards_the_token_unread_inside_the_signed_body(self):
        captured = []

        def send(request, timeout):
            captured.append(request)
            return Response({"outcome": "answered", "answer": "موعد بداية الدفعة 2026-10-12", "checked_at": "now",
                             "session": {"staff_session": True}, "choices": ["x"]})

        with patch("agent.platform_client.urllib.request.urlopen", side_effect=send):
            result = self.client.execute("course_schedule", {"seat": "الكبار"}, customer=Customer("opaque.token", "tfs_abc"))
        self.assertEqual(captured[0].full_url, "https://example.com/api/agent/v1/course-schedule")
        self.assertEqual(json.loads(captured[0].data),
                         {"seat": "الكبار", "customer_token": "opaque.token", "customer_contact": "tfs_abc"})
        self.assertEqual(result, {"outcome": "answered", "answer": "موعد بداية الدفعة 2026-10-12",
                                  "checked_at": "now", "session": {"staff_session": True}})

    def test_an_account_tool_without_a_token_or_an_unknown_tool_is_unavailable_without_a_call(self):
        with patch("agent.platform_client.urllib.request.urlopen") as send:
            self.assertEqual(self.client.execute("course_schedule", {})["outcome"], "unavailable")
            self.assertEqual(self.client.execute("attendance_record", {})["outcome"], "unavailable")
            self.assertEqual(self.client.execute("no_such_tool", {}, customer=Customer("t", "c"))["outcome"], "unavailable")
        send.assert_not_called()

    def test_every_lookup_reaches_its_own_endpoint_and_account_tools_carry_the_token(self):
        paths = {
            "course_offer": "course-offer", "course_schedule": "course-schedule",
            "enrollment_status": "enrollment-status", "gift_seat_status": "gift-seat-status",
            "placement_status": "placement-status", "attendance_record": "attendance-record",
            "certificate_status": "certificate-status", "recording_availability": "recording-availability",
            "invoice_retrieval": "invoice-retrieval",
        }
        self.assertEqual(set(paths), set(LOOKUPS))
        for name, suffix in paths.items():
            captured = []

            def send(request, timeout):
                captured.append(request)
                return Response({"outcome": "human_required", "answer": "يلزم زميل.", "checked_at": "now",
                                 "handoff_reason": "x", "actions": [{"label": "تعلمي", "path": "/student/my-learning"}],
                                 "choices": ["أ"], "student_id": 7})

            with patch("agent.platform_client.urllib.request.urlopen", side_effect=send):
                result = self.client.execute(name, {"seat": "الكبار"}, customer=Customer("opaque.token", "tfs_abc"))
            self.assertEqual(captured[0].full_url, "https://example.com/api/agent/v1/" + suffix)
            body = json.loads(captured[0].data)
            if name in ACCOUNT_TOOLS:
                self.assertEqual(body, {"seat": "الكبار", "customer_token": "opaque.token", "customer_contact": "tfs_abc"})
            else:
                self.assertNotIn("customer_token", body)
            # Only the outcome, answer, time, reason and a checked page link reach the turn.
            self.assertEqual(result, {"outcome": "human_required", "answer": "يلزم زميل.", "checked_at": "now",
                                      "handoff_reason": "x", "actions": [
                                          {"label": "تعلمي", "url": "https://example.com/student/my-learning"}]})

    def seam(self, extra):
        with patch("agent.platform_client.urllib.request.urlopen", return_value=Response(
                {"outcome": "human_required", "answer": "جواب", "checked_at": "now", **extra})):
            return self.client.execute("invoice_retrieval", {}, customer=Customer("t", "c"))

    def test_a_handoff_reason_is_kept_only_as_a_short_slug(self):
        self.assertEqual(self.seam({"handoff_reason": "duplicate_enrollment"})["handoff_reason"], "duplicate_enrollment")
        for bad in ["Duplicate", "two words", "x" * 41, 7, "رقم", "a-b", "_x"]:
            self.assertNotIn("handoff_reason", self.seam({"handoff_reason": bad}), bad)

    def test_a_page_action_becomes_a_link_on_the_platform_host_only_for_the_learning_page(self):
        good = {"label": "تعلمي", "path": "/student/my-learning"}
        self.assertEqual(self.seam({"actions": [good]})["actions"],
                         [{"label": "تعلمي", "url": "https://example.com/student/my-learning"}])
        for bad in [{"label": "تعلمي", "path": "https://evil.test/student/x"}, {"label": "تعلمي", "path": "//evil.test/student"},
                    {"label": "تعلمي", "path": "/student/invoice/123"}, {"label": "تعلمي", "path": "/student/x?id=a"},
                    {"label": "تعلمي", "path": "/admin/orders"}, {"label": "تعلمي", "path": "/student/../admin"},
                    {"label": "[x](https://evil.test)", "path": "/student/my-learning"}, {"label": "", "path": "/student/a"},
                    {"label": "ت" * 41, "path": "/student/a"}, {"path": "/student/a"}, "string"]:
            self.assertNotIn("actions", self.seam({"actions": [bad]}), bad)
        self.assertNotIn("actions", self.seam({"actions": "not a list"}))
        self.assertEqual(len(self.seam({"actions": [good] * 5})["actions"]), 2)
        self.assertEqual(self.seam({"actions": [{"label": "تعلمي", "path": "/my-learning"}]})["actions"],
                         [{"label": "تعلمي", "url": "https://example.com/my-learning"}])
        for other in ["/student/profile", "/my-learning/x", "/admin/my-learning"]:
            self.assertNotIn("actions", self.seam({"actions": [{"label": "تعلمي", "path": other}]}), other)

    def test_a_malformed_session_verdict_is_dropped(self):
        with patch("agent.platform_client.urllib.request.urlopen", return_value=Response(
                {"outcome": "answered", "answer": "جواب", "checked_at": "now", "session": {"staff_session": "yes"}})):
            result = self.client.execute("course_schedule", {}, customer=Customer("t", "c"))
        self.assertNotIn("session", result)


class PolicyCacheTest(unittest.TestCase):
    def setUp(self):
        self.now = [0.0]
        self.fetches = 0
        self.fail = False

        def fetch():
            self.fetches += 1
            if self.fail:
                raise RuntimeError("policy_unavailable")
            return [f"list {self.fetches}"]
        self.cache = PolicyCache(fetch, ttl=60, clock=lambda: self.now[0])

    def test_the_list_is_fetched_once_a_minute(self):
        self.assertEqual(self.cache(), ["list 1"])
        self.now[0] = 59
        self.assertEqual(self.cache(), ["list 1"])
        self.now[0] = 60
        self.assertEqual(self.cache(), ["list 2"])
        self.assertEqual(self.fetches, 2)

    def test_a_failed_fetch_raises_and_a_stale_list_is_never_served(self):
        self.cache()
        self.now[0], self.fail = 61, True
        with self.assertRaises(RuntimeError):
            self.cache()
        with self.assertRaises(RuntimeError):
            self.cache()  # retried on the next turn, not remembered
        self.fail = False
        self.assertEqual(self.cache(), ["list 4"])


if __name__ == "__main__":
    unittest.main()
