import importlib.util
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / 'deploy/backup/backup-upload.py'
spec = importlib.util.spec_from_file_location('backup_upload', SCRIPT)
backup_upload = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup_upload)


class BackupUploadSelectionTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        state = Path(self.directory.name)
        self.patchers = [
            patch.object(backup_upload, 'STATE', state),
            patch.object(backup_upload, 'SPOOL', state / 'spool'),
            patch.object(backup_upload, 'PREFIX', state / 'spool/walg'),
            patch.object(backup_upload, 'RECEIPTS', state / 'receipts'),
        ]
        for item in self.patchers:
            item.start()
            self.addCleanup(item.stop)
        self.sent = []

        def fake_upload(path, _token, *, remove=True):
            self.sent.append(path.relative_to(backup_upload.PREFIX).as_posix())
            if remove:
                path.unlink()

        item = patch.object(backup_upload, 'upload', side_effect=fake_upload)
        item.start()
        self.addCleanup(item.stop)

    def test_wal_needs_completion_marker(self):
        wal_dir = backup_upload.PREFIX / 'wal_005'
        wal_dir.mkdir(parents=True)
        markers = backup_upload.SPOOL / '.ready'
        markers.mkdir()
        first = '000000010000000000000001'
        second = '000000010000000000000002'
        (wal_dir / (first + '.lz4')).write_bytes(b'complete')
        (wal_dir / (first + '.00000028.backup.lz4')).write_bytes(b'history')
        (wal_dir / (second + '.lz4')).write_bytes(b'not yet complete')
        (markers / first).touch()

        backup_upload.upload_wal('test-token')

        self.assertEqual(self.sent, ['wal_005/' + first + '.lz4'])
        self.assertFalse((markers / first).exists())
        self.assertTrue((wal_dir / (second + '.lz4')).exists())
        self.assertTrue((wal_dir / (first + '.00000028.backup.lz4')).exists())

    def test_wal_marker_recovers_after_payload_removed_with_history_receipt(self):
        wal_dir = backup_upload.PREFIX / 'wal_005'
        wal_dir.mkdir(parents=True)
        markers = backup_upload.SPOOL / '.ready'
        markers.mkdir()
        name = '000000010000000000000001'
        (markers / name).touch()
        receipts = backup_upload.RECEIPTS / 'wal_005'
        receipts.mkdir(parents=True)
        (receipts / (name + '.lz4.json')).write_text('{}')
        (receipts / (name + '.00000028.backup.lz4.json')).write_text('{}')

        backup_upload.upload_wal('test-token')

        self.assertFalse((markers / name).exists())
        self.assertEqual(self.sent, [])

    def test_backup_sentinel_is_sent_last_and_incomplete_tree_is_left(self):
        root = backup_upload.PREFIX / 'basebackups_005'
        complete = root / 'base_000000010000000000000003'
        incomplete = root / 'base_000000010000000000000004'
        (complete / 'tar_partitions').mkdir(parents=True)
        incomplete.mkdir()
        (complete / 'tar_partitions/part_001.tar.lz4').write_bytes(b'backup')
        (incomplete / 'chunk0').write_bytes(b'incomplete')
        sentinel = root / (complete.name + '_backup_stop_sentinel.json')
        sentinel.write_text('{}')

        backup_upload.upload_backups('test-token')

        self.assertEqual(self.sent, [
            'basebackups_005/' + complete.name + '/tar_partitions/part_001.tar.lz4',
            'basebackups_005/' + sentinel.name,
        ])
        self.assertFalse(complete.exists())
        self.assertTrue(incomplete.exists())
        self.assertIn(complete.name, (backup_upload.STATE / 'last-full').read_text())

    def test_replays_receipt_after_payload_was_removed(self):
        root = backup_upload.PREFIX / 'basebackups_005'
        name = 'base_000000010000000000000005'
        (root / name).mkdir(parents=True)
        receipt = backup_upload.RECEIPTS / 'basebackups_005' / name / 'chunk0.json'
        receipt.parent.mkdir(parents=True)
        receipt.write_text('{}')
        sentinel = root / (name + '_backup_stop_sentinel.json')
        sentinel.write_text('{}')

        backup_upload.upload_backups('test-token')

        self.assertEqual(self.sent, ['basebackups_005/' + sentinel.name])
        self.assertFalse(sentinel.exists())
        self.assertIn(name, (backup_upload.STATE / 'last-full').read_text())


class BackupUploadReceiptTest(unittest.TestCase):
    def test_token_refreshes_during_long_upload_run(self):
        with patch.object(backup_upload, 'access_token', side_effect=['first', 'second']) as mint, \
             patch.object(backup_upload.time, 'monotonic', side_effect=[0, 0, 10, 2701, 2701]):
            tokens = backup_upload.TokenSource()
            self.assertEqual(tokens(), 'first')
            self.assertEqual(tokens(), 'first')
            self.assertEqual(tokens(), 'second')
        self.assertEqual(mint.call_count, 2)

    def test_upload_keeps_token_out_of_argv_and_checks_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            prefix = state / 'spool/walg'
            path = prefix / 'wal_005/000000010000000000000001.lz4'
            path.parent.mkdir(parents=True)
            path.write_bytes(b'archived-wal')
            token = 'private-test-token'

            def fake_curl(args, **_kwargs):
                self.assertNotIn(token, ' '.join(args))
                self.assertEqual(args[args.index('--request') + 1], 'POST')
                self.assertEqual(args[args.index('--upload-file') + 1], str(path))
                config = Path(args[args.index('--config') + 1])
                self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
                self.assertIn(token, config.read_text())
                response = Path(args[args.index('-o') + 1])
                response.write_text(json.dumps({
                    'name': 'walg/wal_005/' + path.name,
                    'size': str(path.stat().st_size),
                    'md5Hash': backup_upload.digest(path),
                    'generation': '12345',
                }))
                return type('Result', (), {'stdout': '200'})()

            with patch.object(backup_upload, 'STATE', state), \
                 patch.object(backup_upload, 'PREFIX', prefix), \
                 patch.object(backup_upload, 'RECEIPTS', state / 'receipts'), \
                 patch.object(backup_upload.subprocess, 'run', side_effect=fake_curl):
                backup_upload.upload(path, lambda: token)

            self.assertFalse(path.exists())
            receipt = state / 'receipts/wal_005/000000010000000000000001.lz4.json'
            self.assertEqual(json.loads(receipt.read_text())['generation'], '12345')


if __name__ == '__main__':
    unittest.main()
