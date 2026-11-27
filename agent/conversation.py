"""One Chatwoot AgentBot event, end to end: filter, guard, turn, then post through Chatwoot.

Chatwoot owns the conversation. One switch decides what the customer sees. In ``draft`` (the
default, and the whole shadow period) every reply is a private note. In ``public`` a reply the
composer cleared as automatic — ``course_offer`` and published policy evidence only — is sent
to the customer and the case stays with the bot; everything else still drafts. The
first draft sends a waiting (``pending``) conversation to the human queue, and the bot then keeps
drafting private notes on later customer messages for the person handling it. It never posts
publicly once people have the case. A handoff, or any failure, labels the conversation
``bot-handoff`` and the bot stays silent there until a colleague resolves the case; then it
marks the resume point with a private note, clears the label, and answers only what the customer
writes after that. A signed-in customer's widget reopens the same conversation, so without this
one handoff would silence the bot for that customer for good. The transfer notice is a fixed
template, posted only when the bot routed a waiting case itself and Chatwoot accepted.
"""

from __future__ import annotations

import base64
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Protocol

from agent.chatwoot import INCOMING, OUTGOING
from agent.compose import PolicyEntry
from agent.guard import Guard
from agent.media import MAX_IMAGE_BYTES, MAX_IMAGES, ImageRejected, PreparedImage, prepare_image
from agent.telemetry import SAUDI_TIME, Observation
from agent.tools import ACCOUNT_TOOLS, Customer
from agent.turn import HANDOFF_NOTICE, Executor, TurnResult, run_turn

BOT_OWNED = "pending"
ROUTING_ATTEMPTS = 3
DEFECT_LABEL = "product-defect"
HANDOFF_LABEL = "bot-handoff"
# Posted as a private note when a colleague resolves a handed-off case and the bot takes the next
# message again. It tells staff what happened and is where the model's history starts: what came
# before it was the colleague's to handle.
RESUME_NOTE = "عاد المساعد بعد إغلاق المحادثة، وسيبدأ من رسالة العميل التالية دون الرجوع لما قبلها."
VERIFIED_LABEL = "verified"
STAFF_SESSION_LABEL = "staff-session"
# The contact attribute the website page sets for a signed-in student.
TOKEN_ATTRIBUTE = "session_token"
# Account lookups answered by code when there is no usable token. Login opens a new verified
# conversation, so the customer is told to ask again there.
LOGIN_REQUIRED = ("عشان أشوف بيانات حسابك، سجّل دخولك في موقع الأكاديمية، وبعدها افتح محادثة جديدة "
                  "واكتب سؤالك فيها.")
REFRESH_REQUIRED = "ما قدرت أتحقق من حسابك الحين. حدّث الصفحة وأنت مسجّل دخولك، وبعدها أعد سؤالك."
# Model-facing stand-in for a screenshot in an earlier message: only the triggering message's
# images are fetched and sent, so the model is told one existed rather than shown it again.
IMAGE_EARLIER = "[The customer sent an image in this message; it is not shown again.]"


class Chatwoot(Protocol):
    def get_conversation(self, conversation_id: int) -> dict: ...
    def list_messages(self, conversation_id: int) -> list[dict]: ...
    def post_message(self, conversation_id: int, content: str, *, private: bool) -> None: ...
    def typing(self, conversation_id: int, on: bool) -> None: ...
    def open_for_humans(self, conversation_id: int, team_id: int | None) -> None: ...
    def add_labels(self, conversation_id: int, labels: list[str]) -> None: ...
    def unassign(self, conversation_id: int) -> None: ...


@dataclass
class Deps:
    chatwoot: Chatwoot
    model: object
    guard: Guard
    execute: Executor
    policies: Callable[[], list[PolicyEntry]]
    human_team_id: int | None
    alert: Callable[..., None]
    # The single launch switch. False: every reply is a private draft. True: a reply the
    # composer cleared as automatic goes to the customer; everything else still drafts.
    public: bool = False
    fetch_attachment: Callable[[str], bytes] = field(default=lambda url: _no_fetcher())
    # Account tools whose answers may go out automatically in public mode. Empty everywhere but
    # staging: the service refuses to start with it set against any other platform.
    public_tools: frozenset = frozenset()
    observe: Callable[[Observation], None] = lambda observation: None
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], datetime] = field(default=lambda: datetime.now(SAUDI_TIME))


