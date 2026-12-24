"""Guards on the shipped Prometheus alert rules.

The rules are data, not code, so nothing else fails when they are wrong: a typo'd
metric name is valid PromQL that matches nothing, and an alert that matches nothing
is indistinguishable from a healthy system. These tests are the only thing standing
between a silent typo and an alert that never fires.

Structure mirrors the other infra tests: parse the shipped artifacts from disk, assert
properties of them. No cluster, no Prometheus, no network.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
RULES_FILE = ROOT / "infra" / "compose" / "prometheus" / "rules" / "openrag-alerts.yaml"
RULES_TEMPLATE = ROOT / "infra" / "charts" / "openrag-stack" / "rules" / "openrag-alerts.yaml.tpl"
RUNBOOK_DIR = ROOT / "docs" / "deployment" / "runbooks"
CHART_DIR = ROOT / "infra" / "charts" / "openrag-stack"
COMPOSE_DIR = ROOT / "infra" / "compose"

#: The published base the rules' ``runbook_url`` annotations are built on, and the
#: template's default for ``monitoring.prometheusRule.runbookBaseUrl``.
RUNBOOK_BASE = "https://github.com/linagora/openrag/blob/main/docs/deployment/runbooks"

#: Metric names an expression is allowed to reference.
#:
#: TODO(S3-2): replace this literal set with ``metric_specs.ALL_SPECS`` once #929 lands
#: on develop, so a renamed metric breaks the rules at build time instead of silently
#: un-firing them. Until then this is a hand-maintained mirror of that contract, and the
#: duplication is the point: it fails when the two drift.
KNOWN_METRICS: frozenset[str] = frozenset(
    {
        # Declared by core/observability/metric_specs.py (S3-2, #929).
        "openrag_ingest_documents_total",
        "openrag_ingest_stage_duration_seconds",
        "openrag_ingest_queue_wait_seconds",
        "openrag_ingest_last_parse_completion_timestamp_seconds",
        "openrag_ingest_clock_skew_events_total",
        "openrag_ingest_tasks",
        "openrag_jobs_oldest_waiting_dependency_seconds",
        "openrag_jobs_oldest_committed_unfinished_seconds",
        "openrag_inference_requests_total",
        "openrag_inference_duration_seconds",
        "openrag_circuit_breaker_state",
        "openrag_llm_tokens_total",
        # Already on develop, in core/observability/monitoring.py.
        "openrag_retrieval_orphan_chunks_dropped_total",
        "openrag_http_requests_total",
        "openrag_http_request_failures_total",
        "openrag_http_request_duration_seconds",
        # Prometheus' own synthetic sample.
        "up",
    }
)

#: Labels no expression may group by or match on. Caller-controlled and therefore
#: unbounded: a rule that reintroduces one undoes the cardinality ceiling the metric
#: design exists to hold. The query-side analogue of S3-2's build-time label guard.
FORBIDDEN_LABELS: frozenset[str] = frozenset({"partition", "user_id", "file_id", "task_id", "request_id", "filename"})

REQUIRED_ANNOTATIONS = ("summary", "description", "runbook_url")

#: Identifiers that appear in expressions but are PromQL, not metrics.
_PROMQL_KEYWORDS = frozenset(
    {
        "and",
        "or",
        "unless",
        "by",
        "without",
        "on",
        "ignoring",
        "group_left",
        "group_right",
        "offset",
        "bool",
        "rate",
        "irate",
        "increase",
        "sum",
        "max",
        "min",
        "avg",
        "count",
        "deriv",
        "predict_linear",
        "time",
        "absent",
        "absent_over_time",
        "label_replace",
        "label_join",
        "histogram_quantile",
        "min_over_time",
        "max_over_time",
        "avg_over_time",
        "sum_over_time",
        "count_over_time",
        "last_over_time",
        "clamp_min",
        "clamp_max",
        "round",
        "humanizePercentage",
        "humanizeDuration",
        "humanize",
    }
)

# A metric name at the head of a selector: an identifier not preceded by a `.` or `$`
# and not immediately followed by `(` (which would make it a function call).
_METRIC_RE = re.compile(r"(?<![\w.$])([a-zA-Z_][a-zA-Z0-9_]*)\s*(?![\w(])")


def _rules_document() -> dict:
    return yaml.safe_load(RULES_FILE.read_text(encoding="utf-8"))


def _all_rules() -> list[dict]:
    return [rule for group in _rules_document()["groups"] for rule in group["rules"]]


#: A metric named inside a selector. The label-matcher strip below would hide it,
#: so a typo there would pass the known-metrics check; it is read out first.
_NAME_MATCHER_RE = re.compile(r'__name__\s*=~?\s*"(?:\(ray_\)\?)?([a-zA-Z_:][a-zA-Z0-9_:]*)"')
#: The one form a Ray-exported metric may take in a rule.
_RAY_TOLERANT_RE = re.compile(r'__name__=~"\(ray_\)\?([a-zA-Z_:][a-zA-Z0-9_:]*)"')


def _ray_exported_metrics() -> frozenset[str]:
    """Metrics recorded through ``ray.util.metrics``: the specs ``ray_metrics``
    and ``inference_metrics`` import. Scraped from Ray's agent they are named
    ``ray_openrag_*`` unless the scrape renames them."""
    import ast
    import sys

    sys.path.insert(0, str(ROOT / "openrag"))
    from core.observability import metric_specs

    names = set()
    for module in ("ray_metrics.py", "inference_metrics.py"):
        tree = ast.parse((ROOT / "openrag" / "core" / "observability" / module).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "core.observability.metric_specs":
                for alias in node.names:
                    spec = getattr(metric_specs, alias.name, None)
                    if isinstance(spec, metric_specs.MetricSpec):
                        names.add(spec.name)
    return frozenset(names)


#: Clauses whose parenthesised argument is a list of *label* names, not metrics.
_LABEL_LIST_RE = re.compile(r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)")


def _metric_names(expr: str) -> set[str]:
    """Identifiers in ``expr`` that are metric selectors.

    Three things in a PromQL expression look like a bare identifier but are not a
    metric, and each has bitten this parser: label matcher values inside ``{}``,
    string arguments to functions such as ``label_replace``, and the label lists in
    ``by (...)`` / ``on (...)`` clauses. All three are removed before matching, so a
    genuine typo in a metric name is what is left.
    """
    named = set(_NAME_MATCHER_RE.findall(expr))  # {__name__=~"(ray_)?<metric>"}
    cleaned = re.sub(r"\"[^\"]*\"|'[^']*'", "", expr)  # string literals
    cleaned = re.sub(r"\{[^}]*\}", "", cleaned)  # label matchers
    cleaned = _LABEL_LIST_RE.sub("", cleaned)  # by/on/without label lists
    bare = {name for name in _METRIC_RE.findall(cleaned) if name not in _PROMQL_KEYWORDS and not name.isdigit()}
    return bare | named


# ---------------------------------------------------------------------------
# Structure
# ---------------------------------------------------------------------------


def test_rules_file_parses_and_declares_groups() -> None:
    doc = _rules_document()
    assert doc["groups"], "no rule groups declared"
    for group in doc["groups"]:
        assert group["name"], "a rule group has no name"
        assert group["rules"], f"group {group['name']} declares no rules"


def test_alert_names_are_unique() -> None:
    names = [rule["alert"] for rule in _all_rules()]
    assert len(names) == len(set(names)), f"duplicate alert names: {names}"


@pytest.mark.parametrize("rule", _all_rules(), ids=lambda r: r["alert"])
def test_every_alert_declares_a_severity(rule: dict) -> None:
    assert rule["labels"]["severity"] in {"critical", "warning", "info"}


@pytest.mark.parametrize("rule", _all_rules(), ids=lambda r: r["alert"])
def test_every_alert_declares_the_required_annotations(rule: dict) -> None:
    for annotation in REQUIRED_ANNOTATIONS:
        assert rule["annotations"].get(annotation), f"{rule['alert']} is missing {annotation}"


@pytest.mark.parametrize("rule", _all_rules(), ids=lambda r: r["alert"])
def test_every_alert_waits_before_firing(rule: dict) -> None:
    """``for:`` is what separates an alert from a transient scrape artefact."""
    assert rule.get("for"), f"{rule['alert']} has no `for:` and will fire on one bad scrape"


# ---------------------------------------------------------------------------
# The runbook promise
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rule", _all_rules(), ids=lambda r: r["alert"])
def test_runbook_url_points_at_a_page_that_exists(rule: dict) -> None:
    """A runbook_url that 404s is worse than no annotation: it promises help at 3am."""
    url = rule["annotations"]["runbook_url"]
    assert url.startswith(RUNBOOK_BASE), f"{rule['alert']} uses an unexpected runbook base: {url}"
    page = RUNBOOK_DIR / url.rsplit("/", 1)[-1]
    assert page.is_file(), f"{rule['alert']} points at {page.name}, which does not exist"


@pytest.mark.parametrize("rule", _all_rules(), ids=lambda r: r["alert"])
def test_runbook_page_is_named_after_its_alert(rule: dict) -> None:
    assert (RUNBOOK_DIR / f"{rule['alert']}.md").is_file()


@pytest.mark.parametrize("rule", _all_rules(), ids=lambda r: r["alert"])
def test_runbook_says_its_numbers_are_defaults(rule: dict) -> None:
    """Every threshold and `for` duration is a chart value, so a runbook that
    states one as fact is wrong for any deployment that retuned it — and it is
    wrong at 3am, to someone who trusts it. Each page must say so and show how to
    read the rule that is actually loaded."""
    page = (RUNBOOK_DIR / f"{rule['alert']}.md").read_text(encoding="utf-8")
    assert "are defaults; your deployment may differ" in page, (
        f"{rule['alert']}.md states numbers without saying they are defaults"
    )
    assert "get prometheusrule" in page, f"{rule['alert']}.md does not show how to read the rule actually loaded"
    assert f"for.{rule['alert']}" in page, f"{rule['alert']}.md does not name the value that changes its `for` duration"


def test_runbook_index_lists_every_alert() -> None:
    index = (RUNBOOK_DIR / "README.md").read_text(encoding="utf-8")
    for rule in _all_rules():
        assert f"({rule['alert']}.md)" in index, f"{rule['alert']} is missing from the index"


def test_no_orphan_runbook_pages() -> None:
    """A page with no rule behind it is a runbook for an alert that cannot fire."""
    named = {f"{rule['alert']}.md" for rule in _all_rules()} | {"README.md"}
    on_disk = {path.name for path in RUNBOOK_DIR.glob("*.md")}
    assert on_disk == named, f"unexpected runbook pages: {sorted(on_disk - named)}"


# ---------------------------------------------------------------------------
# Expression contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rule", _all_rules(), ids=lambda r: r["alert"])
def test_expressions_reference_only_known_metrics(rule: dict) -> None:
    """A typo'd metric name is valid PromQL that matches nothing, forever."""
    unknown = _metric_names(rule["expr"]) - KNOWN_METRICS
    assert not unknown, f"{rule['alert']} references unknown metric(s): {sorted(unknown)}"


