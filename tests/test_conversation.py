import base64
import unittest

from agent.compose import PolicyEntry
from agent.conversation import RESUME_NOTE, IMAGE_EARLIER, WITH_BOT, Deps, conversation_state, handle_message
from agent.media import prepare_image
from agent.gemini import ProviderError, Response
from agent.guard import Guard, Limits
from agent.turn import (CLEARER_IMAGE_REQUEST, CONTACT_AND_PROBLEM_REQUEST, CONTACT_REQUEST, HANDOFF_NOTICE,
                        SIGNED_IN_NOTE, SIGNED_OUT_NOTE)
from tests.test_guard import BrokenStore, MemoryStore
from tests.test_media import EXIF, png

BOT_ID = 9
POLICIES = [PolicyEntry("delivery_online", "Online delivery", "published", "الدورات أونلاين بالكامل.")]


def incoming(message_id=100, content="الدورة حضوري ولا عن بعد؟", status="pending", **extra):
    event = {
        "event": "message_created", "id": message_id, "content": content, "message_type": "incoming",
        "private": False, "attachments": [],
        # Contact#webhook_data carries no "type" key (v4.18.0, confirmed on the live VM); an agent bot
        # sends "agent_bot" and a staff user "user".
        "sender": {"id": 55, "additional_attributes": {"created_at_ip": "203.0.113.9"},
                   "custom_attributes": {}},
        "conversation": {"id": 7, "status": status, "meta": {"hmac_verified": False, "assignee": None}},
    }
    event.update(extra)
    return event


class FakeChatwoot:
    def __init__(self, status="pending", fail_routing=0, labels=(), assignee=None):
        self.status = status
        self.fail_routing = fail_routing
        self.labels = list(labels)
        self.assignee = assignee
        self.calls = []
        self.timeline = []  # posts and typing toggles in order; typing is kept out of self.calls
        self.fail_typing = False
        self.history = [{"id": 100, "message_type": 0, "private": False, "content": "الدورة حضوري ولا عن بعد؟",
                         "created_at": 1}]

    def get_conversation(self, conversation_id):
        return {"id": conversation_id, "status": self.status, "labels": list(self.labels),
                "meta": {"assignee": self.assignee}}

    def list_messages(self, conversation_id):
        return self.history

    def post_message(self, conversation_id, content, *, private):
        self.calls.append(("private_note" if private else "public", content))
        self.timeline.append("private_note" if private else "public")

    def typing(self, conversation_id, on):
        if self.fail_typing:
            raise ConnectionError("chatwoot 502")
        self.timeline.append("typing_on" if on else "typing_off")

    def open_for_humans(self, conversation_id, team_id):
        if self.fail_routing:
            self.fail_routing -= 1
            raise ConnectionError("chatwoot 502")
        self.status = "open"
        self.calls.append(("routed", team_id))

    def add_labels(self, conversation_id, labels):
        self.labels = sorted(set(self.labels) | set(labels))
        self.calls.append(("labels", tuple(labels)))

    def remove_labels(self, conversation_id, labels):
        self.labels = sorted(set(self.labels) - set(labels))
        self.calls.append(("unlabel", tuple(labels)))

    def unassign(self, conversation_id):
        self.assignee = None
        self.calls.append(("unassign",))

    def kinds(self):
        return [c[0] for c in self.calls]

    def staff_note(self):
        return [c[1] for c in self.calls if c[0] == "private_note"][-1]


class ScriptedModel:
    def __init__(self, *parts_per_call):
        self.script = list(parts_per_call)
        self.calls = 0

    def generate(self, system, contents, functions):
        self.calls += 1
        self.last_contents = contents
        self.functions = functions
        return Response({"role": "model", "parts": self.script.pop(0)}, {}, "STOP")


def text(t):
    return [{"text": t}]


def handoff_call(**args):
    return [{"functionCall": {"name": "handoff", "args": args}}]


def resolved(conversation_id=7, labels=("bot-handoff", "verified")):
    """Chatwoot's conversation_resolved payload: Conversation#webhook_data, id at the top level."""
    return {"event": "conversation_resolved", "id": conversation_id, "status": "resolved", "labels": list(labels),
            "meta": {"assignee": None}, "messages": []}


class Harness:
    def __init__(self, test, *, model=None, chatwoot=None, store=None, limits=Limits(), public=False,
                 policies=None):
        self.chatwoot = chatwoot or FakeChatwoot()
        self.model = model or ScriptedModel(text("{{policy:delivery_online}}"))
        self.alerts = []
        self.observed = []
        self.deps = Deps(chatwoot=self.chatwoot, model=self.model,
                         guard=Guard(store if store is not None else MemoryStore({"agent:enabled": "on"}), limits),
                         execute=lambda name, args: {"outcome": "answered", "answer": "جواب تجريبي."},
                         policies=lambda: policies or POLICIES, human_team_id=3,
                         alert=lambda kind, **f: self.alerts.append(kind), public=public, sleep=lambda s: None,
                         observe=self.observed.append)

    def run(self, event):
        return handle_message(event, self.deps)