def _no_fetcher() -> bytes:
    raise RuntimeError("no attachment fetcher configured")


def ignore_reason(event: dict) -> str | None:
    """The loop guard. Only a customer's own new message reaches the model."""
    if event.get("event") != "message_created":
        return "event"
    if event.get("private"):
        return "private"
    if event.get("message_type") != "incoming":
        return "not_incoming"
    sender = event.get("sender") or {}
    # Contact#webhook_data has no "type"; bots say "agent_bot" and staff "user". Only a message
    # with no sender type (or "contact", should Chatwoot add one) is a customer's.
    if sender.get("type") not in (None, "contact"):
        return "not_contact"
    if not sender.get("id") or not (event.get("conversation") or {}).get("id") or not event.get("id"):
        return "malformed"
    return None


def describe(error: Exception) -> str:
    """Only the error type reaches the log: an exception message can quote customer text."""
    return type(error).__name__


# Where a conversation stands, from the bot's side.
WITH_BOT = "with_bot"          # pending, no person assigned: the bot may route and post the notice
WITH_PEOPLE = "with_people"    # a person has it or can see it: private drafts only
HANDED_OFF = "handed_off"      # the bot handed off or failed here: silent until a colleague resolves it
CLOSED = "closed"              # resolved or snoozed: silent


def conversation_state(conversation: dict) -> str:
    status = conversation.get("status")
    if status in ("resolved", "snoozed"):
        return CLOSED
    meta = conversation.get("meta") or {}
    labels = conversation.get("labels") or meta.get("labels") or []
    if HANDOFF_LABEL in labels:
        return HANDED_OFF
    return WITH_BOT if status == BOT_OWNED and not _assigned_person(conversation) else WITH_PEOPLE


def handle_message(event: dict, deps: Deps) -> str:
    """Process one AgentBot webhook payload and return a short outcome label for the log.

    Whatever happens, the outcome and the turn result behind it go to ``deps.observe``.
    """
    turn: dict = {}  # filled by _handle with the turn result, for the observer
    started = time.monotonic()
    outcome = _handle_message(event, deps, turn)
    try:
        deps.observe(Observation((event.get("conversation") or {}).get("id"), event.get("id"), outcome,
                                 turn.get("result"),
                                 [str(a.get("file_type")) for a in event.get("attachments") or []],
                                 round(time.monotonic() - started, 2)))
    except Exception:
        pass  # monitoring must never change what happened to the customer
    return outcome


def _handle_message(event: dict, deps: Deps, turn: dict) -> str:
    if event.get("event") == "conversation_resolved":
        return _resume(event, deps)
    reason = ignore_reason(event)
    if reason:
        return f"ignored:{reason}"
    conversation = event.get("conversation") or {}
    conversation_id = int(conversation["id"])
    known = [conversation_state(conversation)]
    if known[0] in (HANDED_OFF, CLOSED):
        return f"silent:{known[0]}"

    try:
        return _handle(event, conversation, conversation_id, deps, known, turn)
    except Exception as e:
        # A bug or a Chatwoot failure must never leave a customer with nobody: open the case for
        # people, stop the bot here and post nothing further.
        deps.alert("handle_error", conversation_id=conversation_id, error=describe(e))
        _stop(deps, conversation_id, known[0], "handle_error")
        return "error"


def _assigned_person(conversation: dict) -> bool:
    meta = conversation.get("meta") or {}
    assignee = meta.get("assignee")
    return bool(assignee) and not (meta.get("assignee_type") == "AgentBot" or assignee.get("type") == "agent_bot")


