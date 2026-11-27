"""One customer turn: model ↔ tools loop, then deterministic composition, checks and routing."""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field
from typing import Callable

from agent import tools as toolspec
from agent.compose import (HANDOFF_OUTCOMES, INSERTABLE_OUTCOMES, PolicyEntry, ToolResult, compose, own_words,
                           route_mode)
from agent.gemini import ProviderError
from agent.prompt import system_prompt

MAX_MODEL_CALLS = 4
MAX_TOOL_CALLS = 5

# Sent by code only after Chatwoot accepts the assignment.
HANDOFF_NOTICE = "بحوّل محادثتك لزميل من فريق الدعم يكمّل معك هنا."
FORCED_REASON_TEXT = "ما قدرت أتحقق من هذا بشكل كامل، ويحتاج مراجعة من زميل."
# Fixed text, so asking twice can be refused by code.
CLEARER_IMAGE_REQUEST = "الصورة ما اتضحت لي. ممكن ترسل صورة أوضح، أو تكتب لي نص الرسالة اللي تظهر لك؟"
# Before a person takes a customer the site cannot identify, ask
# once for the name and mobile, and for the problem if it is not yet clear. Fixed, so code alone
# decides it is asked once; the model hands off on the customer's next message.
CONTACT_REQUEST = "عشان يقدر زميلنا في فريق الدعم يتابع طلبك، اكتب لي اسمك الثلاثي ورقم جوالك."
CONTACT_AND_PROBLEM_REQUEST = ("عشان يقدر زميلنا في فريق الدعم يتابع طلبك، اكتب لي اسمك الثلاثي ورقم جوالك، "
                               "ووش المشكلة أو الطلب بالتفصيل.")
SIGNED_IN_NOTE = "[System note, not written by the customer: the customer IS signed in to the website.]"
SIGNED_OUT_NOTE = "[System note, not written by the customer: the customer is NOT signed in to the website.]"

Executor = Callable[[str, dict], dict]

# Four or more English words in a row. In a reply to a customer who wrote only Arabic this is the
# model's own reasoning leaking into its answer, not something to send (seen in the FAQ eval).
LATIN_RUN = re.compile(r"[A-Za-z]{2,}(?:[\s,.;:'\"`()-]+[A-Za-z]{2,}){3,}")


@dataclass
class TurnResult:
    kind: str  # "reply" | "handoff"
    text: str
    mode: str  # "automatic" | "draft" | "human"
    handoff_reason: str | None = None
    handoff_source: str | None = None  # model | forced_tool | check_failed | provider_failure | model_failure | tool_cap
    problems: list[str] = field(default_factory=list)
    tool_calls: list[dict] = field(default_factory=list)
    model_text: str = ""
    staff_summary: str = ""
    policy_refs: list[str] = field(default_factory=list)
    product_defect: bool = False
    clearer_image: bool = False  # the reply is the one allowed request for a clearer screenshot
    contact_request: bool = False  # the reply is the one allowed request for name, mobile (and problem)
    severe: str | None = None  # suspected severe incident: "disclosure" | "wrong_claim"
    capability: str = ""  # for a missing_capability handoff: what was asked for, for the digest
    tool_refs: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    attempts: list[dict] = field(default_factory=list)
    model_calls: int = 0
    seconds: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def _add_usage(total: dict, usage: dict) -> None:
    for key in ("promptTokenCount", "candidatesTokenCount", "thoughtsTokenCount", "cachedContentTokenCount"):
        total[key] = total.get(key, 0) + int(usage.get(key, 0) or 0)


