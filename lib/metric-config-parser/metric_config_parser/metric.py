import copy
import fnmatch
import re
from collections import defaultdict
from enum import Enum
from textwrap import dedent
from typing import TYPE_CHECKING, Any, Union

import attr
import jinja2
from cattrs.gen import make_dict_structure_fn, override
from mozilla_nimbus_schemas.jetstream import AnalysisBasis

from metric_config_parser.errors import DefinitionNotFound

if TYPE_CHECKING:
    from .analysis import AnalysisSpec
    from .config import ConfigCollection
    from .definition import DefinitionSpecSub
    from .experiment import ExperimentConfiguration
    from .project import ProjectConfiguration

from . import AnalysisUnit
from .aggregation import (
    COLUMN_AGGREGATIONS,
    CONDITION_AGGREGATIONS,
    DATE_COLUMN_AGGREGATIONS,
    DEFAULT_KEEP_NULLS,
    KEEP_NULLS_AGGREGATIONS,
    MAX_WITHIN_DAYS,
    VALUE_AND_CONDITION_AGGREGATIONS,
    Aggregation,
    BucketedAggregation,
    Clause,
    ColumnReference,
    RecencyEncoding,
    Threshold,
    aggregation_bucketed,
    aggregation_select_expression,
    is_binary,
    is_number,
    is_positive_int,
    parse_column,
    parse_condition,
    to_enum,
    validate_column,
)
from .data_source import DataSource, DataSourceReference
from .parameter import ParameterDefinition
from .pre_treatment import PreTreatmentReference
from .statistic import Statistic
from .util import converter, is_valid_slug

DEFAULT_ANALYSIS_BASES = (AnalysisBasis.ENROLLMENTS, AnalysisBasis.EXPOSURES)


class AnalysisPeriod(Enum):
    DAY = "day"
    WEEK = "week"
    DAYS_28 = "days28"
    OVERALL = "overall"
    PREENROLLMENT_WEEK = "preenrollment_week"
    PREENROLLMENT_DAYS_28 = "preenrollment_days28"

    @property
    def mozanalysis_label(self) -> str:
        d = {
            "day": "daily",
            "week": "weekly",
            "days28": "28_day",
            "overall": "overall",
            "preenrollment_week": "preenrollment_weekly",
            "preenrollment_days28": "preenrollment_days28",
        }
        return d[self.value]

    @property
    def table_suffix(self) -> str:
        d = {
            "day": "daily",
            "week": "weekly",
            "days28": "days28",
            "overall": "overall",
            "preenrollment_week": "preenrollment_weekly",
            "preenrollment_days28": "preenrollment_days28",
        }
        return d[self.value]


class MetricLevel(Enum):
    GOLD = "gold"
    SILVER = "silver"
    BRONZE = "bronze"


@attr.s(auto_attribs=True)
class Summary:
    """Represents a metric with a statistical treatment."""

    metric: "Metric"
    statistic: "Statistic"
    pre_treatments: list[PreTreatmentReference] = attr.Factory(list)


@attr.s(auto_attribs=True, frozen=True, slots=True)
class Metric:
    """
    Metric representation.

    Metrics are supersets of mozanalysis metrics with additional
    metadata required for analysis.
    """

    name: str
    data_source: DataSource | None
    select_expression: str | None
    friendly_name: str | None = None
    description: str | None = None
    bigger_is_better: bool = True
    analysis_bases: list[AnalysisBasis] = attr.field(
        default=[
            AnalysisBasis.ENROLLMENTS,
            AnalysisBasis.EXPOSURES,
        ]
    )
    type: str = "scalar"
    category: str | None = None
    depends_on: list[Summary] | None = None
    owner: list[str] | None = None
    deprecated: bool = False
    level: MetricLevel | None = None
    # Default to client for most apps, client+group for desktop (set elsewhere)
    analysis_units: list[AnalysisUnit] = attr.field(default=[AnalysisUnit.CLIENT])


@attr.s(auto_attribs=True)
class MetricReference:
    name: str

    def resolve(
        self,
        spec: "AnalysisSpec",
        conf: Union["ExperimentConfiguration", "ProjectConfiguration"],
        configs: "ConfigCollection",
    ) -> list[Summary]:
        if self.name in spec.metrics.definitions:
            return spec.metrics.definitions[self.name].resolve(spec, conf, configs)

        metric_definition = configs.get_metric_definition(self.name, conf.app_name)
        if metric_definition:
            return metric_definition.resolve(spec, conf, configs=configs)

        raise DefinitionNotFound(f"Could not locate metric {self.name}")