def test_the_ray_exported_set_is_found() -> None:
    """Guards the guard below: an empty set would make it pass vacuously."""
    assert {"openrag_ingest_documents_total", "openrag_circuit_breaker_state"} <= _ray_exported_metrics()


@pytest.mark.parametrize("rule", _all_rules(), ids=lambda r: r["alert"])
def test_ray_exported_metrics_match_with_or_without_the_ray_prefix(rule: dict) -> None:
    """Ray's agent exports these as ``ray_openrag_*``. The chart's PodMonitor and
    the Compose job rename them, but a platform Prometheus that scrapes Ray its
    own way does not, and a bare name then matches nothing: the alert is inert
    with no sign of it. ``{__name__=~"(ray_)?<metric>"}`` matches both."""
    ray_exported = _ray_exported_metrics()
    tolerant = set(_RAY_TOLERANT_RE.findall(rule["expr"]))
    bare = _metric_names(_RAY_TOLERANT_RE.sub("", rule["expr"])) & ray_exported
    assert not bare, f"{rule['alert']} names {sorted(bare)} without (ray_)?"
    assert tolerant <= KNOWN_METRICS, f"{rule['alert']}: unknown {sorted(tolerant - KNOWN_METRICS)}"


@pytest.mark.parametrize("rule", _all_rules(), ids=lambda r: r["alert"])
def test_expressions_use_no_caller_controlled_label(rule: dict) -> None:
    """The query-side half of S3-2's cardinality guard."""
    found = {label for label in FORBIDDEN_LABELS if re.search(rf"\b{label}\b", rule["expr"])}
    assert not found, f"{rule['alert']} groups on unbounded label(s): {sorted(found)}"


