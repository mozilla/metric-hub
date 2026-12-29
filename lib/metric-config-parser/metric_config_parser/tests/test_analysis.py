from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

import attr
import pytest
import toml
from cattrs.errors import ClassValidationError
from mozilla_nimbus_schemas.jetstream import AnalysisBasis

from metric_config_parser import AnalysisUnit
from metric_config_parser.analysis import AnalysisConfiguration, AnalysisSpec
from metric_config_parser.data_source import DataSource
from metric_config_parser.errors import InvalidConfigurationException
from metric_config_parser.exposure_signal import AnalysisWindow, ExposureSignal
from metric_config_parser.metric import AnalysisPeriod, DefinitionNotFound
from metric_config_parser.parameter import ParameterDefinition, ParameterSpec

TEST_DIR = Path(__file__).parent
DEFAULT_METRICS_CONFIG = TEST_DIR / "data" / "jetstream" / "defaults" / "firefox_desktop.toml"


class TestAnalysisSpec:
    def test_trivial_configuration(self, experiments, config_collection):
        spec = AnalysisSpec.from_dict({})
        assert isinstance(spec, AnalysisSpec)
        cfg = spec.resolve(experiments[0], config_collection)
        assert isinstance(cfg, AnalysisConfiguration)
        assert cfg.experiment.segments == []

    def test_scalar_metrics_throws_exception(self):
        config_str = dedent(
            """
            [metrics]
            weekly = "my_cool_metric"
            """
        )
        with pytest.raises(ClassValidationError):
            AnalysisSpec.from_dict(toml.loads(config_str))

    def test_template_expansion(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["my_cool_metric"]
            [metrics.my_cool_metric]
            data_source = "main"
            select_expression = "{{agg_histogram_mean('payload.content.my_cool_histogram')}}"

            [metrics.my_cool_metric.statistics.bootstrap_mean]
            """
        )
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        metric = next(
            m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "my_cool_metric"
        ).metric
        assert "agg_histogram_mean" not in metric.select_expression
        assert "hist.extract" in metric.select_expression

    def test_recognizes_metrics(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["view_about_logins"]
            """
        )
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        assert (
            len(
                [
                    m
                    for m in cfg.metrics[AnalysisPeriod.WEEK]
                    if m.metric.name == "view_about_logins"
                ]
            )
            == 1
        )

    def test_duplicate_metrics_are_okay(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["unenroll", "unenroll", "active_hours"]

            [metrics.unenroll.statistics.binomial]
            [metrics.active_hours.statistics.bootstrap_mean]
            """
        )
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        assert (
            len([m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "unenroll"]) == 1
        )

    def test_data_source_definition(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam", "taunts"]
            [metrics.spam]
            data_source = "eggs"
            select_expression = "1"
            [metrics.spam.statistics.bootstrap_mean]

            [metrics.taunts]
            data_source = "silly_knight"
            select_expression = "1"
            [metrics.taunts.statistics.bootstrap_mean]

            [data_sources.eggs]
            from_expression = "england.camelot"
            client_id_column = "client_info.client_id"

            [data_sources.silly_knight]
            from_expression = "france"
            experiments_column_type = "none"

            [metrics.forgotten_metric]
            data_souRce = "silly_knight"
            select_expression = "1"
            [metrics.forgotten_metric.statistics.bootstrap_mean]
            """
        )
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        spam = next(m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam").metric
        taunts = next(
            m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "taunts"
        ).metric
        assert spam.data_source.name == "eggs"
        assert "camelot" in spam.data_source.from_expression
        assert "client_info" in spam.data_source.client_id_column
        assert spam.data_source.experiments_column_type == "simple"
        assert taunts.data_source.experiments_column_type is None

    def test_data_source_from_expression_experiment_templating(
        self, experiments, config_collection
    ):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam"]
            [metrics.spam]
            data_source = "messaging_events"
            select_expression = "1"
            [metrics.spam.statistics.bootstrap_mean]

            [data_sources.messaging_events]
            from_expression = \"\"\"(
                SELECT *
                FROM mozdata.telemetry.messaging
                WHERE STARTS_WITH(message_key, '{{experiment.normandy_slug}}:')
            )\"\"\"
            experiments_column_type = "none"
            """
        )
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        spam = next(m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam").metric

        from_expression = spam.data_source.from_expression
        assert "{{" not in from_expression
        assert "{experiment" not in from_expression
        assert "normandy-test-slug:" in from_expression

    def test_data_source_from_expression_experiment_date_helpers(
        self, experiments, config_collection
    ):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam"]
            [metrics.spam]
            data_source = "messaging_events"
            select_expression = "1"
            [metrics.spam.statistics.bootstrap_mean]

            [data_sources.messaging_events]
            from_expression = "(SELECT 1 WHERE submission_date BETWEEN {{experiment.start_date_str}} AND {{experiment.last_enrollment_date_str}})"
            experiments_column_type = "none"
            """  # noqa:E501
        )
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        spam = next(m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam").metric

        from_expression = spam.data_source.from_expression
        assert "{{" not in from_expression
        assert "2019-12-01" in from_expression

    def test_data_source_from_expression_dataset_and_experiment(
        self, experiments, config_collection
    ):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam"]
            [metrics.spam]
            data_source = "messaging_events"
            select_expression = "1"
            [metrics.spam.statistics.bootstrap_mean]

            [data_sources.messaging_events]
            from_expression = "mozdata.{dataset}.events WHERE e = '{{experiment.normandy_slug}}'"
            default_dataset = "telemetry"
            experiments_column_type = "none"
            """
        )
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        spam = next(m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam").metric

        data_source = spam.data_source
        assert "{dataset}" in data_source.from_expression
        assert "normandy-test-slug" in data_source.from_expression
        assert (
            data_source.from_expr_for(None)
            == "mozdata.telemetry.events WHERE e = 'normandy-test-slug'"
        )

    def test_data_source_from_expression_literal_braces_preserved(
        self, experiments, config_collection
    ):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam"]
            [metrics.spam]
            data_source = "search_and_addons"
            select_expression = "1"
            [metrics.spam.statistics.bootstrap_mean]

            [data_sources.search_and_addons]
            from_expression = "(SELECT '{{d10d0bf8-f5b5-c8b4-a8b2-2b9879e08c5d}}')"
            experiments_column_type = "none"
            """
        )
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        spam = next(m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam").metric

        data_source = spam.data_source
        assert data_source.from_expression == "(SELECT '{{d10d0bf8-f5b5-c8b4-a8b2-2b9879e08c5d}}')"
        rendered = data_source.from_expr_for(None)
        assert rendered == "(SELECT '{d10d0bf8-f5b5-c8b4-a8b2-2b9879e08c5d}')"

    def test_data_source_from_expression_unknown_variable_raises(
        self, experiments, config_collection
    ):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam"]
            [metrics.spam]
            data_source = "messaging_events"
            select_expression = "1"
            [metrics.spam.statistics.bootstrap_mean]

            [data_sources.messaging_events]
            from_expression = "(SELECT '{{experiment.normandy_slug}}' WHERE x = '{{nope}}')"
            experiments_column_type = "none"
            """
        )
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        with pytest.raises(ValueError, match="nope"):
            spec.resolve(experiments[0], config_collection)

    def test_data_source_from_expression_unknown_variable_only_warns(
        self, experiments, config_collection, caplog
    ):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam"]
            [metrics.spam]
            data_source = "messaging_events"
            select_expression = "1"
            [metrics.spam.statistics.bootstrap_mean]

            [data_sources.messaging_events]
            from_expression = "(SELECT '{{slug}}')"
            experiments_column_type = "none"
            """
        )
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        spam = next(m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam").metric

        assert spam.data_source.from_expression == "(SELECT '{{slug}}')"
        assert any("slug" in record.message for record in caplog.records)

    def test_data_source_from_expression_in_join(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam"]
            [metrics.spam]
            data_source = "baseline"
            select_expression = "1"
            [metrics.spam.statistics.bootstrap_mean]

            [data_sources.baseline]
            from_expression = "mozdata.telemetry.baseline"
            experiments_column_type = "none"

            [data_sources.messaging_events]
            from_expression = "(SELECT '{{experiment.normandy_slug}}')"
            experiments_column_type = "none"

            [data_sources.baseline.joins.messaging_events]
            on_expression = "messaging_events.client_id = baseline.client_id"
            """
        )
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        spam = next(m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam").metric

        joined = spam.data_source.joins[0].data_source
        assert joined.name == "messaging_events"
        assert "normandy-test-slug" in joined.from_expression

    def test_data_source_definition_not_mutated_by_resolve(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam"]
            [metrics.spam]
            data_source = "messaging_events"
            select_expression = "1"
            [metrics.spam.statistics.bootstrap_mean]

            [data_sources.messaging_events]
            from_expression = "(SELECT '{{experiment.normandy_slug}}')"
            experiments_column_type = "none"
            """
        )
        other_experiment = attr.evolve(experiments[0], normandy_slug="other-slug")

        spec_a = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg_a = spec_a.resolve(experiments[0], config_collection)
        spam_a = next(
            m for m in cfg_a.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam"
        ).metric
        assert "normandy-test-slug" in spam_a.data_source.from_expression

        spec_b = AnalysisSpec.from_dict(toml.loads(config_str))
        # The unresolved definition still carries the raw Jinja template.
        assert "{{" in spec_b.data_sources.definitions["messaging_events"].from_expression
        cfg_b = spec_b.resolve(other_experiment, config_collection)
        spam_b = next(
            m for m in cfg_b.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam"
        ).metric
        assert "other-slug" in spam_b.data_source.from_expression
        assert "normandy-test-slug" not in spam_b.data_source.from_expression

    def test_exposure_signal_data_source_from_expression(self, experiments, config_collection):
        config_str = dedent(
            """
            [experiment.exposure_signal]
            name = "spotlight_exposure"
            data_source = "messaging_events"
            select_expression = "1"
            friendly_name = "Spotlight Exposure"
            description = "Spotlight exposure"
            window_start = 0
            window_end = 7

            [data_sources.messaging_events]
            from_expression = "(SELECT '{{experiment.normandy_slug}}')"
            experiments_column_type = "none"
            """
        )
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)

        assert "normandy-test-slug" in cfg.experiment.exposure_signal.data_source.from_expression

    def test_definitions_override_other_metrics(self, experiments, config_collection):
        """Test that config definitions override mozanalysis definitions.
        Users can specify a metric with the same name as a metric built into mozanalysis.
        The user's metric from the config file should win.
        """
        config_str = dedent(
            """
            [metrics]
            weekly = ["active_hours"]
            """
        )
        default_spec = AnalysisSpec.from_dict(toml.load(DEFAULT_METRICS_CONFIG))
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        spec.merge(default_spec)
        cfg = spec.resolve(experiments[0], config_collection)
        stock = next(
            m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "active_hours"
        ).metric

        config_str = dedent(
            """
            [metrics]
            weekly = ["active_hours"]
            [metrics.active_hours]
            select_expression = "spam"
            data_source = "main"

            [metrics.active_hours.statistics.bootstrap_mean]
            """
        )
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        custom = next(
            m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "active_hours"
        ).metric

        assert stock != custom
        assert custom.select_expression == "spam"
        assert stock.select_expression != custom.select_expression

    def test_overwrite_statistic(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam"]

            [metrics.spam]
            data_source = "main"
            select_expression = "1"

            [metrics.spam.statistics.bootstrap_mean]
            num_samples = 10
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        bootstrap_mean = next(
            m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam"
        ).statistic
        bootstrap_mean.name = "bootstrap_mean"

        assert bootstrap_mean.params["num_samples"] == 10

    def test_overwrite_default_statistic(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["active_hours"]

            [metrics.active_hours.statistics.deciles]
            num_samples = 10
            """
        )

        default_spec = AnalysisSpec.from_dict(toml.load(DEFAULT_METRICS_CONFIG))
        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        default_spec.merge(spec)
        cfg = default_spec.resolve(experiments[0], config_collection)
        bootstrap_mean = next(
            m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "active_hours"
        ).statistic
        bootstrap_mean.name = "deciles"

        assert bootstrap_mean.params["num_samples"] == 10

    def test_pre_treatment(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam"]

            [metrics.spam]
            data_source = "main"
            select_expression = "1"

            [metrics.spam.statistics.bootstrap_mean]
            num_samples = 10
            pre_treatments = ["remove_nulls"]
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        pre_treatments = next(
            m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam"
        ).pre_treatments

        assert len(pre_treatments) == 1
        assert pre_treatments[0].name == "remove_nulls"

    def test_merge_configs(self, experiments, config_collection):
        orig_conf = dedent(
            """
            [metrics]
            weekly = ["spam"]

            [metrics.spam]
            data_source = "main"
            select_expression = "1"

            [metrics.spam.statistics.bootstrap_mean]
            num_samples = 10
            """
        )

        custom_conf = dedent(
            """
            [metrics]
            weekly = ["foo"]

            [metrics.foo]
            data_source = "main"
            select_expression = "2"

            [metrics.foo.statistics.bootstrap_mean]
            num_samples = 100
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(orig_conf))
        spec.merge(AnalysisSpec.from_dict(toml.loads(custom_conf)))
        cfg = spec.resolve(experiments[0], config_collection)

        assert len(cfg.metrics[AnalysisPeriod.WEEK]) == 2
        assert len([m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam"]) == 1
        assert len([m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "foo"]) == 1

    def test_resolve_config_override_outcome_metric(self, experiments, config_collection):
        custom_conf = dedent(
            """
            [metrics]
            weekly = ["meals_eaten"]

            [metrics.meals_eaten]
            data_source = "main"
            select_expression = "2"
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(custom_conf))
        cfg = spec.resolve(experiments[5], config_collection)

        meals_eaten = next(
            m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "meals_eaten"
        )

        assert len(cfg.metrics[AnalysisPeriod.WEEK]) == 2
        assert meals_eaten.metric.name == "meals_eaten"
        assert meals_eaten.metric.data_source.name == "main"
        assert meals_eaten.metric.select_expression == "2"
        assert meals_eaten.metric.friendly_name == "Meals eaten"
        assert meals_eaten.metric.description == "Number of consumed meals"
        assert meals_eaten.statistic.name == "bootstrap_mean"
        assert meals_eaten.statistic.params["num_samples"] == 10

    def test_merge_configs_override_metric(self, experiments, config_collection):
        orig_conf = dedent(
            """
            [metrics]
            weekly = ["spam"]

            [metrics.spam]
            data_source = "main"
            select_expression = "1"

            [metrics.spam.statistics.bootstrap_mean]
            num_samples = 10
            """
        )

        custom_conf = dedent(
            """
            [metrics]
            weekly = ["spam"]

            [metrics.spam]
            data_source = "main"
            select_expression = "2"

            [metrics.spam.statistics.bootstrap_mean]
            num_samples = 100
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(orig_conf))
        spec.merge(AnalysisSpec.from_dict(toml.loads(custom_conf)))
        cfg = spec.resolve(experiments[0], config_collection)

        spam = next(m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam")

        assert len(cfg.metrics[AnalysisPeriod.WEEK]) == 1
        assert spam.metric.data_source.name == "main"
        assert spam.metric.select_expression == "2"
        assert spam.metric.analysis_bases == [
            AnalysisBasis.ENROLLMENTS,
            AnalysisBasis.EXPOSURES,
        ]
        assert spam.metric.analysis_units == [AnalysisUnit.CLIENT, AnalysisUnit.PROFILE_GROUP]
        assert spam.statistic.name == "bootstrap_mean"
        assert spam.statistic.params["num_samples"] == 100

    def test_exposure_based_metric(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam"]

            [metrics.spam]
            data_source = "main"
            select_expression = "1"
            analysis_bases = ["exposures"]

            [metrics.spam.statistics.bootstrap_mean]
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        metric = next(m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam").metric

        assert AnalysisBasis.EXPOSURES in metric.analysis_bases
        assert AnalysisBasis.ENROLLMENTS not in metric.analysis_bases

    def test_exposure_and_enrollments_based_metric(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam"]

            [metrics.spam]
            data_source = "main"
            select_expression = "1"
            analysis_bases = ["exposures", "enrollments"]

            [metrics.spam.statistics.bootstrap_mean]
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        metric = next(m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam").metric

        assert AnalysisBasis.EXPOSURES in metric.analysis_bases
        assert AnalysisBasis.ENROLLMENTS in metric.analysis_bases

    def test_experiment_analysis_bases(self, experiments, config_collection):
        config_str = dedent(
            """
            [experiment]
            analysis_bases = ["enrollments"]

            [metrics]
            weekly = ["spam", "eggs", "test_active_hours", "active_hours"]

            [metrics.spam]
            data_source = "main"
            select_expression = "1"

            [metrics.spam.statistics.bootstrap_mean]

            [metrics.eggs]
            data_source = "main"
            select_expression = "2"
            analysis_bases = ["exposures"]

            [metrics.eggs.statistics.bootstrap_mean]

            [metrics.test_active_hours.statistics.bootstrap_mean]

            [metrics.active_hours]
            analysis_bases = ["exposures", "enrollments"]

            [metrics.active_hours.statistics.bootstrap_mean]
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        bases = {m.metric.name: m.metric.analysis_bases for m in cfg.metrics[AnalysisPeriod.WEEK]}

        assert cfg.experiment.analysis_bases == [AnalysisBasis.ENROLLMENTS]
        # inline metric without analysis_bases uses the experiment-level value
        assert bases["spam"] == [AnalysisBasis.ENROLLMENTS]
        # metric-level analysis_bases in the experiment config take precedence
        assert bases["eggs"] == [AnalysisBasis.EXPOSURES]
        # experiment-level value overrides analysis_bases from metric-hub definitions
        assert bases["test_active_hours"] == [AnalysisBasis.ENROLLMENTS]
        assert bases["active_hours"] == [AnalysisBasis.EXPOSURES, AnalysisBasis.ENROLLMENTS]

        # the shared metric-hub definition is not mutated by the override
        definition = config_collection.get_metric_definition(
            "test_active_hours", experiments[0].app_name
        )
        assert definition.analysis_bases == [AnalysisBasis.EXPOSURES]

    def test_experiment_analysis_bases_override_defaults(self, experiments, config_collection):
        defaults_conf = dedent(
            """
            [metrics]
            weekly = ["spam", "eggs"]

            [metrics.spam]
            data_source = "main"
            select_expression = "1"
            analysis_bases = ["exposures"]

            [metrics.spam.statistics.bootstrap_mean]

            [metrics.eggs]
            data_source = "main"
            select_expression = "2"
            analysis_bases = ["exposures"]

            [metrics.eggs.statistics.bootstrap_mean]
            """
        )
        base_conf = dedent(
            """
            [metrics.eggs]
            analysis_bases = ["exposures", "enrollments"]
            """
        )
        override_conf = dedent(
            """
            [experiment]
            analysis_bases = ["enrollments"]
            """
        )

        defaults = AnalysisSpec.from_dict(toml.loads(defaults_conf))
        with patch.object(
            config_collection,
            "get_platform_defaults",
            lambda name: defaults if name == experiments[0].app_name else None,
        ):
            spec = AnalysisSpec.default_for_experiment(experiments[0], config_collection)
        # experiment configs can be layered, e.g. a local config on top of metric-hub's
        spec.merge(AnalysisSpec.from_dict(toml.loads(base_conf)))
        spec.merge(AnalysisSpec.from_dict(toml.loads(override_conf)))
        cfg = spec.resolve(experiments[0], config_collection)
        bases = {m.metric.name: m.metric.analysis_bases for m in cfg.metrics[AnalysisPeriod.WEEK]}

        # experiment-level value overrides the defaults' metric-level analysis_bases
        assert bases["spam"] == [AnalysisBasis.ENROLLMENTS]
        # metric-level analysis_bases from any experiment config still take precedence
        assert bases["eggs"] == [AnalysisBasis.EXPOSURES, AnalysisBasis.ENROLLMENTS]
        # the shared platform defaults are not modified
        assert defaults.metrics.definitions["spam"].analysis_bases == [AnalysisBasis.EXPOSURES]

    def test_experiment_analysis_bases_invalid(self):
        config_str = dedent(
            """
            [experiment]
            analysis_bases = ["not_a_basis"]
            """
        )

        with pytest.raises(ClassValidationError):
            AnalysisSpec.from_dict(toml.loads(config_str))

        with pytest.raises(ClassValidationError):
            AnalysisSpec.from_dict({"experiment": {"analysis_bases": []}})

    def test_change_metric_to_exposure(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["active_hours"]

            [metrics.active_hours]
            analysis_bases = ["exposures"]

            [metrics.active_hours.statistics.bootstrap_mean]
            num_samples = 10
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        metric = next(
            m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "active_hours"
        ).metric

        assert AnalysisBasis.EXPOSURES in metric.analysis_bases
        assert cfg.experiment.exposure_signal is None

    def test_exposure_signal(self, experiments, config_collection):
        config_str = dedent(
            """
            [experiment.exposure_signal]
            name = "ad_exposure"
            data_source = "main"
            select_expression = "ad_click > 0"
            friendly_name = "Ad exposure"
            description = "Clients have clicked on ad"

            [metrics]
            weekly = ["active_hours"]

            [metrics.active_hours.statistics.bootstrap_mean]
            num_samples = 10
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        assert spec.experiment.exposure_signal.window_start is None
        assert spec.experiment.exposure_signal.window_end is None

        cfg = spec.resolve(experiments[0], config_collection)

        assert cfg.experiment.exposure_signal == ExposureSignal(
            name="ad_exposure",
            data_source=DataSource(
                name="main",
                from_expression="(SELECT 1)",
                analysis_units=[AnalysisUnit.CLIENT, AnalysisUnit.PROFILE_GROUP],
            ),
            select_expression="ad_click > 0",
            friendly_name="Ad exposure",
            description="Clients have clicked on ad",
        )

    def test_exposure_signal_windows(self):
        config_str = dedent(
            """
            [experiment.exposure_signal]
            name = "ad_exposure"
            data_source = "search_clients_daily"
            select_expression = "ad_click > 0"
            friendly_name = "Ad exposure"
            description = "Clients have clicked on ad"
            window_start = "enrollment_start"
            window_end = "analysis_window_end"

            [metrics]
            weekly = ["ad_clicks"]

            [metrics.ad_clicks.statistics.bootstrap_mean]
            num_samples = 10
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        assert spec.experiment.exposure_signal.window_start is AnalysisWindow.ENROLLMENT_START
        assert spec.experiment.exposure_signal.window_end == AnalysisWindow.ANALYSIS_WINDOW_END

    def test_exposure_signal_invalid_windows(self, experiments):
        config_str = dedent(
            """
            [experiment.exposure_signal]
            name = "ad_exposure"
            data_source = "search_clients_daily"
            select_expression = "ad_click > 0"
            friendly_name = "Ad exposure"
            description = "Clients have clicked on ad"
            window_start = 1
            window_end = "invalid"

            [metrics]
            weekly = ["ad_clicks"]

            [metrics.ad_clicks.statistics.bootstrap_mean]
            num_samples = 10
            """
        )

        with pytest.raises(ClassValidationError):
            AnalysisSpec.from_dict(toml.loads(config_str))

    @pytest.mark.parametrize(
        ("settings", "expected"),
        [({"distinct_by_branch": False, "value": "shared"}, False), ({}, True)],
    )
    def test_distinct_by_branch_override(self, settings, expected):
        spec = AnalysisSpec(parameters=ParameterSpec.from_dict({"param": settings}))
        outcome = ParameterSpec.from_dict(
            {"param": {"distinct_by_branch": True, "default": {"control": "1"}}}
        )

        spec.merge_parameters(outcome)

        assert spec.parameters.definitions["param"].distinct_by_branch is expected

    def test_merge_parameters(self):
        config_str = dedent(
            """
            description = "Clients have clicked on ad"
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        default_outcome_param_spec = ParameterSpec.from_dict(
            {
                "param": {
                    "default": "default_overwrite",
                    "friendly_name": "friendly_overwrite",
                    "description": "description_overwrite",
                    "distinct_by_branch": False,
                }
            }
        )

        assert "param" not in spec.parameters.definitions

        spec.merge_parameters(default_outcome_param_spec)

        assert "param" in spec.parameters.definitions
        assert spec.parameters.definitions["param"].name == "param"
        assert spec.parameters.definitions["param"].default == "default_overwrite"
        assert spec.parameters.definitions["param"].friendly_name == "friendly_overwrite"
        assert spec.parameters.definitions["param"].value == "default_overwrite"
        assert spec.parameters.definitions["param"].description == "description_overwrite"
        assert not spec.parameters.definitions["param"].distinct_by_branch

    @pytest.mark.parametrize(
        ("input", "expected"),
        [
            (
                [
                    ParameterDefinition(name="test", value="1"),
                    ParameterDefinition(name="test"),
                ],
                ParameterDefinition(name="test", value="1"),
            ),
            (
                [
                    ParameterDefinition(name="test"),
                    ParameterDefinition(name="test", default="1"),
                ],
                ParameterDefinition(name="test", value="1", default="1"),
            ),
            (
                [
                    ParameterDefinition(name="test", default=None, value="2"),
                    ParameterDefinition(name="test", default="10"),
                ],
                ParameterDefinition(name="test", value="2", default="10"),
            ),
            (
                [
                    ParameterDefinition(name="test", default=None, value="2"),
                    ParameterDefinition(name="test", default="10", friendly_name="friendly"),
                ],
                ParameterDefinition(name="test", friendly_name="friendly", value="2", default="10"),
            ),
        ],
    )
    def test__merge_param(self, input, expected):
        param_definition_1, param_definition_2 = input

        assert expected == AnalysisSpec._merge_param(param_definition_1, param_definition_2)

    @pytest.mark.parametrize(
        "input",
        [
            (
                [
                    ParameterDefinition(name="test"),
                    ParameterDefinition(name="test"),
                ]
            ),
            (
                [
                    ParameterDefinition(
                        name="test", default=None, value="2", distinct_by_branch=True
                    ),
                    ParameterDefinition(name="test"),
                ]
            ),
            (
                [
                    ParameterDefinition(
                        name="test",
                        default=None,
                        value={"branch_1": "1"},
                        distinct_by_branch=False,
                    ),
                    ParameterDefinition(name="test"),
                ]
            ),
        ],
    )
    def test__merge_param_raises(self, input):
        param_definition_1, param_definition_2 = input

        with pytest.raises(InvalidConfigurationException):
            AnalysisSpec._merge_param(param_definition_1, param_definition_2)

    def test_depends_on_metric(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam", "ham", "spam_ham"]

            [metrics.spam]
            data_source = "main"
            select_expression = "1"

            [metrics.spam.statistics.bootstrap_mean]

            [metrics.ham]
            data_source = "main"
            select_expression = "2"

            [metrics.ham.statistics.bootstrap_mean]

            [metrics.spam_ham]
            depends_on = ["spam", "ham"]

            [metrics.spam_ham.statistics.bootstrap_mean]
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)

        assert len(cfg.metrics[AnalysisPeriod.WEEK]) == 3

        metric = next(
            m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam_ham"
        ).metric
        assert metric.select_expression is None
        assert metric.data_source is None
        assert len(metric.depends_on) == 2

        upstream_metrics = [m.metric.name for m in metric.depends_on]
        assert "spam" in upstream_metrics
        assert "ham" in upstream_metrics

    def test_depends_on_definition(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["active_hours", "view_about_logins", "combined_metric"]

            [metrics.combined_metric]
            depends_on = ["active_hours", "view_about_logins"]

            [metrics.combined_metric.statistics.bootstrap_mean]
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)

        assert len(cfg.metrics[AnalysisPeriod.WEEK]) == 3

        metric = next(
            m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "combined_metric"
        ).metric
        assert metric.select_expression is None
        assert metric.data_source is None
        assert len(metric.depends_on) == 2

        upstream_metrics = [m.metric.name for m in metric.depends_on]
        assert "active_hours" in upstream_metrics
        assert "view_about_logins" in upstream_metrics

    def test_depends_on_definition_uses_spec_statistics(self, experiments, config_collection):
        # upstream metrics come from definitions without statistics; the statistics
        # defined in the spec must be used regardless of the order metrics are resolved
        config_str = dedent(
            """
            [metrics]
            weekly = ["combined_metric", "active_hours", "view_about_logins"]

            [metrics.combined_metric]
            depends_on = ["active_hours", "view_about_logins"]

            [metrics.combined_metric.statistics.population_ratio]
            numerator = "active_hours"
            denominator = "view_about_logins"

            [metrics.active_hours.statistics.sum]

            [metrics.view_about_logins.statistics.sum]
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)

        metric = next(
            m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "combined_metric"
        ).metric
        upstream = {(m.metric.name, m.statistic.name) for m in metric.depends_on}
        assert upstream == {("active_hours", "sum"), ("view_about_logins", "sum")}

    def test_non_existing_depends_on(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["combined_metric"]

            [metrics.combined_metric]
            depends_on = ["non_existing"]

            [metrics.combined_metric.statistics.bootstrap_mean]
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))

        with pytest.raises(DefinitionNotFound):
            spec.resolve(experiments[0], config_collection)

    def test_empty_metric_definition_not_allowed(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["empty_metric"]

            [metrics.empty_metric]

            [metrics.empty_metric.statistics.bootstrap_mean]
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))

        with pytest.raises(DefinitionNotFound):
            spec.resolve(experiments[0], config_collection)

    def test_circular_depends_on(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam", "ham"]

            [metrics.spam]
            depends_on = ["ham"]

            [metrics.spam.statistics.bootstrap_mean]

            [metrics.ham]
            depends_on = ["spam"]

            [metrics.ham.statistics.bootstrap_mean]
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))

        with pytest.raises(RecursionError):
            spec.resolve(experiments[0], config_collection)

    def test_multiple_nesting(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["spam", "ham", "wham"]

            [metrics.spam]
            data_source = "main"
            select_expression = "1"

            [metrics.spam.statistics.bootstrap_mean]

            [metrics.ham]
            depends_on = ["spam"]

            [metrics.ham.statistics.bootstrap_mean]

            [metrics.wham]
            depends_on = ["ham"]

            [metrics.wham.statistics.bootstrap_mean]
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)

        assert len(cfg.metrics[AnalysisPeriod.WEEK]) == 3

        metric = next(m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "wham").metric
        assert metric.select_expression is None
        assert metric.data_source is None
        assert len(metric.depends_on) == 1
        assert metric.depends_on[0].metric.name == "ham"
        assert len(metric.depends_on[0].metric.depends_on) == 1
        assert metric.depends_on[0].metric.depends_on[0].metric.name == "spam"
        assert metric.depends_on[0].metric.depends_on[0].metric.select_expression == "1"

    def test_default_analysis_units(self, experiments, config_collection):
        config_str = dedent(
            """
            [metrics]
            weekly = ["active_hours"]

            [metrics.active_hours.statistics.bootstrap_mean]
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)

        metric = next(
            m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "active_hours"
        ).metric
        assert metric.analysis_units == [AnalysisUnit.CLIENT, AnalysisUnit.PROFILE_GROUP]

        data_source = metric.data_source
        assert data_source.analysis_units == [AnalysisUnit.CLIENT, AnalysisUnit.PROFILE_GROUP]

    def test_no_override_defined_analysis_units_with_defaults(self, experiments, config_collection):
        # ensure the resolve function does not override
        # an upstream definition with the default value
        custom_conf = dedent(
            """
            [metrics]
            weekly = ["test_active_hours"]

            [metrics.test_active_hours]
            friendly_name = "Overridden Active Hours"

            [metrics.test_active_hours.statistics.bootstrap_mean]
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(custom_conf))
        cfg = spec.resolve(experiments[0], config_collection)

        spam = next(
            m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "test_active_hours"
        )

        assert len(cfg.metrics[AnalysisPeriod.WEEK]) == 1
        assert spam.metric.data_source.name == "test_main"
        assert spam.metric.analysis_bases == [AnalysisBasis.EXPOSURES]
        assert spam.metric.analysis_units == [AnalysisUnit.PROFILE_GROUP]

    @pytest.mark.parametrize(
        ("metric_units", "ds_units"),
        [
            (
                "analysis_units = ['profile_group_id']",
                "analysis_units = ['profile_group_id']",
            ),
            (
                "analysis_units = ['client_id']",
                "analysis_units = ['client_id']",
            ),
            (
                "analysis_units = ['profile_group_id']",
                "analysis_units = ['client_id', 'profile_group_id']",
            ),
            (
                "analysis_units = ['client_id']",
                "analysis_units = ['profile_group_id', 'client_id']",
            ),
            (
                "analysis_units = ['client_id', 'profile_group_id']",
                "analysis_units = ['profile_group_id', 'client_id']",
            ),
        ],
    )
    def test_valid_analysis_units_combinations(
        self, metric_units, ds_units, experiments, config_collection
    ):
        config_str = dedent(
            f"""
            [metrics]
            weekly = ["spam"]

            [metrics.spam]
            data_source = "eggs"
            select_expression = "1"
            {metric_units}

            [metrics.spam.statistics.bootstrap_mean]

            [data_sources.eggs]
            from_expression = "england.camelot"
            client_id_column = "client_info.client_id"
            {ds_units}
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))
        cfg = spec.resolve(experiments[0], config_collection)
        metric = next(m for m in cfg.metrics[AnalysisPeriod.WEEK] if m.metric.name == "spam").metric
        assert metric.analysis_units is not None
        assert metric.data_source.analysis_units is not None
        for unit in metric.analysis_units:
            assert unit in metric.data_source.analysis_units

    @pytest.mark.parametrize(
        ("metric_units", "ds_units"),
        [
            ("analysis_units = ['client_id']", "analysis_units = ['profile_group_id']"),
            (
                "analysis_units = ['client_id', 'profile_group_id']",
                "analysis_units = ['profile_group_id']",
            ),
            ("analysis_units = ['profile_group_id']", "analysis_units = ['client_id']"),
            (
                "analysis_units = ['client_id', 'profile_group_id']",
                "analysis_units = ['client_id']",
            ),
        ],
    )
    def test_invalid_analysis_units_combinations(
        self, metric_units, ds_units, experiments, config_collection
    ):
        config_str = dedent(
            f"""
            [metrics]
            weekly = ["spam"]

            [metrics.spam]
            data_source = "eggs"
            select_expression = "1"
            {metric_units}

            [metrics.spam.statistics.bootstrap_mean]

            [data_sources.eggs]
            from_expression = "england.camelot"
            client_id_column = "client_info.client_id"
            {ds_units}
            """
        )

        spec = AnalysisSpec.from_dict(toml.loads(config_str))

        with pytest.raises(
            ValueError, match=r"data_source eggs \(app: firefox_desktop\) does not support"
        ):
            spec.resolve(experiments[0], config_collection)


def test_datasource_accepts_events_stream_experiments_column_type():
    # "events_stream" is valid: a top-level JSON experiments map (e.g. events_stream tables)
    ds = DataSource(
        name="foo",
        from_expression="(SELECT 1)",
        experiments_column_type="events_stream",
    )
    assert ds.experiments_column_type == "events_stream"


def test_datasource_rejects_unknown_experiments_column_type():
    with pytest.raises(ValueError, match="must be one of"):
        DataSource(
            name="foo",
            from_expression="(SELECT 1)",
            experiments_column_type="not_a_real_type",
        )
