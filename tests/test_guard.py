import unittest

from agent.guard import Guard, Limits


class MemoryStore:
    """In-memory stand-in with the same three operations as the Redis adapter."""

    def __init__(self, values=None):
        self.values = dict(values or {})
        self.ttls = {}

    def get(self, key):
        return self.values.get(key)

    def incr(self, key, ttl):
        self.values[key] = int(self.values.get(key, 0)) + 1
        self.ttls.setdefault(key, ttl)
        return self.values[key]

    def set_nx(self, key, ttl):
        if key in self.values:
            return False
        self.values[key] = "1"
        self.ttls[key] = ttl
        return True

    def hincrby(self, key, field, amount, ttl):
        table = self.values.setdefault(key, {})
        table[field] = int(table.get(field, 0)) + int(amount)
        self.ttls.setdefault(key, ttl)
        return table[field]

    def hgetall(self, key):
        return {k: str(v) for k, v in self.values.get(key, {}).items()}


class BrokenStore:
    def get(self, key):
        raise ConnectionError("redis down")

    incr = set_nx = hincrby = hgetall = get


class KillSwitchTest(unittest.TestCase):
    def test_enabled_only_when_flag_reads_on(self):
        self.assertTrue(Guard(MemoryStore({"agent:enabled": "on"})).agent_enabled())

    def test_missing_or_other_value_means_off(self):
        self.assertFalse(Guard(MemoryStore()).agent_enabled())
        self.assertFalse(Guard(MemoryStore({"agent:enabled": "off"})).agent_enabled())
        self.assertFalse(Guard(MemoryStore({"agent:enabled": "1"})).agent_enabled())

    def test_unreadable_store_means_off(self):
        self.assertFalse(Guard(BrokenStore()).agent_enabled())


class LimitsTest(unittest.TestCase):
    def setUp(self):
        self.limits = Limits(conversation_per_minute=2, contact_per_minute=3, ip_per_minute=4,
                             anonymous_per_day=5, verified_per_day=8)

    def test_admits_until_the_per_conversation_cap(self):
        guard = Guard(MemoryStore(), self.limits)
        self.assertIsNone(guard.admit(conversation_id=1, contact_id=7, ip=None, verified=False))
        self.assertIsNone(guard.admit(conversation_id=1, contact_id=7, ip=None, verified=False))
        self.assertEqual(guard.admit(conversation_id=1, contact_id=7, ip=None, verified=False),
                         "conversation_per_minute")

    def test_per_contact_cap_spans_conversations(self):
        guard = Guard(MemoryStore(), self.limits)
        for conversation in (1, 2, 3):
            self.assertIsNone(guard.admit(conversation_id=conversation, contact_id=7, ip=None, verified=False))
        self.assertEqual(guard.admit(conversation_id=4, contact_id=7, ip=None, verified=False),
                         "contact_per_minute")

    def test_per_ip_cap_spans_contacts(self):
        guard = Guard(MemoryStore(), self.limits)
        for contact in (1, 2, 3, 4):
            self.assertIsNone(guard.admit(conversation_id=contact, contact_id=contact, ip="203.0.113.9", verified=False))
        self.assertEqual(guard.admit(conversation_id=5, contact_id=5, ip="203.0.113.9", verified=False),
                         "ip_per_minute")

    def test_verified_contacts_get_the_higher_daily_ceiling(self):
        limits = Limits(conversation_per_minute=99, contact_per_minute=99, ip_per_minute=99,
                        anonymous_per_day=2, verified_per_day=3)
        anon, verified = Guard(MemoryStore(), limits), Guard(MemoryStore(), limits)
        results_anon = [anon.admit(conversation_id=1, contact_id=7, ip=None, verified=False) for _ in range(3)]
        results_verified = [verified.admit(conversation_id=1, contact_id=7, ip=None, verified=True) for _ in range(4)]
        self.assertEqual(results_anon, [None, None, "contact_per_day"])
        self.assertEqual(results_verified, [None, None, None, "contact_per_day"])

    def test_unreadable_store_refuses(self):
        self.assertEqual(Guard(BrokenStore(), self.limits).admit(conversation_id=1, contact_id=7, ip=None, verified=False),
                         "store_unavailable")


class DeliveryTest(unittest.TestCase):
    def test_a_message_is_processed_once(self):
        guard = Guard(MemoryStore())
        self.assertTrue(guard.first_delivery(42))
        self.assertFalse(guard.first_delivery(42))

    def test_unreadable_store_is_unknown_not_a_duplicate(self):
        self.assertIsNone(Guard(BrokenStore()).first_delivery(42))


if __name__ == "__main__":
    unittest.main()
