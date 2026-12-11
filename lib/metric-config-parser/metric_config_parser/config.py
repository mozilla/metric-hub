import datetime as dt
import logging
import shutil
import tempfile
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import attr
import jinja2
import toml
from git import Repo
from git.exc import InvalidGitRepositoryError
from jinja2 import StrictUndefined
from pytz import UTC

from metric_config_parser.aggregation import Aggregation
from metric_config_parser.data_source import DataSourceDefinition
from metric_config_parser.definition import DefinitionSpec, DefinitionSpecSub
from metric_config_parser.function import FunctionsSpec
from metric_config_parser.monitoring import MonitoringSpec
from metric_config_parser.segment import SegmentDataSourceDefinition, SegmentDefinition

from .analysis import AnalysisSpec
from .errors import UnexpectedKeyConfigurationException
from .experiment import Channel, Experiment
from .featmon import FEATMON_DIR, FeatmonSpec
from .metric import MetricDefinition
from .nimbus import (
    DEFAULTS_DIR,
    DEFINITIONS_DIR,
    NIMBUS_DIR,
    OUTCOMES_DIR,
    NimbusConfigKind,
    NimbusDefinitionMismatch,
    NimbusSpec,
)
from .outcome import OutcomeSpec
from .project import ProjectConfiguration
from .sql import generate_data_source_sql, generate_metrics_sql
from .util import TemporaryDirectory, normalize_sql

if TYPE_CHECKING:
    from git.objects.commit import Commit

logger = logging.getLogger(__name__)

FUNCTIONS_FILE = "functions.toml"
NIMBUS_DEFINITIONS_DIR = Path(NIMBUS_DIR) / DEFINITIONS_DIR
JETSTREAM_CONFIG_URL = "https://github.com/mozilla/jetstream-config"


@attr.s(auto_attribs=True)
class Config:
    """Represent an external config file."""

    slug: str
    spec: DefinitionSpecSub
    last_modified: dt.datetime
    is_private: bool = False

    def validate(self, configs: "ConfigCollection", experiment: Experiment) -> None:
        if isinstance(self.spec, AnalysisSpec):
            analysis_spec = AnalysisSpec.default_for_experiment(experiment, configs)
            analysis_spec.merge(self.spec)
            resolved = analysis_spec.resolve(experiment, configs)
            # private configs need to override the default dataset
            if self.is_private and resolved.experiment.dataset_id is None:
                raise ValueError("dataset_id needs to be explicitly set for private experiments")
        elif isinstance(self.spec, MonitoringSpec):
            platform = (
                experiment.app_name if experiment else self.spec.project.platform
            ) or "firefox_desktop"
            monitoring_spec = MonitoringSpec.default_for_platform_or_type(
                platform,
                configs,
            )
            if experiment and experiment.is_rollout and platform == "firefox_desktop":
                rollout_spec = MonitoringSpec.default_for_platform_or_type("rollout", configs)
                monitoring_spec.merge(rollout_spec)
            monitoring_spec.merge(self.spec)
            monitoring_spec.resolve(experiment, configs)


def validate_config_settings(config_file: Path) -> None:
    """
    Implemented to resolve a Github issue:
        - https://github.com/mozilla/jetstream/issues/843

    Loads external config file and runs a number of validation steps on it:
    - Checks that all config keys/settings are lowercase
    - Checks for missing core config keys
    - Checks for unexpected core configuration keys
    - Checks that all segments defined under experiment have configuration in segments section
    - Checks if metric with custom config is defined in metrics.weekly or metrics.overall fields

    Returns None, if issues found with the configuration an Exception is raised
    """

    config = toml.loads(config_file.read_text())

    optional_core_config_keys = (
        "project",
        "population",
        "metrics",
        "experiment",
        "segments",
        "data_sources",
        "friendly_name",
        "description",
        "parameters",
        "alerts",
        "dimensions",
        "functions",
        # per-period metric lists declarable at an outcome's root (see OutcomeSpec)
        "daily",
        "weekly",
        "28_day",
        "overall",
        "preenrollment_weekly",
        "preenrollment_days28",
    )

    core_config_keys_specified = config.keys()

    # checks for unexpected core configuration keys
    unexpected_config_keys = set(core_config_keys_specified) - set(optional_core_config_keys)
    if unexpected_config_keys:
        err_msg = (
            f"Unexpected config key[s] found: {unexpected_config_keys}. "
            f"config_file: {str(config_file).split('/')[-1]}"
        )
        raise UnexpectedKeyConfigurationException(err_msg)

    return None


@attr.s(auto_attribs=True)
class DefaultConfig(Config):
    """
    Represents an external config files with platform-specific defaults.

    These config files are not associated to a specific experiment, since
    they are applied to all experiments.
    """

    def validate(self, configs: "ConfigCollection", _experiment: Experiment = None) -> None:
        dummy_experiment = Experiment(
            experimenter_slug="dummy-experiment",
            normandy_slug="dummy_experiment",
            type="v6",
            status="Live",
            branches=[],
            end_date=None,
            reference_branch="control",
            is_high_population=False,
            start_date=dt.datetime.now(UTC),
            proposed_enrollment=14,
            app_name=self.slug,
            channel=Channel.NIGHTLY,
        )
        spec = AnalysisSpec.default_for_experiment(dummy_experiment, configs)
        spec.merge(self.spec)
        spec.resolve(dummy_experiment, configs)


@attr.s(auto_attribs=True)
class Outcome:
    """Represents an external outcome snippet."""

    slug: str
    spec: OutcomeSpec
    platform: str
    commit_hash: str | None
    is_private: bool = False

    def validate(self, configs: "ConfigCollection") -> None:
        dummy_experiment = Experiment(
            experimenter_slug="dummy-experiment",
            normandy_slug="dummy_experiment",
            type="v6",
            status="Live",
            branches=[],
            end_date=None,
            reference_branch="control",
            is_high_population=False,
            start_date=dt.datetime.now(UTC),
            proposed_enrollment=14,
            app_name=self.platform,
            channel=Channel.NIGHTLY,
        )

        spec = AnalysisSpec.default_for_experiment(dummy_experiment, configs)
        spec.merge_outcome(self.spec)
        spec.merge_parameters(self.spec.parameters)
        spec.resolve(dummy_experiment, configs)


