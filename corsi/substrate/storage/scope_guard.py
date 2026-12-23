# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Immutable path permissions, three-tier protection, violation reports and diagnostics (S_03)."""

import re
import warnings
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from corsi.contracts.models import FileAccess, FileChange, ScopeSpec, validate_relative_path

TIER1_LOCKED_GLOBS: tuple[str, ...] = (
    ".git",
    ".git/hooks/**",
    ".git/config",
    ".gitmodules",
    "**/.git",
    "**/.git/hooks/**",
    "**/.git/config",
    "**/.gitmodules",
    ".bashrc",
    ".bash_profile",
    ".zshrc",
    ".profile",
    "**/.bashrc",
    "**/.bash_profile",
    "**/.zshrc",
    "**/.profile",
)

TIER3_EXECUTABLE_CONFIG_GLOBS: tuple[str, ...] = (
    ".claude/hooks/**",
    ".codex/hooks/**",
    ".claude/plugins/**",
    ".claude/settings.json",
    ".codex/config.toml",
    ".mcp.json",
    "**/.mcp.json",
    "**/.claude/hooks/**",
    "**/.codex/hooks/**",
    "**/.claude/plugins/**",
    "**/.claude/settings.json",
    "**/.codex/config.toml",
)

_CONCRETE_TIER1_PATHS: tuple[str, ...] = (
    ".git",
    ".git/config",
    ".gitmodules",
    ".git/hooks/pre-commit",
    ".bashrc",
    ".bash_profile",
    ".zshrc",
    ".profile",
)


class ScopeConfigurationError(ValueError):
    """An unsupported or unsafe rule must be corrected before using a Scope."""


class ScopeWarning(UserWarning):
    """A valid Scope configuration or view grants no file visibility."""


@dataclass(frozen=True)
class RuleMatch:
    access: FileAccess
    pattern: str


@dataclass(frozen=True)
class ScopeViolationDetail:
    """Safe to pass to an operator: rule metadata only, with no file contents."""

    path: str
    kind: Literal["added", "modified", "deleted"]
    access: FileAccess
    matched_rules: tuple[RuleMatch, ...]


def _compile(pattern: str) -> re.Pattern[str]:
    try:
        validate_relative_path(pattern)
    except ValueError as exc:
        raise ScopeConfigurationError(f"Invalid Scope rule {pattern!r}: {exc}") from exc
    if any(character in pattern for character in "?[]{}!()|+^$"):
        raise ScopeConfigurationError(f"Unsupported Scope rule syntax: {pattern!r}")
    parts = pattern.split("/")
    expression = []
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        if part == "**":
            # A trailing ** must reach a file below its preceding directory.
            expression.append(r"[^/]+(?:/[^/]+)*" if last else r"(?:[^/]+/)*")
        elif "**" in part:
            raise ScopeConfigurationError(f"** must be a complete path segment: {pattern!r}")
        else:
            expression.append(re.escape(part).replace(r"\*", "[^/]*"))
            if not last:
                expression.append("/")
    return re.compile("".join(expression))


_TIER1_LOCKED_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (pattern, _compile(pattern)) for pattern in TIER1_LOCKED_GLOBS
)
_TIER3_EXECUTABLE_CONFIG_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (pattern, _compile(pattern)) for pattern in TIER3_EXECUTABLE_CONFIG_GLOBS
)


def _is_broad_wildcard(pattern: str) -> bool:
    return all(part in ("*", "**") for part in pattern.split("/"))


def _validate_allow_exec_pattern(
    pattern: str,
    guardrail_patterns: tuple[str, ...] = (),
) -> re.Pattern[str]:
    compiled = _compile(pattern)
    if _is_broad_wildcard(pattern):
        raise ScopeConfigurationError(
            f"Broad wildcard {pattern!r} is forbidden in allow_executable_agent_config"
        )
    if any(compiled.fullmatch(path) is not None for path in _CONCRETE_TIER1_PATHS):
        raise ScopeConfigurationError(
            f"Tier 1 locked rule {pattern!r} cannot be opted in via allow_executable_agent_config"
        )
    for tier1_pattern in TIER1_LOCKED_GLOBS + guardrail_patterns:
        if _patterns_overlap(pattern, tier1_pattern):
            raise ScopeConfigurationError(
                f"Tier 1 / guardrail rule {pattern!r} cannot be opted in via allow_executable_agent_config"
            )
    return compiled