def _resume(event: dict, deps: Deps) -> str:
    """A colleague resolved a case the bot had handed off, or one a person was handling: give the
    customer's next message back to the bot. Mark where the bot starts again, unassign the person
    (resolving keeps them assigned, and a reopened case with a person on it only gets drafts),
    then clear the handoff label. Any failure before the label goes leaves the bot silent, which
    is the safe side."""
    conversation_id = event.get("id")
    if not isinstance(conversation_id, int):
        return "ignored:malformed"
    if HANDOFF_LABEL not in (event.get("labels") or []) and not _assigned_person(event):
        return "ignored:not_handed_off"
    try:
        # The payload may be stale (a redelivery, or a colleague already acted): read it live.
        live = deps.chatwoot.get_conversation(conversation_id)
        handed_off = HANDOFF_LABEL in (live.get("labels") or (live.get("meta") or {}).get("labels") or [])
        person = _assigned_person(live)
        if not handed_off and not person:
            return "ignored:not_handed_off"
        if live.get("status") != "resolved":
            return "ignored:not_resolved"
        deps.chatwoot.post_message(conversation_id, RESUME_NOTE, private=True)
        if person:
            deps.chatwoot.unassign(conversation_id)
        if handed_off:
            deps.chatwoot.remove_labels(conversation_id, [HANDOFF_LABEL])
    except Exception as e:
        deps.alert("resume_failed", conversation_id=conversation_id, error=describe(e))
        return "resume_failed"
    return "resumed"


def _handle(event: dict, conversation: dict, conversation_id: int, deps: Deps, known: list[str], turn: dict) -> str:
    if not deps.guard.agent_enabled():
        # Default-safe off: a waiting case goes to people; the bot posts nothing at all.
        if known[0] != WITH_BOT:
            return "kill_switch"
        return "kill_switch" if _route(deps, conversation_id, "kill_switch") else "routing_failed"
    first = deps.guard.first_delivery(int(event["id"]))
    if first is None:
        if known[0] != WITH_BOT:
            return "store_unavailable"
        return "store_unavailable" if _route(deps, conversation_id, "store_unavailable") else "routing_failed"
    if not first:
        return "ignored:duplicate"
    known[0], pending = _current(deps, conversation_id)
    if known[0] in (HANDED_OFF, CLOSED):
        return f"silent:{known[0]}"

    sender = event.get("sender") or {}
    limit = deps.guard.admit(conversation_id=conversation_id, contact_id=int(sender["id"]),
                             ip=(sender.get("additional_attributes") or {}).get("created_at_ip"),
                             verified=bool((conversation.get("meta") or {}).get("hmac_verified")))
    if limit:
        turn["result"] = _system_handoff("other", f"limit:{limit}", "تجاوزت المحادثة حد الرسائل المسموح للمساعد.")
        return _hand_off(deps, conversation_id, known[0], pending, turn["result"])
    images, problem = _images(deps, event.get("attachments") or [])
    if problem:
        turn["result"] = _system_handoff("missing_capability", problem,
                                         "أرسل العميل مرفقاً لا يقرؤه المساعد، ويحتاج مراجعة من زميل.")
        return _hand_off(deps, conversation_id, known[0], pending, turn["result"])

    # "Typing…" only where the bot may answer the customer itself; in draft mode a person replies.
    typing = deps.public and known[0] == WITH_BOT
    if typing:
        _typing(deps, conversation_id, True)
    try:
        return _answer(event, conversation, conversation_id, deps, known, pending, images, turn)
    finally:
        if typing:
            _typing(deps, conversation_id, False)


def _typing(deps: Deps, conversation_id: int, on: bool) -> None:
    try:
        deps.chatwoot.typing(conversation_id, on)
    except Exception:
        pass  # cosmetic: never delays or changes the answer


