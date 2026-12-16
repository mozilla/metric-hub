from typing import Any

import attr

from .aggregation import (
    DEFAULT_KEEP_NULLS,
    Aggregation,
    AnyOf,
    BucketedAggregation,
    ColumnForm,
    ColumnReference,
    aggregation_bucketed,
    column_source,
    is_binary,
)
from .config import ConfigCollection
from .data_source import render_from_expr_for_dataset
from .definition import DefinitionSpec
from .errors import DefinitionNotFound
from .metric import MetricDefinition
from .project import ProjectConfiguration


@attr.s(auto_attribs=True, frozen=True)
class AggregationSource:
    data_source: str
    from_expression: str
    client_id_column: str
    group_id_column: str
    analysis_units: tuple[str, ...]
    submission_date_column: str
    columns: tuple[str, ...]
    from_expression_template: str | None = None
    default_dataset: str | None = None

    def from_expr_for(self, dataset: str | None) -> str:
        """Renders ``from_expression_template`` for the given dataset.

        Falls back to ``default_dataset`` when ``dataset`` is None. A source with
        no ``{dataset}`` placeholder, or no ``from_expression_template`` at all,
        renders to its ``from_expression`` unchanged.
        """
        if self.from_expression_template is None:
            return self.from_expression
        return render_from_expr_for_dataset(
            self.data_source, self.from_expression_template, self.default_dataset, dataset
        )


@attr.s(auto_attribs=True, frozen=True)
class AggregationMetric:
    name: str
    data_source: str
    aggregation: BucketedAggregation
    cumulative_window: int | None
    incremental_window: int | None
    repeat_windows: bool
    is_binary: bool
    winsorize_quantile: int | float | None
    winsorize_threshold: int | float | None


@attr.s(auto_attribs=True, frozen=True)
class AggregationRatio:
    name: str
    numerator: str
    denominator: str


@attr.s(auto_attribs=True, frozen=True)
class AggregationPlan:
    sources: dict[str, AggregationSource]
    metrics: dict[str, AggregationMetric]
    ratios: dict[str, AggregationRatio]
    missing: list[str]


@attr.s(auto_attribs=True, frozen=True)
class _ResolvedMetric:
    name: str
    data_source_name: str
    aggregation: BucketedAggregation
    columns: set[str]
    cumulative_window: int | None
    incremental_window: int | None
    repeat_windows: bool
    is_binary: bool
    winsorize_quantile: int | float | None
    winsorize_threshold: int | float | None


def _condition_columns(condition: Any) -> set[str]:
    if isinstance(condition, AnyOf):
        return {column_source(clause.column) for clause in condition.clauses}
    return {column_source(condition.column)}


def _metric_columns(metric: MetricDefinition) -> set[str]:
    columns: set[str] = set()
    if metric.column is not None:
        columns.add(column_source(metric.column))
    for condition in metric.conditions:
        columns |= _condition_columns(condition)
    return columns


def _projected_column(column: str) -> str:
    return column.replace(".", "__")


def _column_select_item(column: str) -> str:
    projected = _projected_column(column)
    if projected == column:
        return column
    return f"{column} AS {projected}"


def _validate_no_column_collisions(data_source_name: str, columns: set[str]) -> None:
    projected_to_column: dict[str, str] = {}
    for column in sorted(columns):
        projected = _projected_column(column)
        if projected in projected_to_column:
            raise ValueError(
                f"data source '{data_source_name}': columns '{projected_to_column[projected]}' "
                f"and '{column}' both project to '{projected}'"
            )
        projected_to_column[projected] = column


def _project_column_reference(column: ColumnReference) -> ColumnReference:
    if isinstance(column, ColumnForm):
        if column.map is not None:
            return attr.evolve(column, map=_projected_column(column.map))
        return attr.evolve(column, json=_projected_column(str(column.json)))
    return _projected_column(column)


def _project_condition(condition: Any) -> Any:
    if isinstance(condition, AnyOf):
        return attr.evolve(
            condition,
            clauses=[
                attr.evolve(clause, column=_project_column_reference(clause.column))
                for clause in condition.clauses
            ],
        )
    return attr.evolve(condition, column=_project_column_reference(condition.column))


