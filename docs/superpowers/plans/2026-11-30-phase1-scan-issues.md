# Phase 1: Scan-issues ledger and exit codes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** every OCI call that fails is recorded and shown in the report, and the exit code tells a
script whether the report is complete (0), partial (3), or empty because nothing could be read (4).

**Architecture:**
- `main()` creates one thread-safe `ScanIssueLog` and passes it explicitly, with the `issues=`
  keyword, to every collector and renderer.
- Every `except` around an OCI call catches `OCI_CALL_ERRORS`, so a timeout never escapes a handler,
  and then does one of four things. An AST test enforces this rule.
- Text, HTML, JSON, XLSX and PDF gain a "Scan issues" section. CSV gets its `ISSUE` record type in
  phase 2's per-type CSV, so the 2.2 single-CSV layout is not extended here.

**Tech Stack:** as phase 0. No new dependencies.

**Spec:** `docs/superpowers/plans/2026-11-30-release-3.0-roadmap.md` (the phase 1 row, the exit-codes
table, D10–D16). Phase 0 must be merged first (the `dbx` fixture, `sample_model`, goldens, CI).

## Global Constraints

- Branch `feature/scan-issues` from `main` after phase 0 is merged. OneDrive rule from the roadmap
  (`core.fileMode false`; no `mode change` in `git diff --cached --summary`).
- **Exit codes**, as in the roadmap:

  | Code | Meaning |
  |---|---|
  | 0 | Complete |
  | 1 | Error |
  | 2 | click usage error |
  | 3 | Partial: issues and at least one resource |
  | 4 | Nothing readable: issues and zero resources |

  - Zero resources and zero issues stays 0, with "No database resources found." and no report.
  - **On exit 4 the requested report is still written**, holding only the Scan issues section and an
    empty inventory.
  - A failed `--ocid` lookup is recorded and exits 4.
  - The two fatal handlers in `main()` keep exit 1: client init, and compartment-name resolution
    (including a denied `list_compartments` while resolving a name).
- **SDK transport errors.**
  - The OCI SDK uses its vendored `oci._vendor.requests`. The top-level `requests` package is not
    installed.
  - `oci/base_client.py` converts a vendored `ConnectTimeout` to `oci.exceptions.ConnectTimeout`, and
    every other vendored `RequestException` (read timeouts included) to
    `oci.exceptions.RequestException(original)`.
  - So `OCI_CALL_ERRORS = (oci.exceptions.ServiceError, oci.exceptions.RequestException, oci.exceptions.ConnectTimeout)`.
    Do not add `import requests`.
- **Issue message:**
  - a `ServiceError` uses `.message`; anything else uses `f"{type(exc).__name__}: {exc}"`;
  - it is cut to 300 characters;
  - it never contains headers, request objects, the signer or config values (invariant 3).
- **The handler rule.** Every `except` around an OCI call does exactly one of these four things:
  1. **Record.** The body calls `issues.record(...)`. Use this whenever the fallback loses data: a
     value becomes N/A or empty, or a list comes back shorter. This covers list calls, maintenance
     runs (`_resolve_maintenance_run`), VNIC and SCAN IPs, subnet details (`_get_subnet`, every copy),
     update lists, metrics and costs.
  2. **Re-raise only.** The body consists of nothing but `raise`.
  3. **Fatal.** The body ends in `sys.exit(1)`. This is allowed only in the two `main()` handlers
     named above.
  4. **Ignore marker.** The `except` line carries `# scan-issue: ignore (<reason>)`. This is allowed
     only in three cases:
     - **(a) Name lookup.** The fallback shows the OCID instead of a name: compartment names (the
       `discover_compartments` root name, `collect_infrastructure`), NSG names, DNS zone names,
       subscription names.
     - **(b) Unsupported call.** A **400** from `list_db_homes` in `_collect_db_homes_for`, or from
       the Base DB `list_db_nodes`, patches, patch-history, upgrades and upgrade-history calls in
       `collect_base_db`. A 400 there means the call is unsupported for that resource. Their 401,
       403, 404, 5xx and transport errors are recorded.
     - **(c) Recovering fallback.** A handler that falls back to a second API path which records its
       own failures: `list_db_nodes` in `ExadataCollector._collect_db_nodes` falling back to the
       db-server path.
- **Issue granularity:**
  - one issue per failed call, except:
  - `collect_metrics` records at most one issue per resource: the first failing query, operation
    `summarize_metrics_data`;
  - `collect_costs` and `collect_resource_costs` each record one issue and return `{}`.
