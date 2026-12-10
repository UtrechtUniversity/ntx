from __future__ import annotations

import json
from typing import Sequence

import pytest
from django.urls import reverse

from .analysis.pipeline import run_experiment_analysis
from .exposure_types import ExposureType
from .models import (
    Chemical,
    ConcentrationUnit,
    Condition,
    Experiment,
    NeuronalMetricsFrame,
    Project,
)
from .reports.plotly.activity_comparison import build_activity_comparison_cards
from .reports.service import (
    _filter_result_for_condition_selection,
    build_project_report_payload,
)

pytestmark = pytest.mark.django_db


def _metrics_payload(
    *,
    wells: list[str],
    params: list[str],
    ratios: Sequence[Sequence[float | int | None]],
) -> dict:
    baseline = [[1.0 for _ in wells] for _ in params]
    exposure: list[list[float | int | None]] = []
    for ratio_row in ratios:
        exposure.append([None if value is None or value == -1 else value for value in ratio_row])

    return {
        "params": params,
        "wells": wells,
        "baseline": baseline,
        "exposure": exposure,
        "ratio": ratios,
    }


def _qc_payload(
    *,
    wells: list[str],
    active_electrodes: list[float | int | None] | None = None,
    network_bursts: list[float | int | None] | None = None,
) -> dict:
    if active_electrodes is None:
        active_electrodes = [5 for _ in wells]
    if network_bursts is None:
        network_bursts = [21 for _ in wells]

    return {
        "wells": wells,
        "number_of_active_electrodes": active_electrodes,
        "number_of_bursting_electrodes": [0 for _ in wells],
        "number_network_bursts_baseline": network_bursts,
    }


def test_build_activity_comparison_plot_orders_and_scales_values():
    project = Project.objects.create(name="Report Plot Project")
    unit = ConcentrationUnit.objects.create(name="uM", symbol="uM", slug="um")
    chemical = Chemical.objects.create(name="ChemA")
    control = Chemical.objects.create(name="DMSO")

    experiment = Experiment.objects.create(
        project=project,
        code="EXP-REPORT",
        type=ExposureType.ACUTE,
        default_concentration_unit=unit,
    )
    Condition.objects.create(
        experiment=experiment,
        name="Control",
        chemical=control,
        concentration=None,
        unit=unit,
        is_control=True,
        wells=["A1", "A2"],
    )
    Condition.objects.create(
        experiment=experiment,
        name="0.1 uM",
        chemical=chemical,
        concentration="0.1",
        unit=unit,
        is_control=False,
        wells=["A3", "A4"],
    )
    Condition.objects.create(
        experiment=experiment,
        name="1 uM",
        chemical=chemical,
        concentration="1",
        unit=unit,
        is_control=False,
        wells=["A5", "A6"],
    )
    Condition.objects.create(
        experiment=experiment,
        name="10 uM",
        chemical=chemical,
        concentration="10",
        unit=unit,
        is_control=False,
        wells=["A7", "A8"],
    )
    Condition.objects.create(
        experiment=experiment,
        name="100 uM",
        chemical=chemical,
        concentration="100",
        unit=unit,
        is_control=False,
        wells=["A9", "A10"],
    )

    wells = ["A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8", "A9", "A10"]
    params = ["number_of_spikes", "isi_coefficient_of_variation"]
    ratios = [
        [1, 1, 2, 2, 3, 3, 4, 4, 5, 5],  # number_of_spikes
        [1, 1, 1.5, 1.5, 2, 2, 2.5, 2.5, 3, 3],  # isi_coefficient_of_variation
    ]

    NeuronalMetricsFrame.objects.create(
        experiment=experiment,
        div=0,
        metrics_json=_metrics_payload(wells=wells, params=params, ratios=ratios),
        qc_json=_qc_payload(wells=wells),
    )

    result = run_experiment_analysis([experiment.id])
    cards = build_activity_comparison_cards(
        result,
        params=["number_of_spikes", "isi_coefficient_of_variation"],
    )
    assert len(cards) == 2

    card = next(entry for entry in cards if entry.meta.get("param_key") == "number_of_spikes")
    assert card.figure is not None

    series_names = [trace.get("name") for trace in card.figure.data]
    assert series_names == [
        "DMSO (control)",
        "ChemA 0.1 uM",
        "ChemA 1 uM",
        "ChemA 10 uM",
        "ChemA 100 uM",
    ]

    record = next(
        agg
        for agg in result.aggregates
        if agg.div == 0
        and agg.param == "number_of_spikes"
        and agg.condition_label == "ChemA 0.1 uM"
    )
    trace = next(t for t in card.figure.data if t.get("name") == "ChemA 0.1 uM")
    assert record.mean is not None
    assert record.sem is not None
    assert trace["y"][0] == pytest.approx(record.mean * 100)
    assert trace["error_y"]["array"][0] == pytest.approx(record.sem * 100)
    json.dumps(card.model_dump(mode="json", exclude_none=True))


