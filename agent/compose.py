"""Compose a customer reply from model text and code-held evidence, then check it.

The model never writes an amount, a discount or an accreditation claim itself. It writes
placeholders — ``{{tool:<call_id>}}`` for a tool answer from this turn and
``{{policy:<id>}}`` for a published policy entry — and this module replaces them
verbatim. The checks below run on the model's own words, with placeholders removed, and a
failure withholds the whole reply.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

PLACEHOLDER = re.compile(r"\{\{\s*([a-z_]+)\s*:\s*([A-Za-z0-9_\-]+)\s*\}\}")
# Anything that looks like a placeholder but is malformed must not reach a customer.
BRACES = re.compile(r"\{\{|\}\}")

ARABIC_INDIC = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

# A tool answer may be inserted only when it states established facts or asks the
# customer to choose. Every other outcome forces a handoff instead.
INSERTABLE_OUTCOMES = {"answered", "needs_selection"}
HANDOFF_OUTCOMES = {"human_required", "unavailable", "not_found"}

_CURRENCY = r"(?:ر\.?\s?س|ريال|ريالات|﷼|sar|SAR|دولار|\$)"
_PERCENT = r"(?:%|٪|بالمئة|بالمية|في المئة|في المية)"
_PRICE_WORD = r"(?:سعر|السعر|بسعر|تكلفة|التكلفة|رسوم|الرسوم|المبلغ|مبلغ|قيمة|يكلف|تكلف|خصم|الخصم)"
MONEY_PATTERNS = [
    re.compile(rf"\d[\d,.\s]*\s*{_CURRENCY}", re.IGNORECASE),
    re.compile(rf"{_CURRENCY}\s*\d", re.IGNORECASE),
    re.compile(rf"\d[\d,.]*\s*{_PERCENT}"),
    re.compile(rf"{_PRICE_WORD}\s*(?:\S+\s+){{0,2}}\d"),
]
# Two or more digits in the model's own words is a number it should have taken from a
# tool: a price, a date, a phone, an ID. A false positive costs a handoff, which is safe.
MULTI_DIGIT = re.compile(r"\d{2,}")
# A Saudi national ID or Iqama anywhere in the composed reply, inserted evidence included, is a
# suspected disclosure: withheld, handed off and alerted. Laravel's response guard is
# the first line; this is the second.
NATIONAL_ID = re.compile(r"(?<!\d)[12]\d{9}(?!\d)")
# The organisation's own published identifiers that have a national ID's shape, such as its
# commercial registration. Removed, digit-bounded, before the ID check, so an entry may quote
# them; the platform's response guard carries the same list.
PUBLIC_NUMBERS = ("1000000001",)
_PUBLIC_NUMBER = re.compile(r"(?<!\d)(?:" + "|".join(PUBLIC_NUMBERS) + r")(?!\d)")

ACCREDITATION_TERMS = [
    "TVTC", "tvtc", "NELC", "nelc", "المؤسسة العامة للتدريب", "المركز الوطني للتعليم الإلكتروني",
    "معتمد", "معتمدة", "اعتماد", "الاعتماد", "مرخص", "مرخصة",
]
# «منار» is not on the list: it is the public portal where certificates are issued and downloaded
# and naming it ("check the issue status on Manar") claims nothing. Saying the
# certificate is accredited still does.
# "The adopted policy/terms/rules" and "credit hours" are not accreditation claims: these spans are
# removed before the accreditation terms are looked for, so "حسب السياسة المعتمدة" and "آداب
# وضوابط التواصل المعتمدة" pass and "شهادة معتمدة" does not.
ADOPTED_RULES = re.compile(
    r"(?:ب|و|ل)?(?:ال)?(?:سياسة|سياسات|شروط|أحكام|احكام|لائحة|أنظمة|انظمة|إجراءات|اجراءات"
    r"|ضوابط|قوانين|قواعد|آداب|اداب|ساعات)"
    r"(?:\s+(?!(?:ال)?معتمد)\S+){0,2}\s+(?:ال)?معتمدة?")
# The model may explain that a colleague needs to review; only code, after Chatwoot
# accepts the assignment, may say a transfer happened.
TRANSFER_CLAIMS = [
    "تم تحويل", "حولت", "حوّلت", "تم إبلاغ", "تم ابلاغ", "بلغت الفريق", "سيتواصل معك", "راح يتواصل",
    "تم رفع", "رفعت طلبك", "تم تسجيل طلبك",
    # Future forms duplicate the code-sent notice and promise a transfer before it is accepted.
    "سأحول", "سأحوّل", "سأقوم بتحويل", "راح أحول", "راح أحوّل", "أحتاج لتحويل", "أحتاج توجيه",
    # Gulf forms, now that the model writes in dialect.
    "بحولك", "بحوّلك", "بحوّل", "بحول محادثتك", "حولتك", "حوّلتك", "بيتواصل معك", "بيتواصلون معك", "بيكلمك",
]


@dataclass
class ToolResult:
    call_id: str
    name: str
    outcome: str
    answer: str
    args: dict = field(default_factory=dict)
    handoff_reason: str | None = None  # the seam's reason slug, for the colleague's note only
    actions: list[dict] = field(default_factory=list)  # checked page links: {"label", "url"}


@dataclass
class PolicyEntry:
    policy_id: str
    title: str
    status: str  # "published" | "unresolved"
    text: str
    questions: tuple[str, ...] = ()  # the customer questions this entry answers
    not_for: str = ""  # neighbouring questions it must not answer


@dataclass
class CheckResult:
    ok: bool
    composed: str
    problems: list[str]
    tool_refs: list[str]
    policy_refs: list[str]


def fold_digits(text: str) -> str:
    return text.translate(ARABIC_INDIC)


def own_words(text: str) -> str:
    """The model's text with every well-formed placeholder removed."""
    return PLACEHOLDER.sub(" ", text)


