"""Supervisor-only frozen opponents; the requesting player sees only its own trace."""

import gzip
import json
import os
import stat
import tempfile
import time
import uuid
from pathlib import Path
from threading import Lock

from corsi.contracts.benchmark_tools import ToolResult, ToolSpec
from corsi.kernel.evaluation.evaluator import ExecutionUncertain


class PracticeTool:
    spec = ToolSpec(
        name="practice",
        description=(
            "Test your policy source against frozen opponents. Returns your standing, "
            "sample observations and a private file with the complete trace."
        ),
        input_schema=dict(
            type="object",
            additionalProperties=False,
            required=["source", "seed", "seat", "max_ticks"],
            properties=dict(
                source=dict(type="string"),
                seed=dict(type="integer"),
                seat=dict(type="integer"),
                max_ticks=dict(type="integer"),
            ),
        ),
        output_schema=dict(type="object"),
    )

    @staticmethod
    def invoke(arguments, *, context):
        service = context.state.get("session_service")
        if not isinstance(service, GamePracticeService):
            return ToolResult("error", dict(complete=False, error="private_practice_unavailable"))
        try:
            value = service.invoke(arguments, deadline=context.deadline)
        except ExecutionUncertain:
            return ToolResult("error", dict(complete=False, error="private_practice_cleanup"))
        if not value.get("complete"):
            return ToolResult("error", value)
        trace_name = f"{uuid.uuid4().hex}.trace.json"
        service.publish_private(trace_name, value)
        decisions = value["decisions"]
        # JiuwenSwarm's duplex protocol caps each message at 1 MiB.
        # Keep the model reply small and expose the same full trace as the Python client.
        return ToolResult(
            "ok",
            dict(
                value,
                decisions=decisions[:4],
                decision_count=len(decisions),
                trace_path=str(service.mailbox / trace_name),
            ),
        )