@attr.s(auto_attribs=True)
class DefinitionConfig(Config):
    """
    Represents an definition config file with definition that can be referenced in other configs.
    """

    platform: str = "firefox_desktop"

    @property
    def app_name(self) -> str:
        return self.platform

    def validate(self, configs: "ConfigCollection", _experiment: Experiment = None) -> None:
        dummy_experiment = Experiment(
            experimenter_slug="dummy-experiment",
            normandy_slug="dummy_experiment",
            type="v6",
            status="Live",
            branches=[],
            end_date=None,
            reference_branch="control",
            is_high_population=False,
            start_date=dt.datetime.now(UTC),
            proposed_enrollment=14,
            app_name=self.platform,
            channel=Channel.NIGHTLY,
        )

        if not isinstance(self.spec, DefinitionSpec):
            # this should not happen
            raise ValueError("Incorrect result type when parsing definition config")

        analysis_spec = AnalysisSpec.from_definition_spec(self.spec)
        analysis_spec.resolve(dummy_experiment, configs)


@attr.s(auto_attribs=True)
class FeatmonConfig:
    """Represents a feature monitoring config file for a single application."""

    slug: str  # app name inferred from file stem (e.g. "firefox_desktop")
    spec: FeatmonSpec

    def validate(self, configs: "ConfigCollection", _experiment=None) -> None:
        # Structural validation (e.g. valid source types) is already performed by
        # FeatmonSpec.__attrs_post_init__ at parse time. No cross-config validation
        # is needed here, so this stub intentionally does nothing.
        pass


NIMBUS_KIND_DIRS = {
    NimbusConfigKind.DEFINITIONS: DEFINITIONS_DIR,
    NimbusConfigKind.DEFAULTS: DEFAULTS_DIR,
    NimbusConfigKind.OUTCOMES: OUTCOMES_DIR,
}


@attr.s(auto_attribs=True)
class NimbusConfig:
    """Represents one file of aggregation-form metrics for a single application: a
    nimbus/definitions/<application>.toml, a nimbus/defaults/<application>.toml (the
    application's guardrails), or one outcome's nimbus/outcomes/<application>/<outcome>.toml."""

    slug: str
    app_name: str
    spec: NimbusSpec
    kind: NimbusConfigKind = NimbusConfigKind.DEFINITIONS

    @property
    def path(self) -> Path:
        folder = NIMBUS_KIND_DIRS[self.kind]
        if self.kind == NimbusConfigKind.OUTCOMES:
            return Path(NIMBUS_DIR) / folder / self.app_name / f"{self.slug}.toml"
        return Path(NIMBUS_DIR) / folder / f"{self.slug}.toml"

    def validate(self, configs: "ConfigCollection", _experiment=None) -> None:
        for name, nimbus_data_source in self.spec.data_sources.items():
            definitions_data_source = configs.get_definitions_data_source_definition(
                name, self.app_name
            )
            if (
                definitions_data_source is not None
                and definitions_data_source != nimbus_data_source
            ):
                raise ValueError(
                    f"Data source '{name}' in {self.path} does not match "
                    f"{DEFINITIONS_DIR}/{self.app_name}.toml"
                )

            conflicting_outcomes = sorted(
                outcome_slug
                for outcome_slug, outcome_data_source in configs._matching_outcome_data_sources(
                    name, self.app_name
                )
                if outcome_data_source != nimbus_data_source
            )
            if conflicting_outcomes:
                raise ValueError(
                    f"Data source '{name}' in {self.path} does not match outcome(s) "
                    f"{', '.join(conflicting_outcomes)}"
                )

        for name, metric in self.spec.metrics.items():
            if metric.aggregation == Aggregation.RATIO:
                self._validate_ratio_metric(name, metric, configs)
                continue
            data_source = metric.data_source.name if metric.data_source else None
            data_source_definition = (
                configs.get_nimbus_data_source_definition(data_source, self.app_name)
                if data_source is not None
                else None
            )
            if data_source_definition is None:
                raise ValueError(
                    f"Metric '{name}' in {self.path} references "
                    f"data source '{data_source}', which is not defined in "
                    f"{DEFINITIONS_DIR}/{self.app_name}.toml, under {NIMBUS_DIR}/ for "
                    f"{self.app_name}, or in a Jetstream outcome for {self.app_name}"
                )
            if metric.aggregation == Aggregation.COUNT_DAYS:
                self._validate_count_days_metric(name, metric, data_source_definition, configs)

        for other in configs.nimbus_configs:
            if other.app_name != self.app_name:
                continue
            if other.slug == self.slug and other.kind == self.kind:
                continue
            duplicate_metrics = sorted(set(self.spec.metrics) & set(other.spec.metrics))
            if duplicate_metrics:
                raise ValueError(
                    f"Metric(s) {', '.join(duplicate_metrics)} in {self.path} are also defined in "
                    f"{other.path}"
                )
            duplicate_data_sources = sorted(
                set(self.spec.data_sources) & set(other.spec.data_sources)
            )
            if duplicate_data_sources:
                raise ValueError(
                    f"Data source(s) {', '.join(duplicate_data_sources)} in {self.path} are also "
                    f"defined in {other.path}"
                )

    def _validate_ratio_metric(
        self, name: str, metric: MetricDefinition, configs: "ConfigCollection"
    ) -> None:
        components = (
            ("numerator", metric.numerator or ""),
            ("denominator", metric.denominator or ""),
        )
        for role, component_name in components:
            component = configs.get_nimbus_metric_definition(component_name, self.app_name)
            if component is None:
                raise ValueError(
                    f"Metric '{name}' in {self.path} has {role} '{component_name}', which is not "
                    f"defined in {NIMBUS_DIR}/ for {self.app_name}"
                )
            if component.aggregation == Aggregation.RATIO:
                raise ValueError(
                    f"Metric '{name}' in {self.path} has {role} '{component_name}', which is "
                    "itself a ratio"
                )

    def _validate_count_days_metric(
        self,
        name: str,
        metric: MetricDefinition,
        data_source_definition: DataSourceDefinition,
        configs: "ConfigCollection",
    ) -> None:
        resolved_data_source = data_source_definition.resolve(
            DefinitionSpec(), ProjectConfiguration(app_name=self.app_name), configs
        )
        if metric.column != resolved_data_source.submission_date_column:
            raise ValueError(
                f"Metric '{name}' in {self.path} has aggregation 'count_days', so column must "
                f"equal the data source's submission_date_column "
                f"('{resolved_data_source.submission_date_column}'), not '{metric.column}'"
            )