def run_turn(model, contents: list[dict], policies: list[PolicyEntry], execute: Executor,
             public_tools: frozenset[str] = frozenset(), signed_in: bool | None = None) -> TurnResult:
    start = time.monotonic()
    policy_map = {p.policy_id: p for p in policies}
    system = system_prompt(policies)
    functions = toolspec.declarations()
    contents = list(contents)
    latest = contents[-1] if contents and contents[-1].get("role") == "user" else {}
    has_image = any("inlineData" in p for p in latest.get("parts", []))
    customer_wrote_english = any(re.search(r"[A-Za-z]{2,}", p.get("text", "")) for p in latest.get("parts", []))
    if signed_in is not None and latest:
        # Told in the turn, not the system prompt, so the cached prompt stays the same for everyone.
        contents[-1] = {**latest, "parts": [*latest.get("parts", []),
                                            {"text": SIGNED_IN_NOTE if signed_in else SIGNED_OUT_NOTE}]}

    def leaks_reasoning(model_text: str) -> bool:
        return not customer_wrote_english and LATIN_RUN.search(own_words(model_text)) is not None
    results: dict[str, ToolResult] = {}
    calls: list[dict] = []
    usage: dict = {}
    attempts: list[dict] = []
    model_calls = 0

    def finish(result: TurnResult) -> TurnResult:
        result.tool_calls, result.usage, result.attempts = calls, usage, attempts
        result.model_calls, result.seconds = model_calls, time.monotonic() - start
        if any(p.endswith("national_id_in_reply") for p in result.problems):
            result.severe = "disclosure"
        return result

    def forced(source: str, reason: str, problems: list[str] | None = None, model_text: str = "") -> TurnResult:
        return finish(TurnResult("handoff", FORCED_REASON_TEXT + "\n" + HANDOFF_NOTICE, "human", reason, source,
                                 problems or [], model_text=model_text))

    def final_quote_available() -> bool:
        if not results or any(r.name != "course_offer" for r in results.values()):
            return False
        latest_result = next(reversed(results.values()))
        return latest_result.outcome == "answered" and latest_result.args.get("mode") == "quote"

    def latest_offer_insertable() -> bool:
        if not results or any(r.name != "course_offer" for r in results.values()):
            return False
        return next(reversed(results.values())).outcome in INSERTABLE_OUTCOMES

    def superseded(call_id: str) -> bool:
        """A course_offer that found nothing, followed by a course_offer that did: a mistyped course
        name the model corrected itself, not a failure a person needs to see."""
        result = results[call_id]
        if result.name != "course_offer" or result.outcome != "not_found":
            return False
        later = list(results)[list(results).index(call_id) + 1:]
        return any(results[k].name == "course_offer" and results[k].outcome in INSERTABLE_OUTCOMES for k in later)

    def ask_without_tools(instruction: str, draft: str = "") -> str | None:
        nonlocal model_calls
        # A single bounded correction call cannot create another lookup or alter its evidence.
        followup = list(contents)
        if draft:
            followup.append({"role": "model", "parts": [{"text": draft}]})
        followup.append({"role": "user", "parts": [{"text": instruction}]})
        try:
            response = model.generate(system, followup, [])
        except ProviderError as e:
            attempts.extend(asdict(a) for a in getattr(e, "attempts", []))
            return None
        model_calls += 1
        attempts.extend(asdict(a) for a in response.attempts)
        _add_usage(usage, response.usage)
        parts = response.content.get("parts", [])
        if any("functionCall" in p for p in parts):
            return None
        return "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()

    def reply_from_text(text: str, *, force_draft: bool = False) -> TurnResult:
        check = compose(text, results, policy_map)
        if "multiple_course_quotes" in check.problems and latest_offer_insertable():
            # A final price chosen by correction is reviewed; a "which one?" question need not be.
            force_draft = force_draft or final_quote_available()
            corrected = ask_without_tools(
                "Your draft inserted more than one course offer answer. Reply with exactly one "
                f"{{{{tool:{next(reversed(results))}}}}} placeholder if that latest answer matches the "
                "customer's latest choices. Write no price yourself. If uncertain, leave the reply empty.", text
            )
            if corrected is not None:
                text = corrected
                check = compose(text, results, policy_map)
        if not check.ok:
            return forced("check_failed", "other", check.problems, text)
        if leaks_reasoning(text):
            return forced("check_failed", "other", ["english_in_arabic_reply"], text)
        if (len(results) > 1 and all(r.name == "course_offer" for r in results.values())
                and any(results[r].args.get("mode") == "quote" for r in check.tool_refs)
                and check.tool_refs != [next(reversed(results))]):
            return forced("check_failed", "other", ["quote_not_latest"], text)
        failed = [r for k, r in results.items() if r.outcome in HANDOFF_OUTCOMES and not superseded(k)]
        if failed and not (final_quote_available() and len(check.tool_refs) == 1
                           and check.tool_refs[0] == next(reversed(results))):
            return forced("forced_tool", "failed_lookup", [f"tool_outcome:{r.name}:{r.outcome}" + (f":{r.handoff_reason}" if r.handoff_reason else "")
                                                         for r in failed], text)
        # A corrected lookup deserves human review even if a later quote was successful.
        mode = "draft" if failed or force_draft else route_mode(results, check, public_tools)
        return finish(TurnResult("reply", check.composed, mode,
                                 model_text=text, policy_refs=check.policy_refs, tool_refs=check.tool_refs))

    for _ in range(MAX_MODEL_CALLS):
        try:
            response = model.generate(system, contents, functions)
        except ProviderError as e:
            attempts.extend(asdict(a) for a in getattr(e, "attempts", []))
            return forced("provider_failure", "failed_lookup", [str(e)[:200]])
        model_calls += 1
        attempts.extend(asdict(a) for a in response.attempts)
        _add_usage(usage, response.usage)
        parts = response.content.get("parts", [])
        function_calls = [p["functionCall"] for p in parts if "functionCall" in p]

        if not function_calls:
            text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
            if not text:
                return forced("model_failure", "other", [f"empty_model_reply:{response.finish_reason}"])
            return reply_from_text(text)

        handoff = next((fc for fc in function_calls if fc.get("name") == "handoff"), None)
        if handoff is not None:
            args = handoff.get("args") or {}
            problem = toolspec.validate("handoff", args)
            calls.append({"name": "handoff", "args": args, "problem": problem})
            message = str(args.get("customer_message", "")).strip()
            problems = [problem] if problem else []
            lead = ""
            if message and leaks_reasoning(message):
                problems.append("handoff_message:english_in_arabic_reply")
            elif message:
                msg_check = compose(message, results, policy_map)
                if msg_check.ok:
                    lead = msg_check.composed + "\n"
                else:
                    problems += ["handoff_message:" + p for p in msg_check.problems]
            reason = args.get("reason") if args.get("reason") in toolspec.HANDOFF_REASONS else "other"
            result = TurnResult("handoff", lead + HANDOFF_NOTICE, "human", reason, "model", problems,
                                model_text=message, staff_summary=str(args.get("staff_summary", "")),
                                product_defect=args.get("product_defect") is True,
                                capability=str(args.get("capability", ""))[:80])
            if args.get("assistant_error") is True:
                result.severe = "wrong_claim"
            return finish(result)

        if any(fc.get("name") == "request_clearer_image" for fc in function_calls):
            calls.append({"name": "request_clearer_image", "args": {}})
            if not has_image:
                return forced("model_failure", "other", ["clearer_image_without_image"])
            # A fixed code template carrying no evidence: public mode may send it as it is.
            result = finish(TurnResult("reply", CLEARER_IMAGE_REQUEST, "automatic"))
            result.clearer_image = True
            return result

        request = next((fc for fc in function_calls if fc.get("name") == "request_contact_details"), None)
        if request is not None:
            args = request.get("args") or {}
            problem = toolspec.validate("request_contact_details", args)
            calls.append({"name": "request_contact_details", "args": {k: v for k, v in args.items()
                                                                      if k != "customer_message"}, "problem": problem})
            if signed_in:
                # The site already knows who this is: asking would only delay the colleague.
                return forced("model_failure", "other", ["contact_request_signed_in"])
            ask = CONTACT_AND_PROBLEM_REQUEST if args.get("ask_problem") is True else CONTACT_REQUEST
            message = str(args.get("customer_message") or "").strip()
            lead, refs, mode, problems = "", None, "automatic", [problem] if problem else []
            if message and leaks_reasoning(message):
                problems.append("contact_message:english_in_arabic_reply")
            elif message:
                msg_check = compose(message, results, policy_map)
                if msg_check.ok:
                    lead, refs = msg_check.composed + "\n\n", msg_check
                    mode = route_mode(results, msg_check, public_tools)
                else:
                    problems += ["contact_message:" + p for p in msg_check.problems]
            result = finish(TurnResult("reply", lead + ask, mode, problems=problems, model_text=message,
                                       policy_refs=refs.policy_refs if refs else [],
                                       tool_refs=refs.tool_refs if refs else []))
            result.contact_request = True
            return result

        contents.append(response.content)
        replies = []
        for fc in function_calls:
            name, args = fc.get("name", ""), fc.get("args") or {}
            if len(results) >= MAX_TOOL_CALLS:
                return forced("tool_cap", "other", ["tool_call_cap"])
            call_id = f"t{len(results) + 1}"
            problem = toolspec.validate(name, args)
            if problem:
                data = {"outcome": "unavailable", "answer": "تعذر تنفيذ الاستعلام بهذه المدخلات."}
            else:
                data = execute(name, args)
            data = dict(data)
            # The reason and page link are for the colleague and the composed reply, never the model.
            reason, actions = data.pop("handoff_reason", None), data.pop("actions", [])
            results[call_id] = ToolResult(call_id, name, data.get("outcome", "unavailable"), data.get("answer", ""), args,
                                          reason, actions)
            calls.append({"call_id": call_id, "name": name, "args": args, "problem": problem,
                          "outcome": results[call_id].outcome, **({"handoff_reason": reason} if reason else {})})
            payload = {"call_id": call_id, **data}
            reply = {"functionResponse": {"name": name, "response": payload}}
            if fc.get("id"):
                reply["functionResponse"]["id"] = fc["id"]
            replies.append(reply)
        contents.append({"role": "user", "parts": replies})

    if final_quote_available():
        corrected = ask_without_tools(
            "You have reached the lookup limit. Use exactly one "
            f"{{{{tool:{next(reversed(results))}}}}} placeholder if that answered quote matches "
            "the customer's latest choices. Do not write a price or call another tool. "
            "If uncertain, leave the reply empty."
        )
        if corrected:
            return reply_from_text(corrected, force_draft=True)
    return forced("tool_cap", "other", ["model_call_cap"])
