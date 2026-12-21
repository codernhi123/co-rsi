# coding: utf-8
"""CO-RSI Target：为每道题启动一个 Java 版 DeepAgent 进程并取回答案。

Target 继承 ``SnapshotTarget``：框架负责把候选快照物化成临时目录，本类只负责
执行 ``java -jar deep-agent-rsi`` 并把 answer 交回 Benchmark 评分。
"""

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from corsi.adapters.targets.base import SnapshotTarget
from corsi.contracts.benchmark import AdapterError
from corsi.substrate.configuration import fields, integer, number, text
from corsi.substrate.json_io import load_json_strict

PROMPT_PATH = "prompts/system.md"


class Target(SnapshotTarget):
    """执行候选快照：一道题一次 Java 进程。"""

    execution_timeout = 300
    retry_safe = False
    allow_failure_scores = True
    requires_usage = False
    metering = "external"

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config,
            {"java": "java", "jvm_args": [], "grace_seconds": 30, "timeout_seconds": None},
            ("jar",),
        )
        text(result["java"], "java")
        text(result["jar"], "jar")
        jar = Path(result["jar"])
        result["jar"] = str(jar if jar.is_absolute() else (Path(base_dir) / jar).resolve())
        if not isinstance(result["jvm_args"], list) or any(
            not isinstance(item, str) for item in result["jvm_args"]
        ):
            raise ValueError("jvm_args must be a list of strings")
        number(result["grace_seconds"], "grace_seconds", inclusive=True)
        if result["timeout_seconds"] is not None:
            integer(result["timeout_seconds"], "timeout_seconds", 1)
        return result

    def run_candidate(self, candidate, snapshot_id, task, *, timeout):
        started = time.perf_counter()
        prompt = task.public_input.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise AdapterError("Task prompt must be non-empty text", fatal=True)
        candidate = Path(candidate)
        if not (candidate / PROMPT_PATH).is_file():
            raise AdapterError(f"Candidate is missing {PROMPT_PATH}", fatal=True)

        budget = int(self.config["timeout_seconds"] or min(timeout, self.execution_timeout))
        budget = max(20, budget)
        with tempfile.TemporaryDirectory(prefix="deepagent-java-") as work:
            work = Path(work)
            query_file = work / "query.txt"
            query_file.write_text(prompt, encoding="utf-8")
            result_file = work / "result.json"
            command = [
                self.config["java"],
                *self.config["jvm_args"],
                "-jar",
                self.config["jar"],
                "--resources",
                str(candidate),
                "--query-file",
                str(query_file),
                "--out",
                str(result_file),
                "--timeout-seconds",
                str(budget),
            ]
            completed = self._run(command, work, budget)
            payload = self._payload(result_file, completed)

        answer = payload.get("answer")
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        error = payload.get("error")
        ok = completed.returncode == 0 and isinstance(answer, str) and not error
        evidence = dict(
            snapshot_id=snapshot_id,
            task_id=task.task_id,
            content_id=task.content_id,
            repetition=task.repetition,
            task_prompt=prompt,
            answer=answer if isinstance(answer, str) else "",
            trace=payload.get("trace") if isinstance(payload.get("trace"), list) else [],
            usage=dict(
                prompt_tokens=_count(usage.get("prompt_tokens")),
                completion_tokens=_count(usage.get("completion_tokens")),
                total_tokens=_count(usage.get("total_tokens")),
            ),
            model=payload.get("model"),
            iterations=payload.get("iterations"),
            elapsed_ms=payload.get("elapsed_ms"),
            error=error
            or (None if completed.returncode == 0 else f"java exit {completed.returncode}"),
            stderr=(completed.stderr or "")[-2000:],
        )
        return dict(
            status="completed" if ok else "failed",
            output=evidence,
            answer=evidence["answer"],
            artifacts=[],
            usage=dict(
                input_tokens=evidence["usage"]["prompt_tokens"],
                output_tokens=evidence["usage"]["completion_tokens"],
            ),
            token_usage=dict(
                provider="openai-compatible",
                model=str(payload.get("model") or ""),
                complete=bool(
                    evidence["usage"]["prompt_tokens"] or evidence["usage"]["completion_tokens"]
                ),
                granularity="aggregate",
                call_count=payload.get("iterations")
                if isinstance(payload.get("iterations"), int)
                else None,
                usage=dict(
                    input_tokens=evidence["usage"]["prompt_tokens"],
                    output_tokens=evidence["usage"]["completion_tokens"],
                ),
            ),
            elapsed=time.perf_counter() - started,
        )

    def _run(self, command, work, budget):
        env = dict(os.environ, PYTHONUTF8="1")
        try:
            return subprocess.run(
                command,
                cwd=work,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=budget + float(self.config["grace_seconds"]),
                check=False,
            )
        except FileNotFoundError as exc:
            raise AdapterError(f"Java 可执行文件不存在: {self.config['java']}", fatal=True) from exc
        except subprocess.TimeoutExpired as exc:
            return subprocess.CompletedProcess(
                command,
                4,
                stdout=_decode_output(exc.stdout),
                stderr="java process timeout",
            )

    def _payload(self, result_file, completed):
        if result_file.is_file():
            try:
                payload = load_json_strict(result_file.read_text(encoding="utf-8"))
            except ValueError as exc:
                return {"error": f"Java 结果文件无法解析: {exc}", "answer": ""}
            if isinstance(payload, dict):
                return payload
            return {"error": "Java 结果文件格式无效", "answer": ""}
        payload = _parse_json_output(completed.stdout)
        if payload is not None:
            return payload
        detail = (completed.stderr or "").strip()
        if detail:
            detail = detail[-500:]
        message = "Java 进程未产出结果 JSON"
        if detail:
            message += ": " + detail
        return {"error": message, "answer": ""}


def _decode_output(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def _parse_json_output(stdout):
    text = _decode_output(stdout).strip()
    if not text:
        return None
    decoder = json.JSONDecoder()
    offset = 0
    candidates = []
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith("{"):
            candidates.append(offset + len(line) - len(stripped))
        offset += len(line)
    for start in candidates:
        try:
            value, end = decoder.raw_decode(text[start:])
        except ValueError:
            continue
        if isinstance(value, dict) and not text[start + end:].strip():
            return value
    return None


def _count(value):
    return int(value) if isinstance(value, (int, float)) and value >= 0 else 0
