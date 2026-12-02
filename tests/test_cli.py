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
    assert data["scan_complete"] is False
    assert all(data[k] == [] for k in ("exadata_infrastructures", "exascale_vaults",
                                       "autonomous_vm_clusters", "autonomous_databases_serverless",
                                       "base_db_systems"))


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
    assert (issue["service"], issue["operation"]) == ("discovery", "get_tenancy")


def test_usage_error_still_exits_2(dbx):
    result = CliRunner().invoke(dbx.main, ["--format", "foo"])
    assert result.exit_code == 2


# -- Final review fixes ----------------------------------------------------------

DENIABLE = ("list_cloud_exadata_infrastructures", "list_exascale_db_storage_vaults",
            "list_cloud_autonomous_vm_clusters", "list_autonomous_databases", "list_db_systems")


def denied_tenancy(n):
    """An identity client listing n compartments, and a db client denied in all of them."""
    from fakes import service_error
    comps = [f"ocid1.compartment.oc1.iad.example{i:04d}" for i in range(1, n + 1)]
    ident = FakeClient(**IDENTITY, list_compartments=lambda *a, **kw: ok([
        SimpleNamespace(id=c, name=f"comp{i}") for i, c in enumerate(comps, 1)]))
    denied = {c: service_error(403) for c in comps + [FAKE_TENANCY]}
    db = FakeClient(**{op: dict(denied) for op in DENIABLE})
    return ident, db


def test_per_compartment_denials_do_not_warn(dbx, monkeypatch, tmp_path, caplog):
    import logging
    ident, db = denied_tenancy(20)
    result = run_main(monkeypatch, tmp_path, args=JSON_ARGS, identity=ident, db=db)
    assert result.exit_code == 4, result.stderr
    warnings = [r.getMessage() for r in caplog.records
                if r.name == "ora-dbxchecker" and r.levelno >= logging.WARNING]
    assert warnings == []
    assert "WARNING:" not in result.stderr


def test_csv_run_prints_summary_and_issue_rows_pointer(dbx, monkeypatch, tmp_path):
    from fakes import service_error
    ident = FakeClient(**IDENTITY, list_compartments=lambda *a, **kw: ok([
        SimpleNamespace(id="c-denied", name="denied")]))
    infra = Model(id=INFRA_ID, display_name="infra1", lifecycle_state="AVAILABLE",
                  compartment_id=FAKE_TENANCY)
    db = FakeClient(
        list_cloud_exadata_infrastructures={FAKE_TENANCY: ok([infra]),
                                            "c-denied": service_error(403)},
        get_cloud_exadata_infrastructure=lambda *a, **kw: ok(infra))
    result = run_main(monkeypatch, tmp_path, identity=ident, db=db,
                      args=["--tenancy", "--type", "exadata", "--format", "csv",
                            "--output", "out.csv"])
    assert result.exit_code == 3, result.stderr
    assert "  exadata list_cloud_exadata_infrastructures 403 x1" in result.stderr
    assert "Scan incomplete: 1 issue(s). See the ISSUE rows in out.csv." in result.stderr
    assert "See the Scan issues section" not in result.stderr


def test_quiet_csv_still_prints_issue_summary(dbx, monkeypatch, tmp_path):
    from fakes import service_error
    db = FakeClient(list_cloud_exadata_infrastructures={FAKE_TENANCY: service_error(403)})
    result = run_main(monkeypatch, tmp_path, identity=FakeClient(**IDENTITY), db=db,
                      args=["--tenancy", "--type", "exadata", "--format", "csv", "--quiet",
                            "--output", "out.csv"])
    assert result.exit_code == 4, result.stderr
    assert "  exadata list_cloud_exadata_infrastructures 403 x1" in result.stderr
    assert "Scan incomplete: 1 issue(s)" in result.stderr
    assert "SeetheISSUErowsinout.csv." in "".join(result.stderr.split())
    assert "Report written to" not in result.stderr  # other --quiet behaviour unchanged


def test_quiet_without_issues_prints_no_summary(dbx, monkeypatch, tmp_path):
    result = run_main(monkeypatch, tmp_path, identity=FakeClient(**IDENTITY),
                      args=["--tenancy", "--type", "exadata", "--format", "csv", "--quiet",
                            "--output", "out.csv"])
    assert result.exit_code == 0, result.stderr
    assert "Scan incomplete" not in result.stderr


def test_html_run_points_at_section(dbx, monkeypatch, tmp_path):
    from fakes import service_error
    db = FakeClient(list_cloud_exadata_infrastructures={FAKE_TENANCY: service_error(403)})
    result = run_main(monkeypatch, tmp_path, identity=FakeClient(**IDENTITY), db=db,
                      args=["--tenancy", "--type", "exadata", "--format", "html",
                            "--output", "out.html"])
    assert result.exit_code == 4, result.stderr
    assert (tmp_path / "out.html").exists()
    assert "  exadata list_cloud_exadata_infrastructures 403 x1" in result.stderr
    assert "Scan incomplete: 1 issue(s). See the Scan issues section in out.html." in result.stderr


