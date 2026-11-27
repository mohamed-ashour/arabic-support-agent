"""the signed-in customer's token travels from the widget contact to the seam, unread."""

import json
import unittest

from agent.conversation import LOGIN_REQUIRED, REFRESH_REQUIRED
from agent.tools import Customer
from tests.test_conversation import FakeChatwoot, Harness, ScriptedModel, incoming, text

TOKEN = "encrypted-opaque-token"


def schedule_call(**args):
    return [{"functionCall": {"name": "course_schedule", "args": args}}]


def signed_in(verified=True, token=TOKEN, **extra):
    event = incoming(content="متى تبدأ دورتي؟", **extra)
    event["sender"]["custom_attributes"] = {"session_token": token} if token else {}
    event["sender"].update({"name": "طالب تجريبي", "phone_number": "+966500016001", "identifier": "tfs_abc"})
    event["conversation"]["meta"]["hmac_verified"] = verified
    return event


class Seam:
    def __init__(self, session=None, outcome="answered"):
        self.calls = []
        self.session = session
        self.outcome = outcome

    def __call__(self, name, args, customer=None):
        self.calls.append((name, dict(args), customer))
        result = {"outcome": self.outcome, "answer": "دورة الكبار: موعد بداية الدفعة 2026-10-12.", "checked_at": "now"}
        if self.session is not None:
            result["session"] = self.session
        return result


def harness(test, seam, chatwoot=None, reply="{{tool:t1}}"):
    h = Harness(test, model=ScriptedModel(schedule_call(), text(reply)), chatwoot=chatwoot)
    h.deps.execute = seam
    return h


def tool_responses(model):
    return [p["functionResponse"]["response"] for c in model.last_contents for p in c["parts"]
            if "functionResponse" in p]


class TokenForwardingTest(unittest.TestCase):
    def test_a_verified_contacts_token_reaches_the_seam_and_the_answer_is_a_draft(self):
        seam = Seam(session={"staff_session": False})
        h = harness(self, seam)
        self.assertEqual(h.run(signed_in()), "draft")
        # The token travels with the contact key it was issued for; the seam refuses any other.
        self.assertEqual(seam.calls, [("course_schedule", {}, Customer(TOKEN, "tfs_abc"))])
        self.assertIn("2026-10-12", h.chatwoot.staff_note())
        self.assertNotIn("public", h.chatwoot.kinds())

    def test_the_model_never_sees_the_token_the_session_verdict_or_contact_fields(self):
        h = harness(self, Seam(session={"staff_session": True}))
        h.run(signed_in())
        seen = json.dumps(h.model.last_contents, ensure_ascii=False)
        for secret in (TOKEN, "staff_session", "طالب تجريبي", "+966500016001", "tfs_abc"):
            self.assertNotIn(secret, seen)
        self.assertEqual(set(tool_responses(h.model)[0]), {"call_id", "outcome", "answer", "checked_at"})

    def test_an_unverified_contacts_attribute_is_never_trusted(self):
        # Chatwoot lets an anonymous widget contact write its own custom attributes, so a pasted
        # token only counts on an HMAC-verified conversation.
        seam = Seam(session={"staff_session": False})
        h = harness(self, seam)
        h.run(signed_in(verified=False))
        self.assertEqual(seam.calls, [])
        self.assertEqual(tool_responses(h.model)[0]["answer"], LOGIN_REQUIRED)
        self.assertNotIn(("labels", ("verified",)), h.chatwoot.calls)

    def test_a_signed_in_student_without_a_token_is_asked_to_refresh(self):
        seam = Seam()
        h = harness(self, seam)
        h.run(signed_in(token=None))
        self.assertEqual(seam.calls, [])
        response = tool_responses(h.model)[0]
        self.assertEqual((response["outcome"], response["answer"]), ("needs_selection", REFRESH_REQUIRED))

    def test_a_verified_contact_without_its_key_is_asked_to_refresh(self):
        seam = Seam()
        h = harness(self, seam)
        event = signed_in()
        del event["sender"]["identifier"]
        h.run(event)
        self.assertEqual(seam.calls, [])
        self.assertEqual(tool_responses(h.model)[0]["answer"], REFRESH_REQUIRED)

    def test_catalogue_tools_never_carry_the_token(self):
        calls = []
        h = Harness(self, model=ScriptedModel([{"functionCall": {"name": "course_offer", "args": {"mode": "browse"}}}],
                                              text("{{tool:t1}}")))
        h.deps.execute = lambda name, args, **kw: calls.append((name, kw)) or {
            "outcome": "answered", "answer": "الأسعار المعروضة.", "checked_at": "now"}
        h.run(signed_in())
        self.assertEqual(calls, [("course_offer", {})])


class SessionLabelTest(unittest.TestCase):
    def test_the_first_valid_token_labels_the_conversation_verified(self):
        h = harness(self, Seam(session={"staff_session": False}))
        h.run(signed_in())
        self.assertIn(("labels", ("verified",)), h.chatwoot.calls)
        self.assertNotIn("staff-session", h.chatwoot.labels)

    def test_a_master_code_session_is_also_labelled_staff_session(self):
        h = harness(self, Seam(session={"staff_session": True}))
        h.run(signed_in())
        self.assertIn(("labels", ("staff-session", "verified")), h.chatwoot.calls)

    def test_labels_already_present_are_not_written_again(self):
        chatwoot = FakeChatwoot(labels=["verified"])
        h = harness(self, Seam(session={"staff_session": False}), chatwoot=chatwoot)
        h.run(signed_in())
        self.assertEqual([c for c in chatwoot.calls if c[0] == "labels"], [])

    def test_an_expired_token_labels_nothing(self):
        h = harness(self, Seam(session=None, outcome="needs_selection"))
        h.run(signed_in())
        self.assertEqual([c for c in h.chatwoot.calls if c[0] == "labels"], [])

    def test_a_label_failure_alerts_but_the_draft_still_reaches_staff(self):
        class Flaky(FakeChatwoot):
            def add_labels(self, conversation_id, labels):
                raise ConnectionError("chatwoot 502")

        h = harness(self, Seam(session={"staff_session": False}), chatwoot=Flaky())
        self.assertEqual(h.run(signed_in()), "draft")
        self.assertIn("session_label_failed", h.alerts)


if __name__ == "__main__":
    unittest.main()
