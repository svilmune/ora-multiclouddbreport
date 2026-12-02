"""JSON output carries the full model, costs and schema version 3.0."""
import dataclasses
import json
import re

import pytest

from fakes import FakeClient
from sample_model import INFRA_ID, VM1_ID, build_sample_costs, build_sample_model
from test_cli import IDENTITY, one_infra_db, run_main

INVENTORY_KEYS = ["exadata_infrastructures", "exascale_vaults", "autonomous_vm_clusters",
                  "autonomous_databases_serverless", "base_db_systems"]


def _issue_log(dbx, service="exadata"):
    log = dbx.ScanIssueLog()
    log.add(dbx.ScanIssue(service=service, operation="op", region="us-ashburn-1",
                          scope="tenancy", status="403", message="denied"))
    return log


def _render(dbx, tmp_path, model=None, costs=None, issues=None):
    model = model if model is not None else build_sample_model(dbx)
    cost_map, resource_cost_map = costs if costs is not None else (None, None)
    out = tmp_path / "out.json"
    dbx.render_json(model["infras"], model["exascale_vaults"], model["avm_clusters"],
                    model["adb_serverless"], model["base_systems"], str(out),
                    tenancy_name=model["tenancy_name"], issues=issues,
                    cost_map=cost_map, resource_cost_map=resource_cost_map)
    return json.loads(out.read_text(encoding="utf-8"))


def _dataclass_types(dbx, obj, found):
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        if type(obj).__module__ == dbx.__name__:
            found.add(type(obj))
        for f in dataclasses.fields(obj):
            _dataclass_types(dbx, getattr(obj, f.name), found)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _dataclass_types(dbx, item, found)
    elif isinstance(obj, dict):
        for item in obj.values():
            _dataclass_types(dbx, item, found)


def test_sample_model_instantiates_every_dataclass(dbx):
    declared = {obj for obj in vars(dbx).values()
                if isinstance(obj, type) and dataclasses.is_dataclass(obj)
                and obj.__module__ == dbx.__name__}
    found = set()
    _dataclass_types(dbx, build_sample_model(dbx), found)
    _dataclass_types(dbx, build_sample_costs(dbx), found)
    assert declared - found == {dbx.ScanIssue}


def _check_fields(obj, js, path="$"):
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        assert isinstance(js, dict), path
        assert set(js) == {f.name for f in dataclasses.fields(type(obj))}, path
        for f in dataclasses.fields(obj):
            _check_fields(getattr(obj, f.name), js[f.name], f"{path}.{f.name}")
    elif isinstance(obj, list):
        assert isinstance(js, list) and len(js) == len(obj), path
        for i, (o, j) in enumerate(zip(obj, js)):
            _check_fields(o, j, f"{path}[{i}]")


def test_every_dataclass_field_is_in_json(dbx, tmp_path):
    model = build_sample_model(dbx)
    cost_map, resource_cost_map = build_sample_costs(dbx)
    data = _render(dbx, tmp_path, model, (cost_map, resource_cost_map), _issue_log(dbx))
    for key, items in zip(INVENTORY_KEYS, ["infras", "exascale_vaults", "avm_clusters",
                                            "adb_serverless", "base_systems"]):
        assert len(model[items]) >= 1
        _check_fields(model[items], data[key], key)
    _check_fields(cost_map[next(iter(cost_map))], data["costs"]["by_compartment"], "costs")


def test_json_top_level_shape(dbx, tmp_path):
    data = _render(dbx, tmp_path, costs=build_sample_costs(dbx), issues=_issue_log(dbx))
    assert list(data) == ["schema_version", "tool_version", "tenancy", "generated", "scan_complete",
                          "scan_issues", "costs_status", "exadata_infrastructures", "exascale_vaults",
                          "autonomous_vm_clusters", "autonomous_databases_serverless",
                          "base_db_systems", "costs"]
    assert data["schema_version"] == "3.0" and data["tool_version"] == dbx.VERSION
    assert data["costs_status"] == "included"
    assert [r["resource_id"] for r in data["costs"]["by_resource"]] == sorted(
        [INFRA_ID, VM1_ID])
    assert len(data["costs"]["by_compartment"]) == 2
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00", data["generated"])
    vm2 = data["exadata_infrastructures"][0]["vm_clusters"][1]
    assert vm2["metrics"]["max_cpu_pct"] == 88.0          # metrics travel inside the model
    adb = data["autonomous_vm_clusters"][0]["containers"][0]["databases"]
    assert [d["db_name"] for d in adb] == ["ADBDED01"]    # dedicated ADBs nest under their container


def test_issues_absent_when_log_is_none(dbx, tmp_path):
    data = _render(dbx, tmp_path)
    assert "scan_complete" not in data and "scan_issues" not in data


def test_partial_costs_keep_compartment_data(dbx, tmp_path):
    cost_map, _ = build_sample_costs(dbx)
    data = _render(dbx, tmp_path, costs=(cost_map, {}), issues=_issue_log(dbx, "costs"))
    assert data["costs_status"] == "partial"
    assert len(data["costs"]["by_compartment"]) == 2
    assert data["costs"]["by_resource"] == []


def test_empty_inventory_keys_present(dbx, tmp_path):
    empty = {"infras": [], "exascale_vaults": [], "avm_clusters": [], "adb_serverless": [],
             "base_systems": [], "tenancy_name": ""}
    data = _render(dbx, tmp_path, empty)
    for key in INVENTORY_KEYS:
        assert data[key] == []
    assert data["costs_status"] == "not_requested"
    assert data["costs"] == {"by_compartment": [], "by_resource": []}


@pytest.mark.parametrize("cost_map,res_map,cost_issue,expected", [
    (None, None, False, "not_requested"),
    ({}, {}, False, "included"),
    ({"c": ["x"]}, {}, True, "partial"),
    ({}, {}, True, "unavailable"),
    (None, None, True, "unavailable"),
])
def test_costs_status(dbx, cost_map, res_map, cost_issue, expected):
    issues = _issue_log(dbx, "costs") if cost_issue else dbx.ScanIssueLog()
    assert dbx._costs_status(cost_map, res_map, issues) == expected


def test_resource_cost_rows_sorted_and_none_safe(dbx):
    assert dbx._resource_cost_rows(None) == []
    _, res = build_sample_costs(dbx)
    rows = dbx._resource_cost_rows(dict(reversed(list(res.items()))))
    assert [r["resource_id"] for r in rows] == sorted(res)
    assert set(rows[0]) == {"resource_id", "currency", "daily", "30d"}


def test_cli_json_without_costs_flag_makes_no_cost_call(dbx, monkeypatch, tmp_path):
    def no_call(*a, **kw):
        pytest.fail("usage API called without --include-costs")

    result = run_main(monkeypatch, tmp_path, identity=FakeClient(**IDENTITY), db=one_infra_db(),
                      usage=FakeClient(request_summarized_usages=no_call),
                      args=["--tenancy", "--type", "exadata", "--format", "json",
                            "--output", "out.json"])
    assert result.exit_code == 0, result.stderr
    data = json.loads((tmp_path / "out.json").read_text())
    assert data["costs_status"] == "not_requested"
    for key in INVENTORY_KEYS[1:]:
        assert data[key] == [], key
    assert data["costs"] == {"by_compartment": [], "by_resource": []}