def test_build_activity_comparison_plot_rejects_unknown_param():
    project = Project.objects.create(name="Report Plot Unknown Section Project")
    unit = ConcentrationUnit.objects.create(name="uM", symbol="uM", slug="um")
    control = Chemical.objects.create(name="DMSO")

    experiment = Experiment.objects.create(
        project=project,
        code="EXP-UNKNOWN-SECTION",
        type=ExposureType.ACUTE,
        default_concentration_unit=unit,
    )
    Condition.objects.create(
        experiment=experiment,
        name="Control",
        chemical=control,
        concentration=None,
        unit=unit,
        is_control=True,
        wells=["A1"],
    )
    NeuronalMetricsFrame.objects.create(
        experiment=experiment,
        div=0,
        metrics_json=_metrics_payload(
            wells=["A1"],
            params=["number_of_spikes"],
            ratios=[[1]],
        ),
        qc_json=_qc_payload(wells=["A1"]),
    )

    result = run_experiment_analysis([experiment.id])
    with pytest.raises(ValueError, match="Unknown parameter requested for activity comparison"):
        build_activity_comparison_cards(result, params=["not_a_param"])


def test_project_report_payload_includes_activity_comparison_plot():
    project = Project.objects.create(name="Report Service Project")
    unit = ConcentrationUnit.objects.create(name="uM", symbol="uM", slug="um")
    chemical = Chemical.objects.create(name="ChemA")
    control = Chemical.objects.create(name="DMSO")

    experiment = Experiment.objects.create(
        project=project,
        code="EXP-SERVICE",
        type=ExposureType.ACUTE,
        default_concentration_unit=unit,
    )
    Condition.objects.create(
        experiment=experiment,
        name="Control",
        chemical=control,
        concentration=None,
        unit=unit,
        is_control=True,
        wells=["A1"],
    )
    Condition.objects.create(
        experiment=experiment,
        name="0.1 uM",
        chemical=chemical,
        concentration="0.1",
        unit=unit,
        is_control=False,
        wells=["A2"],
    )
    NeuronalMetricsFrame.objects.create(
        experiment=experiment,
        div=0,
        metrics_json=_metrics_payload(
            wells=["A1", "A2"],
            params=["number_of_spikes"],
            ratios=[[1, 2]],
        ),
        qc_json=_qc_payload(wells=["A1", "A2"]),
    )

    payload = build_project_report_payload(
        project,
        plot="activity_comparison",
        params=["number_of_spikes"],
    )
    assert payload["version"] == 1
    assert payload["cards"]
    assert payload["selected_params"] == ["number_of_spikes"]
    card = payload["cards"][0]
    assert card["type"] == "plotly"
    assert card["figure"]["data"]
    assert card["figure"]["layout"]