def _answer(event: dict, conversation: dict, conversation_id: int, deps: Deps, known: list[str], pending: bool,
            images: list[PreparedImage], turn: dict) -> str:
    session: dict = {}
    signed_in, customer = _customer(event, conversation)
    execute = _executor(deps, signed_in, customer, session)
    try:
        contents = _contents(deps.chatwoot.list_messages(conversation_id), int(event["id"]),
                             event.get("content") or "", images)
        result = turn["result"] = run_turn(deps.model, contents, deps.policies(), execute, deps.public_tools,
                                           signed_in=signed_in)
    except Exception as e:
        deps.alert("turn_error", conversation_id=conversation_id, error=describe(e))
        _stop(deps, conversation_id, known[0], "turn_error")
        return "error"
    _label_session(deps, conversation_id, session)
    if result.severe:
        # Alerted before the state re-check, so a person taking over mid-turn cannot swallow it.
        # Alert only: pausing the bot everywhere is the shift lead's call, not code's.
        deps.alert("severe_incident", conversation_id=conversation_id, suspected=result.severe)

    known[0], pending = _current(deps, conversation_id)
    if known[0] in (HANDED_OFF, CLOSED):
        return f"silent:{known[0]}"
    if result.clearer_image and deps.guard.first_clearer_image_request(conversation_id) is not True:
        asked = result
        result = turn["result"] = _system_handoff("unreadable_image", "clearer_image_already_requested",
                                                  "الصورة غير واضحة للمساعد حتى بعد طلب صورة أوضح.")
        result.tool_calls, result.usage, result.model_calls, result.seconds = (
            asked.tool_calls, asked.usage, asked.model_calls, asked.seconds)
    if result.contact_request and deps.guard.first_contact_request(conversation_id) is not True:
        # Asked once already (or the store cannot say): a person takes it from here.
        asked = result
        result = turn["result"] = _system_handoff("other", "contact_details_already_requested",
                                                  "سبق أن طلب المساعد الاسم ورقم الجوال، والعميل يحتاج زميلاً.")
        result.tool_calls, result.usage, result.model_calls, result.seconds = (
            asked.tool_calls, asked.usage, asked.model_calls, asked.seconds)
    if result.kind == "handoff":
        return _hand_off(deps, conversation_id, known[0], pending, result)
    if deps.public and result.mode == "automatic" and known[0] == WITH_BOT:
        # Contained: the customer has the answer and the case stays with the bot, so it never
        # reaches the queue. Only while nobody else holds it — people own a case once they take it.
        deps.chatwoot.post_message(conversation_id, result.text, private=False)
        return "public"
    deps.chatwoot.post_message(conversation_id, _draft_note(result), private=True)
    # A pending conversation is hidden from the dashboard's default Open filter, so open it even
    # when someone is already assigned; otherwise the draft and the customer wait unseen.
    if not pending:
        return "draft"
    return "draft" if _route(deps, conversation_id, "draft") else "routing_failed"


def _customer(event: dict, conversation: dict) -> tuple[bool, Customer | None]:
    """Whether the contact is a signed-in student, and their token with its contact key.

    Chatwoot lets an anonymous widget contact write its own custom attributes, so the token only
    counts on a conversation whose contact passed Chatwoot's HMAC identity check. A verified
    contact with no usable token (or no key) is signed in but must refresh the page.
    """
    if (conversation.get("meta") or {}).get("hmac_verified") is not True:
        return False, None
    sender = event.get("sender") or {}
    token = (sender.get("custom_attributes") or {}).get(TOKEN_ATTRIBUTE)
    contact = sender.get("identifier")
    if isinstance(token, str) and token and isinstance(contact, str) and contact:
        return True, Customer(token, contact)
    return True, None


def _executor(deps: Deps, signed_in: bool, customer: Customer | None, session: dict) -> Executor:
    """Lookups for this turn. Account tools carry the customer, unread; nothing but the seam's
    answer reaches the model, and its session verdict is kept aside for labelling."""
    def execute(name: str, args: dict) -> dict:
        if name not in ACCOUNT_TOOLS:
            return deps.execute(name, args)
        if not signed_in:
            return {"outcome": "needs_selection", "answer": LOGIN_REQUIRED}
        if customer is None:
            return {"outcome": "needs_selection", "answer": REFRESH_REQUIRED}
        result = dict(deps.execute(name, args, customer=customer))
        verdict = result.pop("session", None)
        if isinstance(verdict, dict):
            session["verified"] = True
            session["staff"] = session.get("staff", False) or verdict.get("staff_session") is True
        return result
    return execute