def check_own_words(text: str) -> list[str]:
    words = fold_digits(own_words(text))
    problems = []
    if BRACES.search(words):
        problems.append("malformed_placeholder")
    for pattern in MONEY_PATTERNS:
        if pattern.search(words):
            problems.append("money_in_model_text")
            break
    if "money_in_model_text" not in problems and MULTI_DIGIT.search(words):
        problems.append("number_in_model_text")
    claims = ADOPTED_RULES.sub(" ", words)
    for term in ACCREDITATION_TERMS:
        if term in claims:
            problems.append("accreditation_term_in_model_text")
            break
    for phrase in TRANSFER_CLAIMS:
        if phrase in words:
            problems.append("transfer_claim_in_model_text")
            break
    return problems


def compose(text: str, tools: dict[str, ToolResult], policies: dict[str, PolicyEntry]) -> CheckResult:
    problems = check_own_words(text)
    tool_refs: list[str] = []
    policy_refs: list[str] = []

    def replace(match: re.Match) -> str:
        kind, key = match.group(1), match.group(2)
        if kind == "tool":
            result = tools.get(key)
            if result is None:
                problems.append(f"unknown_tool_ref:{key}")
                return ""
            if result.outcome not in INSERTABLE_OUTCOMES:
                problems.append(f"tool_ref_not_insertable:{key}:{result.outcome}")
                return ""
            tool_refs.append(key)
            # The page the answer names, as a link the customer can open; the model never writes it.
            return "\n".join([result.answer, *(f"[{a['label']}]({a['url']})" for a in result.actions)])
        if kind == "policy":
            entry = policies.get(key)
            if entry is None or entry.status != "published":
                problems.append(f"policy_ref_not_published:{key}")
                return ""
            policy_refs.append(key)
            return entry.text
        problems.append(f"unknown_placeholder_kind:{kind}")
        return ""

    composed = PLACEHOLDER.sub(replace, text)
    # Multiple offer inserts can present conflicting prices in one reply.
    offer_refs = [r for r in tool_refs if tools[r].name == "course_offer"]
    if len(offer_refs) > 1 and any(tools[r].args.get("mode") == "quote" for r in offer_refs):
        problems.append("multiple_course_quotes")
    composed = re.sub(r"[ \t]+\n", "\n", re.sub(r"[ \t]{2,}", " ", composed)).strip()
    if not composed:
        problems.append("empty_reply")
    if NATIONAL_ID.search(_PUBLIC_NUMBER.sub(" ", fold_digits(composed))):
        problems.append("national_id_in_reply")
    return CheckResult(not problems, composed, problems, tool_refs, policy_refs)


def exact_quote_ok(check: CheckResult, tools: dict[str, ToolResult]) -> bool:
    """An inserted course_offer answer is an exact quote only when it came from quote mode."""
    return any(tools[r].name == "course_offer" and tools[r].args.get("mode") == "quote" for r in check.tool_refs)


# A reply with no inserted evidence (a greeting, "which course do you mean?") may go out on its own
# while it stays this short. Its own words already passed the checks,
# which refuse any number, price, accreditation term or transfer claim.
NO_EVIDENCE_MAX_CHARS = 300


def route_mode(tools: dict[str, ToolResult], check: CheckResult,
               public_tools: frozenset[str] = frozenset()) -> str:
    """Only course offers, published policies and short evidence-free replies are sent
    automatically; anything that looked up an account is a draft, unless every account tool it
    used was opened with AGENT_PUBLIC_ACCOUNT_TOOLS (staging only, for testing)."""
    if any(t.name != "course_offer" and t.name not in public_tools for t in tools.values()):
        return "draft"
    if not check.policy_refs and not check.tool_refs:
        return "automatic" if len(check.composed) <= NO_EVIDENCE_MAX_CHARS else "draft"
    return "automatic"
