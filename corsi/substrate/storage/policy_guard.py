# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Policy enforcement, command unwrapping, anti-degradation checks, and env sanitization."""

from __future__ import annotations

import fnmatch
import posixpath
import re
import shlex
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

from corsi.contracts.models import FileAccess
from corsi.substrate.sandbox.backends.protocol import ISOLATION_RANK, IsolationLevel, cpu_quota_env
from corsi.substrate.storage.scope_guard import ScopeGuard, _compile, _pattern_probes, validate_relative_path

_SHELL_WRAPPERS: frozenset[str] = frozenset({"sh", "bash", "zsh", "dash", "ash"})
_COMPOUND_SEPARATORS: frozenset[str] = frozenset({";", "&&", "||", "|", "&", "\n"})
_REDIRECTION_OPS: frozenset[str] = frozenset({">", ">>", ">|"})

_READ_ONLY_TOOLS: frozenset[str] = frozenset({
    "read", "read_file", "view", "view_file", "cat", "head", "tail",
    "grep", "glob", "find", "ls", "list_dir", "search",
})

_ENV_ALLOWLIST: frozenset[str] = frozenset({"PATH", "LANG", "LC_ALL", "TERM", "HOME", "TMPDIR", "USER", "LOGNAME"})

_SECRET_GLOBS: tuple[str, ...] = (
    "*_KEY", "*_TOKEN", "*_SECRET", "*_PASSWORD", "*_CREDENTIAL*",
    "AWS_*", "OPENAI_*", "ANTHROPIC_*", "AZURE_*", "GCP_*", "GITHUB_*", "GITCODE_*", "HF_*", "CORSI_*_SECRET*",
)

_INJECTION_ENV_VARS: frozenset[str] = frozenset(
    {"LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH", "BASH_ENV", "ENV", "ZDOTDIR",
     "PYTHONSTARTUP"}
)

_LOCAL_HOOK_SUPPRESSION_ENV: dict[str, str] = {
    "CORSI_DISABLE_LOCAL_HOOKS": "1",
}


def enforce_host_harness_trust(
    *,
    external_host_auth: bool,
    isolation_level: IsolationLevel,
    trust_host_harness: bool = False,
    is_research_benchmark: bool = False,
    has_source_build: bool = False,
    has_high_risk_editable: bool = False,
) -> dict[str, str | bool | None]:
    """Enforce D3 trust tiers for locally authenticated external black-box Harnesses."""
    if not external_host_auth:
        return {"allowed": True, "auth_trust_tag": None}
    if isolation_level not in ISOLATION_RANK:
        raise PolicyDegradationError(
            f"Unknown isolation_level {isolation_level!r} for external host-authenticated Harness"
        )
    if ISOLATION_RANK[isolation_level] < ISOLATION_RANK["runc"]:
        if is_research_benchmark or has_source_build or has_high_risk_editable:
            raise PolicyDegradationError(
                "External host-authenticated Harnesses require container isolation (runc/runsc/microvm) "
                "for research benchmarks, source builds, or high-risk editable paths"
            )
        if not trust_host_harness:
            raise PolicyDegradationError(
                "External host-authenticated Harness execution on host requires explicit trust confirmation "
                "(--trust-host-harness)"
            )
        return {"allowed": True, "auth_trust_tag": "unverified-host-auth"}
    return {"allowed": True, "auth_trust_tag": None}

_WRAPPER_SPECS: dict[str, tuple[frozenset[str], frozenset[str], int]] = {
    "sudo": (frozenset({"-u", "-g", "-C", "-D", "-R", "-T", "-h", "-p", "-r", "-t"}), frozenset(), 1),
    "xargs": (frozenset({"-I", "-J", "-L", "-n", "-P", "-s", "-d", "-E", "-a", "-R"}), frozenset(), 1),
    "timeout": (frozenset({"-k", "-s"}), frozenset({"--kill-after", "--signal"}), 2),
    "nohup": (frozenset(), frozenset(), 1),
    "command": (frozenset(), frozenset(), 1),
    "exec": (frozenset({"-a"}), frozenset(), 1),
}

