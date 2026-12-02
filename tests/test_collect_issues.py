"""Discovery and the Exadata collector record failed OCI calls instead of dropping them."""
import io
from types import SimpleNamespace

import pytest

from rich.console import Console

from fakes import FakeClient, circuit_open, ok, read_timeout, service_error

REGION = "us-ashburn-1"
VM_ID = "ocid1.cloudvmcluster.oc1..fakevm"
INFRA_ID = "ocid1.cloudexadatainfrastructure.oc1..fakeinfra"
COMP_ID = "ocid1.compartment.oc1..fakecomp"


class Model:
    """An SDK-model stand-in: given attributes, and None for every other one."""

    def __init__(self, **attrs):
        self.__dict__.update(attrs)

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return None


def raises(exc):
    def call(*args, **kwargs):
        raise exc
    return call


def quiet_console():
    return Console(file=io.StringIO())


def collector(dbx, issues, *, db=None, net=None, identity=None, **kwargs):
    return dbx.ExadataCollector(db or FakeClient(), net or FakeClient(), identity or FakeClient(),
                                issues=issues, region=REGION, **kwargs)


def vm_model():
    return Model(id=VM_ID, display_name="vm1", lifecycle_state="AVAILABLE")


def test_denied_compartment_is_recorded(dbx):
    issues = dbx.ScanIssueLog()
    db = FakeClient(list_cloud_exadata_infrastructures={"c-ok": ok([]),
                                                        "c-denied": service_error(404)})
    refs = dbx.discover_infrastructures(db, ["c-ok", "c-denied"], quiet_console(),
                                        issues=issues, region=REGION,
                                        comp_name_map={"c-denied": "denied-comp"})
    assert refs == []
    [issue] = issues.items()
    assert (issue.service, issue.operation, issue.scope, issue.status, issue.region) == (
        "exadata", "list_cloud_exadata_infrastructures", "denied-comp", "404", REGION)


def test_open_circuit_in_one_compartment_does_not_abort(dbx):
    issues = dbx.ScanIssueLog()
    db = FakeClient(list_cloud_exadata_infrastructures={"c-ok": ok([]),
                                                        "c-open": circuit_open()})
    refs = dbx.discover_infrastructures(db, ["c-ok", "c-open"], quiet_console(),
                                        issues=issues, region=REGION, comp_name_map={})
    assert refs == []
    [issue] = issues.items()
    assert (issue.operation, issue.status) == ("list_cloud_exadata_infrastructures", "circuit-open")


def test_timeout_in_one_compartment_does_not_abort(dbx):
    issues = dbx.ScanIssueLog()
    infra = Model(id=INFRA_ID, lifecycle_state="AVAILABLE")
    db = FakeClient(list_cloud_exadata_infrastructures={"c-ok": ok([infra]),
                                                        "c-slow": read_timeout()})
    refs = dbx.discover_infrastructures(db, ["c-ok", "c-slow"], quiet_console(),
                                        issues=issues, region=REGION, comp_name_map={})
    assert refs == [(INFRA_ID, "c-ok")]
    [issue] = issues.items()
    assert (issue.status, issue.scope) == ("timeout", "c-slow")


def test_compartment_list_failure_is_recorded(dbx):
    issues = dbx.ScanIssueLog()
    identity = FakeClient(list_compartments=raises(service_error(500)),
                          get_compartment=lambda *a, **kw: ok(Model(name="root")))
    ids, names = dbx.discover_compartments(identity, COMP_ID, quiet_console(), issues=issues)
    assert ids == [COMP_ID] and names == {COMP_ID: "root"}
    [issue] = issues.items()
    assert (issue.service, issue.operation, issue.region, issue.scope, issue.status) == (
        "discovery", "list_compartments", "global", COMP_ID, "500")


def test_failed_update_lookup_marks_cluster(dbx):
    issues = dbx.ScanIssueLog()
    db = FakeClient(list_cloud_vm_cluster_updates=raises(service_error(500)))
    vm = vm_model()
    cluster = collector(dbx, issues, db=db, skip_db_info=True)._collect_vm_cluster(
        vm, INFRA_ID, COMP_ID)
    assert cluster.updates_unavailable is True
    assert cluster.available_updates == []
    [issue] = issues.items()
    assert (issue.operation, issue.status, issue.scope) == (
        "list_cloud_vm_cluster_updates", "500", VM_ID)


def test_successful_update_lookup_leaves_cluster_marked_available(dbx):
    issues = dbx.ScanIssueLog()
    cluster = collector(dbx, issues, skip_db_info=True)._collect_vm_cluster(
        vm_model(), INFRA_ID, COMP_ID)
    assert cluster.updates_unavailable is False
    assert len(issues) == 0