def is_nimbus_definition(path: Path) -> bool:
    if path.parent.parent.name == NIMBUS_DIR and path.parent.name in (
        DEFINITIONS_DIR,
        DEFAULTS_DIR,
    ):
        return True
    return path.parent.parent.name == OUTCOMES_DIR and path.parent.parent.parent.name == NIMBUS_DIR


def _load_nimbus_config(
    nimbus_file: Path, app_name: str, kind: NimbusConfigKind, strict: bool = False
) -> NimbusConfig | None:
    if strict:
        spec = NimbusSpec.from_file(nimbus_file)
    else:
        try:
            spec = NimbusSpec.from_file(nimbus_file)
        except Exception as e:
            logger.warning(f"{nimbus_file}: skipping file, failed to load: {e}")
            return None
    return NimbusConfig(slug=nimbus_file.stem, app_name=app_name, spec=spec, kind=kind)


def _load_nimbus_configs(nimbus_dir: Path, strict: bool = False) -> list[NimbusConfig]:
    nimbus_configs: list[NimbusConfig] = []
    if not nimbus_dir.is_dir():
        return nimbus_configs

    definitions_dir = nimbus_dir / DEFINITIONS_DIR
    if definitions_dir.is_dir():
        for nimbus_file in sorted(definitions_dir.glob("*.toml")):
            config = _load_nimbus_config(
                nimbus_file,
                app_name=nimbus_file.stem,
                kind=NimbusConfigKind.DEFINITIONS,
                strict=strict,
            )
            if config is not None:
                nimbus_configs.append(config)

    defaults_dir = nimbus_dir / DEFAULTS_DIR
    if defaults_dir.is_dir():
        for nimbus_file in sorted(defaults_dir.glob("*.toml")):
            config = _load_nimbus_config(
                nimbus_file,
                app_name=nimbus_file.stem,
                kind=NimbusConfigKind.DEFAULTS,
                strict=strict,
            )
            if config is not None:
                nimbus_configs.append(config)

    outcomes_dir = nimbus_dir / OUTCOMES_DIR
    if outcomes_dir.is_dir():
        for app_dir in sorted(outcomes_dir.iterdir()):
            if not app_dir.is_dir():
                continue
            for nimbus_file in sorted(app_dir.glob("*.toml")):
                config = _load_nimbus_config(
                    nimbus_file,
                    app_name=app_dir.name,
                    kind=NimbusConfigKind.OUTCOMES,
                    strict=strict,
                )
                if config is not None:
                    nimbus_configs.append(config)

    return nimbus_configs


def _drop_invalid_nimbus_configs(collection: "ConfigCollection") -> None:
    dropped_any = True
    while dropped_any:
        dropped_any = False
        valid_configs = []
        for nimbus_config in collection.nimbus_configs:
            try:
                nimbus_config.validate(collection)
            except Exception as e:
                logger.warning(f"{nimbus_config.path}: skipping file, failed validation: {e}")
                dropped_any = True
                continue
            valid_configs.append(nimbus_config)
        collection.nimbus_configs = valid_configs


def _validate_nimbus(collection: "ConfigCollection", strict: bool) -> None:
    if strict:
        collection.validate_nimbus_configs()
    else:
        _drop_invalid_nimbus_configs(collection)


def _merge_nimbus_configs(
    self_configs: list[NimbusConfig], other_configs: list[NimbusConfig]
) -> list[NimbusConfig]:
    self_keys = {(nc.app_name, nc.kind, nc.slug) for nc in self_configs}
    other_by_key = {(nc.app_name, nc.kind, nc.slug): nc for nc in other_configs}
    other_metric_names_by_app: dict[str, set[str]] = {}
    other_data_source_names_by_app: dict[str, set[str]] = {}
    for nc in other_configs:
        other_metric_names_by_app.setdefault(nc.app_name, set()).update(nc.spec.metrics)
        other_data_source_names_by_app.setdefault(nc.app_name, set()).update(nc.spec.data_sources)

    merged = []
    for nc in self_configs:
        key = (nc.app_name, nc.kind, nc.slug)
        other_nc = other_by_key.get(key)
        redefined_metrics = other_metric_names_by_app.get(nc.app_name, set())
        redefined_data_sources = other_data_source_names_by_app.get(nc.app_name, set())
        if (
            other_nc is None
            and redefined_metrics.isdisjoint(nc.spec.metrics)
            and redefined_data_sources.isdisjoint(nc.spec.data_sources)
        ):
            merged.append(nc)
            continue
        other_metrics = other_nc.spec.metrics if other_nc is not None else {}
        other_data_sources = other_nc.spec.data_sources if other_nc is not None else {}
        remaining_metrics = {
            name: metric
            for name, metric in nc.spec.metrics.items()
            if name not in redefined_metrics
        }
        remaining_data_sources = {
            name: data_source
            for name, data_source in nc.spec.data_sources.items()
            if name not in redefined_data_sources
        }
        merged_metrics = {**remaining_metrics, **other_metrics}
        merged_data_sources = {**remaining_data_sources, **other_data_sources}
        if not merged_metrics and not merged_data_sources:
            continue
        merged.append(
            attr.evolve(
                nc,
                spec=NimbusSpec(metrics=merged_metrics, data_sources=merged_data_sources),
            )
        )

    merged += [nc for nc in other_configs if (nc.app_name, nc.kind, nc.slug) not in self_keys]
    return merged


