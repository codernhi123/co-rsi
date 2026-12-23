# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real Jiuwen/Mini targets and explicitly labelled deterministic preview players."""

import asyncio
import os
import random
import time
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from .harness import dumps, parse_answer, publish, transform, validate

PROTOCOL = (Path(__file__).parents[1] / "PLAYER.md").read_text(encoding="utf-8")


def preview_action(obs, direction):
    """No model calls; evidence and tactics use only this seat's observation."""
    rng = random.Random(f"{obs['game_id']}:{obs['seat']}:{obs['day']}:{obs['phase']}:{len(obs['events'])}")
    targets = obs["legal_targets"]
    suspects = {s: rng.random() * 0.2 for s in targets}
    checks = [e for e in obs["events"] if e["kind"] == "check"]
    for check in checks:
        if check["target"] in suspects:
            suspects[check["target"]] += 10 if check["wolf"] else -10
    for event in obs["events"]:
        if event["kind"] == "votes" and direction in {"modeling", "planning"}:
            for s, target in event["ballots"].items():
                s = int(s)
                if s in suspects and target == obs["seat"]:
                    suspects[s] += 0.35
    if obs["role"] == "wolf":
        for s in obs.get("teammates", []):
            if s in suspects:
                suspects[s] -= 20
    target = max(suspects, key=suspects.get) if suspects else None
    if obs["phase"] == "speech":
        if obs["role"] == "seer" and checks:
            c = checks[-1]
            speech = f"我是预言家，查验{c['target'] + 1}号是{'狼人' if c['wolf'] else '好人'}。请结合投票验证我的信息。"
        else:
            templates = {
                "evidence": ("目前没有足够的硬证据。我更关注{n}号后续发言是否与投票一致，请大家说出判断依据。"),
                "modeling": ("我在观察站队关系，暂时重点关注{n}号。相互担保不等于身份确认，建议交叉质询。"),
                "planning": ("要避免分票。建议先核对{n}号的立场，再统一讨论放逐目标，为明天保留可验证的信息。"),
                "persuasion": ("请{n}号明确回答：你最信任谁，为什么？大家先听完整证据，再决定投票，不要只跟票。"),
            }
            template = templates.get(direction)
            if template is None:
                raise KeyError(direction)
            speech = template.format(n=(target or 0) + 1)
        return {"speech": speech}
    if obs["phase"] == "night_witch":
        if obs["can_save"] and obs["victim"] is not None:
            return {"potion": "save"}
        if obs["potions"]["poison"] and obs["day"] > 1:
            if target is not None and suspects.get(target, 0) > 0.4:
                return {"potion": "poison", "target": target}
        return {"potion": "pass"}
    return {"target": target}


def output_limit(kind="PLAYER"):
    name = f"CORSI_WEREWOLF_{kind}_MAX_TOKENS"
    raw = os.environ.get(name, "none").strip().lower()
    if raw in ("none", "null", "unlimited", ""):
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a positive integer") from None
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def model_config():
    required = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "MODEL_NAME")
    if any(not os.environ.get(k) for k in required):
        raise ValueError("Configure OPENAI_API_KEY, OPENAI_BASE_URL and MODEL_NAME on the server")
    return dict(
        api_key=os.environ["OPENAI_API_KEY"],
        base_url=os.environ["OPENAI_BASE_URL"],
        model_name=os.environ["MODEL_NAME"],
        max_tokens=output_limit(),
    )


def jiuwen_resources(root, system, tools=()):
    publish(root / "agent.yaml", {"mode": "agent.work.normal", "tools": list(tools), "skills": []})
    (root / "prompts").mkdir(parents=True, exist_ok=True)
    (root / "prompts/system.md").write_text(system, encoding="utf-8")
    # Target merges this patch with the pinned upstream runtime defaults.
    patch = {
        "memory": {"engine": "none"},
        "task_memory": {"enabled": False},
        "auto_recap": {"enabled": False},
    }
    if tools:
        # Opt-in only for the task's isolated optimization container/workspace.
        patch["permissions"] = {"file_guard": {"enabled": False}}
        # All three authorized file tools are direct; no discovery meta-tool is
        # permitted by the adapter's deliberately narrow allowlist.
        patch["progressive_tool_enabled"] = False
        patch["progressive_tool_optimize"] = False
    publish(root / "config/config.yaml", patch)
    return root


async def native_call(backend, system, prompt, work, timeout):
    # Native runtimes seed many support resources. Keep those on container-local
    # storage, not the slow Windows bind mount; persist the returned audit only.
    with TemporaryDirectory(prefix="werewolf-player-") as temporary:
        return await _native_call(backend, system, prompt, Path(temporary), timeout)