_LEAF_GROUPS: tuple[tuple[tuple[str, ...], frozenset[str], frozenset[str], str], ...] = (
    (("tee",), frozenset(), frozenset({"--output-error"}), "pos"),
    (("rm", "rmdir", "unlink"), frozenset(), frozenset(), "pos"),
    (("shred",), frozenset({"-n", "-s"}), frozenset({"--iterations", "--size"}), "pos"),
    (("truncate",), frozenset({"-r", "-s"}), frozenset({"--reference", "--size"}), "pos"),
    (("touch", "mkdir", "mkfifo"), frozenset({"-m", "-t", "-d", "-r"}), frozenset(), "pos"),
    (("cp", "install", "ln"), frozenset({"-t", "-S", "-m", "-o", "-g"}),
     frozenset({"--target-directory"}), "last_or_tdir"),
    (("mv",), frozenset({"-t", "-S"}), frozenset({"--target-directory"}), "all_and_tdir"),
    (("chmod", "chown", "chgrp"), frozenset(), frozenset({"--reference"}), "pos_tail"),
    (("curl", "wget"), frozenset({"-o", "-O"}), frozenset({"--output", "--output-document"}), "output_flags"),
)
_LEAF_POS_SPECS: dict[str, tuple[frozenset[str], frozenset[str], str]] = {
    name: (short_f, long_f, mode) for names, short_f, long_f, mode in _LEAF_GROUPS for name in names
}


class PolicyDecision(StrEnum):
    """Fixed policy evaluation outcome."""

    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class PolicyDegradationError(ValueError):
    """Raised when a child PolicySpec weakens a managed parent PolicySpec."""


@dataclass(frozen=True)
class HookResult:
    """Result returned by a PreToolUse hook."""

    decision: PolicyDecision | None = None
    exit_code: int = 0
    reason: str = ""
    hook_name: str = ""

    def __post_init__(self) -> None:
        if self.decision is not None and not isinstance(self.decision, PolicyDecision):
            object.__setattr__(self, "decision", PolicyDecision(self.decision))

    @property
    def is_hard_deny(self) -> bool:
        return self.decision == PolicyDecision.DENY or self.exit_code == 2


@dataclass(frozen=True)
class ToolInvocation:
    """Normalized tool call submitted to PolicyGuard.

    ``security_risk`` is accepted for caller compatibility and is strictly ignored
    during policy evaluation (anti-OpenHands #4157).
    """

    tool_name: str
    command: str | Sequence[str] | None = None
    target_paths: tuple[str, ...] = ()
    security_risk: str | None = None
    mode: Literal["read", "write", "exec"] | None = None
    domains: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for attr in ("target_paths", "domains"):
            value = getattr(self, attr)
            if not isinstance(value, (tuple, list)):
                raise TypeError(f"{attr} must be a tuple or list of strings")
            object.__setattr__(self, attr, tuple(value))


def _compile_policy_glob(pattern: str) -> re.Pattern[str]:
    if not isinstance(pattern, str) or not pattern:
        raise ValueError(f"Invalid policy glob pattern: {pattern!r}")
    if pattern == "/":
        return re.compile(r"/")
    if pattern.startswith("/"):
        return re.compile(r"/" + _compile(pattern.lstrip("/")).pattern)
    return _compile(pattern)


@dataclass(frozen=True)
class PolicySpec:
    """Declarative workspace and runtime permission policy."""

    writable_globs: tuple[str, ...] = ()
    denied_globs: tuple[str, ...] = ()
    isolation_level: IsolationLevel = "runc"
    allow_executable_agent_config: tuple[str, ...] = ()
    allowed_domains: tuple[str, ...] = ()
    ask_tools: tuple[str, ...] = ()
    deny_tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "writable_globs", "denied_globs", "allow_executable_agent_config",
            "allowed_domains", "ask_tools", "deny_tools",
        ):
            value = getattr(self, name)
            if not isinstance(value, (tuple, list)):
                raise TypeError(f"{name} must be a sequence of strings")
            object.__setattr__(self, name, tuple(value))
        if self.isolation_level not in ISOLATION_RANK:
            raise ValueError(f"Unknown isolation_level: {self.isolation_level!r}")
        for pattern in self.writable_globs + self.denied_globs:
            _compile_policy_glob(pattern)
        for pattern in self.allow_executable_agent_config:
            _compile(pattern)


@dataclass(frozen=True)
class CommandInspection:
    """Result of recursively unwrapping and inspecting a shell/exec command."""

    allowed: bool
    reason: str
    depth: int
    high_risk: bool
    detected_paths: tuple[str, ...]
    unwrapped_commands: tuple[str, ...]


