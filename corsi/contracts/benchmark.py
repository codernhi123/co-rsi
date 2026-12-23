"""Task preparation and scoring contracts for Benchmark implementations."""

import re
from copy import deepcopy
from dataclasses import asdict, dataclass
from math import isfinite
from pathlib import Path, PurePosixPath
from typing import Literal, NotRequired, Protocol, Self, TypedDict, Unpack

from corsi.contracts.external_score import ExternalScoreReceipt

DEFAULT_GRADING_TIMEOUT = 10


@dataclass(frozen=True)
class Task:
    task_id: str
    content_id: str
    split: str
    public_input: dict
    repetition: int = 0
    seed: int | None = None
    execution_input: dict | None = None

    def to_record(self) -> dict:
        """Serialize the task without adding an absent execution input to its identity."""
        record = asdict(self)
        if self.execution_input is None:
            record.pop("execution_input")
        return record


_ARTIFACT_NAME_PATTERN = re.compile(r"[A-Za-z0-9_-]+")


def _validate_workspace_spec(workspace: object) -> dict:
    if workspace in ({"kind": "git"}, {"kind": "sandbox_image"}):
        return dict(workspace)
    if not isinstance(workspace, dict) or workspace.get("kind") != "interactive_env":
        raise ValueError("Unsupported Benchmark execution workspace")
    keys = set(workspace)
    if not ({"kind", "provider"} <= keys <= {"kind", "provider", "config"}):
        raise ValueError("Unsupported Benchmark execution workspace")
    provider = workspace.get("provider")
    if not isinstance(provider, str) or ":" not in provider:
        raise ValueError("Interactive environment requires a 'module:Class' provider reference")
    module_name, attr_name = provider.split(":", 1)
    if not module_name.strip() or not attr_name.strip() or any(ch.isspace() for ch in provider):
        raise ValueError("Interactive environment requires a 'module:Class' provider reference")
    config = workspace.get("config", {})
    if not isinstance(config, dict):
        raise ValueError("Interactive environment config must be a mapping")
    return deepcopy(workspace)


def _validate_result_spec(result: object) -> dict:
    if not isinstance(result, dict):
        raise ValueError("Unsupported Benchmark execution result")
    kind = result.get("kind")
    if kind in ("text", "git_patch", "sandbox_artifacts"):
        if set(result) != {"kind"}:
            raise ValueError("Unsupported Benchmark execution result")
        return dict(result)
    if kind == "env_artifacts":
        artifact_name = result.get("artifact_name")
        if (
            set(result) != {"kind", "artifact_name"}
            or not isinstance(artifact_name, str)
            or not _ARTIFACT_NAME_PATTERN.fullmatch(artifact_name)
        ):
            raise ValueError("Interactive environment result requires a valid artifact_name")
        return dict(result)
    raise ValueError("Unsupported Benchmark execution result")


def execution_spec(conditions: dict) -> dict:
    """Read workspace and result requirements from public execution conditions."""
    if not isinstance(conditions, dict):
        raise ValueError("Benchmark execution conditions require a mapping")
    workspace = _validate_workspace_spec(conditions.get("workspace")) if "workspace" in conditions else None
    result = _validate_result_spec(conditions.get("result", {"kind": "text"}))
    if result["kind"] == "git_patch" and workspace != {"kind": "git"}:
        raise ValueError("A Git patch result requires a Git workspace")
    if (result["kind"] == "sandbox_artifacts") != (workspace == {"kind": "sandbox_image"}):
        raise ValueError("A sandbox image workspace must pair with a sandbox_artifacts result")
    interactive = workspace is not None and workspace.get("kind") == "interactive_env"
    if (result["kind"] == "env_artifacts") != interactive:
        raise ValueError("An interactive_env workspace must pair with an env_artifacts result")
    spec = {"result": result}
    if workspace is not None:
        spec["workspace"] = workspace
    return spec


def _validate_git_execution_input(binding: dict | None) -> dict:
    if not isinstance(binding, dict) or binding.keys() != {"workspace"}:
        raise ValueError("Task requires a Git workspace execution input")
    workspace = binding["workspace"]
    if not isinstance(workspace, dict) or workspace.keys() != {"base_commit", "artifact"}:
        raise ValueError("Invalid Git workspace execution input")
    commit = workspace["base_commit"]
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Git workspace requires a full base commit")
    artifact = workspace["artifact"]
    if (
        not isinstance(artifact, dict)
        or artifact.keys() != {"key", "sha256"}
        or not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in artifact.values())
    ):
        raise ValueError("Invalid Git workspace artifact receipt")
    return workspace


