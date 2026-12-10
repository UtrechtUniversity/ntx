from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import plotly.graph_objects as go

from ntx.analysis.dtos import (
    AggregateRecord,
    AnalysisPipelineResult,
    ConditionInfo,
    Observation,
    ParamInfo,
)
from ntx.analysis.stats import run_tukey_pairwise_against_control

from .contracts import PlotlyCard, PlotlyFigure
from .serialize import serialize_figure
from .text import escape_plot_text
from .theme import DEFAULT_PLOTLY_CONFIG, apply_theme

HOVER_TEMPLATE = "%{x}<br>%{y:.2f}%<extra></extra>"
JITTER_HOVER_TEMPLATE = "%{x}<br>Well: %{customdata}<br>%{y:.2f}%<extra></extra>"

# Fixed palette for coloring individual experiments' dots when
# color_by_experiment is on. Assigned cyclically by sorted experiment_id, so
# a given experiment gets the same color across every card in the report.
EXPERIMENT_COLOR_PALETTE = [
    "#1f77b4",
    "#ff7f0e",
    "#2ca02c",
    "#d62728",
    "#9467bd",
    "#8c564b",
    "#e377c2",
    "#7f7f7f",
    "#bcbd22",
    "#17becf",
]


def build_activity_comparison_cards(
    result: AnalysisPipelineResult,
    *,
    params: Sequence[str],
    activity_comparison_mode: Literal["bar", "jitter"] = "bar",
    color_by_experiment: bool = False,
) -> list[PlotlyCard]:
    if not params or not result.labels.params:
        return []

    param_lookup = {param.key: param for param in result.labels.params}
    requested_params: list[ParamInfo] = []
    for param_key in params:
        param = param_lookup.get(param_key)
        if param is None:
            raise ValueError(f"Unknown parameter requested for activity comparison: {param_key}")
        requested_params.append(param)
    requested_param_keys = {param.key for param in requested_params}

    conditions = sorted(result.labels.conditions, key=_condition_sort_key)
    aggregates = {
        (record.condition_label, record.param): record
        for record in result.aggregates
        if record.div == 0 and record.param in requested_param_keys
    }
    observations_by_param_condition: dict[str, dict[str, list[Observation]]] = {}
    div0_experiment_ids: set[int] = set()
    for obs in result.post_outlier:
        if obs.div != 0 or obs.value is None or obs.param not in requested_param_keys:
            continue
        observations_by_param_condition.setdefault(obs.param, {}).setdefault(
            obs.condition_label, []
        ).append(obs)
        div0_experiment_ids.add(obs.experiment_id)

    experiment_color_map: dict[int, str] = {}
    experiment_legend: list[dict[str, Any]] = []
    if color_by_experiment:
        experiment_color_map = {
            experiment_id: EXPERIMENT_COLOR_PALETTE[index % len(EXPERIMENT_COLOR_PALETTE)]
            for index, experiment_id in enumerate(sorted(div0_experiment_ids))
        }
        # Same legend data is attached to every jitter card below - the
        # experiment set doesn't vary per card, so the frontend renders one
        # shared legend outside the plot frames rather than repeating it
        # inside each individual chart.
        experiment_legend = [
            {"experiment_id": experiment_id, "label": f"Experiment {experiment_id}", "color": color}
            for experiment_id, color in experiment_color_map.items()
        ]

    # One panel per (chemical, mapped control) keeps each chart to a short,
    # readable dose series paired with only the control relevant to its
    # treatments.
    panels = _group_conditions_for_panels(conditions, result.labels.control_map)
    treatments_by_control: dict[str, set[str]] = {}
    for panel in panels:
        if panel.control_label is None:
            continue
        panel_treatments = treatments_by_control.setdefault(panel.control_label, set())
        for condition in panel.conditions:
            if not condition.is_control:
                panel_treatments.add(condition.label)

    cards: list[PlotlyCard] = []
    card_order = 0
    for param in requested_params:
        param_observations_by_condition = observations_by_param_condition.get(param.key, {})

        # Run Tukey once per (param, control_label) across only the treatments
        # mapped to that control. run_tukey_pairwise_against_control subsets to
        # (control_label, condition) pairwise either way, so grouping by control
        # avoids redundant runs across chemicals sharing a control while never
        # testing a treatment against another experiment's control.
        significance_stars_by_condition: dict[str, str] = {}
        if activity_comparison_mode == "jitter":
            significance_stars_by_condition = _build_condition_significance_stars(
                param_observations_by_condition,
                treatments_by_control,
                param.key,
            )

        for panel_index, panel in enumerate(panels):
            panel_condition_labels = {c.label for c in panel.conditions}
            significance_stars = {
                condition_label: stars
                for condition_label, stars in significance_stars_by_condition.items()
                if condition_label in panel_condition_labels
            }
            panel_observations = {
                condition.label: param_observations_by_condition.get(condition.label, [])
                for condition in panel.conditions
            }
            panel_stats = _collect_panel_stats(panel, param.key, aggregates=aggregates)

            fig = _build_param_figure(
                panel,
                panel_stats=panel_stats,
                panel_observations=panel_observations,
                activity_comparison_mode=activity_comparison_mode,
                significance_stars=significance_stars,
                color_by_experiment=color_by_experiment,
                experiment_color_map=experiment_color_map,
            )
            figure_json = serialize_figure(fig)
            condition_labels = [escape_plot_text(c.label) for c in panel.conditions]
            title = param.label
            if panel.chemical:
                title = f"{title} \u2014 {panel.chemical}"
            if panel.qualify_control:
                title = f"{title} \u2014 {panel.control_label or 'No control'}"
            cards.append(
                PlotlyCard(
                    # Panels are unique per (chemical, control), so the index is a
                    # collision-free Alpine key.
                    id=f"activity_comparison:{param.key}:{panel_index}",
                    title=title,
                    figure=PlotlyFigure(**figure_json),
                    config=dict(DEFAULT_PLOTLY_CONFIG),
                    meta={
                        "plot_type": "activity_comparison",
                        "card_order": card_order,
                        "param_key": param.key,
                        "condition_labels": condition_labels,
                        "activity_comparison_mode": activity_comparison_mode,
                        "chemical": panel.chemical,
                        "control_label": panel.control_label,
                        "experiment_legend": experiment_legend,
                    },
                )
            )
            card_order += 1
    return cards