def test_project_report_payload_uses_standard_default_param_selection():
    project = Project.objects.create(name="Report Service Defaults Project")
    unit = ConcentrationUnit.objects.create(name="uM", symbol="uM", slug="um")
    chemical = Chemical.objects.create(name="ChemA")
    control = Chemical.objects.create(name="DMSO")

    experiment = Experiment.objects.create(
        project=project,
        code="EXP-SERVICE-DEFAULTS",
        type=ExposureType.ACUTE,
        default_concentration_unit=unit,
    )
    Condition.objects.create(
        experiment=experiment,
        name="Control",
        chemical=control,
        concentration=None,
        unit=unit,
        is_control=True,
        wells=["A1"],
    )
    Condition.objects.create(
        experiment=experiment,
        name="0.1 uM",
        chemical=chemical,
        concentration="0.1",
        unit=unit,
        is_control=False,
        wells=["A2"],
    )

    default_params = [
        "number_of_spikes",
        "number_of_bursts",
        "burst_duration",
        "spikes_per_burst",
        "inter_burst_interval",
        "number_of_network_bursts",
        "network_burst_duration",
        "spikes_per_network_burst",
        "mean_isi_within_network_burst",
        "area_under_normalized_cross_correlation",
    ]
    NeuronalMetricsFrame.objects.create(
        experiment=experiment,
        div=0,
        metrics_json=_metrics_payload(
            wells=["A1", "A2"],
            params=default_params,
            ratios=[[1, 2] for _ in default_params],
        ),
        qc_json=_qc_payload(wells=["A1", "A2"]),
    )

    payload = build_project_report_payload(project, plot="heatmap")
    assert payload["default_selected_params"] == default_params
    assert payload["selected_params"] == default_params


