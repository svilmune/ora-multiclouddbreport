# Oracle Multi-Cloud DB Report

OCI database infrastructure scanner that queries Oracle Cloud Infrastructure for details across all major database service types: Exadata Cloud Service, Exascale, Autonomous Database (dedicated and serverless), and Base Database systems.

Supports tenancy-wide discovery, compartment subtree scans (by OCID or name), or single infrastructure lookup. Filter by region and database service type. Output in text (Rich), HTML, CSV, JSON, or Excel (XLSX).

## Features

- **Multi-service support** — Exadata Cloud Service, Exascale storage vaults, Autonomous Database (dedicated + serverless), and Base Database systems in a single scan
- **Tenancy-wide discovery** — automatically finds all resources across all subscribed regions and compartments
- **Type filtering** — limit collection to a specific database service type (`--type exadata|exascale|adb|basedb|all`)
- **Region filtering** — restrict scan to a single OCI region (`--region`)
- **Compartment name resolution** — `--compartment` accepts either an OCID or a compartment name (auto-resolves, fails if ambiguous)
- **Capacity reporting** — total, used, and available CPU, memory, local storage, and ASM per infrastructure
- **Maintenance tracking** — next/last maintenance windows with target versions and patching mode
- **Infrastructure update detection** — flags available DB server and storage server updates
- **VM Cluster details** — networking (SCAN, subnets, NSGs), GI version, licensing, storage allocation, cloud provider, TDE key store type
- **VM Cluster available updates** — lists pending OS updates, GI patches, and GI upgrades per cluster
- **Exascale storage** — vault capacity (total/free GB), VM cluster count
- **Autonomous Database** — Cloud AVM Clusters, Container DBs, and ADB instances with compute model (OCPU/ECPU), auto-scaling, Data Safe status, private endpoint, and connection strings
- **Base Database systems** — patch/upgrade availability and history, custom maintenance windows, DB node inventory
- **DB Node inventory** — hostname, IPs, fault domain, per-node CPU/memory/storage
- **Data Guard tracking** — role, protection mode, transport type, apply lag
- **Database & PDB details** — lifecycle state, character set, encryption type, backup config, connection strings
- **7-day usage metrics** *(optional, `--include-metrics`)* — avg/peak CPU, memory, and storage utilisation for VM Clusters, ADB, and Base DB Systems via OCI Monitoring; adds a Metrics sheet in XLSX and highlighted panels in text/HTML
- **Multi-format output** — text (ANSI/Rich), self-contained HTML, CSV, JSON, Excel workbook (XLSX), PDF
- **Auto-named output files** — non-text formats auto-generate filenames when `--output` is omitted
- **Parallel collection** — threaded API calls (8 workers) with progress display
- **Flexible authentication** — OCI config file, instance principal, or resource principal

## Prerequisites

### Python dependencies

```sh
pip install -r requirements.txt
```

Requires `oci`, `click`, `rich`, `openpyxl`, and `fpdf2` (for PDF output).

### OCI configuration

A valid OCI config file (`~/.oci/config`) with at least one profile, or instance/resource principal access when running on OCI compute.

### IAM permissions

The authenticated principal needs read access to:

- `cloud-exadata-infrastructures` — infrastructure details and maintenance
- `cloud-vm-clusters` — VM cluster details and available updates
- `db-nodes`, `db-servers` — node inventory
- `db-homes`, `databases`, `pluggable-databases` — database details
- `vnics`, `subnets`, `private-ips`, `network-security-groups` — networking
- `compartments` — tenancy/subtree discovery
- `maintenance-runs` — maintenance schedule
- `autonomous-databases`, `autonomous-container-databases`, `cloud-autonomous-vm-clusters` — ADB resources
- `db-systems` — Base Database systems
- `subscriptions`, `dns-zones` — region discovery and networking

**Additional permission required for `--include-metrics`:**

- `metrics` (read) — OCI Monitoring data for CPU, memory, and storage utilisation

```
Allow group <group> to read metrics in tenancy
```

Memory metrics for VM Clusters (`MemoryUtilization`) require Oracle Database Management to be enabled on the cluster. If not available the field is shown as N/A with no error.

**Additional permission required for `--include-costs`:**

- `usage-reports` (read) — OCI Usage API for daily and 30-day cost/billing data per SKU

```
Allow group <group> to read usage-reports in tenancy
```

## Usage

```
python ora-dbxchecker.py [OPTIONS]
```

### Scan modes

| Mode | Flag | Description |
|------|------|-------------|
| Single infrastructure | `--ocid OCID` | Query one Exadata infrastructure by OCID |
| Compartment subtree | `--compartment OCID\|NAME` | Scan all resources under a compartment (OCID or name) |
| Tenancy-wide | `--tenancy` | Scan entire tenancy across all subscribed regions (default when no other scope is given) |

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Complete |
| 1 | Error |
| 2 | click usage error |
| 3 | Partial: issues and at least one resource |
| 4 | Nothing readable: issues and zero resources |

