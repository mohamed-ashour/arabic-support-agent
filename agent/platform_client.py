"""Signed, read-only Laravel seam client. No customer records leave this boundary."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Callable

from agent.compose import PolicyEntry
from agent.tools import ACCOUNT_TOOLS, LOOKUPS, Customer

OUTCOMES = {"answered", "needs_selection", "not_found", "unavailable", "human_required"}
UNAVAILABLE = {"outcome": "unavailable", "answer": "تعذر التحقق الآن. سيتابع معك أحد الزملاء."}
# One Laravel endpoint per lookup: the tool name with dashes.
ENDPOINTS = {name: "/api/agent/v1/" + name.replace("_", "-") for name in LOOKUPS}
# A seam's handoff reason is a slug for the colleague's note, never free text.
HANDOFF_REASON = re.compile(r"[a-z][a-z_]{0,39}")
# A page link may only open the student's learning page on the platform itself: no host, query or
# digits, so it can never carry an id or point at a file. The page is /my-learning on production
# and /student/my-learning on staging.
ACTION_PATH = re.compile(r"(?:/student)?/my-learning")
ACTION_LABEL = re.compile(r"[^\[\]()<>{}\\\n]{1,40}")
MAX_ACTIONS = 2


class PlatformClient:
    def __init__(self, base_url: str, secret: str, version: str):
        if not base_url.startswith("https://") or not secret or not version:
            raise ValueError("Laravel seam needs an HTTPS URL, signing secret and version")
        self.base_url = base_url.rstrip("/")
        self.secret = secret.encode()
        self.version = version

    def _call(self, method: str, path: str, data: dict | None = None) -> dict:
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode() if data is not None else b""
        timestamp = str(int(time.time()))
        payload = "\n".join([method, path, timestamp, self.version, hashlib.sha256(body).hexdigest()])
        signature = hmac.new(self.secret, payload.encode(), hashlib.sha256).hexdigest()
        request = urllib.request.Request(self.base_url + path, data=body if method == "POST" else None,
                                         headers={"Content-Type": "application/json", "X-Agent-Timestamp": timestamp,
                                                  "X-Agent-Version": self.version, "X-Agent-Signature": signature},
                                         method=method)
        for attempt in range(2):
            try:
                with urllib.request.urlopen(request, timeout=3) as response:
                    value = json.loads(response.read())
                return value if isinstance(value, dict) else UNAVAILABLE
            except urllib.error.HTTPError as error:
                error.close()
                return UNAVAILABLE
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt:
                    return UNAVAILABLE
            except (ValueError, UnicodeError):
                return UNAVAILABLE
        return UNAVAILABLE

    def execute(self, name: str, args: dict, customer: Customer | None = None) -> dict:
        """Run one lookup. An account tool forwards the customer's token and contact key unread;
        the seam derives the subject from them and may add a ``session`` verdict, which is for
        labelling only and must never reach the model."""
        path = ENDPOINTS.get(name)
        if path is None or (name in ACCOUNT_TOOLS and customer is None):
            return UNAVAILABLE
        body = ({**args, "customer_token": customer.token, "customer_contact": customer.contact}
                if name in ACCOUNT_TOOLS else args)
        result = self._call("POST", path, body)
        if result.get("outcome") not in OUTCOMES or not isinstance(result.get("answer"), str) or not result.get("checked_at"):
            return UNAVAILABLE
        out = {"outcome": result["outcome"], "answer": result["answer"], "checked_at": result["checked_at"]}
        reason = result.get("handoff_reason")
        if isinstance(reason, str) and HANDOFF_REASON.fullmatch(reason):
            out["handoff_reason"] = reason
        actions = self._actions(result.get("actions"))
        if actions:
            out["actions"] = actions
        session = result.get("session")
        if isinstance(session, dict) and isinstance(session.get("staff_session"), bool):
            out["session"] = {"staff_session": session["staff_session"]}
        return out

    def _actions(self, raw) -> list[dict]:
        """The seam's page links as absolute links on the platform host; anything else is dropped."""
        if not isinstance(raw, list):
            return []
        links = []
        for action in raw:
            if (isinstance(action, dict) and isinstance(action.get("label"), str) and isinstance(action.get("path"), str)
                    and ACTION_LABEL.fullmatch(action["label"]) and ACTION_PATH.fullmatch(action["path"])):
                links.append({"label": action["label"], "url": self.base_url + action["path"]})
        return links[:MAX_ACTIONS]

    def policies(self) -> list[PolicyEntry]:
        result = self._call("GET", "/api/agent/v1/policy")
        if result.get("outcome") != "answered" or not isinstance(result.get("entries"), list):
            raise RuntimeError("policy_unavailable")
        entries = []
        for row in result["entries"]:
            if (not isinstance(row, dict) or not isinstance(row.get("id"), int) or row["id"] < 1
                    or not isinstance(row.get("title"), str) or not row["title"]
                    or not isinstance(row.get("text"), str) or not row["text"]):
                raise RuntimeError("policy_invalid")
            # Questions and exclusions are optional: an entry without them is matched by title.
            questions = row.get("questions") if isinstance(row.get("questions"), list) else []
            not_for = row.get("not_for") if isinstance(row.get("not_for"), str) else ""
            entries.append(PolicyEntry(policy_id=str(row["id"]), title=row["title"],
                                       status="published", text=row["text"],
                                       questions=tuple(q.strip() for q in questions if isinstance(q, str) and q.strip()),
                                       not_for=not_for.strip()))
        return entries


class PolicyCache:
    """The published policy list, fetched at most once per ``ttl`` seconds instead of every turn.

    A publish or unpublish in the editor therefore reaches the bot within ``ttl``. A failed fetch
    raises exactly as before (the turn goes to people) and is retried on the next turn; a stale
    list is never served past its ``ttl``.
    """

    def __init__(self, fetch: Callable[[], list[PolicyEntry]], ttl: float = 60, clock=time.monotonic):
        self.fetch = fetch
        self.ttl = ttl
        self.clock = clock
        self.lock = threading.Lock()
        self.value: list[PolicyEntry] | None = None
        self.expires = 0.0

    def __call__(self) -> list[PolicyEntry]:
        with self.lock:  # concurrent turns share one fetch
            if self.value is None or self.clock() >= self.expires:
                self.value = None
                self.value = self.fetch()
                self.expires = self.clock() + self.ttl
            return self.value
