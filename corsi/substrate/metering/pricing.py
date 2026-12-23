# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Load run-fixed prices and validate fixed prices and request tiers."""

import os
import threading
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if not isinstance(key, str):
            raise ValueError("Price configuration keys must be strings")
        if key in result:
            raise ValueError(f"Duplicate price field: {key}")
        result[key] = value
    return result


class _PriceLoader(yaml.SafeLoader):
    """Reject duplicate fields instead of silently replacing prices."""

    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        return _unique(
            (self.construct_object(key, deep=True), self.construct_object(value, deep=True))
            for key, value in node.value
        )


def default_price_file():
    """Return the user-level catalog path without creating it."""
    root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return root / "corsi" / "model_prices.yaml"


def _initialize_default(path):
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    # Publish a complete file atomically without replacing a concurrent writer.
    with NamedTemporaryFile(dir=path.parent) as pending:
        pending.write(b"unit: per_million_tokens\nproviders: {}\n")
        pending.flush()
        try:
            os.link(pending.name, path)
        except FileExistsError:
            pass


class PriceCatalog:
    def __init__(self, path=None):
        configured = path if path is not None else os.environ.get("CORSI_PRICES_FILE")
        self._default = configured is None
        self.path = Path(configured) if configured is not None else default_price_file()
        self._prices = None
        self._lock = threading.Lock()

    def get(self, identity):
        with self._lock:
            if self._prices is None:
                self._prices = self._load()
            return self._prices.get(identity)

    def read_bytes(self):
        if self._default:
            _initialize_default(self.path)
        return self.path.read_bytes()

    def _load(self):
        try:
            loader = _PriceLoader(self.read_bytes().decode("utf-8"))
            try:
                data = loader.get_single_data()
            finally:
                loader.dispose()
            return _nested_prices(data)
        except (ValueError, yaml.YAMLError) as exc:
            raise ValueError(f"Invalid price configuration at {self.path}: {exc}") from exc


def _mapping(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"Expected mapping: {label}")
    return value


def _fields(value, required):
    _mapping(value, "price configuration")
    if set(value) != set(required):
        raise ValueError(f"Expected fields: {required}")


def _rates(value):
    names = ("input", "cache_read", "cache_write", "output")
    _fields(value, names)
    for name, price in value.items():
        if price is None:
            continue
        try:
            number = Decimal(price) if isinstance(price, str) else Decimal("NaN")
        except InvalidOperation as exc:
            raise ValueError(f"Invalid price: {name}") from exc
        if not number.is_finite() or number < 0:
            raise ValueError(f"Invalid price: {name}")
    return dict(
        ordinary_input=value["input"],
        cache_read=value["cache_read"],
        cache_write=value["cache_write"],
        output_tokens=value["output"],
    )


def _pricing(value):
    _mapping(value, "pricing")
    if value.get("mode") == "fixed":
        _fields(value, ("mode", "rates"))
        return _rates(value["rates"])
    if value.get("mode") != "request_tier":
        raise ValueError("Unsupported pricing mode")
    _fields(value, ("mode", "tiers"))
    tiers = value["tiers"]
    if not isinstance(tiers, list) or not tiers:
        raise ValueError("Request pricing requires nonempty tiers")
    result, previous = [], 0
    for index, tier in enumerate(tiers):
        _fields(tier, ("up_to_input_tokens", "rates"))
        maximum = tier["up_to_input_tokens"]
        if maximum is None:
            if index != len(tiers) - 1:
                raise ValueError("Unbounded tier must be last")
        elif type(maximum) is not int or maximum <= previous:
            raise ValueError("Tier bounds must be positive and strictly increasing")
        result.append(dict(up_to_input_tokens=maximum, **_rates(tier["rates"])))
        previous = maximum
    return dict(tiers=result)


def _nested_prices(data):
    _fields(data, ("unit", "providers"))
    if data["unit"] != "per_million_tokens":
        raise ValueError("Unsupported pricing unit")
    result = {}
    for provider, entry in _mapping(data["providers"], "providers").items():
        _fields(entry, ("models",))
        for model, config in _mapping(entry["models"], "models").items():
            if not all(name.strip() for name in (provider, model)):
                raise ValueError("Provider and model names must be nonempty")
            _fields(config, ("currency", "pricing"))
            currency = config["currency"]
            currency_error = "Currency must be a three-letter uppercase code"
            if not isinstance(currency, str) or len(currency) != 3:
                raise ValueError(currency_error)
            if not currency.isascii() or not currency.isalpha() or not currency.isupper():
                raise ValueError(currency_error)
            amounts = _pricing(config["pricing"])
            result[provider, model] = dict(
                provider=provider,
                model=model,
                currency=currency,
                unit=data["unit"],
                mode=config["pricing"]["mode"],
                **amounts,
            )
    return result