class DraftTest(unittest.TestCase):
    def test_customer_message_becomes_a_private_draft_then_goes_to_the_human_queue(self):
        h = Harness(self)
        self.assertEqual(h.run(incoming()), "draft")
        self.assertEqual(h.chatwoot.kinds(), ["private_note", "routed"])
        note = h.chatwoot.calls[0][1]
        self.assertEqual(note, "مسودة رد من المساعد\n\nالدورات أونلاين بالكامل.")
        self.assertNotIn("public", h.chatwoot.kinds())

    def test_model_sees_the_conversation_history_as_turns(self):
        h = Harness(self)
        h.chatwoot.history = [
            {"id": 98, "message_type": 0, "private": False, "content": "السلام عليكم", "created_at": 1},
            {"id": 99, "message_type": 1, "private": False, "content": "وعليكم السلام", "created_at": 2},
            {"id": 97, "message_type": 1, "private": True, "content": "ملاحظة داخلية", "created_at": 3},
            {"id": 96, "message_type": 2, "private": False, "content": "activity", "created_at": 3},
            {"id": 100, "message_type": 0, "private": False, "content": "الدورة حضوري ولا عن بعد؟", "created_at": 4},
        ]
        h.run(incoming())
        self.assertEqual([(c["role"], c["parts"][0]["text"]) for c in h.model.last_contents],
                         [("user", "السلام عليكم"), ("model", "وعليكم السلام"), ("user", "الدورة حضوري ولا عن بعد؟")])

    def test_withheld_reply_is_a_handoff_with_the_reason_for_staff(self):
        h = Harness(self, model=ScriptedModel(text("السعر ٢٤٠ ريال")))
        self.assertEqual(h.run(incoming()), "handoff")
        self.assertEqual(h.chatwoot.kinds(), ["routed", "public", "private_note", "labels"])
        self.assertIn("money_in_model_text", h.chatwoot.calls[2][1])


REFUND_POLICY = [PolicyEntry("refund_window", "Refund window", "published", "الاسترجاع خلال ٧ أيام.")]


class PublicModeTest(unittest.TestCase):
    """One switch, no percentages: `public` lets an automatic reply reach the customer. Everything
    the composer did not clear for automatic sending stays a private draft, exactly as in v1."""

    def test_the_switch_off_keeps_an_automatic_reply_private(self):
        h = Harness(self)
        self.assertEqual(h.run(incoming()), "draft")
        self.assertEqual(h.chatwoot.kinds(), ["private_note", "routed"])

    def test_the_switch_on_sends_an_automatic_reply_to_the_customer(self):
        h = Harness(self, public=True)
        self.assertEqual(h.run(incoming()), "public")
        self.assertEqual(h.chatwoot.calls, [("public", "الدورات أونلاين بالكامل.")])

    def test_an_answered_conversation_stays_with_the_bot_instead_of_the_queue(self):
        h = Harness(self, public=True)
        h.run(incoming())
        self.assertNotIn("routed", h.chatwoot.kinds())
        self.assertEqual(h.chatwoot.status, "pending")

    def test_published_policy_evidence_can_be_sent_automatically(self):
        h = Harness(self, public=True, policies=REFUND_POLICY,
                    model=ScriptedModel(text("{{policy:refund_window}}")))
        self.assertEqual(h.run(incoming()), "public")
        self.assertEqual(h.chatwoot.kinds(), ["public"])

    def test_the_bot_never_posts_publicly_once_people_have_the_case(self):
        h = Harness(self, public=True, chatwoot=FakeChatwoot(status="open", assignee=PERSON))
        self.assertEqual(h.run(with_people(incoming(), assignee=PERSON)), "draft")
        self.assertEqual(h.chatwoot.kinds(), ["private_note"])



class TypingTest(unittest.TestCase):
    def test_the_customer_sees_typing_while_the_bot_answers(self):
        h = Harness(self, public=True)
        h.run(incoming())
        self.assertEqual(h.chatwoot.timeline, ["typing_on", "public", "typing_off"])

    def test_typing_is_cleared_when_the_turn_hands_off(self):
        h = Harness(self, public=True, model=ScriptedModel(handoff_call(reason="other", staff_summary="s")))
        h.run(incoming())
        self.assertEqual(h.chatwoot.timeline[0], "typing_on")
        self.assertEqual(h.chatwoot.timeline[-1], "typing_off")
        self.assertIn("public", h.chatwoot.timeline)  # the handoff notice

    def test_typing_is_cleared_when_the_turn_fails(self):
        def broken():
            raise RuntimeError("policy_unavailable")
        h = Harness(self, public=True)
        h.deps.policies = broken
        self.assertEqual(h.run(incoming()), "error")
        self.assertEqual(h.chatwoot.timeline, ["typing_on", "typing_off"])

    def test_no_typing_in_draft_mode_or_once_people_have_the_case(self):
        h = Harness(self)
        h.run(incoming())
        self.assertNotIn("typing_on", h.chatwoot.timeline)
        h = Harness(self, public=True, chatwoot=FakeChatwoot(status="open", assignee=PERSON))
        h.run(with_people(incoming(), assignee=PERSON))
        self.assertNotIn("typing_on", h.chatwoot.timeline)

    def test_a_typing_failure_changes_nothing(self):
        h = Harness(self, public=True)
        h.chatwoot.fail_typing = True
        self.assertEqual(h.run(incoming()), "public")
        self.assertEqual(h.chatwoot.calls, [("public", "الدورات أونلاين بالكامل.")])