@dataclass(frozen=True)
class ScopeGuard:
    """Validated rules fixed for one attempt; new rules require a new instance.

    Rules are compiled in priority order and do not read filesystem state.
    Configuring an empty Scope emits one combined configuration/view warning.
    Nonempty configurations warn only when preparing an empty view of existing files.
    """

    spec: ScopeSpec
    guardrail_globs: tuple[str, ...] = ()
    _rules: tuple[tuple[RuleMatch, re.Pattern[str]], ...] = field(init=False, repr=False)
    _guardrail_rules: tuple[tuple[str, re.Pattern[str]], ...] = field(init=False, repr=False)
    _allow_exec_rules: tuple[tuple[str, re.Pattern[str]], ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.guardrail_globs, (tuple, list)):
            raise TypeError("guardrail_globs must be a sequence of path rules")
        guardrail_tuple = tuple(self.guardrail_globs)
        object.__setattr__(self, "guardrail_globs", guardrail_tuple)
        guardrail_compiled = tuple((pat, _compile(pat)) for pat in sorted(set(guardrail_tuple)))
        object.__setattr__(self, "_guardrail_rules", guardrail_compiled)

        allow_exec_compiled = tuple(
            (pat, _validate_allow_exec_pattern(pat, guardrail_tuple))
            for pat in sorted(set(self.spec.allow_executable_agent_config))
        )
        object.__setattr__(self, "_allow_exec_rules", allow_exec_compiled)

        rules = []
        for access, patterns in (
            (FileAccess.NO_ACCESS, self.spec.no_access_globs),
            (FileAccess.READONLY, self.spec.readonly_globs),
            (FileAccess.EDITABLE, self.spec.editable_globs),
        ):
            compiled = {}
            for pattern in patterns:
                regex = _compile(pattern)
                compiled[pattern] = regex
            rules.extend((RuleMatch(access, pattern), compiled[pattern]) for pattern in sorted(compiled))
        object.__setattr__(self, "_rules", tuple(rules))
        if not rules:
            warnings.warn(
                "All Scope rules are empty: all paths are invisible and unmodifiable; operator views are empty.",
                ScopeWarning,
                stacklevel=2,
            )

    def _tier1_matches(self, path: str) -> tuple[RuleMatch, ...]:
        matched = [RuleMatch(FileAccess.NO_ACCESS, pat) for pat, regex in _TIER1_LOCKED_RULES if regex.fullmatch(path)]
        matched.extend(
            RuleMatch(FileAccess.NO_ACCESS, pat) for pat, regex in self._guardrail_rules if regex.fullmatch(path)
        )
        return tuple(matched)

    @staticmethod
    def _tier3_matches(path: str) -> tuple[str, ...]:
        return tuple(pat for pat, regex in _TIER3_EXECUTABLE_CONFIG_RULES if regex.fullmatch(path))

    def _is_allow_exec_opted_in(self, path: str) -> bool:
        return any(regex.fullmatch(path) is not None for _, regex in self._allow_exec_rules)

    def tier_of(self, path: str) -> Literal[1, 2, 3]:
        """Classify path into Tier 1 (locked), Tier 3 (executable agent config), or Tier 2 (standard)."""
        validate_relative_path(path)
        if self._tier1_matches(path):
            return 1
        if self._tier3_matches(path):
            return 3
        return 2

    def matching_rules(self, path: str) -> tuple[RuleMatch, ...]:
        validate_relative_path(path)
        user_matches = tuple(rule for rule, regex in self._rules if regex.fullmatch(path) is not None)
        tier1_matches = self._tier1_matches(path)
        if tier1_matches:
            return tier1_matches + user_matches
        tier3_pats = self._tier3_matches(path)
        if tier3_pats and user_matches and user_matches[0].access == FileAccess.EDITABLE:
            if not self._is_allow_exec_opted_in(path):
                tier3_downgrades = tuple(RuleMatch(FileAccess.READONLY, pat) for pat in tier3_pats)
                return tier3_downgrades + user_matches
        return user_matches

    def resolve(self, path: str) -> FileAccess:
        validate_relative_path(path)
        if self._tier1_matches(path):
            return FileAccess.NO_ACCESS
        user_matches = tuple(rule for rule, regex in self._rules if regex.fullmatch(path) is not None)
        access = user_matches[0].access if user_matches else FileAccess.HIDDEN
        if access == FileAccess.EDITABLE and self._tier3_matches(path):
            if not self._is_allow_exec_opted_in(path):
                return FileAccess.READONLY
        return access

    def requires_sandbox_only_execution(self, paths: Iterable[str]) -> bool:
        """Return True if any path resolves to Tier 3 EDITABLE (sandbox-only execution required)."""
        return any(self.tier_of(path) == 3 and self.resolve(path) == FileAccess.EDITABLE for path in paths)

    def visible_paths(self, paths: Iterable[str], *, warn: bool = True) -> tuple[str, ...]:
        paths = tuple(paths)
        visible = tuple(path for path in paths if self.resolve(path) in (FileAccess.EDITABLE, FileAccess.READONLY))
        if not warn or not self._rules:
            return visible
        if paths and not visible:
            warnings.warn(
                "Scope view is empty: none of the existing managed files are visible.",
                ScopeWarning,
                stacklevel=2,
            )
        return visible

    def violations(self, diff: Iterable[FileChange]) -> tuple[ScopeViolationDetail, ...]:
        violations = []
        for change in diff:
            if change.kind not in ("added", "modified", "deleted"):
                raise ValueError(f"Invalid change kind for {change.path}: {change.kind!r}")
            matches = self.matching_rules(change.path)
            access = self.resolve(change.path)
            if access != FileAccess.EDITABLE:
                violations.append(ScopeViolationDetail(change.path, change.kind, access, matches))
        return tuple(violations)