# ---------------------------------------------------------------------------
# Delivery — one rule set, two consumers
# ---------------------------------------------------------------------------


def test_generated_rules_are_not_hand_edited() -> None:
    """The Compose copy is output, not source. Saying so in the file is the only
    thing standing between a reader and a fix that the next regeneration eats."""
    generated = RULES_FILE.read_text(encoding="utf-8")
    assert "GENERATED FILE — DO NOT EDIT" in generated
    assert "scripts/gen_alert_rules.py" in generated


def test_job_matcher_and_runbook_base_are_values_not_needles() -> None:
    """Both were textual replacements once; a needle that stopped matching made
    the override silently do nothing. They are ordinary interpolation now."""
    template = RULES_TEMPLATE.read_text(encoding="utf-8")
    assert "jobMatcher" in template
    assert "runbookBaseUrl" in template
    chart_template = (CHART_DIR / "templates" / "prometheusrule.yaml").read_text(encoding="utf-8")
    assert "replace" not in chart_template, "textual substitution is back; use template values"
    assert 'tpl (.Files.Get "rules/openrag-alerts.yaml.tpl")' in chart_template


def test_compose_prometheus_loads_the_same_rules() -> None:
    config = yaml.safe_load((COMPOSE_DIR / "prometheus" / "prometheus.yml").read_text(encoding="utf-8"))
    assert config["rule_files"] == ["/etc/prometheus/rules/*.yaml"]

    overlay = yaml.safe_load((COMPOSE_DIR / "monitoring.docker-compose.yaml").read_text(encoding="utf-8"))
    mounts = overlay["services"]["prometheus"]["volumes"]
    assert "./prometheus/rules:/etc/prometheus/rules:ro" in mounts, (
        "the Compose overlay must mount the generated rules directory; the copy is "
        "produced from the chart template so both deployments load one definition"
    )


# ---------------------------------------------------------------------------
# Overrides — what a retuned deployment actually renders
# ---------------------------------------------------------------------------


