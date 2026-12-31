"""A game owns physics; this adapter owns bounded execution and replay identity."""

import asyncio
import gzip
import hashlib
import json
import os
import shutil
import time
import uuid
from abc import ABC, abstractmethod
from pathlib import Path

from corsi.substrate.process.node_runtime import game_environment
from corsi.substrate.process.supervision import ProcessRun
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


class Game(ABC):
    """Implement prepare/finish for a game, retaining its own rules and scoring.

    prepare returns (argv, JSON request). finish validates terminal identity and
    returns the task output. Engine failure or unconfirmed cleanup raises.
    """

    game_id = None
    execution_timeout = 180
    output_limit = 32 * 1024 * 1024

    viewer_path = None

    @staticmethod
    def execution_environment():
        """Default policies have no model credentials or host runtime access."""
        return execution_environment()

    @staticmethod
    def working_directory(workspace, evidence):
        return evidence

    @staticmethod
    def requires_managed_model_calls(rules):
        return False

    @staticmethod
    def world_seed(public_input):
        return world_seed(public_input)

    def describe(self, workspace):
        return describe(workspace, self.game_id)

    @staticmethod
    def player_labels(workspace, descriptor):
        return player_labels(workspace, descriptor)

    @abstractmethod
    def prepare(self, workspace, evidence, public_input, rules):
        raise NotImplementedError

    @abstractmethod
    def finish(self, raw, request, evidence):
        raise NotImplementedError

    @staticmethod
    def capture(public_input):
        return capture_mode(public_input)

    @staticmethod
    def viewer():
        return default_viewer()

    def run(self, workspace, evidence, public_input, rules, *, timeout=None, policy_override=None):
        limit = self.execution_timeout if timeout is None else min(timeout, self.execution_timeout)
        return run_match(
            workspace,
            evidence,
            public_input,
            rules,
            game_id=self.game_id,
            prepare=self.prepare,
            finish=self.finish,
            timeout=limit,
            env=self.execution_environment(),
            cwd=self.working_directory(workspace, evidence),
            output_limit=self.output_limit,
            policy_override=policy_override,
        )

    def publish(
        self,
        output,
        evidence,
        directory,
        snapshot,
        task_id,
        *,
        workspace=None,
        split=None,
        purpose=None,
    ):
        return publish_replay(
            output,
            evidence,
            directory,
            snapshot,
            task_id,
            workspace=workspace,
            viewer_path=self.viewer_path,
            viewer=self.viewer,
            split=split,
            purpose=purpose,
        )


def world_seed(public_input):
    """World seeds belong to the task, independently of group seat plans."""
    seed = public_input.get("seed", 17)
    if type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("Game seed must be an unsigned 32-bit integer")
    return seed


def describe(workspace, game_id):
    value = json.loads((workspace / "context/game.json").read_bytes())
    if value.get("protocol") != "corsi-game/1" or value.get("game_id") != game_id:
        raise ValueError("Game interface identity mismatch")
    return value


def execution_environment():
    return {
        k: v
        for k, v in os.environ.items()
        if k.upper() in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "LANG", "CORSI_EXECUTION_SCOPES")
    }


def default_viewer():
    return Path(__file__).with_name("viewer.html").read_text(encoding="utf-8")


def player_labels(workspace, descriptor):
    """Optional algorithm names travel with the accepted player snapshot."""
    labels = {}
    for player in descriptor["players"]:
        path = (workspace / player["policy"]).parent / "metadata.json"
        if not path.resolve().is_relative_to(workspace.resolve()):
            continue
        try:
            metadata = json.loads(path.read_bytes())
            name = metadata.get("display_name") if isinstance(metadata, dict) else None
            if isinstance(name, str) and 0 < len(name.strip()) <= 80 and all(ord(c) >= 32 for c in name):
                labels[player["id"]] = name.strip()
        except (ValueError, OSError):
            continue  # Presentation metadata never changes formal scoring.
    return labels


def run_match(
    workspace,
    evidence,
    public_input,
    rules,
    *,
    game_id,
    prepare,
    finish,
    timeout,
    env=None,
    cwd=None,
    output_limit=32 * 1024 * 1024,
    policy_override=None,
):
    """Run the supplied engine protocol and return its validated output after shutdown."""
    descriptor = describe(workspace, game_id)
    evidence.mkdir(parents=True, exist_ok=True)
    command, request = prepare(workspace, evidence, public_input, rules)
    if policy_override:
        if set(policy_override) - {p["id"] for p in request["roster"]}:
            raise ValueError("Practice override must name a declared player")
        for player in request["roster"]:
            player["source"] = policy_override.get(player["id"], player["source"])
    child_env = execution_environment() if env is None else env
    if game_id in ("tank", "kitchen", "tetris"):
        child_env = game_environment(child_env)
    run = ProcessRun()
    stdout, stderr = asyncio.run(
        run.execute(
            command,
            json.dumps(request).encode(),
            cwd=evidence if cwd is None else cwd,
            env=child_env,
            timeout=timeout,
            output_limit=output_limit,
            fail_on_output_limit=True,
        )
    )
    (evidence / "stderr.txt").write_bytes(stderr)
    if run.process.returncode or not run.state.get("scope_closed"):
        reason = stderr.decode(errors="replace")[-1500:]
        raise RuntimeError("Game execution failed or cleanup unconfirmed: " + reason)
    output = finish(json.loads(stdout), request, evidence)
    output.update(game_id=game_id, schema_version=1, lifecycle=run.state)
    output["player_labels"] = player_labels(workspace, descriptor)
    return output


