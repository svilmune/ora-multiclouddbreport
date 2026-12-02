# Phase 2: Output parity (JSON, CSV) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** JSON and CSV carry the same data as the other formats: every resource type, metrics, costs
and scan issues, in a stable shape with `schema_version: "3.0"` (roadmap defects D1, D2, D3 for
JSON and CSV), plus the phase 1 follow-ups R8, R9, R16 and R17.

**Architecture:**
- `render_json` writes one object with typed inventory keys, built with `dataclasses.asdict`.
- `render_csv` writes one file of sections, one section per record type. Each section has its own
  header row. A record type's columns come from its dataclass fields, so the header and the rows
  cannot drift apart.
- `main` passes the cost maps and the issue log to both renderers. It passes `None` for the cost
  maps when `--include-costs` is not given, so "not requested" can be told apart from "requested
  and failed".

**Tech Stack:** Python 3.14, the `csv` and `json` stdlib modules, `dataclasses`, pytest. Test
helpers: `tests/sample_model.py`, `tests/fakes.py`, `tests/golden.py`.

**Spec:** `docs/superpowers/plans/2026-11-30-release-3.0-roadmap.md` (phase 2 row, D1–D3).
Follow-up findings: `docs/security/REVIEW-FINDINGS.md` R8, R9, R16, R17.

## Global Constraints

- Keep the invariants in `docs/review/RULES.md`:
  - read-only against OCI;
  - no credentials in output;
  - partial failure is visible;
  - costs, metrics and PDF stay opt-in: no cost or metrics API call without its flag;
  - no customer data in the repo.
- Test fixtures are hand-built:
  - OCIDs look like `ocid1.<type>.oc1.iad.exampleNNNN`;
  - IPs come only from `192.0.2.0/24`, `198.51.100.0/24` and `203.0.113.0/24`;
  - nothing recorded from a tenancy is committed.
- The validation profile is never named in committed files, commit messages or `tasks/`. Use
  `$ORA_VALIDATE_PROFILE`. Live output goes only to `runs/`, which is gitignored.
- Python environment and test command: `~/.venvs/ora-multiclouddbreport/bin/python -m pytest -q`.
- Before every commit, `git diff --cached --summary` must show no `mode change`, because OneDrive
  sets the executable bit.
- The single file `ora-dbxchecker.py` stays.
- Never use `--no-verify`. Commit trailer: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Handler rule, from phase 1, enforced by `tests/test_no_silent_handlers.py`. Every `except` in
  scope around an OCI call must do one of:
  - record the error;
  - re-raise only;
  - `sys.exit(1)` in `main`;
  - carry `# scan-issue: ignore (<reason>)`.
- `issues=None` keeps its phase 1 meaning: the caller did not track issues, so no issues section is
  written, in any format. `main` always passes a log.
- Exact values (copy verbatim):
  - `SCHEMA_VERSION = "3.0"`.
  - Cost status strings: `"not_requested"`, `"included"`, `"partial"`, `"unavailable"`.
  - JSON top-level keys, in this order: `schema_version`, `tool_version`, `tenancy`, `generated`,
    `scan_complete`, `scan_issues`, `costs_status`, `exadata_infrastructures`, `exascale_vaults`,
    `autonomous_vm_clusters`, `autonomous_databases_serverless`, `base_db_systems`, `costs`.
    `scan_complete` and `scan_issues` are present only when `issues` is not `None`.
  - `generated` (JSON, and the CSV `REPORT` row):
    `datetime.now(timezone.utc).isoformat(timespec="seconds")`, for example
    `2026-12-02T10:00:00+00:00`.

## Decisions (owner review)

1. **CSV is one file with one section per record type.**
   - **Layout:**
     - A section is a header row, then its rows, then a blank line.
     - The header row's first cell is `RecordType:<TYPE>` (for example `RecordType:INFRA`),
       followed by the type's columns.
     - A data row's first cell is `<TYPE>`, followed by its values, so a header row and a data row
       have the same length.
     - An empty section is still named by its header.
     - The `# ...` comment lines at the top of the 2.2 file are dropped. They break CSV readers,
       and the `REPORT` section replaces them.
   - **Alternatives considered:**
     - **(a) One file per record type** (`--output` as a prefix or a directory). Each file loads
       straight into pandas or Excel. But it breaks five things that assume one file: the
       single-path `--output` check, the auto-generated filename, the "Report written to:" line,
       stdout output and the README example. It also writes about 25 files per run.
     - **(b) One long table** with a `RecordType` column and a JSON `attrs` cell. The data cell is
       not tabular, so a spreadsheet user cannot filter it.
     - **Sections (chosen):** they keep one file. A spreadsheet user gets readable tables, and a
       script splits on the `RecordType:` header rows or filters by the first cell.
   - **Owner confirms before Task 2:** JSON is the format for programs and CSV the format for
     people and spreadsheets. This is a format 3.x keeps, so the owner confirms it before Task 2
     starts.