The report lists the OCI calls that failed (denied, missing or timed-out), or says "Scan complete: no access or API errors." when none did:

- text, HTML and PDF: a **Scan issues** section, shown first;
- JSON: the `scan_complete` and `scan_issues` keys;
- XLSX: a `Scan Issues` sheet;
- CSV: `ISSUE` rows, and `scan_complete` in the `REPORT` row.

When issues exist, a grouped summary (at most 10 rows) is also printed to stderr, even with `--quiet`.

On exit 4 the requested report is still written, holding the scan issues and an empty inventory. A scan that finds no resources and has no issues exits 0 without writing a report ("No database resources found.").

### Options

| Option | Description |
|--------|-------------|
| `--ocid TEXT` | Exadata Infrastructure OCID to scan |
| `--compartment TEXT` | Root compartment OCID or name for subtree scan |
| `--tenancy` | Scan entire tenancy |
| `--type [all\|exadata\|exascale\|adb\|basedb]` | Limit to a specific database service type (default: `all`) |
| `--region TEXT` | Limit scan to a specific OCI region name (default: all subscribed regions) |
| `--format [text\|html\|csv\|json\|xlsx\|pdf]` | Output format (default: `text`) |
| `--theme [light\|dark]` | HTML report colour theme (default: `light`). Use `--theme dark` for the dark operations-dashboard look |
| `--output PATH` | Write output to file; relative paths only. Auto-generated for html/csv/json/xlsx/pdf if omitted |
| `--nodbinfo` | Skip DB Home, Database, and PDB collection |
| `--include-metrics` | Fetch 7-day avg/peak CPU, Memory, and Storage metrics from OCI Monitoring. Adds a Metrics sheet to XLSX and highlighted panels to text/HTML output. Requires `read metrics` IAM permission. Slower — one API call per metric per resource. |
| `--include-costs` | Fetch daily and 30-day billing cost per DB SKU from OCI Usage API. Adds a Cost Summary section to text/HTML output (grouped by compartment, with infrastructure membership) a Costs sheet to XLSX, the `costs` block to JSON and `COST`/`RESOURCE_COST` rows to CSV. Requires `read usage-reports` IAM permission. |
| `--show-terminated` | Include TERMINATED resources in output (default: TERMINATED resources are hidden) |
| `--profile TEXT` | OCI config profile name (default: `DEFAULT`) |
| `--auth [config\|instance_principal\|resource_principal]` | Authentication method (default: `config`) |
| `--quiet` | Suppress progress and status messages |
| `--debug` | Enable debug logging |
| `-h, --help` | Show help and exit |

### Examples

```sh
# Scan a single Exadata infrastructure (text output to terminal)
python ora-dbxchecker.py --ocid ocid1.cloudexadatainfrastructure.oc1...

# Scan entire tenancy, HTML report — light theme (default, auto-named file)
python ora-dbxchecker.py --tenancy --format html

# HTML report with dark theme
python ora-dbxchecker.py --tenancy --format html --theme dark

# Scan compartment subtree by name, Excel report
python ora-dbxchecker.py --compartment "Prod Databases" --format xlsx

# Scan compartment subtree by OCID, CSV export to specific file
python ora-dbxchecker.py --compartment ocid1.compartment.oc1... --format csv --output report.csv

# Autonomous Databases only, across entire tenancy, JSON output
python ora-dbxchecker.py --tenancy --type adb --format json

# Base Database systems in a specific region only
python ora-dbxchecker.py --tenancy --type basedb --region eu-frankfurt-1

# Include 7-day CPU/Memory/Storage usage metrics, HTML report
python ora-dbxchecker.py --tenancy --include-metrics --format html

# Include daily and 30-day billing costs per SKU (Cost Summary section)
python ora-dbxchecker.py --tenancy --include-costs --format html

# Combine usage metrics and cost data in one XLSX report
python ora-dbxchecker.py --tenancy --include-metrics --include-costs --format xlsx

# Metrics for Exadata VM Clusters only, Excel output
python ora-dbxchecker.py --tenancy --type exadata --include-metrics --format xlsx

# Exadata only, skip database details (faster), named profile
python ora-dbxchecker.py --tenancy --type exadata --nodbinfo --profile PROD --format xlsx

# Instance principal auth (from OCI compute), full tenancy HTML report
python ora-dbxchecker.py --tenancy --auth instance_principal --format html

# Full tenancy PDF report (auto-named file)
python ora-dbxchecker.py --tenancy --format pdf

# PDF report to a specific file
python ora-dbxchecker.py --tenancy --format pdf --output report.pdf
```

## Output formats

### Text (default)

