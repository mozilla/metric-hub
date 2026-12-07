import datetime as dt
from pathlib import Path

import pytest
import toml
from cattrs.errors import ClassValidationError

from metric_config_parser.aggregation import (
    Aggregation,
    BucketedAggregation,
    Combine,
    Operator,
    Threshold,
    is_binary,
)
from metric_config_parser.analysis import AnalysisSpec
from metric_config_parser.config import ConfigCollection, DefinitionConfig
from metric_config_parser.definition import DefinitionSpec
from metric_config_parser.function import FunctionsSpec
from metric_config_parser.metric import AnalysisPeriod, MetricDefinition
from metric_config_parser.util import converter

REPO_ROOT = Path(__file__).parents[4]
FUNCTIONS = FunctionsSpec.from_dict(toml.load(REPO_ROOT / "definitions" / "functions.toml"))

DATA_SOURCES = {
    "clients_daily": {"from_expression": "mozdata.telemetry.clients_daily"},
}


def parse_metric(**fields):
    return converter.structure(
        {"name": "m", "data_source": "clients_daily", **fields}, MetricDefinition
    )


def render(template):
    return ConfigCollection(functions=FUNCTIONS).get_env().from_string(template).render()


def resolve_weekly(config, metrics, experiment):
    definition = DefinitionConfig(
        slug="firefox_desktop",
        platform="firefox_desktop",
        spec=DefinitionSpec.from_dict({"metrics": metrics, "data_sources": DATA_SOURCES}),
        last_modified=dt.datetime.now(dt.UTC),
    )
    collection = ConfigCollection(definitions=[definition], functions=FUNCTIONS)
    return (
        AnalysisSpec.from_dict(config).resolve(experiment, collection).metrics[AnalysisPeriod.WEEK]
    )


class TestSelectExpression:
    @pytest.mark.parametrize(
        ("fields", "template", "rendered"),
        [
            ({"aggregation": "sum", "column": "a"}, '{{agg_sum("a")}}', "COALESCE(SUM(a), 0)"),
            (
                {"aggregation": "sum_where", "column": "a", "where": [{"column": "b"}]},
                "COALESCE(SUM(IF(b, a, 0)), 0)",
                "COALESCE(SUM(IF(b, a, 0)), 0)",
            ),
            ({"aggregation": "count", "column": "a"}, "COUNT(a)", "COUNT(a)"),
            (
                {
                    "aggregation": "count_where",
                    "where": [
                        {"column": "a", "op": ">", "value": 0},
                        {"column": "b", "op": ">", "value": 0},
                    ],
                },
                "COUNTIF(a > 0 AND b > 0)",
                "COUNTIF(a > 0 AND b > 0)",
            ),
            (
                {"aggregation": "count_days", "column": "submission_date"},
                "COUNT(DISTINCT submission_date)",
                "COUNT(DISTINCT submission_date)",
            ),
            (
                {
                    "aggregation": "count_days",
                    "column": "submission_date",
                    "where": [{"column": "a", "op": ">", "value": 0}],
                },
                "COUNT(DISTINCT IF(a > 0, submission_date, NULL))",
                "COUNT(DISTINCT IF(a > 0, submission_date, NULL))",
            ),
            (
                {"aggregation": "any", "where": [{"column": "a"}]},
                '{{agg_any("a")}}',
                "COALESCE(LOGICAL_OR(a), FALSE)",
            ),
            (
                {"aggregation": "recency_within", "column": "a", "within_days": 3},
                "COALESCE(MIN(mozfun.bits28.days_since_seen(a)), 30) < 3",
                "COALESCE(MIN(mozfun.bits28.days_since_seen(a)), 30) < 3",
            ),
        ],
    )
    def test_aggregation(self, fields, template, rendered):
        metric = parse_metric(**fields)

        assert metric.select_expression_from_aggregation == template
        assert render(template) == rendered

    def test_select_expression_metric(self):
        metric = parse_metric(select_expression="SUM(a)")

        assert metric.select_expression_from_aggregation is None
        assert metric.bucketed_aggregation is None


