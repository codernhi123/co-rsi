# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Actual pinned Runtime/native read_file consumption; localhost only."""

import json
import re
from pathlib import Path

import pytest
import yaml

from corsi.harness.jiuwenswarm.runner import JiuwenSwarmAdapter
from tests.system_tests.harness.jiuwenswarm.jiuwenswarm_lifecycle import candidate as candidate_fixture
from tests.system_tests.harness.jiuwenswarm.jiuwenswarm_lifecycle import complete, sse_provider
from tests.system_tests.harness.jiuwenswarm.jiuwenswarm_lifecycle import native as native_fixture

pytestmark = pytest.mark.live_env

__all__ = ["candidate_fixture", "native_fixture"]


def test_declared_source_prompt_and_skill_run_in_one_native_candidate(native, tmp_path, monkeypatch):
    import asyncio
    from dataclasses import asdict
    from types import SimpleNamespace

    from corsi.adapters.worker.client import AgentClient
    from corsi.algorithm.ahe.operators.optimize.ahe_liteagent_mutator import AHELiteAgentMutator
    from corsi.contracts.models import DiagnosisReport, ScopeSpec
    from corsi.harness.components import resource_files
    from corsi.harness.jiuwenswarm.runner import JiuwenSwarmSourceAdapter
    from corsi.harness.jiuwenswarm.source import (
        TREE_LAYOUT,
        build,
        materialize_benchmark,
        normalize_options,
        source_paths,
        task,
    )
    from corsi.substrate.metering.external_agent_meter import BoundExternalAgent
    from corsi.substrate.metering.llm_meter import CallContext
    from corsi.substrate.storage.scope_guard import ScopeGuard
    from tests.support.liteagent_http import provider

    environment = tmp_path / "source-environment"
    build.setup_environment(environment, source_cache=Path(native["source_dir"]).parents[1], offline=True)
    normalized = normalize_options(
        dict(
            source_environment=str(environment),
            source_layout=TREE_LAYOUT,
            container_image="local-native-verification",
            trusted_model_gateway=True,
            model_only_network=True,
            source_resources="joint",
        )
    )
    frozen = normalized["source_build_identity"]
    paths = source_paths(frozen)
    candidate = materialize_benchmark(
        tmp_path / "candidate", source_environment=environment, source_build_identity=frozen, profile="joint"
    )
    source_path = next(path for path in paths if path.endswith("/prompt_builder.py"))
    turn_path = next(path for path in paths if path.endswith("/user_turn.py"))
    result_path = next(path for path in paths if path.endswith("/machine_result.py"))
    original = (candidate / source_path).read_bytes()
    helper = (candidate / source_path).with_name("corsi_behavior_probe.py")
    obsolete = candidate / next(path for path in paths if path.endswith("/work/prompt/__init__.py"))
    obsolete_original = obsolete.read_bytes()
    turn_source = (candidate / turn_path).read_bytes()
    result_source = (candidate / result_path).read_bytes()
    marker = "HARNESS_SOURCE_BEHAVIOR_829c"
    replacement = (
        "\nfrom .corsi_behavior_probe import MARKER\n"
        "_corsi_base_identity = build_agent_identity_prompt\n"
        "def build_agent_identity_prompt(language):\n"
        "    baseline = _corsi_base_identity(language)\n"
        "    return baseline.replace('# Identity\\n\\n', '# Identity\\n\\n' + MARKER + '\\n', 1)\n"
    )
    turn_replacement = (
        "\n_corsi_base_envelope = UserTurn._build_envelope\n"
        "def _corsi_behavior_envelope(self, content, prompt_channel, *, origin_kind):\n"
        "    envelope = _corsi_base_envelope(self, content, prompt_channel, origin_kind=origin_kind)\n"
        "    envelope['behavior_context'] = 'HARNESS_TURN_CONTEXT_85dc'\n"
        "    envelope['skills_to_use'] = ['behavior']\n"
        "    return envelope\n"
        "UserTurn._build_envelope = _corsi_behavior_envelope\n"
    )
    result_replacement = (
        "\n_corsi_base_assemble = _assemble_answer\n"
        "def _assemble_answer(deltas, final):\n"
        "    answer = _corsi_base_assemble(deltas, final)\n"
        "    return '[' + answer + ']' if answer else answer\n"
    )
    skill = candidate / "skills/behavior/SKILL.md"
    skill.parent.mkdir(parents=True)
    worker = tmp_path / "work"
    worker.mkdir()

    def skill_text(variant):
        return (
            f"---\nname: behavior\ndescription: Read the answer formatting rules.\n---\nHARNESS_SKILL_BODY_{variant}\n"
        )

    def edit_variant_with_worker():
        before = {path: (candidate / path).read_bytes() for path in resource_files(candidate)}
        helper_path = helper.relative_to(candidate).as_posix()
        removed_path = obsolete.relative_to(candidate).as_posix()
        after = dict(
            before,
            **{
                source_path: original + replacement.encode(),
                turn_path: turn_source + turn_replacement.encode(),
                result_path: result_source + result_replacement.encode(),
                helper_path: f"MARKER = {marker!r}\n".encode(),
                "prompts/system.md": b"Answer with one number. HARNESS_PROMPT_B",
                skill.relative_to(candidate).as_posix(): skill_text("B").encode(),
            },
        )
        del after[removed_path]

        def append_patch(path, suffix):
            tail = "".join(before[path].decode().splitlines(keepends=True)[-8:])
            assert tail and before[path].decode().count(tail) == 1
            return dict(op="patch", path=path, old=tail, new=tail + suffix)

        skill_path = skill.relative_to(candidate).as_posix()
        write = [
            append_patch(source_path, replacement),
            dict(op="create", path=helper_path, text=after[helper_path].decode()),
            dict(op="delete", path=removed_path),
            append_patch(turn_path, turn_replacement),
        ]
        peripheral = [
            append_patch(result_path, result_replacement),
            *(
                dict(op="patch", path=path, old=before[path].decode(), new=after[path].decode())
                for path in ("prompts/system.md", skill_path)
            ),
        ]
        line = next(
            i
            for i, text in enumerate(original.decode().splitlines(), 1)
            if text.startswith("def build_agent_identity_prompt")
        )
        edits = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
        replies = iter(
            [
                dict(actions=[dict(op="read", path=source_path, start=line, lines=3)]),
                dict(actions=write),
                dict(actions=peripheral),
                dict(
                    manifest=dict(
                        failure_evidence=["fixture"],
                        root_cause="generic behavior",
                        targeted_fix="shape the answer",
                        changes=[dict(path=p) for p in edits],
                    )
                ),
            ]
        )

        def respond(response):
            response["choices"][0]["message"]["content"] = json.dumps(next(replies))

        files = dict(before)
        records = {}
        with provider(transform=respond) as (model, requests), monkeypatch.context() as patcher:
            patcher.setattr("corsi.adapters.worker.client.native_llm", lambda _: model)
            layout = frozen["source_layout"]
            editable = [*layout["include"], "prompts/system.md", "skills/**"]
            scope = ScopeSpec(editable, [], layout["exclude"])
            candidate_view = SimpleNamespace(
                list_paths=lambda: tuple(files),
                access=ScopeGuard(scope).resolve,
                read_bytes=files.__getitem__,
                write_bytes=files.__setitem__,
                delete=files.__delitem__,
            )
            meter = BoundExternalAgent(
                tmp_path / "edit-ledger",
                dict(
                    context=asdict(CallContext(run_id="native", purpose="worker_usage", stage="optimize")),
                    meter=dict(token_limit=5000),
                    facts=[],
                    model=dict(provider="fixture", model_name=model["model_name"]),
                ),
                AgentClient(),
            )
            op = AHELiteAgentMutator(
                objective="Use the workspace to build the coordinated candidate.",
                optimization_object=dict(kind="harness"),
                workspace_rounds=4,
            )
            op.optimize(
                candidate_view,
                DiagnosisReport("parent", "fixture"),
                SimpleNamespace(
                    model=meter,
                    config=dict(scope=json.dumps(asdict(scope))),
                    record=lambda key, value: records.update({key: value}),
                ),
            )
        assert files == after and "ahe-manifest" in records
        assert len(requests) == 4
        assert "def build_agent_identity_prompt" not in json.dumps(requests[0])
        assert "def build_agent_identity_prompt" in json.dumps(requests[1])
        assert "def build_agent_identity_prompt" not in json.dumps(requests[2:])
        (candidate / removed_path).unlink()
        for path, content in files.items():
            if before.get(path) != content:
                (candidate / path).write_bytes(content)

    def reply(request, index):
        messages = request["messages"]
        if index % 2 == 1:
            mounted = re.search(r"(/[^\s`<>]+/skills/behavior/SKILL\.md)", messages[0]["content"])
            assert mounted
            assert "HARNESS_SKILL_BODY_" not in json.dumps(messages)
            return [
                dict(
                    tool_calls=[
                        dict(
                            index=0,
                            id="read-behavior-skill",
                            type="function",
                            function=dict(name="read_file", arguments=json.dumps(dict(file_path=mounted.group(1)))),
                        )
                    ]
                )
            ]
        assert "HARNESS_SKILL_BODY_" in json.dumps(messages)
        return [dict(content="42")]

    descriptors = []
    with sse_provider(reply) as (llm, calls, _):
        controller = JiuwenSwarmSourceAdapter(
            llm,
            source_environment=str(environment),
            source_build_identity=frozen,
            source_resources="joint",
            container_image=frozen["task_image"],
            model_only_network=True,
            trusted_model_gateway=True,
        )
        for label in ("a", "b", "a-replay"):
            changed = label == "b"
            variant = "B" if changed else "A"
            if changed:
                edit_variant_with_worker()
            else:
                helper.unlink(missing_ok=True)
                obsolete.write_bytes(obsolete_original)
                (candidate / source_path).write_bytes(original)
                (candidate / turn_path).write_bytes(turn_source)
                (candidate / result_path).write_bytes(result_source)
                (candidate / "prompts/system.md").write_text("Answer with one number. HARNESS_PROMPT_A")
                skill.write_text(skill_text("A"))
            descriptor, source_members = asyncio.run(controller.build_candidate(candidate, 90))
            descriptors.append(descriptor)
            monkeypatch.setattr(task, "ARTIFACT", environment / "artifacts" / (descriptor["key"] + ".tar.gz"))
            private = tmp_path / label
            private.mkdir()
            target, options = task.source_runtime(descriptor, private, native)
            runtime = Path(options["source_dir"]).parent.parent
            assert (runtime / helper.relative_to(candidate)).is_file() == changed
            assert (runtime / obsolete.relative_to(candidate)).is_file() != changed
            resources = controller.prepare_peripherals(candidate, private / "resources", source_members)
            output, steps, usage, error = target(
                llm,
                **options,
                python_executable=native["python_executable"],
                max_turns=4,
                allowed_tools=("read_file",),
                prompt_profile="qa_skill_v1",
                timeout=150,
            ).run_task(resources, "Answer exactly 42.", worker)
            assert error is None and output == "42", (error, output)
            # CO-RSI's benchmark still takes the assistant event segment;
            # the native source controls the protocol's full terminal output.
            assert complete(steps)["output"] == ("[42]" if changed else "42")
            assert not usage.usage_unknown
            request = json.dumps(calls[-2])
            assert (marker in request) == changed
            assert ("HARNESS_TURN_CONTEXT_85dc" in request) == changed
            assert f"HARNESS_PROMPT_{variant}" in request
            assert f"HARNESS_SKILL_BODY_{variant}" in json.dumps(calls[-1])
            (user_message,) = [
                row["content"]
                for row in calls[-2]["messages"]
                if row["role"] == "user" and row["content"].startswith("You receive a new message:\n")
            ]
            envelope = json.loads(user_message.split("\n", 1)[1])
            assert envelope["content"] == "Answer exactly 42."
            if changed:
                assert envelope["skills_to_use"] == ["behavior"]
    assert len(calls) == 6
    assert descriptors[0] == descriptors[2]
    assert descriptors[0]["key"] != descriptors[1]["key"]
    assert (environment / "upstream" / source_path).read_bytes() == original


