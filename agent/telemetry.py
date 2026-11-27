"""What the owner is told: minimal turn traces, a failure-rate alert and a daily digest.

Every record is a JSON object passed to ``emit``, which prints it and ships it to Cloud Logging;
alert policies there email the owner. A trace
holds counts, codes and outcomes only: never message text, a staff summary, tool arguments, an
image or a phone number. Any run of seven or more digits that still slips into a logged string is
masked.

Daily figures are counters in Redis (database 1, beside the kill switch), so a restart or a
deploy loses nothing. Monitoring is best-effort: a store failure here never touches a turn.
"""

from __future__ import annotations

import math
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable

from agent.gemini import cost_usd, tokens
from agent.turn import TurnResult

SAUDI_TIME = timezone(timedelta(hours=3))
DIGEST_HOUR = 7  # Saudi time: yesterday's digest goes out once the day is over and people are up
STATS_TTL = 8 * 86400
MODEL_FAILURES = {"provider_failure", "model_failure"}
TOOL_FAILURES = {"unavailable"}  # not_found and human_required are answers, not failures
_NOT_PLAIN_ENGLISH = re.compile(r"[^a-z ]+")
_LONG_NUMBER = re.compile(r"[0-9٠-٩۰-۹][0-9٠-٩۰-۹\s\-]{5,}[0-9٠-٩۰-۹]")


def redact(value):
    """Mask any run of seven or more digits (phones, IDs, order numbers) in logged strings."""
    if isinstance(value, str):
        return _LONG_NUMBER.sub(lambda m: "[number]" if sum(c.isdigit() for c in m.group()) >= 7 else m.group(), value)
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


def plain_capability(phrase: str) -> str:
    """The model's free-text capability label, reduced to plain lowercase English words.

    It is the one model-written string that reaches logs and the digest, so anything that could
    carry a name, a number or Arabic customer wording is removed rather than trusted.
    """
    return " ".join(_NOT_PLAIN_ENGLISH.sub(" ", phrase.lower()).split())[:40].strip()


@dataclass
class Observation:
    conversation_id: object
    message_id: object
    outcome: str
    result: TurnResult | None
    attachments: list[str]
    seconds: float = 0.0  # the whole message, Chatwoot calls included; 0 means use the turn's own time

    @property
    def latency(self) -> float:
        return self.seconds or (self.result.seconds if self.result else 0.0)


