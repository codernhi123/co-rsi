"""Formal Pairwise port for configured tasks and frozen text snapshot paths."""

from pathlib import PurePosixPath

from corsi.adapters.benchmark.configured.benchmark import ConfiguredBenchmark
from corsi.adapters.benchmark.judge.checks import digest, encode
from corsi.adapters.benchmark.judge.client import token_usage
from corsi.adapters.benchmark.judge.comparison import compare_evidence, compare_text
from corsi.substrate.configuration import fields, text
from corsi.substrate.preparation import ScoringContext
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


class ConfiguredPairwiseEvaluator:
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = fields(config, {"timeout": 120, "paths": None, "sources": None}, required=("requirements", "rubric"))
        for key in ("requirements", "rubric"):
            text(value[key], key)
        if (value["paths"] is None) == (value["sources"] is None):
            raise ValueError("Declare exactly one of paths or sources")
        paths = value["paths"]
        if value["sources"] is not None:
            from corsi.adapters.benchmark.judge.evidence import validate_source

            if not isinstance(value["sources"], list) or not value["sources"]:
                raise ValueError("Evidence sources required")
            ids = set()
            paths = []
            for source in value["sources"]:
                if not isinstance(source, dict) or set(source) != {"id", "path", "format", "selector"}:
                    raise ValueError("Source requires id/path/format/selector")
                validate_source(
                    dict(
                        id=source["id"],
                        source="artifact",
                        name=source["path"],
                        format=source["format"],
                        selector=source["selector"],
                        public=False,
                    )
                )
                if source["id"] in ids:
                    raise ValueError("Duplicate evidence ID")
                ids.add(source["id"])
                paths.append(source["path"])
        elif not isinstance(paths, list) or not paths or len(set(paths)) != len(paths):
            raise ValueError("Declare unique snapshot paths")
        for path in paths:
            text(path, "path")
            p = PurePosixPath(path)
            if p.is_absolute() or ".." in p.parts or "\\" in path:
                raise ValueError("Invalid snapshot path")
        from corsi.adapters.benchmark.judge.checks import finite

        if not finite(value["timeout"]) or value["timeout"] <= 0:
            raise ValueError("Positive timeout required")
        return value

    @classmethod
    def from_runtime(cls, config, runtime):
        prepared = runtime["prepared"]
        benchmark_config = runtime["benchmark_config"]
        context = ScoringContext(
            prepared,
            benchmark_config,
            directory=runtime["directory"],
            run_id=runtime["run_id"],
            root_id=runtime["root_id"],
        )
        if prepared["conditions"]["grader_id"] == "hybrid-checks:v1":
            from corsi.substrate.json_io import load_json_strict

            children = load_json_strict(context.read_artifact(prepared["conditions"]["grading"]["prepared"]))
            check_prepared = children["checks"]
            check_context = ScoringContext(
                check_prepared,
                benchmark_config["checks"],
                directory=runtime["directory"],
                run_id=runtime["run_id"],
                root_id=runtime["root_id"],
            )
        else:
            check_prepared, check_context = prepared, context
        bench = ConfiguredBenchmark.create(check_prepared, check_context)
        result = cls(config, context, bench.client, prepared["conditions"])
        result.renderer_image = bench.grading.get("renderer_image")
        return result

    def __init__(self, config, context, client, conditions):
        self.config, self.context, self.client, self.conditions = config, context, client, conditions
        self.renderer_image = None

    def compare(self, parent, candidate, *, context):
        a, b = context.get("parent_gate", {}), context.get("candidate_gate", {})
        if (
            any(
                r.get("split") != "val"
                or r.get("complete") is not True
                or not isinstance(r.get("conditions"), dict)
                or not r["conditions"]
                for r in (a, b)
            )
            or a["conditions"] != b["conditions"]
        ):
            raise ValueError("Pairwise requires complete comparable Validation reports")
        store = SnapshotStore(self.context.directory, FileRules(lambda _: True, "configured-pairwise"), create=False)

        def content(snapshot):
            files = store.load(snapshot).files
            values = {path: files[path].content.decode("utf-8") for path in self.config["paths"]}
            if sum(len(x.encode()) for x in values.values()) > 2_000_000:
                raise ValueError("Comparison text exceeds budget")
            return encode(values)

        derived = []
        if self.config.get("sources") is not None:
            import time

            from corsi.adapters.benchmark.judge.collection import collect_artifacts

            deadline = time.monotonic() + self.config["timeout"]
            specs = [
                dict(
                    id=v["id"],
                    source="artifact",
                    name=v["path"],
                    format=v["format"],
                    selector=v["selector"],
                    public=False,
                )
                for v in self.config["sources"]
            ]

            def gather(snapshot):
                files = store.load(snapshot).files
                evidence, refs = collect_artifacts(
                    specs,
                    lambda spec: files[spec["name"]].content,
                    renderer_image=self.renderer_image,
                    deadline=deadline,
                    archive=self.context.write_artifact,
                )
                derived.extend(refs)
                return evidence

            first, second = gather(parent), gather(candidate)
            report = compare_evidence(
                self.client,
                requirements=self.config["requirements"],
                rubric=self.config["rubric"],
                parent=first,
                candidate=second,
                timeout=max(0.001, deadline - time.monotonic()),
            )
        else:
            first, second = content(parent), content(candidate)
            if first != second and self.client is None:
                raise ValueError("Nonidentical text comparison requires a model")
            report = compare_text(
                self.client,
                requirements=self.config["requirements"],
                rubric=self.config["rubric"],
                parent=first,
                candidate=second,
                timeout=self.config["timeout"],
            )
        report.update(
            parent_snapshot_id=parent,
            candidate_snapshot_id=candidate,
            grading_id=digest(self.conditions),
            attempt_id=context.get("attempt_id"),
            paths=self.config.get("paths"),
            sources=self.config.get("sources"),
            derived_artifacts=derived,
        )
        artifact = self.context.write_artifact(
            f"pairwise/{digest([parent, candidate])}.json", encode(report).encode()
        )
        output = dict(outcome=report["outcome"], report=artifact)
        if self.client is not None:
            output["token_usage"] = token_usage(report["usage"], provider=self.client.provider, model=self.client.model)
        return output