def _has_dynamic_substitution(script: str) -> bool:
    """Detect unquoted `$(...)` or backtick command substitution."""
    in_single = False
    escaped = False
    for idx, ch in enumerate(script):
        if escaped:
            escaped = False
        elif in_single:
            in_single = ch != "'"
        elif ch == "\\":
            escaped = True
        elif ch == "'":
            in_single = True
        elif ch == "`":
            return True
        elif ch == "$" and idx + 1 < len(script) and script[idx + 1] == "(":
            return True
    return False


def _tokenize_shell(script: str) -> list[str]:
    lexer = shlex.shlex(script, posix=True, punctuation_chars=";|&<>\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    return list(lexer)


def _split_compound_segments(tokens: Sequence[str]) -> list[list[str]]:
    segments: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if tok in _COMPOUND_SEPARATORS:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)
    return segments


def _extract_redirections(tokens: list[str]) -> tuple[list[str], list[str]]:
    cleaned: list[str] = []
    targets: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in _REDIRECTION_OPS:
            if cleaned and cleaned[-1].isdigit():
                cleaned.pop()
            if idx + 1 < len(tokens):
                targets.append(tokens[idx + 1])
                idx += 2
                continue
        else:
            cleaned.append(tok)
        idx += 1
    return cleaned, targets


def _is_env_assignment(token: str) -> bool:
    return "=" in token and token.split("=", 1)[0].isidentifier()


def _find_shell_c_script(args: Sequence[str]) -> str | None:
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--" or not tok.startswith("-"):
            return None
        if tok == "-o" and idx + 1 < len(args):
            idx += 2
            continue
        is_combined_c = not tok.startswith("--") and "c" in tok[1:]
        if tok == "-c" or is_combined_c:
            return args[idx + 1] if idx + 1 < len(args) else None
        idx += 1
    return None


def _skip_flags_with_valued(
    args: Sequence[str],
    valued_short: frozenset[str],
    valued_long: frozenset[str] = frozenset(),
    *,
    skip_env_assign: bool = False,
    stop_after_positionals: int | None = None,
) -> tuple[list[str], dict[str, list[str]]]:
    """Strip flags before positional args and collect valued flag arguments."""
    idx, captured, positional, end_of_flags = 0, {}, [], False
    while idx < len(args):
        tok = args[idx]
        if end_of_flags:
            positional.append(tok)
        elif tok == "--":
            end_of_flags = True
            if stop_after_positionals is not None:
                next_idx = idx + 1
                positional.extend(args[next_idx:])
                break
        elif skip_env_assign and not positional and _is_env_assignment(tok):
            pass
        elif tok.startswith("--") and "=" in tok:
            flag, val = tok.split("=", 1)
            if flag in valued_long:
                captured.setdefault(flag, []).append(val)
        elif tok in valued_short or tok in valued_long:
            if idx + 1 < len(args):
                captured.setdefault(tok, []).append(args[idx + 1])
                idx += 1
        elif tok.startswith("-") and len(tok) > 1:
            if not tok.startswith("--") and tok[:2] in valued_short and len(tok) > 2:
                captured.setdefault(tok[:2], []).append(tok[2:])
            captured.setdefault("_flags", []).append(tok)
        else:
            positional.append(tok)
            if stop_after_positionals is not None and len(positional) >= stop_after_positionals:
                next_idx = idx + 1
                positional.extend(args[next_idx:])
                break
        idx += 1
    return positional, captured


def _extract_git_targets(args: Sequence[str]) -> list[str]:
    pos, _ = _skip_flags_with_valued(
        args,
        frozenset({"-C", "-c"}),
        frozenset({"--git-dir", "--work-tree", "--namespace"}),
        stop_after_positionals=1,
    )
    if not pos:
        return []
    subcommand, rest = pos[0], pos[1:]
    if subcommand == "config":
        read_flags = {"--get", "--get-all", "--get-regexp", "--list", "-l", "--show-origin", "--show-scope"}
        if any(tok in read_flags for tok in rest):
            return []
        _, cap = _skip_flags_with_valued(rest, frozenset({"-f"}), frozenset({"--file"}))
        return cap.get("-f", []) + cap.get("--file", []) or [".git/config"]
    if subcommand == "submodule":
        return [".gitmodules"]
    return [".git/config"] if subcommand == "init" else []