class GamePracticeService:
    roles = ()
    policy_name = "policy.js"
    max_ticks = 1200
    match_timeout = 180
    min_seed = 0
    policy_path = None
    heldout_seeds = (101, 211, 307, 1009)

    def __init__(self, workspace, state, candidate, ctx, config, *, timeout, max_bytes, uid):
        self.workspace, self.state, self.ctx, self.uid = workspace, state, ctx, uid
        self.role = ctx.config["agent_id"]
        forbidden_seeds = json.loads(ctx.config.get("forbidden_practice_seeds", "[]"))
        self.heldout_seeds = tuple(sorted(set(self.heldout_seeds) | set(forbidden_seeds)))
        self.files = (
            candidate.supervisor_files
            if hasattr(candidate, "supervisor_files")
            else {p: candidate.read_bytes(p) for p in candidate.list_paths()}
        )
        self.sources = {
            r: self.files[self.policy_path or f"agents/{r}/{self.policy_name}"].decode() for r in self.roles
        }
        self.mailbox = state / "probe"
        self.mailbox.mkdir(mode=0o700)
        self.mailbox_fd = None
        if os.name == "posix":
            self.mailbox_fd = os.open(
                self.mailbox,
                os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
                mode=0o700,
            )
        self.calls = 0
        self.lock = Lock()
        self.cleanup_failure = None
        outer_deadline = os.environ.get("CORSI_EXECUTION_DEADLINE")
        if outer_deadline is not None:
            timeout = min(timeout, float(outer_deadline) - time.time())
        self.deadline = time.monotonic() + timeout
        self.maximum = config.get("max_calls", 32)
        self.history = Path(config["history_directory"]) / "practice"
        self.history.mkdir(parents=True, exist_ok=True, mode=0o700)

    def instructions(self):
        from corsi.adapters.benchmark.games.tasks import GameBenchmark

        training_seed = GameBenchmark.training_seed(self.ctx.config.get("group_round", 0))
        while training_seed in self.heldout_seeds:
            training_seed += 1000000
        return (
            f"Suggested exploration seed this round: {training_seed}; "
            f"fixed public self-validation seed: {GameBenchmark.self_validation_seed}. "
            f"At most {self.maximum} games per round. Opponents are frozen on the supervisor side. "
            "Only your own observations, actions and outcome are returned. "
            "No opponent source, full replay or other player's log is accessible. "
            "Inspect context/game.json and context/GAME_API.md for the shared testing contract. "
            f"Do not use Validation/Test seeds {self.heldout_seeds}."
        )

    @staticmethod
    def trusted_directories():
        return ()

    def validate_delivery(self, _files):
        with self.lock:
            if self.cleanup_failure is not None:
                raise self.cleanup_failure

    def __call__(self, execution_directory):
        self.validate_delivery(None)
        # Pin the original directory: an Agent cannot redirect a root reader
        # or writer by replacing its writable mailbox with a symlink.
        if self.mailbox_fd is None:
            raise RuntimeError("Private practice requires Linux directory capabilities")
        names = sorted(n for n in os.listdir(self.mailbox_fd) if n.endswith(".request.json"))[:64]
        for name in names:
            response = name.replace(".request.json", ".response.json")
            try:
                os.stat(response, dir_fd=self.mailbox_fd, follow_symlinks=False)
                continue
            except FileNotFoundError:
                pass
            try:
                descriptor = os.open(
                    name,
                    os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
                    mode=0o600,
                    dir_fd=self.mailbox_fd,
                )
                with os.fdopen(descriptor, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    wrong_owner = self.uid is not None and info.st_uid != self.uid
                    if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024 or wrong_owner:
                        raise ValueError("Untrusted private practice request")
                    request = json.loads(stream.read(1024 * 1024 + 1))
            except (ValueError, OSError):
                request = None
            value = self.invoke(request)
            # Requests are single-use. Delete before publishing the response.
            try:
                os.unlink(name, dir_fd=self.mailbox_fd)
            except OSError:
                pass  # An invalid entry such as a directory may not be unlinkable.
            try:
                self.publish_private(response, value)
            except OSError:
                # The worker owns the mailbox and can race response publication.
                continue

    def publish_private(self, name, value):
        temporary = uuid.uuid4().hex + ".response.tmp"
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.mailbox_fd
        )
        try:
            try:
                with os.fdopen(descriptor, "w", closefd=False) as stream:
                    json.dump(value, stream)
                    if self.uid is not None:
                        os.fchown(stream.fileno(), self.uid, self.uid)
            finally:
                os.close(descriptor)
            os.rename(temporary, name, src_dir_fd=self.mailbox_fd, dst_dir_fd=self.mailbox_fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=self.mailbox_fd)
            except FileNotFoundError:
                pass

    def __del__(self):
        descriptor = getattr(self, "mailbox_fd", None)
        if descriptor is not None:
            os.close(descriptor)
            self.mailbox_fd = None

    def invoke(self, request, *, deadline=None):
        deadline = min(self.deadline, deadline) if deadline is not None else self.deadline
        error = dict(complete=False, error="private_practice_unavailable_or_invalid")
        with self.lock:
            if self.cleanup_failure is not None:
                raise self.cleanup_failure
            if time.monotonic() >= deadline:
                return dict(complete=False, error="private_practice_deadline")
            if self.calls >= self.maximum:
                return dict(complete=False, error="private_practice_budget")
            self.calls += 1
            index = self.calls
        try:
            if not isinstance(request, dict) or set(request) != {
                "source",
                "seed",
                "seat",
                "max_ticks",
            }:
                raise ValueError("Unsupported private practice request")
            source, seed, seat, ticks = (request[k] for k in ("source", "seed", "seat", "max_ticks"))
            if not (
                isinstance(source, str)
                and len(source.encode()) <= 1024 * 1024
                and type(seed) is int
                and self.min_seed <= seed < 2**32
                and seed not in self.heldout_seeds
                and type(seat) is int
                and 0 <= seat < len(self.roles)
                and type(ticks) is int
                and 300 <= ticks <= self.max_ticks
            ):
                raise ValueError("Invalid private practice parameters")
            value = self.query(request, deadline=deadline)
            if time.monotonic() >= deadline:
                value = dict(complete=False, error="private_practice_deadline")
        except ExecutionUncertain as exc:
            with self.lock:
                self.cleanup_failure = exc
            raise
        except (ValueError, OSError, RuntimeError, KeyError):
            value = error
        with self.lock:
            self.ctx.record(f"private-practice-{index}", dict(role=self.role, complete=value.get("complete")))
            canonical = self.history / f"{self.ctx.call_id.replace(':', '_')}-{index}.json.gz"
            canonical.write_bytes(gzip.compress(json.dumps(value, separators=(",", ":")).encode(), mtime=0))
        return value

    def query(self, request, *, deadline):
        order = [r for r in self.roles if r != self.role]
        order.insert(request["seat"], self.role)
        with tempfile.TemporaryDirectory(prefix="game-private-opponents-") as temporary:
            root = Path(temporary)
            workspace, output = root / "workspace", root / "output"
            for name, data in self.files.items():
                path = workspace / name
                if not path.resolve().is_relative_to(workspace.resolve()):
                    raise ValueError("Invalid task path")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            policy = workspace / (self.policy_path or f"agents/{self.role}/{self.policy_name}")
            policy.write_text(request["source"], encoding="utf-8")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Practice deadline expired")
            return self.game_type().practice(
                workspace,
                output,
                request["source"],
                self.role,
                request["seed"],
                order,
                request["max_ticks"],
                timeout=min(remaining, self.match_timeout),
            )