class LoopGuardTest(unittest.TestCase):
    def test_private_notes_bot_messages_and_outgoing_messages_are_ignored(self):
        for event in (incoming(private=True), incoming(message_type="outgoing"),
                      incoming(sender={"id": BOT_ID, "type": "agent_bot"}), incoming(sender={"id": 4, "type": "user"}),
                      incoming(event="message_updated")):
            h = Harness(self)
            self.assertTrue(h.run(event).startswith("ignored"), event)
            self.assertEqual(h.model.calls, 0)
            self.assertEqual(h.chatwoot.calls, [])

    def test_a_redelivered_message_is_drafted_once(self):
        h = Harness(self)
        h.run(incoming())
        h.chatwoot.status = "pending"
        self.assertEqual(h.run(incoming()), "ignored:duplicate")
        self.assertEqual(h.model.calls, 1)


PERSON = {"id": 4, "type": "user"}


def with_people(event, *, assignee=None, labels=()):
    event["conversation"]["status"] = "open"
    event["conversation"]["labels"] = list(labels)
    event["conversation"]["meta"] = {"assignee": assignee, "assignee_type": "User" if assignee else None}
    return event


class PendingVisibilityTest(unittest.TestCase):
    """A pending conversation is hidden from the dashboard's default Open filter, so anything the
    bot touches must end up open, even when a person is already assigned to it."""

    def test_draft_opens_a_pending_conversation_that_has_an_assignee(self):
        event = incoming()
        event["conversation"]["meta"] = {"assignee": PERSON, "assignee_type": "User"}
        h = Harness(self, chatwoot=FakeChatwoot(assignee=PERSON))
        self.assertEqual(h.run(event), "draft")
        self.assertEqual(h.chatwoot.kinds(), ["private_note", "routed"])

    def test_handoff_in_a_pending_assigned_conversation_opens_it_without_a_public_notice(self):
        event = incoming()
        event["conversation"]["meta"] = {"assignee": PERSON, "assignee_type": "User"}
        model = ScriptedModel(handoff_call(reason="human_request", customer_message="حاضر.", staff_summary="طلب موظف."))
        h = Harness(self, model=model, chatwoot=FakeChatwoot(assignee=PERSON))
        self.assertEqual(h.run(event), "handoff")
        self.assertEqual(h.chatwoot.kinds(), ["routed", "private_note", "labels"])

    def test_an_open_conversation_is_not_routed_again(self):
        h = Harness(self, chatwoot=FakeChatwoot(status="open"))
        self.assertEqual(h.run(with_people(incoming())), "draft")
        self.assertEqual(h.chatwoot.kinds(), ["private_note"])


class DraftingWithPeopleTest(unittest.TestCase):
    """Draft mode: the bot keeps drafting private notes on later messages, never public ones."""

    def test_later_message_in_an_open_conversation_gets_a_private_draft_only(self):
        h = Harness(self, chatwoot=FakeChatwoot(status="open"))
        self.assertEqual(h.run(with_people(incoming())), "draft")
        self.assertEqual(h.chatwoot.kinds(), ["private_note"])

    def test_drafts_continue_when_a_person_is_assigned(self):
        h = Harness(self, chatwoot=FakeChatwoot(status="open", assignee=PERSON))
        self.assertEqual(h.run(with_people(incoming(), assignee=PERSON)), "draft")
        self.assertEqual(h.chatwoot.kinds(), ["private_note"])

    def test_handoff_with_people_is_a_staff_note_and_stops_the_bot(self):
        model = ScriptedModel(handoff_call(reason="payment_dispute", customer_message="نحتاج نراجع الدفع.",
                                           staff_summary="خصم مرتين."))
        h = Harness(self, model=model, chatwoot=FakeChatwoot(status="open", assignee=PERSON))
        self.assertEqual(h.run(with_people(incoming(), assignee=PERSON)), "handoff")
        self.assertEqual(h.chatwoot.kinds(), ["private_note", "labels"])
        self.assertIn(("labels", ("bot-handoff",)), h.chatwoot.calls)

    def test_bot_is_silent_after_a_handoff(self):
        h = Harness(self, chatwoot=FakeChatwoot(status="open", labels=["bot-handoff"]))
        self.assertEqual(h.run(with_people(incoming(), labels=["bot-handoff"])), "silent:handed_off")
        self.assertEqual((h.model.calls, h.chatwoot.calls), (0, []))

    def test_bot_is_silent_on_resolved_or_snoozed_conversations(self):
        for status in ("resolved", "snoozed"):
            h = Harness(self, chatwoot=FakeChatwoot(status=status))
            self.assertEqual(h.run(incoming(status=status)), "silent:closed")
            self.assertEqual((h.model.calls, h.chatwoot.calls), (0, []))

    def test_recheck_sees_a_handoff_made_since_the_event(self):
        h = Harness(self, chatwoot=FakeChatwoot(status="open", labels=["bot-handoff"]))
        self.assertEqual(h.run(with_people(incoming())), "silent:handed_off")
        self.assertEqual(h.model.calls, 0)

    def test_a_person_taking_over_during_the_turn_turns_a_public_notice_into_a_note(self):
        chatwoot = FakeChatwoot()
        model = ScriptedModel(handoff_call(reason="human_request", customer_message="حاضر.", staff_summary="طلب موظف."))
        original = model.generate

        def generate(*a):
            chatwoot.status, chatwoot.assignee = "open", PERSON
            return original(*a)

        model.generate = generate
        h = Harness(self, model=model, chatwoot=chatwoot)
        self.assertEqual(h.run(incoming()), "handoff")
        self.assertNotIn("public", chatwoot.kinds())
        self.assertNotIn("routed", chatwoot.kinds())

    def test_a_handoff_during_the_turn_stops_the_draft(self):
        chatwoot = FakeChatwoot()
        model = ScriptedModel(text("{{policy:delivery_online}}"))
        original = model.generate

        def generate(*a):
            chatwoot.status, chatwoot.labels = "open", ["bot-handoff"]
            return original(*a)

        model.generate = generate
        h = Harness(self, model=model, chatwoot=chatwoot)
        self.assertEqual(h.run(incoming()), "silent:handed_off")
        self.assertEqual(chatwoot.calls, [])

    def test_kill_switch_leaves_a_conversation_people_already_have_alone(self):
        h = Harness(self, chatwoot=FakeChatwoot(status="open"), store=MemoryStore())
        self.assertEqual(h.run(with_people(incoming())), "kill_switch")
        self.assertEqual((h.model.calls, h.chatwoot.calls), (0, []))


