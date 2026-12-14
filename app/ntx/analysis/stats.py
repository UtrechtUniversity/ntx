from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, cast

import pandas as pd
from statsmodels.formula.api import ols
from statsmodels.stats.anova import anova_lm
from statsmodels.stats.multicomp import pairwise_tukeyhsd

from .dtos import Observation


@dataclass(frozen=True, slots=True)
class AnovaResult:
    param: str
    p_value: float | None


@dataclass(frozen=True, slots=True)
class TukeyPairwiseResult:
    param: str
    control: str
    condition: str
    p_value: float | None
    stars: str


def p_value_to_stars(p_value: float | None) -> str:
    if p_value is None or not math.isfinite(p_value):
        return ""
    if p_value <= 0.001:
        return "***"
    if p_value <= 0.01:
        return "**"
    if p_value <= 0.05:
        return "*"
    return ""


def run_anova(
    observations: Iterable[Observation],
    *,
    control_label: str | None = None,
    include_control: bool = True,
) -> list[AnovaResult]:
    """
    One-way ANOVA per parameter.

    This operates on per-well values (after outlier removal).
    When `include_control=False`, control wells are excluded from the analysis
    (for flexibility, usage currently not planned).
    """
    rows: list[dict[str, object]] = []
    for obs in observations:
        if obs.value is None:
            continue
        if not include_control and obs.is_control:
            continue
        if (
            control_label is not None
            and obs.condition_label == control_label
            and not include_control
        ):
            continue
        rows.append(
            {
                "param": obs.param,
                "condition": obs.condition_label,
                "value": float(obs.value),
            }
        )

    if not rows:
        return []

    df = pd.DataFrame.from_records(rows)
    results: list[AnovaResult] = []
    for param, group_df in cast(Any, df).groupby("param", sort=True):
        try:
            if len(set(group_df["condition"])) < 2:
                results.append(AnovaResult(param=str(param), p_value=None))
                continue
            model = ols("value ~ C(condition)", data=group_df).fit()
            table = anova_lm(model, typ=2)
            table_any = cast(Any, table)
            p_value_raw = table_any.loc["C(condition)", "PR(>F)"]
            results.append(AnovaResult(param=str(param), p_value=float(p_value_raw)))
        except Exception:  # noqa: BLE001
            results.append(AnovaResult(param=str(param), p_value=None))
    return results


def run_tukey_pairwise_against_control(
    observations: Iterable[Observation],
    *,
    control_label: str,
) -> list[TukeyPairwiseResult]:
    """
    Compute Tukey-Kramer HSD p-values per (param, control vs condition).

    This runs Tukey on pairwise subsets consisting of (control + one condition),
    like in NeurotoxMEA, rather than a single multi-group Tukey run.
    """
    rows: list[dict[str, object]] = []
    for obs in observations:
        if obs.value is None:
            continue
        rows.append(
            {
                "param": obs.param,
                "condition": obs.condition_label,
                "value": float(obs.value),
            }
        )

    if not rows:
        return []

    df = pd.DataFrame.from_records(rows)
    if control_label not in set(df["condition"]):
        raise ValueError(f"control_label '{control_label}' is not present in the observations")

    results: list[TukeyPairwiseResult] = []
    for param, group_df in cast(Any, df).groupby("param", sort=True):
        control_values = group_df[group_df["condition"] == control_label]["value"]
        if control_values.size < 2:
            continue

        conditions = sorted(set(group_df["condition"]) - {control_label})
        for condition in conditions:
            subset = group_df[group_df["condition"].isin([control_label, condition])]
            if len(set(subset["condition"])) < 2:
                continue
            if subset[subset["condition"] == condition]["value"].size < 2:
                continue

            try:
                tukey = pairwise_tukeyhsd(endog=subset["value"], groups=subset["condition"])
                pvalues = cast(Any, getattr(tukey, "pvalues", None))
                p_value = float(pvalues[0]) if pvalues is not None and len(pvalues) else None
            except Exception:  # noqa: BLE001
                p_value = None

            results.append(
                TukeyPairwiseResult(
                    param=str(param),
                    control=control_label,
                    condition=str(condition),
                    p_value=p_value,
                    stars=p_value_to_stars(p_value),
                )
            )

    return results
