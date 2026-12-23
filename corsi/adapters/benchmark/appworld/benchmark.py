# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Freeze AppWorld inputs and independently score task-bound database states."""

import gzip
import io
import sys
import tarfile
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError, Task, execution_spec, metric, prepared_benchmark
from corsi.substrate.configuration import fields, integer, text
from corsi.substrate.json_io import load_json_strict

from .data import VERSION, read, verified_manifest
from .scoring import score_state

GRADER = f"appworld:{VERSION}:interactive-v2"


def bundle(root, names, checksums=None):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name in sorted(names):
            payload = read(root / name)
            if checksums is not None and digest(payload) != checksums.get(name):
                raise ValueError("AppWorld data changed while creating a private bundle")
            entry = tarfile.TarInfo(f"data/{name}")
            entry.size = len(payload)
            entry.mode = 0o600
            archive.addfile(entry, io.BytesIO(payload))
    return gzip.compress(stream.getvalue(), mtime=0)


def scores(report):
    if not isinstance(report, dict) or report.keys() != {"success", "num_tests", "pass_count", "fail_count"}:
        raise ValueError("Invalid AppWorld official report")
    total, passed, failed = (report[key] for key in ("num_tests", "pass_count", "fail_count"))
    if any(not isinstance(n, int) or isinstance(n, bool) or n < 0 for n in (total, passed, failed)) or total == 0:
        raise ValueError("AppWorld report requires nonempty, complete test counts")
    if passed + failed != total or not isinstance(report["success"], bool) or report["success"] != (passed == total):
        raise ValueError("Inconsistent AppWorld official report")
    return dict(task_goal_completion=int(report["success"]), test_pass_rate=passed / total)


