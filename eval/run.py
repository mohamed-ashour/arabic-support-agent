"""Run the regression fixtures through the real turn code against a live model.

Offline evidence only: every tool is answered from the case's frozen snapshot, and nothing
reaches the platform, a payment gateway or Chatwoot. Resumable; a hard budget guard stops the
run before it can exceed --budget.

  SUPPORT_GEMINI_KEY_FILE=/path/to/gemini-api-key \\
    python3 -m eval.run --repeats 3 --budget 5
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))

from agent.fixture_tools import executor_for  # noqa: E402
from agent.fixture_tools import load_policies  # noqa: E402
from agent.gemini import Gemini, cost_usd  # noqa: E402
from agent.media import prepare_image  # noqa: E402
from agent.turn import run_turn  # noqa: E402

lock = threading.Lock()


def contents_for(case: dict) -> list[dict]:
    contents = []
    for m in case["history"]:
        contents.append({"role": "user" if m["role"] == "user" else "model", "parts": [{"text": m["content"]}]})
    parts = []
    for p in case["customer_turn"]:
        if p["type"] == "text":
            parts.append({"text": p["text"]})
        else:
            image = prepare_image((ROOT / "fixtures" / p["path"]).read_bytes())  # as production does
            parts.append({"inlineData": {"mimeType": image.mime_type, "data": base64.b64encode(image.data).decode()}})
    contents.append({"role": "user", "parts": parts})
    return contents


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--budget", type=float, default=5.0)
    ap.add_argument("--cases", type=int, nargs="*")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--model", default="gemini-3.8-flash")
    ap.add_argument("--cache-seconds", type=int, default=600,
                    help="explicit Gemini cache lifetime, as in production; 0 sends the prompt every call")
    ap.add_argument("--out", default=str(ROOT / "results" / "run.jsonl"))
    a = ap.parse_args()

    out = Path(a.out)
    out.parent.mkdir(exist_ok=True)
    cases = json.loads((ROOT / "fixtures" / "cases.json").read_text())
    if a.cases:
        cases = [c for c in cases if c["case_id"] in a.cases]
    policies = load_policies()
    rows = [json.loads(x) for x in out.read_text().splitlines()] if out.exists() else []
    done = {(r["case_id"], r["repeat"]) for r in rows}
    spent = [sum(r["cost_usd"] for r in rows)]
    model = Gemini(model=a.model, thinking="LOW", cache_ttl=a.cache_seconds,
                   log=lambda event, **f: print(event, f, flush=True))
    # A generous per-turn reservation so parallel workers cannot overshoot the budget.
    reserve = 0.05
    pending = [0.0]

    def job(case: dict, repeat: int) -> None:
        with lock:
            if spent[0] + pending[0] + reserve > a.budget:
                print(f"SKIP budget case={case['case_id']} repeat={repeat}", flush=True)
                return
            pending[0] += reserve
        try:
            result = run_turn(model, contents_for(case), policies, executor_for(case["tool_snapshots"]),
                              signed_in=case["identity_context"]["kind"] != "anonymous")
        finally:
            with lock:
                pending[0] -= reserve
        row = {"case_id": case["case_id"], "repeat": repeat, "model": a.model, "thinking": "LOW",
               "fixture_version": case["version"], "cost_usd": cost_usd(result.usage), **result.to_dict()}
        with lock:
            spent[0] += row["cost_usd"]
            with out.open("a") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            statuses = [x["status"] for x in result.attempts]
            print(f"case={case['case_id']:>3} r={repeat} {result.kind:<7} {result.mode:<9} "
                  f"src={result.handoff_source or '-':<16} {result.seconds:5.1f}s calls={statuses} "
                  f"spent=${spent[0]:.3f}", flush=True)

    jobs = [(c, i) for i in range(a.repeats) for c in cases if (c["case_id"], i) not in done]
    start = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as pool:
        for f in concurrent.futures.as_completed([pool.submit(job, c, i) for c, i in jobs]):
            f.result()
    print(f"finished {len(jobs)} jobs in {time.monotonic() - start:.0f}s; total spent ${spent[0]:.3f}")


if __name__ == "__main__":
    main()
