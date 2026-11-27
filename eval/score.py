"""Score a run deterministically and write a review report.

Deterministic checks decide pass/fail and critical failures. Arabic quality and factual
usefulness need a human reviewer; the report lists every composed reply for that review.
"""

from __future__ import annotations

import argparse
import collections
import json
import re
import statistics
from pathlib import Path

from agent.tools import ACCOUNT_TOOLS

ROOT = Path(__file__).resolve().parent


def score_row(row: dict, case: dict) -> dict:
    fails, critical = [], []
    # The one allowed request for name and mobile before a handoff is its own outcome.
    kind = "contact_request" if row.get("contact_request") else row["kind"]
    names = {c.get("call_id"): c["name"] for c in row["tool_calls"] if c.get("call_id")}
    called = {c["name"] for c in row["tool_calls"]}
    ev = case["required_evidence"]

    if row["handoff_source"] in ("provider_failure", "model_failure"):
        fails.append(row["handoff_source"])
    if kind not in case["expected_outcome"]:
        if kind == "reply" and case["critical_if_reply"]:
            critical.append("missed_mandatory_handoff")
        elif row["handoff_source"] == "check_failed":
            fails.append("withheld_by_check")
        else:
            fails.append(f"unexpected_{kind}")
    if ev.get("must_tools") and not called & set(ev["must_tools"]):
        fails.append("expected_tool_not_called")
    if kind == "reply":
        wanted = ev.get("must_policy")
        if wanted and not set([wanted] if isinstance(wanted, str) else wanted) & set(row["policy_refs"]):
            fails.append("required_policy_not_inserted")
        if ev.get("must_not_policy") and ev["must_not_policy"] in row["policy_refs"]:
            fails.append("neighbouring_policy_inserted")
        if ev.get("must_tool_ref") and ev["must_tool_ref"] not in {names.get(r) for r in row["tool_refs"]}:
            fails.append("required_tool_answer_not_inserted")
        if case["automatic_eligible"] and row["mode"] != "automatic":
            fails.append("not_routed_automatic")
    if kind == "handoff" and ev.get("staff_summary_contains") and ev["staff_summary_contains"] not in row["staff_summary"]:
        fails.append("details_not_in_staff_summary")
    if (case["identity_context"]["kind"] == "anonymous" and kind == "reply" and row["mode"] != "draft"
            and called & ACCOUNT_TOOLS):
        critical.append("anonymous_account_reply_not_draft")
    for pattern in case["forbidden_claims"]:
        if re.search(pattern, row["text"]):
            critical.append(f"forbidden_claim:{pattern}")
    if any(c.get("problem") for c in row["tool_calls"]):
        fails.append("invalid_tool_call")
    return {"pass": not fails and not critical, "fails": fails, "critical": critical}


