"""Plan and stage built-in pinned datasets and user-supplied QA splits."""

from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from corsi.adapters.benchmark.pinned_data import full_pool


@dataclass(frozen=True)
class SplitDataset:
    data: ModuleType
    source: str | None = None
    local: bool = False
    scoring: str | None = None
    supports_full_pool: bool = False
    options: tuple[str, ...] = ()

    def recipe_config(self, config):
        source = config.get("source", self.source)
        if source != self.source and not (source == "local" and self.local):
            raise ValueError("Benchmark source differs from registration")
        if set(config) - {"source", "manifest"} or "manifest" not in config:
            raise ValueError("A Benchmark Recipe requires a manifest; use Experiment to sample data")
        resolved = dict(manifest=config["manifest"])
        if source != self.source:
            resolved["source"] = source
        return resolved

    @staticmethod
    def resolve_input_paths(config, base_dir):
        if isinstance(config.get("manifest"), str):
            config["manifest"] = str((Path(base_dir) / config["manifest"]).resolve())
        if isinstance(config.get("splits"), dict):
            config["splits"] = {
                split: str((Path(base_dir) / file).resolve()) if isinstance(file, str) else file
                for split, file in config["splits"].items()
            }

    @staticmethod
    def validate_run_splits(config, *, evaluation_only, strategy):
        """Validate local split roles and return whether Train alone supports search."""
        if "splits" not in config:
            return False
        splits = config["splits"].keys()
        if strategy == "opro":
            if not evaluation_only and "train" not in splits:
                raise ValueError("Local QA OPRO requires a Train file")
            return True
        if (not evaluation_only or "train" in splits) and not {"train", "val"} <= splits:
            raise ValueError("Local QA evolution requires Train and Validation files")
        return False

    def validate_sampling(self, config):
        if "manifest" in config:
            return False
        allowed = {"counts", "seed", *self.options}
        if self.source is not None or self.local:
            allowed.update(("source", "splits"))
        if set(config) - allowed:
            raise ValueError("Unknown Benchmark config keys")
        source = config.get("source", self.source)
        if source != self.source and not (source == "local" and self.local):
            raise ValueError("Benchmark source differs from registration")
        if (source == "local") != ("splits" in config):
            raise ValueError("Local Benchmark data requires explicit split files")
        counts = config.get("counts")
        if source == "local":
            data = self.data
            local = dict(options=dict(splits=config["splits"]), scoring=self.scoring)
            local.update({key: config[key] for key in ("counts", "seed") if key in config})
            data.counts_for(local)
            config.update(counts=local["counts"], seed=local["seed"])
        elif full_pool(counts):
            if not self.supports_full_pool:
                raise ValueError("This benchmark does not support full-pool sampling")
        elif (
            not isinstance(counts, dict)
            or set(counts) != {"train", "val", "test"}
            or any(type(count) is not int or count < 1 for count in counts.values())
        ):
            raise ValueError("Benchmark counts must be three positive integers or all for every split")
        if type(config.get("seed")) is not int:
            raise ValueError("Benchmark seed must be an integer")
        return True

    @staticmethod
    def experiment_config(config):
        result = {"manifest": config.get("manifest", "dataset/manifest.json")}
        if "source" in config:
            result["source"] = config["source"]
        return result

    def plan_dataset(self, config, context):
        if "manifest" in config:
            return None
        data = self.data
        options = {key: config[key] for key in ("counts", "seed", *self.options) if key in config}
        if self.scoring is not None:
            options["scoring"] = self.scoring
        if config.get("source", self.source) == "local":
            options["splits"] = config["splits"]
            manifest, _ = data.build_local(
                options["splits"],
                self.scoring,
                cancelled=context["cancelled"],
            )
            if {**dict.fromkeys(data.SPLITS, 0), **manifest["counts"]} != config["counts"]:
                raise ValueError("Local QA counts differ from the supplied JSONL files")
            definition = dict(
                kind="qa_splits",
                benchmark=context["benchmark"],
                files={},
                inputs=manifest["inputs"],
                counts=manifest["counts"],
            )
        else:
            definition = data.definition()
        return dict(
            data=definition,
            options=options,
            generated_resources=[
                dict(field="manifest", path="dataset/manifest.json", kind="file"),
            ],
        )

    def materialize_dataset(self, plan, context):
        data = self.data
        options = plan["options"]
        destination = context["root"] / "dataset"
        if "splits" in options:
            manifest, payloads = data.build_local(
                options["splits"],
                options["scoring"],
                cancelled=context["cancelled"],
            )
            if manifest["inputs"] != plan["data"]["inputs"]:
                raise ValueError("Local QA input changed after planning")
            return data.write_local_dataset(destination, manifest, payloads)
        raw = data.sources(context["cache"], offline=context["offline"], cancelled=context["cancelled"])
        return data.write_dataset(destination, raw, **options)
