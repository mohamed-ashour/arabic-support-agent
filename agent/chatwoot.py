"""Chatwoot's application API and AgentBot webhook signature, standard library only.

Two tokens, because Chatwoot (v4.17.1 and the pinned v4.18.0) lets an AgentBot token call only a short list of endpoints
(``AccessTokenAuthHelper::BOT_ACCESSIBLE_ENDPOINTS``): conversation show / toggle_status /
toggle_typing_status, message create, assignment create and labels. Reading the message thread
is not on it, so a dedicated agent-role user, a member of the Website inbox only, reads the
thread. Everything the customer or staff see is written with the bot token, so it is attributed
to the bot.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlsplit

SIGNATURE_TOLERANCE_SECONDS = 300
# Chatwoot's message_type enum. The REST API sends the integer, the webhook the name.
INCOMING, OUTGOING = 0, 1
MESSAGE_TYPES = {"incoming": INCOMING, "outgoing": OUTGOING, "activity": 2, "template": 3}
# An attachment's data_url is Rails' blob redirect; it lands on Active Storage's disk route, or on
# a signed GCS URL once storage moves to the bucket. Nothing else is ever fetched.
ACTIVE_STORAGE_PATH = "/rails/active_storage/"
EXTERNAL_STORAGE_HOSTS = {"storage.googleapis.com"}
MAX_REDIRECTS = 3


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ChatwootError(RuntimeError):
    pass


def verify_signature(secret: str, body: bytes, timestamp: str | None, signature: str | None,
                     now: float | None = None) -> bool:
    """X-Chatwoot-Signature is sha256=HMAC_SHA256(secret, "<timestamp>.<raw body>")."""
    if not secret or not timestamp or not signature or not signature.startswith("sha256="):
        return False
    try:
        sent = int(timestamp)
    except ValueError:
        return False
    if abs((time.time() if now is None else now) - sent) > SIGNATURE_TOLERANCE_SECONDS:
        return False
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.removeprefix("sha256=").encode("utf-8", "replace"))


class ChatwootAPI:
    def __init__(self, base_url: str, account_id: int, bot_token: str, reader_token: str, timeout: float = 10):
        self.origin = base_url.rstrip("/")
        self.base = f"{self.origin}/api/v1/accounts/{account_id}"
        self.bot_token = bot_token
        self.reader_token = reader_token
        self.timeout = timeout

    def _request(self, method: str, path: str, token: str, body: dict | None = None) -> object:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method,
                                         headers={"api_access_token": token, "Content-Type": "application/json",
                                                  "Accept": "application/json",
                                                  # Chatwoot runs FORCE_SSL; this call stays on the Docker
                                                  # network, so say what nginx would, or Rails 301s to https.
                                                  "X-Forwarded-Proto": "https"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            raise ChatwootError(f"{method} {path}: HTTP {e.code}") from None
        except OSError as e:
            raise ChatwootError(f"{method} {path}: {type(e).__name__}") from None
        return json.loads(raw) if raw.strip() else None

    def fetch_attachment(self, url: str, max_bytes: int) -> bytes:
        """Download a customer attachment, following Rails' redirects on the Docker network.

        Only an Active Storage path (fetched from Rails directly, whatever host the URL names) or
        a GCS URL is followed, so a payload URL cannot make the agent request anything else.
        """
        opener = urllib.request.build_opener(_NoRedirect)
        for _ in range(MAX_REDIRECTS + 1):
            target, internal = self._attachment_target(url)
            headers = {"X-Forwarded-Proto": "https"} if internal else {}
            try:
                with opener.open(urllib.request.Request(target, headers=headers), timeout=self.timeout) as r:
                    data = r.read(max_bytes + 1)
            except urllib.error.HTTPError as e:
                location = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
                e.close()
                if not location:
                    raise ChatwootError(f"attachment: HTTP {e.code}") from None
                url = urljoin(target, location)
                continue
            except OSError as e:
                raise ChatwootError(f"attachment: {type(e).__name__}") from None
            if len(data) > max_bytes:
                raise ChatwootError("attachment: too large")
            return data
        raise ChatwootError("attachment: too many redirects")

    def _attachment_target(self, url: str) -> tuple[str, bool]:
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.path.startswith(ACTIVE_STORAGE_PATH):
            return self.origin + parts.path + (f"?{parts.query}" if parts.query else ""), True
        if parts.scheme == "https" and parts.hostname in EXTERNAL_STORAGE_HOSTS:
            return url, False
        raise ChatwootError("attachment: url not allowed")

    def get_conversation(self, conversation_id: int) -> dict:
        return self._request("GET", f"/conversations/{conversation_id}", self.bot_token) or {}

    def list_messages(self, conversation_id: int) -> list[dict]:
        """The latest page of the thread (Chatwoot returns up to 20), oldest first once sorted."""
        body = self._request("GET", f"/conversations/{conversation_id}/messages", self.reader_token) or {}
        messages = body.get("payload") or []
        for m in messages:
            if isinstance(m.get("message_type"), str):
                m["message_type"] = MESSAGE_TYPES.get(m["message_type"], -1)
        return messages

    def post_message(self, conversation_id: int, content: str, *, private: bool) -> None:
        self._request("POST", f"/conversations/{conversation_id}/messages", self.bot_token,
                      {"content": content, "message_type": "outgoing", "private": private})

    def typing(self, conversation_id: int, on: bool) -> None:
        """Show or clear "typing…" in the customer's widget while a turn runs. Bot-accessible."""
        self._request("POST", f"/conversations/{conversation_id}/toggle_typing_status", self.bot_token,
                      {"typing_status": "on" if on else "off"})

    def open_for_humans(self, conversation_id: int, team_id: int | None) -> None:
        """Team first, so the case opens already in the human queue; then the bot handoff.

        A bot toggling a pending conversation to open runs Chatwoot's ``bot_handoff!``. Both calls
        are idempotent, so a retry after a partial success is safe.
        """
        if team_id:
            self._request("POST", f"/conversations/{conversation_id}/assignments", self.bot_token, {"team_id": team_id})
        body = self._request("POST", f"/conversations/{conversation_id}/toggle_status", self.bot_token,
                             {"status": "open"}) or {}
        status = (body.get("payload") or {}).get("current_status")
        if status != "open":
            raise ChatwootError(f"toggle_status left conversation {conversation_id} {status}")

    def unassign(self, conversation_id: int) -> None:
        """Clear the person assigned to the conversation; its team stays."""
        self._request("POST", f"/conversations/{conversation_id}/assignments", self.bot_token, {"assignee_id": None})

    def add_labels(self, conversation_id: int, labels: list[str]) -> None:
        """Chatwoot's labels endpoint replaces the list, so merge with what is there."""
        current = (self._request("GET", f"/conversations/{conversation_id}/labels", self.bot_token) or {}).get("payload") or []
        merged = sorted(set(current) | set(labels))
        self._request("POST", f"/conversations/{conversation_id}/labels", self.bot_token, {"labels": merged})

    def remove_labels(self, conversation_id: int, labels: list[str]) -> None:
        """The same replace-the-list endpoint, keeping every other label."""
        current = (self._request("GET", f"/conversations/{conversation_id}/labels", self.bot_token) or {}).get("payload") or []
        kept = sorted(set(current) - set(labels))
        self._request("POST", f"/conversations/{conversation_id}/labels", self.bot_token, {"labels": kept})
