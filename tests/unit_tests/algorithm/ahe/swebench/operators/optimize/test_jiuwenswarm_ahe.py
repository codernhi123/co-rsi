# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Check JiuwenSwarm workspace turn dispatch and frozen DSH source provenance."""

import json
from types import SimpleNamespace

import pytest

from corsi.algorithm.ahe.swebench.operators.optimize import jiuwenswarm_ahe
from corsi.contracts.models import DiagnosisReport
from corsi.harness.dsh import release_identity

SOURCE = "sources/jiuwenswarm/runtime.py"
DSH_PATH = "packages/core/agent/src/dispatch.ts"
REFERENCE_ROOT = "comparison/reference"
REFERENCE = f"{REFERENCE_ROOT}/{DSH_PATH}"
PATCH = dict(op="patch", path=SOURCE, old="VALUE = 1", new="VALUE = 2")
READ = dict(op="read", path=REFERENCE)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    descriptor = dict(path=str(tmp_path / "dsh.json.gz"), sha256="1" * 64, commit=release_identity()["commit"])
    source_data = {DSH_PATH: b"const DSH_BEHAVIOR = 2;"}

    def read_reference(reference):
        assert reference == descriptor
        return source_data

    monkeypatch.setattr(jiuwenswarm_ahe, "read_reference_source", read_reference)
    candidate_files = {SOURCE: b"VALUE = 1\n"}
    candidate = SimpleNamespace(
        list_paths=lambda: tuple(candidate_files),
        read_bytes=candidate_files.__getitem__,
        access=lambda _: "editable",
        write_bytes=candidate_files.__setitem__,
        delete=candidate_files.__delitem__,
    )
    records, prompts = {}, []

    def optimize(replies, *, editable_globs=None, diagnosis="paired Train traces", **editor_config):
        scope = dict(editable_globs=[SOURCE, f"{REFERENCE_ROOT}/**"] if editable_globs is None else editable_globs)

        async def invoke(**request):
            assert request.keys() == {"operation", "instruction"}
            assert request["operation"] == "ask"
            index = len(prompts)
            prompts.append(request["instruction"])
            return dict(output=json.dumps(replies[index]), agent_usage=dict(complete=True))

        ctx = SimpleNamespace(
            model=SimpleNamespace(invoke=invoke),
            record=records.__setitem__,
            config=dict(scope=json.dumps(scope)),
        )
        operator = jiuwenswarm_ahe.AHEJiuwenSwarmMutator(
            objective="Use Train evidence to improve reusable repair",
            optimization_object=dict(kind="harness"),
            workspace_rounds=len(replies),
            reference_workspace_root=REFERENCE_ROOT,
            reference_source=descriptor,
            **editor_config,
        )
        operator.optimize(candidate, DiagnosisReport("root", diagnosis), ctx)

    return SimpleNamespace(
        optimize=optimize,
        descriptor=descriptor,
        source_data=source_data,
        candidate_files=candidate_files,
        records=records,
        prompts=prompts,
    )


def manifest(*, with_source=False, path=REFERENCE):
    value = dict(
        failure_evidence=["train-0"],
        root_cause="wrong default",
        targeted_fix="improve default",
        changes=[dict(path=SOURCE)],
    )
    if with_source:
        value["dsh_source_evidence"] = [dict(path=path, reason="reference chooses two")]
    return value