2. **Child rows name their parent by OCID, not by display name**, because names repeat across
   compartments and regions.
   - A row with one possible parent kind uses a named column: `infra_id`, `vm_cluster_id`,
     `system_id` or `db_id`.
   - `DB_HOME` and `DATABASE` rows can belong to an Exadata VM cluster, an Exascale VM cluster or a
     Base DB system. They use `parent_type` plus `parent_id` instead.
3. **JSON drops `data`** in favour of typed keys. 3.0 is the compatibility break. Every inventory key
   is present even when it is empty: under `--type exadata`, the other four are `[]`.
4. **Costs have four states** (`costs_status`):
   - not requested;
   - included;
   - partial: some data, and a cost issue was recorded;
   - unavailable: a cost issue was recorded and there is no data.

   **Known gap (R15, phase 3):** `--include-costs` with an unknown tenancy OCID skips the fetch and
   records no issue, so the report says `not_requested`. Once phase 3's R15 fix records an issue
   there, the status becomes `unavailable` with no further change.
5. **The phase 1 follow-ups (Task 3) ride in this phase**, because the register schedules R8, R9,
   R16 and R17 for phase 2. They touch only:
   - tests;
   - one message line;
   - one marker comment.

## Review Focus

- **A type filter** (`--type exadata`): JSON still has all five inventory keys, and CSV still has
  every section header. Pinned in Tasks 1 and 2.
- **No `--include-costs`:**
  - no Usage API call is made (invariant 5);
  - `costs_status` is `"not_requested"`;
  - the cost sections hold only their headers.
  
  Pinned in Tasks 1 and 2 by CLI tests whose usage client fails the test if called.
- **CSV cells holding commas, quotes or newlines** (issue messages, JSON-encoded connection
  strings) survive a `csv.reader` round trip. Pinned in Task 2.
