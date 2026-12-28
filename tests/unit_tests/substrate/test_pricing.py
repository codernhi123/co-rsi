# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Nested pricing, exact model selection and request tiers."""

import copy
from decimal import Decimal

import pytest
import yaml

from corsi.substrate.metering.llm_meter import estimate_cost, normalize_usage
from corsi.substrate.metering.pricing import PriceCatalog
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


def example():
    return yaml.safe_load((PROJECT / "corsi/substrate/model/model_prices.example.yaml").read_text())


def catalog(tmp_path, data=None):
    path = tmp_path / "prices.yaml"
    path.write_text(yaml.safe_dump(example() if data is None else data))
    return PriceCatalog(path)


def usage(incoming=100, outgoing=10, read=0, write=0):
    return normalize_usage(
        dict(
            input_tokens=incoming,
            output_tokens=outgoing,
            cache_read_tokens=read,
            cache_write_tokens=write,
        )
    )


def cost(prices, value=None, model="tiered-model"):
    return estimate_cost(usage() if value is None else value, "example", model, prices)


def pricing(data):
    return data["providers"]["example"]["models"]["tiered-model"]["pricing"]


def test_empty_default_independent_of_cwd(tmp_path, monkeypatch):
    monkeypatch.delenv("CORSI_PRICES_FILE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    prices = PriceCatalog()
    assert prices.path == tmp_path / "corsi/model_prices.yaml"
    assert not prices.path.exists()
    assert cost(prices)["amount"] is None
    assert yaml.safe_load(prices.path.read_text())["providers"] == {}


def test_explicit_path_precedes_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("CORSI_PRICES_FILE", str(tmp_path / "env.yaml"))
    assert PriceCatalog().path == tmp_path / "env.yaml"
    assert PriceCatalog(tmp_path / "explicit.yaml").path == tmp_path / "explicit.yaml"


def test_fixed_and_missing_model(tmp_path):
    assert Decimal(cost(catalog(tmp_path), model="fixed-model")["amount"]) == Decimal("0.00007")
    assert cost(catalog(tmp_path), model="missing")["amount"] is None
    assert catalog(tmp_path).get(("other", "tiered-model")) is None


@pytest.mark.parametrize(("incoming", "expected", "upper"), [(32000, "0.03204", 32000), (32001, "0.064082", None)])
def test_request_tier_uses_whole_request_rates(tmp_path, incoming, expected, upper):
    prices = catalog(tmp_path)
    result = cost(prices, usage(incoming))
    assert Decimal(result["amount"]) == Decimal(expected)
    assert result["complete"]
    assert result["basis"]["up_to_input_tokens"] == upper


def test_cache_counts_choose_tier_without_double_charging(tmp_path):
    result = cost(catalog(tmp_path), usage(40000, 10, 30000, 5000))
    # 5k ordinary + 30k cache read + 5k cache write; all use the second tier.
    assert Decimal(result["amount"]) == Decimal("0.02858")
    assert result["complete"]


def test_unknown_cache_price_keeps_known_subtotal(tmp_path):
    result = cost(catalog(tmp_path), usage(read=20), model="fixed-model")
    assert Decimal(result["amount"]) == Decimal("0.00006")
    assert not result["complete"]


def test_bounded_or_unknown_input_does_not_select_a_tier(tmp_path):
    data = example()
    pricing(data)["tiers"].pop()
    prices = catalog(tmp_path, data)
    assert cost(prices, usage(32000))["complete"]
    assert cost(prices, usage(32001))["amount"] is None
    assert cost(prices, usage(None))["amount"] is None


def test_snapshot_is_loaded_once(tmp_path):
    prices = catalog(tmp_path)
    before = cost(prices)
    data = example()
    pricing(data)["tiers"][0]["rates"]["input"] = "99"
    prices.path.write_text(yaml.safe_dump(data))
    assert cost(prices) == before
    assert cost(PriceCatalog(prices.path))["amount"] != before["amount"]


@pytest.mark.parametrize("bad", ["-1", "NaN", "Infinity", True, 1])
def test_invalid_rate(tmp_path, bad):
    data = example()
    pricing(data)["tiers"][0]["rates"]["input"] = bad
    with pytest.raises(ValueError, match="price"):
        catalog(tmp_path, data).get(("example", "tiered-model"))


@pytest.mark.parametrize("bounds", [[0], [True], [10, 10], [20, 10], [None, 10], []])
def test_invalid_tiers(tmp_path, bounds):
    data = example()
    row = pricing(data)["tiers"][0]
    pricing(data)["tiers"] = [dict(copy.deepcopy(row), up_to_input_tokens=b) for b in bounds]
    with pytest.raises(ValueError):
        catalog(tmp_path, data).get(("example", "tiered-model"))


@pytest.mark.parametrize("change", ["mode", "currency", "missing_rate", "unknown_field", "unit"])
def test_invalid_nested_configuration(tmp_path, change):
    data = example()
    if change == "mode":
        pricing(data)["mode"] = "progressive"
    elif change == "currency":
        data["providers"]["example"]["models"]["tiered-model"]["currency"] = "yuan"
    elif change == "missing_rate":
        del pricing(data)["tiers"][0]["rates"]["cache_write"]
    elif change == "unknown_field":
        pricing(data)["extra"] = 1
    else:
        data["unit"] = "per_token"
    with pytest.raises(ValueError):
        catalog(tmp_path, data).get(("example", "tiered-model"))


@pytest.mark.parametrize(
    "content",
    [
        "unit: a\nunit: b",
        "providers: {x: {}, x: {}}",
        "!!python/object/apply:os.system ['false']",
        "[a, b]",
    ],
)
def test_invalid_yaml(tmp_path, content):
    path = tmp_path / "prices.yaml"
    path.write_text(content)
    with pytest.raises(ValueError):
        PriceCatalog(path).get(("x", "y"))


def test_removed_formats_and_plans_are_rejected(tmp_path):
    with pytest.raises(ValueError):
        catalog(tmp_path, dict(schema_version=1, version="old", unit="per_million_tokens", models=[])).get(("x", "y"))
    data = example()
    model = data["providers"]["example"]["models"]["tiered-model"]
    model["plans"] = {"standard": {"pricing": model.pop("pricing")}}
    with pytest.raises(ValueError):
        catalog(tmp_path, data).get(("example", "tiered-model"))
