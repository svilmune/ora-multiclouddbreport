"""Run main() end to end against fake OCI clients."""
from types import SimpleNamespace

from click.testing import CliRunner

from fakes import FakeClient, ok

FAKE_TENANCY = "ocid1.tenancy.oc1..aaaaaaaafaketenancy"
FAKE_REGION = "us-ashburn-1"


def run_main(monkeypatch, tmp_path, *, args, identity=None, db=None, net=None, dns=None,
             tmc=None, mon=None, usage=None):
    """Patch client construction with fakes and invoke dbx.main; returns the click Result."""
    import ora_dbxchecker as dbx

    identity = identity or FakeClient()
    db = db or FakeClient()
    net = net or FakeClient()
    dns = dns or FakeClient()
    tmc = tmc or FakeClient()
    mon = mon or FakeClient()
    usage = usage or FakeClient()
    config = {"tenancy": FAKE_TENANCY, "region": FAKE_REGION}
    subs = [SimpleNamespace(region_name=FAKE_REGION, is_home_region=True)]

    def fake_build_oci_clients(profile, auth, *, issues):
        return config, None, db, net, identity, dns, tmc, mon, usage, subs

    def fake_build_region_clients(cfg, signer, region):
        return db, net, identity, dns, tmc, mon

    monkeypatch.setattr(dbx, "build_oci_clients", fake_build_oci_clients)
    monkeypatch.setattr(dbx, "build_region_clients", fake_build_region_clients)
    monkeypatch.chdir(tmp_path)  # report files land in the per-test directory
    return CliRunner().invoke(dbx.main, args, catch_exceptions=False)


def test_cli_smoke(dbx, monkeypatch, tmp_path):
    identity = FakeClient(
        get_compartment=lambda *a, **kw: ok(SimpleNamespace(name="root")),
        get_tenancy=lambda *a, **kw: ok(SimpleNamespace(name="fake-tenancy")),
    )
    result = run_main(monkeypatch, tmp_path,
                      args=["--tenancy", "--format", "json", "--output", "out.json"],
                      identity=identity)
    assert result.exit_code == 0, result.stderr
    assert "No database resources found." in result.stderr


class Model:
    """An SDK-model stand-in: given attributes, and None for every other one."""

    def __init__(self, **attrs):
        self.__dict__.update(attrs)

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return None


INFRA_ID = "ocid1.cloudexadatainfrastructure.oc1..fakeinfra"
IDENTITY = dict(
    get_compartment=lambda *a, **kw: ok(SimpleNamespace(name="root")),
    get_tenancy=lambda *a, **kw: ok(SimpleNamespace(name="fake-tenancy")),
)


def one_infra_db(**extra):
    infra = Model(id=INFRA_ID, display_name="infra1", lifecycle_state="AVAILABLE",
                  compartment_id=FAKE_TENANCY)
    return FakeClient(list_cloud_exadata_infrastructures=lambda *a, **kw: ok([infra]),
                      get_cloud_exadata_infrastructure=lambda *a, **kw: ok(infra), **extra)


def report(tmp_path):
    import json
    return json.loads((tmp_path / "out.json").read_text())


JSON_ARGS = ["--tenancy", "--format", "json", "--output", "out.json"]


def test_exit_0_when_complete(dbx, monkeypatch, tmp_path):
    result = run_main(monkeypatch, tmp_path, args=JSON_ARGS,
                      identity=FakeClient(**IDENTITY), db=one_infra_db())
    assert result.exit_code == 0, result.stderr
    assert "Scan incomplete" not in result.stderr
    assert report(tmp_path)["scan_complete"] is True


def test_exit_3_when_partial(dbx, monkeypatch, tmp_path):
    from fakes import service_error
    ident = FakeClient(**IDENTITY, list_compartments=lambda *a, **kw: ok([
        SimpleNamespace(id="c-denied", name="denied")]))
    infra = Model(id=INFRA_ID, display_name="infra1", lifecycle_state="AVAILABLE",
                  compartment_id=FAKE_TENANCY)
    db = FakeClient(
        list_cloud_exadata_infrastructures={FAKE_TENANCY: ok([infra]),
                                            "c-denied": service_error(404)},
        get_cloud_exadata_infrastructure=lambda *a, **kw: ok(infra))
    result = run_main(monkeypatch, tmp_path, args=JSON_ARGS, identity=ident, db=db)
    assert result.exit_code == 3, result.stderr
    assert "Scan incomplete: 1 issue(s)" in result.stderr
    assert report(tmp_path)["scan_complete"] is False