class TestBucketedAggregation:
    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            (
                {"aggregation": "sum", "column": "a"},
                BucketedAggregation("COALESCE(SUM(a), 0)", Combine.SUM, "0", "{combined}"),
            ),
            (
                {"aggregation": "sum_where", "column": "a", "where": [{"column": "b"}]},
                BucketedAggregation(
                    "COALESCE(SUM(IF(b, a, 0)), 0)", Combine.SUM, "0", "{combined}"
                ),
            ),
            (
                {"aggregation": "count", "column": "a"},
                BucketedAggregation("COUNT(a)", Combine.SUM, "0", "{combined}"),
            ),
            (
                {
                    "aggregation": "count_where",
                    "where": [
                        {"column": "a", "op": ">", "value": 0},
                        {"column": "b", "op": ">", "value": 0},
                    ],
                },
                BucketedAggregation("COUNTIF(a > 0 AND b > 0)", Combine.SUM, "0", "{combined}"),
            ),
            (
                {"aggregation": "count_days", "column": "submission_date"},
                BucketedAggregation(
                    "COUNT(DISTINCT submission_date)", Combine.SUM, "0", "{combined}"
                ),
            ),
            (
                {
                    "aggregation": "count_days",
                    "column": "submission_date",
                    "where": [{"column": "a", "op": ">", "value": 0}],
                },
                BucketedAggregation(
                    "COUNT(DISTINCT IF(a > 0, submission_date, NULL))",
                    Combine.SUM,
                    "0",
                    "{combined}",
                ),
            ),
            (
                {"aggregation": "any", "where": [{"column": "a"}]},
                BucketedAggregation(
                    "COUNTIF(a)", Combine.SUM, "0", "CAST({combined} > 0 AS INT64)"
                ),
            ),
            (
                {"aggregation": "recency_within", "column": "a", "within_days": 3},
                BucketedAggregation(
                    "COALESCE(MIN(mozfun.bits28.days_since_seen(a)), 30)",
                    Combine.MIN,
                    "30",
                    "CAST({combined} < 3 AS INT64)",
                ),
            ),
        ],
    )
    def test_aggregation(self, fields, expected):
        assert parse_metric(**fields).bucketed_aggregation == expected

    def test_finalize_sql(self):
        bucketed = parse_metric(aggregation="any", column="a").bucketed_aggregation

        assert bucketed.finalize_sql("SUM(x)") == "CAST(SUM(x) > 0 AS INT64)"


class TestConditions:
    @pytest.mark.parametrize(
        ("clause", "predicate"),
        [
            ({"column": "a", "op": ">", "value": 0}, "a > 0"),
            ({"column": "a", "op": "!=", "value": -1.5}, "a != -1.5"),
            ({"column": "a", "op": "=", "value": True}, "a = TRUE"),
            ({"column": "a", "op": "IS NULL"}, "a IS NULL"),
            ({"column": "a", "op": "IS NOT NULL"}, "a IS NOT NULL"),
            ({"column": "a", "op": "=", "value": "release"}, "a = 'release'"),
            ({"column": "a", "op": "=", "value": "it's"}, "a = 'it\\'s'"),
            ({"column": "a", "op": "=", "value": 'a\\b "c"'}, "a = 'a\\\\b \"c\"'"),
            ({"column": "a", "op": "=", "value": "{{ x }}"}, "a = '\\x7b\\x7b x }}'"),
            ({"column": "a", "op": "LIKE", "value": "%x%"}, "a LIKE '%x%'"),
            ({"column": "a", "op": "IN", "value": ["x", "y"]}, "a IN ('x', 'y')"),
            ({"column": "a", "op": "IN", "value": [1, 2]}, "a IN (1, 2)"),
        ],
    )
    def test_operator(self, clause, predicate):
        metric = parse_metric(aggregation="any", where=[clause])

        assert render(metric.select_expression_from_aggregation) == (
            f"COALESCE(LOGICAL_OR({predicate}), FALSE)"
        )
        assert metric.bucketed_aggregation.bucket_aggregate == f"COUNTIF({predicate})"

    @pytest.mark.parametrize(
        ("value", "match"),
        [([1], "must be a number, string or boolean"), (float("nan"), "must be a finite number")],
    )
    def test_rejects_value(self, value, match):
        metric = parse_metric(
            aggregation="count_where", where=[{"column": "a", "op": "=", "value": value}]
        )

        with pytest.raises(ValueError, match=match):
            metric.select_expression_from_aggregation  # noqa: B018
        with pytest.raises(ValueError, match=match):
            metric.bucketed_aggregation  # noqa: B018

    def test_column_shorthand(self):
        shorthand = parse_metric(aggregation="count_where", column="a")
        where = parse_metric(aggregation="count_where", where=[{"column": "a"}])

        assert (
            shorthand.select_expression_from_aggregation == where.select_expression_from_aggregation
        )
        assert shorthand.bucketed_aggregation == where.bucketed_aggregation


