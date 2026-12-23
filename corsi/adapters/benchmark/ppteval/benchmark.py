"""PPT-Eval official rubric adapter; preserve upstream scores and identities."""

import hashlib
import json
import os
import tempfile
import time
import zipfile
from pathlib import Path

from corsi.adapters.benchmark.judge.checks import digest, encode, finite
from corsi.adapters.benchmark.judge.identity import implementation_identity
from corsi.adapters.benchmark.judge.render import image_identity, render_pptx
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields, text
from corsi.substrate.process.command import run, run_supervised
from corsi.substrate.process.supervision import ExecutionUncertain


def source_identity(source):
    root = Path(source)
    manifest = json.loads((root / "SOURCE.json").read_text())
    if manifest["repository"] != "https://github.com/microsoft/ppteval":
        raise ValueError("Official source manifest required")
    for relative, expected in manifest["files"].items():
        path = root / relative
        if (
            not path.resolve().is_relative_to(root.resolve())
            or hashlib.sha256(path.read_bytes()).hexdigest() != expected
        ):
            raise ValueError("Upstream source changed")
    return manifest


def runtime_identity(python):
    result = run([python, "-I", str(Path(__file__).with_name("runner.py")), "identity"], timeout=20)
    if result["timed_out"] or result["code"]:
        raise ValueError("PPT-Eval runtime unavailable")
    identity = json.loads(result["stdout"])
    if identity["packages"].get("ai-rubric") != "0.2.5":
        raise ValueError("Expected ai-rubric==0.2.5")
    return identity


def usage_receipt(calls):
    incoming = outgoing = 0
    complete = True
    for call in calls:
        raw = call.get("usage") or {}
        for key in ("prompt_tokens", "completion_tokens"):
            if not (isinstance(raw.get(key), int) and not isinstance(raw.get(key), bool)) or raw[key] < 0:
                complete = False
        incoming += (
            raw.get("prompt_tokens", 0)
            if (isinstance(raw.get("prompt_tokens"), int) and not isinstance(raw.get("prompt_tokens"), bool))
            and raw["prompt_tokens"] >= 0
            else 0
        )
        outgoing += (
            raw.get("completion_tokens", 0)
            if (isinstance(raw.get("completion_tokens"), int) and not isinstance(raw.get("completion_tokens"), bool))
            and raw["completion_tokens"] >= 0
            else 0
        )
        complete &= call.get("complete") is True and "error_type" not in call
    return dict(
        provider="litellm",
        model=calls[0]["model"] if calls else "none",
        usage=dict(input_tokens=incoming, output_tokens=outgoing),
        complete=complete,
        call_count=len(calls),
        granularity="aggregate",
    )


