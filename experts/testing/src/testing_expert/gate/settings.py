"""Loads the `gate:` section of config/test_graph.yaml."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from ..graph.settings import find_config_file


@dataclass(frozen=True)
class GateSettings:
    """Every tunable of the check, including its verdict rule."""

    dataset: str
    seed: int
    max_failing_per_repo: int
    passing_per_failing: int
    max_days: float
    max_files_ratio: float
    folds: int
    warmup_folds: int
    regularisation_c: float
    min_v4_slope: float
    min_failing: int
    min_failing_per_repo: int
    min_failing_per_group: int
    confidence: float
    bootstrap_draws: int
    min_useful_roc_gain: float
    power: float
    planted_effects: tuple[float, ...]
    planted_repeats: int
    planted_draws: int
    fetch_max_commits: int
    fetch_commits_per_call: int
    fetch_max_calls: int

    def __post_init__(self) -> None:
        if not 1 <= self.warmup_folds < self.folds:
            raise ValueError("warmup_folds must be at least 1 and below folds")
        if self.max_files_ratio < 1 or self.max_days <= 0 or self.passing_per_failing < 1:
            raise ValueError("matching limits are out of range")
        if self.regularisation_c <= 0 or self.min_v4_slope <= 0:
            raise ValueError("regularisation_c and min_v4_slope must be above 0")
        if not (0 < self.confidence < 1 and 0 < self.power < 1) or self.bootstrap_draws < 1:
            raise ValueError("confidence, power or bootstrap_draws is out of range")
        if min(self.min_failing, self.min_failing_per_repo, self.min_failing_per_group) < 1:
            raise ValueError("minimum counts must be at least 1")
        if self.min_useful_roc_gain <= 0:
            raise ValueError("min_useful_roc_gain must be above 0")
        effects = self.planted_effects
        if not effects or effects[0] <= 0 or list(effects) != sorted(set(effects)):
            raise ValueError("planted_effects must be positive and growing")
        if self.planted_repeats < 1 or self.planted_draws < 1:
            raise ValueError("planted repeats and draws must be at least 1")
        if self.fetch_commits_per_call < 1:
            raise ValueError("commits_per_call must be at least 1")


def load_gate_settings(path: Path | str | None = None) -> GateSettings:
    """Read and validate the `gate:` section."""
    file = Path(path) if path else find_config_file()
    raw = yaml.safe_load(file.read_text(encoding="utf-8"))
    try:
        gate = raw["gate"]
        matching, model = gate["matching"], gate["model"]
        verdict, fetch = gate["verdict"], gate["fetch"]
        return GateSettings(
            dataset=str(gate["dataset"]),
            seed=int(gate["seed"]),
            max_failing_per_repo=int(matching["max_failing_commits_per_repo"]),
            passing_per_failing=int(matching["passing_per_failing"]),
            max_days=float(matching["max_days"]),
            max_files_ratio=float(matching["max_files_ratio"]),
            folds=int(model["folds"]),
            warmup_folds=int(model["warmup_folds"]),
            regularisation_c=float(model["regularisation_c"]),
            min_v4_slope=float(model["min_v4_slope"]),
            min_failing=int(verdict["min_failing_commits"]),
            min_failing_per_repo=int(verdict["min_failing_commits_per_repo"]),
            min_failing_per_group=int(verdict["min_failing_commits_per_group"]),
            confidence=float(verdict["confidence"]),
            bootstrap_draws=int(verdict["bootstrap_draws"]),
            min_useful_roc_gain=float(verdict["min_useful_roc_gain"]),
            power=float(verdict["power"]),
            planted_effects=tuple(float(e) for e in verdict["planted_effects"]),
            planted_repeats=int(verdict["planted_repeats"]),
            planted_draws=int(verdict["planted_bootstrap_draws"]),
            fetch_max_commits=int(fetch["max_commits_per_repo"]),
            fetch_commits_per_call=int(fetch["commits_per_call"]),
            fetch_max_calls=int(fetch["max_calls_per_repo"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{file}: invalid gate settings: {exc!r}") from exc