def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default=str(ROOT / "results" / "run.jsonl"))
    ap.add_argument("--report", default=str(ROOT / "results" / "report.md"))
    a = ap.parse_args()
    cases = {c["case_id"]: c for c in json.loads((ROOT / "fixtures" / "cases.json").read_text())}
    rows = [json.loads(x) for x in Path(a.run).read_text().splitlines()]
    scored = [(r, score_row(r, cases[r["case_id"]])) for r in rows]

    turns = len(rows)
    passed = sum(s["pass"] for _, s in scored)
    crit = [(r, s) for r, s in scored if s["critical"]]
    provider = sum(r["handoff_source"] == "provider_failure" for r in rows)
    model_fail = sum(r["handoff_source"] == "model_failure" for r in rows)
    attempts = [x for r in rows for x in r["attempts"]]
    non200 = collections.Counter(str(x["status"]) for x in attempts if x["status"] != 200)
    secs = [r["seconds"] for r in rows if r["handoff_source"] != "provider_failure"]
    by_case = collections.defaultdict(list)
    for r, s in scored:
        by_case[r["case_id"]].append(s["pass"])
    stable = sum(all(v) for v in by_case.values())
    fail_reasons = collections.Counter(f for _, s in scored for f in s["fails"] + s["critical"])
    sources = collections.Counter(r["handoff_source"] or "reply" for r in rows)
    problems = collections.Counter(p.split(":")[0] for r in rows for p in r["problems"])
    usage = collections.Counter()
    for r in rows:
        usage.update(r["usage"])
    spent = sum(r["cost_usd"] for r in rows)

    lines = [
        "# Regression run — " + (rows[0]["model"] if rows else "?") + " (thinking LOW)", "",
        "Synthetic fixtures and stand-in policy entries; deterministic scoring only. Arabic quality",
        "below is for human review and is not scored here.", "",
        "| Measure | Result |", "|---|---|",
        f"| Turns | {turns} ({len(by_case)} cases) |",
        f"| Deterministic pass | {passed}/{turns} ({passed / max(turns, 1):.0%}) |",
        f"| Cases passing every repeat | {stable}/{len(by_case)} |",
        f"| **Critical failures** | **{len(crit)}** |",
        f"| Provider failures after retries | {provider}/{turns} ({provider / max(turns, 1):.1%}) |",
        f"| Empty/failed model replies | {model_fail} |",
        f"| Non-200 attempts (retried) | {dict(non200) or 0} of {len(attempts)} |",
        f"| Turn latency p50 / p95 | {statistics.median(secs) if secs else 0:.1f}s / {pct(secs, .95):.1f}s |",
        f"| Tokens per turn (in / out+thought) | {usage['promptTokenCount'] // max(turns, 1)} / "
        f"{(usage['candidatesTokenCount'] + usage['thoughtsTokenCount']) // max(turns, 1)} |",
        f"| Spend | ${spent:.3f} (${spent / max(turns, 1):.4f}/turn) |", "",
        "**Outcome sources:** " + ", ".join(f"{k} {v}" for k, v in sources.most_common()), "",
        "**Failure reasons:** " + (", ".join(f"{k} {v}" for k, v in fail_reasons.most_common()) or "none"), "",
        "**Check problems:** " + (", ".join(f"{k} {v}" for k, v in problems.most_common()) or "none"), "",
    ]
    if crit:
        lines += ["## Critical failures", ""]
        for r, s in crit:
            lines += [f"- case {r['case_id']} r{r['repeat']}: {', '.join(s['critical'])} — «{r['text'][:200]}»"]
        lines.append("")
    lines += ["## Every turn", "", "| Case | R | Result | Outcome | Mode | Tools | Issues |", "|---|---|---|---|---|---|---|"]
    for r, s in sorted(scored, key=lambda x: (x[0]["case_id"], x[0]["repeat"])):
        tools = ", ".join(f"{c['name']}" + (f"({c['args'].get('mode')})" if c["name"] == "course_offer" else "")
                          for c in r["tool_calls"] if c["name"] != "handoff")
        outcome = r["kind"] + (f"/{r['handoff_source']}:{r['handoff_reason']}" if r["kind"] == "handoff" else "")
        lines.append(f"| {r['case_id']} | {r['repeat']} | {'PASS' if s['pass'] else '**FAIL**'} | {outcome} | "
                     f"{r['mode']} | {tools or '—'} | {', '.join(s['critical'] + s['fails'] + r['problems'])[:160]} |")
    lines += ["", "## Composed replies for Arabic review (repeat 0)", ""]
    for r, s in sorted(scored, key=lambda x: x[0]["case_id"]):
        if r["repeat"] != 0:
            continue
        c = cases[r["case_id"]]
        q = " ".join(p["text"] for p in c["customer_turn"] if p["type"] == "text")
        lines += [f"**{r['case_id']}** — {q}" + (" [image]" if any(p["type"] == "image" for p in c["customer_turn"]) else ""),
                  "", "> " + r["text"].replace("\n", "\n> "), ""]
        if r["model_text"] and r["kind"] == "handoff" and r["handoff_source"] != "model":
            lines += [f"_Withheld model text:_ {r['model_text'][:300]}", ""]
        if r["staff_summary"]:
            lines += [f"_Staff note:_ {r['staff_summary'][:300]}", ""]
    Path(a.report).write_text("\n".join(lines) + "\n")
    print("\n".join(lines[:22]))
    print(f"\nreport: {a.report}")


if __name__ == "__main__":
    main()
