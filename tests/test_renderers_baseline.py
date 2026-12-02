"""Golden-file baseline of the 2.2 renderers, run against the sample model."""
import sys

import pytest

from golden import assert_matches_golden, normalise
from sample_model import build_sample_costs, build_sample_model

# Sheet names of every create_sheet call in render_xlsx, in creation order (2.2).
SHEETS_2_2 = [
    "Report Info", "Infrastructure", "VM Clusters", "DB Details", "Exascale",
    "Autonomous DB", "Base Database", "Base DB Nodes", "Base DB Patches",
    "Metrics", "Infra Costs", "Costs",
]


def _model_args(model):
    return (model["infras"], model["exascale_vaults"], model["avm_clusters"],
            model["adb_serverless"], model["base_systems"])


def test_normalise_removes_volatile_values():
    t = "Generated: 30-Nov-2026 17:31:02 | Script last updated: 13-Apr-2026 | Version 2.2"
    assert normalise(t) == "Generated: <TS> | Script last updated: <TS> | Version <VER>"
    assert normalise("Oracle Database Cloud Report  \u2014  30-Nov-2026 17:31:02") == \
        "Oracle Database Cloud Report  \u2014  <TS>"
    assert normalise('"generated": "30-Nov-2026 17:31:02"') == '"generated": "<TS>"'
    assert normalise('"generated": "2026-12-02T10:00:00+00:00"') == '"generated": "<TS>"'
    assert normalise('"x","2026-12-02T10:00:00+00:00","y"') == '"x","<TS>","y"'
    assert normalise("<span>Version 2.2</span>") == "<span>Version <VER></span>"


def test_normalise_keeps_fixture_timestamps():
    for bare in ("2026-07-15 02:00", "15-Jul-2026 02:00:00", "2026-07-15T02:00:00"):
        assert normalise(f"Next Maintenance {bare}") == f"Next Maintenance {bare}"


def test_golden_requires_explicit_update(monkeypatch):
    monkeypatch.delenv("UPDATE_GOLDEN", raising=False)
    with pytest.raises(AssertionError, match="missing golden"):
        assert_matches_golden("does-not-exist", "x")


@pytest.mark.parametrize("fmt,ext", [("text", "txt"), ("html", "html"), ("csv", "csv"), ("json", "json")])
def test_render_matches_golden(dbx, monkeypatch, tmp_path, fmt, ext):
    model = build_sample_model(dbx)
    cost_map, resource_cost_map = build_sample_costs(dbx)
    out = tmp_path / f"out.{ext}"
    args = _model_args(model)
    tenancy = model["tenancy_name"]
    if fmt == "text":
        dbx.render_text(*args, str(out), None, tenancy_name=tenancy,
                        cost_map=cost_map, resource_cost_map=resource_cost_map)
    elif fmt == "html":
        dbx.render_html(*args, str(out), tenancy_name=tenancy,
                        cost_map=cost_map, resource_cost_map=resource_cost_map)
    elif fmt == "csv":
        monkeypatch.setattr(dbx, "VERSION", "0.0.test")
        dbx.render_csv(*args, str(out), tenancy_name=tenancy, issues=dbx.ScanIssueLog(),
                       cost_map=cost_map, resource_cost_map=resource_cost_map)
    else:
        monkeypatch.setattr(dbx, "VERSION", "0.0.test")
        dbx.render_json(*args, str(out), tenancy_name=tenancy, issues=dbx.ScanIssueLog(),
                        cost_map=cost_map, resource_cost_map=resource_cost_map)
    assert_matches_golden(f"sample.{ext}", out.read_text(encoding="utf-8"))


def test_render_xlsx_structure(dbx, tmp_path):
    import openpyxl
    model = build_sample_model(dbx)
    cost_map, resource_cost_map = build_sample_costs(dbx)
    out = tmp_path / "out.xlsx"
    dbx.render_xlsx(*_model_args(model), str(out), tenancy_name=model["tenancy_name"],
                    cost_map=cost_map, resource_cost_map=resource_cost_map)
    wb = openpyxl.load_workbook(out)
    assert wb.sheetnames == SHEETS_2_2
    for ws in wb.worksheets:
        assert ws.max_row > 1, ws.title


@pytest.mark.skipif(sys.platform != "darwin", reason="D21: macOS fonts; fixed in phase 7")
def test_render_pdf_smoke(dbx, tmp_path):
    model = build_sample_model(dbx)
    out = tmp_path / "out.pdf"
    dbx.render_pdf(*_model_args(model), str(out), tenancy_name=model["tenancy_name"])
    data = out.read_bytes()
    assert data.startswith(b"%PDF-")
    assert len(data) > 5_000