def _is_sed_in_place(tok: str) -> bool:
    return tok == "--in-place" or tok.startswith("--in-place=") or (tok.startswith("-i") and not tok.startswith("--"))


def _extract_leaf_targets(cmd_name: str, args: Sequence[str]) -> list[str]:
    if cmd_name in _LEAF_POS_SPECS:
        short_flags, long_flags, mode = _LEAF_POS_SPECS[cmd_name]
        pos, cap = _skip_flags_with_valued(args, short_flags, long_flags)
        t_dirs = cap.get("-t", []) + cap.get("--target-directory", [])
        if mode == "pos":
            return pos
        if mode == "pos_tail":
            return pos[1:]
        if mode == "last_or_tdir":
            return t_dirs or ([pos[-1]] if pos else [])
        if mode == "all_and_tdir":
            return pos + t_dirs
        return cap.get("-o", []) + cap.get("-O", []) + cap.get("--output", []) + cap.get("--output-document", [])
    if cmd_name == "dd":
        return [tok[3:] for tok in args if tok.startswith("of=") and len(tok) > 3]
    if cmd_name == "sed":
        if not any(_is_sed_in_place(tok) for tok in args):
            return []
        pos, cap = _skip_flags_with_valued(args, frozenset({"-e", "-f"}), frozenset({"--expression", "--file"}))
        has_expr = bool(cap.get("-e") or cap.get("--expression") or cap.get("-f") or cap.get("--file"))
        return pos if has_expr else pos[1:]
    return _extract_git_targets(args) if cmd_name == "git" else []


@dataclass
class _InspectionState:
    max_depth: int
    depth_seen: int = 0
    allowed: bool = True
    high_risk: bool = False
    reason: str = "ok"
    detected_paths: list[str] = field(default_factory=list)
    unwrapped_commands: list[str] = field(default_factory=list)

    def fail(self, reason: str, *, high_risk: bool = False) -> None:
        if self.allowed:
            self.reason = reason
        self.allowed = False
        if high_risk:
            self.high_risk = True


def _check_depth(depth: int, state: _InspectionState) -> bool:
    state.depth_seen = max(state.depth_seen, depth)
    if depth > state.max_depth:
        state.fail(f"wrapper nesting depth {depth} exceeds max_depth={state.max_depth}", high_risk=True)
        return False
    return True


def _inspect_script(script: str, depth: int, state: _InspectionState) -> None:
    if not _check_depth(depth, state):
        return
    if _has_dynamic_substitution(script):
        state.fail("dynamic command substitution ($() or backticks) is forbidden", high_risk=True)
        return
    try:
        tokens = _tokenize_shell(script)
    except ValueError as exc:
        state.fail(f"unparseable command syntax: {exc}", high_risk=True)
        return
    for segment in _split_compound_segments(tokens):
        _inspect_segment(segment, depth, state)


def _inspect_segment(tokens: list[str], depth: int, state: _InspectionState) -> None:
    if not _check_depth(depth, state):
        return
    cleaned, redir_targets = _extract_redirections(tokens)
    state.detected_paths.extend(redir_targets)
    while cleaned and _is_env_assignment(cleaned[0]):
        cleaned.pop(0)
    if not cleaned:
        return

    cmd_name, args = posixpath.basename(cleaned[0]), cleaned[1:]
    state.unwrapped_commands.append(cmd_name)

    if cmd_name == "eval":
        state.fail("eval command is forbidden (high risk)", high_risk=True)
        return
    if cmd_name in _SHELL_WRAPPERS:
        script = _find_shell_c_script(args)
        if script is not None:
            _inspect_script(script, depth + 1, state)
        return
    if cmd_name == "env":
        pos, cap = _skip_flags_with_valued(
            args, frozenset({"-u", "-C", "-S"}), frozenset({"--unset", "--chdir", "--split-string"}),
            skip_env_assign=True, stop_after_positionals=1,
        )
        for script in cap.get("-S", []) + cap.get("--split-string", []):
            _inspect_script(script, depth + 1, state)
        if pos:
            _inspect_segment(pos, depth + 1, state)
        return
    if cmd_name in _WRAPPER_SPECS:
        short_f, long_f, stop_n = _WRAPPER_SPECS[cmd_name]
        pos, cap = _skip_flags_with_valued(args, short_f, long_f, stop_after_positionals=stop_n)
        if cmd_name == "command" and any(flag in ("-v", "-V") for flag in cap.get("_flags", ())):
            return
        inner = pos[1:] if cmd_name == "timeout" else pos
        if inner:
            _inspect_segment(inner, depth + 1, state)
        return
    if cmd_name == "trap":
        pos, _ = _skip_flags_with_valued(args, frozenset(), stop_after_positionals=1)
        if pos and pos[0] not in ("-", ""):
            _inspect_script(pos[0], depth + 1, state)
        return

    state.detected_paths.extend(_extract_leaf_targets(cmd_name, args))