def entity_from_path(
    path: Path, is_private: bool = False
) -> (
    Config
    | Outcome
    | DefaultConfig
    | DefinitionConfig
    | FunctionsSpec
    | FeatmonConfig
    | NimbusConfig
):
    is_outcome = path.parent.parent.name == OUTCOMES_DIR
    is_default_config = path.parent.name == DEFAULTS_DIR
    is_definition_config = path.parent.name == DEFINITIONS_DIR
    is_featmon = path.parent.name == FEATMON_DIR
    slug = path.stem

    config_dict = toml.loads(path.read_text())

    # featmon TOMLs have their own schema (data_sources/features) that is not
    # compatible with validate_config_settings, which checks jetstream/opmon keys
    if is_featmon:
        return FeatmonConfig(
            slug=slug,
            spec=FeatmonSpec.from_dict(config_dict, dataset=slug),
        )

    if is_nimbus_definition(path):
        if path.parent.parent.name == OUTCOMES_DIR:
            kind = NimbusConfigKind.OUTCOMES
            app_name = path.parent.name
            context = f"{NIMBUS_DIR}/{OUTCOMES_DIR}/{app_name}/{slug}.toml"
        elif path.parent.name == DEFAULTS_DIR:
            kind = NimbusConfigKind.DEFAULTS
            app_name = slug
            context = f"{NIMBUS_DIR}/{DEFAULTS_DIR}/{slug}.toml"
        else:
            kind = NimbusConfigKind.DEFINITIONS
            app_name = slug
            context = f"{NIMBUS_DIR}/{DEFINITIONS_DIR}/{slug}.toml"
        return NimbusConfig(
            slug=slug,
            app_name=app_name,
            spec=NimbusSpec.from_dict(config_dict, platform=app_name, context=context),
            kind=kind,
        )

    validate_config_settings(path)

    if is_outcome:
        platform = path.parent.name
        spec = OutcomeSpec.from_dict(config_dict)
        return Outcome(
            slug=slug,
            spec=spec,
            platform=platform,
            commit_hash=None,
            is_private=is_private,
        )
    elif is_default_config:
        if "project" in config_dict:
            # config is from opmon
            return DefaultConfig(
                slug=slug,
                spec=MonitoringSpec.from_dict(config_dict),
                last_modified=dt.datetime.fromtimestamp(path.stat().st_mtime, UTC),
                is_private=is_private,
            )
        else:
            return DefaultConfig(
                slug=slug,
                spec=AnalysisSpec.from_dict(config_dict),
                last_modified=dt.datetime.fromtimestamp(path.stat().st_mtime, UTC),
                is_private=is_private,
            )
    elif is_definition_config:
        if path.name == FUNCTIONS_FILE:
            return FunctionsSpec.from_dict(config_dict)
        else:
            return DefinitionConfig(
                slug=slug,
                spec=DefinitionSpec.from_dict(config_dict),
                last_modified=dt.datetime.fromtimestamp(path.stat().st_mtime, UTC),
                platform=slug,
                is_private=is_private,
            )

    if "project" in config_dict:
        # config is from opmon
        return Config(
            slug=slug,
            spec=MonitoringSpec.from_dict(config_dict),
            last_modified=dt.datetime.fromtimestamp(path.stat().st_mtime, UTC),
            is_private=is_private,
        )
    else:
        return Config(
            slug=slug,
            spec=AnalysisSpec.from_dict(config_dict),
            last_modified=dt.datetime.fromtimestamp(path.stat().st_mtime, UTC),
            is_private=is_private,
        )


@attr.s(auto_attribs=True)
class Repository:
    """Local repository config files are loaded from."""

    path: Path
    repo: Repo
    main_branch: str
    # indicates whether repository lives in a temporary directory that should be removed on del
    is_tmp_repo: bool = False
    commit_hash: str = "HEAD"

    def __del__(self):
        # remove the temporary directories repos have been saved in
        if self.is_tmp_repo:
            git_dir = Path(self.repo.git_dir)
            # don't delete repos that come from local directories
            if git_dir.parent.exists():
                shutil.rmtree(git_dir.parent)


