"""Google's direct Gemini API, no SDK. The only provider-specific module."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

API = "https://generativelanguage.googleapis.com/v1beta"
RETRYABLE = {429, 500, 502, 503, 504}
# A request naming a cache that expired or was deleted answers 403 "CachedContent not found";
# one the API will not take with a cache answers 400. Either way the call is repeated uncached.
CACHE_REJECTED = {400, 403, 404}
# Gemini 3.8 Flash list prices through 2026-12-31, USD per token (ai.google.dev pricing, 2026-10-02).
# Cached input tokens (explicit or implicit) bill at the cached rate; cache storage is billed
# separately at $0.50 per million tokens per hour and is not part of any turn's cost.
INPUT_RATE, CACHED_RATE, OUTPUT_RATE = 0.75e-6, 0.075e-6, 3.75e-6


def tokens(usage: dict) -> tuple[int, int]:
    """(input, output) tokens from one turn's summed usageMetadata; thinking bills as output."""
    out = (usage.get("candidatesTokenCount") or 0) + (usage.get("thoughtsTokenCount") or 0)
    return int(usage.get("promptTokenCount") or 0), int(out)


def cost_usd(usage: dict) -> float:
    tokens_in, tokens_out = tokens(usage)
    cached = min(int(usage.get("cachedContentTokenCount") or 0), tokens_in)
    return (tokens_in - cached) * INPUT_RATE + cached * CACHED_RATE + tokens_out * OUTPUT_RATE


class ProviderError(RuntimeError):
    pass


@dataclass
class Attempt:
    status: int | None
    seconds: float
    error: str | None = None


@dataclass
class Response:
    content: dict
    usage: dict
    finish_reason: str | None
    attempts: list[Attempt] = field(default_factory=list)


@dataclass
class _Cache:
    key: str
    name: str
    expires: float  # time.time()