def test_lost_ip_lookup_is_recorded(dbx):
    issues = dbx.ScanIssueLog()
    node = Model(hostname="node1", vnic_id="ocid1.vnic.oc1..fakevnic")
    db = FakeClient(list_db_nodes=lambda **kw: ok([node]))
    net = FakeClient(get_vnic=raises(service_error(404)))
    nodes = collector(dbx, issues, db=db, net=net)._collect_db_nodes(
        VM_ID, INFRA_ID, None, COMP_ID)
    assert [n.client_ip for n in nodes] == ["N/A"]
    [issue] = issues.items()
    assert (issue.operation, issue.status, issue.scope) == (
        "get_vnic", "404", "ocid1.vnic.oc1..fakevnic")


def test_name_lookup_fallback_is_not_an_issue(dbx):
    issues = dbx.ScanIssueLog()
    db = FakeClient(get_cloud_exadata_infrastructure=lambda *a, **kw: ok(Model(id=INFRA_ID)))
    identity = FakeClient(get_compartment=raises(service_error(404)))
    infra = collector(dbx, issues, db=db, identity=identity).collect_infrastructure(
        INFRA_ID, COMP_ID, region=REGION)
    assert infra.compartment_name == COMP_ID
    ids, names = dbx.discover_compartments(identity, COMP_ID, quiet_console(), issues=issues)
    assert names[COMP_ID] == COMP_ID
    assert len(issues) == 0


def test_db_nodes_fallback_recovers_without_issue(dbx):
    issues = dbx.ScanIssueLog()
    db = FakeClient(
        list_db_nodes=raises(service_error(404)),
        get_db_server={"srv1": ok(Model(db_node_ids=["n1", "n2"]))},
        get_db_node={"n1": ok(Model(db_system_id=VM_ID, hostname="node1")),
                     "n2": ok(Model(db_system_id=VM_ID, hostname="node2"))},
    )
    nodes = collector(dbx, issues, db=db)._collect_db_nodes(VM_ID, INFRA_ID, ["srv1"], COMP_ID)
    assert sorted(n.hostname for n in nodes) == ["node1", "node2"]
    assert len(issues) == 0


def test_db_nodes_failure_without_fallback_path_is_recorded(dbx):
    issues = dbx.ScanIssueLog()
    db = FakeClient(list_db_nodes=raises(service_error(403)))
    nodes = collector(dbx, issues, db=db)._collect_db_nodes(VM_ID, INFRA_ID, None, COMP_ID)
    assert nodes == []
    [issue] = issues.items()
    assert (issue.operation, issue.status, issue.scope) == ("list_db_nodes", "403", VM_ID)


def test_unexpected_exception_recorded_with_type(dbx):
    for exc, status, message in ((TypeError("boom"), "error", "TypeError: boom"),
                                 (service_error(403, message="denied"), "403", "denied")):
        issues = dbx.ScanIssueLog()
        stub = SimpleNamespace(collect_infrastructure=raises(exc))
        infras = dbx._collect_all(stub, [(INFRA_ID, COMP_ID)], quiet_console(), REGION,
                                  issues=issues)
        assert infras == []
        [issue] = issues.items()
        assert (issue.service, issue.scope, issue.status, issue.message) == (
            "exadata", INFRA_ID, status, message)


def test_db_homes_400_is_unsupported_but_403_is_recorded(dbx):
    for status, expected in ((400, 0), (403, 1)):
        issues = dbx.ScanIssueLog()
        db = FakeClient(list_db_homes=raises(service_error(status)))
        homes = dbx._collect_db_homes_for(db, COMP_ID, vm_cluster_id=VM_ID,
                                          issues=issues, service="exascale", region=REGION)
        assert homes == []
        assert len(issues) == expected


def test_home_region_lookup_failure_is_recorded_once(dbx, monkeypatch):
    import oci
    config = {"tenancy": "ocid1.tenancy.oc1..aaaaaaaafaketenancy", "region": REGION}
    monkeypatch.setattr(oci.config, "from_file", lambda **kw: dict(config))
    monkeypatch.setattr(oci.config, "validate_config", lambda cfg: None)
    identity = FakeClient(list_region_subscriptions=raises(service_error(403)))
    clients = (FakeClient(), FakeClient(), identity, FakeClient(), FakeClient(), FakeClient())
    monkeypatch.setattr(dbx, "build_region_clients", lambda cfg, signer, region: clients)
    monkeypatch.setattr(oci.usage_api, "UsageapiClient", lambda **kw: FakeClient())
    issues = dbx.ScanIssueLog()
    result = dbx.build_oci_clients("DEFAULT", "config", issues=issues)
    assert len(result) == 10
    assert result[-1] is None
    [issue] = issues.items()
    assert (issue.service, issue.operation, issue.scope, issue.region, issue.status) == (
        "discovery", "list_region_subscriptions", "tenancy", "global", "403")