class TestLike:
    def test_rejects_missing_value(self):
        with pytest.raises(ClassValidationError) as exc_info:
            parse_metric(aggregation="count_where", where=[{"column": "a", "op": "LIKE"}])

        assert exc_info.group_contains(ValueError, match="requires a value")

    def test_single_bucket_collapse(self):
        metric = parse_metric(
            aggregation="count_where", where=[{"column": "a", "op": "LIKE", "value": "%x%"}]
        )
        bucketed = metric.bucketed_aggregation

        collapsed = bucketed.finalize_sql(bucketed.bucket_aggregate)

        assert render(collapsed) == render(metric.select_expression_from_aggregation)


class TestIn:
    def test_json_value_column_with_in(self):
        metric = parse_metric(
            aggregation="any",
            where=[
                {
                    "column": {"json": "event_extra", "path": "result"},
                    "op": "IN",
                    "value": ["a", "b"],
                }
            ],
        )

        assert render(metric.select_expression_from_aggregation) == (
            "COALESCE(LOGICAL_OR(JSON_VALUE(event_extra, '$.result') IN ('a', 'b')), FALSE)"
        )

    @pytest.mark.parametrize(
        ("value", "match"),
        [
            (None, "requires a non-empty list value"),
            ("x", "requires a non-empty list value"),
            ([], "requires a non-empty list value"),
        ],
    )
    def test_rejects_invalid_value(self, value, match):
        with pytest.raises(ClassValidationError) as exc_info:
            parse_metric(
                aggregation="count_where", where=[{"column": "a", "op": "IN", "value": value}]
            )

        assert exc_info.group_contains(ValueError, match=match)

    def test_single_bucket_collapse(self):
        metric = parse_metric(
            aggregation="count_where", where=[{"column": "a", "op": "IN", "value": ["x", "y"]}]
        )
        bucketed = metric.bucketed_aggregation

        collapsed = bucketed.finalize_sql(bucketed.bucket_aggregate)

        assert render(collapsed) == render(metric.select_expression_from_aggregation)


class TestAnyOf:
    def test_or_within_one_condition_has_no_parens(self):
        metric = parse_metric(
            aggregation="any",
            where=[
                {
                    "any_of": [
                        {"column": "event_name", "op": "=", "value": "send"},
                        {"column": "event_name", "op": "=", "value": "send_more_info"},
                    ]
                }
            ],
        )

        assert render(metric.select_expression_from_aggregation) == (
            "COALESCE(LOGICAL_OR(event_name = 'send' OR event_name = 'send_more_info'), FALSE)"
        )
        assert metric.bucketed_aggregation.bucket_aggregate == (
            "COUNTIF(event_name = 'send' OR event_name = 'send_more_info')"
        )

    def test_or_combined_with_and_is_parenthesized(self):
        metric = parse_metric(
            aggregation="count_where",
            where=[
                {"column": "a", "op": "=", "value": 1},
                {
                    "any_of": [
                        {"column": "b", "op": "=", "value": 2},
                        {"column": "b", "op": "=", "value": 3},
                    ]
                },
            ],
        )

        assert metric.select_expression_from_aggregation == ("COUNTIF(a = 1 AND (b = 2 OR b = 3))")

    @pytest.mark.parametrize(
        ("any_of", "match"),
        [
            ([{"column": "a"}], "any_of requires a list of at least two clauses"),
            ([], "any_of requires a list of at least two clauses"),
            ("x", "any_of requires a list of at least two clauses"),
        ],
    )
    def test_rejects_fewer_than_two_clauses(self, any_of, match):
        with pytest.raises(ClassValidationError) as exc_info:
            parse_metric(aggregation="count_where", where=[{"any_of": any_of}])

        assert exc_info.group_contains(ValueError, match=match)

    def test_rejects_any_of_combined_with_other_keys(self):
        with pytest.raises(ClassValidationError) as exc_info:
            parse_metric(
                aggregation="count_where",
                where=[
                    {
                        "any_of": [
                            {"column": "a", "op": "=", "value": 1},
                            {"column": "b", "op": "=", "value": 2},
                        ],
                        "column": "c",
                    }
                ],
            )

        assert exc_info.group_contains(ValueError, match="unexpected keys")

    def test_rejects_nested_any_of(self):
        with pytest.raises(ClassValidationError) as exc_info:
            parse_metric(
                aggregation="count_where",
                where=[
                    {
                        "any_of": [
                            {
                                "any_of": [
                                    {"column": "a", "op": "=", "value": 1},
                                    {"column": "b", "op": "=", "value": 2},
                                ]
                            },
                            {"column": "c", "op": "=", "value": 3},
                        ]
                    }
                ],
            )

        assert exc_info.group_contains(ValueError, match="unexpected keys")

    def test_single_bucket_collapse(self):
        metric = parse_metric(
            aggregation="count_where",
            where=[
                {
                    "any_of": [
                        {"column": "a", "op": "=", "value": 1},
                        {"column": "b", "op": "=", "value": 2},
                    ]
                }
            ],
        )
        bucketed = metric.bucketed_aggregation

        collapsed = bucketed.finalize_sql(bucketed.bucket_aggregate)

        assert render(collapsed) == render(metric.select_expression_from_aggregation)


