#!/usr/bin/env python3
"""Plan Chatwoot expiry/removal, execute it, or replay offsite exclusions.

The Rails operation rechecks the last-message clock under a table lock, writes
the immutable GCS exclusion, then deletes. Run on the support VM as root. The
default plan mode is read-only; replay is only for an unreachable restore.
"""

import argparse
import base64
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


CONTAINER = os.environ.get("SUPPORT_CHATWOOT_CONTAINER", "support-rails-1")
SCRIPT = Path(__file__).with_suffix(".rb")


PAGE_SIZE = 100
MAX_EXPIRE_ATTEMPTS = 100
CURSOR_PATH = Path('/var/lib/support-backup/retention-expiry-cursor')
LOCK_PATH = Path('/var/lib/support-backup/retention-expiry.lock')


def read_cursor():
    try:
        cursor = int(CURSOR_PATH.read_text().strip())
    except FileNotFoundError:
        return 0
    if cursor < 0:
        raise RuntimeError('invalid negative expiry cursor')
    return cursor


def write_cursor(value):
    with tempfile.NamedTemporaryFile(mode='w', dir=CURSOR_PATH.parent,
                                     prefix='.retention-cursor-', delete=False) as handle:
        temporary = Path(handle.name)
        try:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(f'{value}\n')
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, CURSOR_PATH)
        finally:
            temporary.unlink(missing_ok=True)


def expire(execute):
    after_id = read_cursor() if execute else 0
    attempts = 0
    failures = []
    while attempts < MAX_EXPIRE_ATTEMPTS:
        plans = rails('plan-expiry', after_id=after_id)
        if not plans:
            if execute and after_id:
                write_cursor(0)
            break
        for plan in plans:
            after_id = plan['conversation_id']
            attempts += 1
            if 'skipped' in plan:
                result = plan
            elif execute:
                try:
                    result = rails('apply-expiry', conversation_id=after_id)
                except Exception as error:
                    failures.append(after_id)
                    result = {'conversation_id': after_id, 'error': str(error)}
            else:
                result = plan
            print(json.dumps(result, sort_keys=True))
            if execute:
                write_cursor(after_id)
            if attempts >= MAX_EXPIRE_ATTEMPTS:
                break
        if attempts >= MAX_EXPIRE_ATTEMPTS or not execute:
            break
        if len(plans) < PAGE_SIZE:
            write_cursor(0)
            break
    if failures:
        raise RuntimeError(f'expiry failed for conversation IDs {failures}; later IDs were still attempted')


def rails(mode, *, conversation_id=None, manifest=None, actor=None, after_id=None):
    environment = ["-e", f"RETENTION_MODE={mode}"]
    if conversation_id is not None:
        environment += ["-e", f"RETENTION_ID={conversation_id}"]
    if manifest is not None:
        encoded = base64.b64encode(json.dumps(manifest, separators=(",", ":")).encode()).decode()
        environment += ["-e", f"RETENTION_MANIFEST_B64={encoded}"]
    if actor is not None:
        environment += ["-e", f"RETENTION_ACTOR={actor}"]
    if after_id is not None:
        environment += ["-e", f"RETENTION_AFTER_ID={after_id}"]
    result = subprocess.run(
        ["docker", "exec", "-i", *environment, CONTAINER, "bundle", "exec", "rails", "runner", "-"],
        input=SCRIPT.read_text(), text=True, capture_output=True, check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr[-3000:] or result.stdout[-3000:])
    records = [line.removeprefix("SUPPORT_RETENTION_JSON=") for line in result.stdout.splitlines()
               if line.startswith("SUPPORT_RETENTION_JSON=")]
    if len(records) != 1:
        raise RuntimeError("Rails did not return exactly one retention result")
    return json.loads(records[0])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--expire", action="store_true", help="plan conversations older than 36 months")
    choice.add_argument("--remove", type=int, metavar="ID", help="plan an approved requested removal")
    choice.add_argument("--replay-dir", type=Path, help="replay downloaded exclusions on an isolated restore")
    parser.add_argument("--execute", action="store_true", help="record exclusions and apply deletion")
    parser.add_argument("--actor", help="approving staff ID for a requested removal, e.g. staff:42")
    parser.add_argument("--expected-manifests", type=int,
                        help="verified offsite exclusion count for an isolated replay")
    args = parser.parse_args(argv)
    if args.replay_dir:
        if not args.execute or os.environ.get("SUPPORT_RESTORE_ISOLATED") != "1":
            parser.error("replay needs --execute and SUPPORT_RESTORE_ISOLATED=1")
        if CONTAINER == "support-rails-1":
            parser.error("replay needs SUPPORT_CHATWOOT_CONTAINER set to an isolated restore")
        paths = sorted(args.replay_dir.glob("*.json"))
        if args.expected_manifests is None or args.expected_manifests < 0:
            parser.error("replay needs a nonnegative --expected-manifests count from the offsite listing")
        if len(paths) != args.expected_manifests:
            parser.error("downloaded exclusion count differs from the verified offsite listing")
        for path in paths:
            print(json.dumps(rails("replay", manifest=json.loads(path.read_text())), sort_keys=True))
        return
    if args.expire:
        if args.execute:
            descriptor = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
            with os.fdopen(descriptor, 'w') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise RuntimeError('another expiry run is already active') from error
                expire(True)
        else:
            expire(False)
    else:
        if args.remove <= 0:
            parser.error("conversation ID must be positive")
        if args.execute and (not args.actor or not re.fullmatch(r"staff:[0-9]{1,12}", args.actor)):
            parser.error("requested removal needs --actor staff:ID")
        mode = "apply-request" if args.execute else "plan-request"
        print(json.dumps(rails(mode, conversation_id=args.remove, actor=args.actor if args.execute else None), sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"retention failed: {error}", file=sys.stderr)
        sys.exit(1)
