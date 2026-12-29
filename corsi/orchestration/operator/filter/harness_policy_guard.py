# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate evolved harness guidance files against size, emptiness, and configurable regex policies."""

from __future__ import annotations

import re

from corsi.contracts.interfaces import FilterOperator
from corsi.contracts.models import Decision
from corsi.contracts.validation import InvalidOperatorOutput, OperatorConfigurationError
from corsi.orchestration.operator._artifact_task import matches, validate_relative_globs
from corsi.substrate.storage.scope_guard import ScopeGuard


def _compile_patterns(raw: object, label: str) -> tuple[tuple[str, re.Pattern[str]], ...]:
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item for item in raw):
        raise OperatorConfigurationError(f"{label} must be a list of non-empty regex strings")
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for item in raw:
        try:
            compiled.append((item, re.compile(item, re.IGNORECASE | re.MULTILINE)))
        except re.error as exc:
            raise OperatorConfigurationError(f"Invalid regex in {label}: {item!r} ({exc})") from None
    return tuple(compiled)


def _validate_optional_limit(value: object, label: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise OperatorConfigurationError(f"{label} must be a positive integer")
    return value


class HarnessPolicyGuard(FilterOperator):
    """Validate evolved harness files against Scope, size bounds, and configurable text policies."""

    retry_safe = True

    def __init__(
        self,
        paths: list[str],
        max_file_bytes: int | None = None,
        max_total_bytes: int | None = None,
        require_nonempty: bool = True,
        forbidden_patterns: list[str] | None = None,
        required_patterns: list[str] | None = None,
    ) -> None:
        try:
            validated_paths = validate_relative_globs(paths, "paths")
        except ValueError as exc:
            raise OperatorConfigurationError(str(exc)) from None
        if not validated_paths:
            raise OperatorConfigurationError("paths must contain at least one relative glob pattern")
        if not isinstance(require_nonempty, bool):
            raise OperatorConfigurationError("require_nonempty must be a boolean")
        self.paths = tuple(validated_paths)
        self.max_file_bytes = _validate_optional_limit(max_file_bytes, "max_file_bytes")
        self.max_total_bytes = _validate_optional_limit(max_total_bytes, "max_total_bytes")
        self.require_nonempty = require_nonempty
        self._forbidden = _compile_patterns(
            [] if forbidden_patterns is None else forbidden_patterns,
            "forbidden_patterns",
        )
        self._required = _compile_patterns(
            [] if required_patterns is None else required_patterns,
            "required_patterns",
        )

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from corsi.substrate.configuration import fields

        del base_dir
        result = fields(
            config,
            dict(
                max_file_bytes=None,
                max_total_bytes=None,
                require_nonempty=True,
                forbidden_patterns=[],
                required_patterns=[],
            ),
            ("paths",),
        )
        instance = cls(**result)
        return dict(
            paths=list(instance.paths),
            max_file_bytes=instance.max_file_bytes,
            max_total_bytes=instance.max_total_bytes,
            require_nonempty=instance.require_nonempty,
            forbidden_patterns=[pattern for pattern, _ in instance._forbidden],
            required_patterns=[pattern for pattern, _ in instance._required],
        )

    def _check_matched_files(self, candidate) -> Decision:
        matched = [
            (path, data)
            for path, data in sorted(candidate.files.items())
            if any(matches(path, pattern) for pattern in self.paths)
        ]
        if not matched:
            return Decision(False, f"No harness files matched configured paths: {list(self.paths)}")
        total_bytes = 0
        decoded_chunks: list[str] = []
        for path, raw in matched:
            size = len(raw)
            total_bytes += size
            if self.max_file_bytes is not None and size > self.max_file_bytes:
                return Decision(False, f"Harness file exceeds max_file_bytes ({size} > {self.max_file_bytes}): {path}")
            text = raw.decode("utf-8", errors="replace")
            if self.require_nonempty and not text.strip():
                return Decision(False, f"Harness file is empty: {path}")
            for raw_pattern, regex in self._forbidden:
                if regex.search(text):
                    return Decision(False, f"Harness file {path} matched forbidden policy pattern: {raw_pattern}")
            decoded_chunks.append(text)
        if self.max_total_bytes is not None and total_bytes > self.max_total_bytes:
            return Decision(
                False, f"Harness guidance exceeds max_total_bytes ({total_bytes} > {self.max_total_bytes})"
            )
        combined = "\n".join(decoded_chunks)
        for raw_pattern, regex in self._required:
            if not regex.search(combined):
                return Decision(False, f"Harness guidance missing required pattern: {raw_pattern}")
        return Decision(True, f"Harness policy valid; checked_files={len(matched)}; total_bytes={total_bytes}")

    def check(self, parent, candidate, diff, rollout, ctx):
        del parent, rollout
        scope_spec = getattr(getattr(ctx, "state", None), "scope_spec", None)
        if scope_spec is None:
            raise InvalidOperatorOutput("HarnessPolicyGuard requires the managed Recipe Scope")
        scope = ScopeGuard(scope_spec)
        for violation in scope.violations(diff):
            return Decision(False, f"Scope forbids {violation.kind} of {violation.path}: {violation.access}")
        return self._check_matched_files(candidate)
