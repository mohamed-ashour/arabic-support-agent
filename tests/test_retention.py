import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch


MODULE_PATH = Path(__file__).parents[1] / "deploy/retention/conversations.py"
spec = importlib.util.spec_from_file_location("retention", MODULE_PATH)
retention = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retention)


class RetentionCliTest(unittest.TestCase):
    def test_expiry_plan_does_not_delete(self):
        plan = {"conversation_id": 13, "message_ids": [4]}
        with patch.object(retention, "rails", return_value=[plan]) as rails:
            retention.main(["--expire"])
        rails.assert_called_once_with("plan-expiry", after_id=0)

    def test_expiry_execute_rechecks_each_conversation_in_rails(self):
        plan = {"conversation_id": 13, "message_ids": [4]}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(retention, "CURSOR_PATH", Path(directory) / 'cursor'), \
             patch.object(retention, "LOCK_PATH", Path(directory) / 'lock'), \
             patch.object(retention, "rails", side_effect=[[plan], {"conversation_id": 13}]) as rails:
            retention.main(["--expire", "--execute"])
        self.assertEqual(rails.call_args_list[1].args, ("apply-expiry",))
        self.assertEqual(rails.call_args_list[1].kwargs, {"conversation_id": 13})

    def test_expiry_scans_past_failed_and_missing_early_conversations(self):
        def fake_rails(mode, **kwargs):
            if mode == "plan-expiry":
                if kwargs['after_id'] == 0:
                    return [{"conversation_id": 1, "message_ids": [1]},
                            {"conversation_id": 2, "skipped": "conversation_absent"}]
                return [{"conversation_id": 3, "message_ids": [3]}]
            if kwargs["conversation_id"] == 1:
                raise RuntimeError("external media")
            return {"conversation_id": kwargs["conversation_id"]}

        with tempfile.TemporaryDirectory() as directory, \
             patch.object(retention, "PAGE_SIZE", 2), \
             patch.object(retention, "MAX_EXPIRE_ATTEMPTS", 2), \
             patch.object(retention, "CURSOR_PATH", Path(directory) / 'cursor'), \
             patch.object(retention, "LOCK_PATH", Path(directory) / 'lock'), \
             patch.object(retention, "rails", side_effect=fake_rails) as rails:
            with self.assertRaisesRegex(RuntimeError, "expiry failed for conversation IDs \\[1\\]"):
                retention.main(["--expire", "--execute"])
            self.assertEqual(retention.read_cursor(), 2)
            retention.main(["--expire", "--execute"])
            self.assertEqual(retention.read_cursor(), 0)
        self.assertIn(call("plan-expiry", after_id=2), rails.call_args_list)
        self.assertIn(call("apply-expiry", conversation_id=3), rails.call_args_list)

    def test_replay_refuses_to_run_without_isolation_marker(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(SystemExit):
                retention.main(["--replay-dir", "/tmp/manifests", "--execute"])

    def test_replay_refuses_live_container_even_with_isolation_marker(self):
        with patch.dict("os.environ", {"SUPPORT_RESTORE_ISOLATED": "1"}):
            with patch.object(retention, "CONTAINER", "support-rails-1"):
                with self.assertRaises(SystemExit):
                    retention.main(["--replay-dir", "/tmp/manifests", "--execute"])

    def test_replay_accepts_verified_empty_manifest_set(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"SUPPORT_RESTORE_ISOLATED": "1"}), \
             patch.object(retention, "CONTAINER", "isolated-rails"), \
             patch.object(retention, "rails") as rails:
            retention.main(["--replay-dir", directory, "--execute", "--expected-manifests", "0"])
        rails.assert_not_called()

    def test_replay_rejects_incomplete_manifest_download(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"SUPPORT_RESTORE_ISOLATED": "1"}), \
             patch.object(retention, "CONTAINER", "isolated-rails"):
            with self.assertRaises(SystemExit):
                retention.main(["--replay-dir", directory, "--execute", "--expected-manifests", "2"])

    def test_requested_removal_requires_and_records_approving_actor(self):
        with self.assertRaises(SystemExit):
            retention.main(["--remove", "13", "--execute"])
        with patch.object(retention, "rails", return_value={"conversation_id": 13}) as rails:
            retention.main(["--remove", "13", "--execute", "--actor", "staff:42"])
        rails.assert_called_once_with("apply-request", conversation_id=13, actor="staff:42")


if __name__ == "__main__":
    unittest.main()
