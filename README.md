# Exadata Cloud Deployment Report

OCI Exadata infrastructure scanner that queries Oracle Cloud Infrastructure for Exadata Cloud Service details including infrastructure capacity, VM Clusters, DB Nodes, DB Homes, Databases, and Pluggable Databases.

Supports tenancy-wide discovery, compartment subtree scans, or single infrastructure lookup. Output in text (Rich), HTML, CSV, or JSON.

## Features

- **Tenancy-wide discovery** — automatically finds all Exadata infrastructures across compartments
- **Capacity reporting** — shows total, used, and available CPU, memory, local storage, and ASM
- **Maintenance tracking** — next/last maintenance windows with target versions
- **Infrastructure update detection** — flags available DB server and storage server updates
- **VM Cluster details** — networking (SCAN, subnets, NSGs), GI version, licensing, storage allocation
- **VM Cluster available updates** — lists pending OS updates, GI patches, and GI upgrades per cluster
- **DB Node inventory** — hostname, IPs, fault domain, per-node CPU/memory/storage
- **Database & PDB details** — lifecycle state, backup config, connection strings
- **Multi-format output** — text (ANSI/Rich), self-contained HTML, CSV, JSON
- **Parallel collection** — threaded API calls for fast data gathering
- **Flexible authentication** — OCI config file, instance principal, or resource principal

## Prerequisites

### OCI SDK for Python

Install dependencies:

```sh
pip install -r requirements.txt
```

Requires `oci`, `click`, and `rich` (see `requirements.txt`).

### OCI Configuration

A valid OCI config file (`~/.oci/config`) with at least one profile, or instance/resource principal access when running on OCI compute.

### IAM Permissions

The authenticated principal needs read access to:

- `cloud-exadata-infrastructures` — infrastructure details
- `cloud-vm-clusters` — VM cluster details and available updates
- `db-nodes`, `db-servers` — node inventory
- `db-homes`, `databases`, `pluggable-databases` — database details
- `vnics`, `subnets`, `private-ips`, `network-security-groups` — networking
- `compartments` — for tenancy/subtree discovery
- `maintenance-runs` — maintenance schedule

## Usage

```
python ora-dbxchecker.py [OPTIONS]
```

### Scan Modes

| Mode | Flag | Description |
|------|------|-------------|
| Single infrastructure | `--ocid OCID` | Query one Exadata infrastructure by OCID |
| Compartment subtree | `--compartment OCID` | Scan all infrastructures under a compartment tree |
| Tenancy-wide | `--tenancy` | Scan entire tenancy (default when no `--ocid` or `--compartment`) |

### Options

| Option | Description |
|--------|-------------|
| `--ocid TEXT` | Exadata Infrastructure OCID to scan |
| `--compartment TEXT` | Root compartment OCID for subtree scan |
| `--tenancy` | Scan entire tenancy |
| `--format [text\|html\|csv\|json]` | Output format (default: `text`) |
| `--output PATH` | Write output to file (auto-generated for html/csv/json if omitted) |
| `--nodbinfo` | Skip DB Home, Database, and PDB collection |
| `--profile TEXT` | OCI config profile name (default: `DEFAULT`) |
| `--auth [config\|instance_principal\|resource_principal]` | Authentication method (default: `config`) |
| `--quiet` | Suppress progress and status messages |
| `--debug` | Enable debug logging |
| `-h, --help` | Show help and exit |

### Examples

```sh
# Scan a single infrastructure (text output to terminal)
python ora-dbxchecker.py --ocid ocid1.cloudexadatainfrastructure.oc1...

# Scan entire tenancy, HTML report
python ora-dbxchecker.py --tenancy --format html

# Scan compartment subtree, CSV export to specific file
python ora-dbxchecker.py --compartment ocid1.compartment.oc1... --format csv --output report.csv

# JSON output using a named profile, skip database details
python ora-dbxchecker.py --tenancy --format json --profile PROD --nodbinfo

# Instance principal auth (from OCI compute)
python ora-dbxchecker.py --tenancy --auth instance_principal --format html
```

## Output Formats

### Text (default)

Rich terminal output with colored panels, tables, and tree views. Infrastructure and capacity summary, VM cluster details, DB node tables, and database trees with connection strings.

### HTML

Self-contained HTML file with embedded CSS. Includes collapsible database sections, color-coded states, and a summary table for multi-infrastructure scans.

### CSV

Flat record-oriented format with a `RecordType` discriminator column:

| RecordType | Content |
|------------|---------|
| `INFRA` | Infrastructure details |
| `CAPACITY` | CPU, memory, storage capacity (total/used/available) |
| `MAINTENANCE` | Next/last maintenance window details |
| `VM_CLUSTER` | VM cluster configuration |
| `VM_UPDATE` | Available OS/GI updates per VM cluster |
| `DB_NODE` | DB node details per VM cluster |
| `DB_HOME` | DB home name and version |
| `DATABASE` | Database details with connection strings (JSON) |
| `PDB` | Pluggable database details with connection strings (JSON) |

### JSON

Full data model serialized via `dataclasses.asdict()`. Suitable for programmatic consumption and further processing.

## License

This project is licensed under the MIT License.
