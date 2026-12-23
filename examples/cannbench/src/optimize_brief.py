# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CANNBench operator evolution: recipe builder and thin CLI over the kernel assembly.

The platform owns dataset splits, snapshots, Validation/Test evaluation and the
archive. The agent (RSIagent ``cannforge``) only implements and tunes one Ascend
operator per evaluation; the frozen grader replays the official CANNBench
evaluation script on the project the agent produced.

``brief.md`` is the only editable file. It is the environment brief that
``cannforge`` appends to its agent prompts, so a platform mutation improves the
harness the agent runs under, never the agent body itself.
"""

import argparse
import json
import os
import sys
from pathlib import Path

OBJECTIVE_TEMPLATE = """只修改 brief.md：它是 cannforge 启动时附加给算子 agent 的环境与依赖说明。
目标是用 CANNBench 官方评测证明 {operator} 这类昇腾算子的正确性与综合分可以在同一预算内提高。
保留全部已验证的连接、同步、构建、评测命令；不要写入密码、API key 或 token；
不要把某一道题的实现细节写成其他题目的硬性门槛。"""

OPERATORS = {
    "select": "greedy_best",
    "rollout": "full_or_random_sampler",
    "diagnose": "raw_passthrough",
    "optimize": "direct_llm_patch",
    "filter": "resource_guard",
    "gate": "simple_hillclimb_gate",
}


def implementation(module, name, **config):
    return dict(module=module, name=name, config=config)


def _operators(operator_hint):
    operators = {stage: dict(use=name) for stage, name in OPERATORS.items()}
    operators["optimize"]["config"] = dict(
        objective=OBJECTIVE_TEMPLATE.format(operator=operator_hint)
    )
    operators["filter"]["config"] = dict(required_entries={"brief.md": True})
    return operators


def build_recipe(
    dataset_root,
    seed_dir,
    *,
    rsi_root="",
    mode="agent",
    grading_mode=None,
    agent_mode="single",
    rounds=1,
    attempts=1,
    image="rsi-cannbench:clean",
    levels=(),
    operators=(),
    train=0,
    val=1,
    test=0,
    seed=0,
    eval_command="",
    eval_cwd="",
    eval_device="",
    eval_kind="local",
    eval_host="",
    eval_user="",
    eval_remote_workdir="",
    eval_askpass="",
    eval_password_env="",
    eval_timeout=1800,
    max_attempts=0,
    total_timeout=None,
    token_limit=None,
    model=None,
):
    """Build the same public assembly used by Recipe YAML."""
    from corsi.kernel.recipe import normalize_recipe

    dataset_root = Path(dataset_root).resolve()
    seed_dir = Path(seed_dir).resolve()
    if mode != "agent" or grading_mode not in (None, "official"):
        raise ValueError("CANNBench brief runs require agent mode and official grading")
    if not eval_command.strip():
        raise ValueError("official grading requires --eval-command")
    agent_timeout = 5400
    evaluation = dict(
        kind=eval_kind,
        command=eval_command,
        cwd=eval_cwd,
        device=eval_device,
        ssh_host=eval_host,
        ssh_user=eval_user,
        remote_workdir=eval_remote_workdir,
        askpass=eval_askpass,
        password_env=eval_password_env,
        timeout=eval_timeout,
    )
    splits = max(train, val, test, 1)
    execution_timeout = agent_timeout + eval_timeout
    stage_timeout = max(600, execution_timeout * splits)
    if model is not None:
        model = dict(model, client=dict(model["client"]))
        model["client"].pop("retry_safe", None)
        stage_timeout = max(stage_timeout, model["client"]["config"]["timeout"] + 60)
    config = dict(
        name="cannbench-operator",
        target=dict(
            source=str(seed_dir),
            include=["brief.md"],
            adapter=implementation(
                "corsi.adapters.target.cannbench.cannforge",
                "CannforgeAgent",
                dataset_root=str(dataset_root),
                rsi_root=str(Path(rsi_root).resolve()) if str(rsi_root).strip() else "",
                mode=mode,
                agent_mode=agent_mode,
                rounds=rounds,
                attempts=attempts,
                image=image,
                timeout=agent_timeout,
            ),
        ),
        worker=model,
        scope=dict(editable=["brief.md"]),
        operators=_operators(operators[0] if operators else "operator"),
        loop=dict(
            max_attempts=max_attempts,
            stage_timeout=stage_timeout,
            total_timeout=total_timeout,
            budget=dict(token_limit=token_limit),
        ),
        evaluation=dict(
            benchmark=dict(use="cannbench", variant="operator-split", config=dict(
                dataset_root=str(dataset_root),
                levels=list(levels),
                operators=list(operators),
                train=train,
                val=val,
                test=test,
                seed=seed,
                mode="official",
                eval=evaluation,
            )),
            primary_metric="score",
            execution_timeout=execution_timeout,
            grading_timeout=60,
            total_timeout=(execution_timeout + 60) * splits,
        ),
    )
    config["orchestrator"] = dict(use="default", config={}, operators=config.pop("operators"))
    return normalize_recipe(config, base_dir=seed_dir)


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "run"):
        command = commands.add_parser(name)
        command.add_argument("--run-dir", type=Path, required=True)
        command.add_argument("--dataset-root", type=Path, required=True)
        command.add_argument(
            "--seed-dir", type=Path, default=Path("examples/cannbench/seed")
        )
        command.add_argument("--rsi-root", default="", help="RSIagent checkout; agent mode only")
        command.add_argument("--mode", choices=("agent",), default="agent")
        command.add_argument("--grading-mode", choices=("official",))
        command.add_argument("--agent-mode", choices=("single", "dual"), default="single")
        command.add_argument("--rounds", type=int, default=1)
        command.add_argument("--attempts", type=int, default=1)
        command.add_argument("--image", default="rsi-cannbench:clean")
        command.add_argument("--levels", default="", help="Comma separated level numbers")
        command.add_argument("--operators", default="", help="Comma separated levelN/operator")
        command.add_argument("--train", type=int, default=1)
        for current, old, default in (("val", "gate", 2), ("test", "sealed", 1)):
            group = command.add_mutually_exclusive_group()
            group.add_argument(f"--{current}", type=int, default=default)
            group.add_argument(f"--{old}", dest=current, type=int, default=argparse.SUPPRESS)
        command.add_argument("--seed", type=int, default=0)
        command.add_argument("--max-attempts", type=int, default=1)
        command.add_argument("--total-timeout", type=float)
        command.add_argument("--token-limit", type=int)
        command.add_argument("--eval-kind", choices=("local", "ssh"), default="local")
        command.add_argument("--eval-command", default="", help="Evaluation shell template")
        command.add_argument("--eval-cwd", default="", help="cann-bench root for the template")
        command.add_argument("--eval-device", default="", help="NPU device id")
        command.add_argument("--eval-host", default="")
        command.add_argument("--eval-user", default="")
        command.add_argument("--eval-remote-workdir", default="")
        command.add_argument("--eval-askpass", default="")
        command.add_argument("--eval-password-env", default="")
        command.add_argument("--eval-timeout", type=float, default=1800)
        command.add_argument("--env-file", type=Path, default=Path(".env"))
        command.add_argument("--format", choices=("text", "json"), default="json")
        if name == "run":
            command.add_argument("--audit-final", action="store_true")
    return parser


def _split(value):
    return [item.strip() for item in value.split(",") if item.strip()]


def main(argv=None):
    args = _parser().parse_args(argv)
    if os.name != "posix":
        sys.stdout.write(
            "corsi: CANNBench runs require POSIX (Linux or the corsi-framework container)\n"
        )
        return 2
    from corsi.kernel.assembly import create_run, resume_run
    from corsi.substrate.model.config import model_from_env

    model = model_from_env(args.env_file) if args.max_attempts > 0 else None
    recipe = build_recipe(
        args.dataset_root,
        args.seed_dir,
        rsi_root=args.rsi_root,
        mode=args.mode,
        grading_mode=args.grading_mode,
        agent_mode=args.agent_mode,
        rounds=args.rounds,
        attempts=args.attempts,
        image=args.image,
        levels=[int(level) for level in _split(args.levels)],
        operators=_split(args.operators),
        train=args.train,
        val=args.val,
        test=args.test,
        seed=args.seed,
        eval_kind=args.eval_kind,
        eval_command=args.eval_command,
        eval_cwd=args.eval_cwd,
        eval_device=args.eval_device,
        eval_host=args.eval_host,
        eval_user=args.eval_user,
        eval_remote_workdir=args.eval_remote_workdir,
        eval_askpass=args.eval_askpass,
        eval_password_env=args.eval_password_env,
        eval_timeout=args.eval_timeout,
        max_attempts=args.max_attempts,
        total_timeout=args.total_timeout,
        token_limit=args.token_limit,
        model=model,
    )
    context = (
        create_run(recipe, run_dir=args.run_dir)
        if args.command == "init"
        else resume_run(args.run_dir, recipe=recipe)
    )
    code = 0
    with context as run:
        if args.command == "init":
            result = dict(
                status="prepared",
                run_id=run.run_id,
                root_id=run.root_id,
                run_dir=str(run.directory),
            )
        else:
            result = run.run()
            completed = result.get("reason") == "attempt_limit"
            code = 0 if completed else 1
            if args.audit_final:
                if not completed or not result.get("selected_version"):
                    result = dict(
                        result,
                        final_audit=dict(status="not_started", reason="evolution_incomplete"),
                    )
                    code = 1
                else:
                    audit = run.audit(result["selected_version"])
                    result = dict(result, final_audit=audit)
                    code = 0 if audit.get("complete") else 1
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return code
