from __future__ import annotations

import pytest

from .analysis.dtos import Observation
from .analysis.stats import p_value_to_stars, run_tukey_pairwise_against_control


def test_p_value_to_stars_thresholds():
    assert p_value_to_stars(None) == ""
    assert p_value_to_stars(1.0) == ""
    assert p_value_to_stars(0.049) == "*"
    assert p_value_to_stars(0.009) == "**"
    assert p_value_to_stars(0.0009) == "***"


def test_tukey_pairwise_requires_control_label_present():
    observations = [
        Observation(
            experiment_id=1,
            div=0,
            condition_label="A",
            param="mean_firing_rate",
            well="A1",
            value=1.0,
            is_control=False,
            is_knockout=False,
            is_inactive=False,
            is_excluded=False,
        )
    ]
    with pytest.raises(ValueError, match="control_label"):
        run_tukey_pairwise_against_control(observations, control_label="Control")