- **Scope and region:**
  - compartment calls: the compartment name from `comp_name_map`, else its OCID;
  - resource calls and metrics: the resource OCID;
  - costs and region discovery: `"tenancy"`;
  - region: the scanned region, or `"global"` for identity and usage calls.
- **Renderers.**
  - With `issues=None` they show no Scan issues section. The phase 0 goldens pass `None`, so the
    goldens stay unchanged in this phase. `normalise()` hides the `VERSION` change.
  - With an empty log they show `Scan complete: no access or API errors.`
  - `main()` always passes a log.
- **Each task updates every caller of a signature it changes** (`grep -n "<name>("`), so every commit
  leaves the CLI runnable. `test_cli_smoke` runs `main` from Task 2 on.
- **PDF tests** use the phase 0 rule: `skipif(sys.platform != "darwin", reason="D21 ...")` if phase 0
  needed it.

## Review Focus

1. **A tenancy where the user can read only a few compartments.** Hundreds of 404s must not drown
   the report.
   - Text, HTML and PDF show the grouped summary.
   - HTML puts the full list in a closed block; JSON and XLSX carry the full list.
   - Pinned by `test_summary_groups_by_service_operation_status`.
2. **Errors raised in worker threads.** Pinned by `test_log_is_thread_safe`.
3. **A read timeout in the middle of a tenancy scan.** It becomes one `timeout` issue and the scan
   continues. Pinned by `test_timeout_in_one_compartment_does_not_abort`, using the SDK's real
   wrapped class.
4. **Costs requested while the Usage API is denied.** The cost section says "unavailable" and the
   issue is listed. Pinned by `test_cost_failure_is_visible`.
5. **Programming errors hidden as issues.** Exactly three places catch bare `Exception`:
   - `_collect_all`'s future loop;
   - the VM-cluster future loop in `ExadataCollector.collect_infrastructure`;
   - one boundary in `main()` around the cost block.

   All three call `record()`, so an OCI status is kept, and only non-OCI exceptions get `"error"`
   with their type name. Pinned by `test_unexpected_exception_recorded_with_type`.

---

### Task 1: Core types and OCI fakes

**Files:**
- Modify: `ora-dbxchecker.py`:
  - add `import threading`;
  - add a new section after the last dataclass (`BaseDBSystem`) and before `_s`;
  - set `VERSION = "3.0.dev0"`.
- Create: `tests/fakes.py`, `tests/test_scan_issues.py`
- Modify: `tests/test_harness.py`, where the `VERSION` assertion becomes `"3.0.dev0"`.

**Interfaces:**
- Produces in `ora-dbxchecker.py`:
  - `OCI_CALL_ERRORS`, as in Global Constraints.
  - `@dataclass class ScanIssue` with the fields `service`, `operation`, `region`, `scope`,
    `status` and `message`, all `str`.
    - `service` is one of `{"discovery", "exadata", "exascale", "adb", "basedb", "metrics", "costs"}`.
    - `operation` is the SDK method name.
  - `issue_status(exc: BaseException) -> str`. It returns:
    - `str(exc.status)` for a `ServiceError`;
    - `"timeout"` for `oci.exceptions.ConnectTimeout`;
    - `"timeout"` for an `oci.exceptions.RequestException` whose `args[0]` is an
      `oci._vendor.requests.exceptions.Timeout`;
    - `"connection"` for any other `RequestException`;
    - `"error"` for anything else.
  - `class ScanIssueLog`, guarded by a `threading.Lock`:
    - `record(self, exc, *, service, operation, region, scope) -> None`;
    - `add(self, issue: ScanIssue) -> None`;
    - `items() -> list[ScanIssue]`: a copy, sorted by service, region, operation, scope;
    - `summary() -> list[dict]`: keys `service`, `operation`, `status`, `count`, `regions` (sorted)
      and `example_scope` (the smallest scope in sort order). Sorted by count descending, then by
      service and operation.
    - `__len__`.
  - `exit_code_for(issues: ScanIssueLog, resource_count: int) -> int`: 0 with no issues; otherwise
    3 if `resource_count > 0`, else 4.