- **Nothing readable (exit 4):** the CSV `REPORT` row has `scan_complete` `False` and the file has
  `ISSUE` rows (pinned in Task 2's CLI test). JSON has `scan_complete: false` and every inventory
  key (pinned in Task 1's update of `test_exit_4_writes_issues_only_report`).
- **Resource costs fail but compartment costs succeed:** `costs_status` is `"partial"` and
  `by_compartment` is kept. Pinned in Task 1 by `test_costs_status` and
  `test_partial_costs_keep_compartment_data`.

---

### Task 1: JSON carries the full model, costs and schema version

**Files:**
- Modify: `ora-dbxchecker.py`:
  - constants near `VERSION`;
  - `render_json` (around line 5068);
  - `main`'s `cost_map` and `resource_cost_map` initialisation (around line 6656) and the json call
    site (around line 6863).
- Modify: `tests/sample_model.py` (Base DB upgrades).
- Modify: `tests/golden.py` (the ISO timestamp pattern), `tests/test_renderers_baseline.py`.
- Modify the goldens:
  - `tests/golden/sample.json`;
  - `tests/golden/sample.txt` and `tests/golden/sample.html`, which only gain the Base DB upgrade
    entries from Step 1.
- Modify: `tests/test_cli.py`. Lines 117, 298 and 336 index `data["data"]` and move to
  `data["exadata_infrastructures"]`.
- Create: `tests/test_json_parity.py`.
- Modify: `README.md`, the `### JSON` section.

**Interfaces:**
- Produces, used by Task 2:
  - `SCHEMA_VERSION: str = "3.0"`.
  - `COSTS_NOT_REQUESTED = "not_requested"`, `COSTS_INCLUDED = "included"`,
    `COSTS_PARTIAL = "partial"`, `COSTS_UNAVAILABLE = "unavailable"`.
  - `_costs_status(cost_map: dict | None, resource_cost_map: dict | None, issues: ScanIssueLog | None) -> str`.
    Reuse the existing `_has_cost_issue(issues)` (`ora-dbxchecker.py:744`): it is true when any
    issue has `service == "costs"`. "Data present" means either map is non-empty. Evaluate the rules
    **in this order**; the first match wins:
    1. cost issue and data present gives partial;
    2. cost issue and no data gives unavailable (including both maps `None`);
    3. both maps `None` gives not requested;
    4. otherwise, included.
  - `_report_generated() -> str`: the ISO string from Global Constraints.
  - `_resource_cost_rows(resource_cost_map: dict | None) -> list[dict]`: one dict per resource,
    sorted by `resource_id`, with keys `resource_id`, `currency`, `daily` and `30d`. `None` gives
    `[]`.
- Shapes, as the cost collectors return them today:
  - `cost_map` is `{compartment_id: [CostEntry, ...]}`.
  - `resource_cost_map` is
    `{resource_id: {"daily": {category: float}, "30d": {category: float}, "currency": str}}`.
  - The categories are the names in `EXADATA_COST_CATEGORIES`: `Infrastructure`, `Storage` and
    `Database/OCPUs`. Every category is present in both windows, with 0.0 when there is no cost.
  - `render_json(infras, exascale_vaults, avm_clusters, adb_serverless, base_systems, output_file, tenancy_name: str = "", issues: ScanIssueLog | None = None, cost_map: dict | None = None, resource_cost_map: dict | None = None)`.
- JSON `costs` value: `{"by_compartment": [asdict(e) for each CostEntry, compartments in map order, entries in list order], "by_resource": _resource_cost_rows(...)}`.
  Both lists are empty when costs were not requested.

- [ ] **Step 1: Complete the sample model.** In `tests/sample_model.py`, give `base` an
  `available_upgrades=[dbx.BaseDBUpgrade(component="GI", os_version="N/A", gi_version="23.4.0.0.0")]`
  and an `upgrade_history=[dbx.BaseDBUpgradeHistory(action="PRECHECK", lifecycle_state="SUCCEEDED", time_started="2025-11-01 01:00", time_ended="2025-11-01 01:20")]`.

- [ ] **Step 2: Write the failing tests** in `tests/test_json_parity.py`:

```python
def test_sample_model_instantiates_every_dataclass(dbx):
    # every @dataclass defined in the script except ScanIssue appears in the sample model or costs
    ...  # collect classes with dataclasses.is_dataclass(obj) and obj.__module__ == dbx.__name__,
         # walk build_sample_model + build_sample_costs instances; assert the set difference is {ScanIssue}

def test_every_dataclass_field_is_in_json(dbx, tmp_path):
    # render_json with the sample model, sample costs and a ScanIssueLog holding one issue;
    # recursive walk: for each dataclass instance in the model, its JSON object's keys ==
    # {f.name for f in dataclasses.fields(type(obj))}, recursing into dataclass and list fields
    ...

def test_json_top_level_shape(dbx, tmp_path):
    data = ...  # rendered as above; the one issue has service="exadata" (not "costs")
    # INFRA_ID, VM1_ID, VM2_ID come from tests/sample_model.py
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

def test_partial_costs_keep_compartment_data(dbx, tmp_path):
    # sample cost_map, resource_cost_map={}, a log holding one issue with service="costs"
    # -> costs_status == "partial", len(by_compartment) == 2, by_resource == []

def test_empty_inventory_keys_present(dbx, tmp_path):
    # render_json([], [], [], [], [], ...) -> every inventory key == [], costs_status "not_requested",
    # costs == {"by_compartment": [], "by_resource": []}

@pytest.mark.parametrize("cost_map,res_map,cost_issue,expected", [
    (None, None, False, "not_requested"),
    ({}, {}, False, "included"),
    ({"c": ["x"]}, {}, True, "partial"),
    ({}, {}, True, "unavailable"),
    (None, None, True, "unavailable"),
])
def test_costs_status(dbx, cost_map, res_map, cost_issue, expected): ...

def test_cli_json_without_costs_flag_makes_no_cost_call(dbx, monkeypatch, tmp_path):
    # run_main(monkeypatch, tmp_path, identity=FakeClient(**IDENTITY), db=one_infra_db(),
    #          usage=FakeClient(request_summarized_usages=<callable that pytest.fail()s>),
    #          args=["--tenancy", "--type", "exadata", "--format", "json", "--output", "out.json"])
    # exit 0; costs_status == "not_requested"
```

  Write the bodies yourself: the comments state what each asserts. Helpers:
  - `run_main`, `IDENTITY`, `one_infra_db` and `denied_tenancy` live in `tests/test_cli.py`. Import
    them from there; if the cross-test import fails, move them to a shared `tests/cli_helpers.py`.
  - `build_sample_model(dbx)`, `build_sample_costs(dbx)` and the `INFRA_ID`, `VM1_ID` and `VM2_ID`
    constants live in `tests/sample_model.py`.
  - `FakeClient`, `ok` and `service_error` live in `tests/fakes.py`.

  Also update `tests/test_cli.py`:
  - move the three `data["data"]` lookups to `data["exadata_infrastructures"]`;
  - in `test_exit_4_writes_issues_only_report`, assert `data["scan_complete"] is False` and that all
    five inventory keys are `[]`.

- [ ] **Step 3: Run the tests to confirm they fail.**
  Run: `~/.venvs/ora-multiclouddbreport/bin/python -m pytest tests/test_json_parity.py -q`
  Expected: FAIL, because the new keys and `_costs_status` are missing. The exception is
  `test_sample_model_instantiates_every_dataclass`, which already passes because of Step 1.

- [ ] **Step 4: Implement:**
  - the constants, `_costs_status`, `_report_generated` and `_resource_cost_rows`, near the
    scan-issue helpers;
  - the new `render_json` with the key order from Global Constraints;
  - in `main`, initialise `cost_map = None` and `resource_cost_map = None`, keeping the type hints
    `dict | None`. Pass `cost_map=` and `resource_cost_map=` to `render_json`. The text, HTML and
    XLSX renderers already accept `None`.
  - Keep `_json_serializer`.

- [ ] **Step 5: Update the golden test and normaliser:**
  - In `tests/golden.py`, add `re.compile(r'("generated": ")\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00')`
    to `_TS_PATTERNS`. Leave the old `"generated"` pattern in place.
  - In `test_normalise_removes_volatile_values`, add
    `normalise('"generated": "2026-12-02T10:00:00+00:00"') == '"generated": "<TS>"'`.
  - In `test_render_matches_golden`, the json branch passes `cost_map`, `resource_cost_map` and
    `issues=dbx.ScanIssueLog()`, and first runs `monkeypatch.setattr(dbx, "VERSION", "0.0.test")`
    (add the `monkeypatch` fixture).
  - Then regenerate the goldens:
    `UPDATE_GOLDEN=1 ~/.venvs/ora-multiclouddbreport/bin/python -m pytest tests/test_renderers_baseline.py -q -k golden`.
    Read each diff and check that it holds only the expected change:
    - `sample.json`: the reshape. That is the new keys, the inventory moved under typed keys, the
      costs block and the Base DB upgrade entries.
    - `sample.txt` and `sample.html`: only the Base DB upgrade entries.
    - `sample.csv`: unchanged, because Task 2 changes CSV.

- [ ] **Step 6: README.** Rewrite `### JSON`:
  - the top-level keys;
  - `schema_version`;
  - the four `costs_status` values;
  - the fact that dedicated ADBs nest under `autonomous_vm_clusters[].containers[].databases[]`;
  - a line that the 2.x `data` key is gone.

- [ ] **Step 7: Run the whole suite.** `~/.venvs/ora-multiclouddbreport/bin/python -m pytest -q`.
  Expected: all pass. `tests/test_render_issues.py` needs no change in this task: its `None` case
  still has no `scan_complete`.

- [ ] **Step 8: Commit.**
  - Stage: `git add ora-dbxchecker.py tests/ README.md`.
  - Check that `git diff --cached --summary` shows no `mode change`.
  - Commit: `git commit -m "feat: JSON carries every resource type, costs and schema_version 3.0 (D1, D3)"`.

---

### Task 2: CSV in typed sections, with costs, metrics and ISSUE rows

**Files:**
- Modify: `ora-dbxchecker.py`:
  - replace `_render_csv_body` (around line 4954);
  - `render_csv`;
  - `print_issue_summary`'s csv branch (around line 724);
  - `main`'s csv call site.
- Modify: `tests/test_renderers_baseline.py` (the csv branch), `tests/golden/sample.csv`,
  `tests/test_cli.py` (the CSV pointer assertions, lines 218–253).
- Create: `tests/test_csv_parity.py`.
- Modify: `README.md`: the `### CSV` section, and the "Exit codes" bullets at lines 105–111 that say
  CSV has no issues.

**Interfaces:**
- Consumes from Task 1: `SCHEMA_VERSION`, `_costs_status`, `_report_generated`,
  `_resource_cost_rows`.
- Produces:
  - `render_csv(infras, exascale_vaults, avm_clusters, adb_serverless, base_systems, output_file, tenancy_name: str = "", issues: ScanIssueLog | None = None, cost_map: dict | None = None, resource_cost_map: dict | None = None)`.
  - `CSV_CHILD_FIELDS: frozenset[str]`: `vm_clusters`, `db_homes`, `databases`, `pdbs`,
    `db_nodes`, `available_updates`, `containers`, `available_patches`, `patch_history`,
    `available_upgrades`, `upgrade_history`, `metrics`, `next_maintenance`, `last_maintenance`,
    `client_subnet`, `backup_subnet`. These fields become rows of their own (or flattened columns),
    never cells.
  - `_csv_columns(cls) -> list[str]`: `[f.name for f in fields(cls) if f.name not in CSV_CHILD_FIELDS]`,
    in declaration order.
  - `_csv_cell(value) -> str`:
    - `None` gives `""`;
    - `dict` or `list` gives `json.dumps(value, sort_keys=True)`;
    - anything else gives `str(value)`, so floats are written unrounded.
  - `CSV_HEADER_PREFIX = "RecordType:"`. A header row's cell 0 is
    `f"{CSV_HEADER_PREFIX}{record_type}"`.
  - `CSV_RECORD_TYPES: list[str]`: the order of the table below.
- A child field that is `None` produces no row. This applies to `next_maintenance`,
  `last_maintenance` and `metrics`. The subnet fields are never `None`, because they default to
  `SubnetInfo()`.
- `CSV_CHILD_FIELDS` is one set of names for every class. That is safe because no class uses one
  of those names for a plain value. `test_every_dataclass_field_has_a_column` would not catch it if
  one did. `test_every_dataclass_field_is_in_json` in Task 1 still covers JSON.

**Record types.** Columns are the parent columns, then the class columns, then any extras.

| RecordType | Parent columns | Class columns | Extra columns |
|---|---|---|---|
| `REPORT` | — | — | `schema_version`, `tool_version`, `tenancy`, `generated`, `scan_complete`, `costs_status` |
| `INFRA` | — | `ExadataInfrastructure` | — |
| `MAINTENANCE` | `infra_id`, `window` (`NEXT`/`LAST`) | `MaintenanceInfo` | — |
| `CAPACITY` | `infra_id` | — | the keys of `_capacity_summary(ExadataInfrastructure())` in order; numeric values through `_fmt_num` as 2.2 does |
| `VM_CLUSTER` | `infra_id` | `VMCluster` | `client_subnet_name`, `client_subnet_cidr_block`, `backup_subnet_name`, `backup_subnet_cidr_block` |
| `VM_UPDATE` | `vm_cluster_id` | `VMClusterUpdate` | — |
| `DB_NODE` | `vm_cluster_id` | `DBNode` | — |
| `EXASCALE_VAULT` | — | `ExascaleStorageVault` | — |
| `EXASCALE_VM_CLUSTER` | — | `ExascaleVmCluster` | — |
| `AVM_CLUSTER` | — | `CloudAutonomousVmCluster` | — |
| `ACD` | — | `AutonomousContainerDB` | — |
| `ADB` | — | `AutonomousDB` | — |
| `BASEDB_SYSTEM` | — | `BaseDBSystem` | — |
| `BASEDB_NODE` | `system_id` | `DBNodeInfo` | — |
| `BASEDB_PATCH` | `system_id` | `BaseDBPatch` | — |
| `BASEDB_PATCH_HISTORY` | `system_id` | `BaseDBPatchHistory` | — |
| `BASEDB_UPGRADE` | `system_id` | `BaseDBUpgrade` | — |
| `BASEDB_UPGRADE_HISTORY` | `system_id` | `BaseDBUpgradeHistory` | — |
| `DB_HOME` | `parent_type`, `parent_id` | `DBHome` | — |
| `DATABASE` | `parent_type`, `parent_id`, `db_home_name` | `Database` | — |
| `PDB` | `db_id` | `PDB` | — |
| `METRICS` | `resource_type`, `resource_id`, `resource_name` | `ResourceMetrics` | — |
| `COST` | — | `CostEntry` | — |
| `RESOURCE_COST` | — | — | `resource_id`, `window` (`daily`, then `30d`), `category` (in `EXADATA_COST_CATEGORIES` order), `amount`, `currency` |
| `ISSUE` | — | `ScanIssue` | — |

Notes on the table:
- `parent_type` is one of `VM_CLUSTER`, `EXASCALE_VM_CLUSTER` or `BASEDB_SYSTEM`. `parent_id` is
  that parent's `vm_cluster_id` or `system_id`.
- `PDB.db_id` is the parent's `Database.db_id`.
- Dedicated ADBs are `ADB` rows, not `DATABASE` rows. Each one carries `container_id`, which points
  to an `ACD` row; the `ACD` row's `avm_cluster_id` points to an `AVM_CLUSTER` row.
- `RESOURCE_COST` has one row per resource, window and category, zeros included. For the sample
  model that is 2 resources × 2 windows × 3 categories = 12 rows.
- `METRICS` `resource_type` is one of `VM_CLUSTER`, `ADB` or `BASEDB_SYSTEM`, with one row for each
  resource whose `metrics` is not `None`.
- `ADB` holds serverless databases first, then dedicated ones in AVM cluster, ACD order.
- Every section is written, header included, even when it has no rows. The exception is `ISSUE`,
  which is written only when `issues` is not `None`.
- Rows within a section follow model order.
- The writer is `csv.writer(fh, quoting=csv.QUOTE_ALL)`.

- [ ] **Step 1: Write the failing tests** in `tests/test_csv_parity.py`. Use a helper that parses
  the file into `{record_type: (header, rows)}`. A row whose first cell starts with `RecordType:`
  starts a section named by the rest of that cell; blank rows end it. The expected counts below
  come from `tests/sample_model.py`:
  - 2 VM clusters with 2 nodes each;
  - 4 DB homes (2 Exadata, 1 Exascale, 1 Base DB);
  - 6 databases with 2 PDBs each;
  - metrics on VM cluster 2, the serverless ADB and the Base DB system.

```python
def test_every_section_present_in_order(dbx, tmp_path):
    # sample model + costs + ScanIssueLog with one issue -> section names == dbx.CSV_RECORD_TYPES

def test_header_length_equals_row_length(dbx, tmp_path):
    # for every section: all(len(r) == len(header) for r in rows)

def test_every_dataclass_field_has_a_column(dbx, tmp_path):
    # for each (record type, class) pair of the table: set(_csv_columns(cls)) <= set(header)

def test_row_counts_match_sample_model(dbx, tmp_path):
    # INFRA 1, MAINTENANCE 2, CAPACITY 1, VM_CLUSTER 2, VM_UPDATE 2, DB_NODE 4, EXASCALE_VAULT 1,
    # EXASCALE_VM_CLUSTER 1, AVM_CLUSTER 1, ACD 1, ADB 2, BASEDB_SYSTEM 1, BASEDB_NODE 1,
    # BASEDB_PATCH 1, BASEDB_PATCH_HISTORY 1, BASEDB_UPGRADE 1, BASEDB_UPGRADE_HISTORY 1,
    # DB_HOME 4, DATABASE 6, PDB 12, METRICS 3, COST 2, RESOURCE_COST 12, ISSUE 1, REPORT 1

def test_children_reference_parent_ocids(dbx, tmp_path):
    # every VM_CLUSTER infra_id is an INFRA infra_id; every PDB db_id is a DATABASE db_id;
    # DATABASE rows under the Exascale cluster have parent_type EXASCALE_VM_CLUSTER

def test_awkward_cells_round_trip(dbx, tmp_path):
    # an issue whose message is 'a, "b"\nc' parses back equal; DATABASE connection_strings
    # cell json.loads back to the sample dict

def test_empty_inventory_writes_every_header(dbx, tmp_path):
    # render_csv([], [], [], [], [], ...) with issues=None, no costs -> every section except ISSUE,
    # each with zero rows; REPORT costs_status == "not_requested", scan_complete == ""

def test_cli_csv_exit_4_has_issue_rows_and_no_cost_call(dbx, monkeypatch, tmp_path):
    # denied tenancy (test_cli.denied_tenancy), --format csv --output out.csv, usage client that
    # pytest.fail()s if called -> exit 4; REPORT scan_complete == "False"; ISSUE rows == issue count
```

  `scan_complete` cell: `"True"` or `"False"` when `issues` is not `None`, and `""` when it is
  `None`.

- [ ] **Step 2: Run the tests to confirm they fail.**
  Run: `~/.venvs/ora-multiclouddbreport/bin/python -m pytest tests/test_csv_parity.py -q`
  Expected: FAIL, with `AttributeError: CSV_RECORD_TYPES` or wrong sections.

- [ ] **Step 3: Implement:**
  - `CSV_CHILD_FIELDS`, `_csv_columns`, `_csv_cell` and `CSV_RECORD_TYPES`.
  - A new `_render_csv_body(fh, infras, exascale_vaults, avm_clusters, adb_serverless, base_systems, tenancy_name, issues, cost_map, resource_cost_map)`.
    Build the rows for each type first, then write the sections in `CSV_RECORD_TYPES` order.
  - Change the `render_csv` signature as in Interfaces.
  - In `main`, pass `issues=`, `cost_map=` and `resource_cost_map=`.
- [ ] **Step 4: Change the issue-summary pointer.**
  - In `print_issue_summary`, the csv branch becomes `where = f"See the ISSUE rows in {output_file or 'the output above'}."`.
  - In `tests/test_cli.py`, the CSV tests (`test_csv_run_prints_summary_and_csv_pointer`,
    `test_quiet_csv_still_prints_issue_summary`) assert the new text, and rename the first to
    `test_csv_run_prints_summary_and_issue_rows_pointer`.

- [ ] **Step 5: Regenerate the CSV golden:**
  - In `test_render_matches_golden`, the csv branch passes the cost maps and
    `issues=dbx.ScanIssueLog()`, and sets `VERSION` as in Task 1.
  - Run `UPDATE_GOLDEN=1 ~/.venvs/ora-multiclouddbreport/bin/python -m pytest tests/test_renderers_baseline.py -q -k csv`.
  - Read the diff of `tests/golden/sample.csv`. Every section is present, and the `generated` cell
    shows `<TS>`. To get `<TS>` there, add a pattern for the quoted ISO value to `_TS_PATTERNS`:
    `re.compile(r'(")\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00')`.
  - Add a matching assertion to `test_normalise_removes_volatile_values`.

- [ ] **Step 6: README.**
  - Replace the `### CSV` table with the record-type table above (type, then one line of content).
    Describe the section layout and the parent-OCID columns.
  - Rewrite lines 105–111 so CSV is listed with `ISSUE` rows, and drop "(except CSV, see above)".

- [ ] **Step 7: Run the whole suite.** `~/.venvs/ora-multiclouddbreport/bin/python -m pytest -q`.
  Expected: all pass.

- [ ] **Step 8: Commit.**
  - Stage: `git add ora-dbxchecker.py tests/ README.md`.
  - Check that `git diff --cached --summary` shows no `mode change`.
  - Commit: `git commit -m "feat: CSV in typed sections with every resource type, costs, metrics and ISSUE rows (D2, D3)"`.

---

### Task 3: Phase 1 follow-ups (R16, R17, R8, R9)

**Files:**
- Modify: `ora-dbxchecker.py`:
  - `main`'s cost boundary (R16);
  - the `except` in `collect_metrics._query` (a marker, R9).
- Modify: `tests/fakes.py`, `tests/test_scan_issues.py`, `tests/test_no_silent_handlers.py`,
  `tests/test_collect_issues.py`, `tests/test_cli.py`, `tests/test_render_issues.py`.
- Modify: `docs/security/REVIEW-FINDINGS.md`: set R8, R9, R16 and R17 to
  `Fixed in 3.0.dev0 (<commit>)`. Fill in the commit after it is made, in an amend-free second
  commit.

**Interfaces:**
- Consumes `run_main` and `denied_tenancy` from `tests/test_cli.py`.
- Consumes `FakeClient`, `raises`, `ok`, `service_error`, `read_timeout` and `Model` from the
  existing tests.

- [ ] **Step 1: R16, test first.** In `tests/test_cli.py`, add
  `test_cost_boundary_prints_trimmed_message`:
  - Call `run_main(..., identity=FakeClient(**IDENTITY), db=one_infra_db(), usage=FakeClient(request_summarized_usages=<callable raising RuntimeError("x" * 400)>), args=["--tenancy", "--type", "exadata", "--include-costs", "--format", "json", "--output", "out.json"])`.
  - Rich wraps stderr at the console width, so compare against
    `flat = "".join(result.stderr.split())`.
  - Assert the exit code is 3.
  - Assert `"Costdataunavailable:RuntimeError:" in flat`.
  - Assert `"x" * 301 not in flat`.
  
  Run it: FAIL. The current code prints the raw message, without the type. Then, in `main`, print
  `f"[yellow]Warning:[/yellow] Cost data unavailable: {escape(_issue_message(e))}"`, using
  `from rich.markup import escape`: exception text must not be read as markup. Run it: PASS.
- [ ] **Step 2: R17, the five untested paths.** Each is a behaviour test that should pass on the
  current code; if one fails, that is a real bug, so report it.
  - `test_cli.py::test_exit_4_text_report_goes_to_stdout`:
    - `ident, db = denied_tenancy(2)`;
    - `args=["--tenancy", "--type", "exadata", "--format", "text"]`, with no `--output`;
    - exit 4, and `result.stdout` holds `Scan issues`.
  - `test_render_issues.py::test_empty_log_pdf_says_complete`: darwin only, with the same skip as
    `test_issues_shown`. `render_pdf` with `ScanIssueLog()`. The outline holds `Scan issues`.
  - `test_collect_issues.py::test_vm_cluster_future_failure_is_recorded_and_infra_kept`:
    - monkeypatch the collector's `_collect_vm_cluster` to raise `RuntimeError("boom")` for one of
      two VMs;
    - one cluster is kept;
    - one issue, with operation `collect_vm_cluster`, status `error`, and the failing VM's OCID as
      scope.
  - `test_collect_issues.py::test_second_cost_query_failure_returns_empty_and_records_once`:
    parametrize over `collect_costs` and `collect_resource_costs`. The first
    `request_summarized_usages` call returns `ok(SimpleNamespace(items=[]))` and the second raises
    `service_error(403)`. The result is `{}`, with exactly one issue.
  - `test_collect_issues.py::test_legacy_shape_unfiltered_retry_denied_is_recorded_once`:
    - the filtered list returns `ok([])` and the unfiltered list raises `service_error(403)`;
    - `vm_clusters == []` and `notes == ""`;
    - one issue, with operation `list_cloud_vm_clusters`.
- [ ] **Step 3: R8, the test tidy-ups:**
  - `test_fake_client_behaviour`: import `FakeClient` and `ok` at module level, and expect
    `pytest.raises(oci.exceptions.ServiceError)`.
  - `FakeClient._wrap` takes the method name. A missing key raises
    `KeyError(f"FakeClient.{name}: no response for {key!r}")`. Add an assertion for that message.
  - Add `test_message_trimmed_for_non_service_error`: `_issue_message(RuntimeError("x" * 400))`
    has a length of at most 300 and starts with `RuntimeError: `.
  - Replace `test_log_is_thread_safe`:
    - wrap `log._lock` in a counting context manager (the lock's attribute name as it is in
      `ScanIssueLog`);
    - assert that `record`, `items` and `summary` each enter it.
    
    Keep the 8-thread count assertion as a second check.
- [ ] **Step 4: R9, the gate.**
  - In `tests/test_no_silent_handlers.py`, `_records` accepts only a top-level statement of the
    handler body: an `ast.Expr` whose value is a `.record(...)` call. Update the module docstring
    to say so.
  - In `test_checker_accepts_each_allowed_form_and_flags_the_rest`, add a handler whose `record`
    sits inside an `if`. It is flagged. Update the expected offender list and line numbers.
  - Run the gate. It now flags `collect_metrics._query`, which records only the first failure per
    resource. Add `# scan-issue: ignore (records the first failure per resource; repeats are the same failure)`
    to that `except` line. The `_collect_db_homes_for` handler already carries a marker.
  - In `tests/test_collect_issues.py`, replace `test_basedb_unsupported_400_is_not_an_issue` and
    `test_basedb_denied_patches_recorded` with one test parametrized over the five operations
    (`list_db_nodes`, `list_db_system_patches`, `list_db_system_patch_history_entries`,
    `list_db_system_upgrades`, `list_db_system_upgrade_history_entries`) and three errors:
    - 400 gives no issue;
    - 403 gives one issue with that operation;
    - `read_timeout()` gives one issue with status `timeout`.
    
    Reuse those tests' setup.
- [ ] **Step 5: Run the whole suite.** `~/.venvs/ora-multiclouddbreport/bin/python -m pytest -q`.
  Expected: all pass. Also run
  `~/.venvs/ora-multiclouddbreport/bin/ruff check --select E9,F63,F7,F82 ora-dbxchecker.py tests`.
- [ ] **Step 6: Commit,** then update the register in a second commit:
  - `git add ora-dbxchecker.py tests/`, then check that `git diff --cached --summary` shows no
    `mode change`.
  - `git commit -m "fix: trim cost-boundary message (R16); test untested paths (R17); test tidy-ups (R8); tighten handler gate (R9)"`
  - Put that commit's short hash into the four register rows.
  - `git add docs/security/REVIEW-FINDINGS.md && git commit -m "docs: mark R8, R9, R16, R17 fixed"`

---

### Task 4: Live validation and records (controller, not dispatched)

- [ ] Run, writing only to `runs/phase2/`:
  - `--format json` and `--format csv` on the validation tenancy (`--profile "$ORA_VALIDATE_PROFILE"`);
  - `--format json --include-costs --include-metrics`;
  - `--compartment ocid1.compartment.oc1..example0001 --format csv` (exit 4).
- [ ] Check by structure, not values:
  - the JSON lists the Exascale vault under `exascale_vaults` and the ADB under
    `autonomous_databases_serverless`;
  - `costs_status` is `included` or `partial`, with each issue explained;
  - every CSV section's header length equals its row length;
  - the exit-4 CSV has `ISSUE` rows.
- [ ] Tick phase 2 in `tasks/todo.md`, and add a review line under `## Review`.
- [ ] Run `/tfg-review`, then push and open a PR, with the owner's consent.