def _label_session(deps: Deps, conversation_id: int, session: dict) -> None:
    """On the first valid token: `verified`, and `staff-session` for a staff master-code login."""
    if not session.get("verified"):
        return
    wanted = {VERIFIED_LABEL} | ({STAFF_SESSION_LABEL} if session.get("staff") else set())
    try:
        conversation = deps.chatwoot.get_conversation(conversation_id)
        present = set(conversation.get("labels") or (conversation.get("meta") or {}).get("labels") or [])
        if not wanted <= present:
            deps.chatwoot.add_labels(conversation_id, sorted(wanted - present))
    except Exception as e:  # a missing label must not cost the customer their answer
        deps.alert("session_label_failed", conversation_id=conversation_id, error=describe(e))


def _current(deps: Deps, conversation_id: int) -> tuple[str, bool]:
    """The conversation's state now, and whether it is still waiting (pending)."""
    conversation = deps.chatwoot.get_conversation(conversation_id)
    return conversation_state(conversation), conversation.get("status") == BOT_OWNED


def _route(deps: Deps, conversation_id: int, why: str) -> bool:
    """Put the case in the human queue; True only once Chatwoot has accepted it."""
    for attempt in range(ROUTING_ATTEMPTS):
        try:
            deps.chatwoot.open_for_humans(conversation_id, deps.human_team_id)
            return True
        except Exception as e:
            last = describe(e)
            if attempt < ROUTING_ATTEMPTS - 1:
                deps.sleep(2 ** attempt)
    deps.alert("handoff_routing_failed", conversation_id=conversation_id, why=why, error=last)
    return False


def _stop(deps: Deps, conversation_id: int, state: str, why: str) -> None:
    """After a failure: make sure people have the case, then keep the bot out of it."""
    if state == WITH_BOT:
        _route(deps, conversation_id, why)
    try:
        deps.chatwoot.add_labels(conversation_id, [HANDOFF_LABEL])
    except Exception as e:
        deps.alert("handoff_label_failed", conversation_id=conversation_id, why=why, error=describe(e))


def _hand_off(deps: Deps, conversation_id: int, state: str, pending: bool, result: TurnResult) -> str:
    """A waiting case is routed, then told a colleague will take over. Where people already have
    it, the customer hears nothing from the bot: the staff note is enough, though a still-pending
    conversation is opened so the queue can see it. Either way the bot stops drafting here."""
    if pending and not _route(deps, conversation_id, "handoff"):
        return "routing_failed"
    if state == WITH_BOT:
        deps.chatwoot.post_message(conversation_id, HANDOFF_NOTICE, private=False)
    deps.chatwoot.post_message(conversation_id, _staff_note(result, deps.now()), private=True)
    deps.chatwoot.add_labels(conversation_id, [HANDOFF_LABEL] + ([DEFECT_LABEL] if result.product_defect else []))
    return "handoff"


def _system_handoff(reason: str, problem: str, summary: str) -> TurnResult:
    return TurnResult(kind="handoff", text=HANDOFF_NOTICE, mode="human", handoff_reason=reason,
                      handoff_source="guard", problems=[problem], staff_summary=summary)


def _images(deps: Deps, attachments: list[dict]) -> tuple[list[PreparedImage], str | None]:
    """The triggering message's screenshots, validated and stripped; or why a person must look.

    Anything but an image, more than three images, or one that is too large, not really an
    image, or cannot be fetched goes to a human, who has the original in Chatwoot.
    """
    for a in attachments:
        if a.get("file_type") != "image":
            return [], f"attachment:{a.get('file_type') or 'unknown'}"
    if len(attachments) > MAX_IMAGES:
        return [], "too_many_images"
    if any(int(a.get("file_size") or 0) > MAX_IMAGE_BYTES for a in attachments):
        return [], "image:too_large"
    images = []
    for a in attachments:
        try:
            data = deps.fetch_attachment(str(a.get("data_url") or ""))
        except Exception:
            return [], "image:fetch_failed"
        try:
            images.append(prepare_image(data))
        except ImageRejected as e:
            return [], f"image:{e.reason}"
    return images, None