# -- Exascale, ADB, Base DB, metrics, costs (Task 3) ---------------------------

RES_ID = "ocid1.autonomousdatabase.oc1..fakeadb"
SYSTEM_ID = "ocid1.dbsystem.oc1..fakesystem"


def _only_issue(issues):
    [issue] = issues.items()
    return issue


def test_exascale_denied_compartment_recorded(dbx):
    issues = dbx.ScanIssueLog()
    db = FakeClient(list_exascale_db_storage_vaults={"c-ok": ok([]),
                                                     "c-denied": service_error(403)})
    vaults = dbx.collect_exascale(db, FakeClient(), ["c-ok", "c-denied"],
                                  {"c-denied": "denied-comp"}, quiet_console(),
                                  region=REGION, issues=issues)
    assert vaults == []
    issue = _only_issue(issues)
    assert (issue.service, issue.operation, issue.status, issue.scope, issue.region) == (
        "exascale", "list_exascale_db_storage_vaults", "403", "denied-comp", REGION)


def test_adb_timeout_recorded_and_others_collected(dbx):
    issues = dbx.ScanIssueLog()
    adb = Model(id=RES_ID, display_name="adb1", db_name="ADB1", lifecycle_state="AVAILABLE",
                is_dedicated=False)
    db = FakeClient(list_autonomous_databases={"c1": read_timeout(), "c2": ok([adb])})
    avms, serverless = dbx.collect_adb(db, FakeClient(), ["c1", "c2"], {}, quiet_console(),
                                       region=REGION, issues=issues)
    assert avms == []
    assert [d.db_id for d in serverless] == [RES_ID]
    issue = _only_issue(issues)
    assert (issue.service, issue.operation, issue.status, issue.scope) == (
        "adb", "list_autonomous_databases", "timeout", "c1")


def _db_system():
    return Model(id=SYSTEM_ID, display_name="sys1", lifecycle_state="AVAILABLE",
                 storage_volume_performance_mode="BALANCED")


BASEDB_OPERATIONS = ["list_db_nodes", "list_db_system_patches",
                     "list_db_system_patch_history_entries", "list_db_system_upgrades",
                     "list_db_system_upgrade_history_entries"]


@pytest.mark.parametrize("operation", BASEDB_OPERATIONS)
@pytest.mark.parametrize("error,expected_status", [
    (service_error(400), None),       # unsupported for this system: not an issue
    (service_error(403), "403"),
    (read_timeout(), "timeout"),
])
def test_basedb_per_system_call_failures(dbx, operation, error, expected_status):
    issues = dbx.ScanIssueLog()
    db = FakeClient(list_db_systems={COMP_ID: ok([_db_system()])},
                    **{operation: raises(error)})
    systems = dbx.collect_base_db(db, FakeClient(), [COMP_ID], {}, quiet_console(),
                                  region=REGION, issues=issues)
    assert len(systems) == 1
    if expected_status is None:
        assert len(issues) == 0
        return
    issue = _only_issue(issues)
    assert (issue.service, issue.operation, issue.status, issue.scope) == (
        "basedb", operation, expected_status, SYSTEM_ID)


def test_metrics_denied_recorded_once_per_resource(dbx):
    issues = dbx.ScanIssueLog()
    mon = FakeClient(summarize_metrics_data=raises(service_error(403)))
    metrics = dbx.collect_metrics(mon, COMP_ID, RES_ID, namespace="oci_database",
                                  include_memory=True, region=REGION, issues=issues)
    assert metrics.avg_cpu_pct is None
    issue = _only_issue(issues)
    assert (issue.service, issue.operation, issue.status, issue.scope, issue.region) == (
        "metrics", "summarize_metrics_data", "403", RES_ID, REGION)


def test_costs_denied_returns_empty_and_records(dbx):
    for func in (dbx.collect_costs, dbx.collect_resource_costs):
        issues = dbx.ScanIssueLog()
        usage = FakeClient(request_summarized_usages=raises(service_error(403)))
        assert func(usage, "ocid1.tenancy.oc1..faketenancy", issues=issues) == {}
        issue = _only_issue(issues)
        assert (issue.service, issue.operation, issue.status, issue.region, issue.scope) == (
            "costs", "request_summarized_usages", "403", "global", "tenancy")


def test_db_nodes_fallback_with_no_nodes_records_list_error(dbx):
    issues = dbx.ScanIssueLog()
    db = FakeClient(
        list_db_nodes=raises(service_error(403)),
        get_db_server={"srv1": ok(Model(db_node_ids=[]))},
    )
    nodes = collector(dbx, issues, db=db)._collect_db_nodes(VM_ID, INFRA_ID, ["srv1"], COMP_ID)
    assert nodes == []
    [issue] = issues.items()
    assert (issue.operation, issue.status, issue.scope) == ("list_db_nodes", "403", VM_ID)


