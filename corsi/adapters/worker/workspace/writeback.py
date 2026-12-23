# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Audit edits to an existing Worker workspace."""


def writeback_existing(root, before, after, changed, record):
    """Audit completed and partial file writes; this does not provide a transaction."""
    attempted = record.setdefault("write_attempted_paths", [])
    for name in changed:
        attempted.append(name)
        path = root / name
        try:
            path.write_bytes(after[name])
        except BaseException:
            try:
                if path.read_bytes() != before[name]:
                    record.setdefault("partial_write_paths", []).append(name)
                    record["partial_writeback"] = True
            except (OSError, ValueError) as error:
                record["writeback_uncertain"] = True
                record["writeback_audit_error_type"] = type(error).__name__
            if record["written_paths"]:
                record["partial_writeback"] = True
            raise
        record["written_paths"].append(name)
