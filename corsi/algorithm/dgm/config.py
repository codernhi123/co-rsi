# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Darwin Gödel Machine (DGM) configuration validation and staged task splits."""

from corsi.substrate.configuration import ConfigurationError, fields, integer, number

CHOOSE_METHODS = ("score_child_prop", "score_prop", "best", "random", "no_darwin")
ARCHIVE_METHODS = ("keep_all", "keep_better")
META_ENTRIES = ("solve_empty_patches", "solve_stochasticity", "solve_contextlength")


def normalize_config(config):
    result = fields(
        config,
        dict(
            selfimprove_size=2,
            selfimprove_workers=2,
            choose_method="score_child_prop",
            update_archive="keep_all",
            eval_noise=0.1,
            shallow_eval=False,
            small_eval_size=10,
            medium_eval_size=50,
            test_more_threshold=0.4,
            no_full_eval=False,
            full_eval_min_threshold=0.4,
            enable_meta_entries=True,
            meta_entry_prob=0.25,
            post_improve_diagnose=False,
            diagnose_max_attempts=3,
            seed=None,
            max_evidence_chars=30000,
            max_val_candidates=5,
        ),
    )
    for key in (
        "selfimprove_size",
        "selfimprove_workers",
        "small_eval_size",
        "medium_eval_size",
        "diagnose_max_attempts",
        "max_evidence_chars",
        "max_val_candidates",
    ):
        integer(result[key], key, 1)
    if result["seed"] is not None:
        integer(result["seed"], "seed")
    else:
        result.pop("seed", None)
    if result["choose_method"] not in CHOOSE_METHODS:
        raise ConfigurationError("choose_method", f"Expected one of {', '.join(CHOOSE_METHODS)}")
    if result["update_archive"] not in ARCHIVE_METHODS:
        raise ConfigurationError("update_archive", f"Expected one of {', '.join(ARCHIVE_METHODS)}")
    for key in ("eval_noise", "test_more_threshold", "full_eval_min_threshold", "meta_entry_prob"):
        number(result[key], key, 0.0, inclusive=True)
    if result["meta_entry_prob"] > 1.0:
        raise ConfigurationError("meta_entry_prob", "Must not exceed 1.0")
    for key in ("shallow_eval", "no_full_eval", "enable_meta_entries", "post_improve_diagnose"):
        if not isinstance(result[key], bool):
            raise ConfigurationError(key, "Expected a boolean")
    return result


def validate_loop(config, loop):
    from corsi.kernel.scheduling import resolve_scheduling_config

    needed = min(config["selfimprove_size"], config["selfimprove_workers"])
    scheduling = loop.get("scheduling")
    if needed > 1 and scheduling:
        resolved = resolve_scheduling_config(scheduling)
        available = min(resolved.search_frontier, resolved.compute_slots)
        if available < needed:
            raise ValueError("DGM parallel branches require loop.scheduling capacity >= min(size, workers)")


def staged_task_subsets(task_ids, config):
    """Partition frozen Train task IDs into cumulative small, medium-extra and full-extra tiers."""
    ordered = list(task_ids)
    small_end = min(len(ordered), config["small_eval_size"])
    small = tuple(ordered[:small_end])
    if config["shallow_eval"]:
        return small, (), ()
    medium_end = min(len(ordered), max(small_end, config["medium_eval_size"]))
    medium_extra = tuple(ordered[small_end:medium_end])
    if config["no_full_eval"]:
        return small, medium_extra, ()
    full_extra = tuple(ordered[medium_end:])
    return small, medium_extra, full_extra


def prepare(config, *, tasks, **requirements):
    if not all(any(task.split == split for task in tasks) for split in ("train", "val")):
        raise ValueError("DGM requires nonempty Train and Validation splits")
    return normalize_config(config), {}, False
