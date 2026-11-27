#!/usr/bin/env python3
"""Say whether a main push changed anything that may affect the agent deployment.

Input is the NUL-delimited output of `git diff --name-only -z BEFORE AFTER`.
Unknown paths deliberately trigger deployment.
"""

import sys


NON_AGENT_PREFIXES = (
    '.github/',
    'deploy/backup/',
    'deploy/retention/',
    'docs/',
    'tests/',
)
NON_AGENT_FILES = {
    'AGENTS.md',
    'README.md',
    'deploy/chatwoot.env.example',
}


def needs_deploy(paths):
    return any(
        path not in NON_AGENT_FILES
        and not path.startswith(NON_AGENT_PREFIXES)
        for path in paths
    )


if __name__ == '__main__':
    changed = [path.decode('utf-8') for path in sys.stdin.buffer.read().split(b'\0') if path]
    print(str(needs_deploy(changed)).lower())