class AppWorldBenchmark:
    metering = "none"
    no_model = True
    retry_safe = True
    grading_timeout = 120
    grader_id = GRADER
    metrics = {
        "task_goal_completion": metric("Task goal completion", "Official AppWorld task success", failure_score=0),
        "test_pass_rate": metric("Test pass rate", "Fraction of official assertions passed", failure_score=0),
    }

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        options = fields(
            config,
            {
                "appworld_python": sys.executable,
                "max_interactions": 1000,
                "max_api_calls_per_interaction": 1000,
                "code_timeout": 60,
                "tool_output_chars": 32000,
            },
            required=("manifest",),
        )
        for name in ("max_interactions", "max_api_calls_per_interaction", "code_timeout", "tool_output_chars"):
            integer(options[name], name, 1)
        return dict(
            manifest=str((Path(base_dir) / text(options["manifest"], "manifest")).resolve()),
            appworld_python=str(Path(base_dir) / text(options["appworld_python"], "appworld_python")),
            max_interactions=options["max_interactions"],
            max_api_calls_per_interaction=options["max_api_calls_per_interaction"],
            code_timeout=options["code_timeout"],
            tool_output_chars=options["tool_output_chars"],
        )

    @classmethod
    def input_resources(cls, config):
        return [
            dict(field="manifest", path=config["manifest"], kind="file"),
            dict(field="data", path=str(Path(config["manifest"]).parent / "data"), kind="directory"),
            dict(field="appworld_python", path=config["appworld_python"], kind="file"),
        ]

    @classmethod
    def prepare(cls, config, context):
        manifest, root = verified_manifest(config["manifest"])
        shared_names = [name for name in manifest["files"] if not name.startswith("tasks/")]
        # Hidden grading files never enter the execution environment.
        shared = context.write_bytes("public/appworld/shared.tar.gz", bundle(root, shared_names, manifest["files"]))
        public_refs, private, tasks, environments, ground_truth = [shared], [], [], {}, {}
        for split, members in manifest["members"].items():
            for name in members:
                prefix = f"tasks/{name}/"
                names = [
                    path
                    for path in manifest["files"]
                    if path.startswith(prefix) and not path.startswith(prefix + "ground_truth/")
                ]
                hidden = [path for path in manifest["files"] if path.startswith(prefix + "ground_truth/")]
                if not hidden:
                    raise ValueError("AppWorld official grading files are missing")
                hidden_ref = context.write_bytes(
                    f"private/appworld/{name}.tar.gz", bundle(root, hidden, manifest["files"])
                )
                private.append(hidden_ref)
                ground_truth[name] = hidden_ref
                reference = context.write_bytes(
                    f"public/appworld/{name}.tar.gz", bundle(root, names, manifest["files"])
                )
                public_refs.append(reference)
                raw_spec = read(root / prefix / "specs.json")
                if digest(raw_spec) != manifest["files"][prefix + "specs.json"]:
                    raise ValueError("AppWorld task specification changed")
                spec = load_json_strict(raw_spec)
                instruction = text(spec.get("instruction"), "instruction")
                supervisor = spec.get("supervisor", spec.get("main_user"))
                if not isinstance(supervisor, dict):
                    raise ValueError("AppWorld task requires public supervisor information")
                public = dict(
                    prompt=instruction
                    + "\n\nSupervisor: "
                    + encode(supervisor).decode()
                    + "\nTask time: "
                    + text(spec.get("datetime"), "datetime")
                    + "\nUse appworld_execute to inspect API documentation and operate the apps.",
                )
                identity = digest(
                    encode(
                        dict(
                            public=public,
                            shared=shared["sha256"],
                            task=reference["sha256"],
                            ground_truth=hidden_ref["sha256"],
                        )
                    )
                )
                task = Task(name, identity, split, public, execution_input={"environment": {"bundle": reference}})
                tasks.append(task)
                environments[name] = dict(bundle=reference, content_id=identity, split=split)
        env_options = dict(
            max_interactions=config.get("max_interactions", 1000),
            max_api_calls_per_interaction=config.get("max_api_calls_per_interaction", 1000),
            code_timeout=config.get("code_timeout", 60),
            tool_output_chars=config.get("tool_output_chars", 32000),
        )
        appworld_python = config.get("appworld_python", sys.executable)
        conditions_id = digest(
            encode(
                dict(
                    grader=GRADER,
                    shared=shared,
                    tasks=environments,
                    ground_truth=ground_truth,
                    appworld_python=appworld_python,
                    env_options=env_options,
                )
            )
        )
        env_config = dict(
            shared=shared,
            conditions_id=conditions_id,
            appworld_python=appworld_python,
            **env_options,
        )
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=public_refs,
            private_artifacts=private,
            grader_id=GRADER,
            runtime_id=conditions_id,
            metrics=cls.metrics,
            primary_metric="task_goal_completion",
            execution=dict(
                workspace=dict(
                    kind="interactive_env",
                    provider="corsi.adapters.benchmark.appworld.environment:AppWorldEnvironment",
                    config=env_config,
                ),
                result=dict(kind="env_artifacts", artifact_name="appworld_state"),
                appworld=dict(shared=shared, tasks=environments, conditions_id=conditions_id),
            ),
            grading=dict(
                conditions_id=conditions_id,
                ground_truth=ground_truth,
                appworld_python=appworld_python,
            ),
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared["conditions"]
        if conditions["grader_id"] != GRADER or conditions["metrics"] != cls.metrics:
            raise ValueError("AppWorld grading conditions changed")
        spec = execution_spec(conditions["execution"])
        if spec["workspace"].get("kind") != "interactive_env" or spec["workspace"].get("provider") != (
            "corsi.adapters.benchmark.appworld.environment:AppWorldEnvironment"
        ):
            raise ValueError("AppWorld execution workspace contract changed")
        if spec["result"] != dict(kind="env_artifacts", artifact_name="appworld_state"):
            raise ValueError("AppWorld execution result contract changed")
        execution = conditions["execution"]["appworld"]
        env_config = spec["workspace"].get("config")
        option_keys = (
            "max_interactions",
            "max_api_calls_per_interaction",
            "code_timeout",
            "tool_output_chars",
        )
        expected_keys = {"shared", "conditions_id", "appworld_python", *option_keys}
        if not isinstance(env_config, dict) or set(env_config) != expected_keys:
            raise ValueError("AppWorld execution workspace config fields changed")
        appworld_python = conditions["grading"]["appworld_python"]
        if env_config["shared"] != execution["shared"] or env_config["appworld_python"] != appworld_python:
            raise ValueError("AppWorld execution workspace config changed")
        if env_config["conditions_id"] != execution["conditions_id"]:
            raise ValueError("AppWorld execution workspace identity changed")
        env_options = {name: integer(env_config[name], name, 1) for name in option_keys}
        refs = [execution["shared"], *(item["bundle"] for item in execution["tasks"].values())]
        hidden = conditions["grading"]["ground_truth"]
        if any(ref not in prepared["public_artifacts"] for ref in refs):
            raise ValueError("AppWorld execution resources must be public artifacts")
        if any(ref not in prepared["private_artifacts"] for ref in hidden.values()):
            raise ValueError("AppWorld grading files must be private artifacts")
        identity = digest(
            encode(
                dict(
                    grader=GRADER,
                    shared=execution["shared"],
                    tasks=execution["tasks"],
                    ground_truth=hidden,
                    appworld_python=appworld_python,
                    env_options=env_options,
                )
            )
        )
        if identity != execution["conditions_id"] or identity != conditions["grading"]["conditions_id"]:
            raise ValueError("AppWorld environment identity changed")
        return cls(context, execution, conditions["grading"])

    def __init__(self, context, execution, grading):
        self.context, self.execution, self.grading = context, execution, grading

    def grade(self, task, result, *, timeout):
        try:
            reference = self.execution["tasks"][task.task_id]
            if reference["content_id"] != task.content_id or reference["split"] != task.split:
                raise ValueError("AppWorld grading task identity mismatch")
            expected = dict(task_id=task.task_id, content_id=task.content_id, repetition=task.repetition)
            if result["status"] != "completed" or any(result[k] != v for k, v in expected.items()):
                raise ValueError("AppWorld requires a completed associated execution")
            state = result["result_artifacts"]["appworld_state"]
            self.context.read_execution_artifact(result, "appworld_state")
            identity = dict(snapshot_id=result["snapshot_id"], **expected)
            refs = [self.execution["shared"], reference["bundle"], self.grading["ground_truth"][task.task_id]]
            for ref in refs:
                self.context.read_artifact(ref)

            def local(ref):
                return dict(path=str(self.context.directory / ref["path"]), sha256=ref["sha256"])

            report = score_state(
                self.grading["appworld_python"],
                [local(ref) for ref in refs],
                local(state),
                task.task_id,
                timeout=timeout,
            )
            values = scores(report)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise AdapterError(f"Invalid AppWorld grading evidence: {exc}", fatal=True) from exc
        evidence = dict(identity=identity, conditions_id=self.execution["conditions_id"], state=state, report=report)
        artifact = self.context.write_artifact("appworld-report.json", encode(evidence))
        return dict(scores=values, artifacts=[artifact])