def _render(*overrides: str) -> dict[str, dict]:
    """Render the chart's rules with ``--set`` overrides, keyed by alert name."""
    if shutil.which("helm") is None:
        pytest.skip("needs helm to render the chart's rule template")
    spec = importlib.util.spec_from_file_location("gen_alert_rules", ROOT / "scripts" / "gen_alert_rules.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    doc = yaml.safe_load(module.render(overrides))
    return {rule["alert"]: rule for group in doc["groups"] for rule in group["rules"]}


#: The first release whose tag carries ``docs/deployment/runbooks``. The chart
#: pins its runbook links to ``v<appVersion>`` only from here: an older tag has
#: no runbooks, so a pinned link there would be a 404.
FIRST_RELEASE_WITH_RUNBOOKS = "2.3.0"


def _render_at_app_version(tmp_path: Path, app_version: str) -> dict[str, dict]:
    """Render the chart's rules as a chart whose ``appVersion`` is ``app_version``."""
    if shutil.which("helm") is None:
        pytest.skip("needs helm to render the chart's rule template")
    spec = importlib.util.spec_from_file_location("gen_alert_rules", ROOT / "scripts" / "gen_alert_rules.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    meta = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))
    meta["appVersion"] = app_version
    (chart / "Chart.yaml").write_text(yaml.safe_dump(meta), encoding="utf-8")
    shutil.copy(CHART_DIR / "values.yaml", chart / "values.yaml")
    for name in ("_helpers.tpl", "prometheusrule.yaml"):
        shutil.copy(CHART_DIR / "templates" / name, chart / "templates" / name)
    module.CHART = chart
    doc = yaml.safe_load(module.render())
    return {rule["alert"]: rule for group in doc["groups"] for rule in group["rules"]}


@pytest.mark.parametrize(
    ("app_version", "ref"),
    [
        # Released before the runbooks existed: their tags have none.
        ("2.2.1", "develop"),
        ("2.2.9", "develop"),
        # From the first release that ships them, the tag of the release itself,
        # a release candidate included.
        ("2.3.0-rc.1", "v2.3.0-rc.1"),
        (FIRST_RELEASE_WITH_RUNBOOKS, f"v{FIRST_RELEASE_WITH_RUNBOOKS}"),
        ("2.4.1", "v2.4.1"),
    ],
)
def test_the_chart_links_runbooks_at_a_ref_that_has_them(tmp_path: Path, app_version: str, ref: str) -> None:
    """``main`` moves on after every release, so an alert from an older release
    would open a page written for rules it does not run: the chart pins the link
    to its release's tag. A tag cut before the runbooks existed has none, so
    below ``FIRST_RELEASE_WITH_RUNBOOKS`` the chart links ``develop`` instead of
    a 404. Every page linked must exist in this tree, which is the tree a
    release is tagged from."""
    base = f"https://github.com/linagora/openrag/blob/{ref}/docs/deployment/runbooks/"
    for name, rule in _render_at_app_version(tmp_path, app_version).items():
        url = rule["annotations"]["runbook_url"]
        assert url == f"{base}{name}.md", f"{name}: {url}"
        assert (RUNBOOK_DIR / f"{name}.md").is_file(), f"{name} links a runbook this tree does not have"


def test_the_charts_own_app_version_links_a_ref_with_runbooks() -> None:
    """The same rule, on the appVersion the chart actually ships with. A
    pre-release of the first release counts as it, as ``>=2.3.0-0`` does."""

    def release(version: str) -> tuple[int, ...]:
        return tuple(int(part) for part in version.split("-", 1)[0].split("."))

    version = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))["appVersion"]
    ref = f"v{version}" if release(version) >= release(FIRST_RELEASE_WITH_RUNBOOKS) else "develop"
    base = f"https://github.com/linagora/openrag/blob/{ref}/docs/deployment/runbooks/"
    for name, rule in _render().items():
        assert rule["annotations"]["runbook_url"] == f"{base}{name}.md", name


def test_a_runbook_base_override_still_wins() -> None:
    rules = _render("monitoring.prometheusRule.runbookBaseUrl=https://mirror.example/runbooks")
    assert {r["annotations"]["runbook_url"] for r in rules.values()} == {
        f"https://mirror.example/runbooks/{name}.md" for name in rules
    }


def test_a_zero_threshold_is_honoured_not_replaced_by_the_default() -> None:
    """``default`` treats 0 as empty, so ``backlogDepth: 0`` used to render as 50."""
    rules = _render(
        "monitoring.prometheusRule.thresholds.backlogDepth=0",
        "monitoring.prometheusRule.thresholds.ingestVolumeFloor=0",
        "monitoring.prometheusRule.thresholds.inferenceVolumeFloor=0",
    )
    assert 'max by (state) (openrag_ingest_tasks{state="QUEUED"}) > 0\n' in rules["OpenRagBacklogGrowing"]["expr"]
    assert rules["OpenRagIngestFailureRate"]["expr"].rstrip().endswith(">= 0")
    assert rules["OpenRagInferenceProviderDown"]["expr"].rstrip().endswith(">= 0")


def test_an_unknown_threshold_key_is_refused() -> None:
    """A misspelt key renders the default with nothing to say the override was ignored."""
    with pytest.raises(SystemExit, match="thresholds.backlogdepth"):
        _render("monitoring.prometheusRule.thresholds.backlogdepth=10")


