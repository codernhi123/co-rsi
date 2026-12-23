# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Load the shared run projection in a checkout or standalone installation."""

import importlib.util
from pathlib import Path

_relative = Path(__file__).resolve()
_bundled = _relative.with_name("_corsi_view_records.py")
_checkout_paths = (parent / "corsi/report/records.py" for parent in _relative.parents)
_checkout = next((path for path in _checkout_paths if path.is_file()), None)

_mounted = Path("/rsi-lab-view-records.py") if _relative.parent == Path("/rsi-lab") else None
_source = next((path for path in (_bundled, _checkout, _mounted) if path is not None and path.is_file()), None)
if _source is None:
    from corsi.report import records as _records
else:
    _spec = importlib.util.spec_from_file_location("_corsi_view_records", _source)
    _records = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_records)

projection = _records

artifact = _records.artifact
decode_event = _records.decode_event
events = _records.events
overview = _records.overview
page = _records.page
summary = _records.summary
cached_summary = _records.cached_summary
summary_runtime_key = _records.summary_runtime_key
verify_file = _records.verify_file
group_series = _records.group_series
evolution_tree_view = _records.evolution_tree_view
