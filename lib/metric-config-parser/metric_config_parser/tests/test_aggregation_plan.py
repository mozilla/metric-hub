import shutil
from pathlib import Path

import pytest

from metric_config_parser.aggregation import Combine
from metric_config_parser.aggregation_plan import AggregationSource, aggregation_plan
from metric_config_parser.config import LocalConfigCollection

TEST_DIR = Path(__file__).parent
FIXTURE_DIR = TEST_DIR / "data" / "nimbus_repo"


def load_collection():
    return LocalConfigCollection.from_local_path(FIXTURE_DIR)


class TestAggregationPlan:
    def test_missing_metric_names_are_reported_not_raised(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["not_a_real_metric"])

        assert plan.missing == ["not_a_real_metric"]
        assert plan.metrics == {}
        assert plan.sources == {}

    def test_two_metrics_sharing_one_source_group_together(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["active_hours", "days_of_use"])

        assert set(plan.sources) == {"clients_daily"}
        assert plan.metrics["active_hours"].data_source == "clients_daily"
        assert plan.metrics["days_of_use"].data_source == "clients_daily"

    def test_source_columns_are_the_union_including_a_where_metric(self):
        collection = load_collection()

        plan = aggregation_plan(
            collection,
            "firefox_desktop",
            ["active_hours", "days_of_use", "qualified_cumulative_days_of_use"],
        )

        source = plan.sources["clients_daily"]
        assert source.from_expression == "mozdata.telemetry.clients_daily"
        assert source.client_id_column == "client_id"
        assert source.group_id_column == "profile_group_id"
        assert source.analysis_units == ("client_id", "profile_group_id")
        assert source.submission_date_column == "submission_date"
        assert source.columns == (
            "active_hours_sum",
            "scalar_parent_browser_engagement_total_uri_count_normal_and_private_mode_sum",
            "submission_date",
        )

    def test_source_grouping_separates_metrics_on_different_sources(self):
        collection = load_collection()

        plan = aggregation_plan(
            collection, "firefox_desktop", ["active_hours", "active_in_last_3_days_legacy"]
        )

        assert set(plan.sources) == {"clients_daily", "firefox_desktop_active_users_view"}
        assert plan.sources["clients_daily"].columns == ("active_hours_sum",)
        assert plan.sources["firefox_desktop_active_users_view"].columns == ("days_active_bits",)

    def test_cumulative_window_fields_pass_through(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["active_hours"])

        metric = plan.metrics["active_hours"]
        assert metric.cumulative_window == 7
        assert metric.incremental_window is None
        assert metric.repeat_windows is True
        assert metric.aggregation.bucket_aggregate == "COALESCE(SUM(active_hours_sum), 0)"
        assert metric.aggregation.combine == Combine.SUM

    def test_incremental_window_fields_pass_through(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["retained"])

        metric = plan.metrics["retained"]
        assert metric.cumulative_window is None
        assert metric.incremental_window == 7
        assert metric.repeat_windows is True

    def test_any_with_column_shorthand_bucketed_aggregation(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["is_default_browser"])

        metric = plan.metrics["is_default_browser"]
        assert metric.aggregation.bucket_aggregate == "COUNTIF(is_default_browser)"
        assert metric.aggregation.finalize == "CAST({combined} > 0 AS INT64)"

    def test_recency_within_bucketed_aggregation(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["active_in_last_3_days_legacy"])

        metric = plan.metrics["active_in_last_3_days_legacy"]
        assert metric.aggregation.combine == Combine.MIN
        assert metric.aggregation.no_rows == "30"
        assert metric.aggregation.finalize == "CAST({combined} < 3 AS INT64)"

    def test_resolved_and_missing_names_can_be_requested_together(self):
        collection = load_collection()

        plan = aggregation_plan(
            collection, "firefox_desktop", ["active_hours", "not_a_real_metric"]
        )

        assert plan.missing == ["not_a_real_metric"]
        assert set(plan.metrics) == {"active_hours"}

    def test_dotted_column_is_projected_under_a_flat_name(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["glean_counter_example"])

        source = plan.sources["clients_daily"]
        assert source.columns == (
            "metrics.counter.example_counter AS metrics__counter__example_counter",
        )

        metric = plan.metrics["glean_counter_example"]
        assert (
            metric.aggregation.bucket_aggregate
            == "COALESCE(SUM(metrics__counter__example_counter), 0)"
        )

    def test_dotted_column_shares_a_source_with_a_plain_column(self):
        collection = load_collection()

        plan = aggregation_plan(
            collection, "firefox_desktop", ["glean_counter_example", "active_hours"]
        )

        source = plan.sources["clients_daily"]
        assert source.columns == (
            "active_hours_sum",
            "metrics.counter.example_counter AS metrics__counter__example_counter",
        )

    def test_dotted_column_select_expression_keeps_the_full_path(self):
        collection = load_collection()

        metric = collection.get_nimbus_metric_definition("glean_counter_example", "firefox_desktop")

        assert metric is not None
        assert (
            metric.select_expression_from_aggregation
            == '{{agg_sum("metrics.counter.example_counter")}}'
        )

    def test_dotted_condition_column_is_projected_under_a_flat_name(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["glean_counter_where_example"])

        source = plan.sources["clients_daily"]
        assert source.columns == (
            "metrics.counter.example_counter AS metrics__counter__example_counter",
        )

        metric = plan.metrics["glean_counter_where_example"]
        assert (
            metric.aggregation.bucket_aggregate == "COUNTIF(metrics__counter__example_counter > 0)"
        )

    def test_plain_column_is_unchanged_in_the_plan(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["active_hours"])

        source = plan.sources["clients_daily"]
        assert source.columns == ("active_hours_sum",)
        assert plan.metrics["active_hours"].aggregation.bucket_aggregate == (
            "COALESCE(SUM(active_hours_sum), 0)"
        )

    def test_colliding_projected_columns_raise(self):
        collection = load_collection()

        with pytest.raises(ValueError, match="both project to 'metrics__counter__example_counter'"):
            aggregation_plan(
                collection,
                "firefox_desktop",
                ["glean_counter_example", "glean_counter_collision_example"],
            )

    def test_resolves_metric_using_data_source_declared_in_nimbus(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            f"{nimbus_file.read_text()}\n[data_sources.nimbus_only_source]\n"
            'from_expression = "mozdata.foo.bar"\n'
            'submission_date_column = "submission_date"\n\n'
            "[metrics.nimbus_sourced_metric]\n"
            'data_source = "nimbus_only_source"\n'
            'aggregation = "sum"\n'
            'column = "x"\n'
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["nimbus_sourced_metric"])

        assert plan.missing == []
        assert plan.sources["nimbus_only_source"].from_expression == "mozdata.foo.bar"
        assert plan.metrics["nimbus_sourced_metric"].data_source == "nimbus_only_source"

    def test_plan_ordering_is_deterministic(self):
        collection = load_collection()

        plan = aggregation_plan(
            collection,
            "firefox_desktop",
            ["retained", "active_hours", "days_of_use", "qualified_cumulative_days_of_use"],
        )

        assert list(plan.metrics) == sorted(plan.metrics)
        assert list(plan.sources) == sorted(plan.sources)

    def test_is_binary_false_for_plain_sum(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["active_hours"])

        assert plan.metrics["active_hours"].is_binary is False

    def test_is_binary_false_for_count_and_count_where(self):
        collection = load_collection()

        plan = aggregation_plan(
            collection,
            "firefox_desktop",
            ["days_of_use", "qualified_cumulative_days_of_use"],
        )

        assert plan.metrics["days_of_use"].is_binary is False
        assert plan.metrics["qualified_cumulative_days_of_use"].is_binary is False

    def test_is_binary_true_for_any(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["is_default_browser"])

        assert plan.metrics["is_default_browser"].is_binary is True

    def test_is_binary_true_for_recency_within(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["active_in_last_3_days_legacy"])

        assert plan.metrics["active_in_last_3_days_legacy"].is_binary is True

    def test_is_binary_true_for_sum_with_threshold(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["retained"])

        assert plan.metrics["retained"].is_binary is True

    def test_winsorize_fields_default_to_none(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["active_hours"])

        metric = plan.metrics["active_hours"]
        assert metric.winsorize_quantile is None
        assert metric.winsorize_threshold is None

    def test_winsorize_quantile_passes_through_unchanged(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            nimbus_file.read_text().replace(
                "[metrics.glean_counter_example]",
                "[metrics.glean_counter_example]\nwinsorize_quantile = 0.995",
            )
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["glean_counter_example"])

        assert plan.metrics["glean_counter_example"].winsorize_quantile == 0.995
        assert plan.metrics["glean_counter_example"].winsorize_threshold is None

    def test_winsorize_quantile_one_is_preserved_as_explicitly_off(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            nimbus_file.read_text().replace(
                "[metrics.glean_counter_example]",
                "[metrics.glean_counter_example]\nwinsorize_quantile = 1",
            )
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["glean_counter_example"])

        metric = plan.metrics["glean_counter_example"]
        assert metric.winsorize_quantile == 1
        assert metric.winsorize_quantile is not None

    def test_winsorize_threshold_passes_through_unchanged(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            nimbus_file.read_text().replace(
                "[metrics.glean_counter_example]",
                "[metrics.glean_counter_example]\nwinsorize_threshold = 500",
            )
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["glean_counter_example"])

        assert plan.metrics["glean_counter_example"].winsorize_threshold == 500
        assert plan.metrics["glean_counter_example"].winsorize_quantile is None

    def test_winsorize_fields_do_not_change_generated_sql(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            nimbus_file.read_text().replace(
                "[metrics.glean_counter_example]",
                "[metrics.glean_counter_example]\nwinsorize_quantile = 0.995",
            )
        )

        without_winsorize = load_collection()
        with_winsorize = LocalConfigCollection.from_local_path(tmp_path)

        plan_without = aggregation_plan(
            without_winsorize, "firefox_desktop", ["glean_counter_example"]
        )
        plan_with = aggregation_plan(with_winsorize, "firefox_desktop", ["glean_counter_example"])

        assert (
            plan_without.metrics["glean_counter_example"].aggregation
            == plan_with.metrics["glean_counter_example"].aggregation
        )


