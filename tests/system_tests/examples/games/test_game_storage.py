"""Purpose-based retention through real game execution and plugin consumers."""

import gzip
import importlib
import importlib.util
import json
import os
import shutil
from types import SimpleNamespace

import pytest

from tests.support.paths import PROJECT as ROOT
from tests.system_tests.examples.games.test_game_interface import game_workspace

pytestmark = pytest.mark.live_env

CASES = [
    ("tank", "corsi.adapters.target.games.tank", "examples/tank_arena/seed", dict(map_size=21, max_ticks=300, lives=3)),
    (
        "tetris",
        "corsi.adapters.target.games.tetris",
        "examples/tetris_group/seed",
        dict(maxTicks=300),
    ),
    (
        "werewolf",
        "corsi.adapters.target.games.werewolf",
        "examples/werewolf_arena/seed",
        dict(mode="preview", decision_seconds=2, game_seconds=30),
    ),
]


def reader():
    spec = importlib.util.spec_from_file_location(
        "storage_replay_reader", ROOT / "plugins/rsi-lab/tools/rsi_lab_game.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LabError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@pytest.mark.parametrize("game_id,module_name,source,rules", CASES, ids=[c[0] for c in CASES])
def test_scoring_training_and_showcase_retention(tmp_path, game_id, module_name, source, rules):
    if game_id != "werewolf" and not shutil.which("node"):
        pytest.skip("Node.js required for real game system test")
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

    module = importlib.import_module(module_name)
    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "storage-test"))
    source = game_workspace(tmp_path / "source", game_id, source)
    benchmark = importlib.import_module("corsi.adapters.benchmark.games." + game_id + ".benchmark").Benchmark()
    paths = [
        p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file() and "__pycache__" not in p.parts
    ]
    snapshot = store.capture(source, paths)
    target = module.Target(rules, tmp_path / "run")
    plugin = reader()
    scores = []
    for split, purpose in [  # test-lint: allow-loop (compares scores and retention across splits on one run dir)
        ("val", "evaluation"),
        ("test", "evaluation"),
        ("train", "evaluation"),
        ("train", "showcase"),
    ]:
        public = dict(seed=99)
        if game_id != "werewolf":
            public["rules"] = rules
        if purpose == "showcase":
            public["evaluation_purpose"] = purpose
        task = SimpleNamespace(
            task_id=f"{game_id}-{split}-{purpose}", content_id=f"{split}-{purpose}", split=split, public_input=public
        )
        result = target.execute(snapshot.snapshot_id, task, timeout=90)
        assert result["status"] == "completed", result
        output = result["output"]
        assert output["lifecycle"]["scope_closed"]
        scores.append(benchmark.grade(task, dict(status=result["status"], payload=output), timeout=10))
        evidence = max((tmp_path / "run/task-evidence").iterdir(), key=lambda p: p.stat().st_mtime_ns)
        assert not (evidence / "replay.json").exists()
        assert not (evidence / "training.jsonl").exists()
        if split in ("val", "test"):
            assert "rollout" not in output and "replay" not in output and "training" not in output
            assert not list(evidence.glob("*.gz"))
            assert not (tmp_path / "run/game-rollouts").exists()
            assert json.loads((evidence / "summary.json").read_bytes())["result"] == output
            continue
        manifest_path = tmp_path / "run" / output["rollout"]
        manifest = json.loads(manifest_path.read_bytes())
        assert manifest["schema_version"] == 2 and manifest["purpose"] == purpose
        assert manifest["split"] == (None if purpose == "showcase" else "train")
        assert set(manifest["files"]) == {"replay.json.gz"}
        assert sorted(p.name for p in manifest_path.parent.iterdir()) == ["manifest.json", "replay.json.gz"]
        replay = json.loads(gzip.decompress(manifest_path.with_name("replay.json.gz").read_bytes()))
        assert replay
        if game_id in ("tank", "kitchen"):
            assert (evidence / "training.jsonl.gz").exists() == (purpose != "showcase")
            if purpose != "showcase":
                assert b'"decision"' in gzip.decompress((evidence / "training.jsonl.gz").read_bytes())
        if game_id == "tetris":
            assert any("snapshot" in d for d in replay["decisions"]) == (purpose != "showcase")
            assert not list(evidence.glob("*.mjs"))
        core = SimpleNamespace(
            LabError=LabError,
            describe_run=lambda *a: dict(
                run_dir=str(tmp_path / "run"),
                game_replay=plugin.status(tmp_path / "run", dict(selected_version=snapshot.snapshot_id)),
            ),
        )
        html = plugin.replay(core, tmp_path, "run", snapshot.snapshot_id)["html"]
        assert '<script id="data"' in html
        assert json.loads(html.split(">", 1)[1].rsplit("</script>", 1)[0]) == replay
    assert scores[0] == scores[1] == scores[2] == scores[3]
    # A newer result-only match cannot replace the selected showcase artifact.
    assert plugin.find(tmp_path / "run", snapshot.snapshot_id)[1]["purpose"] == "showcase"