class TestDottedColumn:
    def test_sum_with_dotted_column(self):
        metric = parse_metric(aggregation="sum", column="metrics.counter.example_counter")

        assert metric.select_expression_from_aggregation == (
            '{{agg_sum("metrics.counter.example_counter")}}'
        )
        assert render(metric.select_expression_from_aggregation) == (
            "COALESCE(SUM(metrics.counter.example_counter), 0)"
        )
        assert metric.bucketed_aggregation == BucketedAggregation(
            "COALESCE(SUM(metrics.counter.example_counter), 0)",
            Combine.SUM,
            "0",
            "{combined}",
        )

    def test_condition_with_dotted_column(self):
        metric = parse_metric(
            aggregation="count_where",
            where=[{"column": "payload.processes.parent.scalars.a", "op": ">", "value": 0}],
        )

        assert metric.select_expression_from_aggregation == (
            "COUNTIF(payload.processes.parent.scalars.a > 0)"
        )
        assert metric.bucketed_aggregation.bucket_aggregate == (
            "COUNTIF(payload.processes.parent.scalars.a > 0)"
        )

    def test_column_shorthand_with_dotted_column(self):
        shorthand = parse_metric(aggregation="any", column="metrics.boolean.flag")
        where = parse_metric(aggregation="any", where=[{"column": "metrics.boolean.flag"}])

        assert (
            shorthand.select_expression_from_aggregation == where.select_expression_from_aggregation
        )
        assert shorthand.bucketed_aggregation == where.bucketed_aggregation

    @pytest.mark.parametrize(
        "column",
        ["COALESCE(a, 0)", "1a", "a.1b", "a..b", "a.", ".a", "a > 0", "a.b.", "a b"],
    )
    def test_rejects_non_identifier_columns(self, column):
        with pytest.raises(ClassValidationError) as exc_info:
            parse_metric(aggregation="sum", column=column)

        assert exc_info.group_contains(
            ValueError, match="must be a plain column name or dotted path"
        )