- Produces in `tests/fakes.py`:
  - `ok(data, next_page=None) -> oci.response.Response`;
  - `service_error(status, code="NotAuthorizedOrNotFound", message="Authorization failed or requested resource not found.")`;
  - `read_timeout()`: an `oci.exceptions.RequestException` wrapping the vendored
    `ReadTimeout("Read timed out")`;
  - `connect_timeout()`: an `oci.exceptions.ConnectTimeout`;
  - `connection_error()`: an `oci.exceptions.RequestException` wrapping the vendored `ConnectionError`;
  - `class FakeClient(**methods)`:
    - a configured method may be a callable, or a dict keyed by `compartment_id` (or by the first
      positional OCID) whose value is a result or an exception to raise;
    - an unconfigured attribute whose name starts with `list_` returns `ok([])`;
    - any other unconfigured attribute raises `AttributeError`, so test gaps fail loudly.

- [ ] **Step 1: Write the failing tests**

```python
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
    # 50 x service_error(404) on list_exascale_db_storage_vaults, scopes "c00".."c49"
    # (25 in us-ashburn-1, 25 in us-phoenix-1), plus 1 read_timeout on list_autonomous_databases
    # → 2 rows; rows[0] == {"service": "exascale", "operation": "list_exascale_db_storage_vaults",
    #   "status": "404", "count": 50, "regions": ["us-ashburn-1", "us-phoenix-1"], "example_scope": "c00"}

def test_log_is_thread_safe(dbx):
    # 8 threads x 100 record() calls → len(log) == 800

@pytest.mark.parametrize("n_issues,resources,expected", [(0, 0, 0), (0, 5, 0), (3, 5, 3), (3, 0, 4)])
def test_exit_code_for(dbx, n_issues, resources, expected): ...
```

- [ ] **Step 2: Run** `pytest -q tests/test_scan_issues.py`. Expected: `AttributeError` for `issue_status`.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `pytest -q`. Expected: all pass, goldens unchanged.
- [ ] **Step 5: Commit**: `feat(issues): add ScanIssueLog, issue_status and exit_code_for (D16)`.

### Task 2: Discovery, the Exadata collector, shared helpers, the AST test

**Files:**
- Modify `ora-dbxchecker.py`:
  - `build_oci_clients`, `discover_compartments`, `discover_infrastructures`;
  - the whole `ExadataCollector` class (including `_collect_db_nodes` and its nested resolvers);
  - `_collect_pdbs_for`, `_collect_databases_for`, `_collect_db_homes_for`, `_collect_all`;
  - the `VMCluster` dataclass;
  - pass-through `issues` parameters on `collect_exascale` and `collect_base_db`;
  - the callers in `main()`.
