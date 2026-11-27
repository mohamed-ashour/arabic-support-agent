import json
import unittest
from datetime import datetime, timedelta, timezone

from agent.telemetry import Monitor, Observation
from agent.turn import TurnResult
from tests.test_guard import BrokenStore, MemoryStore

SAUDI = timezone(timedelta(hours=3))


class Clock:
    def __init__(self, when):
        self.now = when.timestamp()

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def reply(tools=(), seconds=3.0, usage=None):
    return TurnResult("reply", "جواب", "draft", seconds=seconds, model_calls=1 + bool(tools),
                      usage=usage or {"promptTokenCount": 2000, "candidatesTokenCount": 100},
                      tool_calls=[{"call_id": f"t{i}", "name": n, "outcome": o, "args": {"course": "x"}}
                                  for i, (n, o) in enumerate(tools, 1)])


def handoff(reason, source="model", **kw):
    return TurnResult("handoff", "نص", "human", handoff_reason=reason, handoff_source=source,
                      model_calls=kw.pop("model_calls", 1), seconds=kw.pop("seconds", 2.0), **kw)


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.emitted = []
        self.clock = Clock(datetime(2026, 9, 23, 10, 0, tzinfo=SAUDI))
        self.monitor = Monitor(self.store, self.emitted.append, version="abc1234", clock=self.clock)

    def observe(self, outcome, result=None, attachments=(), conversation_id=7):
        self.monitor.observe(Observation(conversation_id, 100, outcome, result, list(attachments)))

    def events(self, name):
        return [e for e in self.emitted if e.get("event") == name]

    def test_the_turn_trace_is_minimal_and_carries_no_customer_content(self):
        result = handoff("missing_capability", staff_summary="رقمه 0551234567 ويبي يغير الموعد",
                         problems=["provider_failure: 503 for phone 966551234567"],
                         capability="change class time for 0551234567", model_text="نص من النموذج",
                         tool_calls=[{"call_id": "t1", "name": "enrollment_status", "outcome": "answered",
                                      "args": {"phone": "0551234567"}}])
        self.observe("handoff", result, attachments=["image"])
        trace = self.events("turn")[0]
        self.assertEqual(trace["version"], "abc1234")
        self.assertEqual(trace["tools"], [{"name": "enrollment_status", "outcome": "answered"}])
        self.assertEqual(trace["attachments"], ["image"])
        flat = json.dumps(trace, ensure_ascii=False)
        for secret in ("0551234567", "966551234567", "يغير الموعد", "نص من النموذج"):
            self.assertNotIn(secret, flat)

    def test_a_failure_rate_over_the_threshold_alerts_once_per_cooldown(self):
        for _ in range(6):
            self.observe("draft", reply())  # one model call each
        self.assertEqual(self.events("alert"), [])
        for _ in range(4):  # a model call and a failed tool call each: 2 of 10 calls failed after the second
            self.observe("handoff", handoff("failed_lookup", "forced_tool", tool_calls=[
                {"call_id": "t1", "name": "enrollment_status", "outcome": "unavailable"}]))
        alerts = self.events("alert")
        self.assertEqual([a["kind"] for a in alerts], ["failure_rate"])
        self.assertEqual(alerts[0]["severity"], "ALERT")
        self.observe("error")
        self.assertEqual(len(self.events("alert")), 1)
        self.clock.advance(2 * 3600)
        for _ in range(10):
            self.observe("handoff", handoff("failed_lookup", "provider_failure", model_calls=0))
        self.assertEqual(len(self.events("alert")), 2)

    def test_too_few_calls_never_alert(self):
        for _ in range(3):
            self.observe("error")
        self.assertEqual(self.events("alert"), [])

    def test_the_daily_digest_reports_the_day(self):
        for seconds in (1.2, 2.5, 3.1, 4.0, 14.2):
            self.observe("draft", reply([("course_offer", "answered")], seconds=seconds))
        self.observe("handoff", handoff("payment_dispute", tool_calls=[
            {"call_id": "t1", "name": "enrollment_status", "outcome": "unavailable"}]))
        self.observe("handoff", handoff("missing_capability", capability="Change class time"))
        self.observe("handoff", handoff("missing_capability", "guard", problems=["attachment:audio"],
                                        model_calls=0, seconds=0.0), attachments=["audio"])
        self.observe("ignored:private")
        self.clock.advance(22 * 3600)  # 08:00 the next day, Saudi time
        self.monitor.maybe_send_digest()
        digest, = self.events("daily_digest")
        self.assertEqual(digest["day"], "2026-09-23")
        self.assertEqual(digest["messages"], "8")
        # 5 drafts x (2 model + 1 tool) + payment (1 model + 1 failed tool) + capability (1 model)
        self.assertEqual(digest["failure_rate"], "5.6% (1 of 18 calls)")
        self.assertEqual(digest["p95_seconds"], "14.5")
        self.assertEqual(digest["spend_usd"], "0.0094")  # 5 x (2000 x 0.75e-6 + 100 x 3.75e-6)
        self.assertEqual(digest["handoffs"], "missing_capability 2, payment_dispute 1")
        self.assertEqual(digest["missing_capabilities"], "attachment:audio 1, change class time 1")
        self.assertEqual(digest["versions"], "abc1234: course_offer 5, enrollment_status 1")
        self.assertIn("draft 5", digest["outcomes"])
        self.monitor.maybe_send_digest()
        self.assertEqual(len(self.events("daily_digest")), 1)

    def test_a_handoff_whose_routing_failed_still_counts_its_reason(self):
        self.observe("routing_failed", handoff("payment_dispute"))
        self.clock.advance(22 * 3600)
        self.monitor.maybe_send_digest()
        self.assertEqual(self.events("daily_digest")[0]["handoffs"], "payment_dispute 1")

    def test_the_capability_phrase_keeps_only_plain_english_words(self):
        self.observe("handoff", handoff("missing_capability", capability="Refund for محمد, call 0551234567!"))
        self.observe("handoff", handoff("missing_capability", capability="أبغى أغير الموعد"))
        self.assertEqual(self.events("turn")[0]["capability"], "refund for call")
        self.clock.advance(22 * 3600)
        self.monitor.maybe_send_digest()
        self.assertEqual(self.events("daily_digest")[0]["missing_capabilities"], "refund for call 1, unspecified 1")

    def test_no_digest_before_seven_in_the_morning(self):
        self.clock.advance(20 * 3600)  # 06:00 the next day
        self.monitor.maybe_send_digest()
        self.assertEqual(self.events("daily_digest"), [])

    def test_a_broken_store_never_breaks_a_turn(self):
        monitor = Monitor(BrokenStore(), self.emitted.append, version="abc1234", clock=self.clock)
        monitor.observe(Observation(7, 100, "draft", reply(), []))
        monitor.maybe_send_digest()
        self.assertEqual(len(self.events("turn")), 1)


if __name__ == "__main__":
    unittest.main()
