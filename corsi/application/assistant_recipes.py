# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Hand off external recipe requests to the local user's Lab approval queue."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import uuid
from pathlib import Path

from corsi.application.assistant_service import (
    EXTERNAL_BACKENDS,
    AssistantSessionService,
    operator_agent_backends,
    write_draft,
)
from corsi.application.assistant_store import (
    AssistantStore,
    config_directory,
    pipeline_active,
    register_workspace,
    run_directory,
)
from corsi.application.recipe.editable import read_editable_recipe
from corsi.application.run_discovery import host_execution_state
from corsi.report import records

_STATE = Path("local_runs/.rsi_lab")
_REVIEW = """
import json
import sys
from corsi.application.assistant_recipes import compile_review
print(json.dumps(compile_review(*json.load(sys.stdin)), ensure_ascii=True))
"""


def compile_review(source, content, destination):
    """Run only in the disposable plan process. Never import a custom orchestrator into the host."""
    import yaml

    from corsi.application.plan import build_plan, format_plan_text, review_sections
    from corsi.application.recipe.composition import read_document

    read_document(source, content=content.encode())
    plan = build_plan(source, content=content.encode())
    sections = review_sections(plan)
    result = dict(sections=sections, text=format_plan_text(plan))
    if not destination:
        return result
    # Workspace component paths are resolved later by prepare, relative to the original directory.
    config = plan["config"]
    target = config["target"]
    preview = content
    if plan["kind"] == "agent":
        preview = yaml.safe_dump(config, sort_keys=False, allow_unicode=True)
        read_document(destination, content=preview.encode())
        check = build_plan(destination, content=preview.encode())
        if check["config"] != config or check["kind"] != plan["kind"]:
            raise ValueError("Relocating the approved configuration changed its meaning")
    loop = config.get("loop") or {}
    budget = loop.get("budget") or {}
    worker = config.get("worker") or {}
    op_backends = operator_agent_backends(config)
    operator_backend = next(
        (b for b in op_backends if b in EXTERNAL_BACKENDS),
        op_backends[0] if op_backends else None,
    )
    result.update(
        preview=preview,
        external_operator=operator_backend,
        operator_backends=op_backends,
        summary=dict(
            dataset=sections["evaluation"]["benchmark"],
            backend=target.get("backend") or plan["kind"],
            target=target.get("backend") or plan["kind"],
            worker=operator_backend or plan.get("worker_backend") or worker.get("backend"),
            method=sections["algorithm"]["strategy"],
            max_attempts=loop.get("max_attempts"),
            counts=sections["evaluation"]["counts"],
            token_limit=budget.get("token_limit"),
            cost_limit=budget.get("cost_limit"),
            execution="host",
            image="宿主 CLI",
            sections=sections,
        ),
    )
    return result


def review_recipe(snapshot, destination=None):
    """Read exactly the CAS-checked bytes. The child cannot corrupt the MCP stdio stream."""
    try:
        process = subprocess.run(
            [sys.executable, "-B", "-c", _REVIEW],
            input=json.dumps([str(snapshot.path), snapshot.content, str(destination) if destination else None]),
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=30,
            check=True,
        )
        return json.loads(process.stdout.splitlines()[-1])
    except (subprocess.SubprocessError, IndexError, ValueError) as error:
        raise ValueError("无法生成可复核的配置，请在项目中用 corsi plan 检查原配置和相对路径") from error


def _revision(filename):
    path = config_directory() / filename
    if path.is_symlink():
        raise ValueError("无效的设置路径")
    return json.loads(path.read_text(encoding="utf-8"))["revision"] if path.exists() else ""


def _checked(path):
    if path.resolve() != path:
        raise ValueError("受管路径不能为符号链接")
    return path


def _review_fields(snapshot, destination, source):
    review = review_recipe(snapshot, destination)
    fields = dict(preview=review["preview"], summary=dict(review["summary"], template=source))
    op_backends = review.get("operator_backends") or (
        [review["external_operator"]] if review.get("external_operator") else []
    )
    external = next((b for b in op_backends if b in EXTERNAL_BACKENDS), None)
    if external or review.get("external_operator"):
        fields["roles"] = {
            "worker": dict(backend=external or review["external_operator"], external=True, editable=False)
        }
    return fields


def verify_review(root, state, destination):
    """Recompile the reviewed source in a child before publishing the launch configuration."""
    form = state["form"]
    path = _checked(root / form["base"])
    if not path.is_relative_to(root):
        raise ValueError("原始配置不在当前工作区")
    snapshot = read_editable_recipe(path)
    if snapshot.sha256 != form["source_sha256"]:
        raise ValueError("原始配置已变化，请重新提交提案")
    fields = _review_fields(snapshot, _checked(destination), form["base"])
    if any(fields.get(key) != state.get(key) for key in ("preview", "summary", "roles")):
        raise ValueError("解析后的运行计划已变化，请重新提交提案")


def _receipt(card):
    thread = card["thread_id"]
    return dict(
        status=card["status"],
        executed=False,
        pending_confirmation=card["action"].removeprefix("run_"),
        action=card["action"],
        run_id=thread,
        run_name=card["experiment_id"],
        proposal_id=card["proposal_id"],
        config_sha256=card["config_sha256"],
        requires_host_auth_ack=card["requires_host_auth_ack"],
        review_route=f"#/agent/{thread}",
        message="请在同一项目的独立版 Lab 对话历史中人工核对并确认，工具不会执行此操作。",
    )


