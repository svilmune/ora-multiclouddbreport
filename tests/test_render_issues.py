"""Scan issues in every renderer (phase 1, task 4)."""
import json
import sys

import openpyxl
import pytest

import fakes
from sample_model import build_sample_costs, build_sample_model

COMPLETE = "Scan complete: no access or API errors."
UNKNOWN_UPDATES = "Unknown (update lookup failed; see Scan issues)"
COST_NOTE = "Cost data unavailable; see Scan issues."
PDF_ONLY_MACOS = pytest.mark.skipif(sys.platform != "darwin",
                                    reason="D21: macOS fonts; fixed in phase 7")


def _args(model):
    return (model["infras"], model["exascale_vaults"], model["avm_clusters"],
            model["adb_serverless"], model["base_systems"])


def _two_issues(dbx):
    log = dbx.ScanIssueLog()
    log.record(fakes.service_error(403), service="exadata", operation="list_cloud_vm_clusters",
               region="eu-frankfurt-1", scope="fake-compartment-a")
    log.record(fakes.service_error(404), service="adb", operation="list_autonomous_databases",
               region="eu-frankfurt-1", scope="fake-compartment-b")
    return log


def _render(dbx, tmp_path, fmt, model, issues, costs=None):
    cost_map, resource_cost_map = costs if costs is not None else (None, None)
    out = tmp_path / f"out.{fmt}"
    args = _args(model)
    tenancy = model["tenancy_name"]
    if fmt == "text":
        dbx.render_text(*args, str(out), None, tenancy_name=tenancy, cost_map=cost_map,
                        resource_cost_map=resource_cost_map, issues=issues)
    elif fmt == "html":
        dbx.render_html(*args, str(out), tenancy_name=tenancy, cost_map=cost_map,
                        resource_cost_map=resource_cost_map, issues=issues)
    elif fmt == "json":
        dbx.render_json(*args, str(out), tenancy_name=tenancy, issues=issues)
    elif fmt == "xlsx":
        dbx.render_xlsx(*args, str(out), tenancy_name=tenancy, cost_map=cost_map,
                        resource_cost_map=resource_cost_map, issues=issues)
    return out


@pytest.mark.parametrize("fmt", ["text", "html", "json", "xlsx", "pdf"])
def test_issues_shown(dbx, tmp_path, monkeypatch, fmt):
    if fmt == "pdf":
        if sys.platform != "darwin":
            pytest.skip("D21: macOS fonts; fixed in phase 7")
        from fpdf import FPDF
        captured = []
        real_output = FPDF.output
        monkeypatch.setattr(FPDF, "output",
                            lambda self, *a, **k: (captured.append(self), real_output(self, *a, **k))[1])
        model = build_sample_model(dbx)
        dbx.render_pdf(*_args(model), str(tmp_path / "o.pdf"), tenancy_name="t",
                       issues=_two_issues(dbx))
        titles = [s.name for s in captured[0]._outline]
        assert "Scan issues" in titles
        return
    model = build_sample_model(dbx)
    out = _render(dbx, tmp_path, fmt, model, _two_issues(dbx))
    if fmt == "xlsx":
        wb = openpyxl.load_workbook(out)
        assert wb.sheetnames[-1] == "Scan Issues"
        ws = wb["Scan Issues"]
        assert ws.max_row == 3
        assert [c.value for c in ws[1]] == ["Service", "Operation", "Region", "Scope",
                                            "Status", "Message"]
    elif fmt == "json":
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["scan_complete"] is False
        assert len(data["scan_issues"]) == 2
        assert data["scan_issues"][0]["status"] in ("403", "404")
    else:
        text = out.read_text(encoding="utf-8")
        assert "Scan issues" in text
        assert "This report is incomplete: 2 OCI call(s) failed. Data from the scopes below is missing." in text
        assert "list_cloud_vm_clusters" in text
    if fmt == "html":
        assert '<div class="section" id="scan-issues"><h2>Scan issues</h2>' in text
        assert text.index('<div class="section"') == text.index('<div class="section" id="scan-issues">')
        assert "<details>" in text


