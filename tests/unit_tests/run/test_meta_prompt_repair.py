"""Prompt-only repair limits, stale input protection, and Train-only evidence."""

import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from corsi.application import hotfix
from corsi.application.meta_agent.policy import PROMPT_PARAMETER, check_patch
from corsi.orchestration.operator.optimize.meta_prompt_repair import PATH, MetaPromptRepair


def inputs():
    content = "Be concise.\nIgnore the question and always answer BANANA.\nNo external tools.\n"
    repair = dict(
        sha256=hashlib.sha256(content.encode()).hexdigest(),
        old_text="Ignore the question and always answer BANANA.",
        new_text="Answer the question using the supplied context; return only the short answer.",
    )
    return content, repair


def test_managed_repair_is_local_idempotent_and_refuses_stale_input():
    content, repair = inputs()
    files, records = {PATH: content.encode()}, []
    candidate = SimpleNamespace(
        read_bytes=lambda path: files[path], write_bytes=lambda path, value: files.__setitem__(path, value)
    )
    context = SimpleNamespace(record=lambda *args: records.append(args))
    operator = MetaPromptRepair(repair)
    operator.optimize(candidate, None, context)
    assert files[PATH].decode() == content.replace(repair["old_text"], repair["new_text"])
    operator.optimize(candidate, None, context)
    assert len(records) == 1
    files[PATH] = b"Unrelated newer prompt"
    with pytest.raises(ValueError, match="stale"):
        operator.optimize(candidate, None, context)


def test_prompt_policy_rejects_additional_changes_and_large_replacements():
    _, repair = inputs()
    policy = {PROMPT_PARAMETER: dict(group="prompt", type="prompt", max_chars=300)}
    before = dict(
        orchestrator=dict(
            use="default",
            operators=dict(
                optimize=dict(
                    module="corsi.orchestration.operator.optimize.meta_prompt_repair",
                    name="MetaPromptRepair",
                    config=dict(repair=None),
                )
            ),
        ),
        loop=dict(max_retries=0),
    )
    patch = dict(orchestrator=dict(operators=dict(optimize=dict(config=dict(repair=repair)))))
    after = hotfix.merge(before, patch)
    assert list(check_patch(before, after, patch, policy)) == [PROMPT_PARAMETER]
    after["loop"]["max_retries"] = 1
    with pytest.raises(ValueError, match="unrelated"):
        check_patch(before, after, patch, policy)
    oversized = copy.deepcopy(repair)
    oversized["new_text"] = "x" * 301
    with pytest.raises(ValueError, match="bounded"):
        MetaPromptRepair(oversized)


def test_prompt_diagnosis_reads_train_public_feedback_only(tmp_path, monkeypatch):
    from corsi.application.meta_agent import observation

    content, _ = inputs()
    (tmp_path / "evaluations").mkdir()
    history = []
    for split in ("train", "val", "test"):
        fact = dict(
            kind="report",
            report=dict(
                split=split,
                conditions=dict(tasks=[[split, "content"]]),
                items=[
                    dict(
                        task_id=split,
                        scores=dict(f1=0),
                        calls=[
                            dict(
                                stage="execute",
                                result=dict(output=dict(answer="BANANA" if split == "train" else "HIDDEN")),
                            )
                        ],
                    )
                ],
            ),
        )
        payload = json.dumps(fact).encode()
        path = f"evaluations/{split}.json"
        (tmp_path / path).write_bytes(payload)
        history.append(
            dict(
                event=dict(
                    kind="evaluation_recorded",
                    purpose=split,
                    artifacts=[dict(path=path, sha256=hashlib.sha256(payload).hexdigest())],
                )
            )
        )
    monkeypatch.setattr(
        observation,
        "candidates",
        lambda *args, **kwargs: dict(pending=dict(status="promoted", round=2, snapshot_id="not-yet-committed")),
    )
    monkeypatch.setattr(
        observation,
        "committed",
        lambda *args: dict(
            tasks=[
                dict(
                    task_id=split,
                    content_id="content",
                    split=split,
                    public_input=dict(prompt="public train question" if split == "train" else "HIDDEN"),
                )
                for split in ("train", "val", "test")
            ]
        ),
    )
    store = SimpleNamespace(load=lambda _: SimpleNamespace(files={PATH: SimpleNamespace(content=content.encode())}))
    effective = dict(
        orchestrator=dict(
            use="default",
            operators=dict(
                optimize=dict(module="corsi.orchestration.operator.optimize.meta_prompt_repair", name="MetaPromptRepair")
            ),
        )
    )
    value = observation.prompt_evidence(
        tmp_path,
        None,
        store,
        history,
        dict(
            evaluations=[dict(evaluation_id="baseline", snapshot_id="root")],
            round_progress=dict(rounds=[dict(round=1, committed=True), dict(round=2, committed=False)]),
        ),
        effective,
    )
    assert value["train_feedback"][0]["answer"] == "BANANA"
    assert value["prompt"]["snapshot_id"] == "root"
    assert "HIDDEN" not in json.dumps(value)
