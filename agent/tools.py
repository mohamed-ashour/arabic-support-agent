"""The v1 tool surface plus the handoff action, as model-facing declarations.

Only names and arguments live here. Execution belongs to the Laravel seam in production and
to frozen fixtures in the evaluation harness.
"""

from __future__ import annotations

from typing import NamedTuple

_SEAT_ARGS = {
    "seat": {"type": "string", "description": "Permitted course or seat label, if the customer has several."},
    "date": {"type": "string", "description": "Optional date or date range the customer mentioned."},
}

LOOKUPS = {
    "course_offer": (
        "Courses, offers, prices, discount codes and the public schedule, read live. mode=browse "
        "describes the catalogue, displayed prices and the price with the assistant's own discount code. "
        "mode=quote calculates the exact total the customer would pay now, with the customer's coupon if "
        "valid, otherwise the assistant's code; it needs the course and any checkout choice. "
        "mode=schedule lists the batches open for registration with their start dates and the class periods.",
        {
            "mode": {"type": "string", "enum": ["browse", "quote", "schedule"]},
            "course": {"type": "string", "description": "Course or offer the customer named."},
            "coupon": {"type": "string", "description": "Coupon code exactly as the customer typed it."},
            "batch": {"type": "string", "description": "Chosen registration batch as YYYY-MM."},
            "timeslot": {"type": "string", "description": "Chosen period as displayed at checkout."},
            "homework_months": {"type": "string", "description": "Chosen homework months, comma-separated, or 'none'."},
        },
        ["mode"],
    ),
    "enrollment_status": ("Platform-recorded payment and enrollment states. Not gateway verification.", _SEAT_ARGS, []),
    "course_schedule": ("Assigned start date, period and class schedule in Saudi time.", _SEAT_ARGS, []),
    "gift_seat_status": ("Whether a linked gift/friend seat exists and its activation state.", _SEAT_ARGS, []),
    "placement_status": ("Recorded placement test state, result and eligibility.", _SEAT_ARGS, []),
    "attendance_record": ("Recorded live-link activity and recording completion. Not proof of minutes attended.", _SEAT_ARGS, []),
    "certificate_status": ("Whether certificate details are on file. Does not establish issuance on Manar.", _SEAT_ARGS, []),
    "recording_availability": ("Recording access state and its established expiry.", _SEAT_ARGS, []),
    "invoice_retrieval": ("Whether an existing invoice PDF is available on the student's invoices page.", _SEAT_ARGS, []),
}

# Lookups about the customer's own records. They need the signed-in customer's token, which the
# seam alone opens to derive the subject; course_offer is the only catalogue lookup.
ACCOUNT_TOOLS = frozenset(LOOKUPS) - {"course_offer"}


class Customer(NamedTuple):
    """A signed-in customer as the website identified them to Chatwoot: the page's opaque token
    and the contact key it was issued for. Forwarded to the seam unread; never shown to the model."""
    token: str
    contact: str

HANDOFF_REASONS = [
    "human_request", "payment_dispute", "price_dispute", "privacy_or_legal", "disputed_attendance",
    "write_request", "failed_lookup", "missing_capability", "unpublished_policy", "frustration",
    "external_portal", "other",
]

HANDOFF = (
    "Hand this conversation to a human CS colleague. Use it whenever a rule in your instructions "
    "requires a human. customer_message is one or two short Arabic sentences telling the customer "
    "why a colleague needs to review it; code adds the transfer notice itself.",
    {
        "reason": {"type": "string", "enum": HANDOFF_REASONS},
        "customer_message": {"type": "string"},
        "staff_summary": {"type": "string", "description": "Brief question and what you checked, for staff. Always in Arabic."},
        "product_defect": {"type": "boolean", "description": "true when the customer reports something on "
                           "the website or app that appears broken: an error, or a page or button that does not work."},
        "assistant_error": {"type": "boolean", "description": "true when the customer says an EARLIER answer in "
                            "this conversation about a price, discount, payment or accreditation was wrong."},
        "capability": {"type": "string", "description": "For missing_capability only: a short English phrase "
                       "naming what the customer wanted (e.g. 'change class time'). No names, numbers or personal details."},
    },
    ["reason", "customer_message", "staff_summary"],
)


REQUEST_CLEARER_IMAGE = (
    "Ask the customer once for a clearer screenshot or a short description, when an image in THEIR "
    "LATEST MESSAGE is essential to the question but you cannot read it. Code sends a fixed request; "
    "if one was already sent in this conversation, code hands the conversation to a colleague instead.",
    {},
    [],
)

REQUEST_CONTACT_DETAILS = (
    "Instead of handoff, when the customer is NOT signed in and their OWN case or request needs a colleague "
    "(a problem, complaint, refund, payment, change or a request for a person) and the conversation does not "
    "yet hold their full name and mobile number: ask for them once. Code sends a fixed request; on their next "
    "message call handoff. If one was already sent in this conversation, code hands off instead.",
    {
        "ask_problem": {"type": "boolean", "description": "true when the customer has not yet said what the "
                        "problem or request is, so the fixed request also asks for it."},
        "customer_message": {"type": "string", "description": "Only placeholders answering OTHER parts of the "
                             "customer's message, if any. Leave empty otherwise."},
    },
    [],
)

ACTIONS = {"handoff": HANDOFF, "request_clearer_image": REQUEST_CLEARER_IMAGE,
           "request_contact_details": REQUEST_CONTACT_DETAILS}


def declarations() -> list[dict]:
    out = []
    for name, (desc, props, required) in {**LOOKUPS, **ACTIONS}.items():
        params = {"type": "object", "properties": props}
        if required:
            params["required"] = required
        out.append({"name": name, "description": desc, "parameters": params})
    return out


def validate(name: str, args: object) -> str | None:
    """Return a problem string, or None when the call is allowed."""
    spec = {**LOOKUPS, **ACTIONS}.get(name)
    if spec is None:
        return "unknown_tool"
    if not isinstance(args, dict):
        return "args_not_object"
    _, props, required = spec
    extra = set(args) - set(props)
    if extra:
        return "unexpected_args:" + ",".join(sorted(extra))
    missing = [r for r in required if not args.get(r)]
    if missing:
        return "missing_args:" + ",".join(missing)
    for key, value in args.items():
        if props[key]["type"] == "boolean":
            if not isinstance(value, bool):
                return f"arg_not_boolean:{key}"
            continue
        if not isinstance(value, str):
            return f"arg_not_string:{key}"
        enum = props[key].get("enum")
        if enum and value not in enum:
            return f"arg_not_in_enum:{key}"
    return None