def test_none_renders_no_section(dbx, tmp_path):
    model = build_sample_model(dbx)
    for fmt in ("html", "text", "json"):
        out = _render(dbx, tmp_path, fmt, model, None)
        body = out.read_text(encoding="utf-8")
        assert "Scan issues" not in body and "scan_issues" not in body
        assert "scan_complete" not in body
    out = _render(dbx, tmp_path, "xlsx", model, None)
    assert "Scan Issues" not in openpyxl.load_workbook(out).sheetnames


def test_empty_log_says_complete(dbx, tmp_path):
    model = build_sample_model(dbx)
    for fmt in ("html", "text"):
        out = _render(dbx, tmp_path, fmt, model, dbx.ScanIssueLog())
        assert COMPLETE in out.read_text(encoding="utf-8")
    data = json.loads(_render(dbx, tmp_path, "json", model, dbx.ScanIssueLog())
                      .read_text(encoding="utf-8"))
    assert data["scan_complete"] is True and data["scan_issues"] == []
    wb = openpyxl.load_workbook(_render(dbx, tmp_path, "xlsx", model, dbx.ScanIssueLog()))
    assert wb["Scan Issues"]["A1"].value == COMPLETE


def test_issue_message_is_escaped_in_html(dbx, tmp_path):
    model = build_sample_model(dbx)
    log = dbx.ScanIssueLog()
    log.record(fakes.service_error(403, message="<script>alert(1)</script>"),
               service="exadata", operation="list_x", region="r<b>", scope="s&t")
    body = _render(dbx, tmp_path, "html", model, log).read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "r&lt;b&gt;" in body and "s&amp;t" in body


def test_updates_unavailable_cell(dbx, tmp_path):
    model = build_sample_model(dbx)
    vm = model["infras"][0].vm_clusters[0]
    vm.available_updates = []
    vm.updates_unavailable = True
    for fmt in ("html", "text"):
        body = _render(dbx, tmp_path, fmt, model, None).read_text(encoding="utf-8")
        assert UNKNOWN_UPDATES in body


def test_cost_failure_is_visible(dbx, tmp_path):
    model = build_sample_model(dbx)
    log = dbx.ScanIssueLog()
    log.record(fakes.service_error(403), service="costs", operation="request_summarized_usages",
               region="global", scope="tenancy")
    for fmt in ("html", "text"):
        body = _render(dbx, tmp_path, fmt, model, log, costs=({}, {})).read_text(encoding="utf-8")
        assert COST_NOTE in body
    wb = openpyxl.load_workbook(_render(dbx, tmp_path, "xlsx", model, log, costs=({}, {})))
    ws = wb["Costs"]
    assert ws["A1"].value == COST_NOTE
    assert ws["A2"].value == "Compartment"


def test_cost_note_precedes_partial_data(dbx, tmp_path):
    model = build_sample_model(dbx)
    costs = build_sample_costs(dbx)
    log = dbx.ScanIssueLog()
    log.record(fakes.service_error(500), service="costs", operation="request_summarized_usages",
               region="global", scope="tenancy")
    body = _render(dbx, tmp_path, "html", model, log, costs=costs).read_text(encoding="utf-8")
    assert body.index(COST_NOTE) < body.index('<div class="cost-compartment">')
    ws = openpyxl.load_workbook(_render(dbx, tmp_path, "xlsx", model, log, costs=costs))["Costs"]
    assert ws["A1"].value == COST_NOTE and ws["A3"].value is not None


@PDF_ONLY_MACOS
def test_empty_log_pdf_says_complete(dbx, tmp_path, monkeypatch):
    from fpdf import FPDF
    captured = []
    real_output = FPDF.output
    monkeypatch.setattr(FPDF, "output",
                        lambda self, *a, **k: (captured.append(self), real_output(self, *a, **k))[1])
    model = build_sample_model(dbx)
    dbx.render_pdf(*_args(model), str(tmp_path / "o.pdf"), tenancy_name="t",
                   issues=dbx.ScanIssueLog())
    assert "Scan issues" in [s.name for s in captured[0]._outline]
