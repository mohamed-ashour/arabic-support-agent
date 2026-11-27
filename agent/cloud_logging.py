"""Ship the agent's JSON log records to Cloud Logging, standard library only.

Cloud Logging keeps them 30 days (the ``_Default`` bucket's retention) and its alert policies
email the owner. The VM's own service account signs the
writes through the metadata server, so there is no key file. Shipping is best-effort and never
blocks a turn: records wait in a bounded queue, a background thread sends them in batches, and a
failed batch is dropped and counted. stdout still gets every record, so ``docker logs`` works
whatever happens here.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from collections import deque
from typing import Callable

WRITE_URL = "https://logging.googleapis.com/v2/entries:write"
METADATA = "http://metadata.google.internal/computeMetadata/v1/"


class CloudLogging:
    def __init__(self, send: Callable[[list[dict]], None], *, project: str, log_name: str, resource: dict,
                 max_queue: int = 5000, batch_size: int = 200):
        self.send = send
        self.log_name = f"projects/{project}/logs/{log_name}"
        self.resource = resource
        self.max_queue = max_queue
        self.batch_size = batch_size
        self.queue: deque = deque()
        self.lock = threading.Lock()
        self.dropped = 0

    def submit(self, record: dict) -> None:
        with self.lock:
            if len(self.queue) >= self.max_queue:
                self.dropped += 1
                return
            self.queue.append(record)

    def flush(self) -> None:
        while True:
            with self.lock:
                batch = [self.queue.popleft() for _ in range(min(self.batch_size, len(self.queue)))]
            if not batch:
                return
            try:
                self.send([self._entry(r) for r in batch])
            except Exception as e:
                with self.lock:
                    self.dropped += len(batch)
                    dropped = self.dropped
                print(json.dumps({"event": "cloud_logging_failed", "error": type(e).__name__,
                                  "dropped_total": dropped}), file=sys.stderr, flush=True)

    def _entry(self, record: dict) -> dict:
        return {"logName": self.log_name, "resource": self.resource, "timestamp": record.get("time"),
                "severity": record.get("severity", "INFO"), "jsonPayload": record}

    def run_forever(self, every: float = 5.0) -> None:
        while True:
            time.sleep(every)
            self.flush()


def _metadata(path: str) -> str:
    request = urllib.request.Request(METADATA + path, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(request, timeout=5) as r:
        return r.read().decode()


class MetadataSender:
    """Writes entries with the VM service account's token, refreshed a minute before expiry."""

    def __init__(self):
        self.token, self.expires = "", 0.0

    def __call__(self, entries: list[dict]) -> None:
        if time.monotonic() > self.expires - 60:
            token = json.loads(_metadata("instance/service-accounts/default/token"))
            self.token, self.expires = token["access_token"], time.monotonic() + int(token["expires_in"])
        body = json.dumps({"entries": entries, "partialSuccess": True}, ensure_ascii=False).encode()
        request = urllib.request.Request(WRITE_URL, data=body, method="POST",
                                         headers={"Authorization": f"Bearer {self.token}",
                                                  "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as r:
            r.read()


def from_metadata(log_name: str) -> CloudLogging:
    """A shipper for this GCE instance; raises if the metadata server cannot be reached."""
    project = _metadata("project/project-id")
    resource = {"type": "gce_instance", "labels": {
        "project_id": project, "instance_id": _metadata("instance/id"),
        "zone": _metadata("instance/zone").rsplit("/", 1)[-1]}}
    return CloudLogging(MetadataSender(), project=project, log_name=log_name, resource=resource)