def test_bounded_history_keeps_full_canonical_history(tmp_path):
    from corsi.orchestration.operator.optimize.private_artifact import PrivateArtifactAgent

    agent = PrivateArtifactAgent.__new__(PrivateArtifactAgent)
    agent.role_history = tmp_path / "canonical"
    agent.role_history.mkdir()
    agent.role = dict(id="own")
    agent.feedback = dict(round=9)
    for i in range(10):
        folder = agent.role_history / f"round-{i:02}"
        folder.mkdir()
        (folder / "source.py").write_text("x" * 1024)
        (folder / "delivery-status.json").write_text(json.dumps(dict(status="completed")))
        os.utime(folder, (i + 1, i + 1))
    practice = agent.role_history / "practice"
    practice.mkdir()
    for i in range(10):
        path = practice / f"{i:02}.json.gz"
        path.write_bytes(gzip.compress(b'{"complete":true}'))
        os.utime(path, (i + 1, i + 1))
    state = tmp_path / "execution/state"
    state.mkdir(parents=True)
    text = agent.history_prompt(SimpleNamespace(history=[]), state)
    view = state.parent / "history"
    index = json.loads((view / "index.json").read_bytes())
    assert index["visible_attempts"] == ["round-07", "round-08", "round-09"]
    assert len(index["summary"]) == 10
    assert sorted(p.name for p in view.iterdir() if p.is_dir()) == ["practice", "round-07", "round-08", "round-09"]
    assert len(list((view / "practice").iterdir())) == 3
    assert len(list(agent.role_history.glob("round-*"))) == 10
    assert len(list(practice.iterdir())) == 10
    assert "gzip" in text and "latest" in text


def test_consumed_practice_transport_is_removed_without_repeating_request(tmp_path, monkeypatch):
    import threading
    import time

    from corsi.adapters.target.games.client import practice

    monkeypatch.setenv("CORSI_GAME_PROBE_MAILBOX", str(tmp_path))

    def respond():
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            for path in tmp_path.glob("*.request.json"):
                path.with_name(path.name.replace(".request.json", ".response.json")).write_text('{"complete":true}')
                return
            time.sleep(0.01)

    thread = threading.Thread(target=respond)
    thread.start()
    assert practice("own policy", 17, timeout=3)["complete"]
    thread.join()
    assert not list(tmp_path.iterdir())


def test_compressed_replay_integrity_and_summary_transport(tmp_path):
    import io
    import subprocess
    import sys
    import tarfile

    from corsi.adapters.target.games.tank import TankGame

    plugin = reader()
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    payload = dict(seed=17, label="</script><script>untrusted</script>")
    (evidence / "replay.json").write_text(json.dumps(payload))
    output = dict(game_id="tank", complete=True, lifecycle=dict(scope_closed=True))
    manifest = tmp_path / TankGame().publish(output, evidence, tmp_path, "a" * 64, "showcase", purpose="showcase")
    core = SimpleNamespace(
        LabError=LabError,
        describe_run=lambda *a: dict(
            run_dir=str(tmp_path), game_replay=plugin.status(tmp_path, dict(selected_version="a" * 64))
        ),
    )
    html = plugin.replay(core, tmp_path, "run", "a" * 64)["html"]
    assert "<script>untrusted" not in html
    assert json.loads(html.split(">", 1)[1].rsplit("</script>", 1)[0]) == payload
    # Exercise the actual container summary transfer program, using local files
    # as its source rather than Docker transport.
    spec = importlib.util.spec_from_file_location("storage_lab_core", ROOT / "plugins/rsi-lab/tools/rsi_lab_core.py")
    lab = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = lab
    spec.loader.exec_module(lab)
    (tmp_path / "archive.jsonl").write_text(
        json.dumps(dict(event=dict(kind="snapshot_recorded", snapshot=dict(snapshot_id="a" * 64)))) + "\n"
    )
    transfer = subprocess.run(
        [sys.executable, "-c", lab._summary_copy_program(), str(tmp_path)], capture_output=True, check=True, timeout=10
    )
    with tarfile.open(fileobj=io.BytesIO(transfer.stdout)) as archive:
        names = archive.getnames()
        assert manifest.relative_to(tmp_path).as_posix() in names
        assert manifest.with_name("replay.json.gz").relative_to(tmp_path).as_posix() in names
        assert not any(n.endswith("replay.html") for n in names)
    raw = tmp_path / "legacy.json"
    raw.write_text(json.dumps(payload))
    for source in [raw, manifest.with_name("replay.json.gz")]:  # test-lint: allow-loop (renders both formats of one replay)
        destination = tmp_path / (source.name + ".html")
        subprocess.run(
            [sys.executable, "-m", "examples.tank_arena.cli", "render", str(source), "--output", str(destination)],
            capture_output=True,
            check=True,
            timeout=10,
        )
        rendered = destination.read_text(encoding="utf-8")
        data = rendered.split('<script id="data" type="application/json">', 1)[1].split("</script>", 1)[0]
        assert json.loads(data) == payload
    manifest.with_name("replay.json.gz").write_bytes(b"tampered")
    with pytest.raises(LabError) as error:
        plugin.replay(core, tmp_path, "run", "a" * 64)
    assert error.value.code == "GAME_REPLAY_INVALID"


