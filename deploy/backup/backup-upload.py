#!/usr/bin/env python3
"""Ship finalized WAL-G file-backend objects to create-only GCS.

WAL-G still owns the backup format. This program only copies its completed files,
publishes each backup stop sentinel last, and records GCS's upload receipt.
"""

import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from urllib.parse import quote


STATE = Path('/var/lib/support-backup')
SPOOL = STATE / 'spool'
PREFIX = SPOOL / 'walg'
RECEIPTS = STATE / 'receipts'
KEY = '/etc/support/secrets/walg_gcs'
BUCKET = 'chatwoot-backups'
BACKUP_LOCK = Path('/run/lock/postgres-backup.lock')
SENTINEL_SUFFIX = '_backup_stop_sentinel.json'
WAL_NAME = re.compile(
    r'[0-9A-F]{24}(?:\.partial|\.[0-9A-F]{8}\.backup)?|[0-9A-F]{8}\.history'
)


def digest(path):
    md5 = hashlib.md5(usedforsecurity=False)
    with path.open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            md5.update(block)
    return base64.b64encode(md5.digest()).decode('ascii')


def regular(path):
    return stat.S_ISREG(path.lstat().st_mode)


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix='.receipt-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as output:
            json.dump(data, output, sort_keys=True)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def access_token():
    env = dict(os.environ, CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE=KEY)
    result = subprocess.run(
        ['gcloud', 'auth', 'print-access-token'], env=env,
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


class TokenSource:
    def __init__(self):
        self.value = None
        self.refresh_at = 0.0

    def __call__(self):
        # Google access tokens normally last an hour. Start each possible
        # ten-minute object upload with at least fifteen minutes of headroom.
        if time.monotonic() >= self.refresh_at:
            self.value = access_token()
            self.refresh_at = time.monotonic() + 45 * 60
        return self.value


def upload(path, token, *, remove=True):
    if not regular(path):
        raise RuntimeError(f'not a regular WAL-G object: {path}')
    relative = path.relative_to(PREFIX).as_posix()
    object_name = 'walg/' + relative
    receipt = RECEIPTS / (relative + '.json')
    before = path.stat()
    checksum = digest(path)
    if receipt.exists():
        saved = json.loads(receipt.read_text())
        if saved.get('size') != before.st_size or saved.get('md5Hash') != checksum:
            raise RuntimeError(f'local object differs from its GCS receipt: {relative}')
    else:
        config_fd, config_name = tempfile.mkstemp(prefix='gcs-auth-', dir=STATE)
        response_fd, response_name = tempfile.mkstemp(prefix='gcs-response-', dir=STATE)
        try:
            with os.fdopen(config_fd, 'w') as config:
                config.write(f'header = "Authorization: Bearer {token()}"\n')
            os.close(response_fd)
            url = ('https://storage.googleapis.com/upload/storage/v1/b/' +
                   BUCKET + '/o?uploadType=media&name=' + quote(object_name, safe='') +
                   '&ifGenerationMatch=0')
            result = subprocess.run(
                ['curl', '-sS', '--connect-timeout', '10', '--max-time', '600',
                 '--config', config_name, '-H', 'Content-Type: application/octet-stream',
                 '--request', 'POST', '--upload-file', str(path), '-o', response_name,
                 '-w', '%{http_code}', url],
                capture_output=True, text=True, check=True,
            )
            if result.stdout not in {'200', '201'}:
                raise RuntimeError(f'GCS upload HTTP {result.stdout} for {relative}')
            remote = json.loads(Path(response_name).read_text())
            after = path.stat()
            if (before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns or
                    remote.get('name') != object_name or
                    remote.get('size') != str(before.st_size) or
                    remote.get('md5Hash') != checksum or not remote.get('generation')):
                raise RuntimeError(f'GCS receipt or local file changed for {relative}')
            atomic_json(receipt, {
                'name': object_name, 'generation': remote['generation'],
                'size': before.st_size, 'md5Hash': checksum,
            })
        finally:
            os.unlink(config_name)
            os.unlink(response_name)
    if remove:
        path.unlink()
    print(f'uploaded {relative}')


def upload_wal(token):
    marker_dir = SPOOL / '.ready'
    wal_dir = PREFIX / 'wal_005'
    if not marker_dir.is_dir() or not wal_dir.is_dir():
        raise RuntimeError('WAL-G spool or completion-marker directory is missing')
    for marker in sorted(marker_dir.iterdir()):
        if not regular(marker) or not WAL_NAME.fullmatch(marker.name):
            raise RuntimeError(f'unexpected WAL completion marker: {marker.name}')
        matches = [
            p for p in wal_dir.glob(marker.name + '.*')
            if p.is_file() and '.' not in p.name[len(marker.name) + 1:]
        ]
        exact = wal_dir / marker.name
        if exact.is_file():
            matches.append(exact)
        if not matches:
            # A prior run may have crashed after recording GCS's receipt and
            # removing the WAL file, but before removing the completion marker.
            receipt_dir = RECEIPTS / 'wal_005'
            prior = [
                p for p in receipt_dir.glob(marker.name + '.*.json')
                if p.is_file() and '.' not in p.name[len(marker.name) + 1:-len('.json')]
            ]
            exact_receipt = receipt_dir / (marker.name + '.json')
            if exact_receipt.is_file():
                prior.append(exact_receipt)
            if len(prior) == 1:
                marker.unlink()
                continue
        if len(matches) != 1:
            raise RuntimeError(f'expected one WAL-G file for {marker.name}; got {len(matches)}')
        upload(matches[0], token)
        marker.unlink()


def remove_empty_tree(directory):
    for root, _dirs, _files in os.walk(directory, topdown=False):
        Path(root).rmdir()


def upload_backups(token):
    backup_dir = PREFIX / 'basebackups_005'
    if not backup_dir.is_dir():
        raise RuntimeError('WAL-G base-backup directory is missing')
    for sentinel in sorted(backup_dir.glob('*' + SENTINEL_SUFFIX)):
        if not regular(sentinel):
            raise RuntimeError(f'invalid backup sentinel: {sentinel.name}')
        name = sentinel.name.removesuffix(SENTINEL_SUFFIX)
        if not re.fullmatch(r'base_[0-9A-F_]+', name):
            raise RuntimeError(f'invalid backup name: {name}')
        payload = backup_dir / name
        if not payload.is_dir():
            raise RuntimeError(f'backup payload directory missing: {name}')
        files = sorted(p for p in payload.rglob('*') if p.is_file())
        prior = RECEIPTS / 'basebackups_005' / name
        if not files and not any(prior.rglob('*.json')):
            raise RuntimeError(f'backup payload is empty: {name}')
        for path in files:
            upload(path, token)
        # WAL-G uses this sentinel as the signal that a backup is restorable.
        upload(sentinel, token, remove=False)
        remove_empty_tree(payload)
        marker = STATE / 'last-full'
        temporary = STATE / 'last-full.tmp'
        temporary.write_text(datetime.now(timezone.utc).isoformat() + ' ' + name + '\n')
        os.chmod(temporary, 0o600)
        os.replace(temporary, marker)
        sentinel.unlink()


def main():
    if sys.argv[1:] not in ([], ['--wait']):
        raise ValueError('usage: backup-upload [--wait]')
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = STATE / 'upload.lock'
    with lock.open('w') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (
                0 if sys.argv[1:] == ['--wait'] else fcntl.LOCK_NB
            ))
        except BlockingIOError:
            # The minute cron run should not stack up behind a large upload.
            return
        token = TokenSource()
        upload_wal(token)
        # A backup-push may still be filling its local tree. WAL upload continues,
        # but base-backup files are copied only after that process exits.
        with BACKUP_LOCK.open('a') as backup_lock:
            try:
                fcntl.flock(backup_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            upload_backups(token)


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError, ValueError) as exc:
        print(f'backup upload failed: {exc}', file=sys.stderr)
        sys.exit(1)
