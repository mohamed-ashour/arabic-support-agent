"""The kill switch, inbound limits and delivery de-duplication, all held in Redis.

Every check is default-safe: if the store cannot be read, the agent is off, the message is not
admitted and nothing is processed twice — the conversation goes to humans instead.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Protocol

KILL_SWITCH_KEY = "agent:enabled"
KILL_SWITCH_ON = "on"


class Store(Protocol):
    def get(self, key: str) -> str | None: ...
    def incr(self, key: str, ttl: int) -> int: ...
    def set_nx(self, key: str, ttl: int) -> bool: ...


@dataclass(frozen=True)
class Limits:
    """Ticket 04 round 3: these protect model spend; a looping client is the likely cause."""

    conversation_per_minute: int = 20
    contact_per_minute: int = 30
    ip_per_minute: int = 60
    anonymous_per_day: int = 150
    verified_per_day: int = 300


class Guard:
    def __init__(self, store: Store, limits: Limits = Limits(), clock: Callable[[], float] = time.time):
        self.store = store
        self.limits = limits
        self.clock = clock

    def agent_enabled(self) -> bool:
        try:
            return self.store.get(KILL_SWITCH_KEY) == KILL_SWITCH_ON
        except Exception:
            return False

    def admit(self, *, conversation_id: int, contact_id: int, ip: str | None, verified: bool) -> str | None:
        """Count this message; return the name of the first limit it breaches, or None."""
        now = self.clock()
        minute = int(now // 60)
        day = time.strftime("%Y%m%d", time.gmtime(now))
        checks = [
            (f"rl:conv:{conversation_id}:{minute}", 120, self.limits.conversation_per_minute, "conversation_per_minute"),
            (f"rl:contact:{contact_id}:{minute}", 120, self.limits.contact_per_minute, "contact_per_minute"),
        ]
        if ip:
            checks.append((f"rl:ip:{ip}:{minute}", 120, self.limits.ip_per_minute, "ip_per_minute"))
        daily = self.limits.verified_per_day if verified else self.limits.anonymous_per_day
        checks.append((f"rl:day:{contact_id}:{day}", 2 * 86400, daily, "contact_per_day"))
        try:
            for key, ttl, limit, name in checks:
                if self.store.incr(key, ttl) > limit:
                    return name
        except Exception:
            return "store_unavailable"
        return None

    def first_clearer_image_request(self, conversation_id: int) -> bool | None:
        """True the first time a conversation asks for a clearer screenshot; None if unknown."""
        try:
            return self.store.set_nx(f"clearer:{conversation_id}", 30 * 86400)
        except Exception:
            return None

    def first_contact_request(self, conversation_id: int) -> bool | None:
        """True the first time a conversation asks for name and mobile before a handoff; None if unknown."""
        try:
            return self.store.set_nx(f"contact:{conversation_id}", 30 * 86400)
        except Exception:
            return None

    def first_delivery(self, message_id: int) -> bool | None:
        """True exactly once per Chatwoot message id, so a redelivery never drafts twice.

        None when the store cannot say: the caller must send the case to people, not drop it.
        """
        try:
            return self.store.set_nx(f"seen:message:{message_id}", 86400)
        except Exception:
            return None