class TestColumnForm:
    def test_map_with_key_is_get_key(self):
        metric = parse_metric(aggregation="sum", column={"map": "m", "key": "k"})

        assert metric.select_expression_from_aggregation == (
            "{{agg_sum(\"mozfun.map.get_key(m, 'k')\")}}"
        )
        assert render(metric.select_expression_from_aggregation) == (
            "COALESCE(SUM(mozfun.map.get_key(m, 'k')), 0)"
        )
        assert metric.bucketed_aggregation == BucketedAggregation(
            "COALESCE(SUM(mozfun.map.get_key(m, 'k')), 0)", Combine.SUM, "0", "{combined}"
        )

    def test_map_without_key_is_extract_keyed_scalar_sum(self):
        metric = parse_metric(aggregation="sum", column={"map": "m"})

        assert render(metric.select_expression_from_aggregation) == (
            "COALESCE(SUM(mozfun.map.extract_keyed_scalar_sum(m)), 0)"
        )

    def test_dotted_map_column(self):
        metric = parse_metric(
            aggregation="sum", column={"map": "metrics.labeled_counter.x", "key": "k"}
        )

        assert render(metric.select_expression_from_aggregation) == (
            "COALESCE(SUM(mozfun.map.get_key(metrics.labeled_counter.x, 'k')), 0)"
        )

    def test_json_with_path_is_json_value(self):
        metric = parse_metric(
            aggregation="count_where",
            where=[{"column": {"json": "event_extra", "path": "result"}, "op": "=", "value": "ok"}],
        )

        assert metric.select_expression_from_aggregation == (
            "COUNTIF(JSON_VALUE(event_extra, '$.result') = 'ok')"
        )
        assert metric.bucketed_aggregation.bucket_aggregate == (
            "COUNTIF(JSON_VALUE(event_extra, '$.result') = 'ok')"
        )

    def test_column_shorthand_with_map_form(self):
        shorthand = parse_metric(aggregation="any", column={"map": "m", "key": "k"})
        where = parse_metric(aggregation="any", where=[{"column": {"map": "m", "key": "k"}}])

        assert (
            shorthand.select_expression_from_aggregation == where.select_expression_from_aggregation
        )
        assert shorthand.bucketed_aggregation == where.bucketed_aggregation

    def test_single_bucket_collapse_with_map_form(self):
        metric = parse_metric(aggregation="sum", column={"map": "m", "key": "k"})
        bucketed = metric.bucketed_aggregation

        collapsed = bucketed.finalize_sql(bucketed.bucket_aggregate)

        assert render(collapsed) == render(metric.select_expression_from_aggregation)

    @pytest.mark.parametrize(
        ("column", "match"),
        [
            ({"map": "m", "json": "j"}, "declare either map or json, not both"),
            ({}, "must declare map or json"),
            ({"map": "m", "path": "p"}, "path is only valid with json"),
            ({"json": "j", "key": "k"}, "key is not valid with json"),
            ({"json": "j"}, "json requires path"),
            ({"map": "COALESCE(a, 0)", "key": "k"}, "must be a plain column name"),
            ({"json": "a.1b", "path": "p"}, "must be a plain column name"),
            ({"map": "m", "key": "k", "x": 1}, "unexpected keys"),
        ],
    )
    def test_rejects_invalid_column_forms(self, column, match):
        with pytest.raises(ClassValidationError) as exc_info:
            parse_metric(aggregation="sum", column=column)

        assert exc_info.group_contains(ValueError, match=match)


class TestThresholdAndScale:
    @pytest.mark.parametrize(
        ("fields", "rendered", "finalize"),
        [
            (
                {"aggregation": "sum", "column": "a", "threshold": {"op": ">", "value": 0}},
                "COALESCE(SUM(a), 0) > 0",
                "CAST({combined} > 0 AS INT64)",
            ),
            (
                {"aggregation": "any", "column": "a", "threshold": {"op": "=", "value": 1}},
                "CAST(COALESCE(LOGICAL_OR(a), FALSE) AS INT64) = 1",
                "CAST(CAST({combined} > 0 AS INT64) = 1 AS INT64)",
            ),
        ],
    )
    def test_threshold(self, fields, rendered, finalize):
        metric = parse_metric(**fields)

        assert render(metric.select_expression_from_aggregation) == rendered
        assert metric.bucketed_aggregation.finalize == finalize

    @pytest.mark.parametrize(
        ("fields", "rendered", "finalize"),
        [
            (
                {"aggregation": "count_where", "column": "a", "scale": 1000},
                "COUNTIF(a) * 1000",
                "({combined}) * 1000",
            ),
            (
                {
                    "aggregation": "sum",
                    "column": "a",
                    "threshold": {"op": ">", "value": 0},
                    "scale": 0.5,
                },
                "CAST(COALESCE(SUM(a), 0) > 0 AS INT64) * 0.5",
                "(CAST({combined} > 0 AS INT64)) * 0.5",
            ),
        ],
    )
    def test_scale(self, fields, rendered, finalize):
        metric = parse_metric(**fields)

        assert render(metric.select_expression_from_aggregation) == rendered
        assert metric.bucketed_aggregation.finalize == finalize


