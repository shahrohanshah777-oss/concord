"""The alert rules, the dashboard and the runbook agree with each other and with the code.

A renamed metric would otherwise leave a panel empty and an alert silent, and nothing would fail.
"""

import json
import re
from pathlib import Path

import yaml
from prometheus_client import REGISTRY

import concord.gauges
import concord.metrics  # noqa: F401 - registers the metrics
from concord.ai.ops.runbook import Runbook, slug

ROOT = Path(__file__).resolve().parents[2]
ALERTS = ROOT / "ops/prometheus/alerts.yml"
DASHBOARD = ROOT / "ops/grafana/dashboards/concord.json"
RUNBOOK = ROOT / "docs/runbook.md"
_METRIC = re.compile(r"\bconcord_[a-z_]+")


def known_series() -> set[str]:
    """Every series name the process can expose, with the suffixes Prometheus adds."""
    names = set()
    for metric in REGISTRY.collect():
        names.add(metric.name)
        names.update(sample.name for sample in metric.samples)
        if metric.type == "counter":
            names.add(f"{metric.name}_total")
        if metric.type == "histogram":
            names.update(f"{metric.name}_{part}" for part in ("bucket", "count", "sum"))
    return names


def alert_rules() -> list[dict[str, object]]:
    groups = yaml.safe_load(ALERTS.read_text(encoding="utf-8"))["groups"]
    return [rule for group in groups for rule in group["rules"]]


def dashboard_exprs() -> list[str]:
    panels = json.loads(DASHBOARD.read_text(encoding="utf-8"))["panels"]
    return [target["expr"] for panel in panels for target in panel.get("targets", [])]


def test_every_metric_the_alerts_and_the_dashboard_use_exists() -> None:
    known = known_series()
    used = {m for rule in alert_rules() for m in _METRIC.findall(str(rule["expr"]))}
    used |= {m for expr in dashboard_exprs() for m in _METRIC.findall(expr)}
    assert used, "found no metrics to check"
    assert sorted(used - known) == []


def test_every_alert_leads_to_a_runbook_section_that_exists() -> None:
    markdown = RUNBOOK.read_text(encoding="utf-8")
    headings = {slug(line.lstrip("#")) for line in markdown.splitlines() if line.startswith("#")}
    for rule in alert_rules():
        annotations = rule["annotations"]
        assert isinstance(annotations, dict)
        path, _, anchor = str(annotations["runbook"]).partition("#")
        assert path == "docs/runbook.md"
        assert anchor in headings, rule["alert"]
        assert f"`{rule['alert']}`" in markdown, f"{rule['alert']} isn't in the runbook's table"


def test_the_alerts_table_adds_no_section_for_the_ops_agent() -> None:
    """The agent searches the runbook's sections: a table for people mustn't change them."""
    parts = {section.part for section in Runbook.load(RUNBOOK).sections}
    assert parts == {"Symptoms", "Causes"}