def _normalize_workspace_path(raw_path: str) -> str | None:
    if raw_path == "/dev/null":
        return "/dev/null"
    if raw_path.startswith(("/", "~")):
        return None
    norm = posixpath.normpath(raw_path)
    if norm in ("", ".") or norm.startswith(".."):
        return None
    try:
        validate_relative_path(norm)
    except ValueError:
        return None
    return norm


def inspect_command(
    command: str | Sequence[str],
    *,
    max_depth: int = 5,
    scope_guard: ScopeGuard | None = None,
) -> CommandInspection:
    """Recursively unwrap wrapper shells/commands and validate candidate write paths."""
    state = _InspectionState(max_depth=max_depth)
    if isinstance(command, str):
        if not command.strip():
            return CommandInspection(True, "empty command", 0, False, (), ())
        _inspect_script(command, 0, state)
    else:
        tokens = list(command)
        if not tokens:
            return CommandInspection(True, "empty command", 0, False, (), ())
        _inspect_segment(tokens, 0, state)

    if scope_guard is not None and state.detected_paths:
        for raw_path in state.detected_paths:
            norm = _normalize_workspace_path(raw_path)
            if norm == "/dev/null":
                continue
            if norm is None:
                state.fail(f"target path outside workspace: {raw_path!r}", high_risk=True)
                continue
            access = scope_guard.resolve(norm)
            if access != FileAccess.EDITABLE:
                state.fail(
                    f"target path {norm!r} resolves to {access.value!r}, not editable",
                    high_risk=scope_guard.tier_of(norm) == 1,
                )

    return CommandInspection(
        allowed=state.allowed,
        reason=state.reason,
        depth=state.depth_seen,
        high_risk=state.high_risk,
        detected_paths=tuple(state.detected_paths),
        unwrapped_commands=tuple(state.unwrapped_commands),
    )


def _domain_covered(domain: str, allowed_patterns: tuple[str, ...]) -> bool:
    dom = domain.lower().strip()
    for pat in allowed_patterns:
        allowed = pat.lower().strip()
        if dom == allowed:
            return True
        if allowed.startswith("*.") and dom.endswith(allowed[1:]) and len(dom) > len(allowed) - 1:
            return True
    return False


class PolicyGuard:
    """Deterministic tool-call evaluator executing PreToolUse -> Deny -> Ask -> Allow."""

    def __init__(self, policy: PolicySpec, scope_guard: ScopeGuard | None = None) -> None:
        self.policy = policy
        self.scope_guard = scope_guard
        self._denied_res = tuple(_compile_policy_glob(pat) for pat in policy.denied_globs)
        self._writable_res = tuple(_compile_policy_glob(pat) for pat in policy.writable_globs)

    def _path_denied_by_policy(self, raw_path: str, *, require_write: bool) -> bool:
        norm = _normalize_workspace_path(raw_path)
        if norm == "/dev/null":
            return False
        candidate = norm if norm is not None else posixpath.normpath(raw_path)
        if any(regex.fullmatch(candidate) is not None for regex in self._denied_res):
            return True
        if self.scope_guard is not None:
            if norm is None:
                return True
            access = self.scope_guard.resolve(norm)
            if access in (FileAccess.NO_ACCESS, FileAccess.HIDDEN):
                return True
            if require_write and access != FileAccess.EDITABLE:
                return True
        if require_write and self._writable_res:
            return not any(regex.fullmatch(candidate) is not None for regex in self._writable_res)
        return False

    def evaluate(
        self,
        invocation: ToolInvocation,
        *,
        hooks: Iterable[HookResult | Callable[[ToolInvocation], HookResult]] = (),
        auto_approve: bool = False,
    ) -> PolicyDecision:
        """Evaluate invocation along fixed chain: PreToolUse hard hooks -> Deny -> Ask -> Allow."""
        hook_ask = False
        for hook in hooks:
            result = hook(invocation) if callable(hook) else hook
            if result.is_hard_deny:
                return PolicyDecision.DENY
            if result.decision == PolicyDecision.ASK:
                hook_ask = True

        if invocation.tool_name in self.policy.deny_tools:
            return PolicyDecision.DENY
        if any(not _domain_covered(domain, self.policy.allowed_domains) for domain in invocation.domains):
            return PolicyDecision.DENY

        if invocation.command is not None:
            inspection = inspect_command(invocation.command, scope_guard=self.scope_guard)
            if not inspection.allowed:
                return PolicyDecision.DENY
            if any(self._path_denied_by_policy(p, require_write=True) for p in inspection.detected_paths):
                return PolicyDecision.DENY

        is_read_only = invocation.mode == "read" or (
            invocation.mode is None and invocation.tool_name.lower() in _READ_ONLY_TOOLS
        )
        if any(self._path_denied_by_policy(p, require_write=not is_read_only) for p in invocation.target_paths):
            return PolicyDecision.DENY

        if invocation.tool_name in self.policy.ask_tools or hook_ask:
            return PolicyDecision.ALLOW if auto_approve else PolicyDecision.ASK
        return PolicyDecision.ALLOW


