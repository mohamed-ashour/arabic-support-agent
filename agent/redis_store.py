"""A minimal RESP2 client for the guard's and the monitor's few operations. Standard library only.

One short connection per operation: volume is a few messages a minute, and a fresh connection
cannot be left in a half-read state by an earlier failure.
"""

from __future__ import annotations

import socket
from urllib.parse import unquote, urlparse


class RedisError(RuntimeError):
    pass


def _encode(*args: str | int) -> bytes:
    out = [f"*{len(args)}\r\n".encode()]
    for arg in args:
        data = str(arg).encode()
        out.append(b"$%d\r\n%s\r\n" % (len(data), data))
    return b"".join(out)


def _read_reply(f) -> object:
    line = f.readline()
    if not line.endswith(b"\r\n"):
        raise RedisError("connection closed")
    kind, rest = line[:1], line[1:-2]
    if kind == b"+":
        return rest.decode()
    if kind == b"-":
        raise RedisError(rest.decode(errors="replace"))
    if kind == b":":
        return int(rest)
    if kind == b"$":
        size = int(rest)
        if size < 0:
            return None
        data = f.read(size + 2)
        return data[:-2].decode()
    if kind == b"*":
        size = int(rest)
        return None if size < 0 else [_read_reply(f) for _ in range(size)]
    raise RedisError(f"unsupported reply type {kind!r}")


class RedisStore:
    def __init__(self, url: str, password: str | None = None, timeout: float = 2.0):
        parsed = urlparse(url)
        self.host = parsed.hostname or "localhost"
        self.port = parsed.port or 6379
        self.db = int((parsed.path or "/0").lstrip("/") or 0)
        self.password = password if password is not None else (unquote(parsed.password) if parsed.password else None)
        self.timeout = timeout

    def _run(self, *commands: tuple) -> list:
        with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
            prefix = []
            if self.password:
                prefix.append(("AUTH", self.password))
            if self.db:
                prefix.append(("SELECT", self.db))
            sock.sendall(b"".join(_encode(*c) for c in [*prefix, *commands]))
            with sock.makefile("rb") as f:
                replies = [_read_reply(f) for _ in range(len(prefix) + len(commands))]
        return replies[len(prefix):]

    def get(self, key: str) -> str | None:
        return self._run(("GET", key))[0]

    def incr(self, key: str, ttl: int) -> int:
        count, _ = self._run(("INCR", key), ("EXPIRE", key, ttl, "NX"))
        return count

    def set_nx(self, key: str, ttl: int) -> bool:
        return self._run(("SET", key, "1", "NX", "EX", ttl))[0] == "OK"

    def hincrby(self, key: str, field: str, amount: int, ttl: int) -> int:
        count, _ = self._run(("HINCRBY", key, field, amount), ("EXPIRE", key, ttl, "NX"))
        return count

    def hgetall(self, key: str) -> dict[str, str]:
        flat = self._run(("HGETALL", key))[0] or []
        return dict(zip(flat[::2], flat[1::2]))