class MalformedEventTest(unittest.TestCase):
    def test_event_without_conversation_or_sender_id_is_ignored(self):
        no_conversation = incoming(conversation={})
        no_sender_id = incoming(sender={"additional_attributes": {}})
        for event in (no_conversation, no_sender_id):
            h = Harness(self)
            self.assertTrue(h.run(event).startswith("ignored"), event)
            self.assertEqual(h.model.calls, 0)


class ThreadTest(unittest.TestCase):
    def test_triggering_message_reaches_the_model_even_if_the_thread_page_lacks_it(self):
        h = Harness(self)
        h.chatwoot.history = [{"id": 90, "message_type": 0, "private": False, "content": "مرحبا", "created_at": 1}]
        h.run(incoming(message_id=100, content="كم مدة الدورة؟"))
        self.assertEqual(h.model.last_contents[-1], {"role": "user", "parts": [{"text": "مرحبا"}, {"text": "كم مدة الدورة؟"},
                                                                                {"text": SIGNED_OUT_NOTE}]})


class HandoffTest(unittest.TestCase):
    def test_notice_follows_accepted_routing_and_staff_note_carries_the_facts(self):
        model = ScriptedModel(handoff_call(reason="payment_dispute", customer_message="نحتاج نراجع الدفع مع زميل.",
                                           staff_summary="العميل يقول خُصم المبلغ ولم يُفعّل الاشتراك."))
        h = Harness(self, model=model)
        self.assertEqual(h.run(incoming()), "handoff")
        self.assertEqual(h.chatwoot.kinds(), ["routed", "public", "private_note", "labels"])
        self.assertEqual(h.chatwoot.calls[1][1], HANDOFF_NOTICE)
        note = h.chatwoot.calls[2][1]
        for expected in ("payment_dispute", "خُصم المبلغ", "وقت التحقق", "نحتاج نراجع الدفع مع زميل."):
            self.assertIn(expected, note)

    def test_tool_outcomes_are_in_the_staff_note(self):
        model = ScriptedModel([{"functionCall": {"name": "enrollment_status", "args": {}}}],
                              handoff_call(reason="failed_lookup", customer_message="نحتاج نتحقق.",
                                           staff_summary="حالة الاشتراك."))
        h = Harness(self, model=model)
        h.deps.execute = lambda name, args, customer=None: {"outcome": "human_required", "answer": "الطلب معلق.",
                                                             "handoff_reason": "payment_unverified"}
        event = incoming()  # signed in: an account lookup needs the page's token
        event["conversation"]["meta"]["hmac_verified"] = True
        event["sender"]["custom_attributes"] = {"session_token": "opaque"}
        event["sender"]["identifier"] = "tfs_contact"
        h.run(event)
        self.assertIn("enrollment_status: human_required (payment_unverified)", h.chatwoot.staff_note())

    def test_product_defect_is_labelled(self):
        model = ScriptedModel(handoff_call(reason="missing_capability", customer_message="صفحة الدفع فيها مشكلة.",
                                           staff_summary="زر الدفع لا يعمل.", product_defect=True))
        h = Harness(self, model=model)
        h.run(incoming())
        self.assertIn(("labels", ("bot-handoff", "product-defect")), h.chatwoot.calls)

    def test_a_suspected_severe_incident_alerts_the_owner_and_leaves_the_kill_switch_alone(self):
        store = MemoryStore({"agent:enabled": "on"})
        model = ScriptedModel(handoff_call(reason="price_dispute", customer_message="نحتاج نراجع السعر.",
                                           staff_summary="يقول إن السعر في رد المساعد خطأ.", assistant_error=True))
        h = Harness(self, model=model, store=store)
        self.assertEqual(h.run(incoming()), "handoff")
        self.assertEqual(h.alerts, ["severe_incident"])
        self.assertEqual(store.values["agent:enabled"], "on")
        self.assertIn("wrong_claim", h.chatwoot.staff_note())

    def test_a_severe_incident_is_alerted_even_when_people_took_over_during_the_turn(self):
        model = ScriptedModel(handoff_call(reason="price_dispute", customer_message="نحتاج نراجع السعر.",
                                           staff_summary="يقول إن السعر خطأ.", assistant_error=True))
        h = Harness(self, model=model)
        original = model.generate

        def take_over(*args):
            h.chatwoot.labels.append("bot-handoff")
            return original(*args)

        model.generate = take_over
        self.assertEqual(h.run(incoming()), "silent:handed_off")
        self.assertEqual(h.alerts, ["severe_incident"])

    def test_routing_is_retried_before_the_notice(self):
        h = Harness(self, model=ScriptedModel(handoff_call(reason="human_request", customer_message="حاضر.",
                                                           staff_summary="طلب موظف.")),
                    chatwoot=FakeChatwoot(fail_routing=2))
        self.assertEqual(h.run(incoming()), "handoff")
        self.assertEqual(h.chatwoot.kinds(), ["routed", "public", "private_note", "labels"])
        self.assertEqual(h.alerts, [])

    def test_failed_routing_sends_no_notice_and_alerts(self):
        h = Harness(self, model=ScriptedModel(handoff_call(reason="human_request", customer_message="حاضر.",
                                                           staff_summary="طلب موظف.")),
                    chatwoot=FakeChatwoot(fail_routing=99))
        self.assertEqual(h.run(incoming()), "routing_failed")
        self.assertNotIn("public", h.chatwoot.kinds())
        self.assertEqual(h.alerts, ["handoff_routing_failed"])

    def test_provider_failure_hands_off(self):
        class Down:
            calls = 0

            def generate(self, *a):
                raise ProviderError("503")

        h = Harness(self, model=Down())
        self.assertEqual(h.run(incoming()), "handoff")
        self.assertEqual(h.chatwoot.kinds(), ["routed", "public", "private_note", "labels"])

    def test_unexpected_error_fails_open_to_humans(self):
        class Crashes:
            calls = 0

            def generate(self, *a):
                raise KeyError("bug")

        h = Harness(self, model=Crashes())
        self.assertEqual(h.run(incoming()), "error")
        self.assertEqual(h.chatwoot.kinds(), ["routed", "labels"])
        self.assertEqual(h.alerts, ["turn_error"])

    def test_chatwoot_failure_after_the_turn_fails_open_to_humans(self):
        chatwoot = FakeChatwoot()

        def broken_post(*a, **k):
            raise ConnectionError("chatwoot 500")

        chatwoot.post_message = broken_post
        h = Harness(self, chatwoot=chatwoot)
        self.assertEqual(h.run(incoming()), "error")
        self.assertEqual(h.chatwoot.kinds(), ["routed", "labels"])
        self.assertEqual(h.alerts, ["handle_error"])