class TestKeepNulls:
    @pytest.mark.parametrize(
        ("fields", "template", "bucketed"),
        [
            (
                {"aggregation": "sum", "column": "a"},
                '{{agg_sum("a")}}',
                BucketedAggregation("COALESCE(SUM(a), 0)", Combine.SUM, "0", "{combined}"),
            ),
            (
                {"aggregation": "sum", "column": "a", "keep_nulls": True},
                "SUM(a)",
                BucketedAggregation("SUM(a)", Combine.SUM, "NULL", "{combined}"),
            ),
            (
                {"aggregation": "sum_where", "column": "a", "where": [{"column": "b"}]},
                "COALESCE(SUM(IF(b, a, 0)), 0)",
                BucketedAggregation(
                    "COALESCE(SUM(IF(b, a, 0)), 0)", Combine.SUM, "0", "{combined}"
                ),
            ),
            (
                {
                    "aggregation": "sum_where",
                    "column": "a",
                    "where": [{"column": "b"}],
                    "keep_nulls": True,
                },
                "SUM(IF(b, a, 0))",
                BucketedAggregation("SUM(IF(b, a, 0))", Combine.SUM, "NULL", "{combined}"),
            ),
            (
                {"aggregation": "any", "column": "a"},
                '{{agg_any("a")}}',
                BucketedAggregation(
                    "COUNTIF(a)", Combine.SUM, "0", "CAST({combined} > 0 AS INT64)"
                ),
            ),
            (
                {"aggregation": "any", "column": "a", "keep_nulls": True},
                "LOGICAL_OR(a)",
                BucketedAggregation(
                    "COUNTIF(a)", Combine.SUM, "NULL", "CAST({combined} > 0 AS INT64)"
                ),
            ),
        ],
    )
    def test_keep_nulls(self, fields, template, bucketed):
        metric = parse_metric(**fields)

        assert metric.select_expression_from_aggregation == template
        assert metric.bucketed_aggregation == bucketed

    @pytest.mark.parametrize(
        "aggregation", ["count", "count_where", "count_days", "recency_within"]
    )
    def test_rejects_keep_nulls_on_other_aggregations(self, aggregation):
        fields = {"aggregation": aggregation, "column": "a", "keep_nulls": True}
        if aggregation == "recency_within":
            fields["within_days"] = 3
        with pytest.raises(ClassValidationError) as exc_info:
            parse_metric(**fields)
        assert exc_info.group_contains(
            ValueError, match=f"{aggregation} never returns null for a unit with no rows"
        )

    def test_rejects_keep_nulls_without_aggregation(self):
        with pytest.raises(ClassValidationError) as exc_info:
            parse_metric(keep_nulls=True)
        assert exc_info.group_contains(ValueError, match="require aggregation")

    def test_merge_keeps_an_overlay_keep_nulls_true(self):
        base = parse_metric(aggregation="sum", column="a")
        overlay = parse_metric(aggregation="sum", column="a", keep_nulls=True)

        base.merge(overlay)

        assert base.keep_nulls is True
        assert base.select_expression_from_aggregation == "SUM(a)"


class TestRecencyEncoding:
    def test_bits28_is_the_default(self):
        default = parse_metric(aggregation="recency_within", column="a", within_days=3)
        explicit = parse_metric(
            aggregation="recency_within", column="a", within_days=3, encoding="bits28"
        )

        assert (
            default.select_expression_from_aggregation
            == explicit.select_expression_from_aggregation
        )
        assert default.bucketed_aggregation == explicit.bucketed_aggregation

    def test_days_encoding(self):
        metric = parse_metric(
            aggregation="recency_within",
            column="days_since_desktop_active",
            encoding="days",
            within_days=3,
        )

        assert metric.select_expression_from_aggregation == (
            "COALESCE(MIN(days_since_desktop_active), 30) < 3"
        )
        assert metric.bucketed_aggregation == BucketedAggregation(
            "COALESCE(MIN(days_since_desktop_active), 30)",
            Combine.MIN,
            "30",
            "CAST({combined} < 3 AS INT64)",
        )

    def test_days_encoding_rejects_within_days_above_28(self):
        with pytest.raises(ClassValidationError) as exc_info:
            parse_metric(
                aggregation="recency_within",
                column="days_since_desktop_active",
                encoding="days",
                within_days=60,
            )
        assert exc_info.group_contains(ValueError, match="within_days must be at most 28")


class TestIsBinary:
    @pytest.mark.parametrize(
        "aggregation",
        [
            Aggregation.SUM,
            Aggregation.SUM_WHERE,
            Aggregation.COUNT,
            Aggregation.COUNT_WHERE,
            Aggregation.COUNT_DAYS,
        ],
    )
    def test_false_without_a_threshold(self, aggregation):
        assert is_binary(aggregation, None) is False

    @pytest.mark.parametrize("aggregation", [Aggregation.ANY, Aggregation.RECENCY_WITHIN])
    def test_true_for_any_and_recency_within(self, aggregation):
        assert is_binary(aggregation, None) is True

    @pytest.mark.parametrize(
        "aggregation",
        [
            Aggregation.SUM,
            Aggregation.SUM_WHERE,
            Aggregation.COUNT,
            Aggregation.COUNT_WHERE,
            Aggregation.COUNT_DAYS,
        ],
    )
    def test_true_with_a_threshold(self, aggregation):
        assert is_binary(aggregation, Threshold(op=Operator.GT, value=0)) is True


