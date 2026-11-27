import unittest

from agent.compose import PolicyEntry, ToolResult, compose, route_mode

POLICIES = {
    "delivery_online": PolicyEntry("delivery_online", "Online delivery", "published", "الدورات أونلاين بالكامل."),
    "refund_terms": PolicyEntry("refund_terms", "Refund terms", "published", "شروط الاسترداد: خلال ٧ أيام."),
    "teacher_gender": PolicyEntry("teacher_gender", "Teacher gender", "unresolved", ""),
}
QUOTE = ToolResult("t1", "course_offer", "answered", "السعر النهائي الآن: ٢٤٠ ر.س شامل الضريبة.", {"mode": "quote"})
PENDING = ToolResult("t2", "enrollment_status", "human_required", "الطلب معلق.")


class ComposeTest(unittest.TestCase):
    def test_placeholders_are_replaced_verbatim(self):
        r = compose("أكيد. {{tool:t1}}", {"t1": QUOTE}, POLICIES)
        self.assertTrue(r.ok, r.problems)
        self.assertEqual(r.composed, "أكيد. السعر النهائي الآن: ٢٤٠ ر.س شامل الضريبة.")

    def test_amount_in_model_text_is_withheld(self):
        for text in ["السعر ٢٤٠ ريال", "بـ 240 SAR", "خصم ٢٠٪", "المبلغ حوالي ٣٠٠٠", "تقدر تدفع 99 ر.س"]:
            r = compose(text, {}, POLICIES)
            self.assertFalse(r.ok, text)

    def test_arabic_indic_digits_are_folded_before_checking(self):
        self.assertIn("number_in_model_text", compose("اتصل على ٠٥٠١٢٣٤٥٦٧", {}, POLICIES).problems)

    def test_single_digit_is_allowed(self):
        self.assertTrue(compose("تقصد المستوى ١ ولا ٢؟", {}, POLICIES).ok)

    def test_numbers_inside_evidence_are_fine(self):
        self.assertTrue(compose("{{policy:refund_terms}}", {}, POLICIES).ok)

    def test_accreditation_term_is_withheld(self):
        self.assertIn("accreditation_term_in_model_text", compose("الشهادة معتمدة", {}, POLICIES).problems)

    def test_transfer_claim_is_withheld(self):
        self.assertIn("transfer_claim_in_model_text", compose("تم تحويل طلبك", {}, POLICIES).problems)
        self.assertIn("transfer_claim_in_model_text", compose("سأقوم بتحويل استفسارك", {}, POLICIES).problems)

    def test_unpublished_policy_is_refused(self):
        self.assertIn("policy_ref_not_published:teacher_gender", compose("{{policy:teacher_gender}}", {}, POLICIES).problems)

    def test_unknown_or_failed_tool_is_refused(self):
        self.assertFalse(compose("{{tool:t9}}", {}, POLICIES).ok)
        self.assertIn("tool_ref_not_insertable:t2:human_required", compose("{{tool:t2}}", {"t2": PENDING}, POLICIES).problems)

    def test_malformed_placeholder_is_refused(self):
        self.assertIn("malformed_placeholder", compose("{{tool t1}}", {"t1": QUOTE}, POLICIES).problems)

    def test_routing(self):
        general = compose("{{policy:delivery_online}} {{tool:t1}}", {"t1": QUOTE}, POLICIES)
        self.assertEqual(route_mode({"t1": QUOTE}, general), "automatic")
        published = compose("{{policy:refund_terms}}", {}, POLICIES)
        self.assertEqual(route_mode({}, published), "automatic")
        account = ToolResult("t3", "course_schedule", "answered", "تبدأ الأحد.")
        r = compose("{{tool:t3}}", {"t3": account}, POLICIES)
        self.assertEqual(route_mode({"t3": account}, r), "draft")
        # A short reply with no facts (a greeting, a clarifying question) may go out on its own;
        # the own-words checks above still apply to it.
        freeform = compose("أكيد، أقدر أساعدك.", {}, POLICIES)
        self.assertEqual(route_mode({}, freeform), "automatic")
        long_freeform = compose("أكيد، " * 80, {}, POLICIES)
        self.assertEqual(route_mode({}, long_freeform), "draft")
        browse = ToolResult("t1", "course_offer", "answered", "لدينا دورات للكبار والأطفال.")
        self.assertEqual(route_mode({"t1": browse}, compose("أي دورة تقصد؟", {"t1": browse}, POLICIES)), "automatic")
        self.assertEqual(route_mode({"t3": account}, compose("أي دورة تقصد؟", {"t3": account}, POLICIES)), "draft")

    def test_account_tools_can_be_opened_for_automatic_sending_one_by_one(self):
        schedule = ToolResult("t1", "course_schedule", "answered", "تبدأ الدفعة يوم الأحد.")
        invoice = ToolResult("t2", "invoice_retrieval", "answered", "الفاتورة في صفحة تعلمي.")
        r = compose("{{tool:t1}}", {"t1": schedule}, POLICIES)
        self.assertEqual(route_mode({"t1": schedule}, r), "draft")
        self.assertEqual(route_mode({"t1": schedule}, r, frozenset({"course_schedule"})), "automatic")
        both = {"t1": schedule, "t2": invoice}
        r2 = compose("{{tool:t1}} {{tool:t2}}", both, POLICIES)
        self.assertEqual(route_mode(both, r2, frozenset({"course_schedule"})), "draft")

    def test_an_adopted_policy_is_not_an_accreditation_claim(self):
        for ok in ["حسب السياسة المعتمدة: {{policy:refund_terms}}", "وفق الشروط والأحكام المعتمدة لدينا.",
                   "بحسب سياسة الاسترجاع المعتمدة."]:
            self.assertNotIn("accreditation_term_in_model_text", compose(ok, {}, POLICIES).problems, ok)
        for ok in ["إيه نعم، هذي آداب وضوابط التواصل المعتمدة: {{policy:refund_terms}}",
                   "أكيد، تفضل القوانين المعتمدة في الحصص:", "وبخصوص عدد الساعات المعتمدة للبرنامج"]:
            self.assertNotIn("accreditation_term_in_model_text", compose(ok, {}, POLICIES).problems, ok)
        for claim in ["الشهادة معتمدة.", "دوراتنا المعتمدة من المركز الوطني", "شهادة معتمدة وموثقة", "الدورة معتمدة"]:
            self.assertIn("accreditation_term_in_model_text", compose(claim, {}, POLICIES).problems, claim)

    def test_naming_manar_is_not_an_accreditation_claim(self):
        for ok in ["حالة إصدار شهادتك في منصة منار تحتاج مراجعة من أحد الزملاء.",
                   "تقدر تحمّل شهادتك عن طريق منصة منار بالخطوات التالية: {{policy:refund_terms}}"]:
            self.assertEqual(compose(ok, {}, POLICIES).problems, [], ok)
        for claim in ["منار منصة معتمدة", "شهادة منار معتمدة من TVTC"]:
            self.assertIn("accreditation_term_in_model_text", compose(claim, {}, POLICIES).problems, claim)

    def test_the_centres_commercial_registration_may_be_inserted_but_an_id_may_not(self):
        cr = {"cr": PolicyEntry("cr", "السجل التجاري", "published", "رقم السجل التجاري: ١٠٠٠٠٠٠٠٠١")}
        self.assertEqual(compose("{{policy:cr}}", {}, cr).problems, [])
        both = {"x": PolicyEntry("x", "x", "published", "السجل 1000000001 والهوية 1098765432")}
        self.assertIn("national_id_in_reply", compose("{{policy:x}}", {}, both).problems)
        longer = {"y": PolicyEntry("y", "y", "published", "رقم 1000000001 4")}
        self.assertEqual(compose("{{policy:y}}", {}, longer).problems, [])
        self.assertIn("number_in_model_text", compose("السجل التجاري 1000000001", {}, POLICIES).problems)


if __name__ == "__main__":
    unittest.main()
