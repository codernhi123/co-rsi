"""The four current game templates share one Lab entry and usage display contract."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest


@pytest.fixture
def catalog(monkeypatch):
    root = Path(__file__).resolve().parents[4]
    spec = importlib.util.spec_from_file_location("game_lab_core", root / "plugins/rsi-lab/tools/rsi_lab_core.py")
    core = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, core)
    spec.loader.exec_module(core)
    monkeypatch.setattr(core, "_artifact_runtime_roots", lambda root: ([root], []))
    return core, root


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.parametrize(
    "name,players", [("tank_arena", 4), ("kitchen_coop", 4), ("tetris_group", 6), ("werewolf_arena", 6)]
)
def test_game_catalog_loads_current_group_recipe(catalog, name, players, configuration_checks):
    core, root = catalog
    runtime, path, manifest = core._artifact_template(root, "artifact:" + name)
    recipe = core._artifact_recipe(path, manifest, {"method": "artifact_group"}, operator_root=root)
    from corsi.kernel.recipe import normalize_recipe

    normalize_recipe(recipe, base_dir=root)
    assert runtime == root
    flow = recipe["orchestrator"]
    assert flow["use"] == "artifact_group" and flow["config"]["persistent_sessions"] is False
    assert flow["config"]["evaluation_seed"] == 17
    assert flow["config"]["showcase"] and flow["config"]["report_train"]
    source = Path(recipe["target"]["source"])
    resolved_context = Path(recipe["target"]["context"])
    assert "pkg:corsi/" not in recipe["target"]["context"] and resolved_context.is_dir()
    context = source / "context" if name == "kitchen_coop" else resolved_context
    descriptor = json.loads((context / "game.json").read_bytes())
    assert descriptor["protocol"] == "corsi-game/1" and len(descriptor["players"]) == players
    assert len(core._artifact_editable_files(recipe, source)) >= players
    if name in ("tank_arena", "kitchen_coop", "tetris_group"):
        assert flow["operators"]["optimize"]["name"] == "PrivateArtifactAgent"
        assert manifest["runtime_limits"] == dict(memory="6g", cpus=4, pids=1024)


def test_artifact_recipe_resolves_pkg_corsi_and_rejects_escape(catalog, tmp_path):
    core, _ = catalog
    (tmp_path / "seed").mkdir()
    recipe_path = tmp_path / "recipe-local.yaml"
    recipe_path.write_text(
        "name: detached-pkg-test\n"
        "target:\n"
        "  kind: workspace\n"
        "  source: seed\n"
        "  context: pkg:corsi/adapters/benchmark/games/tank/context\n",
        encoding="utf-8",
    )
    resolved = core._artifact_recipe(recipe_path, {}, {}, operator_root=tmp_path)
    context_path = Path(resolved["target"]["context"])
    assert context_path.is_dir()
    assert context_path.as_posix().endswith("adapters/benchmark/games/tank/context")

    recipe_path.write_text(
        "name: detached-pkg-escape\n"
        "target:\n"
        "  kind: workspace\n"
        "  source: seed\n"
        "  context: pkg:corsi/../pyproject.toml\n",
        encoding="utf-8",
    )
    with pytest.raises(core.LabError) as exc:
        core._artifact_recipe(recipe_path, {}, {}, operator_root=tmp_path)
    assert exc.value.code == "ARTIFACT_RESOURCE"


def test_token_display_keeps_unknown_and_partial_usage_explicit(catalog):
    core, _ = catalog
    summary = core.records.token_summary
    assert summary(dict(known_tokens=0, incomplete_usage=4))["tokens"] is None
    assert summary(dict(reported_tokens=100, reported_complete=False)) == dict(
        tokens=100, complete=False, source="reported"
    )
    assert summary(dict(known_tokens=0, complete=True))["tokens"] == 0


def test_game_mirror_transfers_only_selected_committed_replay(catalog, tmp_path):
    import io
    import subprocess
    import tarfile

    core, _ = catalog
    original, selected = "a" * 64, "b" * 64
    events = [
        dict(kind="snapshot_recorded", snapshot=dict(snapshot_id=original)),
        dict(kind="version_promoted", snapshot=dict(snapshot_id=selected)),
    ]
    (tmp_path / "archive.jsonl").write_text("".join(json.dumps(dict(event=e)) + "\n" for e in events))
    for snapshot in (original, selected):
        folder = tmp_path / "game-rollouts" / snapshot / "match"
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_text(json.dumps(dict(snapshot_id=snapshot, complete=True)))
        (folder / "replay.html").write_text("<html>archived game</html>")
    result = subprocess.run(
        [sys.executable, "-c", core._summary_copy_program(), str(tmp_path)], capture_output=True, check=True
    )
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        names = archive.getnames()
    assert f"game-rollouts/{selected}/match/replay.html" in names
    assert not any(original in name for name in names)
