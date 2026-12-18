# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare and replay the pinned scorer's repository dependency responses."""

import json
from contextlib import contextmanager
from threading import Lock
from types import SimpleNamespace

from corsi.adapters.benchmarks.pinned_data import digest, encode
from corsi.substrate.storage._archive_storage import durable_publish, read_regular

from .scoring import DependencySetupError, OfflineDependencyError
from .workspace_source import checkout_dependency, dependency_location, dependency_workspace

DEPENDENCY_REQUEST_TIMEOUT = (10, 30)
_LOADER_LOCK = Lock()


def _frozen_response(root, filename, url):
    try:
        record = json.loads(read_regular(root, filename))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise DependencySetupError("Unreadable frozen SWE-bench dependency") from exc
    if not isinstance(record, dict) or record.get("url") != url:
        raise DependencySetupError("Frozen SWE-bench dependency identity changed")
    status, body = record.get("status"), record.get("body")
    if status not in (200, 404) or not isinstance(body, str):
        raise DependencySetupError("Invalid frozen SWE-bench dependency status or body")
    if status == 404 and body:
        raise DependencySetupError("Frozen SWE-bench dependency absence must have an empty body")
    if record.get("sha256") != digest(encode([status, body])):
        raise DependencySetupError("Frozen SWE-bench dependency checksum changed")
    return SimpleNamespace(status_code=status, text=body)


def _freeze_response(root, filename, url, response):
    status = response.status_code
    body = response.text if status == 200 else ""
    record = dict(url=url, status=status, body=body, sha256=digest(encode([status, body])))
    durable_publish(root / filename, encode(record))


def _lookup(*, offline, prepare, cancelled=lambda: False, timeout=DEPENDENCY_REQUEST_TIMEOUT):
    import requests

    root = dependency_workspace()
    resolved = {}

    def get(url, **kwargs):
        if cancelled():
            raise InterruptedError("SWE-bench scoring dependency preparation cancelled")
        location = dependency_location(url)
        if location is not None:
            url = "https://raw.githubusercontent.com/" + "/".join(location)
        if url in resolved:
            return resolved[url]
        if prepare and location is None:
            raise DependencySetupError("SWE-bench scoring dependency is not a pinned repository file")
        if prepare and root is None:
            raise DependencySetupError("SWE-bench scoring dependency preparation requires the workspace store")
        filename = f"scoring-dependency-{digest(url.encode())}.json"
        response = None
        if location is not None and root is not None:
            frozen = _frozen_response(root, filename, url)
            if frozen is not None:
                resolved[url] = frozen
                return frozen
            observed = checkout_dependency(location, root)
            if observed is not None:
                status, body = observed
                response = SimpleNamespace(status_code=status, text=body)
        if response is None:
            if offline:
                label = f": {location[0]}@{location[1]}/{location[2]}" if location is not None else ""
                raise OfflineDependencyError(f"Offline SWE-bench scoring dependency is missing{label}")
            response = requests.get(url, timeout=timeout, **kwargs)
            status = response.status_code
            if status in (408, 429) or 500 <= status < 600:
                # The official loader silently skips a requirements include on non-200.
                raise DependencySetupError(f"Transient HTTP {status} fetching a SWE-bench dependency")
            if prepare and status not in (200, 404):
                raise DependencySetupError(f"HTTP {status} cannot establish a frozen SWE-bench dependency")
        if prepare:
            _freeze_response(root, filename, url, response)
        resolved[url] = response
        return response

    return get


@contextmanager
def dependency_loader(*, offline, prepare=False, cancelled=lambda: False, timeout=DEPENDENCY_REQUEST_TIMEOUT):
    """Use an isolated request adapter while running the official Python loaders."""
    from swebench.harness.test_spec import python as test_spec

    with _LOADER_LOCK:
        previous = test_spec.requests
        test_spec.requests = SimpleNamespace(
            get=_lookup(offline=offline, prepare=prepare, cancelled=cancelled, timeout=timeout)
        )
        loaders = (test_spec.get_requirements_by_commit, test_spec.get_environment_yml_by_commit)
        for loader in loaders:
            loader.cache_clear()
        try:
            yield test_spec
        finally:
            test_spec.requests = previous
            for loader in loaders:
                loader.cache_clear()