def _resolve_metric(name: str, metric: MetricDefinition) -> _ResolvedMetric:
    if metric.data_source is None or metric.aggregation is None:
        raise ValueError(f"nimbus metric '{name}' is missing data_source or aggregation")
    projected_column = None if metric.column is None else _project_column_reference(metric.column)
    projected_conditions = [_project_condition(condition) for condition in metric.conditions]
    bucketed = aggregation_bucketed(
        metric.aggregation,
        projected_column,
        projected_conditions,
        metric.within_days,
        metric.threshold,
        metric.scale,
        metric.keep_nulls if metric.keep_nulls is not None else DEFAULT_KEEP_NULLS,
        metric.encoding,
    )
    return _ResolvedMetric(
        name=name,
        data_source_name=metric.data_source.name,
        aggregation=bucketed,
        columns=_metric_columns(metric),
        cumulative_window=metric.cumulative_window,
        incremental_window=metric.incremental_window,
        repeat_windows=metric.repeat_windows,
        is_binary=is_binary(metric.aggregation, metric.threshold),
        winsorize_quantile=metric.winsorize_quantile,
        winsorize_threshold=metric.winsorize_threshold,
    )


def _resolve_data_source(
    data_source_name: str, app_name: str, configs: ConfigCollection, columns: set[str]
) -> AggregationSource:
    data_source_definition = configs.get_nimbus_data_source_definition(data_source_name, app_name)
    if data_source_definition is None:
        raise DefinitionNotFound(
            f"No data source '{data_source_name}' defined for app '{app_name}'"
        )
    data_source = data_source_definition.resolve(
        DefinitionSpec(), ProjectConfiguration(app_name=app_name), configs
    )
    return AggregationSource(
        data_source=data_source_name,
        from_expression=data_source.from_expr_for(None),
        from_expression_template=data_source.from_expression,
        default_dataset=data_source.default_dataset,
        client_id_column=data_source.client_id_column,
        group_id_column=data_source.group_id_column,
        analysis_units=tuple(unit.value for unit in data_source.analysis_units),
        submission_date_column=data_source.submission_date_column,
        columns=tuple(_column_select_item(column) for column in sorted(columns)),
    )


def aggregation_plan(
    configs: ConfigCollection, app_name: str, metric_names: list[str]
) -> AggregationPlan:
    missing: list[str] = []
    resolved: list[_ResolvedMetric] = []
    resolved_names: set[str] = set()

    metric_cache: dict[str, MetricDefinition | None] = {}

    def get_metric(name: str) -> MetricDefinition | None:
        if name not in metric_cache:
            metric_cache[name] = configs.get_nimbus_metric_definition(name, app_name)
        return metric_cache[name]

    def resolvable_component(name: str) -> MetricDefinition | None:
        metric = get_metric(name)
        if metric is None or metric.aggregation == Aggregation.RATIO:
            return None
        return metric

    def commit_component(name: str, metric: MetricDefinition) -> None:
        if name in resolved_names:
            return
        resolved.append(_resolve_metric(name, metric))
        resolved_names.add(name)

    ratios: dict[str, AggregationRatio] = {}
    for name in sorted(metric_names):
        metric = get_metric(name)
        if metric is None:
            missing.append(name)
        elif metric.aggregation == Aggregation.RATIO:
            numerator = metric.numerator or ""
            denominator = metric.denominator or ""
            numerator_metric = resolvable_component(numerator)
            denominator_metric = resolvable_component(denominator)
            if numerator_metric is not None and denominator_metric is not None:
                commit_component(numerator, numerator_metric)
                commit_component(denominator, denominator_metric)
                ratios[name] = AggregationRatio(
                    name=name, numerator=numerator, denominator=denominator
                )
            else:
                missing.append(name)
        else:
            commit_component(name, metric)

    columns_by_source: dict[str, set[str]] = {}
    for resolved_metric in resolved:
        columns_by_source.setdefault(resolved_metric.data_source_name, set()).update(
            resolved_metric.columns
        )

    for data_source_name, columns in columns_by_source.items():
        _validate_no_column_collisions(data_source_name, columns)

    sources = {
        data_source_name: _resolve_data_source(
            data_source_name, app_name, configs, columns_by_source[data_source_name]
        )
        for data_source_name in sorted(columns_by_source)
    }

    metrics = {
        resolved_metric.name: AggregationMetric(
            name=resolved_metric.name,
            data_source=resolved_metric.data_source_name,
            aggregation=resolved_metric.aggregation,
            cumulative_window=resolved_metric.cumulative_window,
            incremental_window=resolved_metric.incremental_window,
            repeat_windows=resolved_metric.repeat_windows,
            is_binary=resolved_metric.is_binary,
            winsorize_quantile=resolved_metric.winsorize_quantile,
            winsorize_threshold=resolved_metric.winsorize_threshold,
        )
        for resolved_metric in sorted(resolved, key=lambda m: m.name)
    }

    return AggregationPlan(sources=sources, metrics=metrics, ratios=ratios, missing=missing)