def image(url="https://support.example.com/rails/active_storage/blobs/redirect/abc/shot.png", size=1000):
    return {"file_type": "image", "data_url": url, "file_size": size, "content_type": "image/png"}


class AttachmentTest(unittest.TestCase):
    def harness(self, files=None, **kw):
        h = Harness(self, **kw)
        h.fetched = []
        files = files if files is not None else {}

        def fetch(url):
            h.fetched.append(url)
            if url not in files:
                raise ConnectionError("chatwoot 502")
            return files[url]

        h.deps.fetch_attachment = fetch
        return h

    def test_a_screenshot_reaches_the_model_stripped_of_its_metadata(self):
        shot = png((b"eXIf", EXIF), (b"tEXt", b"Author\x00Student Name"))
        h = self.harness({image()["data_url"]: shot})
        h.chatwoot.history = []
        self.assertEqual(h.run(incoming(content="وش معنى هالرسالة؟", attachments=[image()])), "draft")
        parts = h.model.last_contents[-1]["parts"]
        self.assertEqual(parts[-1], {"text": SIGNED_OUT_NOTE})
        self.assertEqual(parts[-3], {"text": "وش معنى هالرسالة؟"})
        inline = parts[-2]["inlineData"]
        self.assertEqual(inline["mimeType"], "image/png")
        sent = base64.b64decode(inline["data"])
        self.assertEqual(sent, prepare_image(shot).data)
        self.assertNotIn(b"Student Name", sent)

    def test_a_message_with_only_a_screenshot_still_reaches_the_model(self):
        h = self.harness({image()["data_url"]: png()})
        h.chatwoot.history = []
        self.assertEqual(h.run(incoming(content="", attachments=[image()])), "draft")
        self.assertIn("inlineData", h.model.last_contents[-1]["parts"][-2])

    def test_audio_video_and_documents_go_to_a_human_without_calling_the_model(self):
        for kind in ("audio", "video", "file", "location"):
            h = self.harness()
            self.assertEqual(h.run(incoming(attachments=[{"file_type": kind, "data_url": "x"}])), "handoff", kind)
            self.assertEqual(h.model.calls, 0)
            self.assertEqual(h.fetched, [])
            self.assertEqual(h.chatwoot.kinds(), ["routed", "public", "private_note", "labels"])
            self.assertIn(f"attachment:{kind}", h.chatwoot.staff_note())

    def test_more_than_three_images_go_to_a_human(self):
        h = self.harness()
        self.assertEqual(h.run(incoming(attachments=[image(url=f"u{i}") for i in range(4)])), "handoff")
        self.assertEqual(h.model.calls, 0)
        self.assertIn("too_many_images", h.chatwoot.staff_note())

    def test_an_image_declared_over_ten_megabytes_is_not_downloaded(self):
        h = self.harness()
        self.assertEqual(h.run(incoming(attachments=[image(size=10 * 1024 * 1024 + 1)])), "handoff")
        self.assertEqual(h.fetched, [])
        self.assertIn("image:too_large", h.chatwoot.staff_note())

    def test_a_file_that_is_not_really_an_image_goes_to_a_human(self):
        h = self.harness({image()["data_url"]: b"%PDF-1.7 invoice"})
        self.assertEqual(h.run(incoming(attachments=[image()])), "handoff")
        self.assertEqual(h.model.calls, 0)
        self.assertIn("image:unsupported_type", h.chatwoot.staff_note())

    def test_an_image_that_cannot_be_fetched_goes_to_a_human(self):
        h = self.harness({})
        self.assertEqual(h.run(incoming(attachments=[image()])), "handoff")
        self.assertIn("image:fetch_failed", h.chatwoot.staff_note())

    def test_an_attachment_from_staff_is_not_described_as_the_customers(self):
        h = self.harness()
        h.chatwoot.history = [
            {"id": 98, "message_type": 1, "private": False, "content": "هذا الدليل", "created_at": 1,
             "attachments": [{"file_type": "image"}]},
            {"id": 100, "message_type": 0, "private": False, "content": "شكراً", "created_at": 2},
        ]
        h.run(incoming(content="شكراً"))
        self.assertNotIn(IMAGE_EARLIER, str(h.model.last_contents))

    def test_a_clearer_image_is_requested_once_then_the_conversation_goes_to_a_human(self):
        ask = [{"functionCall": {"name": "request_clearer_image", "args": {}}}]
        h = self.harness({image()["data_url"]: png()}, model=ScriptedModel(ask, ask))
        h.chatwoot.history = []
        self.assertEqual(h.run(incoming(message_id=100, attachments=[image()])), "draft")
        self.assertIn(CLEARER_IMAGE_REQUEST, h.chatwoot.calls[0][1])
        h.chatwoot.calls.clear()
        self.assertEqual(h.run(incoming(message_id=101, attachments=[image()])), "handoff")
        self.assertEqual(h.chatwoot.kinds(), ["private_note", "labels"])
        self.assertIn("unreadable_image", h.chatwoot.staff_note())

    def test_a_clearer_image_request_goes_to_a_human_when_the_store_cannot_say(self):
        class NoMemory(MemoryStore):
            def set_nx(self, key, ttl):
                if key.startswith("clearer:"):
                    raise ConnectionError("redis gone")
                return super().set_nx(key, ttl)

        ask = [{"functionCall": {"name": "request_clearer_image", "args": {}}}]
        h = self.harness({image()["data_url"]: png()}, model=ScriptedModel(ask),
                         store=NoMemory({"agent:enabled": "on"}))
        self.assertEqual(h.run(incoming(attachments=[image()])), "handoff")
        self.assertIn("unreadable_image", h.chatwoot.staff_note())

    def test_an_earlier_screenshot_is_named_in_the_history_but_not_resent(self):
        h = self.harness()
        h.chatwoot.history = [
            {"id": 98, "message_type": 0, "private": False, "content": "", "created_at": 1,
             "attachments": [{"file_type": "image"}]},
            {"id": 100, "message_type": 0, "private": False, "content": "طيب؟", "created_at": 2},
        ]
        h.run(incoming(content="طيب؟"))
        self.assertEqual(h.model.last_contents, [{"role": "user", "parts": [{"text": IMAGE_EARLIER}, {"text": "طيب؟"},
                                                                             {"text": SIGNED_OUT_NOTE}]}])
        self.assertEqual(h.fetched, [])