def test_denied_vm_cluster_list_on_legacy_shape_recorded_once(dbx):
    issues = dbx.ScanIssueLog()
    db = FakeClient(
        get_cloud_exadata_infrastructure=lambda *a, **kw: ok(
            Model(id=INFRA_ID, shape="Exadata.Quarter2.92")),
        list_cloud_vm_clusters=raises(service_error(403)))
    infra = collector(dbx, issues, db=db, comp_name_map={COMP_ID: "comp"}).collect_infrastructure(
        INFRA_ID, COMP_ID, region=REGION)
    assert infra.vm_clusters == []
    assert infra.notes == ""  # no "OCI may not expose…" note for a denial
    issue = _only_issue(issues)
    assert (issue.operation, issue.status, issue.scope) == ("list_cloud_vm_clusters", "403", INFRA_ID)


def test_legacy_shape_retry_without_filter_still_finds_clusters(dbx):
    issues = dbx.ScanIssueLog()
    vm = Model(id=VM_ID, display_name="vm1", lifecycle_state="AVAILABLE",
               cloud_exadata_infrastructure_id=INFRA_ID)

    def list_vms(**kw):
        return ok([] if "cloud_exadata_infrastructure_id" in kw else [vm])

    db = FakeClient(
        get_cloud_exadata_infrastructure=lambda *a, **kw: ok(
            Model(id=INFRA_ID, shape="Exadata.Quarter2.92")),
        list_cloud_vm_clusters=list_vms)
    infra = collector(dbx, issues, db=db, skip_db_info=True,
                      comp_name_map={COMP_ID: "comp"}).collect_infrastructure(
        INFRA_ID, COMP_ID, region=REGION)
    assert [c.vm_cluster_id for c in infra.vm_clusters] == [VM_ID]


# -- Phase 1 follow-ups (R17) --------------------------------------------------

def test_vm_cluster_future_failure_is_recorded_and_infra_kept(dbx, monkeypatch):
    issues = dbx.ScanIssueLog()
    vm_ok = Model(id="ocid1.cloudvmcluster.oc1..fakeok", display_name="vm-ok",
                  lifecycle_state="AVAILABLE")
    vm_bad = Model(id="ocid1.cloudvmcluster.oc1..fakebad", display_name="vm-bad",
                   lifecycle_state="AVAILABLE")
    db = FakeClient(
        get_cloud_exadata_infrastructure=lambda *a, **kw: ok(
            Model(id=INFRA_ID, shape="Exadata.X9M")),
        list_cloud_vm_clusters=lambda **kw: ok([vm_ok, vm_bad]))
    c = collector(dbx, issues, db=db, skip_db_info=True, comp_name_map={COMP_ID: "comp"})
    real = c._collect_vm_cluster

    def flaky(vm, infra_id, compartment_id):
        if vm.id == vm_bad.id:
            raise RuntimeError("boom")
        return real(vm, infra_id, compartment_id)

    monkeypatch.setattr(c, "_collect_vm_cluster", flaky)
    infra = c.collect_infrastructure(INFRA_ID, COMP_ID, region=REGION)
    assert [v.vm_cluster_id for v in infra.vm_clusters] == [vm_ok.id]
    issue = _only_issue(issues)
    assert (issue.operation, issue.status, issue.scope) == (
        "collect_vm_cluster", "error", vm_bad.id)


@pytest.mark.parametrize("func_name", ["collect_costs", "collect_resource_costs"])
def test_second_cost_query_failure_returns_empty_and_records_once(dbx, func_name):
    calls = []

    def usage_call(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            return ok(SimpleNamespace(items=[]))
        raise service_error(403)

    issues = dbx.ScanIssueLog()
    usage = FakeClient(request_summarized_usages=usage_call)
    result = getattr(dbx, func_name)(usage, "ocid1.tenancy.oc1..faketenancy", issues=issues)
    assert len(calls) == 2
    assert result == {}
    _only_issue(issues)


def test_legacy_shape_unfiltered_retry_denied_is_recorded_once(dbx):
    issues = dbx.ScanIssueLog()

    def list_vms(**kw):
        if "cloud_exadata_infrastructure_id" in kw:
            return ok([])
        raise service_error(403)

    db = FakeClient(
        get_cloud_exadata_infrastructure=lambda *a, **kw: ok(
            Model(id=INFRA_ID, shape="Exadata.Quarter2.92")),
        list_cloud_vm_clusters=list_vms)
    infra = collector(dbx, issues, db=db, comp_name_map={COMP_ID: "comp"}).collect_infrastructure(
        INFRA_ID, COMP_ID, region=REGION)
    assert infra.vm_clusters == []
    assert infra.notes == ""
    issue = _only_issue(issues)
    assert (issue.operation, issue.status, issue.scope) == ("list_cloud_vm_clusters", "403", INFRA_ID)