def test_summary_is_capped_at_ten_groups(dbx, monkeypatch, tmp_path):
    import ora_dbxchecker as real

    def build(profile, auth, *, issues):
        from fakes import service_error
        for i in range(12):
            issues.record(service_error(403), service="discovery", operation=f"op{i:02d}",
                          region="global", scope="tenancy")
        return ({"tenancy": FAKE_TENANCY, "region": FAKE_REGION}, None, one_infra_db(),
                FakeClient(), FakeClient(**IDENTITY), FakeClient(), FakeClient(), FakeClient(),
                FakeClient(), None)

    monkeypatch.setattr(real, "build_oci_clients", build)
    result = run_main_with_patched_clients(real, monkeypatch, tmp_path, JSON_ARGS)
    assert result.exit_code == 3, result.stderr
    rows = [ln for ln in result.stderr.splitlines() if ln.startswith("  discovery op")]
    assert len(rows) == 10
    assert "  … and 2 more" in result.stderr


def vm_cluster_denied_db():
    from fakes import service_error
    return one_infra_db(list_cloud_vm_clusters={FAKE_TENANCY: service_error(403)})


def _assert_infra_kept_without_clusters(result, tmp_path):
    assert result.exit_code == 3, result.stderr
    data = report(tmp_path)
    [infra] = data["exadata_infrastructures"]
    assert infra["infra_id"] == INFRA_ID
    assert infra["vm_clusters"] == []
    [issue] = data["scan_issues"]
    assert (issue["service"], issue["operation"], issue["scope"], issue["status"]) == (
        "exadata", "list_cloud_vm_clusters", INFRA_ID, "403")


def test_denied_vm_cluster_list_keeps_infra(dbx, monkeypatch, tmp_path):
    result = run_main(monkeypatch, tmp_path, args=JSON_ARGS,
                      identity=FakeClient(**IDENTITY), db=vm_cluster_denied_db())
    _assert_infra_kept_without_clusters(result, tmp_path)


def test_denied_vm_cluster_list_keeps_infra_with_ocid(dbx, monkeypatch, tmp_path):
    result = run_main(monkeypatch, tmp_path, identity=FakeClient(**IDENTITY),
                      db=vm_cluster_denied_db(),
                      args=["--ocid", INFRA_ID, "--format", "json", "--output", "out.json"])
    _assert_infra_kept_without_clusters(result, tmp_path)


def test_ocid_collection_failure_is_recorded_not_raised(dbx, monkeypatch, tmp_path):
    from fakes import read_timeout
    infra = Model(id=INFRA_ID, display_name="infra1", lifecycle_state="AVAILABLE",
                  compartment_id=FAKE_TENANCY)
    calls = []

    def get_infra(*a, **kw):
        calls.append(a)
        if len(calls) > 1:  # the collector's own fetch
            raise read_timeout()
        return ok(infra)

    result = run_main(monkeypatch, tmp_path, identity=FakeClient(**IDENTITY),
                      db=FakeClient(get_cloud_exadata_infrastructure=get_infra),
                      args=["--ocid", INFRA_ID, "--format", "json", "--output", "out.json"])
    assert result.exit_code == 4, result.stderr
    data = report(tmp_path)
    assert data["exadata_infrastructures"] == []
    [issue] = data["scan_issues"]
    assert (issue["service"], issue["operation"], issue["scope"], issue["status"],
            issue["region"]) == ("exadata", "collect_infrastructure", INFRA_ID, "timeout",
                                 FAKE_REGION)


def test_cost_boundary_prints_trimmed_message(dbx, monkeypatch, tmp_path):
    def boom(*a, **kw):
        raise RuntimeError("x" * 400)

    result = run_main(monkeypatch, tmp_path, identity=FakeClient(**IDENTITY), db=one_infra_db(),
                      usage=FakeClient(request_summarized_usages=boom),
                      args=["--tenancy", "--type", "exadata", "--include-costs",
                            "--format", "json", "--output", "out.json"])
    flat = "".join(result.stderr.split())  # Rich wraps stderr at the console width
    assert result.exit_code == 3, result.stderr
    assert "Costdataunavailable:RuntimeError:" in flat
    assert "x" * 301 not in flat


def test_cost_boundary_escapes_markup(dbx, monkeypatch, tmp_path):
    def boom(*a, **kw):
        raise RuntimeError("bad [/x] markup")

    result = run_main(monkeypatch, tmp_path, identity=FakeClient(**IDENTITY), db=one_infra_db(),
                      usage=FakeClient(request_summarized_usages=boom),
                      args=["--tenancy", "--type", "exadata", "--include-costs",
                            "--format", "json", "--output", "out.json"])
    flat = "".join(result.stderr.split())  # Rich wraps stderr at the console width
    assert result.exit_code == 3, result.stderr
    assert "bad[/x]markup" in flat


def test_exit_4_text_report_goes_to_stdout(dbx, monkeypatch, tmp_path):
    ident, db = denied_tenancy(2)
    result = run_main(monkeypatch, tmp_path, identity=ident, db=db,
                      args=["--tenancy", "--type", "exadata", "--format", "text"])
    assert result.exit_code == 4, result.stderr
    assert "Scan issues" in result.stdout
