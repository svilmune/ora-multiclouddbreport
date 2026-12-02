import threading

import pytest

import oci

from fakes import (FakeClient, circuit_open, connect_timeout, connection_error, ok, read_timeout,
                   service_error)


def test_status_of_service_error(dbx):
    assert dbx.issue_status(service_error(403)) == "403"


def test_status_of_sdk_transport_errors(dbx):
    assert dbx.issue_status(read_timeout()) == "timeout"
    assert dbx.issue_status(connect_timeout()) == "timeout"
    assert dbx.issue_status(connection_error()) == "connection"
    assert dbx.issue_status(ValueError("x")) == "error"


def test_oci_call_errors_catch_sdk_transport_errors(dbx):
    for exc in (read_timeout(), connect_timeout(), connection_error(), service_error(500)):
        assert isinstance(exc, dbx.OCI_CALL_ERRORS)


def test_message_trimmed_and_typed(dbx):
    log = dbx.ScanIssueLog()
    log.record(service_error(500, message="x" * 1000), service="exadata",
               operation="list_cloud_vm_clusters", region="us-ashburn-1", scope="c1")
    log.record(TypeError("boom"), service="exadata", operation="collect_infrastructure",
               region="us-ashburn-1", scope="i1")
    typed, trimmed = log.items()   # sorted by operation
    assert typed.message == "TypeError: boom" and typed.status == "error"
    assert trimmed.message == "x" * 300 and trimmed.status == "500"


def test_summary_groups_by_service_operation_status(dbx):
    log = dbx.ScanIssueLog()
    for i in range(50):
        region = "us-ashburn-1" if i < 25 else "us-phoenix-1"
        log.record(service_error(404), service="exascale",
                   operation="list_exascale_db_storage_vaults", region=region,
                   scope=f"c{i:02d}")
    log.record(read_timeout(), service="adb", operation="list_autonomous_databases",
               region="us-ashburn-1", scope="c00")
    rows = log.summary()
    assert len(rows) == 2
    assert rows[0] == {"service": "exascale", "operation": "list_exascale_db_storage_vaults",
                       "status": "404", "count": 50,
                       "regions": ["us-ashburn-1", "us-phoenix-1"], "example_scope": "c00"}
    assert rows[1]["status"] == "timeout" and rows[1]["count"] == 1


def test_message_trimmed_for_non_service_error(dbx):
    message = dbx._issue_message(RuntimeError("x" * 400))
    assert len(message) <= 300
    assert message.startswith("RuntimeError: ")


class _CountingLock:
    """Wraps a lock and counts how often it is entered."""

    def __init__(self, inner):
        self._inner = inner
        self.entered = 0

    def __enter__(self):
        self.entered += 1
        return self._inner.__enter__()

    def __exit__(self, *exc):
        return self._inner.__exit__(*exc)


def test_log_methods_take_the_lock(dbx):
    log = dbx.ScanIssueLog()
    log._lock = counting = _CountingLock(log._lock)

    def entries(call):
        before = counting.entered
        call()
        return counting.entered - before

    assert entries(lambda: log.record(service_error(404), service="adb",
                                      operation="list_autonomous_databases",
                                      region="us-ashburn-1", scope="c1")) >= 1
    assert entries(log.items) >= 1
    assert entries(log.summary) >= 1


def test_log_is_thread_safe(dbx):
    log = dbx.ScanIssueLog()

    def work(n):
        for i in range(100):
            log.record(service_error(404), service="adb", operation="list_autonomous_databases",
                       region="us-ashburn-1", scope=f"t{n}-{i}")

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(log) == 800


@pytest.mark.parametrize("n_issues,resources,expected", [(0, 0, 0), (0, 5, 0), (3, 5, 3), (3, 0, 4)])
def test_exit_code_for(dbx, n_issues, resources, expected):
    log = dbx.ScanIssueLog()
    for i in range(n_issues):
        log.record(service_error(404), service="adb", operation="list_autonomous_databases",
                   region="us-ashburn-1", scope=f"c{i}")
    assert dbx.exit_code_for(log, resources) == expected


def test_fake_client_behaviour():
    c = FakeClient(get_x={"a": ok(1), "b": service_error(404)}, list_y=lambda **kw: ok([2]))
    assert c.get_x("a").data == 1
    with pytest.raises(oci.exceptions.ServiceError):
        c.get_x(compartment_id="b")
    with pytest.raises(KeyError) as missing:
        c.get_x("zzz")
    assert missing.value.args[0] == "FakeClient.get_x: no response for 'zzz'"
    assert c.list_y().data == [2]
    assert c.list_other().data == []
    with pytest.raises(AttributeError):
        c.get_other


def test_status_of_open_circuit(dbx):
    assert dbx.issue_status(circuit_open()) == "circuit-open"
    assert isinstance(circuit_open(), dbx.OCI_CALL_ERRORS)
