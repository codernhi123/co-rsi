# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit container and model probes; never called implicitly by preflight."""

import json
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

from corsi.application.doctor import check, nodes

PROBE_TIMEOUT = 30
MODEL_OUTPUT_TOKENS = 16


class ModelProbe:
    @staticmethod
    def request(config):
        from urllib.error import HTTPError
        from urllib.request import HTTPRedirectHandler, Request, build_opener

        class NoRedirect(HTTPRedirectHandler):
            @staticmethod
            def redirect_request(request, fp, code, msg, headers, newurl):
                raise HTTPError(request.full_url, code, "Probe redirects are disabled", headers, fp)

        base_env = config.get("api_base_env") or config.get("base_url_env") or ""
        base = config.get("api_base") or os.environ.get(base_env, "")
        model = config.get("model") or os.environ.get(config.get("model_env", ""), "")
        key = os.environ[config["api_key_env"]]
        if not base or not model:
            raise ValueError("Selected model endpoint or model name is missing")
        from urllib.parse import urlsplit

        parsed = urlsplit(base)
        invalid = "Model endpoint must be an HTTP URL without credentials"
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(invalid)
        if parsed.username or parsed.password:
            raise ValueError(invalid)
        if parsed.query or parsed.fragment:
            raise ValueError(invalid)
        body = json.dumps(
            dict(
                model=model,
                messages=[dict(role="user", content="Reply OK.")],
                max_tokens=MODEL_OUTPUT_TOKENS,
                stream=False,
            )
        ).encode()
        request = Request(
            f"{base.rstrip('/')}/chat/completions",
            data=body,
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        )
        with build_opener(NoRedirect()).open(request, timeout=PROBE_TIMEOUT) as response:
            data = response.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError("Model probe response exceeded limit")
        result = json.loads(data)
        if not isinstance(result.get("choices"), list) or not result["choices"]:
            raise ValueError("Model response lacks choices")
        return dict(requests=1, output_limit=MODEL_OUTPUT_TOKENS)


def model_probe(config, reference, cancelled):
    from corsi.kernel.dispatch.worker import ProcessExecutor, decode
    from corsi.kernel.evaluation.evaluator import ExecutionUncertain

    candidates = {path: item for path, item in nodes(config) if item.get("api_key_env")}
    if reference:
        if reference not in candidates:
            raise ValueError("Model reference must select a configuration path containing api_key_env")
        selected = candidates[reference]
    elif len(candidates) == 1:
        selected = next(iter(candidates.values()))
    else:
        raise ValueError("Select exactly one --model-ref from configured model paths")
    if selected.get("model_api") == "responses":
        raise ValueError("The minimum probe requires a chat_completions-compatible service")
    provider = selected.get("client_provider", "openai").lower()
    if provider not in ("openai", "openai-compatible"):
        raise ValueError("The minimum probe supports only OpenAI-compatible endpoints")
    from corsi.substrate.telemetry.runtime_logging import progress_logger

    progress_logger(__name__, sys.stderr).warning(
        "Model probe may incur charges: one request, at most 16 output tokens, no retries."
    )
    root = Path(tempfile.mkdtemp(prefix="corsi-model-probe-"))
    executor = ProcessExecutor(root)
    try:
        result = executor.execute(
            "model-probe",
            dict(module=__name__, name="ModelProbe"),
            "request",
            [selected],
            timeout=PROBE_TIMEOUT,
            cancelled=cancelled,
        )
        if result.get("cancelled"):
            raise InterruptedError("Model probe cancelled; termination confirmed")
        if result["status"] != "completed":
            raise RuntimeError("Selected model probe failed; no retry was issued")
        return decode(result["value"])
    finally:
        try:
            executor.reconcile()
        except ExecutionUncertain:
            raise ExecutionUncertain(f"Model probe termination unconfirmed; evidence: {root}") from None
        shutil.rmtree(root)


def container_probe(image, cancelled):
    if not image or image.startswith("-"):
        raise ValueError("--deep requires --image naming an existing local image")
    from corsi.substrate.process.command import run_supervised

    name = "corsi-doctor-" + uuid.uuid4().hex
    run_supervised(["docker", "image", "inspect", image], timeout=PROBE_TIMEOUT, cancelled=cancelled)
    from corsi.kernel.evaluation.evaluator import ExecutionUncertain

    try:
        try:
            run_supervised(
                ["docker", "create", "--pull=never", "--name", name, "--network=none", image],
                timeout=PROBE_TIMEOUT,
                cancelled=cancelled,
            )
        except ExecutionUncertain:
            raise
        except BaseException:
            run_supervised(["docker", "rm", "-f", name], timeout=5)
            raise
        run_supervised(["docker", "rm", "-f", name], timeout=5)
    except InterruptedError:
        raise
    except Exception as exc:
        raise ContainerProbeError(name, type(exc).__name__) from exc
    return dict(container=name, deleted=True)


class ContainerProbeError(RuntimeError):
    def __init__(self, name, reason):
        self.container = name
        super().__init__(f"Container probe failed ({reason}); inspect retained container {name}")


def active_probes(config, *, deep, probe_model, image, model_ref, cancelled):
    from corsi.kernel.evaluation.evaluator import ExecutionUncertain

    results = []
    for enabled, identifier, operation in (
        (deep, "container.runtime", lambda: container_probe(image, cancelled)),
        (probe_model, "model.credentials", lambda: model_probe(config or {}, model_ref, cancelled)),
    ):
        if not enabled:
            results.append(check(identifier, "skip", "Active probe not requested", required=False, mode="active"))
            continue
        try:
            if cancelled():
                raise InterruptedError("Probe cancelled before launch")
            evidence = operation()
            results.append(
                check(
                    identifier,
                    "pass",
                    "Explicit probe and cleanup completed",
                    mode="active",
                    evidence=evidence,
                )
            )
        except InterruptedError:
            results.append(
                check(
                    identifier,
                    "skip",
                    "Cancelled after cleanup was confirmed",
                    required=False,
                    mode="active",
                )
            )
        except Exception as exc:
            # Plugin/backend exceptions may contain full client parameters.
            results.append(
                check(
                    identifier,
                    "fail",
                    f"Explicit probe failed ({type(exc).__name__})",
                    mode="active",
                    kind="configuration" if isinstance(exc, ValueError) else "environment",
                    evidence=dict(container=exc.container)
                    if isinstance(exc, ContainerProbeError)
                    else dict(scope_evidence=str(exc))
                    if isinstance(exc, ExecutionUncertain)
                    else {},
                    remediation=str(exc)
                    if isinstance(exc, (ValueError, ContainerProbeError, ExecutionUncertain))
                    else "Inspect the selected service and retained probe resources; do not retry unknown cleanup",
                )
            )
    return results