def _pattern_probes(pattern: str) -> tuple[str, str]:
    """Build shallow and deep probe paths matching all wildcard expansions of a valid rule."""
    _compile(pattern)
    parts = pattern.split("/")
    shallow: list[str] = []
    deep: list[str] = []
    for idx, part in enumerate(parts):
        last = idx == len(parts) - 1
        if part == "**":
            if last:
                shallow.append("__probe_leaf__")
                deep.extend(("__probe_dir__", "__probe_leaf__"))
            else:
                deep.extend(("__probe_dir__", "__probe_sub__"))
        else:
            replaced_shallow = part.replace("*", "__probe_tok__")
            replaced_deep = part.replace("*", "__probe_tok_alt__")
            shallow.append(replaced_shallow)
            deep.append(replaced_deep)
    return "/".join(shallow), "/".join(deep)


def _patterns_overlap(left: str, right: str) -> bool:
    left_re = _compile(left)
    right_re = _compile(right)
    for probe in _pattern_probes(left):
        if right_re.fullmatch(probe) is not None:
            return True
    for probe in _pattern_probes(right):
        if left_re.fullmatch(probe) is not None:
            return True
    return False


def _validate_allow_exec_containment(
    stage_allow_exec: Iterable[str],
    root_allow_exec: tuple[str, ...],
    *,
    prefix: str = "",
) -> None:
    root_compiled = tuple(_compile(pat) for pat in root_allow_exec)
    for pattern in stage_allow_exec:
        _validate_allow_exec_pattern(pattern)
        for probe in _pattern_probes(pattern):
            if not any(regex.fullmatch(probe) is not None for regex in root_compiled):
                raise ScopeConfigurationError(
                    f"{prefix}allow_executable_agent_config pattern {pattern!r} exceeds root Tier 3 opt-in"
                )