class Gemini:
    """One generateContent call with bounded retries.

    With ``cache_ttl`` set, the system prompt and tool declarations of a call that offers tools
    are stored once as an explicit cachedContent and each call names it, instead of sending
    ~13k tokens that Gemini reads again every time (measured 2026-10-02: 2.75 s → 1.83 s median
    per call, and those tokens bill at a tenth of the input rate). The cache is keyed by the
    prompt and tools, so a published policy change makes a new one; old ones expire on their
    own. It is renewed in the background before it expires. Any cache failure falls back to the
    uncached call, so caching can make a turn faster but never makes one fail.
    """

    def __init__(self, model: str = "gemini-3.8-flash", thinking: str = "LOW",
                 key_file: str | None = None, timeout: float = 60, retries: int = 3,
                 max_output_tokens: int = 2048, cache_ttl: int = 0, api: str = API,
                 clock=time.time, log=None):
        self.model = model
        self.thinking = thinking
        self.key_file = Path(key_file or os.environ["SUPPORT_GEMINI_KEY_FILE"])
        self.timeout = timeout
        self.retries = retries
        self.max_output_tokens = max_output_tokens
        self.cache_ttl = cache_ttl
        self.api = api.rstrip("/")
        self.clock = clock
        self._cache: _Cache | None = None
        self._cache_lock = threading.Lock()
        self._renewing = False
        self._cache_failed: tuple[str, float] | None = None  # (key, retry after)
        self.log = log or (lambda event, **fields: None)

    # --- generateContent ------------------------------------------------------------------

    def generate(self, system: str, contents: list[dict], functions: list[dict]) -> Response:
        generation = {"maxOutputTokens": self.max_output_tokens, "thinkingConfig": {"thinkingLevel": self.thinking}}
        prefix = self._prefix(system, functions)
        cache = self._cached(prefix) if self.cache_ttl and functions else None
        if cache is not None:
            try:
                return self._send({"cachedContent": cache.name, "contents": contents, "generationConfig": generation})
            except ProviderError as e:
                if e.attempts[-1].status not in CACHE_REJECTED:  # type: ignore[attr-defined]
                    raise
                self.log("gemini_cache_rejected", status=e.attempts[-1].status)  # type: ignore[attr-defined]
                with self._cache_lock:
                    if self._cache is cache:
                        self._cache = None
                        self._store(cache.key, None)  # a cache the API refuses is not recreated at once
                try:
                    retried = self._send({**prefix, "contents": contents, "generationConfig": generation})
                except ProviderError as again:
                    again.attempts[:0] = e.attempts  # type: ignore[attr-defined]
                    raise
                retried.attempts[:0] = e.attempts  # type: ignore[attr-defined]
                return retried
        return self._send({**prefix, "contents": contents, "generationConfig": generation})

    @staticmethod
    def _prefix(system: str, functions: list[dict]) -> dict:
        prefix: dict = {"systemInstruction": {"parts": [{"text": system}]}}
        if functions:
            prefix["tools"] = [{"functionDeclarations": functions}]
            prefix["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}
        return prefix

    def _send(self, payload: dict) -> Response:
        data = json.dumps(payload).encode()
        attempts: list[Attempt] = []
        for attempt in range(self.retries + 1):
            start = time.monotonic()
            try:
                body = self._post(f"{self.api}/models/{self.model}:generateContent", data)
                attempts.append(Attempt(200, time.monotonic() - start))
                candidate = (body.get("candidates") or [{}])[0]
                content = candidate.get("content") or {"role": "model", "parts": []}
                content.setdefault("role", "model")
                content.setdefault("parts", [])
                return Response(content, body.get("usageMetadata", {}), candidate.get("finishReason"), attempts)
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")[:300]
                e.close()
                attempts.append(Attempt(e.code, time.monotonic() - start, detail))
                if e.code not in RETRYABLE:
                    break
            except Exception as e:  # timeouts and connection failures
                attempts.append(Attempt(None, time.monotonic() - start, f"{type(e).__name__}: {e}"[:300]))
            if attempt < self.retries:
                time.sleep(2 ** (attempt + 1))
        err = ProviderError(f"{attempts[-1].status}: {attempts[-1].error}")
        err.attempts = attempts  # type: ignore[attr-defined]
        raise err

    def _post(self, url: str, data: bytes, timeout: float | None = None) -> dict:
        request = urllib.request.Request(url, data=data, headers={
            "x-goog-api-key": self.key_file.read_text().strip(), "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=timeout or self.timeout) as r:
            return json.load(r)

    # --- the explicit cache ---------------------------------------------------------------

    def _cached(self, prefix: dict) -> _Cache | None:
        """The live cache for this prompt and tools, creating it if needed; None means uncached."""
        key = hashlib.sha256(json.dumps([self.model, prefix], sort_keys=True).encode()).hexdigest()
        now = self.clock()
        with self._cache_lock:
            cache = self._cache
            if cache is not None and cache.key == key and cache.expires > now + 60:
                if cache.expires < now + self.cache_ttl / 4 and not self._renewing:
                    self._renewing = True
                    threading.Thread(target=self._renew, args=(key, prefix), daemon=True).start()
                return cache
            if self._cache_failed and self._cache_failed[0] == key and now < self._cache_failed[1]:
                return None
            # Created under the lock: concurrent first turns wait for one cache instead of making several.
            return self._store(key, self._create(key, prefix))

    def _renew(self, key: str, prefix: dict) -> None:
        """Replace a cache nearing expiry; turns keep using the old one meanwhile."""
        try:
            fresh = self._create(key, prefix)
            with self._cache_lock:
                if fresh is not None and self._cache is not None and self._cache.key == key:
                    self._cache = fresh
        finally:
            self._renewing = False

    def _store(self, key: str, cache: _Cache | None) -> _Cache | None:
        """Called with the lock held. A failure is remembered for five minutes for this key."""
        if cache is None:
            self._cache_failed = (key, self.clock() + 300)
        else:
            self._cache, self._cache_failed = cache, None
        return cache

    def _create(self, key: str, prefix: dict) -> _Cache | None:
        body = {"model": f"models/{self.model}", "ttl": f"{self.cache_ttl}s", **prefix}
        started = self.clock()
        try:
            created = self._post(f"{self.api}/cachedContents", json.dumps(body).encode(), timeout=10)
            name = created["name"]
            if not isinstance(name, str) or not name.startswith("cachedContents/"):
                raise ValueError("unexpected cache name")
        except Exception as e:
            status = e.code if isinstance(e, urllib.error.HTTPError) else type(e).__name__
            if isinstance(e, urllib.error.HTTPError):
                e.close()
            self.log("gemini_cache_create_failed", status=status)
            return None
        # Our own clock, not the server's expireTime, so a skewed clock cannot keep a dead cache.
        return _Cache(key, name, started + self.cache_ttl)