class Monitor:
    def __init__(self, store, emit: Callable[[dict], None], version: str, clock: Callable[[], float] = time.time,
                 window_minutes: int = 30, min_calls: int = 10, threshold: float = 0.2, cooldown: int = 3600):
        self.store = store
        self.emit = emit
        self.version = version
        self.clock = clock
        self.window_minutes = window_minutes
        self.min_calls = min_calls
        self.threshold = threshold
        self.cooldown = cooldown

    # --- per turn -------------------------------------------------------------------------

    def observe(self, obs: Observation) -> None:
        r = obs.result
        trace = {"event": "turn", "version": self.version, "conversation_id": obs.conversation_id,
                 "message_id": obs.message_id, "outcome": obs.outcome, "attachments": obs.attachments}
        if r is not None:
            tokens_in, tokens_out = tokens(r.usage)
            trace.update(kind=r.kind, mode=r.mode, seconds=round(obs.latency, 2), model_calls=r.model_calls,
                         tokens_in=tokens_in, tokens_out=tokens_out,
                         cost_usd=round(cost_usd(r.usage), 6), handoff_reason=r.handoff_reason,
                         handoff_source=r.handoff_source, problems=[p[:120] for p in r.problems],
                         capability=plain_capability(r.capability) or None, severe=r.severe,
                         tools=[{"name": c["name"], "outcome": c["outcome"]} for c in r.tool_calls if "outcome" in c])
        # Empty fields are dropped to keep the line short; attachments stay, even when there are none.
        self.emit(redact({k: v for k, v in trace.items() if k == "attachments" or v not in (None, [], "")}))
        if obs.outcome.startswith("ignored"):
            return
        try:
            self._count(obs)
            self._check_failure_rate()
        except Exception as e:
            self.emit({"event": "monitor_store_error", "error": type(e).__name__})

    def _calls(self, obs: Observation) -> tuple[int, int]:
        """(calls, failures) for the failure rate: model calls plus tool calls."""
        r = obs.result
        if obs.outcome == "error":
            return 1, 1
        if r is None:
            return 0, 0
        tools = [c for c in r.tool_calls if "outcome" in c]
        failed = sum(c["outcome"] in TOOL_FAILURES for c in tools)
        calls = r.model_calls + len(tools)
        if r.handoff_source in MODEL_FAILURES:
            calls, failed = calls + 1, failed + 1
        return calls, failed

    def _count(self, obs: Observation) -> None:
        now = self.clock()
        day = self._stats_key(datetime.fromtimestamp(now, SAUDI_TIME).date())
        calls, failed = self._calls(obs)
        minute = f"fw:{int(now // 60)}"
        if calls:
            self.store.hincrby(minute, "calls", calls, 2 * 3600)
        if failed:
            self.store.hincrby(minute, "failures", failed, 2 * 3600)

        fields = Counter({"messages": 1, f"outcome:{obs.outcome.split(':')[0]}": 1, "calls": calls, "failures": failed})
        r = obs.result
        if r is not None:
            fields["spend_micro_usd"] += round(cost_usd(r.usage) * 1e6)
            if r.model_calls:
                fields[f"lat:{min(math.ceil(obs.latency * 2) / 2, 60):g}"] += 1
            for c in r.tool_calls:
                if "outcome" in c:
                    fields[f"endpoint:{self.version}:{c['name']}"] += 1
            if r.kind == "handoff" and obs.outcome in ("handoff", "routing_failed"):
                fields[f"handoff:{r.handoff_reason}"] += 1
                if r.handoff_reason == "missing_capability":
                    fields[f"capability:{self._capability(r)}"] += 1
        for field, amount in fields.items():
            if amount:
                self.store.hincrby(day, field, amount, STATS_TTL)

    @staticmethod
    def _capability(r: TurnResult) -> str:
        if r.handoff_source == "guard" and r.problems:
            return r.problems[0]  # a code, e.g. attachment:audio
        return plain_capability(r.capability) or "unspecified"

    def _check_failure_rate(self) -> None:
        now_minute = int(self.clock() // 60)
        calls = failures = 0
        for m in range(now_minute - self.window_minutes + 1, now_minute + 1):
            bucket = self.store.hgetall(f"fw:{m}")
            calls += int(bucket.get("calls", 0))
            failures += int(bucket.get("failures", 0))
        if calls < self.min_calls or failures / calls < self.threshold:
            return
        # At most one alert per cooldown period, keyed by period so it needs no expiry semantics.
        if self.store.set_nx(f"alert:failure_rate:{int(self.clock() // self.cooldown)}", 2 * self.cooldown):
            self.emit({"event": "alert", "severity": "ALERT", "kind": "failure_rate", "version": self.version,
                       "failures": failures, "calls": calls, "window_minutes": self.window_minutes,
                       "rate": round(failures / calls, 3)})

    # --- daily digest ---------------------------------------------------------------------

    @staticmethod
    def _stats_key(day: date) -> str:
        return f"stats:{day:%Y%m%d}"

    def maybe_send_digest(self) -> None:
        """Called every minute; sends yesterday's digest once, after 07:00 Saudi time."""
        try:
            now = datetime.fromtimestamp(self.clock(), SAUDI_TIME)
            if now.hour < DIGEST_HOUR:
                return
            day = now.date() - timedelta(days=1)
            if not self.store.set_nx(f"digest:sent:{day:%Y%m%d}", 3 * 86400):
                return
            self.emit(self.digest(day))
        except Exception as e:
            self.emit({"event": "monitor_store_error", "error": type(e).__name__})

    def digest(self, day: date) -> dict:
        stats = {k: int(v) for k, v in self.store.hgetall(self._stats_key(day)).items()}

        def group(prefix: str) -> Counter:
            return Counter({k[len(prefix):]: v for k, v in stats.items() if k.startswith(prefix)})

        def listing(counts: Counter) -> str:
            return ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))) or "none"

        calls, failures = stats.get("calls", 0), stats.get("failures", 0)
        latency = group("lat:")
        total = sum(latency.values())
        p95 = "n/a"
        if total:
            rank, seen = math.ceil(0.95 * total), 0
            for bucket in sorted(latency, key=float):
                seen += latency[bucket]
                if seen >= rank:
                    p95 = bucket
                    break
        versions: dict[str, Counter] = {}
        for key, count in group("endpoint:").items():
            version, _, endpoint = key.partition(":")
            versions.setdefault(version, Counter())[endpoint] = count
        record = {
            "event": "daily_digest", "severity": "NOTICE", "version": self.version, "day": day.isoformat(),
            "messages": str(stats.get("messages", 0)),
            "outcomes": listing(group("outcome:")),
            "failure_rate": f"{(failures / calls if calls else 0):.1%} ({failures} of {calls} calls)",
            "p95_seconds": p95,
            "spend_usd": f"{stats.get('spend_micro_usd', 0) / 1e6:.4f}",
            "handoffs": listing(group("handoff:")),
            "missing_capabilities": listing(group("capability:")),
            "versions": "; ".join(f"{v}: {listing(c)}" for v, c in sorted(versions.items())) or "none",
        }
        return record