- Create: `tests/test_collect_issues.py`, `tests/test_no_silent_handlers.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: Task 1.
- Produces:
  - `build_oci_clients(profile, auth, *, issues)`. It returns its current 9 values plus
    `region_subscriptions: list | None`, the list it already fetches for the home-region lookup
    (`None` on failure, which is recorded once). `main()` reuses that list instead of calling
    `list_region_subscriptions` again.
  - `discover_compartments(identity_client, root_compartment_id, console, *, issues)`.
  - `discover_infrastructures(db_client, compartment_ids, console, *, hide_terminated, issues, region, comp_name_map)`.
  - `ExadataCollector.__init__(..., issues: ScanIssueLog, region: str)`, stored as `self.issues` and
    `self.region`.
  - `_collect_pdbs_for`, `_collect_databases_for` and `_collect_db_homes_for` gain required keywords
    `issues, service, region`. Their callers are `collect_exascale` (`service="exascale"`) and
    `collect_base_db` (`service="basedb"`).
  - `collect_exascale(..., issues)` and `collect_base_db(..., issues)`: in this task they only pass
    `issues` through to those helpers; Task 3 records in their own handlers.
  - `_collect_all(collector, infra_refs, console, region, *, issues)`.
  - `_collect_vm_cluster_updates(...) -> tuple[list[VMClusterUpdate], bool]`, where the bool is
    `False` when the lookup failed. The caller sets the new field
    `VMCluster.updates_unavailable: bool = False`.
  - `main()` creates `issues = ScanIssueLog()` before `build_oci_clients` and passes it everywhere
    above. The exit behaviour is unchanged until Task 5.
  - `tests/test_no_silent_handlers.py`:
    - `SCOPE` is a set of top-level names: function names, or class names meaning every method.
    - The test `ast.walk`s each named node, so nested functions are included.
    - For every `ExceptHandler` that catches `ServiceError`, `OCI_CALL_ERRORS` or `Exception`, it
      checks the four-way handler rule in Global Constraints: a `.record(` call; a body that is only
      `raise`; a final `sys.exit(` (only inside `main`); or the marker on the `except` line.
    - In this task, `SCOPE = {"build_oci_clients", "discover_compartments", "discover_infrastructures", "ExadataCollector", "_collect_pdbs_for", "_collect_databases_for", "_collect_db_homes_for", "_collect_all"}`.
  - `tests/test_cli.py::run_main(monkeypatch, tmp_path, *, args, identity=None, db=None, net=None, dns=None, tmc=None, mon=None, usage=None) -> click.testing.Result`.
    - Each client argument defaults to `FakeClient()`.
    - It patches `dbx.build_oci_clients` (10 values; the config holds a fake tenancy OCID and region
      `us-ashburn-1`) and `dbx.build_region_clients` (6 values).
    - It runs `dbx.main` with `CliRunner()` inside `isolated_filesystem(temp_dir=tmp_path)`. Click 8.2+ keeps
      `result.stderr` separate; with an older click, pass `mix_stderr=False`.

- [ ] **Step 1: Write the failing tests**

```python
def test_no_silent_handlers(dbx):
    # as specified above; on failure, list file:line and the enclosing function for each offender

def test_denied_compartment_is_recorded(dbx):
    # discover_infrastructures(..., region="us-ashburn-1", comp_name_map={"c-denied": "denied-comp"})
    # "c-ok" → ok([]), "c-denied" → service_error(404) → returns []; one issue:
    # service "exadata", operation "list_cloud_exadata_infrastructures", scope "denied-comp", status "404"

def test_timeout_in_one_compartment_does_not_abort(dbx):
    # "c-slow" raises read_timeout() → no exception; one issue with status "timeout", scope "c-slow" (no name)

def test_failed_update_lookup_marks_cluster(dbx):
    # list_cloud_vm_cluster_updates raises service_error(500)
    # → vm.updates_unavailable is True; one issue with operation "list_cloud_vm_cluster_updates", status "500"

def test_lost_ip_lookup_is_recorded(dbx):
    # get_vnic raises service_error(404) → node.client_ip == "N/A"; one issue with operation "get_vnic"

def test_name_lookup_fallback_is_not_an_issue(dbx):
    # get_compartment raises service_error(404) → name falls back to the OCID; len(issues) == 0

def test_db_nodes_fallback_recovers_without_issue(dbx):
    # list_db_nodes raises service_error(404); the db-server path returns 2 nodes → 2 nodes, len(issues) == 0

def test_unexpected_exception_recorded_with_type(dbx):
    # _collect_all with a collector whose collect_infrastructure raises TypeError("boom")
    # → returns []; one issue with status "error" and message "TypeError: boom".
    # The same with service_error(403) → status "403".

def test_home_region_lookup_failure_is_recorded_once(dbx, monkeypatch):
    # patch oci.config.from_file and oci.config.validate_config; dbx.build_region_clients returns
    # FakeClients whose identity.list_region_subscriptions raises service_error(403); patch
    # oci.usage_api.UsageapiClient → region_subscriptions is None; one issue: service "discovery",
    # operation "list_region_subscriptions", scope "tenancy"

def test_cli_smoke(dbx, monkeypatch, tmp_path):
    # run_main(args=["--tenancy", "--format", "json", "--output", "out.json"]) with one compartment,
    # no resources → exit_code == 0
```

- [ ] **Step 2: Run.** Expected: the AST test lists every offender in `SCOPE`, and the other tests fail on the missing keywords.
- [ ] **Step 3: Implement**, applying the handler rule at each handler and keeping each existing fallback value. Where a handler today drops 401/403/404 and re-raises the rest (`discover_compartments`, `discover_infrastructures._scan`), record every status and continue (D10, D15).
- [ ] **Step 4: Regenerate the JSON golden and read the diff**: `UPDATE_GOLDEN=1 pytest -q tests/test_renderers_baseline.py -k json`. The only diff is `"updates_unavailable": false` on each VM cluster.
- [ ] **Step 5: Run** `pytest -q`. Expected: all pass.
- [ ] **Step 6: Commit**: `feat(issues): record discovery and Exadata collection errors (D10, D11, D12, D14, D15)`.

### Task 3: Exascale, ADB, Base DB, metrics, costs

**Files:**
- Modify `ora-dbxchecker.py`:
  - `collect_metrics`, `collect_costs`, `collect_resource_costs`, `collect_exascale`, `_adb_from_oci`,
    `collect_adb`, `collect_base_db`;
  - their callers;
  - the cost block in `main()`.
- Extend `tests/test_collect_issues.py`. Add the seven function names to `SCOPE`.

**Interfaces:**
- Consumes: Tasks 1–2.
- Produces:
  - a required `issues` keyword on `collect_metrics` (plus `region: str`), `collect_costs`,
    `collect_resource_costs`, `_adb_from_oci` and `collect_adb`;
  - `collect_costs` and `collect_resource_costs` record the error and return `{}`;
  - `main()`'s cost block keeps one `except Exception` boundary, which calls
    `issues.record(e, service="costs", operation="cost aggregation", region="global", scope="tenancy")`.

- [ ] **Step 1: Write the failing tests**. Each one asserts the exact `service`, `operation`, `status` and `scope`:

```python
def test_exascale_denied_compartment_recorded(dbx): ...      # list_exascale_db_storage_vaults 403 → service "exascale"
def test_adb_timeout_recorded_and_others_collected(dbx): ...  # list_autonomous_databases: read_timeout in c1, 1 ADB in c2 → 1 ADB, 1 issue
def test_basedb_unsupported_400_is_not_an_issue(dbx): ...     # list_db_system_patches 400 → len(issues) == 0
def test_basedb_denied_patches_recorded(dbx): ...             # list_db_system_patches 403 → one issue, service "basedb"
def test_metrics_denied_recorded_once_per_resource(dbx): ...  # every summarize_metrics_data query 403 → exactly one issue, scope = resource OCID
def test_costs_denied_returns_empty_and_records(dbx): ...     # request_summarized_usages 403 → {}; service "costs", region "global", scope "tenancy"
```

- [ ] **Step 2: Run.** Expected: the new tests fail.
- [ ] **Step 3: Implement** with the handler rule.
- [ ] **Step 4: Run** `pytest -q`. Expected: all pass.
- [ ] **Step 5: Commit**: `feat(issues): record Exascale, ADB, Base DB, metrics and cost errors (D10, D13, D15)`.

### Task 4: Show issues in text, HTML, JSON, XLSX, PDF

**Files:**
- Modify `ora-dbxchecker.py`:
  - `render_text`, `render_html`, `render_json`, `render_xlsx`, `render_pdf`;
  - the VM-cluster updates renderers in those formats;
  - the cost sections in text and HTML and the cost sheets in XLSX.
- Create: `tests/test_render_issues.py`.

**Interfaces:**
- Consumes: `ScanIssueLog.items()`, `.summary()`, `VMCluster.updates_unavailable`.
- Produces:
  - a keyword `issues: ScanIssueLog | None = None` on `render_text`, `render_html`, `render_json`,
    `render_xlsx` and `render_pdf`. `render_csv` is unchanged.
  - Exact copy:

    | Where | Text |
    |---|---|
    | Section title | `Scan issues` |
    | Empty log | `Scan complete: no access or API errors.` |
    | Lead, log with issues | `This report is incomplete: {n} OCI call(s) failed. Data from the scopes below is missing.` |
    | Updates cell when `updates_unavailable` | `Unknown (update lookup failed; see Scan issues)` |
    | Cost note | `Cost data unavailable; see Scan issues.` |

  - Cost note rules:
    - The cost section is drawn when `cost_map or resource_cost_map or` any issue has service `costs`.
    - When a `costs` issue exists, the note comes first and any partial data follows.
    - In XLSX, a `Costs` sheet is created when a `costs` issue exists: the note in row 1, the header
      in row 2. When costs succeed, the sheet is unchanged.
  - Per format:
    - **HTML:** `<div class="section" id="scan-issues"><h2>Scan issues</h2>…</div>`, written as the
      first section after the header. The nav is built in the browser from `.section > h2`, so it
      picks the section up with no change to `_emit_html_header`. The summary table has the columns
      Service, Operation, Status, Count, Regions and Example scope. The full list goes in a closed
      `<details>`. Every value passes through `html.escape`.
    - **Text and PDF:** the summary table only. PDF also gets a bookmark `Scan issues`.
    - **JSON:** top-level `"scan_complete": bool` and `"scan_issues": [asdict(item), ...]`. Both are
      absent when `issues is None`.
    - **XLSX:** a `Scan Issues` sheet, appended last, whenever `issues is not None`. It holds the
      item columns, or one row with the empty-log copy.

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("fmt", ["text", "html", "json", "xlsx", "pdf"])
def test_issues_shown(dbx, tmp_path, fmt): ...          # sample model + 2 issues → section, sheet or key present
def test_none_renders_no_section(dbx, tmp_path): ...     # html and text with issues=None → no "Scan issues"
def test_empty_log_says_complete(dbx, tmp_path): ...     # html and text → the empty-log copy
def test_issue_message_is_escaped_in_html(dbx, tmp_path): ...  # message "<script>" → "&lt;script&gt;"
def test_updates_unavailable_cell(dbx, tmp_path): ...    # html and text show the exact copy
def test_cost_failure_is_visible(dbx, tmp_path): ...     # html, text and xlsx (Costs!A1) show the cost note
```
For PDF, capture the `FPDF` instance by monkeypatching `FPDF.output`, then assert its outline titles
include `Scan issues`.

- [ ] **Step 2: Run.** Expected: the new tests fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `pytest -q`. Expected: all pass, and the goldens and `SHEETS_2_2` are unchanged, because they pass `issues=None`.
- [ ] **Step 5: Commit**: `feat(issues): show scan issues in text, HTML, JSON, XLSX and PDF (D12, D13)`.

### Task 5: `main()`, exit codes, docs

**Files:**
- Modify `main()` in `ora-dbxchecker.py`:
  - record the tenancy-name lookup;
  - use `region_subscriptions` from `build_oci_clients`, falling back to the profile region when it
    is `None` (the issue is already recorded);
  - record a failed `--ocid` lookup and continue to rendering;
  - when resources are zero and issues exist, render the report and exit 4;
  - end with `sys.exit(exit_code_for(issues, total))`;
  - when issues exist, print a final yellow stderr line:
    `Scan incomplete: {n} issue(s). See the Scan issues section in {output_file or "the output above"}.`
  - Add `"main"` to `SCOPE`.
- Modify `README.md`: add an "Exit codes" table copied from Global Constraints, and one line about
  the Scan issues section.
- Extend `tests/test_cli.py`.

- [ ] **Step 1: Write the failing tests**

```python
def test_exit_0_when_complete(dbx, monkeypatch, tmp_path): ...    # one infra, no errors → 0; JSON scan_complete true
def test_exit_3_when_partial(dbx, monkeypatch, tmp_path): ...     # one infra + one denied compartment → 3; stderr "Scan incomplete: 1 issue(s)"
def test_exit_4_writes_issues_only_report(dbx, monkeypatch, tmp_path): ...  # every compartment 403 → 4; out.json exists, scan_issues non-empty, data empty
def test_exit_0_when_tenancy_is_empty(dbx, monkeypatch, tmp_path): ...  # no resources, no errors → 0, "No database resources found.", no file
def test_region_discovery_failure_is_one_issue(dbx, monkeypatch, tmp_path): ...  # region_subscriptions None, one infra → 3, exactly 1 discovery issue
def test_ocid_lookup_denied_exits_4(dbx, monkeypatch, tmp_path): ...  # --ocid, get_cloud_exadata_infrastructure 404 → 4
def test_name_resolution_denied_exits_1(dbx, monkeypatch, tmp_path): ...  # --compartment some-name, list_compartments 403 → 1
def test_usage_error_still_exits_2(dbx): ...                     # --format foo → 2
```

- [ ] **Step 2: Run.** Expected: the new tests fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `pytest -q` and `python3 scripts/check_secrets.py --all`. Expected: all pass, `check_secrets: OK`.
- [ ] **Step 5: Live validation**

```bash
PY=~/.venvs/ora-multiclouddbreport/bin/python; mkdir -p runs/phase1 && cd runs/phase1
$PY ../../ora-dbxchecker.py --tenancy --profile "$ORA_VALIDATE_PROFILE" --include-metrics --include-costs --format html --output full.html; echo "exit=$?"
$PY ../../ora-dbxchecker.py --compartment ocid1.compartment.oc1..example0001 --profile "$ORA_VALIDATE_PROFILE" --format json --output missing.json; echo "exit=$?"
```
Expected:
- **First command:** exit 0 and "Scan complete", or exit 3 with each issue traced to a real
  permission gap (note which). The section counts match `runs/baseline-2.2/NOTES.md`, and every
  warning in the baseline's `stderr.*.log` now appears as an issue.
- **Second command:** exit 4. `missing.json` has an empty inventory, and its `scan_issues` hold a 4xx
  for `list_compartments` (`discovery`) and one 4xx per service list call on that compartment. The
  status may be 400, 401 or 404, depending on how OCI treats the fake OCID.

- [ ] **Step 6: Commit, review, PR**:
  1. Commit: `feat(issues): exit codes 0/3/4 and scan issues wired through main (D14, D16)`.
  2. Run `/tfg-review`.
  3. Push and open the PR; CI must pass.
