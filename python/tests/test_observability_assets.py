"""deploy/observability: the Grafana dashboard references only catalogued metrics and labels (guard firings from the
per-firing metric); the collector deletes every local_only field as a second layer and adds nothing; the Databricks
SQL reads only catalogued fields and tags them by class; every YAML file parses."""
import json
import re
from pathlib import Path

import pytest

from context_compiler.telemetry_catalog import catalog, field

ROOT = Path(__file__).resolve().parents[2] / "deploy" / "observability"
_SUFFIX = {"s": "_seconds", "ms": "_milliseconds"}
FIELDS = catalog()["fields"]
METRICS = catalog()["metrics"]


def _prom_labels(metric: dict) -> set:
    """Prometheus labels one metric carries: its own catalogued attributes (all public), plus `le` on histograms."""
    public = {f["name"] for f in FIELDS if f["signal"] == "metric_attr" and f["export_class"] != "local_only"}
    assert set(metric["attrs"]) <= public, metric["name"]
    return {a.replace(".", "_") for a in metric["attrs"]} | ({"le"} if metric["instrument"] == "histogram" else set())


def _prom_metric_index() -> dict:
    """Prometheus series name -> the catalog metric that produces it."""
    idx = {}
    for m in METRICS:
        base = m["name"].replace(".", "_") + _SUFFIX.get(m["unit"], "")
        names = [base + "_total"] if m["instrument"] == "counter" else [base + x for x in ("_bucket", "_sum", "_count")]
        idx.update({n: m for n in names})
    return idx


def test_grafana_dashboard_uses_only_catalogued_metrics_and_labels():
    d = json.loads((ROOT / "grafana" / "context-compiler.json").read_text(encoding="utf-8"))
    assert d["uid"] == "context-compiler" and d["title"] == "AgentQila"
    exprs = [t["expr"] for p in d["panels"] for t in p.get("targets", [])]
    assert len(exprs) >= 8
    index = _prom_metric_index()
    for e in exprs:
        idents = set(re.findall(r"\b((?:cc|gen_ai)_[a-z0-9_]+)\b", e))
        used = {i: index[i] for i in idents if i in index}
        assert used, e  # every expression reads at least one catalogued series
        labels = set().union(*(_prom_labels(m) for m in used.values()))
        for ident in idents - set(used):
            assert ident in labels, (ident, e)  # a label that one of THIS expression's metrics carries
    titles = " ".join(p["title"].lower() for p in d["panels"])
    for word in ("spend", "cache", "compression", "guard", "tool decision", "approval wait", "overhead"):
        assert word in titles, word
    (guard,) = [p for p in d["panels"] if "guard" in p["title"].lower()]
    assert all("cc_guard_firings_total" in t["expr"] for t in guard["targets"])  # every trigger, one per firing


COLLECTORS = (ROOT / "otel-collector.yaml", ROOT / "databricks" / "otel-collector-databricks.yaml")
# Where each catalog signal's attributes live in a collector: (pipeline signal, OTTL context). Resource attributes are
# on every pipeline. Scope attributes are not in the catalog at all, so every local_only key is deleted there too.
_CONTEXT = {"span": ("trace", "span"), "event": ("trace", "spanevent"), "metric_attr": ("metric", "datapoint"),
            "log_attr": ("log", "log")}
_DELETE_KEY = re.compile(r'^delete_key\(attributes, "([a-z0-9_.]+)"\)$')


def _load(path):
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _transform_keys(doc) -> dict:
    """{(pipeline signal, context): set of keys the delete-only transform deletes there}."""
    t = doc["processors"]["transform/delete"]
    out = {}
    for sig in ("trace", "metric", "log"):
        for block in t[f"{sig}_statements"]:
            keys = set()
            for stmt in block["statements"]:
                m = _DELETE_KEY.match(stmt)
                assert m, stmt  # delete-only: nothing but delete_key(attributes, "<key>")
                keys.add(m.group(1))
            out[(sig, block["context"])] = keys
    return out


def test_collectors_delete_every_local_only_field():
    local = [f for f in FIELDS if f["export_class"] == "local_only"]
    names = {f["name"] for f in local}
    assert {"cc.guard.rule_name", "cc.guard.message", "cc.run.tags", "cc.decision", "cc.detail"} <= names
    for path in COLLECTORS:
        doc = _load(path)
        # attributes processor: span, data point and log record attributes
        attr_keys = {a["key"] for a in doc["processors"]["attributes/delete"]["actions"] if a["action"] == "delete"}
        assert names <= attr_keys, path.name
        # resource processor: the resource-level local_only keys
        assert {f["name"] for f in local if f["signal"] == "resource"} <= {
            a["key"] for a in doc["processors"]["resource/delete"]["attributes"]}, path.name
        # transform: per signal and context, so span events, scopes and resources are covered too
        per = _transform_keys(doc)
        for f in local:
            if f["signal"] == "resource":
                for sig in ("trace", "metric", "log"):
                    assert f["name"] in per[(sig, "resource")], (path.name, f["name"], sig)
            else:
                assert f["name"] in per[_CONTEXT[f["signal"]]], (path.name, f["name"], f["signal"])
        for (sig, ctx), keys in per.items():
            assert names <= keys, (path.name, sig, ctx, sorted(names - keys))  # every context deletes every key
        assert {c for _, c in per} == {"resource", "scope", "span", "spanevent", "datapoint", "log"}
        for name, pipe in doc["service"]["pipelines"].items():
            assert pipe["processors"][:3] == ["attributes/delete", "resource/delete", "transform/delete"], (path.name, name)