class TestRatioAggregationPlan:
    def test_ratio_requested_alone_includes_its_components(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            f"{nimbus_file.read_text()}\n"
            "[metrics.example_ratio]\n"
            'aggregation = "ratio"\n'
            'numerator = "active_hours"\n'
            'denominator = "days_of_use"\n'
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["example_ratio"])

        assert plan.missing == []
        assert set(plan.ratios) == {"example_ratio"}
        assert plan.ratios["example_ratio"].numerator == "active_hours"
        assert plan.ratios["example_ratio"].denominator == "days_of_use"
        assert set(plan.metrics) == {"active_hours", "days_of_use"}
        assert "example_ratio" not in plan.metrics

    def test_ratio_with_a_missing_component_is_reported_missing(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            f"{nimbus_file.read_text()}\n"
            "[metrics.example_ratio]\n"
            'aggregation = "ratio"\n'
            'numerator = "active_hours"\n'
            'denominator = "not_a_real_metric"\n'
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["example_ratio"])

        assert plan.missing == ["example_ratio"]
        assert plan.ratios == {}
        assert plan.metrics == {}
        assert plan.sources == {}

    def test_two_ratios_sharing_a_component_resolve_it_once(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            f"{nimbus_file.read_text()}\n"
            "[metrics.example_ratio_one]\n"
            'aggregation = "ratio"\n'
            'numerator = "active_hours"\n'
            'denominator = "days_of_use"\n\n'
            "[metrics.example_ratio_two]\n"
            'aggregation = "ratio"\n'
            'numerator = "qualified_cumulative_days_of_use"\n'
            'denominator = "days_of_use"\n'
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(
            collection, "firefox_desktop", ["example_ratio_one", "example_ratio_two"]
        )

        assert plan.missing == []
        assert set(plan.ratios) == {"example_ratio_one", "example_ratio_two"}
        assert set(plan.metrics) == {
            "active_hours",
            "days_of_use",
            "qualified_cumulative_days_of_use",
        }

    def test_ratio_and_one_of_its_own_components_both_requested_resolve_once(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            f"{nimbus_file.read_text()}\n"
            "[metrics.example_ratio]\n"
            'aggregation = "ratio"\n'
            'numerator = "active_hours"\n'
            'denominator = "days_of_use"\n'
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["example_ratio", "active_hours"])

        assert plan.missing == []
        assert set(plan.ratios) == {"example_ratio"}
        assert set(plan.metrics) == {"active_hours", "days_of_use"}


class TestColumnFormSource:
    def test_map_column_source_is_the_map_not_the_expression(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        map_column = "metrics.labeled_counter.cert_verifier_cert_revocation_mechanisms"
        nimbus_file.write_text(
            f"{nimbus_file.read_text()}\n"
            "[metrics.crlite_use_counter]\n"
            'data_source = "clients_daily"\n'
            'aggregation = "sum"\n'
            f'column = {{ map = "{map_column}", key = "CRLite" }}\n'
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["crlite_use_counter"])

        assert plan.sources["clients_daily"].columns == (
            "metrics.labeled_counter.cert_verifier_cert_revocation_mechanisms AS "
            "metrics__labeled_counter__cert_verifier_cert_revocation_mechanisms",
        )
        assert plan.metrics["crlite_use_counter"].aggregation.bucket_aggregate == (
            "COALESCE(SUM(mozfun.map.get_key(metrics__labeled_counter__"
            "cert_verifier_cert_revocation_mechanisms, 'CRLite')), 0)"
        )

    def test_json_column_source_in_a_condition(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            f"{nimbus_file.read_text()}\n"
            "[metrics.pin_prompt_accepted]\n"
            'data_source = "clients_daily"\n'
            'aggregation = "any"\n\n'
            "[[metrics.pin_prompt_accepted.where]]\n"
            'column = { json = "event_extra", path = "result" }\n'
            'op = "="\n'
            'value = "success_pinned"\n'
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["pin_prompt_accepted"])

        assert plan.sources["clients_daily"].columns == ("event_extra",)

    def test_dotted_json_column_in_a_condition_is_projected(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            f"{nimbus_file.read_text()}\n"
            "[metrics.pin_prompt_accepted_dotted]\n"
            'data_source = "clients_daily"\n'
            'aggregation = "any"\n\n'
            "[[metrics.pin_prompt_accepted_dotted.where]]\n"
            'column = { json = "metrics.text.event_extra", path = "result" }\n'
            'op = "="\n'
            'value = "success_pinned"\n'
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["pin_prompt_accepted_dotted"])

        assert plan.sources["clients_daily"].columns == (
            "metrics.text.event_extra AS metrics__text__event_extra",
        )
        assert plan.metrics["pin_prompt_accepted_dotted"].aggregation.bucket_aggregate == (
            "COUNTIF(JSON_VALUE(metrics__text__event_extra, '$.result') = 'success_pinned')"
        )


class TestConditionOperatorSource:
    def test_any_of_contributes_every_clause_column(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            f"{nimbus_file.read_text()}\n"
            "[metrics.site_breakage_uses]\n"
            'data_source = "clients_daily"\n'
            'aggregation = "any"\n\n'
            "[[metrics.site_breakage_uses.where]]\n"
            "any_of = [\n"
            '  { column = "event_name", op = "=", value = "send" },\n'
            '  { column = "event_category", op = "=", value = "send_more_info" },\n'
            "]\n"
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["site_breakage_uses"])

        assert plan.sources["clients_daily"].columns == ("event_category", "event_name")

    def test_any_of_with_a_dotted_column_is_projected(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            f"{nimbus_file.read_text()}\n"
            "[metrics.site_breakage_uses_dotted]\n"
            'data_source = "clients_daily"\n'
            'aggregation = "any"\n\n'
            "[[metrics.site_breakage_uses_dotted.where]]\n"
            "any_of = [\n"
            '  { column = "metrics.text.event_name", op = "=", value = "send" },\n'
            '  { column = "event_category", op = "=", value = "send_more_info" },\n'
            "]\n"
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["site_breakage_uses_dotted"])

        assert plan.sources["clients_daily"].columns == (
            "event_category",
            "metrics.text.event_name AS metrics__text__event_name",
        )
        assert plan.metrics["site_breakage_uses_dotted"].aggregation.bucket_aggregate == (
            "COUNTIF(metrics__text__event_name = 'send' OR event_category = 'send_more_info')"
        )

    def test_like_and_in_columns_are_the_underlying_column(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            f"{nimbus_file.read_text()}\n"
            "[metrics.pip_disabled]\n"
            'data_source = "clients_daily"\n'
            'aggregation = "count_where"\n'
            'threshold = { op = ">", value = 0 }\n\n'
            "[[metrics.pip_disabled.where]]\n"
            'column = "event_category"\n'
            'op = "="\n'
            'value = "pictureinpicture"\n\n'
            "[[metrics.pip_disabled.where]]\n"
            'column = "event_name"\n'
            'op = "LIKE"\n'
            'value = "%disable%"\n'
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["pip_disabled"])

        assert plan.sources["clients_daily"].columns == ("event_category", "event_name")

    def test_a_templated_data_source_exposes_its_template_and_default(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            f"{nimbus_file.read_text()}\n"
            "[data_sources.templated_baseline]\n"
            'from_expression = "mozdata.{dataset}.baseline"\n'
            'default_dataset = "org_mozilla_firefox"\n\n'
            "[metrics.templated_dataset_metric]\n"
            'data_source = "templated_baseline"\n'
            'aggregation = "count"\n'
            'column = "submission_date"\n'
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["templated_dataset_metric"])

        source = plan.sources["templated_baseline"]
        assert source.from_expression_template == "mozdata.{dataset}.baseline"
        assert source.default_dataset == "org_mozilla_firefox"
        assert source.from_expression == "mozdata.org_mozilla_firefox.baseline"

    def test_a_templated_data_source_renders_for_a_given_dataset_and_for_none(self, tmp_path):
        shutil.copytree(FIXTURE_DIR, tmp_path, dirs_exist_ok=True)
        nimbus_file = tmp_path / "nimbus" / "definitions" / "firefox_desktop.toml"
        nimbus_file.write_text(
            f"{nimbus_file.read_text()}\n"
            "[data_sources.templated_baseline]\n"
            'from_expression = "mozdata.{dataset}.baseline"\n'
            'default_dataset = "org_mozilla_firefox"\n\n'
            "[metrics.templated_dataset_metric]\n"
            'data_source = "templated_baseline"\n'
            'aggregation = "count"\n'
            'column = "submission_date"\n'
        )

        collection = LocalConfigCollection.from_local_path(tmp_path)
        plan = aggregation_plan(collection, "firefox_desktop", ["templated_dataset_metric"])

        source = plan.sources["templated_baseline"]
        assert source.from_expr_for("org_mozilla_firefox_beta") == (
            "mozdata.org_mozilla_firefox_beta.baseline"
        )
        assert source.from_expr_for(None) == "mozdata.org_mozilla_firefox.baseline"
        assert source.from_expr_for(None) == source.from_expression

    def test_a_non_templated_data_source_renders_to_itself_for_any_dataset(self):
        collection = load_collection()

        plan = aggregation_plan(collection, "firefox_desktop", ["active_hours"])

        source = plan.sources["clients_daily"]
        assert source.from_expression_template == source.from_expression
        assert source.default_dataset is None
        assert source.from_expr_for(None) == source.from_expression
        assert source.from_expr_for("some_other_dataset") == source.from_expression

    def test_a_source_built_without_the_dataset_fields_still_renders(self):
        source = AggregationSource(
            data_source="clients_daily",
            from_expression="mozdata.telemetry.clients_daily",
            client_id_column="client_id",
            group_id_column="profile_group_id",
            analysis_units=("client_id", "profile_group_id"),
            submission_date_column="submission_date",
            columns=("active_hours_sum",),
        )

        assert source.from_expr_for(None) == source.from_expression
        assert source.from_expr_for("x") == source.from_expression