def test_exit_4_writes_issues_only_report(dbx, monkeypatch, tmp_path):
    from fakes import service_error
    db = FakeClient(list_cloud_exadata_infrastructures={FAKE_TENANCY: service_error(403)})
    result = run_main(monkeypatch, tmp_path, args=JSON_ARGS,
                      identity=FakeClient(**IDENTITY), db=db)
    assert result.exit_code == 4, result.stderr
    data = report(tmp_path)
    assert data["scan_issues"]
    assert data["data"] == []


def test_exit_0_when_tenancy_is_empty(dbx, monkeypatch, tmp_path):
    result = run_main(monkeypatch, tmp_path, args=JSON_ARGS, identity=FakeClient(**IDENTITY))
    assert result.exit_code == 0, result.stderr
    assert "No database resources found." in result.stderr
    assert not (tmp_path / "out.json").exists()


def test_region_discovery_failure_is_one_issue(dbx, monkeypatch, tmp_path):
    def build(profile, auth, *, issues):
        from fakes import service_error
        issues.record(service_error(403), service="discovery", operation="list_region_subscriptions",
                      region="global", scope="tenancy")
        return ({"tenancy": FAKE_TENANCY, "region": FAKE_REGION}, None, one_infra_db(), FakeClient(),
                FakeClient(**IDENTITY), FakeClient(), FakeClient(), FakeClient(), FakeClient(), None)

    monkeypatch.setattr(dbx, "build_oci_clients", build)
    result = run_main_with_patched_clients(dbx, monkeypatch, tmp_path, JSON_ARGS)
    assert result.exit_code == 3, result.stderr
    issues = report(tmp_path)["scan_issues"]
    assert [i["operation"] for i in issues].count("list_region_subscriptions") == 1
    assert len(issues) == 1


def run_main_with_patched_clients(dbx, monkeypatch, tmp_path, args):
    """Like run_main, but keeps a build_oci_clients the caller already patched."""
    db = one_infra_db()
    monkeypatch.setattr(dbx, "build_region_clients",
                        lambda cfg, signer, region: (db, FakeClient(), FakeClient(**IDENTITY),
                                                     FakeClient(), FakeClient(), FakeClient()))
    monkeypatch.chdir(tmp_path)
    return CliRunner().invoke(dbx.main, args, catch_exceptions=False)


def test_ocid_lookup_denied_exits_4(dbx, monkeypatch, tmp_path):
    from fakes import service_error
    db = FakeClient(get_cloud_exadata_infrastructure=lambda *a, **kw: (_ for _ in ()).throw(
        service_error(404)))
    result = run_main(monkeypatch, tmp_path, identity=FakeClient(**IDENTITY), db=db,
                      args=["--ocid", INFRA_ID, "--format", "json", "--output", "out.json"])
    assert result.exit_code == 4, result.stderr
    [issue] = report(tmp_path)["scan_issues"]
    assert issue["operation"] == "get_cloud_exadata_infrastructure"
    assert issue["status"] == "404"


def test_name_resolution_denied_exits_1(dbx, monkeypatch, tmp_path):
    from fakes import service_error
    ident = FakeClient(**IDENTITY, list_compartments=lambda *a, **kw: (_ for _ in ()).throw(
        service_error(403)))
    result = run_main(monkeypatch, tmp_path, identity=ident,
                      args=["--compartment", "some-name", "--format", "json", "--output", "out.json"])
    assert result.exit_code == 1, result.stderr
    assert not (tmp_path / "out.json").exists()


def test_tenancy_name_lookup_failure_is_recorded(dbx, monkeypatch, tmp_path):
    from fakes import service_error
    ident = FakeClient(get_compartment=IDENTITY["get_compartment"],
                       get_tenancy=lambda *a, **kw: (_ for _ in ()).throw(service_error(403)))
    result = run_main(monkeypatch, tmp_path, args=JSON_ARGS, identity=ident, db=one_infra_db())
    assert result.exit_code == 3, result.stderr
    [issue] = report(tmp_path)["scan_issues"]
    assert issue["operation"] == "get_tenancy"


def test_usage_error_still_exits_2(dbx):
    result = CliRunner().invoke(dbx.main, ["--format", "foo"])
    assert result.exit_code == 2
