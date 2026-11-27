"""The agent service: Chatwoot's AgentBot webhook in, a bounded worker pool out.

Chatwoot gives a bot webhook 5 seconds and a turn takes several, so the endpoint verifies the
signature, queues the event and answers 200 at once. A full queue answers 503, which Chatwoot
does not retry: it moves the pending conversation to open, i.e. to humans. Messages from one
conversation run strictly in order; different conversations run in parallel.

Listens on the Docker network only. Configuration is environment variables; every secret is a
file path, and no secret or message content is ever logged.

On SIGTERM (a deploy or restart) it stops accepting — new webhooks get 503, so Chatwoot opens
those conversations for people — and finishes the turns already queued before exiting.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from agent.chatwoot import verify_signature

MAX_BODY_BYTES = 1_000_000
WEBHOOK_PATH = "/chatwoot/webhook"


class Logger:
    """One JSON object per line on stdout, also shipped to Cloud Logging when configured."""

    def __init__(self, version: str = "dev", shipper=None):
        self.version = version
        self.shipper = shipper

    def emit(self, record: dict) -> None:
        now = time.time()
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now % 1 * 1000):03d}Z"
        record = {"time": stamp, "version": self.version, **record}
        print(json.dumps(record, ensure_ascii=False), flush=True)
        if self.shipper is not None:
            self.shipper.submit(record)

    def log(self, event: str, **fields) -> None:
        self.emit({"event": event, **fields})

    def alert(self, kind: str, **fields) -> None:
        """Every alert reaches the owner by email through the Cloud Monitoring alert policy."""
        self.emit({"event": "alert", "severity": "ALERT", "kind": kind, **fields})


def _conversation_id(event: dict) -> object:
    """The lane key: a message names its conversation; a conversation event is the conversation."""
    if str(event.get("event") or "").startswith("conversation_"):
        return event.get("id")
    return (event.get("conversation") or {}).get("id")


class Dispatcher:
    """Worker pool with one lane per conversation, so a conversation never runs two turns at once."""

    def __init__(self, handle: Callable[[dict], object], workers: int = 4, queue_size: int = 200,
                 logger: Logger | None = None):
        self.handle = handle
        self.logger = logger or Logger()
        self.queue_size = queue_size
        self.lanes: dict[object, deque] = {}
        self.ready: deque = deque()
        self.pending = 0
        self.running = 0
        self.stopping = False
        self.cond = threading.Condition()
        self.threads = [threading.Thread(target=self._work, daemon=True) for _ in range(workers)]
        for t in self.threads:
            t.start()

    def submit(self, event: dict) -> bool:
        key = _conversation_id(event)
        with self.cond:
            if self.pending >= self.queue_size or self.stopping:
                return False
            self.pending += 1
            if key in self.lanes:
                self.lanes[key].append(event)
            else:
                self.lanes[key] = deque([event])
                self.ready.append(key)
                self.cond.notify()
        return True

    def _work(self) -> None:
        while True:
            with self.cond:
                while not self.ready and not self.stopping:
                    self.cond.wait()
                if self.stopping and not self.ready:
                    return
                key = self.ready.popleft()
                event = self.lanes[key].popleft()
                self.running += 1
            try:
                self.handle(event)
            except Exception as e:  # handle_message fails open itself; this is the last resort
                self.logger.alert("dispatch_error", error=type(e).__name__)
            finally:
                with self.cond:
                    self.running -= 1
                    self.pending -= 1
                    if self.lanes[key]:
                        self.ready.append(key)
                    else:
                        del self.lanes[key]
                    self.cond.notify_all()

    def drain(self, timeout: float = 10) -> bool:
        with self.cond:
            return self.cond.wait_for(lambda: self.pending == 0, timeout)

    def stop(self) -> None:
        with self.cond:
            self.stopping = True
            self.cond.notify_all()


class WebhookServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, secret: str, dispatcher: Dispatcher, version: str = "dev",
                 logger: Logger | None = None, store_ok: Callable[[], bool] = lambda: True):
        self.secret = secret
        # Reported, not enforced: an unreachable Redis already turns the bot off (default-safe),
        # but the deploy refuses a new version that cannot reach it.
        self.store_ok = store_ok
        self.dispatcher = dispatcher
        self.version = version
        self.logger = logger or Logger(version)
        self.accepting = True
        super().__init__(address, _Handler)

    def stop_accepting_and_drain(self, grace: float) -> bool:
        """Refuse new webhooks (503: Chatwoot hands them to people) and finish queued turns.

        True when everything queued finished within ``grace`` seconds.
        """
        self.accepting = False
        drained = self.dispatcher.drain(grace)
        self.dispatcher.stop()
        if not drained:
            self.logger.alert("shutdown_dropped_events", pending=self.dispatcher.pending)
        return drained


class _Handler(BaseHTTPRequestHandler):
    server: WebhookServer

    def log_message(self, format, *args):  # the access log would carry nothing we need
        pass

    def _reply(self, status: int, body: bytes = b"") -> None:
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != "/healthz":
            return self._reply(404)
        if not self.server.accepting:
            return self._reply(503)
        store = "ok" if self.server.store_ok() else "unreachable"
        self._reply(200, json.dumps({"status": "ok", "version": self.server.version, "store": store}).encode())

    def do_POST(self):
        if self.path != WEBHOOK_PATH:
            return self._reply(404)
        if not self.server.accepting:
            return self._reply(503)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._reply(400)
        if length <= 0 or length > MAX_BODY_BYTES:
            return self._reply(413)
        body = self.rfile.read(length)
        if not verify_signature(self.server.secret, body, self.headers.get("X-Chatwoot-Timestamp"),
                                self.headers.get("X-Chatwoot-Signature")):
            self.server.logger.log("webhook_rejected", reason="signature")
            return self._reply(401)
        try:
            event = json.loads(body)
            assert isinstance(event, dict)
        except Exception:
            return self._reply(400)
        if not self.server.dispatcher.submit(event):
            self.server.logger.alert("queue_full", conversation_id=_conversation_id(event))
            return self._reply(503)
        self._reply(200)


def _secret(env: str) -> str | None:
    path = os.environ.get(env)
    return Path(path).read_text().strip() if path else None


STAGING_PLATFORM_HOST = "staging.example.com"


def public_account_tools(raw: str, platform_url: str) -> frozenset[str]:
    """AGENT_PUBLIC_ACCOUNT_TOOLS: "all" or a comma list of account tools whose answers may be sent
    automatically in public mode. For testing on staging only: refused against any other platform,
    so production account answers always stay drafts."""
    from urllib.parse import urlparse
    from agent.tools import ACCOUNT_TOOLS

    names = {n.strip() for n in raw.split(",") if n.strip()}
    if not names:
        return frozenset()
    if urlparse(platform_url).hostname != STAGING_PLATFORM_HOST:
        raise ValueError("AGENT_PUBLIC_ACCOUNT_TOOLS is for staging only; unset it for this platform")
    tools = frozenset(ACCOUNT_TOOLS) if names == {"all"} else frozenset(names)
    unknown = tools - ACCOUNT_TOOLS
    if unknown:
        raise ValueError("AGENT_PUBLIC_ACCOUNT_TOOLS: not account tools: " + ", ".join(sorted(unknown)))
    return tools


def main() -> None:
    from agent import cloud_logging
    from agent.chatwoot import ChatwootAPI
    from agent.conversation import Deps, handle_message
    from agent.platform_client import PlatformClient, PolicyCache
    from agent.gemini import Gemini
    from agent.guard import Guard
    from agent.media import MAX_IMAGE_BYTES
    from agent.redis_store import RedisStore
    from agent.telemetry import Monitor

    version = os.environ.get("AGENT_VERSION", "dev")
    logger = Logger(version)
    if os.environ.get("AGENT_CLOUD_LOGGING") == "on":
        try:
            logger.shipper = cloud_logging.from_metadata("support-agent")
            threading.Thread(target=logger.shipper.run_forever, daemon=True).start()
        except Exception as e:  # keep serving: stdout still has every record, and the digest's absence shows
            logger.alert("cloud_logging_unavailable", error=type(e).__name__)

    mode = os.environ.get("AGENT_MODE", "draft")
    if mode not in ("draft", "public"):
        sys.exit("AGENT_MODE: 'draft' (private notes only) or 'public' (automatic replies are sent)")
    team = os.environ.get("CHATWOOT_HUMAN_TEAM_ID")
    if not team:
        sys.exit("CHATWOOT_HUMAN_TEAM_ID: a handoff needs the human team to route to")
    model = os.environ.get("AGENT_MODEL")
    store = RedisStore(os.environ["AGENT_REDIS_URL"], password=_secret("REDIS_PASSWORD_FILE"))
    monitor = Monitor(store, logger.emit, version,
                      threshold=float(os.environ.get("AGENT_ALERT_FAILURE_RATE", "0.2")))
    chatwoot = ChatwootAPI(os.environ["CHATWOOT_URL"], int(os.environ["CHATWOOT_ACCOUNT_ID"]),
                           _secret("CHATWOOT_BOT_TOKEN_FILE"), _secret("CHATWOOT_READER_TOKEN_FILE"))
    platform = PlatformClient(os.environ["SUPPORT_PLATFORM_URL"],
                              _secret("SUPPORT_PLATFORM_SECRET_FILE"), version)
    try:
        public_tools = public_account_tools(os.environ.get("AGENT_PUBLIC_ACCOUNT_TOOLS", ""),
                                            os.environ["SUPPORT_PLATFORM_URL"])
    except ValueError as e:
        sys.exit(str(e))
    deps = Deps(
        chatwoot=chatwoot,
        # The prompt and tools are cached on Gemini's side for an hour at a time; 0 turns it off.
        model=Gemini(**({"model": model} if model else {}), timeout=20, retries=1,
                     cache_ttl=int(os.environ.get("AGENT_GEMINI_CACHE_SECONDS", "3600")), log=logger.log),
        guard=Guard(store),
        execute=platform.execute,
        # A policy published or withdrawn in the editor reaches the bot within this many seconds.
        policies=PolicyCache(platform.policies, ttl=float(os.environ.get("AGENT_POLICY_CACHE_SECONDS", "60"))),
        human_team_id=int(team),
        alert=logger.alert,
        public=(mode == "public"),
        public_tools=public_tools,
        fetch_attachment=lambda url: chatwoot.fetch_attachment(url, MAX_IMAGE_BYTES),
        observe=monitor.observe,
    )

    def digest_ticker() -> None:
        while True:
            monitor.maybe_send_digest()
            time.sleep(60)

    dispatcher = Dispatcher(lambda event: handle_message(event, deps),
                            workers=int(os.environ.get("AGENT_WORKERS", "4")), logger=logger)
    port = int(os.environ.get("AGENT_PORT", "8080"))
    def store_ok() -> bool:
        try:
            store.get("agent:enabled")
            return True
        except Exception:
            return False

    server = WebhookServer(("0.0.0.0", port), _secret("CHATWOOT_WEBHOOK_SECRET_FILE"), dispatcher,
                           version=version, logger=logger, store_ok=store_ok)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=digest_ticker, daemon=True).start()
    logger.log("started", port=port, mode=mode, tools="laravel", public_account_tools=sorted(public_tools))
    stop.wait()
    # Docker allows stop_grace_period (60 s) before SIGKILL; leave room to flush the logs.
    drained = server.stop_accepting_and_drain(float(os.environ.get("AGENT_DRAIN_SECONDS", "45")))
    logger.log("stopped", drained=drained)
    if logger.shipper is not None:
        logger.shipper.flush()
    server.shutdown()


if __name__ == "__main__":
    main()
