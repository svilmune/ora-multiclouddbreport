"""CSV output is typed sections: one header row and its rows per record type, costs and issues included."""
import csv
import json

from sample_model import build_sample_costs, build_sample_model
from test_cli import denied_tenancy, run_main
from fakes import FakeClient

ISSUE_MESSAGE = 'a, "b"\nc'


def _issue_log(dbx):
    log = dbx.ScanIssueLog()
    log.add(dbx.ScanIssue(service="exadata", operation="op", region="us-ashburn-1",
                          scope="tenancy", status="403", message=ISSUE_MESSAGE))
    return log


def _render(dbx, tmp_path, model=None, costs=True, issues="log"):
    model = model if model is not None else build_sample_model(dbx)
    cost_map, resource_cost_map = build_sample_costs(dbx) if costs else (None, None)
    if issues == "log":
        issues = _issue_log(dbx)
    out = tmp_path / "out.csv"
    dbx.render_csv(model["infras"], model["exascale_vaults"], model["avm_clusters"],
                   model["adb_serverless"], model["base_systems"], str(out),
                   tenancy_name=model["tenancy_name"], issues=issues,
                   cost_map=cost_map, resource_cost_map=resource_cost_map)
    return out


def _sections(path):
    """Parse the file into {record_type: (header, rows)}; a blank row ends a section."""
    sections, current = {}, None
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.reader(fh):
            if not row:
                current = None
            elif row[0].startswith("RecordType:"):
                current = []
                sections[row[0][len("RecordType:"):]] = (row, current)
            else:
                current.append(row)
    return sections


def _dicts(sections, record_type):
    header, rows = sections[record_type]
    return [dict(zip(header, r)) for r in rows]


def test_every_section_present_in_order(dbx, tmp_path):
    sections = _sections(_render(dbx, tmp_path))
    assert list(sections) == dbx.CSV_RECORD_TYPES


def test_header_length_equals_row_length(dbx, tmp_path):
    for name, (header, rows) in _sections(_render(dbx, tmp_path)).items():
        assert all(len(r) == len(header) for r in rows), name


def test_every_dataclass_field_has_a_column(dbx, tmp_path):
    sections = _sections(_render(dbx, tmp_path))
    by_type = {t: cls for t, _parents, cls, _extras in dbx.CSV_SECTIONS if cls is not None}
    assert set(by_type) >= {"INFRA", "MAINTENANCE", "VM_CLUSTER", "ISSUE", "COST", "PDB"}
    for record_type, cls in by_type.items():
        header = sections[record_type][0][1:]
        assert set(dbx._csv_columns(cls)) <= set(header), record_type
        assert not set(dbx._csv_columns(cls)) & dbx.CSV_CHILD_FIELDS


def test_row_counts_match_sample_model(dbx, tmp_path):
    sections = _sections(_render(dbx, tmp_path))
    expected = {
        "REPORT": 1, "INFRA": 1, "MAINTENANCE": 2, "CAPACITY": 1, "VM_CLUSTER": 2,
        "VM_UPDATE": 2, "DB_NODE": 4, "EXASCALE_VAULT": 1, "EXASCALE_VM_CLUSTER": 1,
        "AVM_CLUSTER": 1, "ACD": 1, "ADB": 2, "BASEDB_SYSTEM": 1, "BASEDB_NODE": 1,
        "BASEDB_PATCH": 1, "BASEDB_PATCH_HISTORY": 1, "BASEDB_UPGRADE": 1,
        "BASEDB_UPGRADE_HISTORY": 1, "DB_HOME": 4, "DATABASE": 6, "PDB": 12, "METRICS": 3,
        "COST": 2, "RESOURCE_COST": 12, "ISSUE": 1,
    }
    assert set(expected) == set(dbx.CSV_RECORD_TYPES)
    assert {t: len(rows) for t, (_h, rows) in sections.items()} == expected