class KillSwitchAndLimitsTest(unittest.TestCase):
    def test_switch_off_routes_to_humans_and_posts_nothing(self):
        for store in (MemoryStore(), MemoryStore({"agent:enabled": "off"}), BrokenStore()):
            h = Harness(self, store=store)
            self.assertEqual(h.run(incoming()), "kill_switch")
            self.assertEqual(h.chatwoot.kinds(), ["routed"])
            self.assertEqual(h.model.calls, 0)

    def test_store_failure_after_the_switch_read_still_goes_to_humans(self):
        class FailsAfterSwitch(MemoryStore):
            def set_nx(self, key, ttl):
                raise ConnectionError("redis gone")

        h = Harness(self, store=FailsAfterSwitch({"agent:enabled": "on"}))
        self.assertEqual(h.run(incoming()), "store_unavailable")
        self.assertEqual(h.chatwoot.kinds(), ["routed"])
        self.assertEqual(h.model.calls, 0)

    def test_over_the_limit_hands_off_before_calling_the_model(self):
        limits = Limits(conversation_per_minute=1)
        h = Harness(self, limits=limits, model=ScriptedModel(text("{{policy:delivery_online}}")))
        h.run(incoming(message_id=100))
        h.chatwoot.status = "pending"
        h.chatwoot.calls.clear()
        self.assertEqual(h.run(incoming(message_id=101)), "handoff")
        self.assertEqual(h.model.calls, 1)
        self.assertIn("conversation_per_minute", h.chatwoot.staff_note())


class ObservationTest(unittest.TestCase):
    def test_every_processed_message_is_reported_with_its_turn_result(self):
        h = Harness(self)
        h.run(incoming())
        obs, = h.observed
        self.assertEqual((obs.conversation_id, obs.message_id, obs.outcome), (7, 100, "draft"))
        self.assertEqual(obs.result.kind, "reply")
        self.assertEqual(obs.attachments, [])

    def test_a_guard_handoff_reports_the_attachment_types_and_the_system_result(self):
        h = Harness(self)
        h.run(incoming(attachments=[{"file_type": "audio"}]))
        obs, = h.observed
        self.assertEqual((obs.outcome, obs.attachments), ("handoff", ["audio"]))
        self.assertEqual((obs.result.handoff_reason, obs.result.problems), ("missing_capability", ["attachment:audio"]))

    def test_ignored_events_are_reported_without_a_result(self):
        h = Harness(self)
        h.run(incoming(private=True))
        self.assertEqual([(o.outcome, o.result) for o in h.observed], [("ignored:private", None)])

    def test_a_failing_observer_never_changes_the_outcome(self):
        h = Harness(self)
        h.deps.observe = lambda o: 1 / 0
        self.assertEqual(h.run(incoming()), "draft")


