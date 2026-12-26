"""Season scoring rules: TCF formula, credits and corrected-time calculation.

Everything that changes between seasons lives in rules.json. Everything that
depends on the scoring method (time-on-time today, possibly time-on-distance
someday) lives in this module, behind `base_tcf`, `combine_credits` and
`corrected_seconds`. See docs/DESIGN.md for how to add time-on-distance.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path

KNOWN_CREDITS = {"roller_furling": "RF", "no_spinnaker": "NS"}
STACKING_MODES = {"additive", "multiplicative"}


@dataclass(frozen=True)
class Credit:
    key: str
    percent: float
    divisions: tuple[str, ...] | None  # None means every division

    @property
    def short(self) -> str:
        return KNOWN_CREDITS[self.key]

    def applies_to(self, division: str) -> bool:
        return self.divisions is None or division in self.divisions


@dataclass(frozen=True)
class Rules:
    season: str | None
    method: str
    tcf_numerator: float
    tcf_offset: float
    stacking: str
    credits: dict[str, Credit]


def load_rules(path: str) -> Rules:
    data = json.loads(Path(path).read_text())

    method = data.get("scoring_method", "time_on_time")
    if method != "time_on_time":
        sys.exit(
            f"scoring_method {method!r} is not implemented. Only 'time_on_time' is. "
            "See docs/DESIGN.md, 'Time-on-distance', for what adding it involves."
        )

    formula = data.get("tcf_formula", {})
    if formula.get("type") != "phrf_time_on_time":
        sys.exit(f"Unsupported tcf_formula type: {formula.get('type')!r}")

    stacking = data.get("credit_stacking", "additive")
    if stacking not in STACKING_MODES:
        sys.exit(f"credit_stacking must be one of {sorted(STACKING_MODES)}")

    credits: dict[str, Credit] = {}
    for key, spec in data.get("credits", {}).items():
        if key not in KNOWN_CREDITS:
            sys.exit(f"Unknown credit {key!r}. Known credits: {sorted(KNOWN_CREDITS)}")
        if "percent" not in spec:
            sys.exit(f"Credit {key!r} needs a 'percent' value (time-on-time rules)")
        divisions = spec.get("applies_to_divisions")
        credits[key] = Credit(
            key=key,
            percent=float(spec["percent"]),
            divisions=tuple(divisions) if divisions else None,
        )

    return Rules(
        season=data.get("season"),
        method=method,
        tcf_numerator=float(formula["numerator"]),
        tcf_offset=float(formula["offset"]),
        stacking=stacking,
        credits=credits,
    )


def base_tcf(rules: Rules, phrf: float) -> float:
    """Time correction factor from a PHRF rating, e.g. 650 / (550 + PHRF)."""
    return rules.tcf_numerator / (rules.tcf_offset + phrf)


def combine_credits(rules: Rules, earned: list[Credit]) -> float:
    """Total credit as a percentage off the TCF."""
    if rules.stacking == "additive":
        return sum(c.percent for c in earned)
    remaining = 1.0
    for c in earned:
        remaining *= 1 - c.percent / 100
    return (1 - remaining) * 100


def corrected_seconds(elapsed: float, tcf: float, credit_percent: float) -> tuple[float, float]:
    """Return (corrected seconds, effective TCF). A credit lowers the TCF."""
    effective = tcf * (1 - credit_percent / 100)
    return elapsed * effective, effective
