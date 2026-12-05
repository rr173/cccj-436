"""JSON-file persistence with atomic replace and an append-only event log.

State layout on disk::

    <root>/<doc_id>/state.json   snapshot of the whole store slice
    <root>/<doc_id>/events.jsonl append-only audit log (one event per line)

The snapshot is written via temp file + ``os.replace`` so a crash can never
leave a half-written document, and a checksum guards against truncated files.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import tempfile
import time


class StoreError(RuntimeError):
    pass


def _checksum(payload):
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(blob).hexdigest()


class JsonStore:
    """One directory per train event.  Thread/process safe via fcntl lock."""

    def __init__(self, root):
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)

    def _doc_dir(self, doc_id):
        if not isinstance(doc_id, str) or not doc_id:
            raise StoreError("invalid doc_id")
        safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in doc_id)
        return os.path.join(self.root, safe)

    def exists(self, doc_id):
        return os.path.isfile(os.path.join(self._doc_dir(doc_id), "state.json"))

    def list_ids(self):
        out = []
        for name in sorted(os.listdir(self.root)):
            d = os.path.join(self.root, name)
            if os.path.isdir(d) and os.path.isfile(os.path.join(d, "state.json")):
                try:
                    with open(os.path.join(d, "state.json"), encoding="utf-8") as fh:
                        out.append(json.load(fh)["doc"]["doc_id"])
                except (OSError, ValueError, KeyError):
                    continue
        return out

    def _read_state(self, doc_id):
        path = os.path.join(self._doc_dir(doc_id), "state.json")
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                return None
            raise StoreError("cannot read state for %r: %s" % (doc_id, exc))
        except ValueError as exc:
            raise StoreError("corrupt state for %r: %s" % (doc_id, exc))
        if data.get("checksum") != _checksum(data.get("body")):
            raise StoreError("checksum mismatch for %r" % (doc_id,))
        return data["body"]

    def load(self, doc_id):
        return self._read_state(doc_id)

    def save(self, doc_id, body, events=None):
        """Atomically replace the snapshot; optionally append audit events."""
        d = self._doc_dir(doc_id)
        os.makedirs(d, exist_ok=True)
        lock_path = os.path.join(d, ".lock")
        with open(lock_path, "a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                if events:
                    with open(os.path.join(d, "events.jsonl"), "a", encoding="utf-8") as fh:
                        for ev in events:
                            fh.write(json.dumps(ev, sort_keys=True) + "\n")
                        fh.flush()
                        os.fsync(fh.fileno())
                snapshot = {"version": 1, "written_at": time.time(),
                            "checksum": _checksum(body), "body": body}
                fd, tmp = tempfile.mkstemp(dir=d, prefix=".state-", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(snapshot, fh, sort_keys=True)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(tmp, os.path.join(d, "state.json"))
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def read_events(self, doc_id):
        path = os.path.join(self._doc_dir(doc_id), "events.jsonl")
        if not os.path.isfile(path):
            return []
        out = []
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    out.append(json.loads(line))
        return out