def test_annotations_follow_overridden_values() -> None:
    """The text a human reads must state the numbers the rule actually uses."""
    rules = _render(
        "monitoring.prometheusRule.thresholds.ingestIdleSeconds=1800",
        "monitoring.prometheusRule.thresholds.ingestFailureRatio=0.1",
        "monitoring.prometheusRule.thresholds.inferenceErrorRatio=0.2",
        "monitoring.prometheusRule.for.OpenRagBacklogGrowing=40m",
        "monitoring.prometheusRule.for.OpenRagTargetDown=10m",
    )
    assert "for over 30 minutes" in rules["OpenRagIngestStalled"]["annotations"]["description"]
    assert "More than 10%" in rules["OpenRagIngestFailureRate"]["annotations"]["summary"]
    assert "More than 20%" in rules["OpenRagInferenceProviderDown"]["annotations"]["description"]
    assert "for 40 minutes" in rules["OpenRagBacklogGrowing"]["annotations"]["description"]
    assert "for 10 minutes" in rules["OpenRagTargetDown"]["annotations"]["description"]


# ---------------------------------------------------------------------------
# The override guard refuses bad values, not just unknown keys (#976 review)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ("monitoring.prometheusRule.thresholds.ingestIdleSeconds=twelve_minutes", "must be a whole number"),
        ("monitoring.prometheusRule.for.OpenRagIngestStalled=soon", "must be a Prometheus duration"),
        ("monitoring.prometheusRule.for.NoSuchAlert=5m", "is not an alert"),
    ],
)
def test_a_bad_override_is_refused_not_rendered(override: str, message: str) -> None:
    """A threshold is substituted into a PromQL comparison, so a non-number is
    not an error: `> twelve_minutes` compares against a metric that does not
    exist, promtool reports SUCCESS, and the alert never fires again with
    nothing to say so. Only the unknown-*key* case was covered; these are the
    three paths that were not.
    """
    with pytest.raises(SystemExit, match=message):
        _render(override)


_THRESHOLD = "monitoring.prometheusRule.thresholds."
_FOR = "monitoring.prometheusRule.for."


@pytest.mark.parametrize(
    ("override", "message"),
    [
        # A ratio compared against a duration (`> 5m` is 300) or above 1 can
        # never be reached.
        (f"{_THRESHOLD}ingestFailureRatio=5m", r"thresholds\.ingestFailureRatio must be a plain number from 0 to 1"),
        (f"{_THRESHOLD}ingestFailureRatio=1.5", r"thresholds\.ingestFailureRatio must be a plain number from 0 to 1"),
        (f"{_THRESHOLD}inferenceErrorRatio=2", r"thresholds\.inferenceErrorRatio must be a plain number from 0 to 1"),
        (f"{_THRESHOLD}inferenceErrorRatio=10s", r"thresholds\.inferenceErrorRatio must be a plain number from 0 to 1"),
        # Floors and depth count things, not time.
        (f"{_THRESHOLD}ingestVolumeFloor=5m", r"thresholds\.ingestVolumeFloor must be a plain non-negative number"),
        (f"{_THRESHOLD}inferenceVolumeFloor=1h", r"thresholds\.inferenceVolumeFloor must be a plain non-negative"),
        (f"{_THRESHOLD}backlogDepth=50s", r"thresholds\.backlogDepth must be a plain non-negative number"),
        # The idle threshold is also a range selector: `[0s]` does not parse,
        # and the rule group containing it does not load at all.
        (f"{_THRESHOLD}ingestIdleSeconds=0", r"thresholds\.ingestIdleSeconds must be a whole number of seconds"),
        (f"{_THRESHOLD}ingestIdleSeconds=0s", r"thresholds\.ingestIdleSeconds must be a whole number of seconds"),
        (f"{_THRESHOLD}ingestIdleSeconds=0m", r"thresholds\.ingestIdleSeconds must be a whole number of seconds"),
        (f"{_THRESHOLD}ingestIdleSeconds=0.5", r"thresholds\.ingestIdleSeconds must be a whole number of seconds"),
        (f"{_THRESHOLD}ingestIdleSeconds=30m1h", r"thresholds\.ingestIdleSeconds must be a whole number of seconds"),
        # A duration renders `time() - ... > 1h30m`, which Prometheus before
        # 2.54 cannot parse: the whole `openrag-ingestion` group is refused.
        (f"{_THRESHOLD}ingestIdleSeconds=20m", r"thresholds\.ingestIdleSeconds must be a whole number of seconds"),
        (f"{_THRESHOLD}ingestIdleSeconds=1h30m", r"thresholds\.ingestIdleSeconds must be a whole number of seconds"),
        (f"{_THRESHOLD}dependencyWaitSeconds=15m", r"thresholds\.dependencyWaitSeconds must be a whole number of"),
        (f"{_THRESHOLD}committedUnfinishedSeconds=0", r"thresholds\.committedUnfinishedSeconds must be a whole num"),
        # `for: 0s` fires on one bad evaluation; `30m1h` does not parse.
        (f"{_FOR}OpenRagIngestStalled=0s", r"for\.OpenRagIngestStalled must be a Prometheus duration greater than 0"),
        (f"{_FOR}OpenRagTargetDown=0m", r"for\.OpenRagTargetDown must be a Prometheus duration greater than 0"),
        (f"{_FOR}OpenRagBacklogGrowing=30m1h", r"for\.OpenRagBacklogGrowing must be a Prometheus duration greater"),
    ],
)
def test_each_threshold_accepts_only_the_form_its_expression_can_use(override: str, message: str) -> None:
    """One pattern for every key accepted `ingestFailureRatio=5m` — valid
    PromQL, a ratio compared against 300, an alert that can never fire — and
    `ingestIdleSeconds=0`, which renders `[0s]` and fails the whole group."""
    with pytest.raises(SystemExit, match=message):
        _render(override)