if __name__ == "__main__":
    unittest.main()


class ResumeAfterResolveTest(unittest.TestCase):
    """A colleague resolving a handed-off case gives the bot back the customer's next message,
    counting only what the customer writes after the resolve."""

    def test_resolving_a_handed_off_case_marks_the_resume_point_then_clears_the_label(self):
        h = Harness(self, chatwoot=FakeChatwoot(status="resolved", labels=["bot-handoff", "verified"]))
        self.assertEqual(h.run(resolved()), "resumed")
        self.assertEqual(h.chatwoot.calls, [("private_note", RESUME_NOTE), ("unlabel", ("bot-handoff",))])
        self.assertEqual(h.chatwoot.labels, ["verified"])
        self.assertEqual(h.model.calls, 0)

    def test_resolving_unassigns_the_person_so_the_next_message_reaches_the_bot(self):
        # Resolving keeps the assignee; left in place, the reopened case would only get drafts.
        mnouf = {"id": 3, "name": "Mnouf", "type": "user"}
        h = Harness(self, chatwoot=FakeChatwoot(status="resolved", labels=["bot-handoff"], assignee=mnouf))
        self.assertEqual(h.run(resolved()), "resumed")
        self.assertEqual(h.chatwoot.calls, [("private_note", RESUME_NOTE), ("unassign",), ("unlabel", ("bot-handoff",))])
        self.assertIsNone(h.chatwoot.assignee)
        self.assertEqual(conversation_state({"status": "pending", "labels": [], "meta": {"assignee": None}}), WITH_BOT)

    def test_a_case_a_person_handled_without_a_handoff_is_given_back_too(self):
        # A colleague took a drafted case and resolved it: the customer's next question is new.
        saad = {"id": 5, "name": "Saad", "type": "user"}
        h = Harness(self, chatwoot=FakeChatwoot(status="resolved", labels=["verified"], assignee=saad))
        event = resolved(labels=["verified"])
        event["meta"]["assignee"] = saad
        self.assertEqual(h.run(event), "resumed")
        self.assertEqual(h.chatwoot.calls, [("private_note", RESUME_NOTE), ("unassign",)])
        self.assertEqual(h.chatwoot.labels, ["verified"])

    def test_if_unassigning_fails_the_label_stays_and_the_bot_stays_silent(self):
        chatwoot = FakeChatwoot(status="resolved", labels=["bot-handoff"], assignee={"id": 3, "type": "user"})

        def broken(*a, **k):
            raise ConnectionError("chatwoot 502")
        chatwoot.unassign = broken
        h = Harness(self, chatwoot=chatwoot)
        self.assertEqual(h.run(resolved()), "resume_failed")
        self.assertEqual(chatwoot.labels, ["bot-handoff"])

    def test_a_case_the_bot_never_handed_off_is_left_alone(self):
        h = Harness(self, chatwoot=FakeChatwoot(status="resolved", labels=["verified"]))
        self.assertEqual(h.run(resolved(labels=["verified"])), "ignored:not_handed_off")
        self.assertEqual(h.chatwoot.calls, [])

    def test_a_stale_payload_is_checked_against_the_live_labels(self):
        # A redelivered resolve, or a colleague who already removed the label: nothing to do.
        h = Harness(self, chatwoot=FakeChatwoot(status="resolved", labels=["verified"]))
        self.assertEqual(h.run(resolved()), "ignored:not_handed_off")
        self.assertEqual(h.chatwoot.calls, [])

    def test_a_reopened_case_is_not_resumed(self):
        # Reopened before the event was handled: people own it again, so the bot stays out.
        h = Harness(self, chatwoot=FakeChatwoot(status="open", labels=["bot-handoff"]))
        self.assertEqual(h.run(resolved()), "ignored:not_resolved")
        self.assertEqual(h.chatwoot.calls, [])

    def test_if_the_marker_cannot_be_posted_the_bot_stays_silent(self):
        chatwoot = FakeChatwoot(status="resolved", labels=["bot-handoff"])

        def broken(*a, **k):
            raise ConnectionError("chatwoot 502")
        chatwoot.post_message = broken
        h = Harness(self, chatwoot=chatwoot)
        self.assertEqual(h.run(resolved()), "resume_failed")
        self.assertEqual(chatwoot.labels, ["bot-handoff"])
        self.assertIn("resume_failed", h.alerts)

    def test_after_a_resume_the_model_sees_only_what_came_after_it(self):
        h = Harness(self)
        h.chatwoot.history = [
            {"id": 90, "message_type": 0, "private": False, "content": "صديقي وصله المقعد؟", "created_at": 1},
            {"id": 91, "message_type": 0, "private": False, "content": "كم حصة حضرت؟", "created_at": 2},
            {"id": 92, "message_type": 1, "private": False, "content": "هلا، تم تفعيل المقعد.", "created_at": 3},
            {"id": 95, "message_type": 1, "private": True, "content": RESUME_NOTE, "created_at": 4},
            {"id": 100, "message_type": 0, "private": False, "content": "التسجيلات متاحة لي؟", "created_at": 5},
        ]
        h.run(incoming(content="التسجيلات متاحة لي؟"))
        self.assertEqual([(c["role"], c["parts"][0]["text"]) for c in h.model.last_contents],
                         [("user", "التسجيلات متاحة لي؟")])

    def test_only_the_bot_marker_text_cuts_the_history_not_a_public_copy_of_it(self):
        h = Harness(self)
        h.chatwoot.history = [
            {"id": 90, "message_type": 0, "private": False, "content": "السلام عليكم", "created_at": 1},
            {"id": 95, "message_type": 1, "private": False, "content": RESUME_NOTE, "created_at": 2},
            {"id": 100, "message_type": 0, "private": False, "content": "الدورة حضوري ولا عن بعد؟", "created_at": 3},
        ]
        h.run(incoming())
        self.assertEqual(h.model.last_contents[0]["parts"][0]["text"], "السلام عليكم")