@dataclass(frozen=True, slots=True)
class _ConditionPanel:
    chemical: str
    control_label: str | None
    conditions: list[ConditionInfo]
    qualify_control: bool


def _group_conditions_for_panels(
    conditions: list[ConditionInfo],
    control_map: Mapping[str, str],
) -> list[_ConditionPanel]:
    """Group conditions by (chemical, mapped control) for activity-comparison panels.

    Each panel receives only the control mapped to its treatment conditions so
    reference lines/bands and Tukey tests stay paired with the right control.
    When a chemical spans multiple controls (for example mixed-sex cohorts with
    separate controls), it is split into one panel per control and marked so the
    title distinguishes the panels. If there are no non-control
    conditions at all, everything is returned as one unlabeled panel rather than
    producing zero cards.
    """
    control_conditions = sorted(
        (c for c in conditions if c.is_control),
        key=_condition_sort_key,
    )
    control_by_label = {c.label: c for c in control_conditions}
    sole_control_label = control_conditions[0].label if len(control_conditions) == 1 else None
    treatment_conditions = [c for c in conditions if not c.is_control]

    if not treatment_conditions:
        return [
            _ConditionPanel(
                chemical="",
                control_label=sole_control_label,
                conditions=control_conditions,
                qualify_control=False,
            )
        ]

    chemicals_in_order: list[str] = []
    by_chemical: dict[str, dict[str | None, list[ConditionInfo]]] = {}
    for condition in treatment_conditions:
        mapped_control = control_map.get(condition.label)
        if mapped_control in control_by_label:
            resolved_control: str | None = mapped_control
        elif mapped_control is None and sole_control_label is not None:
            resolved_control = sole_control_label
        else:
            resolved_control = None

        chemical = condition.chemical
        if chemical not in by_chemical:
            chemicals_in_order.append(chemical)
            by_chemical[chemical] = {}
        by_chemical[chemical].setdefault(resolved_control, []).append(condition)

    panels: list[_ConditionPanel] = []
    for chemical in chemicals_in_order:
        control_buckets = by_chemical[chemical]
        qualify_control = len(control_buckets) > 1
        ordered_controls = sorted(
            control_buckets,
            key=lambda label: (
                (0, _condition_sort_key(control_by_label[label]))
                if label is not None and label in control_by_label
                else (1, (1, "", "", float("inf"), ""))
            ),
        )
        for control_label in ordered_controls:
            group_conditions = list(control_buckets[control_label])
            if control_label is not None and control_label in control_by_label:
                group_conditions.append(control_by_label[control_label])
            group_conditions.sort(key=_condition_sort_key)
            panels.append(
                _ConditionPanel(
                    chemical=chemical,
                    control_label=control_label,
                    conditions=group_conditions,
                    qualify_control=qualify_control,
                )
            )
    return panels