@pytest.mark.parametrize(
    ("override", "alert", "rendered"),
    [
        (f"{_THRESHOLD}ingestFailureRatio=0", "OpenRagIngestFailureRate", ") > 0\n"),
        (f"{_THRESHOLD}ingestFailureRatio=1", "OpenRagIngestFailureRate", ") > 1\n"),
        (f"{_THRESHOLD}inferenceErrorRatio=0.05", "OpenRagInferenceProviderDown", ") > 0.05\n"),
        (f"{_THRESHOLD}ingestVolumeFloor=12.5", "OpenRagIngestFailureRate", ">= 12.5"),
        (f"{_THRESHOLD}backlogDepth=200", "OpenRagBacklogGrowing", "> 200\n"),
        (f"{_THRESHOLD}ingestIdleSeconds=1800", "OpenRagIngestStalled", "[1800s]"),
        (f"{_THRESHOLD}dependencyWaitSeconds=3600", "OpenRagJobsWaitingOnDependency", "> 3600"),
        (f"{_THRESHOLD}committedUnfinishedSeconds=300", "OpenRagCommittedJobsUnfinished", "> 300"),
        (f"{_THRESHOLD}ingestIdleSeconds=5400", "OpenRagIngestStalled", "> 5400)"),
    ],
)
def test_a_threshold_in_its_accepted_form_is_rendered(override: str, alert: str, rendered: str) -> None:
    # The whole number: "> 300" is also in "> 3000".
    assert re.search(re.escape(rendered) + r"(?![\d.])", _render(override)[alert]["expr"])


@pytest.mark.parametrize("duration", ["30s", "1h30m", "0m5s"])
def test_a_positive_for_duration_is_rendered(duration: str) -> None:
    assert _render(f"{_FOR}OpenRagTargetDown={duration}")["OpenRagTargetDown"]["for"] == duration


def test_an_unknown_breaker_state_does_not_fire() -> None:
    """`_STATE_VALUES` maps an unrecognised aiobreaker state to -1, so -1 is
    reachable whenever that library adds or renames one. The rule uses `>= 1`
    precisely so unknown stays out; nothing pinned that, and `!= 0` passes the
    whole suite while paging for a healthy provider.
    """
    expr = next(r["expr"] for r in _all_rules() if r["alert"] == "OpenRagCircuitBreakerOpen")

    assert ">= 1" in expr, f"breaker alert no longer excludes the unknown (-1) state: {expr}"
    assert "!= 0" not in expr


# ---------------------------------------------------------------------------
# The bundled stack (monitoring.bundled)
# ---------------------------------------------------------------------------


def test_bundled_turns_the_rules_on() -> None:
    """Like the dashboards and the API monitor: a standalone stack with no alert
    rules looks exactly like a healthy one."""
    rules = _render("monitoring.prometheusRule.enabled=false", "monitoring.bundled=true")

    assert "OpenRagTargetDown" in rules


def _paged(expr: str, job: str) -> bool:
    """Whether OpenRagTargetDown's selector matches ``job``. PromQL anchors its
    regexes, which `re.fullmatch` reproduces."""
    include = re.search(r'job=~"([^"]+)"', expr).group(1)
    exclude = re.search(r'job!~"([^"]+)"', expr)
    return bool(re.fullmatch(include, job)) and not (exclude and re.fullmatch(exclude.group(1), job))


def test_target_down_leaves_the_bundled_stacks_own_jobs_out() -> None:
    """The bundled Grafana, Alertmanager, operator and Prometheus all have
    `openrag` in their job, and their being down does not make an OpenRAG alert
    inert, which is what this alert's runbook tells the reader."""
    expr = _render("monitoring.bundled=true")["OpenRagTargetDown"]["expr"]

    for job in ("openrag-openrag", "ns/openrag-raycluster"):
        assert _paged(expr, job), f"{job} is OpenRAG's and must still page: {expr}"
    for job in (
        "openrag-grafana",
        "openrag-monitoring-alertmanager",
        "openrag-monitoring-operator",
        "openrag-monitoring-prometheus",
    ):
        assert not _paged(expr, job), f"{job} is the bundled stack's, not OpenRAG's: {expr}"