def propose_recipe(root, snapshot, name, offline):
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", name):
        raise ValueError("请使用小写字母或数字开头的实验名")
    if _checked(run_directory(root, name)).exists():
        raise ValueError("运行目录已存在，请使用新的实验名")
    thread = uuid.uuid4().hex
    directory = _checked(root / _STATE / "experiment-assistant" / thread)
    experiment = _STATE / "configs/mcp" / (thread + ".yaml")
    source = snapshot.path.relative_to(root).as_posix()
    fields = _review_fields(snapshot, _checked(root / experiment), source)
    form = dict(
        origin="mcp",
        name=name,
        base=source,
        source_sha256=snapshot.sha256,
        offline=offline,
        connection_revision=_revision("connections.json"),
        harness_revision=_revision("harnesses.json"),
    )
    mode = "仅使用缓存数据" if offline else "允许准备所需数据"
    message = f"外部 MCP 提议在宿主机启动 {name}，{mode}。请核对解析后的配置和预算。"
    state = dict(
        id=thread,
        owner="standalone",
        kind="experiment-assistant",
        control_only=True,
        revision=1,
        status="review",
        form=form,
        experiment=experiment.as_posix(),
        message=message,
        history=[dict(role="user", text=f"MCP · {name} · {source}"), dict(role="assistant", text=message)],
        draft_revision=1,
        **fields,
    )
    register_workspace(root)
    store = AssistantStore(root)
    directory.mkdir(parents=True, mode=0o700)
    state["draft_sha256"] = write_draft(directory, state["preview"], None)
    with (directory / "status.json").open("x", encoding="utf-8") as stream:
        json.dump(state, stream, ensure_ascii=False)
    store.save_turn(state)
    card = AssistantSessionService(store, directory).propose(state, "run_start")
    return dict(_receipt(card), recipe_sha256=snapshot.sha256)


def _job(root, name):
    registry = _checked(root / _STATE / "jobs.json")
    if not registry.exists():
        return None
    return json.loads(registry.read_text(encoding="utf-8"))["jobs"].get(name)


def _facts(root, name, job=None):
    job = job if job is not None else _job(root, name) or {}
    status = job.get("status", "unknown")
    run = _checked(run_directory(root, name))
    candidates = [_checked(run / part) for part in ("experiment/run", "run")]
    observed = {}
    if job.get("host"):
        run_dir = next((path for path in candidates if path.is_dir()), None)
        observed = host_execution_state(run_dir, job) or {}
        if status == "running" and observed.get("status") != "running" and pipeline_active(run):
            observed = dict(status="running", source="pipeline", can_stop=False)
        status = observed.get("status", status)
        if job.get("status") == "stopping" and status == "running":
            status = "stopping"
    resumable = False
    if status in ("failed", "stopped", "interrupted"):
        for candidate in candidates:
            if _checked(candidate / "archive.jsonl").is_file():
                resumable = records.summary(candidate, lightweight=True).get("result") is None
                break
    return dict(status=status, resume_available=resumable, execution=observed)


def recipe_request(root, thread, *, run_dir=None, action=None):
    """Look up only an MCP-issued thread in this project. Lab rechecks live execution at approval."""
    if not re.fullmatch(r"[0-9a-f]{32}", thread):
        raise ValueError("无效的 MCP 运行 ID")
    store = AssistantStore(root)
    card = store.latest_proposal(thread)
    directory = _checked(root / _STATE / "experiment-assistant" / thread)
    path = _checked(directory / "status.json")
    if not card or not path.is_file():
        raise ValueError("未找到此项目的 MCP 提案")
    state = json.loads(path.read_text(encoding="utf-8"))
    name = card["experiment_id"]
    if (
        state.get("id") != thread
        or state.get("owner") != "standalone"
        or state.get("form", {}).get("origin") != "mcp"
    ):
        raise ValueError("未找到此项目的 MCP 提案")
    expected = (_STATE / "configs/mcp" / (thread + ".yaml")).as_posix()
    if state.get("experiment") != expected or state.get("run_name", name) != name:
        raise ValueError("MCP 提案与当前项目不匹配")
    run = _checked(run_directory(root, name))
    if run_dir is not None and run != run_dir:
        raise ValueError("运行目录与提案不匹配")
    service = AssistantSessionService(
        store, directory, read_job=lambda key: _job(root, key), read_run=lambda key: _facts(root, key)
    )
    recovered = service.recover_dispatch(lambda: json.loads(path.read_text(encoding="utf-8")))
    if recovered is not None:
        state = recovered
    job = _job(root, name)
    if state["status"] == "started":
        if not job or state.get("experiment_uid") != job.get("experiment_uid") or job.get("experiment") != expected:
            raise ValueError("原实验已移除")
    if action:
        if action not in ("run_stop", "run_resume"):
            raise ValueError("不支持该操作")
        return _receipt(service.propose(state, action))
    card = service.current(state)
    result = dict(_receipt(card), proposal_status=card["status"], destination=str(run))
    for key in ("message", "executed", "pending_confirmation"):
        result.pop(key)
    if state["status"] == "started":
        result.update(status=_facts(root, name, job)["status"], exit_code=job.get("exit_code"))
    return result