def _collect_panel_stats(
    panel: _ConditionPanel,
    param_key: str,
    *,
    aggregates: Mapping[tuple[str, str], AggregateRecord],
) -> dict[str, tuple[float | None, float | None]]:
    """Precompute (mean, sem) per condition on the panel from pipeline aggregates."""
    stats: dict[str, tuple[float | None, float | None]] = {}
    for condition in panel.conditions:
        record = aggregates.get((condition.label, param_key))
        stats[condition.label] = (record.mean, record.sem) if record is not None else (None, None)
    return stats


def _build_condition_significance_stars(
    observations_by_condition: Mapping[str, list[Observation]],
    treatments_by_control: Mapping[str, set[str]],
    param_key: str,
) -> dict[str, str]:
    if not observations_by_condition or not treatments_by_control:
        return {}

    stars_by_condition: dict[str, str] = {}
    for control_label, treatment_labels in treatments_by_control.items():
        if not treatment_labels:
            continue
        control_observations = observations_by_condition.get(control_label)
        if not control_observations or len(control_observations) < 2:
            continue

        group_observations = list(control_observations)
        for treatment_label in sorted(treatment_labels):
            group_observations.extend(observations_by_condition.get(treatment_label, ()))
        if len(group_observations) == len(control_observations):
            continue

        try:
            results = run_tukey_pairwise_against_control(
                group_observations,
                control_label=control_label,
            )
        except ValueError:
            continue

        for result in results:
            if result.param != param_key or result.condition not in treatment_labels:
                continue
            if result.stars:
                stars_by_condition[result.condition] = result.stars
    return stars_by_condition


def _build_param_figure(
    panel: _ConditionPanel,
    *,
    panel_stats: Mapping[str, tuple[float | None, float | None]],
    panel_observations: Mapping[str, list[Observation]],
    activity_comparison_mode: Literal["bar", "jitter"] = "bar",
    significance_stars: Mapping[str, str] | None = None,
    color_by_experiment: bool = False,
    experiment_color_map: Mapping[int, str] | None = None,
) -> go.Figure:
    fig = go.Figure()
    apply_theme(fig)

    if activity_comparison_mode == "jitter":
        return _build_jitter_figure(
            panel,
            panel_stats=panel_stats,
            panel_observations=panel_observations,
            significance_stars=significance_stars or {},
            color_by_experiment=color_by_experiment,
            experiment_color_map=experiment_color_map or {},
        )

    x_labels: list[str] = []
    for condition in panel.conditions:
        condition_label = escape_plot_text(condition.label)
        raw_mean, raw_sem = panel_stats.get(condition.label, (None, None))

        mean = raw_mean * 100 if raw_mean is not None else None
        sem = raw_sem * 100 if raw_sem is not None else None

        x_labels.append(condition_label)
        fig.add_trace(
            go.Bar(
                name=condition_label,
                x=[condition_label],
                y=[mean],
                error_y={"type": "data", "array": [sem], "visible": True},
                hovertemplate=HOVER_TEMPLATE,
            )
        )

    fig.update_layout(barmode="group", showlegend=False)
    fig.update_xaxes(
        categoryorder="array",
        categoryarray=x_labels,
        tickangle=-45,
        tickfont=dict(size=10),
        automargin=True,
    )
    fig.update_yaxes(
        title_text="Treatment response (%)",
        rangemode="tozero",
        tickfont=dict(size=10),
        automargin=True,
    )
    return fig