# These are bare strings in the configuration file.
converter.register_structure_hook(MetricReference, lambda obj, _type: MetricReference(name=obj))

converter.register_structure_hook(str | list[str] | None, lambda obj, _type: obj)


@attr.s(auto_attribs=True)
class MetricDefinition:
    """Describes the interface for defining a metric in configuration.

    The `select_expression` of the metric may use Jinja2 template syntax to refer to the
    aggregation helper functions defined in `mozanalysis.metrics`, like
        '{{agg_any("payload.processes.scalars.some_boolean_thing")}}'
    """

    name: str  # implicit in configuration
    statistics: dict[str, dict[str, Any]] | None = None
    select_expression: str | None = None
    data_source: DataSourceReference | None = None
    friendly_name: str | None = None
    description: str | None = None
    bigger_is_better: bool = True
    analysis_bases: list[AnalysisBasis] | None = None
    type: str | None = None
    category: str | None = None
    depends_on: list[MetricReference] | None = None
    owner: str | list[str] | None = None
    deprecated: bool = False
    level: MetricLevel | None = None
    analysis_units: list[AnalysisUnit] | None = None
    aggregation: Aggregation | None = None
    column: ColumnReference | None = None
    where: list[Any] = attr.Factory(list)
    within_days: int | None = None
    threshold: Threshold | None = None
    scale: int | float | None = None
    keep_nulls: bool | None = None
    encoding: RecencyEncoding | None = None
    cumulative_window: int | None = None
    incremental_window: int | None = None
    repeat_windows: bool = False
    numerator: str | None = None
    denominator: str | None = None
    winsorize_quantile: int | float | None = None
    winsorize_threshold: int | float | None = None
    # analysis_bases from platform defaults or outcomes; not configurable, these
    # are overridden by experiment-level analysis_bases (see inherit_analysis_bases)
    inherited_analysis_bases: list[AnalysisBasis] | None = attr.ib(default=None, init=False)
    # keys that were set in the configuration, so that merging can tell them apart from defaults
    explicit_keys: frozenset[str] = attr.ib(factory=frozenset, init=False, eq=False, repr=False)

    def __attrs_post_init__(self) -> None:
        context = f"metric '{self.name}'"
        if self.aggregation is None:
            if (
                self.column is not None
                or self.where
                or self.within_days is not None
                or self.threshold is not None
                or self.scale is not None
                or self.keep_nulls is not None
                or self.encoding is not None
                or self.cumulative_window is not None
                or self.incremental_window is not None
                or self.repeat_windows is not False
                or self.numerator is not None
                or self.denominator is not None
                or self.winsorize_quantile is not None
                or self.winsorize_threshold is not None
            ):
                raise ValueError(
                    f"{context}: column, where, within_days, threshold, scale, keep_nulls, "
                    "encoding, cumulative_window, incremental_window, repeat_windows, "
                    "numerator, denominator, winsorize_quantile and winsorize_threshold "
                    "require aggregation"
                )
            return

        if self.select_expression is not None:
            raise ValueError(
                f"{context}: declare either select_expression or aggregation, not both"
            )

        if self.aggregation == Aggregation.RATIO:
            if (
                self.data_source is not None
                or self.column is not None
                or self.where
                or self.within_days is not None
                or self.threshold is not None
                or self.scale is not None
                or self.keep_nulls is not None
                or self.encoding is not None
                or self.cumulative_window is not None
                or self.incremental_window is not None
                or self.repeat_windows is not False
                or self.winsorize_quantile is not None
                or self.winsorize_threshold is not None
            ):
                raise ValueError(
                    f"{context}: ratio does not take data_source, column, where, within_days, "
                    "threshold, scale, keep_nulls, encoding, cumulative_window, "
                    "incremental_window, repeat_windows, winsorize_quantile or "
                    "winsorize_threshold"
                )
            if not self.numerator or not self.denominator:
                raise ValueError(f"{context}: ratio requires numerator and denominator")
            if self.numerator == self.denominator:
                raise ValueError(f"{context}: ratio numerator and denominator must differ")
        elif self.numerator is not None or self.denominator is not None:
            raise ValueError(f"{context}: numerator and denominator are only valid for ratio")
        else:
            self._validate_non_ratio_aggregation(context)

        if self.cumulative_window is not None and not is_positive_int(self.cumulative_window):
            raise ValueError(f"{context}: cumulative_window must be a positive integer")
        if self.incremental_window is not None and not is_positive_int(self.incremental_window):
            raise ValueError(f"{context}: incremental_window must be a positive integer")
        if not isinstance(self.repeat_windows, bool):
            raise ValueError(f"{context}: repeat_windows must be a boolean")
        if (
            self.repeat_windows
            and self.cumulative_window is None
            and self.incremental_window is None
        ):
            raise ValueError(
                f"{context}: repeat_windows requires cumulative_window or incremental_window"
            )

    def _validate_non_ratio_aggregation(self, context: str) -> None:
        if self.aggregation not in (
            COLUMN_AGGREGATIONS
            | CONDITION_AGGREGATIONS
            | VALUE_AND_CONDITION_AGGREGATIONS
            | DATE_COLUMN_AGGREGATIONS
        ):
            raise ValueError(f"{context}: unknown aggregation '{self.aggregation}'")
        if self.column is not None:
            validate_column(self.column, context)

        if self.aggregation in COLUMN_AGGREGATIONS:
            if self.column is None:
                raise ValueError(f"{context}: '{self.aggregation}' requires a column")
            if self.where:
                raise ValueError(f"{context}: '{self.aggregation}' does not take where")
        elif self.aggregation in VALUE_AND_CONDITION_AGGREGATIONS:
            if self.column is None or not self.where:
                raise ValueError(f"{context}: '{self.aggregation}' requires both column and where")
        elif self.aggregation in DATE_COLUMN_AGGREGATIONS:
            if self.column is None:
                raise ValueError(f"{context}: '{self.aggregation}' requires a column")
        elif (self.column is None) == (not self.where):
            raise ValueError(
                f"{context}: '{self.aggregation}' requires exactly one of column or where"
            )

        if self.aggregation == Aggregation.RECENCY_WITHIN:
            if not is_positive_int(self.within_days):
                raise ValueError(f"{context}: within_days must be a positive integer")
            if self.within_days > MAX_WITHIN_DAYS:
                raise ValueError(f"{context}: within_days must be at most {MAX_WITHIN_DAYS}")
        elif self.within_days is not None:
            raise ValueError(f"{context}: within_days is only valid for recency_within")

        if self.encoding is not None and self.aggregation != Aggregation.RECENCY_WITHIN:
            raise ValueError(f"{context}: encoding is only valid for recency_within")

        if self.scale is not None and not is_number(self.scale):
            raise ValueError(f"{context}: scale must be a number")

        if self.keep_nulls is not None and self.aggregation not in KEEP_NULLS_AGGREGATIONS:
            raise ValueError(
                f"{context}: keep_nulls is only valid for "
                f"{sorted(a.value for a in KEEP_NULLS_AGGREGATIONS)}; "
                f"{self.aggregation.value} never returns null for a unit with no rows"
            )

        if self.winsorize_quantile is not None and self.winsorize_threshold is not None:
            raise ValueError(
                f"{context}: declare at most one of winsorize_quantile or winsorize_threshold"
            )
        if self.winsorize_quantile is not None and (
            not is_number(self.winsorize_quantile) or not (0 < self.winsorize_quantile <= 1)
        ):
            raise ValueError(
                f"{context}: winsorize_quantile must be a number greater than 0 and at most 1"
            )
        if self.winsorize_threshold is not None and (
            not is_number(self.winsorize_threshold) or self.winsorize_threshold <= 0
        ):
            raise ValueError(f"{context}: winsorize_threshold must be a positive number")
        if (
            self.winsorize_quantile is not None or self.winsorize_threshold is not None
        ) and is_binary(self.aggregation, self.threshold):
            raise ValueError(
                f"{context}: winsorize_quantile and winsorize_threshold are not valid for "
                "yes/no metrics"
            )

    def inherit_analysis_bases(self) -> None:
        """Mark analysis_bases as coming from platform defaults or outcomes.

        Inherited analysis_bases take precedence over metric-hub definitions, but are
        overridden by experiment-level analysis_bases.
        """
        if self.analysis_bases:
            self.inherited_analysis_bases = self.analysis_bases
            self.analysis_bases = None

    @property
    def conditions(self) -> list[Any]:
        if self.aggregation in CONDITION_AGGREGATIONS and self.column is not None:
            return [Clause(column=self.column)]
        return self.where

    @property
    def select_expression_from_aggregation(self) -> str | None:
        if self.aggregation is None or self.aggregation == Aggregation.RATIO:
            return None
        return aggregation_select_expression(
            self.aggregation,
            self.column,
            self.conditions,
            self.within_days,
            self.threshold,
            self.scale,
            self.keep_nulls if self.keep_nulls is not None else DEFAULT_KEEP_NULLS,
            self.encoding,
        )

    @property
    def bucketed_aggregation(self) -> BucketedAggregation | None:
        if self.aggregation is None or self.aggregation == Aggregation.RATIO:
            return None
        return aggregation_bucketed(
            self.aggregation,
            self.column,
            self.conditions,
            self.within_days,
            self.threshold,
            self.scale,
            self.keep_nulls if self.keep_nulls is not None else DEFAULT_KEEP_NULLS,
            self.encoding,
        )

    @staticmethod
    def generate_select_expression(
        param_definitions: dict[str, ParameterDefinition],
        select_expr_template: str | jinja2.nodes.Template,
        configs: "ConfigCollection",
    ) -> str:
        """
        Takes in param configuration and converts it to a select statement string
        """

        if "parameters" not in str(select_expr_template):
            return configs.get_env().from_string(select_expr_template).render()

        formatted_params: dict[str, Any] = defaultdict()

        for param_name, param_definition in param_definitions.items():
            if param_definition.distinct_by_branch and isinstance(param_definition.value, dict):
                formatted_params.update(
                    {
                        param_name: "CASE e.branch "
                        + " ".join(
                            [
                                f'WHEN "{branch}" THEN "{value}"'
                                for branch, value in param_definition.value.items()
                            ]
                        )
                        + " END"
                    }
                )
            else:
                formatted_params.update({param_name: param_definition.value})

        return (
            configs.get_env().from_string(select_expr_template).render(parameters=formatted_params)
        )

    def resolve(
        self,
        spec: "DefinitionSpecSub",
        conf: Union["ExperimentConfiguration", "ProjectConfiguration"],
        configs: "ConfigCollection",
    ) -> list[Summary]:
        metric_summary = None
        metric = None
        upstream_metrics = None

        default_analysis_units = [AnalysisUnit.CLIENT]
        if conf.app_name == "firefox_desktop":
            default_analysis_units.append(AnalysisUnit.PROFILE_GROUP)

        # precedence: experiment config metric > experiment-level > platform defaults
        # or outcome metric > metric-hub definition > default
        analysis_bases = (
            self.analysis_bases
            or getattr(conf, "analysis_bases", None)
            or self.inherited_analysis_bases
        )

        # check if metric depends on other metrics
        if self.depends_on:
            upstream_metrics = []
            # resolve upstream metrics
            for metric_ref in self.depends_on:
                # prefer the analysis spec's version of the upstream metric, since it
                # carries the statistics and overrides; it falls back to the external
                # definition for its select_expression/data_source when resolved
                upstream_metric = spec.metrics.definitions.get(metric_ref.name, None)

                if upstream_metric is None:
                    # check if upstream metric is defined externally as a "definition"
                    upstream_metric = configs.get_metric_definition(metric_ref.name, conf.app_name)

                if upstream_metric is None:
                    raise DefinitionNotFound(
                        f"No definition found for referenced upstream metric {metric_ref}"
                    )

                upstream_metrics += upstream_metric.resolve(spec, conf, configs)

        select_expression_template = (
            self.select_expression_from_aggregation
            if self.select_expression is None
            else self.select_expression
        )

        if select_expression_template is None or self.data_source is None:
            # checks if a metric from mozanalysis was referenced
            metric_definition = configs.get_metric_definition(self.name, conf.app_name)

            if metric_definition is None and upstream_metrics is None:
                raise DefinitionNotFound(
                    f"No default definition found for referenced metric {self.name}"
                )
            elif upstream_metrics:
                metric = Metric(
                    name=self.name,
                    data_source=None,
                    select_expression=None,
                    friendly_name=(
                        dedent(self.friendly_name) if self.friendly_name else self.friendly_name
                    ),
                    description=(
                        dedent(self.description) if self.description else self.description
                    ),
                    bigger_is_better=self.bigger_is_better,
                    analysis_bases=analysis_bases or list(DEFAULT_ANALYSIS_BASES),
                    type=self.type or "scalar",
                    category=self.category,
                    depends_on=upstream_metrics,
                    owner=[self.owner] if isinstance(self.owner, str) else self.owner,
                    deprecated=self.deprecated,
                    level=self.level,
                    analysis_units=self.analysis_units or default_analysis_units,
                )
            elif metric_definition:
                # copy to avoid leaking overrides into the shared definition
                metric_definition = copy.copy(metric_definition)
                metric_definition.analysis_bases = (
                    analysis_bases
                    or metric_definition.analysis_bases
                    or list(DEFAULT_ANALYSIS_BASES)
                )
                metric_definition.statistics = self.statistics
                metric_definition.analysis_units = (
                    self.analysis_units
                    or metric_definition.analysis_units
                    or default_analysis_units
                )
                metric_summary = metric_definition.resolve(spec, conf, configs)
        else:
            select_expression = self.generate_select_expression(
                spec.parameters.definitions,
                select_expr_template=select_expression_template,
                configs=configs,
            )

            # ensure all of metric's analysis_units are supported by data_source
            resolved_ds = self.data_source.resolve(spec, conf, configs)
            analysis_units = self.analysis_units or default_analysis_units
            for agg_unit in analysis_units:
                if agg_unit not in resolved_ds.analysis_units:
                    raise ValueError(
                        f"data_source {resolved_ds.name} (app: {conf.app_name})"
                        " does not support all analysis_units specified by metric "
                        f"{self.name}: "
                        f"analysis_units for metric: {analysis_units}, "
                        f"analysis_units for data_source: {resolved_ds.analysis_units}"
                    )

            metric = Metric(
                name=self.name,
                data_source=resolved_ds,
                select_expression=select_expression,
                friendly_name=(
                    dedent(self.friendly_name) if self.friendly_name else self.friendly_name
                ),
                description=(dedent(self.description) if self.description else self.description),
                bigger_is_better=self.bigger_is_better,
                analysis_bases=analysis_bases or list(DEFAULT_ANALYSIS_BASES),
                type=self.type or "scalar",
                category=self.category,
                depends_on=upstream_metrics,
                owner=[self.owner] if isinstance(self.owner, str) else self.owner,
                deprecated=self.deprecated,
                level=self.level,
                analysis_units=analysis_units,
            )

        metrics_with_treatments = []

        if metric_summary:
            if self.statistics:
                for statistic_name, params in self.statistics.items():
                    stats_params = copy.deepcopy(params)
                    pre_treatments = []
                    for pt in stats_params.pop("pre_treatments", []):
                        if isinstance(pt, str):
                            ref = PreTreatmentReference(pt, {})
                        else:
                            name = pt.pop("name")
                            ref = PreTreatmentReference(name, pt)
                        pre_treatments.append(ref.resolve(spec))

                    metrics_with_treatments.append(
                        Summary(
                            metric=metric_summary[0].metric,
                            statistic=Statistic(statistic_name, stats_params),
                            pre_treatments=pre_treatments,
                        )
                    )
            else:
                metrics_with_treatments += metric_summary
        elif metric:
            if self.statistics is None:
                raise ValueError(f"No statistical treatment defined for metric '{self.name}'")

            for statistic_name, params in self.statistics.items():
                stats_params = copy.deepcopy(params)
                pre_treatments = []
                for pt in stats_params.pop("pre_treatments", []):
                    if isinstance(pt, str):
                        ref = PreTreatmentReference(pt, {})
                    else:
                        name = pt.pop("name")
                        ref = PreTreatmentReference(name, pt)
                    pre_treatments.append(ref.resolve(spec))

                metrics_with_treatments.append(
                    Summary(
                        metric=metric,
                        statistic=Statistic(statistic_name, stats_params),
                        pre_treatments=pre_treatments,
                    )
                )

        if len(metrics_with_treatments) == 0:
            raise ValueError(f"Metric {self.name} has no statistical treatment defined.")

        return metrics_with_treatments

    def merge(self, other: "MetricDefinition"):
        """
        Merge with another metric definition.

        A value in `other` takes precedence if it was set explicitly, even if it is falsy.
        Defaults in `other` never override values of this definition.
        """
        for key, field in attr.fields_dict(type(self)).items():
            if key == "explicit_keys":
                continue
            value = getattr(other, key)
            default = [] if key == "where" else field.default
            # definitions that weren't loaded from a configuration have no explicit_keys
            if key in other.explicit_keys or value != default:
                setattr(self, key, value)
        self.explicit_keys |= other.explicit_keys