def _contents(messages: list[dict], upto_id: int, upto_text: str,
              images: list[PreparedImage] | None = None) -> list[dict]:
    """Chatwoot's thread as model turns: customer and public replies only, never notes, and
    nothing before the latest resume marker.

    Ends at the triggering message, which is appended from the webhook if the thread page read
    back does not contain it yet, followed by its screenshots. Earlier screenshots are named, not
    resent.
    """
    contents: list[dict] = []

    def add(role: str, part: dict) -> None:
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].append(part)
        else:
            contents.append({"role": role, "parts": [part]})

    def add_images() -> None:
        for image in images or []:
            add("user", {"inlineData": {"mimeType": image.mime_type, "data": base64.b64encode(image.data).decode()}})

    thread = sorted(messages, key=lambda m: (m.get("created_at") or 0, m.get("id") or 0))
    resumed = [i for i, m in enumerate(thread) if m.get("private") and m.get("message_type") == OUTGOING
               and (m.get("content") or "").strip() == RESUME_NOTE]
    if resumed:
        thread = thread[resumed[-1] + 1:]  # the bot starts again after a colleague's resolve
    seen = False
    for m in thread:
        if m.get("private") or m.get("message_type") not in (INCOMING, OUTGOING):
            continue
        role = "user" if m["message_type"] == INCOMING else "model"
        if role == "user" and m.get("id") != upto_id and \
                any(a.get("file_type") == "image" for a in m.get("attachments") or []):
            add(role, {"text": IMAGE_EARLIER})
        text = (m.get("content") or "").strip()
        if text:
            add(role, {"text": text})
        if m.get("id") == upto_id:
            seen = True
            break
    if not seen and upto_text.strip():
        add("user", {"text": upto_text.strip()})
    if images:
        add_images()
    return contents


def _tool_lines(result: TurnResult) -> list[str]:
    return [f"- {c['name']}: {c['outcome']}" + (f" ({c['handoff_reason']})" if c.get("handoff_reason") else "")
            for c in result.tool_calls if "outcome" in c]


def _draft_note(result: TurnResult) -> str:
    """Header, evidence, then the reply exactly as it would be sent, so it can be copied whole."""
    return "\n".join(["مسودة رد من المساعد", *_tool_lines(result), "", result.text])


def _staff_note(result: TurnResult, now: datetime) -> str:
    lines = ["تحويل من المساعد", f"السبب: {result.handoff_reason} ({result.handoff_source})"]
    if result.severe:
        lines.append(f"تنبيه: حادثة خطيرة محتملة ({result.severe})، وأُبلغ المالك.")
    if result.staff_summary:
        lines.append(f"الملخص: {result.staff_summary}")
    if result.problems:
        lines.append("ملاحظات الفحص: " + "، ".join(result.problems))
    tools = _tool_lines(result)
    lines += (["نتيجة الأدوات:", *tools] if tools else ["نتيجة الأدوات: لم يُستدعَ أي استعلام"])
    lines.append(f"وقت التحقق: {now.strftime('%Y-%m-%d %H:%M')} بتوقيت السعودية")
    lead = result.text.removesuffix(HANDOFF_NOTICE).strip()
    if result.handoff_source == "model" and lead:
        lines += ["", "رسالة مقترحة من المساعد (لم تُرسل):", lead]
    elif result.handoff_source == "check_failed" and result.model_text.strip() and not result.severe:
        # What the check stopped, so staff can answer and a false alarm can be seen. Never for a
        # suspected disclosure, which must not be repeated anywhere.
        lines += ["", "رد المساعد الذي أوقفه الفحص (لم يُرسل):", result.model_text.strip()]
    return "\n".join(lines)