Rich terminal output with colored panels, tables, and tree views. Covers infrastructure and capacity summaries, VM cluster details, DB node tables, and database trees with connection strings. State values are color-coded: green (available/healthy), red (stopped/failed/terminated), yellow (transitional).

### HTML

Self-contained HTML file with embedded CSS, Syne/IBM Plex fonts, and a modern colour-blind-friendly palette. Includes a live filter/search bar, collapsible sections with animated open/close, a sticky navigation bar with active-section highlighting, colour-coded state badges, connection strings with copy buttons, tool configuration URLs, update availability, and a summary table for multi-infrastructure scans.

Two colour themes are available via `--theme`:

| Theme | Description |
|-------|-------------|
| `light` *(default)* | Clean white/slate background with blue accents — suited for sharing and printing |
| `dark` | Deep navy operations-dashboard look with electric cyan accents and a subtle grid texture |

### PDF

A4 portrait PDF report matching the HTML colour palette. Includes a branded page header and footer (report title, tenancy name, version, and page number on every page), a cover page with resource summary, and the full report content structured as key-value property tables and multi-column data tables. State indicators are colour-coded (teal/orange/amber). Requires `fpdf2` (`pip install fpdf2`).

### CSV

Typed sections, one per record type, in a fixed order. Every section is written even when it has no rows. A section is a header row followed by its data rows. A blank row separates one section from the next; there is no blank row after the last section. The header's first cell is `RecordType:<TYPE>`, followed by the column names. Every data row starts with its record type, so the header and its rows have the same length. Cells are all quoted; `None` is an empty cell, dicts and lists are JSON, and numbers are unrounded. `CAPACITY` cells are display-formatted like the other reports (rounded, `N/A` for unknown values). To stop spreadsheets evaluating OCI text as a formula, a cell that starts with `=`, `+`, `@`, a tab or a carriage return, or with `-` and is not a number, gets a leading `'` (for example a time zone `+05:30` is written `'+05:30`); strip it when reading the CSV programmatically, or use the JSON, which keeps raw values. Child rows carry the OCID of their parent in the leading columns, so sections can be joined.

| RecordType | Content |
|------------|---------|
| `REPORT` | One row: `schema_version`, `tool_version`, `tenancy`, `generated`, `scan_complete` (empty without a scan issue log), `costs_status` |
| `INFRA` | Exadata infrastructure details |
| `MAINTENANCE` | Next and last maintenance, per `infra_id` (`window` is `NEXT` or `LAST`) |
| `CAPACITY` | CPU, memory and storage capacity (total/used/available), per `infra_id` |
| `VM_CLUSTER` | VM clusters per `infra_id`, with the client and backup subnet name and CIDR |
| `VM_UPDATE` | Available OS/GI updates, per `vm_cluster_id` |
| `DB_NODE` | DB nodes, per `vm_cluster_id` |
| `EXASCALE_VAULT` | Exascale storage vaults |
| `EXASCALE_VM_CLUSTER` | Exascale VM clusters |
| `AVM_CLUSTER` | Autonomous VM clusters |
| `ACD` | Autonomous Container Databases (`avm_cluster_id` points to `AVM_CLUSTER`) |
| `ADB` | Autonomous databases: serverless first, then dedicated (`container_id` points to `ACD`) |
| `BASEDB_SYSTEM` | Base Database systems |
| `BASEDB_NODE` | Base DB nodes, per `system_id` |
| `BASEDB_PATCH` | Available Base DB patches, per `system_id` |
| `BASEDB_PATCH_HISTORY` | Base DB patch history, per `system_id` |
| `BASEDB_UPGRADE` | Available Base DB upgrades, per `system_id` |
| `BASEDB_UPGRADE_HISTORY` | Base DB upgrade history, per `system_id` |
| `DB_HOME` | DB homes; `parent_type` is `VM_CLUSTER`, `EXASCALE_VM_CLUSTER` or `BASEDB_SYSTEM`, and `parent_id` its OCID |
| `DATABASE` | Databases, with `parent_type`, `parent_id`, `db_home_name` and connection strings (JSON) |
| `PDB` | Pluggable databases, per `db_id` |
| `METRICS` | 7-day CPU/memory/storage metrics (`resource_type` is `VM_CLUSTER`, `ADB` or `BASEDB_SYSTEM`) |
| `COST` | Cost per SKU and compartment (with `--include-costs`) |
| `RESOURCE_COST` | Cost per resource, window (`daily`, `30d`) and category (with `--include-costs`) |
| `ISSUE` | Scan issues; written only when a scan ran |

### JSON

Full data model serialized via `dataclasses.asdict()`, one top-level key per resource type. Datetimes are rendered as ISO strings. Suitable for programmatic consumption and further processing.

Top-level keys, in this order:

| Key | Content |
|-----|---------|
| `schema_version` | Version of this JSON layout (`"3.0"`) |
| `tool_version` | Version of the tool that wrote the report |
| `tenancy` | Tenancy name, or `null` |
| `generated` | UTC timestamp, for example `2026-12-02T10:00:00+00:00` |
| `scan_complete` | `true` when no OCI call failed (only when scan issues are tracked) |
| `scan_issues` | The failed OCI calls (only when scan issues are tracked) |
| `costs_status` | Whether cost data is in the report; see below |
| `exadata_infrastructures` | Exadata infrastructures, with VM clusters, databases and metrics nested |
| `exascale_vaults` | Exascale storage vaults and their VM clusters |
| `autonomous_vm_clusters` | Cloud Autonomous VM clusters |
| `autonomous_databases_serverless` | Serverless Autonomous Databases |
| `base_db_systems` | Base Database systems, including upgrades and patches |
| `costs` | `{"by_compartment": [...], "by_resource": [...]}`; both lists are empty unless costs were collected |

Dedicated Autonomous Databases are nested under `autonomous_vm_clusters[].containers[].databases[]`, not listed at the top level.

`costs_status` is one of:

- `not_requested`: `--include-costs` was not passed. In this release it is also reported when `--include-costs` could not run because the tenancy OCID is unknown (a warning is printed on stderr).
- `included`: `--include-costs` ran and no cost call failed; the cost lists may be empty.
- `partial`: some cost data was collected, but a cost call failed (see `scan_issues`).
- `unavailable`: a cost call failed and no cost data was collected.

The 2.x `data` key is gone: use `exadata_infrastructures`. Consumers should check `schema_version`.

### XLSX (Excel)

Multi-sheet Excel workbook with auto-filters, bold headers, and color-coded state cells. Sheets are created conditionally based on which resource types are found:

| Sheet | Content |
|-------|---------|
| Infrastructure | Exadata infrastructure and capacity |
| VM Clusters | VM cluster details and available updates |
| DB Details | DB homes, databases, and PDBs |
| Exascale | Exascale storage vaults and VM clusters |
| Autonomous DB | Cloud AVM Clusters, Container DBs, and ADB instances |
| Base Database | Base DB systems with patch/upgrade status |
| Base DB Nodes | Node details for Base Database systems |
| Base DB Patches | Available patches and upgrade history |
| Metrics *(with `--include-metrics`)* | Region, resource type/name, compartment, avg/peak CPU %, avg/peak Memory %, avg Storage %, peak Storage GB — one row per VM Cluster, ADB, or Base DB System |
| Costs *(with `--include-costs`)* | Compartment, infrastructure names (comma-separated), service, SKU part number, SKU name, daily cost, 30-day cost — one row per SKU per compartment |

## Usage metrics (`--include-metrics`)

When `--include-metrics` is passed the tool queries OCI Monitoring for the last 7 days of usage data (1-hour resolution) for every VM Cluster, ADB, and Base DB System collected.

| Metric | VM Cluster | ADB | Base DB |
|--------|-----------|-----|---------|
| Avg CPU % | ✓ | ✓ | ✓ |
| Peak CPU % | ✓ | ✓ | ✓ |
| Avg Memory % | ✓ *(requires DB Mgmt)* | — | — |
| Peak Memory % | ✓ *(requires DB Mgmt)* | — | — |
| Avg Storage % | ✓ | ✓ | ✓ |
| Peak Storage GB | ✓ | ✓ | ✓ |

**Notes:**
- Memory metrics for VM Clusters use the `oracle_oci_database_cluster` namespace, which requires Oracle Database Management to be enabled on the cluster. Fields show N/A when not available.
- CPU and storage use the `oci_database` namespace (VM Clusters, Base DB) or `oci_autonomous_database` (ADB).
- The flag adds latency proportional to the number of resources found (several API calls per resource).
- Requires `Allow group <group> to read metrics in tenancy` or an equivalent compartment-scoped policy.

## Development

Create the virtual environment and install the dev dependencies (Python 3.14):

```bash
/opt/homebrew/bin/python3.14 -m venv ~/.venvs/ora-multiclouddbreport
~/.venvs/ora-multiclouddbreport/bin/python -m pip install -q -r requirements-dev.txt
```

Run the tests:

```bash
~/.venvs/ora-multiclouddbreport/bin/python -m pytest -q
```

Regenerate the golden files after an intentional renderer change, and review the golden diff before committing:

```bash
UPDATE_GOLDEN=1 ~/.venvs/ora-multiclouddbreport/bin/python -m pytest -q tests/test_renderers_baseline.py
git diff tests/golden
```

Per-clone setup (enables the pre-commit secret scan and ignores file-mode noise on OneDrive):

```bash
git config core.hooksPath .githooks
git config core.fileMode false
```

## License

This project is licensed under the MIT License.