@attr.s(auto_attribs=True)
class ConfigCollection:
    """
    Collection of experiment-specific configurations pulled in
    from an external GitHub repository.
    """

    configs: list[Config] = attr.Factory(list)
    outcomes: list[Outcome] = attr.Factory(list)
    defaults: list[DefaultConfig] = attr.Factory(list)
    definitions: list[DefinitionConfig] = attr.Factory(list)
    functions: FunctionsSpec | None = None
    repos: list[Repository] = attr.Factory(list)  # repos configs were loaded from
    is_private: bool = False
    featmon_configs: list[FeatmonConfig] = attr.Factory(list)
    nimbus_configs: list[NimbusConfig] = attr.Factory(list)

    repo_url = "https://github.com/mozilla/metric-hub"

    @classmethod
    def from_github_repo(
        cls,
        repo_url: str | None = None,
        is_private: bool = False,
        path: str | None = None,
        depth: int | None = None,
        validate_nimbus: bool = True,
        strict_nimbus: bool = False,
    ) -> "ConfigCollection":
        """Pull in external config files."""
        # download files to a persisted tmp directory
        tmp_dir = None
        is_tmp_repo = False
        if repo_url is not None and Path(repo_url).exists() and Path(repo_url).is_dir():
            if path:
                repo = Repo(repo_url)
            else:
                repo_path = Path(repo_url)
                dir_path = Path()
                depth = depth or 3

                # check if parent folder is a repository until search depth is exceeded
                while depth > 0:
                    try:
                        repo = Repo(repo_path)
                    except InvalidGitRepositoryError:
                        dir_path = Path(repo_path.name) / dir_path
                        repo_path = repo_path.parent
                        depth -= 1
                    else:
                        depth = 0

                repo = Repo(repo_path)
                path = str(dir_path)
                repo_url = str(repo_path)

            tmp_dir = Path(repo_url)
        else:
            tmp_dir = Path(tempfile.mkdtemp())
            is_tmp_repo = True
            if repo_url is not None and "/tree/" in repo_url:
                if not repo_url.endswith("/"):
                    repo_url += "/"
                repo_url, tree = repo_url.split("/tree/")
                branch, path = tree.split("/", 1)
                repo = Repo.clone_from(repo_url or cls.repo_url, tmp_dir)
                repo.git.checkout(branch)
            else:
                repo = Repo.clone_from(repo_url or cls.repo_url, tmp_dir)

        return ConfigCollection.from_local_repo(
            repo=repo,
            path=path,
            is_private=is_private,
            main_branch=repo.active_branch.name,
            is_tmp_repo=is_tmp_repo,
            validate_nimbus=validate_nimbus,
            strict_nimbus=strict_nimbus,
        )

    @classmethod
    def from_github_repos(
        cls,
        repo_urls: list[str] | None = None,
        is_private: bool = False,
        validate_nimbus: bool = True,
        strict_nimbus: bool = False,
    ) -> "ConfigCollection":
        """Load configs from the provided repos."""
        if repo_urls is None or len(repo_urls) < 1:
            return ConfigCollection.from_github_repo(
                validate_nimbus=validate_nimbus, strict_nimbus=strict_nimbus
            )

        configs = None

        for repo in repo_urls:
            if configs is None:
                configs = ConfigCollection.from_github_repo(
                    repo, is_private=is_private, validate_nimbus=False, strict_nimbus=strict_nimbus
                )
            else:
                collection = ConfigCollection.from_github_repo(
                    repo, is_private=is_private, validate_nimbus=False, strict_nimbus=strict_nimbus
                )
                configs.merge(collection)
        if configs is None:
            return ConfigCollection.from_github_repo(
                validate_nimbus=validate_nimbus, strict_nimbus=strict_nimbus
            )
        if validate_nimbus:
            _validate_nimbus(configs, strict_nimbus)
        return configs

    @classmethod
    def from_local_repo(
        cls,
        repo,
        path,
        is_private,
        main_branch,
        is_tmp_repo=False,
        validate_nimbus=True,
        strict_nimbus=False,
    ) -> "ConfigCollection":
        """Load configs from a local repository."""

        files_path = Path(repo.git_dir).parent / path if path else Path(repo.git_dir).parent

        external_configs = []
        for config_file in files_path.glob("*.toml"):
            last_modified = next(repo.iter_commits("HEAD", paths=config_file)).committed_date
            config_json = toml.load(config_file)

            if "project" in config_json:
                # opmon spec
                spec: DefinitionSpecSub = MonitoringSpec.from_dict(config_json)
            else:
                spec = AnalysisSpec.from_dict(config_json)
                spec.experiment.is_private = spec.experiment.is_private or is_private

            external_configs.append(
                Config(
                    config_file.stem,
                    spec,
                    UTC.localize(dt.datetime.utcfromtimestamp(last_modified)),
                    is_private=is_private,
                )
            )

        outcomes = []
        for outcome_file in files_path.glob(f"{OUTCOMES_DIR}/*/*.toml"):
            commit_hash = next(repo.iter_commits("HEAD", paths=outcome_file)).hexsha

            outcomes.append(
                Outcome(
                    slug=outcome_file.stem,
                    spec=OutcomeSpec.from_dict(toml.load(outcome_file)),
                    platform=outcome_file.parent.name,
                    commit_hash=commit_hash,
                    is_private=is_private,
                )
            )

        default_configs = []
        for default_config_file in files_path.glob(f"{DEFAULTS_DIR}/*.toml"):
            last_modified = next(
                repo.iter_commits("HEAD", paths=default_config_file)
            ).committed_date

            default_config_json = toml.load(default_config_file)

            if "project" in default_config_json:
                # opmon spec
                spec = MonitoringSpec.from_dict(default_config_json)
            else:
                spec = AnalysisSpec.from_dict(default_config_json)
                spec.experiment.is_private = spec.experiment.is_private or is_private

            default_configs.append(
                DefaultConfig(
                    default_config_file.stem,
                    spec,
                    UTC.localize(dt.datetime.utcfromtimestamp(last_modified)),
                    is_private=is_private,
                )
            )

        definitions = []
        for definitions_config_file in files_path.glob(f"{DEFINITIONS_DIR}/*.toml"):
            last_modified = next(
                repo.iter_commits("HEAD", paths=definitions_config_file)
            ).committed_date

            definitions.append(
                DefinitionConfig(
                    definitions_config_file.stem,
                    DefinitionSpec.from_dict(toml.load(definitions_config_file)),
                    UTC.localize(dt.datetime.utcfromtimestamp(last_modified)),
                    platform=definitions_config_file.stem,
                    is_private=is_private,
                )
            )

        functions_spec = None
        for functions_file in files_path.glob(f"{DEFINITIONS_DIR}/{FUNCTIONS_FILE}"):
            functions_spec = FunctionsSpec.from_dict(toml.load(functions_file))

        featmons = []
        featmon_dir = files_path / FEATMON_DIR
        if featmon_dir.is_dir():
            for featmon_file in sorted(featmon_dir.glob("*.toml")):
                featmons.append(
                    FeatmonConfig(
                        slug=featmon_file.stem,
                        spec=FeatmonSpec.from_file(featmon_file),
                    )
                )

        nimbus_configs = _load_nimbus_configs(files_path / NIMBUS_DIR, strict=strict_nimbus)

        collection = cls(
            external_configs,
            outcomes,
            default_configs,
            definitions,
            functions_spec,
            repos=[
                Repository(
                    repo=repo,
                    path=path,
                    main_branch=main_branch,
                    is_tmp_repo=is_tmp_repo,
                )
            ],
            is_private=is_private,
            featmon_configs=featmons,
            nimbus_configs=nimbus_configs,
        )
        if validate_nimbus:
            _validate_nimbus(collection, strict_nimbus)
        return collection

    def as_of(self, timestamp: datetime, strict_nimbus: bool = False) -> "ConfigCollection":
        """Get configs as they were at the provided timestamp."""
        if timestamp is None:
            return self

        config_collection = None

        # configs can be loaded from multiple different repos
        for repo in self.repos:
            # copy the original repo to a temporary path were we can go back in history
            with TemporaryDirectory() as tmp_dir:
                git_dir = Path(repo.repo.git_dir)
                # copy over repo content, except for lib/*, which doesn't contain metric information
                shutil.copytree(
                    git_dir.parent,
                    tmp_dir,
                    dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("lib*"),
                )
                tmp_repo = Repo(tmp_dir)

                # find the commit that got added just before the `timestamp`
                rev = "HEAD"  # use the HEAD commit by default if no other commits exist

                # make sure the most recent commit is checked out by checking out the main branch
                tmp_repo.git.checkout(repo.main_branch)

                # keep track of more recent commits to go back to in case invalid configs
                # got checked into main that cannot be parsed
                newer_commits: list[Commit] = []

                # start iterating through all commits starting at HEAD
                for commit in tmp_repo.iter_commits("HEAD"):
                    # check if the commit timestamp is older than the reference timestamp
                    if commit.committed_datetime <= timestamp:
                        rev = commit.hexsha
                        break

                    newer_commits.insert(0, commit)

                if commit:
                    # if there is no commit that is older than the reference timestamp,
                    # use the oldest commit that we could find (= last commit)
                    rev = commit.hexsha

                # checkout that commit
                tmp_repo.git.checkout(rev)

                # load configs as they were at the time of the commit
                try:
                    configs = self.from_local_repo(
                        tmp_repo,
                        repo.path,
                        self.is_private,
                        repo.main_branch,
                        is_tmp_repo=True,
                        validate_nimbus=False,
                        strict_nimbus=strict_nimbus,
                    )
                except Exception as e:
                    could_load_configs = False

                    # iterate through newer commits to find one that can be parsed
                    for newer_commit in newer_commits:
                        tmp_repo.git.checkout(newer_commit.hexsha)

                        try:
                            configs = self.from_local_repo(
                                tmp_repo,
                                repo.path,
                                self.is_private,
                                repo.main_branch,
                                is_tmp_repo=True,
                                validate_nimbus=False,
                                strict_nimbus=strict_nimbus,
                            )
                            could_load_configs = True
                            rev = newer_commit.hexsha
                            break
                        except Exception:
                            # continue searching
                            pass

                    if not could_load_configs:
                        # there is no newer commit, current state is broken
                        raise e

                repo.commit_hash = rev
                configs.repos = [repo]  # point to the original repo, instead of the temporary one

                if config_collection is None:
                    config_collection = configs
                else:
                    config_collection.merge(configs)

        if config_collection is None:
            return self

        _validate_nimbus(config_collection, strict_nimbus)
        return config_collection

    def spec_for_outcome(self, slug: str, platform: str) -> OutcomeSpec | None:
        """Return the spec for a specific outcome"""
        for outcome in self.outcomes:
            if outcome.slug == slug and outcome.platform == platform:
                return outcome.spec

        return None

    def spec_for_experiment(self, slug: str) -> AnalysisSpec | None:
        """Return the spec for a specific experiment."""
        for config in self.configs:
            if config.slug == slug and isinstance(config.spec, AnalysisSpec):
                return config.spec

        return None

    def spec_for_project(self, slug: str) -> MonitoringSpec | None:
        """Return the spec for a specific project."""
        for config in self.configs:
            if config.slug == slug and isinstance(config.spec, MonitoringSpec):
                return config.spec

        return None

    def get_platform_defaults(self, platform: str) -> DefinitionSpecSub | None:
        for default in self.defaults:
            if platform == default.slug:
                return default.spec

        return None

    def get_platform_definitions(self, platform: str) -> DefinitionSpecSub | None:
        for definition in self.definitions:
            if platform == definition.slug:
                return definition.spec

        return None

    def get_metric_definition(self, slug: str, app_name: str) -> MetricDefinition | None:
        for definition in self.definitions:
            if app_name == definition.platform:
                for metric_slug, metric in definition.spec.metrics.definitions.items():
                    if metric_slug == slug:
                        return metric

        return None

    def get_definitions_data_source_definition(
        self, slug: str, app_name: str
    ) -> DataSourceDefinition | None:
        for definition in self.definitions:
            if app_name == definition.platform:
                for (
                    data_source_slug,
                    data_source,
                ) in definition.spec.data_sources.definitions.items():
                    if data_source_slug == slug:
                        return data_source
        return None

    def get_data_source_definition(self, slug: str, app_name: str) -> DataSourceDefinition | None:
        return self.get_definitions_data_source_definition(slug, app_name)

    def get_nimbus_data_source_definition(
        self, slug: str, app_name: str
    ) -> DataSourceDefinition | None:
        definitions_data_source = self.get_definitions_data_source_definition(slug, app_name)
        if definitions_data_source is not None:
            return definitions_data_source
        for nimbus_config in self.nimbus_configs:
            if app_name == nimbus_config.app_name:
                nimbus_data_source = nimbus_config.spec.data_sources.get(slug)
                if nimbus_data_source is not None:
                    return nimbus_data_source
        return self._get_outcome_data_source_definition(slug, app_name)

    def _matching_outcome_data_sources(
        self, slug: str, app_name: str
    ) -> list[tuple[str, DataSourceDefinition]]:
        matches: list[tuple[str, DataSourceDefinition]] = []
        for outcome in self.outcomes:
            if outcome.platform != app_name:
                continue
            outcome_data_source = outcome.spec.data_sources.definitions.get(slug)
            if outcome_data_source is not None:
                matches.append((outcome.slug, outcome_data_source))
        return matches

    def _get_outcome_data_source_definition(
        self, slug: str, app_name: str
    ) -> DataSourceDefinition | None:
        matches = self._matching_outcome_data_sources(slug, app_name)

        if not matches:
            return None

        _, first_data_source = matches[0]
        if any(data_source != first_data_source for _, data_source in matches[1:]):
            conflicting_outcomes = sorted({outcome_slug for outcome_slug, _ in matches})
            raise ValueError(
                f"Data source '{slug}' for {app_name} is defined differently across "
                f"outcomes {', '.join(conflicting_outcomes)}"
            )
        return first_data_source

    def get_segment_data_source_definition(
        self, slug: str, app_name: str
    ) -> SegmentDataSourceDefinition | None:
        for definition in self.definitions:
            if app_name == definition.platform and not isinstance(definition.spec, MonitoringSpec):
                for (
                    segment_source_slug,
                    segment_source,
                ) in definition.spec.segments.data_sources.items():
                    if segment_source_slug == slug:
                        return segment_source

        return None

    def get_segment_definition(self, slug: str, app_name: str) -> SegmentDefinition | None:
        for definition in self.definitions:
            if app_name == definition.platform and not isinstance(definition.spec, MonitoringSpec):
                for (
                    segment_slug,
                    segment,
                ) in definition.spec.segments.definitions.items():
                    if segment_slug == slug:
                        return segment

        return None

    def get_segments_for_app(self, app_name: str) -> list[SegmentDefinition] | None:
        segments: list[SegmentDefinition] = []
        for definition in self.definitions:
            if app_name == definition.platform and not isinstance(definition.spec, MonitoringSpec):
                segments.extend(definition.spec.segments.definitions.values())

        return segments

    def get_nimbus_metric_definition(self, slug: str, app_name: str) -> MetricDefinition | None:
        for nimbus_config in self.nimbus_configs:
            if app_name == nimbus_config.app_name:
                metric = nimbus_config.spec.metrics.get(slug)
                if metric is not None:
                    return metric

        return None

    def validate_nimbus_configs(self) -> None:
        for nimbus_config in self.nimbus_configs:
            nimbus_config.validate(self)

    def nimbus_definition_mismatches(self) -> list[NimbusDefinitionMismatch]:
        env = self.get_env()
        mismatches = []
        for nimbus_config in self.nimbus_configs:
            for name, metric in nimbus_config.spec.metrics.items():
                definition = self.get_metric_definition(name, nimbus_config.app_name)
                if definition is not None:
                    mismatch = self._nimbus_definition_mismatch(
                        env, nimbus_config.app_name, name, metric, definition
                    )
                    if mismatch is not None:
                        mismatches.append(mismatch)

                for outcome in self.outcomes:
                    if outcome.platform != nimbus_config.app_name:
                        continue
                    outcome_metric = outcome.spec.metrics.get(name)
                    if outcome_metric is None:
                        continue
                    if metric.aggregation == Aggregation.RATIO:
                        outcome_population_ratio = (outcome_metric.statistics or {}).get(
                            "population_ratio"
                        )
                        if (
                            outcome_metric.select_expression is None
                            and outcome_metric.data_source is None
                            and not outcome_metric.depends_on
                            and not outcome_population_ratio
                        ):
                            continue
                    elif (
                        outcome_metric.select_expression is None
                        and outcome_metric.data_source is None
                    ):
                        continue
                    mismatch = self._nimbus_definition_mismatch(
                        env,
                        nimbus_config.app_name,
                        name,
                        metric,
                        outcome_metric,
                        outcome=outcome.slug,
                    )
                    if mismatch is not None:
                        mismatches.append(mismatch)
        return mismatches

    def _nimbus_definition_mismatch(
        self,
        env: jinja2.Environment,
        app_name: str,
        name: str,
        nimbus_metric: MetricDefinition,
        other: MetricDefinition,
        outcome: str | None = None,
    ) -> NimbusDefinitionMismatch | None:
        if nimbus_metric.aggregation == Aggregation.RATIO:
            return self._nimbus_ratio_mismatch(app_name, name, nimbus_metric, other, outcome)

        nimbus_template = nimbus_metric.select_expression_from_aggregation or ""
        nimbus_sql = normalize_sql(env.from_string(nimbus_template).render())
        nimbus_data_source = nimbus_metric.data_source.name if nimbus_metric.data_source else None

        other_template = other.select_expression or other.select_expression_from_aggregation
        other_sql = (
            normalize_sql(env.from_string(other_template).render())
            if other_template is not None
            else None
        )
        other_data_source = other.data_source.name if other.data_source else None

        if nimbus_sql == other_sql and nimbus_data_source == other_data_source:
            return None

        return NimbusDefinitionMismatch(
            app_name=app_name,
            metric=name,
            nimbus_select_expression=nimbus_sql,
            definitions_select_expression=other_sql,
            nimbus_data_source=nimbus_data_source,
            definitions_data_source=other_data_source,
            outcome=outcome,
        )

    @staticmethod
    def _ratio_text(numerator: str, denominator: str) -> str:
        return f"ratio(numerator={numerator}, denominator={denominator})"

    def _nimbus_ratio_mismatch(
        self,
        app_name: str,
        name: str,
        nimbus_metric: MetricDefinition,
        other: MetricDefinition,
        outcome: str | None,
    ) -> NimbusDefinitionMismatch | None:
        nimbus_numerator = nimbus_metric.numerator or ""
        nimbus_denominator = nimbus_metric.denominator or ""
        nimbus_components = {nimbus_numerator, nimbus_denominator}

        depends_on_names = (
            {metric_ref.name for metric_ref in other.depends_on} if other.depends_on else None
        )
        population_ratio = (other.statistics or {}).get("population_ratio")
        numerator_value = population_ratio.get("numerator") if population_ratio else None
        denominator_value = population_ratio.get("denominator") if population_ratio else None
        statistic_pair: tuple[str, str] | None = (
            (str(numerator_value), str(denominator_value))
            if numerator_value is not None and denominator_value is not None
            else None
        )

        depends_on_mismatch = depends_on_names is not None and depends_on_names != nimbus_components
        statistic_mismatch = statistic_pair is not None and statistic_pair != (
            nimbus_numerator,
            nimbus_denominator,
        )
        mismatched = depends_on_mismatch or statistic_mismatch
        if not mismatched:
            return None

        if statistic_pair is not None:
            other_text: str | None = self._ratio_text(*statistic_pair)
        elif depends_on_names is not None:
            other_text = f"ratio({', '.join(sorted(depends_on_names))})"
        else:
            other_text = None

        return NimbusDefinitionMismatch(
            app_name=app_name,
            metric=name,
            nimbus_select_expression=self._ratio_text(nimbus_numerator, nimbus_denominator),
            definitions_select_expression=other_text,
            nimbus_data_source=None,
            definitions_data_source=None,
            outcome=outcome,
        )

    def get_metrics_sql(
        self,
        metrics: list[str],
        platform: str,
        group_by: list[str] | None = None,
        where: str | None = None,
        group_by_client_id: bool = True,
        group_by_submission_date: bool = True,
    ) -> str:
        """Generate a SQL query for the specified metrics."""
        if group_by is None:
            group_by = []
        return generate_metrics_sql(
            self,
            metrics=metrics,
            platform=platform,
            group_by=group_by,
            where=where,
            group_by_client_id=group_by_client_id,
            group_by_submission_date=group_by_submission_date,
        )

    def get_data_source_sql(
        self,
        data_source: str,
        platform: str,
        where: str | None = None,
        select_fields: bool = True,
        ignore_joins: bool = False,
    ) -> str:
        return generate_data_source_sql(
            self,
            data_source=data_source,
            platform=platform,
            where=where,
            select_fields=select_fields,
            ignore_joins=ignore_joins,
        )

    def get_env(self) -> jinja2.Environment:
        """
        Create a Jinja2 environment that understands the SQL agg_* helpers in mozanalysis.metrics.

        Just a wrapper to avoid leaking temporary variables to the module scope."""
        env = jinja2.Environment(autoescape=False, undefined=StrictUndefined)
        if self.functions is not None:
            for slug, function in self.functions.functions.items():
                env.globals[slug] = function.definition

        return env

    def merge(self, other: "ConfigCollection"):
        """
        Merge this config collection with another.

        Configs in `other` will take precedence.
        """
        # merge configs
        other_configs = {config.slug: config for config in deepcopy(other.configs)}
        configs = {config.slug: config for config in deepcopy(self.configs)}

        for slug, config in other_configs.items():
            if slug not in configs:
                configs[slug] = config
            else:
                configs[slug].spec.merge(config.spec)

        self.configs = list(configs.values())

        # merge outcomes
        outcomes = deepcopy(other.outcomes)
        slugs = [outcome.slug for outcome in outcomes]
        for outcome in self.outcomes:
            if outcome.slug not in slugs:
                outcomes.append(outcome)

        self.outcomes = outcomes

        # merge definitions
        other_definitions = {
            definition.slug: definition for definition in deepcopy(other.definitions)
        }
        definitions = {
            definition.slug: deepcopy(definition) for definition in deepcopy(self.definitions)
        }

        for slug, definition in other_definitions.items():
            if slug not in definitions:
                definitions[slug] = deepcopy(definition)
            else:
                definitions[slug].spec.merge(definition.spec)

        self.definitions = list(definitions.values())

        # merge defaults
        other_defaults = {default.slug: default for default in deepcopy(other.defaults)}
        defaults = {default.slug: default for default in deepcopy(self.defaults)}

        for slug, default in other_defaults.items():
            if slug not in defaults:
                defaults[slug] = deepcopy(default)
            else:
                defaults[slug].spec.merge(default.spec)

        self.defaults = list(defaults.values())

        # merge functions
        functions = deepcopy(other.functions.functions) if other.functions else {}
        slugs = [slug for slug, _ in functions.items()]
        for slug, function in self.functions.functions.items() if self.functions else {}:
            if slug not in slugs:
                functions[slug] = function

        if self.functions is None:
            self.functions = FunctionsSpec(functions=functions)
        else:
            self.functions.functions = functions

        # merge featmon configs (other takes precedence)
        featmons = {fc.slug: fc for fc in deepcopy(other.featmon_configs)}
        for fc in self.featmon_configs:
            if fc.slug not in featmons:
                featmons[fc.slug] = fc
        self.featmon_configs = list(featmons.values())

        self.nimbus_configs = _merge_nimbus_configs(
            self.nimbus_configs, deepcopy(other.nimbus_configs)
        )

        self.repos += other.repos