def test_target_down_excludes_only_the_datastores_without_the_bundled_stack() -> None:
    """The Compose copy is generated without `bundled`: nothing of the stack's
    is excluded there, only the datastore exporters, which are never OpenRAG's."""
    expr = _render()["OpenRagTargetDown"]["expr"]

    assert "monitoring" not in expr and "grafana" not in expr
    assert _paged(expr, "openrag")


@pytest.mark.parametrize("bundled", [False, True])
@pytest.mark.parametrize(
    ("job", "pages"),
    [
        # OpenRAG's own targets: the API, and wherever the Ray-side series
        # (ingest outcomes, parse completions) are scraped from.
        ("openrag", True),
        ("openrag-ray", True),
        # The Compose Ray job's name in every release up to 2.2.x: a Prometheus
        # config from before the rename must keep paging. Anchored, so a job
        # that only contains "ray" is not taken for it.
        ("ray", True),
        ("xray", False),
        ("gray", False),
        ("ray-exporter", False),
        ("openrag-openrag", True),
        ("rag/openrag-raycluster", True),
        # The datastore exclusion reads the job's own name, not its namespace:
        # a Ray PodMonitor in `rag-milvus-poc` is still OpenRAG's.
        ("rag-milvus-poc/openrag-raycluster", True),
        ("team-postgresql/openrag-raycluster", True),
        # #979's datastore exporters carry the release name but are not OpenRAG.
        ("openrag-postgresql-metrics", False),
        ("openrag-milvus", False),
        ("openrag-milvus-datanode", False),
        ("openrag-milvus-mixcoord", False),
        ("openrag-milvus-querynode", False),
        ("openrag-milvus-streamingnode", False),
        ("rag/openrag-milvus", False),
        ("node-exporter", False),
    ],
)
def test_target_down_pages_for_openrags_targets_only(job: str, pages: bool, bundled: bool) -> None:
    """The Compose Ray job carries the ingest metrics. #1086 renamed it from
    `ray` to `openrag-ray`; both still page, since a deployment may keep a
    Prometheus config from before the rename. The datastore
    exporters also match `.*openrag.*` by release name and must not page
    "every OpenRag alert is inert" when none is."""
    overrides = ("monitoring.bundled=true",) if bundled else ()
    expr = _render(*overrides)["OpenRagTargetDown"]["expr"]

    assert _paged(expr, job) is pages, f"{job}: expected pages={pages} under {expr}"


# ---------------------------------------------------------------------------
# What the chart itself renders (#976 second audit)
# ---------------------------------------------------------------------------

#: Enough to render every object the runbooks point at: the rules, the API, and
#: the RayCluster with its PodMonitor.
_CHART_SETS = (
    "env.secrets.AUTH_TOKEN=or-unit-test-token-0123",
    "postgresql.auth.password=unit-test-password-0123",
    "minioCredentials.accessKey=unit-test-minio",
    "minioCredentials.secretKey=unit-test-minio-secret-0123",
    "monitoring.prometheusRule.enabled=true",
    "indexing.backend=ray",
    "ray.enabled=true",
    "env.config.RAY_ADDRESS=ray://openrag-raycluster-head-svc:10001",
    "ray.metrics.podMonitor.enabled=true",
)


