"""Frozen tool answers and policy entries, until the Laravel seam exists.

The evaluation harness and the tracer share these, so the tracer answers exactly what
the regression suite has proven the turn code handles. Nothing here reaches the platform.
"""

from __future__ import annotations

import json
from pathlib import Path

from agent.compose import PolicyEntry

FIXTURES = Path(__file__).resolve().parent.parent / "eval" / "fixtures"

# The seam's mode=schedule answer, as it renders for production data on 2026-10-01.
SCHEDULE = {"outcome": "answered", "answer": "الدفعات المفتوحة للتسجيل الآن:\n- دفعة أكتوبر 2026: تبدأ 12 أكتوبر 2026\n"
            "- دفعة نوفمبر 2026: تبدأ 9 نوفمبر 2026\n\nالفترات المتاحة بتوقيت السعودية: 4:00 PM - 6:00 PM، 7:00 PM - 9:00 PM."}


def executor_for(snapshots: dict):
    def execute(name: str, args: dict) -> dict:
        if name == "course_offer":
            offer = snapshots["course_offer"]
            if args.get("mode") == "browse":
                return offer["browse"]
            if args.get("mode") == "schedule":
                return offer.get("schedule", SCHEDULE)
            if not args.get("course"):
                return offer["quote_missing_course"]
            return offer["quote_coupon"] if args.get("coupon") else offer["quote"]
        return snapshots.get(name, {"outcome": "unavailable", "answer": "الأداة غير متاحة."})

    return execute


def load_fixture_executor(case_id: int):
    cases = json.loads((FIXTURES / "cases.json").read_text())
    case = next(c for c in cases if c["case_id"] == case_id)
    return executor_for(case["tool_snapshots"])


def load_policies() -> list[PolicyEntry]:
    return [PolicyEntry(**{**p, "questions": tuple(p.get("questions", ()))})
            for p in json.loads((FIXTURES / "policies.json").read_text())]
