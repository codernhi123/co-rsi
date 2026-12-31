# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Approvals must hold across independent SQLite connections, including concurrent requests."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from corsi.application.assistant_service import AssistantSessionService, write_draft
from corsi.application.assistant_store import AssistantStore, UnknownThread


@pytest.fixture
def review(tmp_path, monkeypatch):
    monkeypatch.setenv("CORSI_HOME", str(tmp_path / "home"))
    directory = tmp_path / "project" / ("a" * 32)
    directory.mkdir(parents=True)
    preview = "name: demo\n"
    state = dict(
        id=directory.name,
        revision=1,
        status="review",
        history=[dict(role="user", text="Run my experiment")],
        form=dict(name="demo"),
        summary=dict(target="codex", execution="host", image="unused"),
        preview=preview,
        draft_sha256=write_draft(directory, preview, None),
    )
    store = AssistantStore(directory.parent)
    store.save_turn(state)
    return AssistantSessionService(store, directory), state


@pytest.mark.parametrize("invalid", [False, None, 1, "true"])
def test_single_claim_requires_owner_workspace_and_explicit_host_billing_ack(review, invalid):
    service, state = review
    card = service.propose(state, "run_start")
    assert card["requires_host_auth_ack"]
    proposal = card["proposal_id"]
    directory = service.directory
    other_owner = AssistantStore(directory.parent, "other")
    other_workspace = AssistantStore(directory.parent.parent)
    assert other_owner.latest_proposal(state["id"]) is None
    assert other_workspace.latest_proposal(state["id"]) is None
    with pytest.raises(UnknownThread):
        other_owner.decide(proposal, state["id"], approve=False)
    with pytest.raises(UnknownThread):
        other_workspace.decide(proposal, state["id"], approve=False)
    launches = []
    with pytest.raises(ValueError, match="外部计费"):
        service.decide(proposal, approve=True, ack=invalid, read_state=lambda: state, dispatch=launches.append)
    assert not launches
    assert service.current(state)["status"] == "pending"

    def claim(_):
        peer = AssistantSessionService(AssistantStore(directory.parent), directory)
        try:
            peer.decide(
                proposal,
                approve=True,
                ack=True,
                read_state=lambda: state,
                dispatch=lambda checked, action: launches.append(action["experiment_id"]),
            )
        except ValueError as error:
            assert "已处理" in str(error)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(claim, range(8)))
    assert launches == ["demo"]
    saved = service.current(state)
    assert saved["status"] == "executed" and saved["host_auth_ack_checked"]
    events = service.store.events(state["id"], card["seq"])
    assert [item["payload"]["status"] for item in events] == ["executing", "executed"]


def test_changed_form_invalidates_card_even_with_identical_yaml(review):
    service, state = review
    state["summary"]["execution"] = "container"
    assert not service.propose(state, "run_start")["requires_host_auth_ack"]
    state["form"]["name"] = "other"
    assert service.current(state)["status"] == "superseded"


@pytest.mark.parametrize("action", ["run_stop", "run_resume"])
def test_no_run_control_without_a_verifiable_file(review, action):
    service, state = review
    state.update(status="started", run_name="demo")
    with pytest.raises(ValueError, match="无法核对运行配置"):
        service.propose(state, action)
    assert service.current(state) is None


def test_switch_only_hands_off_recent_messages_and_bounded_experiment_facts(review):
    service, state = review
    for index in range(6):
        state["history"].extend(
            [
                {"role": "user", "text": f"question {index} token"},
                {"role": "assistant", "text": "x" * 5000, "steps": [{"text": "unrelated tool output"}]},
            ]
        )
    state["history"].extend({"role": "assistant", "text": f"receipt {i}"} for i in range(5))
    service.store.save_turn(state)
    service.propose(state, "run_start")
    run = dict(status="failed", attempt_count=2, best_validation={"f1": 0.7}, error="token", logs="raw log")
    brief = service.handoff(state, run, lambda text: text.replace("token", "[REDACTED]"))
    assert len(brief["recent"]) == 6 and brief["recent"][0]["text"] == "question 3 [REDACTED]"
    assert brief["recent"][-1]["text"] == "receipt 4"
    assert brief["run"]["best_validation"] == {"f1": 0.7}
    assert brief["run"]["error"] == "[REDACTED]" and "logs" not in brief["run"]
    assert brief["proposal"] == {"action": "run_start", "status": "pending"}
    assert all(len(item["text"]) <= 280 and "steps" not in item for item in brief["recent"])


def test_discovery_and_lab_share_unified_workspaces_registry(tmp_path, monkeypatch):
    import json

    from corsi.application import assistant_store, home

    monkeypatch.setenv("CORSI_HOME", str(tmp_path / "home"))
    cli = tmp_path / "cli"
    lab = tmp_path / "lab"
    cli.mkdir()
    lab.mkdir()
    entry = home.register_workspace(cli)
    assert {item["workspace_root"] for item in assistant_store.workspaces()} == {str(cli.resolve())}

    assistant_store.register_workspace(lab)
    raw = json.loads(home.workspaces_registry_path().read_text(encoding="utf-8"))
    assert "projects" not in raw and isinstance(raw.get("workspaces"), list)

    expected_roots = {
        str(cli.resolve()),
        str(lab.resolve()),
        str(assistant_store.official_workspace()),
    }
    assert {item["workspace_root"] for item in assistant_store.workspaces()} == expected_roots
    assert {item["path"] for item in home.load_workspaces(include_default=False)} == expected_roots
    assert home.unregister_workspace(entry["id"])
    remaining = {str(lab.resolve()), str(assistant_store.official_workspace())}
    assert {item["workspace_root"] for item in assistant_store.workspaces()} == remaining
    assert {item["path"] for item in home.load_workspaces(include_default=False)} == remaining


def test_unified_registry_migrates_legacy_projects_and_recovers_corrupt_json(tmp_path, monkeypatch):
    import json

    from corsi.application import assistant_store, home

    monkeypatch.setenv("CORSI_HOME", str(tmp_path / "home"))
    legacy_proj = tmp_path / "legacy"
    new_proj = tmp_path / "new"
    legacy_proj.mkdir()
    new_proj.mkdir()
    reg_path = home.workspaces_registry_path()
    reg_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    reg_path.write_text(
        json.dumps(
            {
                "projects": [
                    {
                        "project_id": assistant_store.project_id(legacy_proj),
                        "workspace_root": str(legacy_proj.resolve()),
                        "name": "Legacy",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert {item["path"] for item in home.load_workspaces(include_default=False)} == {str(legacy_proj.resolve())}
    assistant_store.register_workspace(new_proj)
    migrated = json.loads(reg_path.read_text(encoding="utf-8"))
    assert "projects" not in migrated
    assert {item["path"] for item in migrated["workspaces"]} >= {
        str(legacy_proj.resolve()),
        str(new_proj.resolve()),
    }

    # Corrupt JSON must not crash writes via home.register_workspace.
    reg_path.write_text("{corrupt json", encoding="utf-8")
    recovered = home.register_workspace(new_proj)
    assert recovered["path"] == str(new_proj.resolve())
    assert (assistant_store.run_parent(new_proj)) == new_proj / "local_runs"
