"""Discovery and the Exadata collector record failed OCI calls instead of dropping them."""
import io
from types import SimpleNamespace

from rich.console import Console

from fakes import FakeClient, ok, read_timeout, service_error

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