def _passthrough(obj: Any, _type: Any) -> Any:
    return obj


_structure_metric_definition_fields = make_dict_structure_fn(
    MetricDefinition,
    converter,
    aggregation=override(struct_hook=lambda obj, _type: to_enum(Aggregation, obj, "aggregation")),
    column=override(struct_hook=lambda obj, _type: parse_column(obj)),
    where=override(struct_hook=lambda obj, _type: [parse_condition(clause) for clause in obj]),
    within_days=override(struct_hook=_passthrough),
    threshold=override(struct_hook=lambda obj, _type: Threshold.from_dict(obj)),
    scale=override(struct_hook=_passthrough),
    keep_nulls=override(struct_hook=_passthrough),
    encoding=override(struct_hook=lambda obj, _type: to_enum(RecencyEncoding, obj, "encoding")),
    cumulative_window=override(struct_hook=_passthrough),
    incremental_window=override(struct_hook=_passthrough),
    repeat_windows=override(struct_hook=_passthrough),
    winsorize_quantile=override(struct_hook=_passthrough),
    winsorize_threshold=override(struct_hook=_passthrough),
)


def _structure_metric_definition(obj: Any, _type: Any) -> MetricDefinition:
    definition = _structure_metric_definition_fields(obj, _type)
    definition.explicit_keys = frozenset(obj)
    return definition