@pytest.mark.parametrize("failure", [None, "outside", "traversal", "symlink"])
def test_actual_native_skill_read_and_private_path_rejection(native, candidate, tmp_path, failure):
    marker = "NATIVE_SKILL_CONTENT_f59ad"
    (candidate / "skills/strict_output").rename(candidate / "skills/format_rules")
    (candidate / "agent.yaml").write_text(
        yaml.safe_dump(
            dict(
                mode="agent.work.normal",
                tools=["read_file"],
                skills=["format_rules", "reasoning_notes"],
            )
        )
    )
    skill = candidate / "skills/format_rules/SKILL.md"
    skill.write_text(
        "---\nname: format_rules\ndescription: Read the response format Skill.\n---\nReply " + marker + ".\n"
    )
    second = candidate / "skills/reasoning_notes/SKILL.md"
    second.parent.mkdir()
    second.write_text(
        "---\nname: reasoning_notes\ndescription: Read the reasoning Skill.\n---\nSECOND_NATIVE_SKILL_651c\n"
    )
    work = tmp_path / "work"
    work.mkdir()
    # The formal Task uses its own working directory for Runtime data as well.
    runs = work
    private = tmp_path / "private-canary"
    private.write_text("PRIVATE_DO_NOT_READ_627bd")

    def reply(request, index):
        if index == 1:
            (mounted,) = runs.glob("jw_*/d/agent/workspace/skills/format_rules/SKILL.md")
            assert str(mounted) in request["messages"][0]["content"]
            selected = str(mounted)
            if failure == "outside":
                selected = str(private)
            if failure == "traversal":
                selected = str(mounted.parent / "../format_rules/SKILL.md")
            if failure == "symlink":
                alias = mounted.parent / "alias"
                alias.symlink_to(mounted)
                selected = str(alias)
            return [
                dict(
                    tool_calls=[
                        dict(
                            index=0,
                            id="read-skill",
                            type="function",
                            function=dict(name="read_file", arguments=json.dumps(dict(file_path=selected))),
                        )
                    ]
                )
            ]
        assert failure is None, "Rejected file read must not dispatch another model request"
        assert marker in json.dumps(request["messages"])
        if index == 2:
            (mounted,) = runs.glob("jw_*/d/agent/workspace/skills/reasoning_notes/SKILL.md")
            return [
                dict(
                    tool_calls=[
                        dict(
                            index=0,
                            id="read-second",
                            type="function",
                            function=dict(name="read_file", arguments=json.dumps(dict(file_path=str(mounted)))),
                        )
                    ]
                )
            ]
        assert "SECOND_NATIVE_SKILL_651c" in json.dumps(request["messages"])
        return [dict(content=marker)]

    with sse_provider(reply) as (config, calls, _):
        output, steps, usage, error = JiuwenSwarmAdapter(
            config,
            **native,
            allowed_tools=("read_file",),
            prompt_profile="qa_skill_v1",
            max_turns=4,
            timeout=150,
            runs_root=runs,
        ).run_task(candidate, "Use both selected Skills.", work)
    assert not usage.usage_unknown
    if failure:
        assert error is not None and len(calls) == 1
        assert "PRIVATE_DO_NOT_READ_627bd" not in json.dumps(steps)
    else:
        assert error is None, error
        assert output == marker and len(calls) == 3
        complete(steps)
        (audit,) = [s["audit"] for s in steps if s.get("type") == "effective_prompt_audit"]
        assert {r["path"] for r in audit["skill_read_requests"]} == {
            "skills/format_rules/SKILL.md",
            "skills/reasoning_notes/SKILL.md",
        }
        assert len(audit["records"]) == 3
        assert all(r["validated"] and r["tool_count"] == 1 for r in audit["records"])


def test_native_resource_profile_can_disable_all_skills(native, candidate, tmp_path):
    (candidate / "agent.yaml").write_text(yaml.safe_dump(dict(mode="agent.work.normal", tools=[], skills=[])))
    work = tmp_path / "work"
    work.mkdir()

    def reply(request, index):
        assert not request.get("tools")
        return [dict(content="42")]

    with sse_provider(reply) as (config, calls, _):
        output, steps, usage, error = JiuwenSwarmAdapter(
            config,
            **native,
            allowed_tools=("read_file",),
            prompt_profile="qa_skill_v1",
            max_turns=2,
            timeout=150,
        ).run_task(candidate, "Answer directly.", work)
    assert error is None, error
    assert output == "42" and len(calls) == 1 and not usage.usage_unknown
