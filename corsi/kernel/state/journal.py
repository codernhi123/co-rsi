# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Runtime facts use the archive as the sole committed progress index."""

import hashlib
import json
import threading
from datetime import UTC, datetime

from corsi.kernel.component_identity import discard_digest, recipe_identity, runtime_identity
from corsi.substrate.storage._archive_storage import read_regular


class Journal:
    def __init__(self, archive):
        from corsi.substrate.storage.run_events import for_archive

        self.archive = archive
        self.events = for_archive(archive)
        self._lock = threading.RLock()

    def get(self, key):
        with self._lock:
            return self._get_unlocked(key)

    def _get_unlocked(self, key):
        record = self.archive.get(f"runtime:{key}")
        if record is None:
            token = hashlib.sha256(key.encode()).hexdigest()
            path = f"runtime/{token}.json"
            if not (self.archive.directory / path).exists():
                return None
            value = json.loads(read_regular(self.archive.directory, path))
            if not key.startswith("event:"):
                from corsi.substrate.storage._archive_storage import artifact_digest

                self.event(
                    f"reconciled:{key}",
                    "recovery_recorded",
                    action="reconciled",
                    artifacts=[dict(path=path, sha256=artifact_digest(self.archive.directory, path))],
                    metadata=dict(key=key),
                )
            self._commit(key, path)
        else:
            artifact = record["event"]["artifacts"][0]
            value = json.loads(read_regular(self.archive.directory, artifact["path"]))
        if key == "run":
            return runtime_identity(value)
        if key == "recipe:identity":
            return recipe_identity(value)
        if key.startswith("call:") and key.endswith(":identity"):
            discard_digest(value.get("implementation"))
        return value

    def put(self, key, value):
        with self._lock:
            value = json.loads(json.dumps(value, allow_nan=False))
            old = self._get_unlocked(key)
            if old is not None:
                if old != value:
                    raise ValueError(f"Runtime identity conflict: {key}")
                return old
            token = hashlib.sha256(key.encode()).hexdigest()
            artifact = self.archive.write_json_artifact(f"runtime/{token}.json", value)
            self._commit(key, artifact["path"])
            return value

    def _commit(self, key, path):
        from corsi.substrate.storage._archive_storage import artifact_digest

        artifact = dict(path=path, sha256=artifact_digest(self.archive.directory, path))
        timestamp = (self.archive.directory / path).stat().st_mtime
        context = {}
        if key.startswith("call:") and key.endswith((":identity", ":terminal")):
            context["call_id"] = key[5:-9]
        if ":execution:" in key and not key.startswith("event:"):
            context["call_id"] = key.rsplit(":execution:", 1)[0]
            value = json.loads(read_regular(self.archive.directory, path))
            if isinstance(value.get("execution_id"), str) and value["execution_id"]:
                context["execution_id"] = value["execution_id"]
        self.events.append_fact(
            dict(
                record_id=f"runtime:{key}",
                run_id=self.archive.run_id,
                occurred_at=datetime.fromtimestamp(timestamp, UTC).isoformat(),
                kind="runtime_recorded",
                artifacts=[artifact],
                metadata={"key": key},
                **context,
            )
        )

    def event(self, record_id, kind, **fields):
        with self._lock:
            existing = self.archive.get(record_id)
            if existing is not None:
                if existing["event"]["kind"] != kind or any(existing["event"].get(k) != v for k, v in fields.items()):
                    raise ValueError(f"Event identity conflict: {record_id}")
                return existing
            from corsi.substrate.storage.run_events import event_context

            common = {
                key: value
                for key, value in event_context.get().items()
                if key in ("call_id", "execution_id", "trace_id", "span_id", "parent_span_id")
            }
            common.update(fields)
            event = dict(
                record_id=record_id,
                run_id=self.archive.run_id,
                occurred_at=datetime.now(UTC).isoformat(),
                kind=kind,
                **common,
            )
            frozen = self._get_unlocked(f"event:{record_id}")
            if frozen is None:
                frozen = self.put(f"event:{record_id}", event)
            return self.events.append_fact(frozen)
