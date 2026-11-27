import unittest

from agent.cloud_logging import CloudLogging

RESOURCE = {"type": "gce_instance", "labels": {"instance_id": "1", "zone": "me-central2-a", "project_id": "your-project"}}


class CloudLoggingTest(unittest.TestCase):
    def shipper(self, send, **kw):
        return CloudLogging(send, project="your-project", log_name="support-agent", resource=RESOURCE, **kw)

    def test_records_become_structured_entries_with_their_severity(self):
        batches = []
        shipper = self.shipper(batches.append)
        shipper.submit({"time": "2026-09-23T07:00:00.123Z", "event": "turn", "outcome": "draft"})
        shipper.submit({"time": "2026-09-23T07:00:01.000Z", "event": "alert", "severity": "ALERT", "kind": "queue_full"})
        shipper.flush()
        entries, = batches
        self.assertEqual([e["severity"] for e in entries], ["INFO", "ALERT"])
        self.assertEqual(entries[1]["jsonPayload"]["kind"], "queue_full")
        self.assertEqual(entries[0]["logName"], "projects/your-project/logs/support-agent")
        self.assertEqual(entries[0]["resource"], RESOURCE)
        self.assertEqual(entries[0]["timestamp"], "2026-09-23T07:00:00.123Z")

    def test_a_failing_send_never_raises_and_is_counted(self):
        def broken(entries):
            raise ConnectionError("logging.googleapis.com unreachable")

        shipper = self.shipper(broken)
        shipper.submit({"time": "t", "event": "turn"})
        shipper.flush()
        self.assertEqual(shipper.dropped, 1)

    def test_a_full_queue_drops_rather_than_blocking_a_turn(self):
        batches = []
        shipper = self.shipper(batches.append, max_queue=2)
        for i in range(5):
            shipper.submit({"time": "t", "event": "turn", "n": i})
        shipper.flush()
        self.assertEqual([e["jsonPayload"]["n"] for e in batches[0]], [0, 1])
        self.assertEqual(shipper.dropped, 3)

    def test_large_backlogs_go_in_bounded_batches(self):
        batches = []
        shipper = self.shipper(batches.append, batch_size=2)
        for i in range(5):
            shipper.submit({"time": "t", "event": "turn"})
        shipper.flush()
        self.assertEqual([len(b) for b in batches], [2, 2, 1])


if __name__ == "__main__":
    unittest.main()
