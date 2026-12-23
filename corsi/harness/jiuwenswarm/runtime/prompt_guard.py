# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted final-input guard and privacy-preserving prompt summaries.

This module stays stdlib-only until ``install_guard`` is called in the pinned
native interpreter. The standalone Gateway mirrors its pure summary contract.
"""

import hashlib
import json
from pathlib import Path

from .profile import PROFILE, PROFILE_VERSION, SKILL_PROFILE, profile_file_names

SECTIONS = frozenset(("identity", "safety", "output", "memory_forbidden"))
_STATE = None


def canonical_sha256(value):
    """Hash role/content JSON without logging its contents or depending on layout."""
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def text_sha256(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalized_messages(messages):
    """Use the same role/content representation for native SDK and HTTP input."""
    result = []
    for message in messages:
        if isinstance(message, dict):
            result.append(dict(role=message.get("role"), content=message.get("content")))
        else:
            result.append(dict(role=getattr(message, "role", None), content=getattr(message, "content", None)))
    return result


def message_audit(messages, tools=None):
    """Summarize actual model inputs; never include text, credentials or URLs."""
    normalized = normalized_messages(messages)
    systems = [row["content"] for row in normalized if row["role"] == "system"]
    single_text_system = len(systems) == 1 and isinstance(systems[0], str)
    return dict(
        schema_version=1,
        canonicalization="role-content-json-ascii-v1",
        messages_sha256=canonical_sha256(normalized),
        system_sha256=text_sha256(systems[0]) if single_text_system else canonical_sha256(systems),
        system_digest_kind="single-system-text-utf8-v1" if single_text_system else "system-list-json-ascii-v1",
        system_characters=sum(len(value) for value in systems if isinstance(value, str)),
        system_count=len(systems),
        message_count=len(normalized),
        message_roles=[
            row["role"]
            if row["role"] in ("system", "user", "assistant", "tool", "developer", "function")
            else "invalid"
            for row in normalized
        ],
        message_characters=[len(row["content"]) if isinstance(row["content"], str) else None for row in normalized],
        tool_count=len(tools) if isinstance(tools, list) else 0,
    )


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _require(value, reason):
    if not value:
        raise RuntimeError("Required Jiuwen prompt profile: " + reason)


class PromptGuard:
    """Task-local attestation state; candidate text cannot create this evidence."""

    def __init__(self, manifest_path, audit_path, *, expected_safety):
        self.manifest_path = Path(manifest_path).resolve(strict=True)
        self.manifest = _load(self.manifest_path)
        self.manifest_sha256 = _file_hash(self.manifest_path)
        manifest = self.manifest
        _require(isinstance(manifest, dict) and manifest.get("schema_version") == 1, "invalid manifest schema")
        _require(
            manifest.get("profile") in (PROFILE, SKILL_PROFILE)
            and manifest.get("profile_version") == PROFILE_VERSION
            and manifest.get("enabled") is True,
            "profile disabled or version mismatch",
        )
        _require(isinstance(manifest.get("agent_id"), str) and manifest["agent_id"].strip(), "invalid agent identity")
        _require(
            type(manifest.get("input_characters")) is int and manifest["input_characters"] > 0,
            "invalid public input length",
        )
        _require(
            isinstance(manifest.get("input_sha256"), str) and len(manifest["input_sha256"]) == 64,
            "invalid public input digest",
        )
        self.profile = manifest["profile"]
        self.sections = SECTIONS | {"skills"} if manifest.get("skill_files") else SECTIONS
        _require(
            set(manifest.get("allowed_sections", ())) == self.sections
            and set(manifest.get("required_sections", ())) == self.sections,
            "invalid section policy",
        )
        _require(isinstance(expected_safety, str) and expected_safety.strip(), "native Safety is unavailable")
        self.expected_safety_sha256 = text_sha256(expected_safety)
        self.data_dir = Path(manifest["data_dir"]).resolve(strict=True)
        _require(
            self.manifest_path == self.data_dir / "config/corsi_prompt_profile.json",
            "unexpected manifest location",
        )
        self.audit_path = Path(audit_path).resolve()
        _require(
            self.audit_path == self.data_dir / "config/corsi_effective_prompt_audit.json",
            "unexpected audit location",
        )
        self.pending = None
        self.sequence = 0
        self.failed = False
        self.audit = dict(
            schema_version=1,
            profile=self.profile,
            profile_version=PROFILE_VERSION,
            manifest_sha256=self.manifest_sha256,
            origin="corsi",
            records=[],
            failures=[],
        )
        self.validate_files()
        self.save_audit()

    def validate_files(self):
        manifest = self.manifest
        if self.profile == SKILL_PROFILE:
            from .skill_tools import checked_skill

            checked_skill(manifest)
        _require(
            not self.manifest_path.is_symlink() and _file_hash(self.manifest_path) == self.manifest_sha256,
            "manifest changed after installation",
        )
        files = manifest.get("runtime_files")
        _require(
            isinstance(files, dict) and set(files) == set(profile_file_names(self.profile)),
            "missing trusted runtime files",
        )
        module_dir = Path(__file__).resolve().parent
        for name, row in files.items():
            _require(
                isinstance(name, str) and Path(name).name == name and isinstance(row, dict),
                "invalid runtime file declaration",
            )
            path = Path(row["path"])
            _require(
                not path.is_symlink()
                and path.resolve(strict=True) == module_dir / name
                and _file_hash(path) == row["sha256"],
                "trusted runtime file mismatch",
            )
        extensions = self.data_dir / "agent/workspace/extensions"
        extension = manifest["extension"]
        rail_path = Path(extension["path"])
        _require(
            not rail_path.is_symlink()
            and rail_path.resolve(strict=True).parent.parent == extensions
            and rail_path.name == "rail.py"
            and _file_hash(rail_path) == extension["sha256"],
            "trusted extension file mismatch",
        )
        config = manifest["extension_config"]
        config_path = Path(config["path"])
        _require(
            not config_path.is_symlink()
            and config_path.resolve(strict=True) == extensions / "extensions_config.json"
            and _file_hash(config_path) == config["sha256"],
            "extension configuration mismatch",
        )
        configured = _load(config_path)
        name = rail_path.parent.name
        _require(
            isinstance(configured, dict)
            and set(configured) == {name}
            and isinstance(configured[name], dict)
            and configured[name].get("enabled") is True,
            "required extension is not enabled",
        )

    def save_audit(self):
        _require(not self.audit_path.is_symlink(), "audit file is a symlink")
        temporary = self.audit_path.with_suffix(".tmp")
        _require(not temporary.is_symlink(), "temporary audit file is a symlink")
        temporary.write_text(json.dumps(self.audit, sort_keys=True, indent=2), encoding="utf-8")
        temporary.replace(self.audit_path)

    def attest(self, system_text, *, sections, agent_id, profile_version):
        _require(not self.failed, "task profile was already rejected")
        self.validate_files()
        _require(self.pending is None, "duplicate unconsumed profile attestation")
        _require(
            agent_id == self.manifest["agent_id"] and profile_version == PROFILE_VERSION,
            "attestation identity mismatch",
        )
        _require(
            isinstance(system_text, str)
            and system_text.strip()
            and isinstance(sections, dict)
            and set(sections) == self.sections
            and all(isinstance(text, str) and text.strip() for text in sections.values()),
            "missing or unexpected profile sections",
        )
        _require(text_sha256(sections["safety"]) == self.expected_safety_sha256, "native Safety was changed")
        self.sequence += 1
        self.pending = dict(
            call_index=self.sequence,
            agent_id_sha256=text_sha256(agent_id),
            system_sha256=text_sha256(system_text),
            sections={
                name: dict(sha256=text_sha256(text), characters=len(text)) for name, text in sorted(sections.items())
            },
        )

    def check(self, messages, tools=None):
        """Observe final SDK inputs and reject before any network dispatch."""
        try:
            _require(not self.failed, "task profile was already rejected")
            self.validate_files()
            proof, self.pending = self.pending, None
            _require(proof is not None, "required profile was not applied before model call")
            _require(isinstance(messages, list) and messages, "final messages are missing")
            normalized = normalized_messages(messages)
            if self.profile == SKILL_PROFILE:
                from .skill_tools import tool_names

                _require(
                    tool_names(tools) == self.manifest["tools"],
                    "Native tools differ from frozen resource selection",
                )
                _require(
                    all(
                        row["role"] in {"system", "user", "assistant", "tool"}
                        and (isinstance(row["content"], str) or row["role"] == "assistant" and row["content"] is None)
                        for row in normalized
                    ),
                    "unsupported Skill message shape",
                )
            else:
                _require(tools is None or tools == [], "tools must remain disabled")
                _require(
                    all(
                        row["role"] in {"system", "user", "assistant"} and isinstance(row["content"], str)
                        for row in normalized
                    ),
                    "unsupported final message shape",
                )
                for original in messages:
                    tool_calls = (
                        original.get("tool_calls")
                        if isinstance(original, dict)
                        else getattr(original, "tool_calls", None)
                    )
                    _require(not tool_calls, "tool call context must remain disabled")
            actual = message_audit(messages, tools)
            _require(
                actual["system_count"] == 1
                and normalized[0]["role"] == "system"
                and actual["system_sha256"] == proof["system_sha256"],
                "final system differs from trusted attestation",
            )
            envelopes = []
            for row in normalized:
                if row["role"] != "user" or not row["content"].startswith("You receive a new message:\n"):
                    continue
                value = json.loads(row["content"].split("\n", 1)[1])
                _require(
                    isinstance(value, dict)
                    and value.get("source") == "process_cli"
                    and value.get("type") == "user input"
                    and isinstance(value.get("content"), str),
                    "invalid public input envelope",
                )
                envelopes.append(value["content"])
            _require(
                len(envelopes) == 1
                and len(envelopes[0]) == self.manifest["input_characters"]
                and text_sha256(envelopes[0]) == self.manifest["input_sha256"],
                "public input was omitted, duplicated or changed",
            )
            record = dict(
                actual,
                **proof,
                validated=True,
                profile=self.profile,
                profile_version=PROFILE_VERSION,
                public_input_sha256=self.manifest["input_sha256"],
            )
            self.audit["records"].append(record)
            self.save_audit()
            return record
        except Exception:
            self.failed = True
            self.pending = None
            self.audit["failures"].append(dict(kind="required_profile_validation_failed", call_index=self.sequence))
            try:
                self.save_audit()
            except OSError:
                pass
            raise


def attest(system_text, *, sections, agent_id, profile_version):
    _require(_STATE is not None, "guard is not installed")
    try:
        _STATE.attest(system_text, sections=sections, agent_id=agent_id, profile_version=profile_version)
    except Exception:
        _STATE.failed = True
        raise


def before_skill_tool(ctx):
    """Use the native per-call skip/force-finish contract before permissions."""
    _require(_STATE is not None, "guard is not installed")
    if _STATE.profile != SKILL_PROFILE:
        return
    inputs = ctx.inputs
    get = inputs.get if isinstance(inputs, dict) else lambda key, default=None: getattr(inputs, key, default)
    try:
        _require(not _STATE.failed, "task profile was already rejected")
        _STATE.validate_files()
        _require(get("tool_name") == "read_file", "only native read_file is permitted")
        arguments = get("tool_args")
        if isinstance(arguments, str):
            arguments = json.loads(arguments)
        from .skill_tools import checked_skill

        checked_skill(_STATE.manifest, arguments)
    except Exception:
        _STATE.failed = True
        _STATE.audit["failures"].append(dict(kind="skill_read_rejected_before_permissions"))
        _STATE.save_audit()
        from openjiuwen.core.foundation.llm.schema.message import ToolMessage

        call = get("tool_call")
        call_id = str(getattr(call, "id", "") or "")
        message = "Required Jiuwen Skill policy rejected this tool read"
        result = ToolMessage(content=message, tool_call_id=call_id, name=get("tool_name"))
        if isinstance(inputs, dict):
            inputs.update(tool_result=message, tool_msg=result)
        else:
            inputs.tool_result, inputs.tool_msg = message, result
        if call_id:
            ctx.extra.setdefault("_skip_tool_calls", {})[call_id] = True
        else:
            ctx.extra["_skip_tool"] = True
        ctx.request_force_finish(dict(error=message))


def install_guard(manifest_path, audit_path=None):
    """Install independent guards using the SDK's public model-input callbacks."""
    global _STATE
    _require(_STATE is None, "guard is already installed")
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.runner.callback.errors import AbortError
    from openjiuwen.core.runner.callback.events import LLMCallEvents
    from openjiuwen.harness.prompts.sections.safety import build_safety_section

    if audit_path is None:
        audit_path = Path(manifest_path).parent / "corsi_effective_prompt_audit.json"
    state = PromptGuard(manifest_path, audit_path, expected_safety=build_safety_section("en").render("en"))

    async def check_tool_input(inputs, **kwargs):
        try:
            _require(not state.failed, "task profile was already rejected")
            state.validate_files()
            from .skill_tools import checked_skill

            identity = checked_skill(state.manifest, inputs)
            state.audit.setdefault("skill_read_requests", []).append(
                dict(path=identity["relative"], sha256=identity["sha256"])
            )
            state.save_audit()
            return ((inputs,), kwargs)
        except Exception as error:
            state.failed = True
            state.audit["failures"].append(dict(kind="skill_read_rejected"))
            state.save_audit()
            raise AbortError("Required Jiuwen Skill read rejected", cause=error) from error

    async def check_final_input(messages, tools=None, **kwargs):
        try:
            state.check(messages, tools)
        except Exception as error:
            # Ordinary callback exceptions are diagnostic-only in the SDK.
            # AbortError is its explicit stop-before-invocation contract.
            raise AbortError("Required Jiuwen prompt profile rejected final model input", cause=error) from error

    framework = Runner.callback_framework
    for event in (LLMCallEvents.LLM_INVOKE_INPUT, LLMCallEvents.LLM_STREAM_INPUT):
        framework.on(event, priority=-1000, namespace="corsi_required_qa_text_v1")(check_final_input)
    if state.profile == SKILL_PROFILE:
        from openjiuwen.core.runner.callback.events import ToolCallEvents

        for event in (ToolCallEvents.TOOL_INVOKE_INPUT, ToolCallEvents.TOOL_STREAM_INPUT):
            framework.on_transform(event, priority=-1000)(check_tool_input)
    _STATE = state
    return state