def publish_replay(
    output,
    evidence,
    directory,
    snapshot,
    task_id,
    *,
    workspace=None,
    viewer_path=None,
    viewer=None,
    split=None,
    purpose=None,
):
    """Publish immutable replay files only after engine validation and shutdown."""
    if output.get("complete") is not True or not output.get("lifecycle", {}).get("scope_closed"):
        raise ValueError("Only completed games with confirmed cleanup can be published")
    replay = json.loads((evidence / "replay.json").read_bytes())
    if output.get("player_labels"):
        replay["player_labels"] = dict(output["player_labels"])
    destination = directory / "game-rollouts" / snapshot / evidence.name
    destination.mkdir(parents=True)
    data = gzip.compress(json.dumps(replay, separators=(",", ":")).encode(), mtime=0)
    payload = {"replay.json.gz": data}
    (destination / "replay.json.gz").write_bytes(data)
    manifest = dict(
        schema_version=2,
        game_id=output["game_id"],
        snapshot_id=snapshot,
        task_id=task_id,
        split=split,
        purpose=purpose,
        seed=replay.get("seed", replay.get("record", {}).get("seed")),
        complete=True,
        files={name: dict(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data)) for name, data in payload.items()},
    )
    # Readers treat the manifest as the commit marker; partial exports stay invisible.
    (destination / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    output["rollout"] = str(destination.relative_to(directory) / "manifest.json")
    output["replay"] = str(destination / "replay.json.gz")
    archive_evidence(output, evidence, training=purpose != "showcase")
    return output["rollout"]


def execute_snapshot(directory, snapshot_id, task, *, play, timeout, viewer_path=None):
    """Materialize one snapshot, invoke the Target's match operation and archive its result."""
    started = time.monotonic()
    started_at = time.time()
    key = hashlib.sha256((snapshot_id + task.content_id).encode()).hexdigest()[:24]
    evidence = directory / "task-evidence" / (key + "-" + uuid.uuid4().hex[:12])
    store = SnapshotStore(directory, FileRules(lambda _: True, "game-task"), create=False)
    with store.materialize(store.load(snapshot_id)) as workspace:
        purpose = task.public_input.get("evaluation_purpose", "evaluation")
        capture = ("replay" if purpose == "showcase" else "training") if task.split == "train" else "result"
        output = play(workspace, evidence, dict(task.public_input, _game_capture=capture), timeout=timeout)
        if capture != "result" and not output.get("invalid"):
            split = None if purpose == "showcase" else task.split
            output["rollout"] = publish_replay(
                output,
                evidence,
                directory,
                snapshot_id,
                task.task_id,
                workspace=workspace,
                viewer_path=viewer_path,
                split=split,
                purpose=purpose,
            )
        else:
            archive_evidence(output, evidence, training=False)
        (evidence / "summary.json").write_text(
            json.dumps(
                dict(
                    snapshot=snapshot_id,
                    plan=task.public_input.get("optimization_group"),
                    result=output,
                    lifecycle=output["lifecycle"],
                    started_at=started_at,
                    admitted_at=output.get("admitted_at", started_at),
                    finished_at=time.time(),
                )
            ),
            encoding="utf-8",
        )
        if output.get("invalid"):
            return dict(status="failed", output=output, elapsed=time.monotonic() - started)
    token_usage = output.get("token_usage") or dict(
        usage=dict(input_tokens=0, output_tokens=0), complete=True, call_count=0, granularity="aggregate"
    )
    return dict(status="completed", output=output, elapsed=time.monotonic() - started, token_usage=token_usage)


def capture_mode(public_input):
    """Capture is execution metadata; scoring rules and task seeds stay frozen."""
    return public_input.get(
        "_game_capture", "replay" if public_input.get("evaluation_purpose") == "showcase" else "training"
    )


def archive_evidence(output, evidence, *, training):
    """Keep one compressed trace, with no references to removed scratch files."""
    for key, name in [("replay", "replay.json"), ("training", "training.jsonl")]:
        path = evidence / name
        if key == "training" and training and path.is_file():
            packed = path.with_suffix(path.suffix + ".gz")
            with path.open("rb") as source, gzip.open(packed, "wb") as target:
                shutil.copyfileobj(source, target)
            output[key] = str(packed)
        elif key != "replay" or not output.get("rollout"):
            output.pop(key, None)
        path.unlink(missing_ok=True)
