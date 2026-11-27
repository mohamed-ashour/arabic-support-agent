import socketserver
import threading
import unittest

from agent.guard import Guard
from agent.redis_store import RedisStore


class FakeRedis(socketserver.ThreadingTCPServer):
    """Speaks just enough RESP2 for the adapter: AUTH, GET, INCR, EXPIRE ... NX, SET ... NX EX."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, password=None):
        self.data, self.expiries, self.password, self.commands = {}, {}, password, []
        super().__init__(("127.0.0.1", 0), FakeRedisHandler)


class FakeRedisHandler(socketserver.StreamRequestHandler):
    def read_command(self):
        line = self.rfile.readline()
        if not line:
            return None
        assert line.startswith(b"*"), line
        args = []
        for _ in range(int(line[1:])):
            size = int(self.rfile.readline()[1:])
            args.append(self.rfile.read(size + 2)[:-2].decode())
        return args

    def handle(self):
        server, authed = self.server, self.server.password is None
        while (args := self.read_command()) is not None:
            server.commands.append(args)
            name = args[0].upper()
            if name == "AUTH":
                authed = args[1] == server.password
                self.wfile.write(b"+OK\r\n" if authed else b"-WRONGPASS invalid password\r\n")
            elif not authed:
                self.wfile.write(b"-NOAUTH Authentication required.\r\n")
            elif name == "GET":
                value = server.data.get(args[1])
                self.wfile.write(b"$-1\r\n" if value is None else f"${len(value.encode())}\r\n{value}\r\n".encode())
            elif name == "INCR":
                server.data[args[1]] = str(int(server.data.get(args[1], "0")) + 1)
                self.wfile.write(f":{server.data[args[1]]}\r\n".encode())
            elif name == "HINCRBY":
                table = server.data.setdefault(args[1], {})
                table[args[2]] = str(int(table.get(args[2], "0")) + int(args[3]))
                self.wfile.write(f":{table[args[2]]}\r\n".encode())
            elif name == "HGETALL":
                flat = [x for kv in server.data.get(args[1], {}).items() for x in kv]
                self.wfile.write(f"*{len(flat)}\r\n".encode()
                                 + b"".join(f"${len(x.encode())}\r\n{x}\r\n".encode() for x in flat))
            elif name == "EXPIRE":
                fresh = args[1] not in server.expiries
                server.expiries.setdefault(args[1], int(args[2]))
                self.wfile.write(b":1\r\n" if fresh else b":0\r\n")
            elif name == "SET":
                if args[1] in server.data:
                    self.wfile.write(b"$-1\r\n")
                else:
                    server.data[args[1]] = args[2]
                    server.expiries[args[1]] = int(args[args.index("EX") + 1])
                    self.wfile.write(b"+OK\r\n")
            else:
                self.wfile.write(b"-ERR unknown command\r\n")


class RedisStoreTest(unittest.TestCase):
    def serve(self, password=None):
        server = FakeRedis(password)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f"redis://{':' + password + '@' if password else ''}127.0.0.1:{server.server_address[1]}/0"

    def test_kill_switch_reads_through_redis(self):
        server, url = self.serve(password="s3cret")
        guard = Guard(RedisStore(url))
        self.assertFalse(guard.agent_enabled())
        server.data["agent:enabled"] = "on"
        self.assertTrue(guard.agent_enabled())

    def test_counters_get_an_expiry_and_dedup_uses_set_nx(self):
        server, url = self.serve()
        store = RedisStore(url)
        self.assertEqual(store.incr("k", 120), 1)
        self.assertEqual(store.incr("k", 120), 2)
        self.assertEqual(server.expiries["k"], 120)
        self.assertTrue(store.set_nx("seen", 60))
        self.assertFalse(store.set_nx("seen", 60))

    def test_daily_counters_are_hashes_with_an_expiry(self):
        server, url = self.serve()
        store = RedisStore(url)
        self.assertEqual(store.hincrby("stats:20260923", "handoff:payment_dispute", 2, 600), 2)
        self.assertEqual(store.hincrby("stats:20260923", "handoff:payment_dispute", 1, 600), 3)
        store.hincrby("stats:20260923", "messages", 1, 600)
        self.assertEqual(store.hgetall("stats:20260923"), {"handoff:payment_dispute": "3", "messages": "1"})
        self.assertEqual(store.hgetall("stats:none"), {})
        self.assertEqual(server.expiries["stats:20260923"], 600)

    def test_wrong_password_means_agent_off(self):
        _, url = self.serve(password="s3cret")
        self.assertFalse(Guard(RedisStore(url.replace("s3cret", "nope"))).agent_enabled())

    def test_nothing_listening_means_agent_off(self):
        server, url = self.serve()
        server.shutdown()
        server.server_close()
        self.assertFalse(Guard(RedisStore(url, timeout=0.5)).agent_enabled())


if __name__ == "__main__":
    unittest.main()