class TestWinsorize:
    @pytest.mark.parametrize(
        "fields",
        [
            {"aggregation": "sum", "column": "a"},
            {"aggregation": "sum_where", "column": "a", "where": [{"column": "b"}]},
            {"aggregation": "count", "column": "a"},
            {"aggregation": "count_where", "column": "a"},
            {"aggregation": "count_days", "column": "a"},
        ],
    )
    def test_winsorize_quantile_does_not_change_generated_sql(self, fields):
        without_winsorize = parse_metric(**fields)
        with_winsorize = parse_metric(**fields, winsorize_quantile=0.995)

        assert (
            without_winsorize.select_expression_from_aggregation
            == with_winsorize.select_expression_from_aggregation
        )
        assert without_winsorize.bucketed_aggregation == with_winsorize.bucketed_aggregation

    @pytest.mark.parametrize(
        "fields",
        [
            {"aggregation": "sum", "column": "a"},
            {"aggregation": "sum_where", "column": "a", "where": [{"column": "b"}]},
            {"aggregation": "count", "column": "a"},
            {"aggregation": "count_where", "column": "a"},
            {"aggregation": "count_days", "column": "a"},
        ],
    )
    def test_winsorize_threshold_does_not_change_generated_sql(self, fields):
        without_winsorize = parse_metric(**fields)
        with_winsorize = parse_metric(**fields, winsorize_threshold=500)

        assert (
            without_winsorize.select_expression_from_aggregation
            == with_winsorize.select_expression_from_aggregation
        )
        assert without_winsorize.bucketed_aggregation == with_winsorize.bucketed_aggregation

    def test_winsorize_quantile_one_does_not_change_generated_sql(self):
        without_winsorize = parse_metric(aggregation="sum", column="a")
        with_winsorize = parse_metric(aggregation="sum", column="a", winsorize_quantile=1)

        assert (
            without_winsorize.select_expression_from_aggregation
            == with_winsorize.select_expression_from_aggregation
        )
        assert without_winsorize.bucketed_aggregation == with_winsorize.bucketed_aggregation