def validate_subscope_containment(
    stage_scope: dict,
    root_scope: dict,
    *,
    stage_id: str = "",
) -> None:
    """Enforce Invariant I-1: stage editable and Tier 3 opt-in rules must be strictly within root Scope."""
    root_allow_exec = tuple(root_scope.get("allow_executable_agent_config", ()))
    root_spec = ScopeSpec(
        editable_globs=tuple(root_scope.get("editable", ())),
        readonly_globs=tuple(root_scope.get("readonly", ())),
        no_access_globs=tuple(root_scope.get("no_access", ())),
        allow_executable_agent_config=root_allow_exec,
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ScopeWarning)
        root_guard = ScopeGuard(root_spec)

    prefix = f"stage {stage_id!r} " if stage_id else ""
    for pattern in stage_scope.get("editable", ()):
        for probe in _pattern_probes(pattern):
            resolved = root_guard.resolve(probe)
            if resolved != FileAccess.EDITABLE:
                raise ScopeConfigurationError(
                    f"{prefix}editable pattern {pattern!r} exceeds global root editable Scope "
                    f"(resolves to {resolved.value!r} on {probe!r})"
                )
    _validate_allow_exec_containment(
        stage_scope.get("allow_executable_agent_config", ()),
        root_allow_exec,
        prefix=prefix,
    )
    for key in ("readonly", "no_access"):
        for pattern in stage_scope.get(key, ()):
            _compile(pattern)


def narrow_scope_spec(
    root_scope: ScopeSpec,
    stage_scope: dict,
    snapshot_paths: Iterable[str] = (),
) -> ScopeSpec:
    """Project root Scope into a narrower stage ScopeSpec while keeping non-editable root files readable."""
    stage_editable = tuple(sorted(set(stage_scope.get("editable", ()))))
    stage_readonly = set(stage_scope.get("readonly", ()))
    stage_no_access = set(stage_scope.get("no_access", ()))

    if "allow_executable_agent_config" in stage_scope:
        stage_allow_exec = tuple(sorted(set(stage_scope.get("allow_executable_agent_config") or ())))
        _validate_allow_exec_containment(stage_allow_exec, root_scope.allow_executable_agent_config)
        merged_allow_exec = stage_allow_exec
    else:
        merged_allow_exec = tuple(
            sorted(
                pat
                for pat in root_scope.allow_executable_agent_config
                if any(_patterns_overlap(pat, child_pat) for child_pat in stage_editable)
            )
        )

    merged_no_access = tuple(sorted(set(root_scope.no_access_globs) | stage_no_access))
    merged_readonly = set(root_scope.readonly_globs) | stage_readonly

    # Root editable patterns disjoint from stage_editable downgrade cleanly to readonly globs.
    for root_pat in root_scope.editable_globs:
        if not any(_patterns_overlap(root_pat, child_pat) for child_pat in stage_editable):
            merged_readonly.add(root_pat)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ScopeWarning)
        root_guard = ScopeGuard(root_scope)
        stage_edit_guard = ScopeGuard(
            ScopeSpec(
                editable_globs=stage_editable,
                no_access_globs=merged_no_access,
                allow_executable_agent_config=merged_allow_exec,
            )
        )

    # For overlapping wildcards (e.g. root 'prompts/**' narrowed to 'prompts/system.md'),
    # keep sibling existing files (e.g. 'prompts/extract.md') visible as readonly.
    for path in snapshot_paths:
        if root_guard.resolve(path) == FileAccess.EDITABLE and stage_edit_guard.resolve(path) != FileAccess.EDITABLE:
            merged_readonly.add(path)

    # Never place an explicitly editable stage rule into readonly_globs.
    merged_readonly -= set(stage_editable)

    return ScopeSpec(
        editable_globs=stage_editable,
        readonly_globs=tuple(sorted(merged_readonly)),
        no_access_globs=merged_no_access,
        allow_executable_agent_config=merged_allow_exec,
    )