def test_children_reference_parent_ocids(dbx, tmp_path):
    s = _sections(_render(dbx, tmp_path))
    infra_ids = {r["infra_id"] for r in _dicts(s, "INFRA")}
    assert {r["infra_id"] for r in _dicts(s, "VM_CLUSTER")} <= infra_ids
    db_ids = {r["db_id"] for r in _dicts(s, "DATABASE")}
    assert {r["db_id"] for r in _dicts(s, "PDB")} <= db_ids
    parents = {"VM_CLUSTER": "vm_cluster_id", "EXASCALE_VM_CLUSTER": "vm_cluster_id",
               "BASEDB_SYSTEM": "system_id"}
    ids = {t: {r[col] for r in _dicts(s, t)} for t, col in parents.items()}
    for row in _dicts(s, "DB_HOME") + _dicts(s, "DATABASE"):
        assert row["parent_id"] in ids[row["parent_type"]]
    types = {r["parent_type"] for r in _dicts(s, "DATABASE")}
    assert types == set(parents)
    exascale_ids = ids["EXASCALE_VM_CLUSTER"]
    assert any(r["parent_type"] == "EXASCALE_VM_CLUSTER" and r["parent_id"] in exascale_ids
               for r in _dicts(s, "DATABASE"))
    acd_ids = {r["container_id"] for r in _dicts(s, "ACD")}
    assert {r["container_id"] for r in _dicts(s, "ADB") if r["is_dedicated"] == "True"} <= acd_ids
    assert {r["avm_cluster_id"] for r in _dicts(s, "ACD")} <= \
        {r["avm_cluster_id"] for r in _dicts(s, "AVM_CLUSTER")}
    assert {r["resource_type"] for r in _dicts(s, "METRICS")} == {"VM_CLUSTER", "ADB", "BASEDB_SYSTEM"}


def test_awkward_cells_round_trip(dbx, tmp_path):
    model = build_sample_model(dbx)
    s = _sections(_render(dbx, tmp_path, model))
    assert _dicts(s, "ISSUE")[0]["message"] == ISSUE_MESSAGE
    first = model["infras"][0].vm_clusters[0].db_homes[0].databases[0]
    row = next(r for r in _dicts(s, "DATABASE") if r["db_id"] == first.db_id)
    assert json.loads(row["connection_strings"]) == first.connection_strings != {}


def test_report_row_and_costs(dbx, tmp_path):
    s = _sections(_render(dbx, tmp_path))
    [report] = _dicts(s, "REPORT")
    assert report["schema_version"] == dbx.SCHEMA_VERSION
    assert report["tenancy"] == "example-tenancy"
    assert report["scan_complete"] == "False"
    assert report["costs_status"] == "included"
    assert [r["category"] for r in _dicts(s, "RESOURCE_COST")[:3]] == \
        [c for c, _ in dbx.EXADATA_COST_CATEGORIES]
    assert [r["window"] for r in _dicts(s, "RESOURCE_COST")][::3] == ["daily", "30d"] * 2


def test_empty_inventory_writes_every_header(dbx, tmp_path):
    out = tmp_path / "empty.csv"
    dbx.render_csv([], [], [], [], [], str(out))
    s = _sections(out)
    assert list(s) == [t for t in dbx.CSV_RECORD_TYPES if t != "ISSUE"]
    for name, (_header, rows) in s.items():
        assert len(rows) == (1 if name == "REPORT" else 0), name
    [report] = _dicts(s, "REPORT")
    assert report["costs_status"] == "not_requested"
    assert report["scan_complete"] == ""
    assert report["tenancy"] == ""


def test_cli_csv_exit_4_has_issue_rows_and_no_cost_call(dbx, monkeypatch, tmp_path):
    import pytest
    ident, db = denied_tenancy(3)
    usage = FakeClient(**{"request_summarized_usages":
                          lambda *a, **kw: pytest.fail("cost call made without --include-costs")})
    result = run_main(monkeypatch, tmp_path, identity=ident, db=db, usage=usage,
                      args=["--tenancy", "--format", "csv", "--output", "out.csv"])
    assert result.exit_code == 4, result.stderr
    s = _sections(tmp_path / "out.csv")
    [report] = _dicts(s, "REPORT")
    assert report["scan_complete"] == "False"
    assert report["costs_status"] == "not_requested"
    assert list(s) == dbx.CSV_RECORD_TYPES
    assert len(s["COST"][1]) == 0
    assert len(s["RESOURCE_COST"][1]) == 0
    assert len(s["ISSUE"][1]) >= 1
    assert f"{len(s['ISSUE'][1])} issue(s)" in result.stderr


def test_formula_like_cells_are_neutralised(dbx):
    for text in ['=HYPERLINK("http://x","y")', "+1", "@SUM(A1)", "-cmd", "\tx", "\rx"]:
        assert dbx._csv_cell(text) == "'" + text, repr(text)


def test_negative_numbers_are_not_prefixed(dbx):
    assert dbx._csv_cell("-12.5") == "-12.5"
    assert dbx._csv_cell(-3) == "-3"
    assert dbx._csv_cell(-12.5) == "-12.5"


def test_issue_message_formula_is_neutralised_in_csv(dbx, tmp_path):
    log = dbx.ScanIssueLog()
    log.add(dbx.ScanIssue(service="exadata", operation="op", region="us-ashburn-1",
                          scope="tenancy", status="403", message="=1+1"))
    out = _render(dbx, tmp_path, issues=log)
    s = _sections(out)
    [issue] = _dicts(s, "ISSUE")
    assert issue["message"] == "'=1+1"
