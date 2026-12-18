import pytest

from metric_config_parser.metric import AnalysisPeriod, MetricDefinition, MetricsSpec
from metric_config_parser.parameter import ParameterDefinition


class TestMetricDefinition:
    @pytest.mark.parametrize(
        ("input", "expected"),
        [
            (
                [
                    {"param": ParameterDefinition(name="param", value="1")},
                    "param = {{ parameters.param }}",
                ],
                "param = 1",
            ),
            (
                [
                    {"param": ParameterDefinition(name="param", value="1")},
                    "{{ parameters.param }}",
                ],
                "1",
            ),
            ([{"param": ParameterDefinition(name="param", value="1")}, ""], ""),
            (
                [
                    {
                        "param": ParameterDefinition(
                            name="param",
                            distinct_by_branch=True,
                            value={"branch_1": "1"},
                        )
                    },
                    "",
                ],
                "",
            ),
            (
                [
                    {
                        "param": ParameterDefinition(
                            name="param",
                            distinct_by_branch=True,
                            value={"branch_1": "1"},
                        )
                    },
                    "{{parameters.param}}",
                ],
                'CASE e.branch WHEN "branch_1" THEN "1" END',
            ),
            (
                [
                    {
                        "param": ParameterDefinition(
                            name="param",
                            distinct_by_branch=True,
                            value={
                                "branch_1": "1",
                                "branch_2": "2",
                            },
                        )
                    },
                    "COUNTIF(id = {{parameters.param}})",
                ],
                (
                    """COUNTIF(id = CASE e.branch """
                    """WHEN "branch_1" THEN "1" WHEN "branch_2" THEN "2" END)"""
                ),
            ),
        ],
    )
    def test_generate_select_expression(self, input, expected, config_collection):
        """
        In case ParameterDefinition object is passed we just return the value,
        if List[ParameterDefinition] is given then we need to generate the whole select statement
        """

        param_definition, select_template = input

        actual = MetricDefinition.generate_select_expression(
            param_definition, select_template, config_collection
        )
        assert expected == actual

    def test_analysis_periods_conflicts(self):
        for test_period in AnalysisPeriod:
            for period in [p for p in AnalysisPeriod if p != test_period]:
                assert not period.value.startswith(f"{test_period.value}_")


class TestMetricDefinitionMerge:
    @staticmethod
    def _definition(**config):
        return MetricsSpec.from_dict({"m": config}).definitions["m"]

    def test_unspecified_keys_keep_base_values(self):
        base = self._definition(bigger_is_better=False, friendly_name="Base")
        base.merge(self._definition(description="Override"))

        assert base.bigger_is_better is False
        assert base.friendly_name == "Base"
        assert base.description == "Override"

    def test_explicit_values_override_even_if_falsy_or_default(self):
        base = self._definition(bigger_is_better=False, deprecated=True, description="Base")
        base.merge(self._definition(bigger_is_better=True, deprecated=False, description=""))

        assert base.bigger_is_better is True
        assert base.deprecated is False
        assert base.description == ""

    def test_explicit_keys_survive_chained_merges(self):
        merged = self._definition(friendly_name="Override only")
        merged.merge(self._definition(bigger_is_better=True))
        base = self._definition(bigger_is_better=False)
        base.merge(merged)

        assert base.bigger_is_better is True

    def test_merge_definitions_created_without_configuration(self):
        base = MetricDefinition(name="m", bigger_is_better=False)
        base.merge(MetricDefinition(name="m", description="Override"))

        assert base.bigger_is_better is False
        assert base.description == "Override"
