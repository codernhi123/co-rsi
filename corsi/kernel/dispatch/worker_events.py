# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Import Worker file transport under executor-authorized identities."""

import hashlib
import json
from datetime import UTC, datetime

from corsi.substrate.storage._archive_storage import (
    checked_path,
    durable_publish,
    encode_json,
    read_regular,
)
from corsi.substrate.storage.run_events import emergency
from corsi.substrate.telemetry.observation_stream import (
    ObservationCursor,
    ObservationGap,
    ObservationStream,
)


def collect_worker_events(events, directory, context):
    if events is None or context is None or getattr(events, "archive", None) is None:
        return
    execution_id = context["execution_id"]
    token = hashlib.sha256(execution_id.encode()).hexdigest()
    source = ObservationStream(directory / "observability", context["run_id"])
    try:
        progress = checked_path(events.archive.directory, f"observability/imports/{token}.json", create_parents=True)
        cursor = (
            ObservationCursor(
                **json.loads(
                    read_regular(
                        events.archive.directory,
                        progress.relative_to(events.archive.directory).as_posix(),
                    )
                )
            )
            if progress.exists()
            else None
        )
        while True:
            records, end = source.read_after(cursor)
            if not records:
                break
            for record in records:
                if any(record.get(key) != value for key, value in context.items()):
                    raise ValueError(f"Worker observation identity mismatch: {execution_id}: {record.get('record_id')}")
                try:
                    accepted = events.append_observation(dict(record, observed_at=datetime.now(UTC).isoformat()))
                except ValueError as exc:
                    raise ValueError(f"Worker observation rejected: {execution_id}: {exc}") from exc
                if not accepted:
                    return
            events.flush()
            # Storage accepts the complete page before its source position advances.
            durable_publish(progress, encode_json(vars(end)), replace=True)
            cursor = end
    except (OSError, ObservationGap):
        emergency()
