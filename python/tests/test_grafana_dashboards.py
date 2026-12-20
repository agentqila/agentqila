"""Tests for Grafana dashboard JSON definitions."""
from __future__ import annotations
import json
from pathlib import Path
import pytest

GRAFANA_DIR = Path(__file__).parent.parent.parent / "grafana" / "dashboards"


def test_grafana_dashboards_directory_exists():
    """The grafana/dashboards/ directory exists."""
    assert GRAFANA_DIR.exists(), f"Expected {GRAFANA_DIR} to exist"


def test_overview_dashboard_valid_json():
    """cc-overview.json is valid JSON with required Grafana fields."""
    path = GRAFANA_DIR / "cc-overview.json"
    assert path.exists(), "cc-overview.json not found"
    data = json.loads(path.read_text())
    assert "title" in data
    assert "panels" in data
    assert isinstance(data["panels"], list)
    assert len(data["panels"]) > 0
    # Each panel must have a title and type
    for panel in data["panels"]:
        if panel.get("type") == "row":
            continue  # row panels don't need all fields
        assert "title" in panel, f"Panel missing title: {panel.get('id')}"
        assert "type" in panel, f"Panel missing type: {panel.get('title')}"


def test_safety_dashboard_valid_json():
    """cc-safety.json is valid JSON with required Grafana fields."""
    path = GRAFANA_DIR / "cc-safety.json"
    assert path.exists(), "cc-safety.json not found"
    data = json.loads(path.read_text())
    assert "title" in data
    assert "panels" in data
    assert len(data["panels"]) > 0


def test_datasource_config_exists():
    """Grafana datasource YAML exists."""
    ds_dir = GRAFANA_DIR.parent / "datasources"
    assert ds_dir.exists()
    yamls = list(ds_dir.glob("*.yaml")) + list(ds_dir.glob("*.yml"))
    assert len(yamls) > 0, "No datasource YAML files found"


def test_provisioning_configs_exist():
    """Grafana provisioning configs exist."""
    prov_dir = GRAFANA_DIR.parent / "provisioning"
    assert prov_dir.exists()
    assert (prov_dir / "dashboards.yaml").exists() or (prov_dir / "dashboards.yml").exists()
    assert (prov_dir / "datasources.yaml").exists() or (prov_dir / "datasources.yml").exists()


def test_overview_panels_query_cc_telemetry():
    """Overview dashboard panels reference the cc_telemetry table."""
    path = GRAFANA_DIR / "cc-overview.json"
    text = path.read_text()
    assert "cc_telemetry" in text, "Overview dashboard should query cc_telemetry table"


def test_safety_panels_query_pii():
    """Safety dashboard panels reference PII-related columns."""
    path = GRAFANA_DIR / "cc-safety.json"
    text = path.read_text()
    assert "pii_count" in text or "pii_types" in text, "Safety dashboard should query PII data"