def _validate_sandbox_image_execution_input(binding: dict | None) -> dict:
    if not isinstance(binding, dict) or binding.keys() != {"workspace"}:
        raise ValueError("Task requires a sandbox image workspace execution input")
    workspace = binding["workspace"]
    required = {"image", "working_dir", "resources"}
    if not isinstance(workspace, dict) or not (required <= workspace.keys() <= (required | {"public_bundle"})):
        raise ValueError("Invalid sandbox image workspace execution input")
    image = workspace["image"]
    if not isinstance(image, str) or not image.strip() or "\x00" in image:
        raise ValueError("Sandbox image workspace requires a non-empty image")
    working_dir = workspace["working_dir"]
    if not isinstance(working_dir, str) or not working_dir or "\x00" in working_dir:
        raise ValueError("Sandbox image workspace requires an absolute POSIX working_dir")
    posix = PurePosixPath(working_dir)
    if not posix.is_absolute() or ".." in posix.parts:
        raise ValueError("Sandbox image workspace working_dir must be a canonical absolute POSIX path")
    resources = workspace["resources"]
    if not isinstance(resources, dict) or resources.keys() != {"cpu_cores", "memory_mb", "isolation_level"}:
        raise ValueError("Invalid sandbox image workspace resources")
    cpu_cores = resources["cpu_cores"]
    memory_mb = resources["memory_mb"]
    isolation_level = resources["isolation_level"]
    if type(cpu_cores) is not int or cpu_cores < 1:
        raise ValueError("Sandbox image workspace cpu_cores must be a positive integer")
    if type(memory_mb) is not int or memory_mb < 128:
        raise ValueError("Sandbox image workspace memory_mb must be an integer >= 128")
    if isolation_level not in ("os_light", "runc", "runsc", "microvm"):
        raise ValueError("Invalid sandbox image workspace isolation_level")
    public_bundle = workspace.get("public_bundle")
    if public_bundle is not None:
        if not isinstance(public_bundle, dict) or public_bundle.keys() != {"path", "sha256"}:
            raise ValueError("Invalid sandbox image public_bundle artifact reference")
        bundle_path = public_bundle.get("path")
        bundle_sha = public_bundle.get("sha256")
        if not isinstance(bundle_path, str) or not bundle_path.startswith("preparation/public/"):
            raise ValueError("Invalid sandbox image public_bundle artifact reference")
        if not isinstance(bundle_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", bundle_sha):
            raise ValueError("Invalid sandbox image public_bundle artifact reference")
    return workspace


def _validate_interactive_env_execution_input(binding: dict | None) -> dict:
    if not isinstance(binding, dict) or binding.keys() != {"environment"}:
        raise ValueError("Task requires an interactive_env execution input")
    env_input = binding["environment"]
    if not isinstance(env_input, dict):
        raise ValueError("Invalid interactive_env execution input")
    return env_input


def validate_execution_input(spec: dict, binding: dict | None) -> dict | None:
    """Validate the task's execution workspace receipt and return its workspace descriptor."""
    if "workspace" not in spec:
        if binding is not None:
            raise ValueError("Task execution input requires a declared workspace")
        return None
    kind = spec["workspace"].get("kind")
    if kind == "git":
        return _validate_git_execution_input(binding)
    if kind == "sandbox_image":
        return _validate_sandbox_image_execution_input(binding)
    if kind == "interactive_env":
        return _validate_interactive_env_execution_input(binding)
    raise ValueError("Unsupported Benchmark execution workspace")


class AdapterError(Exception):
    """Classify an explicit adapter failure, optionally carrying evidence."""

    def __init__(self, reason, *, retryable=False, fatal=False, cancelled=False, wait=0, facts=None):
        super().__init__(reason)
        self.retryable = retryable
        self.fatal = fatal
        self.cancelled = cancelled
        self.wait = wait
        self.facts = deepcopy(facts) if facts is not None else {}


class ArtifactRef(TypedDict):
    path: str
    sha256: str


class MetricDefinition(TypedDict):
    label: str
    description: str
    unit: str
    direction: Literal["maximize", "minimize"]
    aggregation: Literal["mean", "min", "max"]
    failure_score: float
    source: Literal["benchmark", "observed_execution_tokens"]
    format: NotRequired[Literal["number", "percent", "integer"]]
    visibility: NotRequired[Literal["summary", "detail"]]
    zero_is_failure: NotRequired[bool]


class GradingMetering(TypedDict):
    mode: Literal["external", "gateway", "none"]
    no_model: bool


class BenchmarkConditions(TypedDict):
    grader_id: str
    runtime_id: str
    primary_metric: str
    metrics: dict[str, MetricDefinition]
    execution: dict
    grading: dict
    grading_metering: NotRequired[GradingMetering]


class PreparedBenchmark(TypedDict):
    schema_version: Literal[2]
    tasks: list[dict]
    public_artifacts: list[ArtifactRef]
    private_artifacts: list[ArtifactRef]
    conditions: BenchmarkConditions


class TargetResult(TypedDict):
    status: Literal["completed", "failed"]
    output: object
    elapsed: float
    artifacts: NotRequired[list[ArtifactRef]]
    score_receipt: NotRequired[ExternalScoreReceipt]
    token_usage: NotRequired[dict]
    answer: NotRequired[str]
    result_artifacts: NotRequired[dict[str, ArtifactRef]]


class ExecutionResult(TypedDict):
    snapshot_id: str
    task_id: str
    content_id: str
    repetition: int
    status: Literal["completed", "failed"]
    elapsed: float
    payload: object
    artifacts: list[ArtifactRef]
    answer: NotRequired[str]
    result_artifacts: NotRequired[dict[str, ArtifactRef]]
    score_receipt: NotRequired[ExternalScoreReceipt]


class TargetBrokerRequirements(TypedDict):
    """Optional result of a Target class's broker_requirements(config) hook."""

    container_image: str
    gateway_binding: str
    max_calls: int
    capabilities: NotRequired[list[str]]
    model_env: NotRequired[str]
    api_key_env: NotRequired[str]
    base_url_env: NotRequired[str]
    container_resources: NotRequired[dict]
    model_request_timeout: NotRequired[float]
    model_roles: NotRequired[dict]
    execution_artifacts: NotRequired[dict[str, bool]]
    max_artifact_bytes: NotRequired[int]


class TaskScore(TypedDict):
    """A grader may publish Train execution summaries in public_feedback["execution_artifacts"]."""

    scores: dict[str, float]
    artifacts: list[ArtifactRef]
    public_feedback: NotRequired[dict]
    token_usage: NotRequired[dict]


class BenchmarkPreparationContext(Protocol):
    run_id: str
    execution_id: str
    deadline: float | None

    def write_json(self, path: str, value: object) -> ArtifactRef:
        """Store a JSON value under the public or private preparation namespace."""
        ...

    def write_bytes(self, path: str, value: bytes) -> ArtifactRef:
        """Store bytes under the public or private preparation namespace."""
        ...


class BenchmarkContext(Protocol):
    config: dict
    directory: Path
    run_id: str
    root_id: str
    dispatch: dict | None

    def read_artifact(self, reference: ArtifactRef) -> bytes:
        """Read a declared preparation artifact and verify its digest."""
        ...

    def read_execution_artifact(self, result: ExecutionResult, name: str) -> bytes:
        """Read and verify one named output from the associated Target execution."""
        ...

    def write_artifact(self, path: str, value: bytes) -> ArtifactRef:
        """Store grading evidence for the active managed call."""
        ...


class Benchmark(Protocol):
    def grade(self, task: Task, result: ExecutionResult, *, timeout: float) -> TaskScore:
        """Score one associated execution. Explicit public feedback must be safe to disclose."""
        ...

    @classmethod
    def resolve_config(cls, config: dict, *, base_dir: Path) -> dict:
        """Validate configuration and resolve paths relative to the recipe."""
        ...

    @classmethod
    def prepare(cls, config: dict, context: BenchmarkPreparationContext) -> PreparedBenchmark:
        """Prepare immutable tasks and declare public and private artifacts."""
        ...

    @classmethod
    def create(cls, prepared: PreparedBenchmark, context: BenchmarkContext) -> Self:
        """Create a runtime instance from verified preparation and frozen configuration."""
        ...


class _MetricPresentation(TypedDict, total=False):
    format: str


def metric(
    label,
    description,
    *,
    failure_score,
    unit="fraction",
    direction="maximize",
    aggregation="mean",
    source="benchmark",
    visibility="summary",
    **presentation: Unpack[_MetricPresentation],
):
    display_format = presentation.pop("format", "percent")
    if presentation:
        key = next(iter(presentation))
        raise TypeError(f"metric() got an unexpected keyword argument {key!r}")
    return dict(
        label=label,
        description=description,
        unit=unit,
        direction=direction,
        aggregation=aggregation,
        failure_score=failure_score,
        source=source,
        format=display_format,
        visibility=visibility,
    )


def accuracy(label="Accuracy"):
    return metric(label, "Fraction of correct answers", failure_score=0)


def exact_match():
    return metric("EM", "Exact match under the declared answer normalization", failure_score=0)


def f1():
    return metric("F1", "Answer token overlap F1", failure_score=0)


def observed_tokens():
    return metric(
        "Observed tokens",
        "Known input and output tokens",
        failure_score=0,
        unit="token",
        direction="minimize",
        source="observed_execution_tokens",
        format="number",
        visibility="detail",
    )


def prepared_benchmark(
    *,
    tasks,
    public_artifacts,
    private_artifacts,
    grader_id,
    runtime_id,
    metrics,
    failure_scores=None,
    execution,
    grading,
    primary_metric=None,
):
    """Assemble a JSON preparation from tasks and explicit metric declarations."""
    definitions = {}
    for name, definition in metrics.items():
        named = metric(
            name,
            name,
            failure_score=0,
            format="percent" if definition.get("unit") == "fraction" else "number",
        )
        if failure_scores is not None:
            named["failure_score"] = failure_scores[name]
        elif "failure_score" not in definition and definition.get("zero_is_failure") is not True:
            raise ValueError(f"Metric {name} requires an explicit failure_score")
        definitions[name] = {**named, **definition}
    return dict(
        schema_version=2,
        tasks=[item.to_record() if isinstance(item, Task) else deepcopy(item) for item in tasks],
        public_artifacts=deepcopy(public_artifacts),
        private_artifacts=deepcopy(private_artifacts),
        conditions=dict(
            grader_id=grader_id,
            runtime_id=runtime_id,
            metrics=definitions,
            primary_metric=primary_metric if primary_metric is not None else next(iter(definitions)),
            execution=deepcopy(execution),
            grading=deepcopy(grading),
        ),
    )


def validate_metrics(metrics: dict[str, MetricDefinition]) -> None:
    if not isinstance(metrics, dict) or not metrics:
        raise ValueError("Expected nonempty metric declarations")
    for name, definition in metrics.items():
        invalid = f"Invalid metric declaration: {name}"
        if not isinstance(name, str) or not name.strip() or not isinstance(definition, dict):
            raise ValueError(invalid)
        if set(definition) - MetricDefinition.__annotations__.keys():
            raise ValueError(invalid)
        if not all(
            isinstance(definition.get(key), str) and definition[key].strip() for key in ("unit", "label", "description")
        ):
            raise ValueError(invalid)
        failure = definition.get("failure_score")
        if (
            definition.get("direction") not in ("minimize", "maximize")
            or definition.get("aggregation") not in ("mean", "min", "max")
            or definition.get("source") not in ("benchmark", "observed_execution_tokens")
        ):
            raise ValueError(invalid)
        if definition.get("format", "number") not in ("number", "percent", "integer") or definition.get(
            "visibility", "detail"
        ) not in ("summary", "detail"):
            raise ValueError(invalid)
        zero_is_failure = definition.get("zero_is_failure", False)
        if zero_is_failure is not True and zero_is_failure is not False:
            raise ValueError(invalid)
        if type(failure) not in (float, int) or not isfinite(failure):
            raise ValueError(invalid)


def aggregate_scores(metrics: dict[str, MetricDefinition], scores: list[dict]) -> dict[str, float]:
    """Aggregate all planned item scores, including explicitly scored failures."""
    if not scores:
        return {}
    result = {}
    for name, definition in metrics.items():
        values = [row[name] for row in scores]
        rule = definition["aggregation"]
        if rule == "mean":
            result[name] = sum(values) / len(values)
        else:
            result[name] = (min if rule == "min" else max)(values)
    return result