class WithheldReplyNoteTest(unittest.TestCase):
    def test_a_reply_withheld_by_a_check_is_shown_to_staff(self):
        h = Harness(self, model=ScriptedModel(text("الشهادة معتمدة من المركز.")))
        h.run(incoming())
        note = h.chatwoot.staff_note()
        self.assertIn("accreditation_term_in_model_text", note)
        self.assertIn("الشهادة معتمدة من المركز.", note)

    def test_a_suspected_disclosure_is_never_repeated_in_the_note(self):
        h = Harness(self, model=ScriptedModel(text("{{tool:t1}}")))
        h.run(incoming())  # no tool t1: check fails without evidence, still no text echoed
        h2 = Harness(self, model=ScriptedModel([{"functionCall": {"name": "course_offer", "args": {"mode": "browse"}}}],
                                               text("{{tool:t1}}")))
        h2.deps.execute = lambda name, args: {"outcome": "answered", "answer": "الهوية 1012345678"}
        h2.run(incoming())
        self.assertNotIn("1012345678", h2.chatwoot.staff_note())


class ContactDetailsRequestTest(unittest.TestCase):
    ASK = [{"functionCall": {"name": "request_contact_details", "args": {"ask_problem": True}}}]

    def test_an_anonymous_customer_is_asked_once_publicly_then_handed_to_a_person(self):
        h = Harness(self, public=True, model=ScriptedModel(self.ASK, self.ASK))
        self.assertEqual(h.run(incoming(message_id=100, content="أبي أكلم موظف")), "public")
        self.assertEqual(h.chatwoot.calls, [("public", CONTACT_AND_PROBLEM_REQUEST)])
        self.assertEqual(h.chatwoot.status, "pending")  # still the bot's: it waits for the details
        h.chatwoot.calls.clear()
        self.assertEqual(h.run(incoming(message_id=101, content="ما أبي")), "handoff")
        self.assertIn(("public", HANDOFF_NOTICE), h.chatwoot.calls)
        self.assertIn("contact_details_already_requested", h.chatwoot.staff_note())

    def test_the_details_the_customer_gives_reach_the_colleague(self):
        handoff = [{"functionCall": {"name": "handoff", "args": {
            "reason": "human_request", "customer_message": "زميلنا بيراجع طلبك.",
            "staff_summary": "الاسم: محمد أحمد، الجوال: 0501234567، المشكلة: كود التفعيل ما يوصل."}}}]
        h = Harness(self, public=True, model=ScriptedModel(self.ASK, handoff))
        h.run(incoming(message_id=100, content="أبي أكلم موظف"))
        self.assertEqual(h.run(incoming(message_id=101, content="محمد أحمد 0501234567 كود التفعيل ما يوصل")), "handoff")
        self.assertIn("0501234567", h.chatwoot.staff_note())

    def test_the_request_goes_to_a_person_when_the_store_cannot_say(self):
        class NoMemory(MemoryStore):
            def set_nx(self, key, ttl):
                if key.startswith("contact:"):
                    raise ConnectionError("redis gone")
                return super().set_nx(key, ttl)
        h = Harness(self, public=True, model=ScriptedModel(self.ASK), store=NoMemory({"agent:enabled": "on"}))
        self.assertEqual(h.run(incoming()), "handoff")

    def test_a_signed_in_customer_is_described_to_the_model_as_signed_in(self):
        h = Harness(self, model=ScriptedModel(text("{{policy:delivery_online}}")))
        event = incoming()
        event["conversation"]["meta"]["hmac_verified"] = True
        h.run(event)
        self.assertEqual(h.model.last_contents[-1]["parts"][-1], {"text": SIGNED_IN_NOTE})


class PublicAccountToolsTest(unittest.TestCase):
    def signed_in(self):
        event = incoming(content="متى تبدأ دورتي؟")
        event["conversation"]["meta"]["hmac_verified"] = True
        event["sender"]["custom_attributes"] = {"session_token": "opaque"}
        event["sender"]["identifier"] = "tfs_contact"
        return event

    def harness(self, public_tools):
        h = Harness(self, public=True, model=ScriptedModel(
            [{"functionCall": {"name": "course_schedule", "args": {}}}], text("{{tool:t1}}")))
        h.deps.execute = lambda name, args, customer=None: {"outcome": "answered", "answer": "تبدأ الدفعة 2026-10-12."}
        h.deps.public_tools = public_tools
        return h

    def test_an_opened_account_tool_answer_goes_to_the_customer(self):
        h = self.harness(frozenset({"course_schedule"}))
        self.assertEqual(h.run(self.signed_in()), "public")
        self.assertIn(("public", "تبدأ الدفعة 2026-10-12."), h.chatwoot.calls)

    def test_by_default_an_account_answer_stays_a_draft(self):
        h = self.harness(frozenset())
        self.assertEqual(h.run(self.signed_in()), "draft")
        self.assertNotIn("public", h.chatwoot.kinds())
