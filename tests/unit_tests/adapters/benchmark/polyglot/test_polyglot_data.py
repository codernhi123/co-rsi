import json

import pytest

from corsi.adapters.benchmark.polyglot import data
from corsi.adapters.benchmark.polyglot.benchmark import PolyglotBenchmark


def test_dgm_exact_overlap_and_order():
    ids = ["python__dominoes", *(f"go__item{i}" for i in range(224))]
    small, medium = ids[:10], [*ids[10:41], ids[0], *ids[41:59]]
    result = data.partition(set(ids), small, medium)
    assert result == dict(train=small, val=ids[10:59], test=sorted(ids[59:]))


@pytest.mark.parametrize("kind", ["short", "missing_overlap", "unknown", "duplicate", "wrong_len"])
def test_dgm_rejects_invalid_medium_partition(kind):
    ids = ["python__dominoes", *(f"go__item{i}" for i in range(224))]
    small, medium = ids[:10], [*ids[10:41], ids[0], *ids[41:59]]
    invalid = {
        "short": medium[:-1],
        "missing_overlap": [ids[2], *medium[1:]],
        "unknown": ["unknown", *medium[1:]],
        "duplicate": [ids[0]] * 50,
        "wrong_len": ids[10:60],
    }[kind]
    with pytest.raises(ValueError):
        data.partition(set(ids), small, invalid)


def test_local_sources_are_checked(tmp_path):
    with pytest.raises(ValueError, match="Offline"):
        data.sources(tmp_path, offline=True)
    root = tmp_path / data.definition()["cache_key"]
    for filename in data.definition()["files"]:
        (root / filename).write_bytes(b"drift")
    with pytest.raises(ValueError, match="checksum"):
        data.build(root, counts=data.COUNTS, seed=42)
    with pytest.raises(ValueError, match="fixed counts"):
        data.DATASET.validate_sampling({"counts": dict(train=10, val=50, test=165), "seed": 42})


def test_config_normalization_only(tmp_path):
    config = {"manifest": "a.json"}
    resolved = PolyglotBenchmark.resolve_config(config, base_dir=tmp_path)
    assert resolved == {"manifest": str(tmp_path / "a.json")}
    assert PolyglotBenchmark.resolve_config(resolved, base_dir=tmp_path) == resolved
    assert config == {"manifest": "a.json"}
    with pytest.raises(ValueError):
        PolyglotBenchmark.resolve_config({**config, "command": "local"}, base_dir=tmp_path)


def test_prompt_includes_only_allowed_files():
    mapping = dict(solution=["app.go"], test=["app_test.go"], example=[".meta/example.go"])
    files = {
        ".meta/config.json": json.dumps({"files": mapping}),
        ".docs/instructions.md": "question",
        "app.go": "starter",
        "app_test.go": "hidden",
        "cases_test.go": "extra-secret",
        "interface.go": "helper",
        ".meta/example.go": "answer",
        ".approaches/content.md": "approach",
    }
    public, fixture = data.exercise("go__sample", files)
    assert set(public) == {"prompt"}
    for visible in ("question", "starter", "helper"):
        assert visible in public["prompt"]
    for secret in ("hidden", "extra-secret", "answer", "approach"):
        assert secret not in public["prompt"]
    assert set(fixture["files"]) == {"app_test.go", "cases_test.go", "interface.go"}
    assert fixture["outputs"] == ["app.go"]
