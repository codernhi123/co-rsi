# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Zero-dependency, deterministic, JSON-serializable Categorical TPE sampler.

Clean-room implementation of multivariate/independent discrete Tree-structured
Parzen Estimator (TPE) matching Optuna's ``TPESampler(multivariate=True)``
semantics over finite categorical spaces such as MIPROv2's
``(instruction_idx, demo_set_idx)`` prompt parameter tuples.
"""

from __future__ import annotations

import itertools
import math
import random
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

_EXACT_ENUMERATION_LIMIT = 256


def _logsumexp(values: Sequence[float]) -> float:
    if not values:
        return float("-inf")
    peak = max(values)
    if not math.isfinite(peak):
        return peak
    total = sum(math.exp(val - peak) for val in values)
    return peak + math.log(total)


def _product(values: Iterable[int]) -> int:
    result = 1
    for item in values:
        result *= int(item)
    return result


class CategoricalTPE:
    """Discrete Tree-structured Parzen Estimator over categorical tuples."""

    def __init__(
        self,
        cardinalities: Sequence[int],
        *,
        direction: str = "maximize",
        n_startup_trials: int = 10,
        gamma: float = 0.25,
        prior_weight: float = 1.0,
        multivariate: bool = True,
        n_ei_candidates: int = 24,
    ) -> None:
        if not cardinalities or any(int(c) < 1 for c in cardinalities):
            raise ValueError("cardinalities must be a nonempty sequence of positive integers")
        if direction not in ("maximize", "minimize"):
            raise ValueError("direction must be 'maximize' or 'minimize'")
        self.cardinalities = tuple(int(c) for c in cardinalities)
        self.direction = direction
        self.n_startup_trials = max(0, int(n_startup_trials))
        self.gamma = float(gamma)
        self.prior_weight = float(prior_weight)
        self.multivariate = bool(multivariate)
        self.n_ei_candidates = max(1, int(n_ei_candidates))
        self._observations: list[dict[str, Any]] = []
        self._rejected: set[tuple[int, ...]] = set()

    @property
    def observations(self) -> tuple[tuple[tuple[int, ...], float], ...]:
        return tuple((tuple(obs["params"]), float(obs["score"])) for obs in self._observations)

    @property
    def rejected(self) -> tuple[tuple[int, ...], ...]:
        return tuple(sorted(self._rejected))

    def _validate_combo(self, params: Sequence[int]) -> tuple[int, ...]:
        combo = tuple(int(v) for v in params)
        if len(combo) != len(self.cardinalities):
            raise ValueError(f"Expected {len(self.cardinalities)} parameters, got {len(combo)}")
        for dim, (val, limit) in enumerate(zip(combo, self.cardinalities, strict=True)):
            if val < 0 or val >= limit:
                raise ValueError(f"Parameter dim {dim} value {val} out of range [0, {limit})")
        return combo

    def reject(self, params: Sequence[int]) -> None:
        """Mark a combination as rejected by Filter so TPE avoids repeating it."""
        self._rejected.add(self._validate_combo(params))

    def tell(self, params: Sequence[int], score: float) -> None:
        """Record one completed evaluation ``(params, score)``."""
        combo = self._validate_combo(params)
        if not math.isfinite(float(score)):
            return
        self._observations.append({"params": list(combo), "score": float(score)})

    def _visit_counts(self) -> dict[tuple[int, ...], int]:
        counts: dict[tuple[int, ...], int] = {}
        for obs in self._observations:
            combo = tuple(obs["params"])
            counts[combo] = counts.get(combo, 0) + 1
        return counts

    def _split_below_above(self) -> tuple[list[tuple[int, ...]], list[tuple[int, ...]]]:
        n = len(self._observations)
        n_below = min(math.ceil(self.gamma * n), 25)
        n_below = max(1, min(n_below, n - 1))
        reverse = self.direction == "maximize"
        ordered = sorted(
            enumerate(self._observations),
            key=lambda pair: (float(pair[1]["score"]), -pair[0] if reverse else pair[0]),
            reverse=reverse,
        )
        below = [tuple(obs["params"]) for _, obs in ordered[:n_below]]
        above = [tuple(obs["params"]) for _, obs in ordered[n_below:]]
        return below, above

    def _log_density_independent(
        self,
        candidate: tuple[int, ...],
        samples: Sequence[tuple[int, ...]],
    ) -> float:
        n = len(samples)
        prior = self.prior_weight
        total_log_prob = 0.0
        for dim, card in enumerate(self.cardinalities):
            if card <= 1:
                continue
            matches = sum(1 for row in samples if row[dim] == candidate[dim])
            prob = (matches + prior / card) / (n + prior)
            total_log_prob += math.log(max(prob, 1e-12))
        return total_log_prob

    def _log_density_multivariate(
        self,
        candidate: tuple[int, ...],
        samples: Sequence[tuple[int, ...]],
    ) -> float:
        n = len(samples)
        prior = self.prior_weight
        denom = n + prior
        # Mixture components: n kernel components centered at observed samples + 1 uniform prior.
        # Smoothing factor shrinks smoothly as observations grow while remaining well-calibrated.
        eps = prior / (n + 2.0 * prior)
        log_terms: list[float] = []
        for row in samples:
            log_k = 0.0
            for dim, card in enumerate(self.cardinalities):
                if card <= 1:
                    continue
                prob = (1.0 - eps) if candidate[dim] == row[dim] else (eps / (card - 1))
                log_k += math.log(max(prob, 1e-12))
            log_terms.append(math.log(1.0 / denom) + log_k)

        log_uniform = 0.0
        for card in self.cardinalities:
            if card > 1:
                log_uniform -= math.log(card)
        log_terms.append(math.log(prior / denom) + log_uniform)
        return _logsumexp(log_terms)

    def _ei_log_ratio(
        self,
        candidate: tuple[int, ...],
        below: Sequence[tuple[int, ...]],
        above: Sequence[tuple[int, ...]],
    ) -> float:
        if self.multivariate:
            log_l = self._log_density_multivariate(candidate, below)
            log_g = self._log_density_multivariate(candidate, above)
        else:
            log_l = self._log_density_independent(candidate, below)
            log_g = self._log_density_independent(candidate, above)
        return log_l - log_g

    def _sample_from_below(
        self,
        below: Sequence[tuple[int, ...]],
        rng: random.Random,
    ) -> tuple[int, ...]:
        n = len(below)
        prior = self.prior_weight
        if not self.multivariate:
            chosen: list[int] = []
            for dim, card in enumerate(self.cardinalities):
                if card <= 1:
                    chosen.append(0)
                    continue
                weights = [
                    sum(1 for row in below if row[dim] == val) + prior / card
                    for val in range(card)
                ]
                chosen.append(rng.choices(range(card), weights=weights, k=1)[0])
            return tuple(chosen)

        if rng.random() < (prior / (n + prior)):
            return tuple(rng.randrange(card) for card in self.cardinalities)

        center = rng.choice(below)
        eps = prior / (n + 2.0 * prior)
        sampled: list[int] = []
        for dim, card in enumerate(self.cardinalities):
            if card <= 1:
                sampled.append(0)
            elif rng.random() >= eps:
                sampled.append(center[dim])
            else:
                others = [val for val in range(card) if val != center[dim]]
                sampled.append(rng.choice(others))
        return tuple(sampled)

    def _startup_suggest(self, rng: random.Random, counts: Mapping[tuple[int, ...], int]) -> tuple[int, ...]:
        total_size = _product(self.cardinalities)
        if total_size <= _EXACT_ENUMERATION_LIMIT:
            all_combos = list(itertools.product(*(range(card) for card in self.cardinalities)))
            allowed = [combo for combo in all_combos if combo not in self._rejected]
            if not allowed:
                allowed = all_combos
            untried = [combo for combo in allowed if counts.get(combo, 0) == 0]
            pool = untried if untried else allowed
            return rng.choice(pool)
        fallback: tuple[int, ...] | None = None
        for _ in range(32):
            cand = tuple(rng.randrange(card) for card in self.cardinalities)
            if cand in self._rejected:
                continue
            if fallback is None:
                fallback = cand
            if counts.get(cand, 0) == 0:
                return cand
        if fallback is not None:
            return fallback
        return tuple(rng.randrange(card) for card in self.cardinalities)

    def suggest(self, rng: random.Random) -> tuple[int, ...]:
        """Suggest the next categorical combination ``(idx_0, idx_1, ...)``."""
        counts = self._visit_counts()
        if len(self._observations) < max(2, self.n_startup_trials):
            return self._startup_suggest(rng, counts)

        below, above = self._split_below_above()
        total_size = _product(self.cardinalities)
        if total_size <= _EXACT_ENUMERATION_LIMIT:
            all_combos = list(itertools.product(*(range(card) for card in self.cardinalities)))
            candidates = [combo for combo in all_combos if combo not in self._rejected]
            if not candidates:
                candidates = all_combos
        else:
            seen: set[tuple[int, ...]] = set()
            candidates = []
            max_draws = max(self.n_ei_candidates * 4, 32)
            for _ in range(max_draws):
                if len(candidates) >= self.n_ei_candidates:
                    break
                cand = self._sample_from_below(below, rng)
                if cand not in seen and cand not in self._rejected:
                    seen.add(cand)
                    candidates.append(cand)
            if not candidates:
                candidates = [self._sample_from_below(below, rng)]

        best_combo = candidates[0]
        best_key: tuple[float, int, float] | None = None
        for cand in candidates:
            ratio = self._ei_log_ratio(cand, below, above)
            # Round ratio slightly so numerically identical candidates break ties by
            # preferring less-visited combinations, then deterministic random tie-break.
            key = (round(ratio, 9), -counts.get(cand, 0), rng.random())
            if best_key is None or key > best_key:
                best_key = key
                best_combo = cand
        return best_combo

    def to_dict(self) -> dict[str, Any]:
        """Serialize sampler configuration and observation history to JSON-safe dict."""
        return {
            "cardinalities": list(self.cardinalities),
            "direction": self.direction,
            "n_startup_trials": self.n_startup_trials,
            "gamma": self.gamma,
            "prior_weight": self.prior_weight,
            "multivariate": self.multivariate,
            "n_ei_candidates": self.n_ei_candidates,
            "observations": [
                {"params": list(obs["params"]), "score": float(obs["score"])} for obs in self._observations
            ],
            "rejected": [list(combo) for combo in sorted(self._rejected)],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> CategoricalTPE:
        """Reconstruct sampler state from serialized dictionary."""
        sampler = cls(
            cardinalities=payload.get("cardinalities") or (1,),
            direction=str(payload.get("direction") or "maximize"),
            n_startup_trials=int(payload.get("n_startup_trials", 10)),
            gamma=float(payload.get("gamma", 0.25)),
            prior_weight=float(payload.get("prior_weight", 1.0)),
            multivariate=bool(payload.get("multivariate", True)),
            n_ei_candidates=int(payload.get("n_ei_candidates", 24)),
        )
        for obs in payload.get("observations") or ():
            if isinstance(obs, Mapping) and "params" in obs and "score" in obs:
                sampler.tell(obs["params"], float(obs["score"]))
        for rejected_combo in payload.get("rejected") or ():
            if isinstance(rejected_combo, Sequence):
                sampler.reject(rejected_combo)
        return sampler