@attr.s(auto_attribs=True)
class LocalConfigCollection(ConfigCollection):
    """
    Collection of experiment-specific configurations pulled in
    from a local directory (structured like metric-hub).

    Unless you are Experimenter, you likely want to use ConfigCollection instead.
    """

    @classmethod
    def from_local_path(
        cls, path: str, is_private: bool = False, strict_nimbus: bool = False
    ) -> "ConfigCollection":
        """Load configs from a local non-repo copy of a metric-hub-like folder structure.

        Args:
            path (str): path to the configs. Looks for TOML files in the
                following locations (all of which are optional):
                    - . (root)      - creates Config
                    - outcomes      - creates Outcome
                    - defaults      - creates DefaultConfig
                    - definitions   - creates DefinitionConfig
            is_private (bool): whether the configs are private
        """

        files_path = Path(path)

        external_configs = []
        last_modified = dt.datetime.now()
        for config_file in files_path.glob("*.toml"):
            config_json = toml.load(config_file)

            if "project" in config_json:
                # opmon spec
                spec: DefinitionSpecSub = MonitoringSpec.from_dict(config_json)
            else:
                spec = AnalysisSpec.from_dict(config_json)
                spec.experiment.is_private = spec.experiment.is_private or is_private

            external_configs.append(
                Config(
                    config_file.stem,
                    spec,
                    last_modified,
                    is_private=is_private,
                )
            )

        outcomes = []
        for outcome_file in files_path.glob(f"{OUTCOMES_DIR}/*/*.toml"):
            outcomes.append(
                Outcome(
                    slug=outcome_file.stem,
                    spec=OutcomeSpec.from_dict(toml.load(outcome_file)),
                    platform=outcome_file.parent.name,
                    commit_hash=None,
                    is_private=is_private,
                )
            )

        default_configs = []
        for default_config_file in files_path.glob(f"{DEFAULTS_DIR}/*.toml"):
            default_config_json = toml.load(default_config_file)

            if "project" in default_config_json:
                # opmon spec
                spec = MonitoringSpec.from_dict(default_config_json)
            else:
                spec = AnalysisSpec.from_dict(default_config_json)
                spec.experiment.is_private = spec.experiment.is_private or is_private

            default_configs.append(
                DefaultConfig(
                    default_config_file.stem,
                    spec,
                    last_modified,
                    is_private=is_private,
                )
            )

        definitions = []
        for definitions_config_file in files_path.glob(f"{DEFINITIONS_DIR}/*.toml"):
            definitions.append(
                DefinitionConfig(
                    definitions_config_file.stem,
                    DefinitionSpec.from_dict(toml.load(definitions_config_file)),
                    last_modified,
                    platform=definitions_config_file.stem,
                    is_private=is_private,
                )
            )

        functions_spec = None
        for functions_file in files_path.glob(f"{DEFINITIONS_DIR}/{FUNCTIONS_FILE}"):
            functions_spec = FunctionsSpec.from_dict(toml.load(functions_file))

        featmons = []
        featmon_dir = files_path / FEATMON_DIR
        if featmon_dir.is_dir():
            for featmon_file in sorted(featmon_dir.glob("*.toml")):
                featmons.append(
                    FeatmonConfig(
                        slug=featmon_file.stem,
                        spec=FeatmonSpec.from_file(featmon_file),
                    )
                )

        nimbus_configs = _load_nimbus_configs(files_path / NIMBUS_DIR, strict=strict_nimbus)

        collection = cls(
            external_configs,
            outcomes,
            default_configs,
            definitions,
            functions_spec,
            repos=[],
            is_private=is_private,
            featmon_configs=featmons,
            nimbus_configs=nimbus_configs,
        )
        _validate_nimbus(collection, strict_nimbus)
        return collection

    @classmethod
    def from_github_repo(
        cls,
        repo_url: str | None = None,
        is_private: bool = False,
        path: str | None = None,
        depth: int | None = None,
        validate_nimbus: bool = True,
        strict_nimbus: bool = False,
    ):
        raise NotImplementedError(
            "`from_github_repo` is not valid for non-repo-based LocalConfigCollection. "
            + "Use ConfigCollection for this feature."
        )

    @classmethod
    def from_github_repos(
        cls,
        repo_urls: list[str] | None = None,
        is_private: bool = False,
        validate_nimbus: bool = True,
        strict_nimbus: bool = False,
    ) -> "ConfigCollection":
        raise NotImplementedError(
            "`from_github_repos` is not valid for non-repo-based LocalConfigCollection. "
            + "Use ConfigCollection for this feature."
        )

    @classmethod
    def from_local_repo(
        cls,
        repo,
        path,
        is_private,
        main_branch,
        is_tmp_repo=False,
        validate_nimbus=True,
        strict_nimbus=False,
    ) -> "ConfigCollection":
        raise NotImplementedError(
            "`from_local_repo` is not valid for non-repo-based LocalConfigCollection. "
            + "Use ConfigCollection for this feature."
        )

    @classmethod
    def as_of(self, timestamp: datetime, strict_nimbus: bool = False) -> "ConfigCollection":
        raise NotImplementedError(
            "`as_of` is not valid for non-repo-based LocalConfigCollection. "
            + "Use ConfigCollection for this feature."
        )