class PPTEvalBenchmark:
    metering = "external"
    retry_safe = False
    grading_timeout = 300
    grader_id = "ppt-eval:official:v1"
    descriptions = [
        ("official_score", "Unmodified upstream rubric score"),
        ("official_success", "Upstream score exactly one"),
    ]
    metrics = {k: metric(k, d, failure_score=0) for k, d in descriptions}

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        c = fields(
            config,
            {"split": "val", "file_overrides": {}, "dataset_kind": "official", "model": None},
            required=("source", "python", "task_ids", "renderer_image"),
        )
        for k in ("source", "python"):
            c[k] = os.path.abspath(Path(base_dir) / text(c[k], k))
        ids = c["task_ids"]
        if not isinstance(ids, list) or not ids:
            raise ValueError("Explicit unique task IDs required")
        if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
            raise ValueError("Explicit unique task IDs required")
        if c["split"] not in {"train", "val", "test"} or c["dataset_kind"] not in {"official", "fixture"}:
            raise ValueError("Invalid evaluation split/kind")
        if not isinstance(c["file_overrides"], dict) or set(c["file_overrides"]) - set(ids):
            raise ValueError("Invalid file overrides")
        c["file_overrides"] = {
            k: str((Path(base_dir) / text(v, "file override")).resolve()) for k, v in c["file_overrides"].items()
        }
        if c["file_overrides"] and c["dataset_kind"] != "fixture":
            raise ValueError("Substitute files must be labeled fixture")
        if c["model"] is not None:
            if (
                not isinstance(c["model"], dict)
                or set(c["model"]) != {"name", "base_url_env", "api_key_env"}
                or any(not isinstance(v, str) or not v for v in c["model"].values())
            ):
                raise ValueError("Explicit model and credential environment names required")
        return c

    @classmethod
    def input_resources(cls, c):
        return [dict(field="source", path=c["source"], kind="directory")] + [
            dict(field="file_overrides." + k, path=v, kind="file") for k, v in c["file_overrides"].items()
        ]

    @classmethod
    def prepare(cls, c, context):
        source = source_identity(c["source"])
        runtime = runtime_identity(c["python"])
        root = Path(c["source"])
        registry = json.loads((root / "task_registry/tasks.json").read_text())
        records = {}
        tasks = []
        public = []
        private = []
        for task_id in c["task_ids"]:
            row = registry[task_id]
            if row["rubric_path"] not in source["files"]:
                raise ValueError("Selected rubric not pinned")
            rubric = (root / row["rubric_path"]).read_bytes()
            original = Path(c["file_overrides"].get(task_id, root / row["file_path"])).read_bytes()
            if len(original) > 20_000_000 or not original.startswith(b"PK"):
                raise ValueError("Bounded PPTX required")
            if (b"vlm_call" in rubric or b"llm_call" in rubric) and c["model"] is None:
                raise ValueError("Visual rubric requires configured model")
            key = digest(task_id)
            oref = context.write_bytes(f"public/ppt-eval/{key}.pptx", original)
            rref = context.write_bytes(f"private/ppt-eval/{key}.json", rubric)
            public.append(oref)
            private.append(rref)
            inp = dict(prompt=row["goal"], original_pptx=oref, result_artifact="pptx", dataset_kind=c["dataset_kind"])
            task = Task(task_id, digest(inp), c["split"], inp)
            tasks.append(task.to_record())
            records[task_id] = dict(
                content_id=task.content_id, split=c["split"], original=oref, rubric=rref, visual=b"vlm_call" in rubric
            )
        records_ref = context.write_json("private/ppt-eval/tasks.json", records)
        private.append(records_ref)
        model = c["model"]
        if model:
            endpoint = os.environ.get(model["base_url_env"], "").rstrip("/")
            if not endpoint:
                raise ValueError("Model endpoint missing")
            model = dict(model, endpoint=endpoint)
        grading = dict(
            config=c,
            source=source,
            runtime=runtime,
            records=records_ref,
            model=model,
            renderer=image_identity(c["renderer_image"]),
            implementation=implementation_identity(
                __file__, Path(__file__).with_name("runner.py"), Path(__file__).with_name("launcher.py")
            ),
        )
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=public,
            private_artifacts=private,
            grader_id=cls.grader_id,
            runtime_id=digest(grading),
            metrics=cls.metrics,
            primary_metric="official_score",
            execution={},
            grading=grading,
        )

    @classmethod
    def create(cls, p, context):
        cond = p["conditions"]
        g = cond["grading"]
        c = g["config"]
        checks = dict(
            grader=cond["grader_id"] == cls.grader_id,
            runtime_id=cond["runtime_id"] == digest(g),
            metrics=cond["metrics"] == cls.metrics,
            implementation=g["implementation"]
            == implementation_identity(
                __file__, Path(__file__).with_name("runner.py"), Path(__file__).with_name("launcher.py")
            ),
            source=g["source"] == source_identity(c["source"]),
            runtime=g["runtime"] == runtime_identity(c["python"]),
        )
        if not all(checks.values()):
            raise ValueError("PPT-Eval evaluation identity changed: " + ",".join(k for k, v in checks.items() if not v))
        if g["model"] and os.environ.get(g["model"]["base_url_env"], "").rstrip("/") != g["model"]["endpoint"]:
            raise ValueError("Model endpoint changed")
        return cls(context, g)

    def __init__(self, context, grading):
        self.context, self.grading = context, grading

    def grade(self, task, result, *, timeout):
        deadline = time.monotonic() + timeout
        g = self.grading
        refs = []
        raw = {}
        model = g["model"]
        try:
            records = json.loads(self.context.read_artifact(g["records"]))
            row = records[task.task_id]
            if (row["content_id"], row["split"]) != (task.content_id, task.split) or tuple(
                result.get(k) for k in ("task_id", "content_id", "repetition")
            ) != (task.task_id, task.content_id, task.repetition):
                raise ValueError("PPT-Eval task identity mismatch")
            if result.get("status") != "completed":
                raise ValueError("Completed artifact required")
            original = self.context.read_artifact(row["original"])
            candidate = self.context.read_execution_artifact(result, "pptx")
            rubric = self.context.read_artifact(row["rubric"])
            if len(candidate) > 20_000_000 or not candidate.startswith(b"PK"):
                raise ValueError("Bounded PPTX candidate required")
            with tempfile.TemporaryDirectory(prefix="corsi-ppteval-") as folder:
                work = Path(folder)
                (work / "original.pptx").write_bytes(original)
                (work / "candidate.pptx").write_bytes(candidate)
                (work / "rubric.json").write_bytes(rubric)
                if row["visual"]:
                    for name, data in [("original", original), ("candidate", candidate)]:

                        def archive(path, content, name=name):
                            ref = self.context.write_artifact(f"ppt-eval/{name}/{path}", content)
                            refs.append(ref)
                            return ref

                        rendered = render_pptx(
                            data, image=g["renderer"], timeout=deadline - time.monotonic(), archive=archive
                        )
                        with zipfile.ZipFile(work / (name + ".zip"), "w") as z:
                            for n, page in rendered["pages"].items():
                                z.writestr(f"Slide{n}.png", page["data"])
                request = dict(
                    source=g["config"]["source"],
                    original=str(work / "original.pptx"),
                    candidate=str(work / "candidate.pptx"),
                    rubric=str(work / "rubric.json"),
                    output=str(work / "output.json"),
                    model=model["name"] if model else "openai/not-used",
                    model_timeout=max(1, deadline - time.monotonic() - 2),
                )
                (work / "request.json").write_text(json.dumps(request))
                # Credentials remain environment-only, never serialized into evidence.
                command = ["env", "-u", "CLIENT_ID"]
                # Runtime reads standardized environment names; non-default names are forwarded by a private launcher.
                command += [
                    g["config"]["python"],
                    "-I",
                    str(Path(__file__).with_name("launcher.py")),
                    str(work / "request.json"),
                    model["api_key_env"] if model else "",
                    model["base_url_env"] if model else "",
                ]
                try:
                    run_supervised(command, timeout=max(0.01, deadline - time.monotonic()))
                finally:
                    if (work / "output.json").exists():
                        serialized = (work / "output.json").read_text()
                        secret = os.environ.get(model["api_key_env"], "") if model else ""
                        if secret:
                            serialized = serialized.replace(secret, "[REDACTED]")
                        raw = json.loads(serialized)
            if raw.get("status") != "ok" or not finite(raw.get("score")) or not 0 <= raw["score"] <= 1:
                raise ValueError("Official evaluation failed")
        except ExecutionUncertain:
            raise
        except (ValueError, KeyError, OSError, RuntimeError) as exc:
            receipt = usage_receipt(raw.get("calls", []))
            receipt["complete"] = False
            failure = dict(status="error", error_type=type(exc).__name__, official=raw)
            refs.append(self.context.write_artifact("ppt-eval/failure.json", encode(failure).encode()))
            raise AdapterError(
                "PPT-Eval verification unavailable", fatal=True, facts=dict(artifacts=refs, token_usage=receipt)
            ) from exc
        report = dict(
            schema="judge.ppt-eval.v1",
            task_id=task.task_id,
            dataset_kind=g["config"]["dataset_kind"],
            grading_id=digest(g),
            original_sha256=hashlib.sha256(original).hexdigest(),
            candidate_sha256=hashlib.sha256(candidate).hexdigest(),
            official=raw,
        )
        refs.append(self.context.write_artifact("ppt-eval/report.json", encode(report).encode()))
        output = dict(
            scores=dict(official_score=raw["score"], official_success=float(raw["score"] == 1)),
            artifacts=refs,
            token_usage=usage_receipt(raw["calls"]),
        )
        if task.split == "train":
            output["public_feedback"] = dict(score=raw["score"], checks=raw["nodes"])
        return output
