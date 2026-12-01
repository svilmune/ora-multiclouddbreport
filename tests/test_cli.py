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
    runner = CliRunner()
    with runner.isolated_filesystem(temp_dir=tmp_path):
        return runner.invoke(dbx.main, args, catch_exceptions=False)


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