def _render_chart(tmp_path: Path, *overrides: str) -> list[dict]:
    """Every object ``helm template`` renders, from a copy of the chart without
    its subcharts: they are fetched archives, and nothing here comes from them."""
    if shutil.which("helm") is None:
        pytest.skip("needs helm to render the chart")
    chart = tmp_path / "openrag-stack"
    for directory in ("templates", "rules", "dashboards"):
        shutil.copytree(CHART_DIR / directory, chart / directory)
    shutil.copy(CHART_DIR / "values.yaml", chart / "values.yaml")
    meta = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))
    meta.pop("dependencies", None)
    (chart / "Chart.yaml").write_text(yaml.safe_dump(meta), encoding="utf-8")

    sets = (arg for value in (*_CHART_SETS, *overrides) for arg in ("--set", value))
    result = subprocess.run(
        [shutil.which("helm"), "template", "openrag", str(chart), "--namespace", "rag", *sets],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _one(objects: list[dict], kind: str) -> dict:
    found = [obj for obj in objects if obj["kind"] == kind]
    assert len(found) == 1, f"expected one {kind}, rendered {[obj['metadata']['name'] for obj in found]}"
    return found[0]


#: Alerts allowed to render without a `for`, i.e. to fire on one evaluation.
#: Empty: every shipped alert must wait.
_FIRES_INSTANTLY: frozenset[str] = frozenset()


@pytest.mark.parametrize(
    "overrides",
    [(), ("monitoring.prometheusRule.commonLabels.team=platform",)],
    ids=["rules-as-text", "rules-with-common-labels"],
)
def test_every_rule_the_chart_renders_waits_before_firing(tmp_path: Path, overrides: tuple[str, ...]) -> None:
    """An alert whose key is missing from the template's `$for` dict renders a
    bare `for:` — null, which Prometheus reads as "fire on one evaluation".
    Checked on the PrometheusRule itself, under both of its rendering branches,
    not only on the Compose copy, which is regenerated after the fact."""
    rule_object = _one(_render_chart(tmp_path, *overrides), "PrometheusRule")

    for group in rule_object["spec"]["groups"]:
        for rule in group["rules"]:
            if rule["alert"] in _FIRES_INSTANTLY:
                continue
            assert rule.get("for"), f"{rule['alert']} renders `for: {rule.get('for')}` and fires on one evaluation"


def test_values_lists_every_alerts_default_for(tmp_path: Path) -> None:
    """values.yaml leaves `for` empty and lists the defaults in a comment, which
    is the only place an operator retuning one reads them."""
    listed = dict(
        re.findall(
            r"(OpenRag\w+): (\S+)",
            (CHART_DIR / "values.yaml").read_text(encoding="utf-8").split("    for: {}")[0].rsplit("thresholds:", 1)[1],
        )
    )
    rule_object = _one(_render_chart(tmp_path), "PrometheusRule")
    rendered = {rule["alert"]: rule["for"] for group in rule_object["spec"]["groups"] for rule in group["rules"]}

    assert listed == rendered, "values.yaml's `for` list and the template's `$for` defaults disagree"


def _runbook_texts() -> dict[str, str]:
    return {page.name: page.read_text(encoding="utf-8") for page in sorted(RUNBOOK_DIR.glob("*.md"))}


def test_runbooks_name_the_prometheusrule_the_chart_renders(tmp_path: Path) -> None:
    """Every page tells the reader to `kubectl get prometheusrule <name>`. A
    name the chart does not render answers "NotFound" at exactly the moment
    someone needs the loaded thresholds."""
    cited = {
        (page, name)
        for page, text in _runbook_texts().items()
        for name in re.findall(r"get prometheusrule (\S+)", text)
    }
    rendered = _one(_render_chart(tmp_path), "PrometheusRule")["metadata"]["name"]

    assert cited, "no runbook cites the PrometheusRule any more; this test is checking nothing"
    wrong = sorted(page for page, name in cited if name != rendered)
    assert not wrong, f"these pages cite a PrometheusRule other than {rendered!r}: {wrong}"


#: A pod lookup in a runbook, with the target it is for on the comment line
#: above: `# The API (job openrag-openrag).` then `kubectl ... get pods -l k=v,...`.
_POD_LOOKUP_RE = re.compile(r"^# .*?\(job (?P<job>[^)\s]+)\).*\n.*get pods -l (?P<selector>\S+)$", re.MULTILINE)


def _selector(text: str) -> dict[str, str]:
    return dict(pair.split("=", 1) for pair in text.split(","))


def _selects(selector: dict[str, str], labels: dict[str, str]) -> bool:
    return selector.items() <= labels.items()


def test_runbook_pod_selectors_select_the_pods_behind_their_job(tmp_path: Path) -> None:
    """The pod lookups in the runbooks, paired against the chart as rendered.

    The API's: the pods the runbook selects are exactly those behind the
    Service its job is named after (the Operator's job label is the Service
    name). The RayCluster's: the job is `<ns>/<PodMonitor>`, and the selector
    names the same RayCluster the PodMonitor scrapes — whose pods get that
    `ray.io/cluster` label from the KubeRay operator, not from this chart.
    """
    objects = _render_chart(tmp_path)
    deployments = [obj for obj in objects if obj["kind"] == "Deployment"]
    lookups = [
        (page, match["job"], _selector(match["selector"]))
        for page, text in _runbook_texts().items()
        for match in _POD_LOOKUP_RE.finditer(text)
    ]
    assert {job for _, job, _ in lookups} >= {"openrag-openrag", "<ns>/openrag-raycluster"}, (
        f"the API and Ray pod lookups are no longer where this test reads them: {lookups}"
    )

    for page, job, selector in lookups:
        if "/" in job:
            monitor = next(
                (o for o in objects if o["kind"] == "PodMonitor" and o["metadata"]["name"] == job.split("/")[-1]),
                None,
            )
            assert monitor, f"{page}: job {job} names no PodMonitor the chart renders"
            cluster = _one(objects, "RayCluster")["metadata"]["name"]
            assert monitor["spec"]["selector"]["matchLabels"]["ray.io/cluster"] == cluster
            assert selector == {"ray.io/cluster": cluster}, f"{page}: {selector} does not select RayCluster {cluster}"
        else:
            service = next((o for o in objects if o["kind"] == "Service" and o["metadata"]["name"] == job), None)
            assert service, f"{page}: job {job} names no Service the chart renders"

            def backing(match: dict[str, str]) -> list[str]:
                return sorted(
                    d["metadata"]["name"]
                    for d in deployments
                    if _selects(match, d["spec"]["template"]["metadata"]["labels"])
                )

            behind_service = backing(service["spec"]["selector"])
            assert behind_service, f"Service {job} selects no rendered Deployment"
            assert backing(selector) == behind_service, (
                f"{page}: `-l {selector}` selects {backing(selector)}, but job {job} scrapes {behind_service}"
            )