def _build_jitter_figure(
    panel: _ConditionPanel,
    *,
    panel_stats: Mapping[str, tuple[float | None, float | None]],
    panel_observations: Mapping[str, list[Observation]],
    significance_stars: Mapping[str, str],
    color_by_experiment: bool = False,
    experiment_color_map: Mapping[int, str] | None = None,
) -> go.Figure:
    fig = go.Figure()
    apply_theme(fig)

    DOT_COLOR = "rgba(100, 100, 100, 0.6)"
    DOT_SIZE = 3
    MEAN_COLOR = "#e2231a"
    MEAN_HALF_WIDTH = 0.22
    REF_LINE_COLOR = "rgba(30, 30, 30, 0.55)"
    REF_BAND_COLOR = "rgba(30, 30, 30, 0.10)"

    min_y = 0.0
    max_y = 0.0
    has_y_data = False

    # Control reference: real control mean (dotted line) +/- SEM (shaded band),
    # drawn first so the dots and mean bars sit on top of it.
    if panel.control_label is not None:
        raw_control_mean, raw_control_sem = panel_stats.get(panel.control_label, (None, None))
        if raw_control_mean is not None:
            control_mean = raw_control_mean * 100
            control_sem = (raw_control_sem or 0) * 100
            fig.add_hline(
                y=control_mean,
                line_dash="dot",
                line_color=REF_LINE_COLOR,
                line_width=1,
            )
            if control_sem:
                fig.add_hrect(
                    y0=control_mean - control_sem,
                    y1=control_mean + control_sem,
                    fillcolor=REF_BAND_COLOR,
                    line_width=0,
                    layer="below",
                )
            min_y = min(min_y, control_mean - control_sem)
            max_y = max(max_y, control_mean + control_sem)
            has_y_data = True

    labels: list[str] = []
    pending_stars: list[tuple[int, str, float | None]] = []
    experiment_color_map = experiment_color_map or {}
    for idx, condition in enumerate(panel.conditions):
        label = escape_plot_text(condition.label)
        labels.append(label)
        observations = [
            obs for obs in panel_observations.get(condition.label, []) if obs.value is not None
        ]

        if observations and color_by_experiment:
            # One trace per experiment within this condition, each colored
            # from the shared experiment_color_map so a given experiment's
            # color stays consistent across every condition/panel.
            obs_by_experiment: dict[int, list[tuple[float, str]]] = {}
            for obs in observations:
                assert obs.value is not None
                obs_by_experiment.setdefault(obs.experiment_id, []).append(
                    (obs.value * 100, escape_plot_text(obs.well))
                )
            for experiment_id in sorted(obs_by_experiment):
                points_for_experiment = obs_by_experiment[experiment_id]
                y_values_for_experiment = [value for value, _well in points_for_experiment]
                wells_for_experiment = [well for _value, well in points_for_experiment]
                fig.add_trace(
                    go.Box(
                        name=f"Experiment {experiment_id}",
                        x=[label] * len(y_values_for_experiment),
                        y=y_values_for_experiment,
                        customdata=wells_for_experiment,
                        boxpoints="all",
                        jitter=0.5,
                        pointpos=0,
                        width=0.6,
                        marker={
                            "size": DOT_SIZE,
                            "color": experiment_color_map.get(experiment_id, DOT_COLOR),
                            "line": {"width": 0},
                        },
                        line={"color": "rgba(0,0,0,0)"},
                        fillcolor="rgba(0,0,0,0)",
                        showlegend=False,
                        hoveron="points",
                        hovertemplate=(
                            f"%{{x}}<br>Experiment {experiment_id}<br>"
                            "Well: %{customdata}<br>%{y:.2f}%<extra></extra>"
                        ),
                    )
                )
            y_values = [value for points in obs_by_experiment.values() for value, _well in points]
            min_y = min(min_y, min(y_values))
            max_y = max(max_y, max(y_values))
            has_y_data = True
        elif observations:
            y_values = [obs.value * 100 for obs in observations if obs.value is not None]
            wells = [escape_plot_text(obs.well) for obs in observations if obs.value is not None]
            fig.add_trace(
                go.Box(
                    x=[label] * len(y_values),
                    y=y_values,
                    customdata=wells,
                    boxpoints="all",
                    jitter=0.5,
                    pointpos=0,
                    width=0.6,
                    marker={"size": DOT_SIZE, "color": DOT_COLOR, "line": {"width": 0}},
                    line={"color": "rgba(0,0,0,0)"},
                    fillcolor="rgba(0,0,0,0)",
                    showlegend=False,
                    hoveron="points",
                    hovertemplate=JITTER_HOVER_TEMPLATE,
                )
            )
            min_y = min(min_y, min(y_values))
            max_y = max(max_y, max(y_values))
            has_y_data = True
        else:
            # No data for this condition - add an invisible, data-less trace
            # anyway so the category still appears on the axis (mirrors how
            # bar mode always adds a trace per condition, even with a null
            # mean). Without this, categories with no observations would
            # simply be missing from the axis rather than showing empty.
            fig.add_trace(
                go.Scatter(
                    x=[label],
                    y=[None],
                    mode="markers",
                    marker={"opacity": 0},
                    showlegend=False,
                    hoverinfo="skip",
                )
            )
            y_values = []

        raw_mean, _raw_sem = panel_stats.get(condition.label, (None, None))
        mean = raw_mean * 100 if raw_mean is not None else None
        if mean is not None:
            # Red mean bar, matching the reference figure, instead of a marker.
            # x0/x1 use the loop index as a numeric offset around the category:
            # with categoryorder="array" + categoryarray=labels below, category
            # positions are pinned to this same index order, so idx +/- half
            # width lands exactly on either side of that category's column.
            fig.add_shape(
                type="line",
                x0=idx - MEAN_HALF_WIDTH,
                x1=idx + MEAN_HALF_WIDTH,
                y0=mean,
                y1=mean,
                line={"color": MEAN_COLOR, "width": 3},
            )
            min_y = min(min_y, mean)
            max_y = max(max_y, mean)
            has_y_data = True

        star_text = significance_stars.get(condition.label)
        if star_text and not condition.is_control:
            column_values = [*y_values, *([mean] if mean is not None else [])]
            column_top = max(column_values) if column_values else None
            pending_stars.append((idx, star_text, column_top))

    if pending_stars:
        data_span = max_y - min_y
        bracket_offset = max(data_span * 0.06, 5.0)
        for idx, star_text, column_top in pending_stars:
            base_y = column_top if column_top is not None else max_y
            bracket_y = base_y + bracket_offset
            fig.add_shape(
                type="line",
                x0=idx - MEAN_HALF_WIDTH,
                x1=idx + MEAN_HALF_WIDTH,
                y0=bracket_y,
                y1=bracket_y,
                line={"color": "#334155", "width": 1},
            )
            fig.add_annotation(
                x=idx,
                y=bracket_y,
                text=star_text,
                showarrow=False,
                yshift=8,
                font={"size": 11, "color": "#0f172a"},
                xanchor="center",
                yanchor="bottom",
            )
            max_y = max(max_y, bracket_y + bracket_offset * 1.5)
            has_y_data = True

    y_range: list[float] | None = None
    if has_y_data:
        final_span = max(max_y - min_y, 1.0)
        y_min = min_y - final_span * 0.08 if min_y < 0 else 0.0
        y_max = max_y + max(final_span * 0.12, 5.0)
        y_range = [y_min, y_max]

    fig.update_layout(
        showlegend=False,
        margin={"l": 60, "r": 20, "t": 20, "b": 110},
        font={"size": 11},
    )
    fig.update_xaxes(
        title_text="Condition",
        # Categories now come directly from each trace's x-values (the
        # condition labels themselves), same as bar mode - no separate
        # tickvals/ticktext array to fall out of sync with the data when
        # the number of conditions changes between renders (e.g. switching
        # between "All experiments" and one experiment). categoryarray only
        # pins the display order to match the idx used for the mean-bar and
        # significance-bracket shapes above.
        categoryorder="array",
        categoryarray=labels,
        tickangle=-30,
        tickfont={"size": 11},
        title_font={"size": 12},
        automargin=True,
    )
    fig.update_yaxes(
        title_text="Treatment response (%)",
        rangemode="tozero",
        tickfont={"size": 11},
        title_font={"size": 12},
        range=y_range,
        automargin=True,
    )
    return fig


def _condition_sort_key(info: ConditionInfo) -> tuple[int, str, str, float, str]:
    concentration = float(info.concentration) if info.concentration is not None else float("inf")
    sex_prefix = info.sex_prefix or ""
    return (0 if info.is_control else 1, sex_prefix, info.chemical, concentration, info.label)