converter.register_structure_hook(MetricDefinition, _structure_metric_definition)


MetricsConfigurationType = dict[AnalysisPeriod, list[Summary]]


@attr.s(auto_attribs=True)
class MetricsSpec:
    """Describes the interface for the metrics section in configuration."""

    daily: list[MetricReference] = attr.Factory(list)
    weekly: list[MetricReference] = attr.Factory(list)
    days28: list[MetricReference] = attr.Factory(list)
    overall: list[MetricReference] = attr.Factory(list)
    preenrollment_weekly: list[MetricReference] = attr.Factory(list)
    preenrollment_days28: list[MetricReference] = attr.Factory(list)
    definitions: dict[str, MetricDefinition] = attr.Factory(dict)

    @classmethod
    def from_dict(cls, d: dict) -> "MetricsSpec":
        params: dict[str, Any] = {}
        known_keys = {f.name for f in attr.fields(cls)}
        for k in known_keys:
            v = d.get("28_day", []) if k == "days28" else d.get(k, [])
            if not isinstance(v, list):
                raise ValueError(f"metrics.{k} should be a list of metrics")
            params[k] = [MetricReference(m) for m in v]

        params["definitions"] = {
            k: converter.structure(
                {"name": k, **{kk.lower(): vv for kk, vv in v.items()}},
                MetricDefinition,
            )
            for k, v in d.items()
            if k not in known_keys and k != "28_day"
        }

        return cls(**params)

    def resolve(
        self,
        spec: "AnalysisSpec",
        conf: Union["ExperimentConfiguration", "ProjectConfiguration"],
        configs: "ConfigCollection",
    ) -> MetricsConfigurationType:
        result = {}
        for period in AnalysisPeriod:
            summaries = [
                summary
                for ref in getattr(self, period.table_suffix)
                for summary in ref.resolve(spec, conf, configs)
            ]
            unique_summaries = []
            seen_summaries = set()

            # summaries needs to be reversed to make sure merged configs overwrite existing ones
            summaries.reverse()
            for summary in summaries:
                if (summary.metric.name, summary.statistic.name) not in seen_summaries:
                    seen_summaries.add((summary.metric.name, summary.statistic.name))
                    unique_summaries.append(summary)

            result[period] = unique_summaries

        return result

    def merge(self, other: "MetricsSpec"):
        """
        Merges another metrics spec into the current one.

        The `other` MetricsSpec overwrites existing metrics.
        """
        self.daily = other.daily + self.daily
        self.weekly = other.weekly + self.weekly
        self.days28 = other.days28 + self.days28
        self.overall = other.overall + self.overall
        self.preenrollment_weekly = other.preenrollment_weekly + self.preenrollment_weekly
        self.preenrollment_days28 = other.preenrollment_days28 + self.preenrollment_days28

        seen = set()
        for key, _ in self.definitions.items():
            for other_key in other.definitions:
                # support wildcard characters in `other`
                other_key_regex = re.compile(fnmatch.translate(other_key))
                if other_key_regex.fullmatch(key):
                    self.definitions[key].merge(other.definitions[other_key])
                    seen.add(other_key)
            seen.add(key)
        for key, definition in other.definitions.items():
            if key not in seen and is_valid_slug(key):
                self.definitions[key] = definition


converter.register_structure_hook(MetricsSpec, lambda obj, _type: MetricsSpec.from_dict(obj))
