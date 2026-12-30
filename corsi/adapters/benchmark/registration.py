"""Generic registration and lazy loading for Benchmark bindings."""

from dataclasses import dataclass
from importlib import import_module


@dataclass(frozen=True)
class Registration:
    module: str
    name: str
    task_kind: str | None = None
    dataset: str | None = None
    fixed_options: tuple[tuple[str, str], ...] = ()

    def dataset_provider(self):
        if self.dataset is None:
            return None
        module, name = self.dataset.split(":")
        return getattr(import_module(module), name)

    def binding(self, config):
        provider = self.dataset_provider()
        normalize = getattr(provider, "recipe_config", None)
        if normalize is not None:
            config = normalize(config)
        for key, value in self.fixed_options:
            if key in config and config[key] != value:
                raise ValueError(f"Benchmark config {key} conflicts with selected {value}")
        return dict(module=self.module, name=self.name, config={**config, **dict(self.fixed_options)})


def registration(name, variant=None):
    from corsi.adapters.benchmark.registry import BENCHMARKS

    if not isinstance(name, str) or name not in BENCHMARKS:
        raise ValueError(f"Unknown registered benchmark: {name}")
    selected = BENCHMARKS[name]
    if isinstance(selected, dict):
        if variant is None:
            from corsi.adapters.benchmark.profiles import IMPLICIT_VARIANTS

            variant = IMPLICIT_VARIANTS.get(name)
        if not isinstance(variant, str) or variant not in selected:
            raise ValueError(f"Benchmark {name} requires a variant from: {', '.join(selected)}")
        return selected[variant]
    if variant is not None:
        raise ValueError(f"Benchmark {name} does not declare variants")
    return selected