def test_collectors_add_no_attribute():
    for path in COLLECTORS:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"action:\s*(insert|upsert|update|hash|extract|convert)", text), path.name
        for bad in ("resourcedetection", "k8sattributes", "transform/insert", "attributes/insert"):
            assert bad not in text, (path.name, bad)
        doc = _load(path)
        _transform_keys(doc)  # asserts every statement is a bare delete_key
        for fn in ("set(", "merge_maps", "replace_", "keep_keys", "truncate_all", "limit("):
            assert fn not in text, (path.name, fn)
        assert set(doc["processors"]) <= {"attributes/delete", "resource/delete", "transform/delete", "batch",
                                          "cumulativetodelta"}, path.name


def test_compose_provisions_the_dashboard_safely():
    text = (ROOT / "docker-compose.lgtm.yml").read_text(encoding="utf-8")
    assert "grafana/otel-lgtm" in text and "otel/opentelemetry-collector-contrib" in text
    assert "/otel-lgtm/grafana/conf/provisioning/dashboards/custom/context-compiler.json" in text
    assert '"127.0.0.1:4318:4318"' in text and '"127.0.0.1:3000:3000"' in text
    for image in re.findall(r"image:\s*(\S+)", text):  # pinned, never :latest or untagged
        assert ":" in image and not image.endswith(":latest"), image
    assert not re.search(r'-\s*"?\d+:\d+', text)  # no port bound on all interfaces


def test_yaml_files_parse():
    yaml = pytest.importorskip("yaml")
    files = [ROOT / "docker-compose.lgtm.yml", ROOT / "grafana" / "dashboards-provisioning.yaml", *COLLECTORS]
    for path in files:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(doc, dict), path.name
    for path in COLLECTORS:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        for name, pipe in doc["service"]["pipelines"].items():
            for p in pipe["processors"]:
                assert p in doc["processors"], (path.name, name, p)
            for e in pipe["exporters"]:
                assert e in doc["exporters"], (path.name, name, e)
            assert all(r in doc["receivers"] for r in pipe["receivers"])
    compose = yaml.safe_load((ROOT / "docker-compose.lgtm.yml").read_text(encoding="utf-8"))
    assert set(compose["services"]) == {"otel-collector", "lgtm"}


def test_databricks_sql_reads_only_catalogued_fields_and_metrics():
    sql = "\n".join((ROOT / "databricks" / n).read_text(encoding="utf-8")
                    for n in ("01_bronze_silver.sql", "02_gold_views.sql"))
    names = {f["name"] for f in FIELDS if f["export_class"] != "local_only"}
    keys = re.findall(r"attr\([a-z:._]+, '([^']+)'\)", sql)
    assert len(keys) >= 20
    for key in keys:
        assert key in names, key
    metrics = {m["name"] for m in METRICS}
    found = re.findall(r"metric = '([^']+)'", sql)
    assert found
    for m in found:
        assert m in metrics, m
    for view in ("daily_cost_by_client_model", "tool_decision_rates", "approval_drag_daily", "cache_efficiency_by_agent"):
        assert f"cc_otel.gold.{view}" in sql


def test_databricks_tags_match_the_catalog_classes():
    text = (ROOT / "databricks" / "03_catalog_tags.sql").read_text(encoding="utf-8")
    tags = re.findall(r"ALTER TABLE cc_otel\.silver\.(\w+) ALTER COLUMN (\w+) SET TAGS "
                      r"\('cc_field' = '([^']+)', 'cc_export_class' = '([^']+)'\)", text)
    assert len(tags) >= 20
    for table, _, name, cls in tags:
        f = field("metric_attr" if table == "metric_points" else "log_attr", name)
        assert f is not None and f["export_class"] == cls, (table, name)


def test_every_silver_attr_column_is_tagged():
    """Each attr() column in the silver tables has a tag line, so no column escapes classification."""
    silver = (ROOT / "databricks" / "01_bronze_silver.sql").read_text(encoding="utf-8")
    tags = (ROOT / "databricks" / "03_catalog_tags.sql").read_text(encoding="utf-8")
    tagged = set(re.findall(r"ALTER TABLE cc_otel\.silver\.(\w+) ALTER COLUMN (\w+) SET TAGS", tags))
    table = None
    for line in silver.splitlines():
        m = re.match(r"CREATE OR REPLACE TABLE cc_otel\.silver\.(\w+)", line)
        if m:
            table = m.group(1)
        c = re.search(r"attr\([a-z:._]+, '[^']+'\)(?: AS BIGINT\))?\s+AS (\w+)", line)
        if c and table:
            assert (table, c.group(1)) in tagged, (table, c.group(1))