class TestSingleBucketCollapse:
    """Over exactly one bucket, combine(bucket_aggregate) is the identity, so the
    window's combined value is bucket_aggregate itself. Where neither side casts a
    boolean to INT64 (no threshold, and the aggregation is not any/recency_within),
    that text must equal the Jetstream expression exactly. Where one side does
    (any, recency_within, or any aggregation with a threshold), Highwind always
    returns INT64 and Jetstream does not unless something follows the boolean, so
    the two compute the same value without being the same text; that half of this
    test documents the known gap instead of asserting a false equality.
    """

    @pytest.mark.parametrize(
        "fields",
        [
            {"aggregation": "sum", "column": "a"},
            {"aggregation": "sum", "column": "a", "keep_nulls": True},
            {"aggregation": "sum_where", "column": "a", "where": [{"column": "b"}]},
            {
                "aggregation": "sum_where",
                "column": "a",
                "where": [{"column": "b"}],
                "keep_nulls": True,
            },
            {"aggregation": "count", "column": "a"},
            {"aggregation": "count_where", "column": "a"},
            {
                "aggregation": "count_where",
                "where": [{"column": "a", "op": "LIKE", "value": "%x%"}],
            },
            {
                "aggregation": "count_where",
                "where": [{"column": "a", "op": "IN", "value": ["x", "y"]}],
            },
            {
                "aggregation": "count_where",
                "where": [
                    {
                        "any_of": [
                            {"column": "a", "op": "=", "value": 1},
                            {"column": "b", "op": "=", "value": 2},
                        ]
                    }
                ],
            },
            {"aggregation": "count_days", "column": "submission_date"},
            {
                "aggregation": "count_days",
                "column": "submission_date",
                "where": [{"column": "a", "op": ">", "value": 0}],
            },
        ],
    )
    def test_collapses_to_jetstream_text(self, fields):
        metric = parse_metric(**fields)
        bucketed = metric.bucketed_aggregation

        collapsed = bucketed.finalize_sql(bucketed.bucket_aggregate)

        assert render(collapsed) == render(metric.select_expression_from_aggregation)

    @pytest.mark.parametrize(
        "fields",
        [
            {"aggregation": "any", "column": "a"},
            {"aggregation": "any", "column": "a", "keep_nulls": True},
            {"aggregation": "recency_within", "column": "a", "within_days": 3},
            {"aggregation": "sum", "column": "a", "threshold": {"op": ">", "value": 0}},
            {
                "aggregation": "recency_within",
                "column": "days_since_desktop_active",
                "encoding": "days",
                "within_days": 3,
            },
            {
                "aggregation": "sum_where",
                "column": "a",
                "where": [{"column": "b"}],
                "threshold": {"op": ">", "value": 0},
            },
        ],
    )
    def test_collapses_to_the_same_value_not_text(self, fields):
        metric = parse_metric(**fields)
        bucketed = metric.bucketed_aggregation

        collapsed = render(bucketed.finalize_sql(bucketed.bucket_aggregate))
        jetstream = render(metric.select_expression_from_aggregation)

        assert collapsed != jetstream
        assert collapsed.startswith("CAST(")
        assert collapsed.endswith("AS INT64)")

    def test_sum_no_rows_collapses_to_null_with_keep_nulls(self):
        metric = parse_metric(aggregation="sum", column="a", keep_nulls=True)
        bucketed = metric.bucketed_aggregation

        assert bucketed.no_rows == "NULL"
        assert render(bucketed.finalize_sql(bucketed.no_rows)) == "NULL"

    def test_sum_where_no_rows_collapses_to_null_with_keep_nulls(self):
        metric = parse_metric(
            aggregation="sum_where", column="a", where=[{"column": "b"}], keep_nulls=True
        )
        bucketed = metric.bucketed_aggregation

        assert bucketed.no_rows == "NULL"
        assert render(bucketed.finalize_sql(bucketed.no_rows)) == "NULL"

    def test_any_no_rows_collapses_to_null_with_keep_nulls(self):
        metric = parse_metric(aggregation="any", column="a", keep_nulls=True)
        bucketed = metric.bucketed_aggregation

        assert bucketed.no_rows == "NULL"
        assert render(bucketed.finalize_sql(bucketed.no_rows)) == "CAST(NULL > 0 AS INT64)"

    def test_sum_no_rows_with_threshold_stays_null_with_keep_nulls(self):
        metric = parse_metric(
            aggregation="sum", column="a", keep_nulls=True, threshold={"op": ">", "value": 0}
        )
        bucketed = metric.bucketed_aggregation

        assert render(metric.select_expression_from_aggregation) == "SUM(a) > 0"
        assert bucketed.no_rows == "NULL"
        assert render(bucketed.finalize_sql(bucketed.no_rows)) == "CAST(NULL > 0 AS INT64)"

    def test_sum_no_rows_with_threshold_and_scale_stays_null_with_keep_nulls(self):
        metric = parse_metric(
            aggregation="sum",
            column="a",
            keep_nulls=True,
            threshold={"op": ">", "value": 0},
            scale=10,
        )
        bucketed = metric.bucketed_aggregation

        assert render(metric.select_expression_from_aggregation) == (
            "CAST(SUM(a) > 0 AS INT64) * 10"
        )
        assert bucketed.no_rows == "NULL"
        assert render(bucketed.finalize_sql(bucketed.no_rows)) == "(CAST(NULL > 0 AS INT64)) * 10"


class TestResolve:
    def test_definitions_metric_resolves_without_recursion(self, experiments):
        metrics = {
            "active_hours": {
                "data_source": "clients_daily",
                "aggregation": "sum",
                "column": "active_hours_sum",
                "statistics": {"bootstrap_mean": {}},
            }
        }

        [summary] = resolve_weekly(
            {"metrics": {"weekly": ["active_hours"]}}, metrics, experiments[0]
        )

        assert summary.metric.select_expression == "COALESCE(SUM(active_hours_sum), 0)"
        assert summary.metric.data_source.name == "clients_daily"
        assert summary.statistic.name == "bootstrap_mean"

    def test_experiment_config_metric(self, experiments):
        [summary] = resolve_weekly(
            {
                "metrics": {
                    "weekly": ["retained"],
                    "retained": {
                        "data_source": "clients_daily",
                        "aggregation": "sum",
                        "column": "pings_aggregated_by_this_row",
                        "threshold": {"op": ">", "value": 0},
                        "statistics": {"binomial": {}},
                    },
                }
            },
            {},
            experiments[0],
        )

        assert summary.metric.select_expression == (
            "COALESCE(SUM(pings_aggregated_by_this_row), 0) > 0"
        )
