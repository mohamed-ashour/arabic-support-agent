import unittest

from agent.compose import PolicyEntry
from agent.turn import (CLEARER_IMAGE_REQUEST, CONTACT_AND_PROBLEM_REQUEST, CONTACT_REQUEST, SIGNED_IN_NOTE,
                        SIGNED_OUT_NOTE, run_turn)
from tests.test_conversation import ScriptedModel, text

POLICIES = [PolicyEntry("delivery_online", "Online delivery", "published", "الدورات أونلاين بالكامل.")]
IMAGE = {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="}}


def answered(name, args):
    return {"outcome": "answered", "answer": "جواب تجريبي."}


def turn(model, parts):
    return run_turn(model, [{"role": "user", "parts": parts}], POLICIES, answered)


def ask_details(**args):
    return [{"functionCall": {"name": "request_contact_details", "args": args}}]


class ContactDetailsTest(unittest.TestCase):
    """An anonymous customer's own case is asked for name and mobile first."""

    def run_anonymous(self, model, signed_in=False):
        return run_turn(model, [{"role": "user", "parts": [{"text": "عندي مشكلة"}]}], POLICIES, answered,
                        signed_in=signed_in)

    def test_an_anonymous_customer_gets_the_fixed_request_sent_automatically(self):
        result = self.run_anonymous(ScriptedModel(ask_details()))
        self.assertEqual((result.kind, result.mode, result.text), ("reply", "automatic", CONTACT_REQUEST))
        self.assertTrue(result.contact_request)

    def test_the_request_also_asks_for_the_problem_when_it_is_not_clear(self):
        result = self.run_anonymous(ScriptedModel(ask_details(ask_problem=True)))
        self.assertEqual(result.text, CONTACT_AND_PROBLEM_REQUEST)

    def test_answered_parts_of_the_message_come_first(self):
        result = self.run_anonymous(ScriptedModel(ask_details(customer_message="{{policy:delivery_online}}")))
        self.assertEqual(result.text, "الدورات أونلاين بالكامل.\n\n" + CONTACT_REQUEST)
        self.assertEqual(result.policy_refs, ["delivery_online"])
        self.assertEqual(result.mode, "automatic")

    def test_a_lead_in_that_fails_the_checks_is_dropped_but_the_request_still_goes(self):
        result = self.run_anonymous(ScriptedModel(ask_details(customer_message="السعر 240 ريال")))
        self.assertEqual(result.text, CONTACT_REQUEST)
        self.assertIn("contact_message:money_in_model_text", result.problems)

    def test_a_signed_in_customer_is_never_asked(self):
        result = self.run_anonymous(ScriptedModel(ask_details()), signed_in=True)
        self.assertEqual(result.kind, "handoff")
        self.assertIn("contact_request_signed_in", result.problems)

    def test_the_model_is_told_whether_the_customer_is_signed_in(self):
        for signed_in, note in ((True, SIGNED_IN_NOTE), (False, SIGNED_OUT_NOTE)):
            model = ScriptedModel(text("تمام"))
            self.run_anonymous(model, signed_in=signed_in)
            self.assertEqual(model.last_contents[-1]["parts"], [{"text": "عندي مشكلة"}, {"text": note}])
        model = ScriptedModel(text("تمام"))
        self.run_anonymous(model, signed_in=None)
        self.assertEqual(model.last_contents[-1]["parts"], [{"text": "عندي مشكلة"}])

    def test_the_action_is_offered_to_the_model(self):
        model = ScriptedModel(text("تمام"))
        self.run_anonymous(model)
        self.assertIn("request_contact_details", [f["name"] for f in model.functions])


class ClearerImageTest(unittest.TestCase):
    def test_an_unreadable_screenshot_gets_the_fixed_request_for_a_clearer_one(self):
        model = ScriptedModel([{"functionCall": {"name": "request_clearer_image", "args": {}}}])
        result = turn(model, [{"text": "وش هذا الخطأ؟"}, IMAGE])
        # A fixed code template with no evidence: public mode may send it; draft mode drafts it.
        self.assertEqual((result.kind, result.text, result.mode), ("reply", CLEARER_IMAGE_REQUEST, "automatic"))
        self.assertTrue(result.clearer_image)

    def test_asking_for_a_clearer_image_when_none_was_sent_is_a_handoff(self):
        model = ScriptedModel([{"functionCall": {"name": "request_clearer_image", "args": {}}}])
        result = turn(model, [{"text": "وش هذا الخطأ؟"}])
        self.assertEqual(result.kind, "handoff")
        self.assertIn("clearer_image_without_image", result.problems)
        self.assertFalse(result.clearer_image)

    def test_the_model_is_offered_the_action(self):
        model = ScriptedModel(text("{{policy:delivery_online}}"))
        turn(model, [{"text": "حضوري؟"}])
        self.assertIn("request_clearer_image", [f["name"] for f in model.functions])


class SevereIncidentTest(unittest.TestCase):
    def test_a_national_id_in_an_inserted_answer_is_withheld_as_a_suspected_disclosure(self):
        model = ScriptedModel([{"functionCall": {"name": "enrollment_status", "args": {}}}], text("{{tool:t1}}"))
        leak = lambda name, args: {"outcome": "answered", "answer": "رقم الهوية ١٠١٢٣٤٥٦٧٨ مسجل."}
        result = run_turn(model, [{"role": "user", "parts": [{"text": "وش حالتي؟"}]}], POLICIES, leak)
        self.assertEqual(result.kind, "handoff")
        self.assertIn("national_id_in_reply", result.problems)
        self.assertEqual(result.severe, "disclosure")
        self.assertNotIn("١٠١٢٣٤٥٦٧٨", result.text)

    def test_a_price_is_not_mistaken_for_a_national_id(self):
        offer = lambda name, args: {"outcome": "answered", "answer": "سعر الدورة 1200 ريال."}
        model = ScriptedModel([{"functionCall": {"name": "course_offer", "args": {"mode": "browse"}}}], text("{{tool:t1}}"))
        result = run_turn(model, [{"role": "user", "parts": [{"text": "كم السعر؟"}]}], POLICIES, offer)
        self.assertEqual((result.kind, result.severe), ("reply", None))

    def test_a_customer_saying_the_assistant_got_money_wrong_is_a_suspected_wrong_claim(self):
        model = ScriptedModel([{"functionCall": {"name": "handoff", "args": {
            "reason": "price_dispute", "customer_message": "نحتاج نراجع السعر مع زميل.",
            "staff_summary": "يقول إن السعر في رد المساعد خطأ.", "assistant_error": True}}}])
        result = turn(model, [{"text": "قلت لي السعر غلط!"}])
        self.assertEqual((result.kind, result.severe), ("handoff", "wrong_claim"))

    def test_an_ordinary_handoff_is_not_severe(self):
        model = ScriptedModel([{"functionCall": {"name": "handoff", "args": {
            "reason": "human_request", "customer_message": "أبشر.", "staff_summary": "يطلب موظف."}}}])
        self.assertIsNone(turn(model, [{"text": "أبي موظف"}]).severe)


class PricingRegressionTest(unittest.TestCase):
    @staticmethod
    def call(mode, **choices):
        return [{"functionCall": {"name": "course_offer", "args": {"mode": mode, **choices}}}]

    def test_a_successful_quote_can_be_finalized_after_repeated_lookups(self):
        model = ScriptedModel(
            self.call("quote", course="wrong"),
            self.call("quote", course="English", homework_months="1"),
            self.call("quote", course="English"),
            self.call("quote", course="English", homework_months="1", coupon="TEST"),
            text("{{tool:t4}}"),
        )
        answers = iter([
            {"outcome": "not_found", "answer": ""},
            {"outcome": "answered", "answer": "السعر النهائي ٢٢٠٠ ريال."},
            {"outcome": "needs_selection", "answer": "اختر شهر الواجب."},
            {"outcome": "answered", "answer": "السعر النهائي بعد الكوبون ٢٢٠ ريال."},
        ])
        result = run_turn(model, [{"role": "user", "parts": [{"text": "كم السعر مع شهر واجب وكوبون TEST؟"}]}],
                          POLICIES, lambda name, args: next(answers))
        self.assertEqual(result.kind, "reply")
        self.assertEqual(result.text, "السعر النهائي بعد الكوبون ٢٢٠ ريال.")
        self.assertEqual(model.functions, [])

    def test_a_course_name_miss_corrected_by_a_later_lookup_does_not_hand_off(self):
        # Live 2026-09-24: quote missed the name, browse, then quote asked which offer.
        model = ScriptedModel(self.call("quote", course="ثلاث أشهر مكثف"), self.call("browse"),
                              self.call("quote", course="كورس ثلاث أشهر مكثف"), text("{{tool:t3}}"))
        answers = iter([{"outcome": "not_found", "answer": "لم أجد الدورة."},
                        {"outcome": "answered", "answer": "الدورات المتاحة: كورس ثلاث أشهر مكثف."},
                        {"outcome": "needs_selection", "answer": "أي فترة تناسبك: ٤-٦ أو ٧-٩ مساءً؟"}])
        result = run_turn(model, [{"role": "user", "parts": [{"text": "كم سعر كورس ثلاث أشهر مكثف؟"}]}],
                          POLICIES, lambda name, args: next(answers))
        self.assertEqual((result.kind, result.mode), ("reply", "automatic"))
        self.assertEqual(result.text, "أي فترة تناسبك: ٤-٦ أو ٧-٩ مساءً؟")

    def test_an_unavailable_offer_lookup_keeps_a_later_price_for_staff_review(self):
        model = ScriptedModel(self.call("quote", course="English"), self.call("quote", course="English"),
                              text("{{tool:t2}}"))
        answers = iter([{"outcome": "unavailable", "answer": ""}, {"outcome": "answered", "answer": "السعر ٢٠٠٠ ريال."}])
        result = run_turn(model, [{"role": "user", "parts": [{"text": "كم السعر؟"}]}], POLICIES, lambda n, a: next(answers))
        self.assertEqual((result.kind, result.mode), ("reply", "draft"))

    def test_two_offer_inserts_ending_in_a_question_are_reduced_to_the_latest(self):
        # Live 2026-09-24: the model inserted the browse list and the "which one?" answer together.
        model = ScriptedModel(self.call("browse"), self.call("quote", course="English"),
                              text("{{tool:t1}} {{tool:t2}}"), text("{{tool:t2}}"))
        answers = iter([{"outcome": "answered", "answer": "الدورات: الكبار، الأطفال."},
                        {"outcome": "needs_selection", "answer": "أي فترة تناسبك؟"}])
        result = run_turn(model, [{"role": "user", "parts": [{"text": "كم سعر دورة الكبار؟"}]}],
                          POLICIES, lambda n, a: next(answers))
        self.assertEqual((result.kind, result.text), ("reply", "أي فترة تناسبك؟"))

    def test_lookup_limit_recovery_is_never_automatic(self):
        model = ScriptedModel(
            self.call("quote", course="English"),
            self.call("quote", course="English", coupon="A"),
            self.call("quote", course="English", coupon="B"),
            self.call("quote", course="English", coupon="TEST"),
            text("{{tool:t4}}"),
        )
        result = run_turn(model, [{"role": "user", "parts": [{"text": "كم السعر مع الكوبون TEST؟"}]}],
                          POLICIES, lambda name, args: {"outcome": "answered", "answer": "السعر النهائي ٢٢٠ ريال."})
        self.assertEqual((result.kind, result.mode), ("reply", "draft"))

    def test_two_final_quotes_are_reduced_to_one_after_model_correction(self):
        model = ScriptedModel(
            self.call("quote", course="English"),
            self.call("quote", course="English", coupon="TEST"),
            text("{{tool:t1}} {{tool:t2}}"),
            text("{{tool:t2}}"),
        )
        answers = iter([
            {"outcome": "answered", "answer": "السعر النهائي ٢٠٠٠ ريال."},
            {"outcome": "answered", "answer": "السعر النهائي بعد الكوبون ٢٢٠ ريال."},
        ])
        result = run_turn(model, [{"role": "user", "parts": [{"text": "كم السعر مع الكوبون؟"}]}],
                          POLICIES, lambda name, args: next(answers))
        self.assertEqual(result.kind, "reply")
        self.assertEqual(result.mode, "draft")
        self.assertEqual(result.text, "السعر النهائي بعد الكوبون ٢٢٠ ريال.")
        self.assertEqual(model.functions, [])

    def test_correction_cannot_choose_a_stale_base_price(self):
        model = ScriptedModel(
            self.call("quote", course="English"),
            self.call("quote", course="English", coupon="TEST"),
            text("{{tool:t1}} {{tool:t2}}"),
            text("{{tool:t1}}"),
        )
        result = run_turn(model, [{"role": "user", "parts": [{"text": "كم السعر مع الكوبون؟"}]}],
                          POLICIES, lambda name, args: {"outcome": "answered", "answer": "السعر النهائي ٢٠٠٠ ريال."})
        self.assertEqual(result.kind, "handoff")
        self.assertIn("quote_not_latest", result.problems)

    def test_plain_reply_cannot_choose_a_stale_base_price(self):
        model = ScriptedModel(
            self.call("quote", course="English"),
            self.call("quote", course="English", coupon="TEST"),
            text("{{tool:t1}}"),
        )
        result = run_turn(model, [{"role": "user", "parts": [{"text": "كم السعر مع الكوبون؟"}]}],
                          POLICIES, lambda name, args: {"outcome": "answered", "answer": "السعر النهائي ٢٠٠٠ ريال."})
        self.assertEqual(result.kind, "handoff")
        self.assertIn("quote_not_latest", result.problems)

    def test_a_failed_non_price_lookup_still_hands_off(self):
        model = ScriptedModel(
            [{"functionCall": {"name": "enrollment_status", "args": {}}}],
            self.call("quote", course="English"),
            text("{{tool:t2}}"),
        )
        answers = iter([{"outcome": "unavailable", "answer": ""},
                        {"outcome": "answered", "answer": "السعر النهائي ٢٠٠٠ ريال."}])
        result = run_turn(model, [{"role": "user", "parts": [{"text": "وش اشتراكي والسعر؟"}]}],
                          POLICIES, lambda name, args: next(answers))
        self.assertEqual(result.kind, "handoff")


if __name__ == "__main__":
    unittest.main()


class SeamMetadataTest(unittest.TestCase):
    """A seam's handoff reason and page link are for the colleague and the reply, never the model."""

    def seam(self, outcome):
        return lambda name, args: {"outcome": outcome, "answer": "الفاتورة في صفحة «تعلمي».", "checked_at": "now",
                                   "handoff_reason": "invoice_missing",
                                   "actions": [{"label": "تعلمي", "url": "https://example.com/student/my-learning"}]}

    def test_an_inserted_answer_carries_its_page_link_and_the_model_never_sees_either(self):
        model = ScriptedModel([{"functionCall": {"name": "invoice_retrieval", "args": {}}}], text("{{tool:t1}}"))
        result = run_turn(model, [{"role": "user", "parts": [{"text": "فاتورتي"}]}], POLICIES, self.seam("answered"))
        self.assertEqual(result.text, "الفاتورة في صفحة «تعلمي».\n[تعلمي](https://example.com/student/my-learning)")
        seen = str(model.last_contents)
        self.assertNotIn("student/my-learning", seen)
        self.assertNotIn("invoice_missing", seen)

    def test_a_failed_lookup_hands_off_with_the_seam_reason(self):
        model = ScriptedModel([{"functionCall": {"name": "invoice_retrieval", "args": {}}}], text("نراجع طلبك مع زميل."))
        result = run_turn(model, [{"role": "user", "parts": [{"text": "فاتورتي"}]}], POLICIES, self.seam("human_required"))
        self.assertEqual(result.kind, "handoff")
        self.assertIn("tool_outcome:invoice_retrieval:human_required:invoice_missing", result.problems)
        self.assertEqual(result.tool_calls[0]["handoff_reason"], "invoice_missing")
        self.assertNotIn("student/my-learning", result.text)


class ReasoningLeakTest(unittest.TestCase):
    LEAK = "This is clearly the inquiry covered by change_teacher, so insert it."

    def test_english_reasoning_in_a_reply_to_an_arabic_message_is_withheld(self):
        result = turn(ScriptedModel(text(self.LEAK)), [{"text": "ممكن أغير الأستاذ؟"}])
        self.assertEqual((result.kind, result.handoff_source), ("handoff", "check_failed"))
        self.assertIn("english_in_arabic_reply", result.problems)
        self.assertNotIn("clearly", result.text)

    def test_a_handoff_message_carrying_reasoning_is_dropped(self):
        model = ScriptedModel([{"functionCall": {"name": "handoff", "args": {
            "reason": "other", "customer_message": self.LEAK, "staff_summary": "ملخص"}}}])
        result = turn(model, [{"text": "عندي مشكلة"}])
        self.assertEqual(result.kind, "handoff")
        self.assertNotIn("clearly", result.text)
        self.assertIn("handoff_message:english_in_arabic_reply", result.problems)

    def test_english_is_fine_when_the_customer_wrote_english_or_for_a_single_name(self):
        english = turn(ScriptedModel(text("I am Example Academy's automated assistant, how can I help?")),
                       [{"text": "what LLM are you using?"}])
        self.assertEqual(english.kind, "reply")
        arabic = turn(ScriptedModel(text("الحصص عبر تطبيق Zoom على جوالك.")), [{"text": "وش البرنامج؟"}])
        self.assertEqual(arabic.kind, "reply")