def test_project_report_api_returns_json(admin_client):
    project = Project.objects.create(name="Report API Project")
    unit = ConcentrationUnit.objects.create(name="uM", symbol="uM", slug="um")
    chemical = Chemical.objects.create(name="ChemA")
    control = Chemical.objects.create(name="DMSO")

    experiment = Experiment.objects.create(
        project=project,
        code="EXP-API",
        type=ExposureType.ACUTE,
        default_concentration_unit=unit,
    )
    Condition.objects.create(
        experiment=experiment,
        name="Control",
        chemical=control,
        concentration=None,
        unit=unit,
        is_control=True,
        wells=["A1"],
    )
    Condition.objects.create(
        experiment=experiment,
        name="0.1 uM",
        chemical=chemical,
        concentration="0.1",
        unit=unit,
        is_control=False,
        wells=["A2"],
    )
    NeuronalMetricsFrame.objects.create(
        experiment=experiment,
        div=0,
        metrics_json=_metrics_payload(
            wells=["A1", "A2"],
            params=["number_of_spikes"],
            ratios=[[1, 2]],
        ),
        qc_json=_qc_payload(wells=["A1", "A2"]),
    )

    url = reverse("ntx:project_report_api", kwargs={"slug": project.slug})
    response = admin_client.get(
        url,
        {
            "plot": "activity_comparison",
            "params": "number_of_spikes",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["version"] == 1
    assert payload["cards"]
    assert payload["cards"][0]["type"] == "plotly"
    assert payload["cards"][0]["figure"]["data"]


def test_project_report_payload_applies_chemical_and_concentration_filters_to_cards():
    project = Project.objects.create(name="Report Filtered Cards Project")
    unit = ConcentrationUnit.objects.create(name="uM", symbol="uM", slug="um")
    control = Chemical.objects.create(name="DMSO")
    chem_a = Chemical.objects.create(name="ChemA")
    chem_b = Chemical.objects.create(name="ChemB")

    experiment = Experiment.objects.create(
        project=project,
        code="EXP-MULTI-CHEM-DOSE",
        type=ExposureType.ACUTE,
        default_concentration_unit=unit,
    )
    for name, chemical, concentration, is_control, well in [
        ("Control", control, None, True, "A1"),
        ("ChemA 1 uM", chem_a, "1", False, "A2"),
        ("ChemA 10 uM", chem_a, "10", False, "A3"),
        ("ChemB 1 uM", chem_b, "1", False, "A4"),
    ]:
        Condition.objects.create(
            experiment=experiment,
            name=name,
            chemical=chemical,
            concentration=concentration,
            unit=unit,
            is_control=is_control,
            wells=[well],
        )

    NeuronalMetricsFrame.objects.create(
        experiment=experiment,
        div=0,
        metrics_json=_metrics_payload(
            wells=["A1", "A2", "A3", "A4"],
            params=["number_of_spikes"],
            ratios=[[1, 2, 3, 4]],
        ),
        qc_json=_qc_payload(wells=["A1", "A2", "A3", "A4"]),
    )

    payload = build_project_report_payload(
        project,
        plot="activity_comparison",
        params=["number_of_spikes"],
        chemicals=["ChemA"],
        concentrations=["1 uM"],
    )

    assert payload["selected_chemicals"] == ["ChemA"]
    assert payload["available_concentrations"] == ["1 uM", "10 uM"]
    assert payload["selected_concentrations"] == ["1 uM"]
    assert len(payload["cards"]) == 1
    card = payload["cards"][0]
    assert card["meta"]["chemical"] == "ChemA"
    assert card["meta"]["condition_labels"] == ["DMSO (control)", "ChemA 1 uM"]
    assert [trace["name"] for trace in card["figure"]["data"]] == [
        "DMSO (control)",
        "ChemA 1 uM",
    ]


def test_filter_result_retains_only_relevant_controls_and_control_map_entries():
    project = Project.objects.create(name="Report Multi Control Filter Project")
    unit = ConcentrationUnit.objects.create(name="uM", symbol="uM", slug="um")
    ctrl_dmso = Chemical.objects.create(name="DMSO")
    ctrl_water = Chemical.objects.create(name="Water")
    chem_a = Chemical.objects.create(name="ChemA")
    chem_b = Chemical.objects.create(name="ChemB")

    exp1 = Experiment.objects.create(
        project=project,
        code="EXP-CTRL-1",
        type=ExposureType.ACUTE,
        default_concentration_unit=unit,
    )
    Condition.objects.create(
        experiment=exp1,
        name="Control",
        chemical=ctrl_dmso,
        concentration=None,
        unit=unit,
        is_control=True,
        wells=["A1"],
    )
    Condition.objects.create(
        experiment=exp1,
        name="ChemA 1 uM",
        chemical=chem_a,
        concentration="1",
        unit=unit,
        is_control=False,
        wells=["A2"],
    )
    Condition.objects.create(
        experiment=exp1,
        name="ChemA 10 uM",
        chemical=chem_a,
        concentration="10",
        unit=unit,
        is_control=False,
        wells=["A3"],
    )
    NeuronalMetricsFrame.objects.create(
        experiment=exp1,
        div=0,
        metrics_json=_metrics_payload(
            wells=["A1", "A2", "A3"],
            params=["number_of_spikes"],
            ratios=[[1, 2, 3]],
        ),
        qc_json=_qc_payload(wells=["A1", "A2", "A3"]),
    )

    exp2 = Experiment.objects.create(
        project=project,
        code="EXP-CTRL-2",
        type=ExposureType.ACUTE,
        default_concentration_unit=unit,
    )
    Condition.objects.create(
        experiment=exp2,
        name="Control",
        chemical=ctrl_water,
        concentration=None,
        unit=unit,
        is_control=True,
        wells=["B1"],
    )
    Condition.objects.create(
        experiment=exp2,
        name="ChemB 1 uM",
        chemical=chem_b,
        concentration="1",
        unit=unit,
        is_control=False,
        wells=["B2"],
    )
    NeuronalMetricsFrame.objects.create(
        experiment=exp2,
        div=0,
        metrics_json=_metrics_payload(
            wells=["B1", "B2"],
            params=["number_of_spikes"],
            ratios=[[1, 5]],
        ),
        qc_json=_qc_payload(wells=["B1", "B2"]),
    )

    result = run_experiment_analysis([exp1.id, exp2.id])
    filtered = _filter_result_for_condition_selection(result, {"ChemA 1 uM"})

    assert [c.label for c in filtered.labels.conditions] == ["ChemA 1 uM", "DMSO (control)"]
    assert filtered.labels.control_map == {
        "DMSO (control)": "DMSO (control)",
        "ChemA 1 uM": "DMSO (control)",
    }
    assert {obs.condition_label for obs in filtered.post_outlier} == {
        "ChemA 1 uM",
        "DMSO (control)",
    }
    assert {agg.condition_label for agg in filtered.aggregates} == {
        "ChemA 1 uM",
        "DMSO (control)",
    }