def test_werewolf_practice_keeps_only_own_and_public_events(tmp_path, monkeypatch):
    from corsi.adapters.target.games.werewolf import LANES, WerewolfGame

    game = WerewolfGame()
    order = [p["id"] for p in LANES]

    def run(workspace, evidence, *args, **kwargs):
        evidence.mkdir()
        events = [
            dict(kind="public", visibility="public"),
            dict(kind="own", visibility=0),
            dict(kind="opponent", visibility=1),
        ]
        (evidence / "replay.json").write_text(json.dumps(dict(events=events)))
        return dict(
            duration_ticks=3,
            development_metrics={order[0] + ".development_score": 0.5},
            lifecycle=dict(scope_closed=True),
        )

    monkeypatch.setattr(game, "run", run)
    value = game.practice(tmp_path, tmp_path / "practice", "{}", order[0], 17, order, 300)
    assert [e["kind"] for e in value["decisions"]] == ["public", "own"]


def test_game_environment_retains_windows_systemroot_without_model_secrets(monkeypatch):
    from corsi.adapters.target.games.tank import TankGame

    monkeypatch.setenv("SYSTEMROOT", "test-windows")
    monkeypatch.setenv("MODEL_API_KEY", "test-secret")
    env = TankGame().execution_environment()
    assert any(k.upper() == "SYSTEMROOT" and v == "test-windows" for k, v in env.items())
    assert "MODEL_API_KEY" not in env

    monkeypatch.setenv("SYSTEMROOT", "test-windows")
    monkeypatch.setenv("MODEL_API_KEY", "test-secret")
    env = TankGame().execution_environment()
    assert any(k.upper() == "SYSTEMROOT" and v == "test-windows" for k, v in env.items())
    assert "MODEL_API_KEY" not in env


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js required for real game system test")
def test_kitchen_capture_modes_and_formal_fragment_guard(tmp_path):
    from corsi.adapters.benchmark.games.kitchen.benchmark import Benchmark
    from corsi.adapters.target.games.game import archive_evidence
    from corsi.adapters.target.games.kitchen import KitchenGame, Target

    workspace = game_workspace(tmp_path, "kitchen", "examples/kitchen_coop/seeds/team")
    descriptor = json.loads((workspace / "context/game.json").read_bytes())
    for player in descriptor["players"]:
        (workspace / player["policy"]).write_text("export function act(){return {action:{}};}")
    inputs = dict(seed=99, practice_ticks=10, lineup="team")
    task = SimpleNamespace(public_input=inputs)
    # The public formal Target still refuses fragments before any dispatch.
    with pytest.raises(ValueError, match="complete shift"):
        Target({}, tmp_path / "run").execute("unused", task, timeout=10)
    standings = []
    for mode in ("result", "training", "replay"):  # test-lint: allow-loop (compares standings across capture modes)
        evidence = tmp_path / mode
        result = KitchenGame().run(workspace, evidence, dict(inputs, _game_capture=mode), {}, timeout=30)
        assert result["complete"] and result["duration_ticks"] == 10
        assert result["lifecycle"]["scope_closed"]
        assert all(row["faults"] == 0 for row in result["standings"].values())
        standings.append(result["standings"])
        assert (evidence / "replay.json").exists() == (mode != "result")
        assert (evidence / "training.jsonl").exists() == (mode == "training")
        with pytest.raises(ValueError, match="fragments"):
            Benchmark().grade(task, dict(payload=result), timeout=10)
        if mode == "result":
            archive_evidence(result, evidence, training=False)
            assert "replay" not in result and "training" not in result
        else:
            purpose = "showcase" if mode == "replay" else "evaluation"
            manifest = KitchenGame().publish(result, evidence, tmp_path / "run", "a" * 64, mode, purpose=purpose)
            assert json.loads(gzip.decompress((tmp_path / "run" / manifest).with_name("replay.json.gz").read_bytes()))
            assert (evidence / "training.jsonl.gz").exists() == (mode == "training")
    assert standings[0] == standings[1] == standings[2]