async def _native_call(backend, system, prompt, work, timeout):
    config = model_config()
    work.mkdir(parents=True, exist_ok=True)
    if backend == "liteagent":
        from corsi.harness.liteagent import LiteAgent, materialize_benchmark

        resources = materialize_benchmark(work / "resources", profile="text")
        (resources / "prompts/system.md").write_text(system, encoding="utf-8")
        task = work / "task"
        task.mkdir()
        result = await LiteAgent(
            {
                "source_dir": str(resources),
                "llm": dict(config, model_api="chat_completions"),
                "max_turns": 2,
                "timeout": timeout,
            }
        ).run(prompt, working_dir=task)
        if result.error_message and "cleanup" in result.error_message.lower():
            from corsi.kernel.evaluation.evaluator import ExecutionUncertain

            raise ExecutionUncertain("Mini player cleanup unconfirmed")
        return result.output, {
            "backend": backend,
            "status": result.status,
            "error": result.error_message,
            "usage": result.usage,
            "trace_events": result.trace_events,
        }
    if backend != "jiuwenswarm":
        raise ValueError("Unknown native backend")
    from corsi.harness.jiuwenswarm.runner import JiuwenSwarmAdapter

    root = Path(os.environ.get("CORSI_JIUWEN_BACKEND", "/opt/corsi-backends/jiuwenswarm"))
    resources = jiuwen_resources(work / "resources", system)
    task = work / "task"
    task.mkdir()
    adapter = JiuwenSwarmAdapter(
        config,
        source_dir=root / "sources/jiuwenswarm",
        python_executable=root / "venv/bin/python",
        max_turns=2,
        timeout=timeout,
        run_timeout=timeout,
        preflight_timeout=min(45, timeout),
        allowed_tools=(),
        runs_root=work / "runs",
    )
    answer, steps, usage, error = await adapter.arun_task(resources, prompt, task)
    if error and "cleanup" in error.lower():
        from corsi.kernel.evaluation.evaluator import ExecutionUncertain

        raise ExecutionUncertain("Jiuwen player cleanup unconfirmed")
    return answer, {
        "backend": backend,
        "status": "error" if error else "finished",
        "error": error,
        "usage": asdict(usage),
        "steps": steps,
    }


class Player:
    def __init__(self, lane, product, *, mode="preview", work=None):
        if mode not in {"preview", "native"}:
            raise ValueError("Unknown player mode")
        self.lane, self.product = lane, validate(product)
        self.mode, self.work, self.memory, self.calls = mode, Path(work or "."), {}, 0
        self.conversation = None
        from .context import ContextDelivery

        self.context_delivery = ContextDelivery()

    async def close(self):
        if self.conversation is not None:
            await self.conversation.close()

    async def decide(self, observation, timeout):
        start = time.monotonic()
        self.calls += 1
        if self.mode == "preview":
            return (
                preview_action(observation, self.lane["direction"]),
                {
                    "backend": "deterministic-preview",
                    "assigned_backend": self.lane["backend"],
                    "latency_ms": 0,
                },
                None,
            )
        try:
            async with asyncio.timeout(timeout):
                prepared = dict(observation)
                # Preserve all private check results independently of truncation.
                events = observation["events"]
                prepared["events"] = self.context_delivery.select_events(events, self.product["memory_events"])
                transformed = await transform(
                    self.product,
                    "prepare",
                    {"observation": prepared, "memory": self.memory},
                    timeout=min(10, timeout),
                )
                payload, delivery = self.context_delivery.pack(transformed, observation)
                prompt = (
                    ("首次观察" if delivery["mode"] == "initial" else "本次观察更新")
                    + "\n观察与内部工作记忆：\n"
                    + dumps(payload)
                )
                delivery["prompt_chars"] = len(prompt)
                delivery["full_prompt_chars"] = len(PROTOCOL + "\n观察与内部工作记忆：\n" + dumps(transformed))
                remaining = timeout - (time.monotonic() - start)
                if self.conversation is None:
                    import uuid

                    from .conversation import Conversation

                    self.conversation = Conversation(
                        self.lane["backend"],
                        self.product["system"] + "\n" + PROTOCOL,
                        self.work / ("gameplay-" + uuid.uuid4().hex),
                    )
                answer, audit = await self.conversation.ask(prompt, max(0.1, remaining))
                audit["context_delivery"] = {key: value for key, value in delivery.items() if key not in ("static",)}
                audit["answer"] = answer
                publish(self.work / f"audit-{self.calls:04d}.json", audit)
                if audit["error"]:
                    raise ValueError("native_backend_failed")
                self.context_delivery.commit(delivery)
                repairs = []
                parsed = parse_answer(answer, on_repair=repairs.append)
                self.context_delivery.model_memory = parsed.get("memory")
                if repairs:
                    audit["response_repairs"] = repairs
                result = await transform(
                    self.product,
                    "finish",
                    {"answer": parsed, "memory": self.memory},
                    timeout=min(10, max(0.1, timeout - (time.monotonic() - start))),
                )
                if len(dumps(result.get("memory", {}))) > 16000:
                    raise ValueError("memory_limit")
                self.memory = result.get("memory", {})
                audit["latency_ms"] = round((time.monotonic() - start) * 1000)
                publish(self.work / f"audit-{self.calls:04d}.json", audit)
                return (
                    result.get("action"),
                    {k: v for k, v in audit.items() if k not in {"steps", "trace_events", "answer"}},
                    None,
                )
        except (ValueError, OSError, RuntimeError) as exc:
            # Cleanup uncertainty must stop the run, not become a game fallback.
            from corsi.kernel.evaluation.evaluator import ExecutionUncertain

            if isinstance(exc, ExecutionUncertain):
                raise
            error = "decision_timeout" if isinstance(exc, TimeoutError) else type(exc).__name__
            publish(
                self.work / f"fault-{self.calls:04d}.json",
                {"error": error, "detail": str(exc), "backend": self.lane["backend"]},
            )
            return {}, {"backend": self.lane["backend"], "status": "fallback"}, error