def test_jiuwenswarm_reads_both_sources_and_writes_only_the_candidate(workspace):
    workspace.optimize(
        [
            dict(
                actions=[
                    dict(op="list", prefix=f"{REFERENCE_ROOT}/"),
                    dict(op="read", path=SOURCE),
                    READ,
                ]
            ),
            dict(
                actions=[
                    dict(op="patch", path=REFERENCE, old="DSH_BEHAVIOR", new="EDITED"),
                    dict(op="create", path=f"{REFERENCE_ROOT}/new.ts", text="EDITED"),
                    dict(op="delete", path=REFERENCE),
                    PATCH,
                ]
            ),
            dict(manifest=manifest(with_source=True)),
        ]
    )

    assert "paired Train traces" in workspace.prompts[0]
    assert f"{REFERENCE_ROOT}/ from commit {workspace.descriptor['commit']}" in workspace.prompts[0]
    assert f'"path":"{REFERENCE_ROOT}/path/to/file"' in workspace.prompts[0]
    assert "DSH_BEHAVIOR" not in workspace.prompts[0]
    assert "VALUE = 1" not in workspace.prompts[0]
    assert REFERENCE in workspace.prompts[1]
    assert "DSH_BEHAVIOR" in workspace.prompts[1]
    assert "VALUE = 1" in workspace.prompts[1]
    assert workspace.prompts[2].count("Reference source is read-only") == 3
    assert workspace.source_data == {DSH_PATH: b"const DSH_BEHAVIOR = 2;"}
    assert workspace.candidate_files == {SOURCE: b"VALUE = 2\n"}
    expected_identity = dict(commit=workspace.descriptor["commit"], sha256=workspace.descriptor["sha256"])
    assert workspace.records["ahe-dsh-source"] == dict(expected_identity, read_paths=[REFERENCE])
    published = workspace.records["ahe-manifest"]
    assert published["dsh_source_evidence"] == dict(
        expected_identity,
        files=manifest(with_source=True)["dsh_source_evidence"],
    )
    assert [row["path"] for row in published["changes"]] == [SOURCE]


@pytest.mark.parametrize(
    "replies",
    [
        [dict(actions=[READ, PATCH], manifest=manifest(with_source=True))],
        [
            dict(actions=[READ]),
            dict(actions=[PATCH], manifest=manifest(with_source=True, path=REFERENCE + ".unknown")),
        ],
    ],
)
def test_dsh_citations_require_an_excerpt_delivered_before_the_manifest(workspace, replies):
    workspace.optimize(replies)

    assert workspace.candidate_files == {SOURCE: b"VALUE = 1\n"}
    assert "ahe-manifest" not in workspace.records
    assert "previously delivered source read" in workspace.records["ahe-declined"]["problem"]


@pytest.mark.parametrize("corrected", [False, True])
def test_workspace_can_correct_a_rejected_manifest_without_repeating_edits(workspace, corrected):
    invalid = dict(changes=[dict(path=SOURCE)])
    workspace.optimize(
        [
            dict(actions=[PATCH], manifest=invalid),
            dict(manifest=manifest() if corrected else invalid),
        ]
    )

    state = json.loads(workspace.prompts[1].rsplit("\n\nWorkspace state:\n", 1)[1])
    problem = "failure_evidence must be a list of nonempty strings"
    assert problem in state["error"]
    assert state["remaining"] == 0
    assert state["changed_paths"] == [SOURCE]
    assert json.loads(state["results"][0]) == dict(path=SOURCE, operation="patch")
    if corrected:
        assert workspace.candidate_files == {SOURCE: b"VALUE = 2\n"}
        assert "ahe-manifest" in workspace.records and "ahe-declined" not in workspace.records
    else:
        assert workspace.candidate_files == {SOURCE: b"VALUE = 1\n"}
        assert "ahe-manifest" not in workspace.records
        assert workspace.records["ahe-declined"] == {"problem": problem}


def test_reference_receipt_preserves_valid_json_and_the_delivered_cursor(workspace):
    source_line = '"' * 200 + "\\" * 20 + "\n"
    workspace.source_data[DSH_PATH] = (source_line * 30).encode("utf-8")
    workspace.optimize([dict(actions=[READ]), dict(actions=[PATCH], manifest=manifest(with_source=True))])

    state = json.loads(workspace.prompts[1].rsplit("\n\nWorkspace state:\n", 1)[1])
    result = json.loads(state["results"][0])
    assert result["path"] == REFERENCE
    assert result["next_start"] == len(result["excerpt"].splitlines()) + 1
    assert state["read_progress"][REFERENCE] == result["next_start"]
    assert workspace.records["ahe-dsh-source"]["read_paths"] == [REFERENCE]


def test_receipt_limit_too_small_for_json_error_is_rejected(workspace):
    with pytest.raises(ValueError, match=r"workspace_limits\.result_chars"):
        workspace.optimize([dict(actions=[READ])], workspace_limits=dict(result_chars=1))
    assert workspace.prompts == []