def _pattern_covered_by_set(pattern: str, parent_patterns: tuple[str, ...]) -> bool:
    if not parent_patterns:
        return False
    compiled_parent = tuple(_compile_policy_glob(pat) for pat in parent_patterns)
    if pattern == "/":
        return any(regex.fullmatch("/") is not None for regex in compiled_parent)
    for probe in _pattern_probes(pattern.lstrip("/") if pattern.startswith("/") else pattern):
        probe_target = "/" + probe if pattern.startswith("/") else probe
        if not any(regex.fullmatch(probe_target) is not None for regex in compiled_parent):
            return False
    return True


def preserves_managed_requirements(parent: PolicySpec, child: PolicySpec) -> None:
    """Verify child PolicySpec does not weaken any restriction in parent PolicySpec."""
    if ISOLATION_RANK[child.isolation_level] < ISOLATION_RANK[parent.isolation_level]:
        raise PolicyDegradationError(
            f"Child isolation_level {child.isolation_level!r} weakens parent {parent.isolation_level!r}"
        )
    checks = (
        (child.writable_globs, parent.writable_globs, "writable glob", f"widens beyond {parent.writable_globs!r}"),
        (parent.denied_globs, child.denied_globs, "denied glob", "dropped or weakened"),
        (child.allow_executable_agent_config, parent.allow_executable_agent_config,
         "allow_executable_agent_config", "exceeds parent opt-ins"),
    )
    for items, superset, kind, detail in checks:
        for pattern in items:
            if not _pattern_covered_by_set(pattern, superset):
                raise PolicyDegradationError(f"Policy {kind} {pattern!r} {detail}")
    for domain in child.allowed_domains:
        if not _domain_covered(domain, parent.allowed_domains):
            raise PolicyDegradationError(
                f"Child allowed_domain {domain!r} exceeds parent allowed_domains {parent.allowed_domains!r}"
            )


class ExecEnvPolicy:
    """Sanitize subprocess environments to strip host secrets and linker/shell injection."""

    @staticmethod
    def sanitize_env(
        source_env: Mapping[str, str],
        *,
        extra_allowlist: Iterable[str] = (),
        cpu_quota_cores: int | None = None,
        disable_local_hooks: bool = False,
    ) -> dict[str, str]:
        allowlist = _ENV_ALLOWLIST | frozenset(extra_allowlist)
        sanitized: dict[str, str] = {}
        for key, value in source_env.items():
            if key not in allowlist:
                continue
            upper_key = key.upper()
            if upper_key in _INJECTION_ENV_VARS:
                continue
            if any(fnmatch.fnmatchcase(upper_key, pat) for pat in _SECRET_GLOBS):
                continue
            sanitized[key] = value
        if cpu_quota_cores is not None:
            sanitized.update(cpu_quota_env(cpu_quota_cores))
        if disable_local_hooks:
            sanitized.update(_LOCAL_HOOK_SUPPRESSION_ENV)
        return sanitized