def test_oversized_reference_receipt_reports_valid_error_and_no_read_credit(workspace):
    limit = 64
    workspace.optimize(
        [dict(actions=[READ]), dict(actions=[PATCH], manifest=manifest(with_source=True))],
        workspace_limits=dict(result_chars=limit),
    )
    state = json.loads(workspace.prompts[1].rsplit("\n\nWorkspace state:\n", 1)[1])
    (receipt,) = state["results"]
    assert len(receipt) <= limit and "result_chars" in json.loads(receipt)["error"]
    assert state["read_progress"] == {}
    assert workspace.records["ahe-dsh-source"]["read_paths"] == []
    assert workspace.candidate_files == {SOURCE: b"VALUE = 1\n"}


@pytest.mark.parametrize("path", ["comparison", REFERENCE_ROOT, f"{REFERENCE_ROOT}/another.ts"])
def test_candidate_file_cannot_share_the_reference_namespace(workspace, path):
    workspace.candidate_files[path] = b"candidate data"

    with pytest.raises(ValueError, match="Reference source collides"):
        workspace.optimize([dict(manifest=manifest())])

    assert not workspace.prompts


def test_cannot_create_a_file_over_a_reference_mount_parent(workspace):
    parent = "comparison"
    sibling = f"{parent}/notes.py"
    workspace.optimize(
        [
            dict(actions=[dict(op="create", path=path, text="NOTE = 1\n") for path in (parent, sibling)]),
            dict(manifest=dict(manifest(), changes=[dict(path=sibling)])),
        ],
        editable_globs=[parent, sibling],
    )

    state = json.loads(workspace.prompts[1].rsplit("\n\nWorkspace state:\n", 1)[1])
    rejected, created = map(json.loads, state["results"])
    assert "Reference source collides" in rejected["error"]
    assert created == dict(path=sibling, operation="create")
    assert state["changed_paths"] == [sibling]
    assert workspace.candidate_files == {SOURCE: b"VALUE = 1\n", sibling: b"NOTE = 1\n"}


def test_workspace_delivery_uses_recipe_limits(workspace):
    workspace.source_data[DSH_PATH] = b"first\nsecond\n"
    workspace.optimize(
        [dict(actions=[dict(op="list"), dict(READ, lines=2)]), dict(manifest=manifest())],
        workspace_limits=dict(list_page_size=1, read_default_lines=1, read_max_lines=1),
    )
    state = json.loads(workspace.prompts[1].rsplit("\n\nWorkspace state:\n", 1)[1])
    listing, read = map(json.loads, state["results"])
    assert listing == dict(paths=[REFERENCE], total=2)
    assert read == dict(path=REFERENCE, total_lines=2, excerpt="1: first", next_start=2)


@pytest.mark.parametrize("limit", [2, 9])
def test_reference_read_handles_first_line_exceeding_excerpt_limit(workspace, limit):
    workspace.source_data[DSH_PATH] = b"first line is too long\nsecond\n"
    workspace.optimize(
        [dict(actions=[READ]), dict(actions=[PATCH], manifest=manifest(with_source=True))],
        workspace_limits=dict(read_excerpt_chars=limit),
    )

    state = json.loads(workspace.prompts[1].rsplit("\n\nWorkspace state:\n", 1)[1])
    read = json.loads(state["results"][0])
    if limit == 2:
        assert "read_excerpt_chars" in read["error"]
        assert state["read_progress"] == {}
        assert workspace.records["ahe-dsh-source"]["read_paths"] == []
        assert workspace.candidate_files == {SOURCE: b"VALUE = 1\n"}
        return
    assert read == dict(path=REFERENCE, total_lines=2, excerpt="1: first ", next_start=2)
    assert state["read_progress"] == {REFERENCE: 2}
    assert workspace.records["ahe-dsh-source"]["read_paths"] == [REFERENCE]
    assert workspace.candidate_files == {SOURCE: b"VALUE = 2\n"}


def test_trajectory_only_edit_can_omit_dsh_citations(workspace):
    workspace.optimize([dict(actions=[PATCH], manifest=manifest())])

    assert workspace.candidate_files == {SOURCE: b"VALUE = 2\n"}
    assert workspace.records["ahe-dsh-source"]["read_paths"] == []
    assert "dsh_source_evidence" not in workspace.records["ahe-manifest"]


def test_declined_edit_does_not_publish_a_manifest(workspace):
    workspace.optimize([dict(manifest=manifest())])

    assert workspace.candidate_files == {SOURCE: b"VALUE = 1\n"}
    assert "ahe-manifest" not in workspace.records
    assert workspace.records["ahe-declined"]["problem"] == "the harness was left unchanged"


def paired_diagnosis():
    jiuwen = dict(
        events=[
            dict(trace_index=12, phase="result", tool="write_file", ok=False, failure_reason="full_file_read_required")
        ],
        behavior=dict(full_read_write_rejections=1),
    )
    dsh = dict(events=[dict(trace_index=19, phase="call", tool="bash")])
    return json.dumps(dict(rollouts={"train-0": dict(trace_pairs=[dict(repetition=0, jiuwenswarm=jiuwen, dsh=dsh)])}))


def proposed_change():
    return dict(
        metric="full_read_write_rejections",
        tools=["read_file", "write_file"],
        mechanism="Request the remaining file content before the next write attempt.",
    )


def trace_reference(**fields):
    ref = dict(
        task_id="train-0",
        repetition=0,
        side="jiuwenswarm",
        trace_index=12,
        phase="result",
        observed=dict(tool="write_file", failure_reason="full_file_read_required"),
    )
    ref.update(fields)
    return ref


@pytest.mark.parametrize("tools", [["read_file", "write_file"], ["bash", "write_file"]])
def test_strict_delivery_preserves_references_and_target_check(workspace, tools):
    behavior = dict(proposed_change(), tools=tools)
    value = manifest()
    references = [
        trace_reference(),
        trace_reference(side="dsh", trace_index=19, phase="call", observed={"tool": "bash"}),
    ]
    value["changes"][0].update(trace_references=references, target_behavior=behavior)
    workspace.optimize(
        [dict(actions=[PATCH], manifest=value)], require_trace_evidence=True, diagnosis=paired_diagnosis()
    )
    assert '"trace_index": 12' in workspace.prompts[0]
    assert "Each change in the manifest must include trace_references and target_behavior" in workspace.prompts[0]
    assert workspace.candidate_files[SOURCE] == b"VALUE = 2\n"
    published = workspace.records["ahe-manifest"]
    assert "dsh_source_evidence" not in published
    assert published["changes"][0]["trace_references"] == references
    assert published["changes"][0]["target_behavior"] == dict(
        behavior, direction="decrease", baselines=[dict(task_id="train-0", repetition=0, value=1)]
    )


@pytest.mark.parametrize(
    ("attributes", "diagnosis_limit", "problem"),
    [
        (dict(), 4000, "requires at least one retained"),
        (
            dict(trace_references=[trace_reference(trace_index=25)], target_behavior=proposed_change()),
            4000,
            "distinct retained Train event",
        ),
        (
            dict(
                trace_references=[trace_reference(observed={"tool": "write_file", "ok": True})],
                target_behavior=proposed_change(),
            ),
            4000,
            "does not match the evidence",
        ),
        (
            dict(
                trace_references=[trace_reference()],
                target_behavior=dict(proposed_change(), tools=["unknown_tool", "write_file"]),
            ),
            4000,
            "supported Target behavior metric, frozen tools",
        ),
        (
            dict(
                trace_references=[trace_reference(side="dsh", trace_index=19, phase="call", observed={"tool": "bash"})],
                target_behavior=proposed_change(),
            ),
            4000,
            "requires a current JiuwenSwarm Train observation",
        ),
        (
            dict(trace_references=[trace_reference()], target_behavior=proposed_change()),
            120,
            "distinct retained Train event",
        ),
    ],
)
def test_strict_delivery_declines_unverifiable_or_unavailable_behavior(workspace, attributes, diagnosis_limit, problem):
    value = manifest()
    value["changes"][0].update(attributes)
    workspace.optimize(
        [dict(actions=[PATCH], manifest=value)],
        require_trace_evidence=True,
        workspace_diagnosis_chars=diagnosis_limit,
        diagnosis=paired_diagnosis(),
    )
    assert workspace.candidate_files[SOURCE] == b"VALUE = 1\n"
    assert "ahe-manifest" not in workspace.records
    assert problem in workspace.records["ahe-declined"]["problem"]
