#!/usr/bin/env python3
"""
ora-dbxchecker.py — Oracle Multi-Cloud DB Report
=================================================

Queries OCI for database infrastructure details across Exadata Cloud Service,
Exascale, Autonomous Database (dedicated + serverless), and Base Database.

Collected data per resource
---------------------------
  Infrastructure   shape, compute/storage nodes, server versions, capacity,
                   availability domain, subscription, maintenance schedule
  VM Cluster       GI version, OCPUs, memory, storage, SCAN/NSG/subnet info,
                   availability domain, cloud provider(s), TDE key store,
                   zone, subscription, available OS/GI updates
  DB Node          hostname, IPs, CPUs, memory, local storage, fault domain
  Database         unique name, character set, Data Guard role/mode/lag,
                   encryption key management, backup config, connection strings
  PDB              open mode, per-node open modes (RAC), restricted flag,
                   encryption, connection strings
  Autonomous DB    compute model (OCPU/ECPU), auto-scaling, backup, Data Safe,
                   private endpoint, connection strings
  Base DB System   shape, edition, patches, upgrades, DB node inventory

Optional (--include-metrics)
  VM Cluster       7-day avg/peak CPU, memory (if DB Mgmt enabled), storage
  Autonomous DB    7-day avg/peak CPU, storage utilisation
  Base DB System   7-day avg/peak CPU, storage utilisation

Requirements
------------
  Python  : 3.10+
  Packages: oci>=2.120.0  click>=8.0  rich>=13.0  openpyxl>=3.1

  Install:
    python3 -m venv virtual
    source virtual/bin/activate        # Windows: virtual\\Scripts\\activate
    pip install -r requirements.txt

  OCI config (~/.oci/config) must contain a valid profile with:
    - user, fingerprint, key_file, tenancy, region
  Run 'oci setup config' to generate it if needed.

Authentication
--------------
  --auth config               ~/.oci/config file  (default)
  --auth instance_principal   OCI compute instance with attached IAM policy
  --auth resource_principal   OCI Functions / container resource principal

  Required IAM permissions (read-only):
    Allow group <group> to inspect cloud-exadata-infrastructures in tenancy
    Allow group <group> to inspect cloud-vmclusters in tenancy
    Allow group <group> to inspect db-nodes in tenancy
    Allow group <group> to inspect db-homes in tenancy
    Allow group <group> to inspect databases in tenancy
    Allow group <group> to inspect pluggable-databases in tenancy
    Allow group <group> to inspect vnics in tenancy
    Allow group <group> to inspect subnets in tenancy
    Allow group <group> to inspect network-security-groups in tenancy
    Allow group <group> to inspect dns-zones in tenancy
    Allow group <group> to inspect subscriptions in tenancy
    Allow group <group> to inspect autonomous-databases in tenancy
    Allow group <group> to inspect db-systems in tenancy

  Additional permission for --include-metrics:
    Allow group <group> to read metrics in tenancy

Usage
-----
  # Single infrastructure by OCID
  python3 ora-dbxchecker.py --ocid ocid1.cloudexadatainfrastructure.oc1...

  # All infras in a compartment subtree
  python3 ora-dbxchecker.py --compartment ocid1.compartment.oc1...

  # Full tenancy scan (default when no scope given)
  python3 ora-dbxchecker.py --tenancy

  # Output formats  (default: text to stdout; html/xlsx auto-name file)
  python3 ora-dbxchecker.py --tenancy --format html
  python3 ora-dbxchecker.py --tenancy --format html --theme dark
  python3 ora-dbxchecker.py --tenancy --format csv  --output report.csv
  python3 ora-dbxchecker.py --tenancy --format json --output report.json
  python3 ora-dbxchecker.py --tenancy --format xlsx --output report.xlsx

  # Include 7-day usage metrics (CPU/Memory/Storage) — slower
  python3 ora-dbxchecker.py --tenancy --include-metrics --format html

  # Skip DB Home / Database / PDB collection (faster)
  python3 ora-dbxchecker.py --tenancy --nodbinfo

  # Use a named OCI config profile
  python3 ora-dbxchecker.py --tenancy --profile MYPROFILE

Options
-------
  --ocid TEXT             Single Exadata Infrastructure OCID
  --compartment TEXT      Scan compartment subtree (OCID or name)
  --tenancy               Scan entire tenancy
  --type TEXT             all | exadata | exascale | adb | basedb  (default: all)
  --region TEXT           Limit to one OCI region name
  --format TEXT           text | html | csv | json | xlsx | pdf  (default: text)
  --theme TEXT            HTML colour theme: light (default) | dark
  --output PATH           Write output to file (auto-named for html/xlsx)
  --nodbinfo              Skip DB/PDB collection
  --include-metrics       Fetch 7-day CPU/Memory/Storage metrics (requires
                          Monitoring read access; adds latency per resource)
  --show-terminated       Include TERMINATED resources (default: hidden)
  --profile TEXT          OCI config profile name  (default: DEFAULT)
  --auth TEXT             config | instance_principal | resource_principal
  --quiet                 Suppress progress output
  --debug                 Enable debug logging
  -h, --help              Show Click help

Author:  Simo Vilmunen
Version: 2.2
"""

from __future__ import annotations

import csv
import html
import io
import json
import logging
import os
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, asdict, fields
from datetime import datetime, timedelta, timezone
from typing import Optional

import click
import oci
from circuitbreaker import CircuitBreakerError  # oci dependency
from oci.pagination import list_call_get_all_results
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn
from rich.table import Table
from rich.text import Text
from rich.tree import Tree
from rich.theme import Theme

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
log = logging.getLogger("ora-dbxchecker")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DATE_FORMAT = "%d-%b-%Y"
MAX_WORKERS = 8
VERSION = "3.0.dev0"
SCHEMA_VERSION = "3.0"  # version of the JSON report layout

GOOD_STATES = {"AVAILABLE", "READ_WRITE"}
BAD_STATES = {"STOPPED", "TERMINATED", "FAILED"}

# Backup window slot → human-readable UTC time range
BACKUP_SLOT_MAP: dict[str, str] = {
    "SLOT_ONE":    "00:00-02:00 UTC",
    "SLOT_TWO":    "02:00-04:00 UTC",
    "SLOT_THREE":  "04:00-06:00 UTC",
    "SLOT_FOUR":   "06:00-08:00 UTC",
    "SLOT_FIVE":   "08:00-10:00 UTC",
    "SLOT_SIX":    "10:00-12:00 UTC",
    "SLOT_SEVEN":  "12:00-14:00 UTC",
    "SLOT_EIGHT":  "14:00-16:00 UTC",
    "SLOT_NINE":   "16:00-18:00 UTC",
    "SLOT_TEN":    "18:00-20:00 UTC",
    "SLOT_ELEVEN": "20:00-22:00 UTC",
    "SLOT_TWELVE": "22:00-00:00 UTC",
}

# OCI Usage API service name substrings covering all DB types we collect.
# Matched case-insensitively against the `service` field of UsageSummary.
DB_COST_SERVICES = {"DATABASE", "AUTONOMOUS_DATABASE", "EXAINFRASTRUCTURE", "EXADATA"}

# Exadata per-resource cost categories — ordered list of (label, keywords).
# Matched against uppercase SKU name after confirming "EXADATA" is present.
# "Infrastructure" catches the Quarter Rack Instance Meter (X8M/X9M) and ECPU
# compute SKUs that bill against the cloudexadatainfrastructure OCID.
# "Storage" catches separate storage SKUs (present on some newer ECPU contracts).
# "Database/OCPUs" catches additional OCPU/BYOL and Database license SKUs that
# bill against the cloudvmcluster OCID.
EXADATA_COST_CATEGORIES = [
    ("Infrastructure", ["INSTANCE METER", "ECPU COMPUTE", "QUARTER RACK"]),
    ("Storage",        ["EXADATA STORAGE", "STORAGE INSTANCE"]),
    ("Database/OCPUs", ["DATABASE EXADATA", "BYOL", "ADDITIONAL OCPU"]),
]

# Rich theme for state colouring
THEME = Theme({
    "state.good": "bold green",
    "state.bad": "bold red",
    "state.other": "bold yellow",
    "info.label": "bold cyan",
    "info.dim": "dim",
})

# ---------------------------------------------------------------------------
# Legacy Exadata shape detection
# ---------------------------------------------------------------------------

# Fixed-shape name fragments (Quarter/Half/Full rack patterns, including X8 variants)
_LEGACY_SHAPE_FRAGMENTS = (
    "quarter", "half", "full",           # Quarter1/2, Half1/2, Full1/2
    "x8.quarter", "x8.half", "x8.full", # explicit X8 variants
)


def _is_legacy_shape(shape: str) -> bool:
    """Return True if shape is an old fixed-capacity Exadata (Quarter/Half/Full rack)."""
    return any(frag in shape.lower() for frag in _LEGACY_SHAPE_FRAGMENTS)


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------

@dataclass
class PDB:
    name: str = "N/A"
    lifecycle_state: str = "N/A"
    open_mode: str = "N/A"
    is_restricted: str = "N/A"
    node_open_modes: str = "N/A"        # RAC per-node open modes
    encryption: str = "N/A"            # OCI KMS or N/A (inherits from CDB)
    connection_strings: dict = field(default_factory=dict)


@dataclass
class Database:
    name: str = "N/A"
    db_id: str = ""
    db_unique_name: str = "N/A"
    lifecycle_state: str = "N/A"
    character_set: str = "N/A"         # char / nchar combined
    dg_role: str = "N/A"               # Data Guard role (PRIMARY/STANDBY/None)
    dg_protection_mode: str = "N/A"
    dg_transport_type: str = "N/A"
    dg_apply_lag: str = "N/A"
    encryption: str = "N/A"            # Oracle-managed / OCI KMS / External: <wallet>
    backup_enabled: str = "N/A"
    full_backup_day: str = "N/A"
    backup_window: str = "N/A"          # incremental backup time slot
    full_backup_window: str = "N/A"     # full backup time slot
    recovery_window_days: str = "N/A"   # retention in days
    backup_destination: str = "N/A"     # comma-separated destination types
    data_storage_gb: str = "N/A"        # DATA diskgroup alloc (ExaDB-XS only)
    reco_storage_gb: str = "N/A"        # RECO diskgroup alloc (ExaDB-XS only)
    redo_storage_gb: str = "N/A"        # Redo log storage (ExaDB-XS only)
    connection_strings: dict = field(default_factory=dict)
    pdbs: list[PDB] = field(default_factory=list)


@dataclass
class DBHome:
    name: str = "N/A"
    db_version: str = "N/A"
    databases: list[Database] = field(default_factory=list)


@dataclass
class DBNode:
    hostname: str = "N/A"
    client_ip: str = "N/A"
    backup_ip: str = "N/A"
    lifecycle_state: str = "N/A"
    memory_size_in_gbs: str = "N/A"
    db_node_storage_size_in_gbs: str = "N/A"
    cpu_core_count: str = "N/A"
    fault_domain: str = "N/A"


@dataclass
class SubnetInfo:
    name: str = "N/A"
    cidr_block: str = "N/A"


@dataclass
class VMClusterUpdate:
    description: str = "N/A"
    version: str = "N/A"
    update_type: str = "N/A"       # OS_UPDATE, GI_PATCH, GI_UPGRADE
    time_released: str = "N/A"
    lifecycle_state: str = "N/A"   # AVAILABLE, SUCCESS, IN_PROGRESS, FAILED


@dataclass
class VMCluster:
    name: str = "N/A"
    vm_cluster_id: str = ""
    compartment_id: str = ""
    system_version: str = "N/A"
    lifecycle_state: str = "N/A"
    cpu_core_count: str = "N/A"
    memory_gb: str = "N/A"
    license_model: str = "N/A"
    data_storage_pct: str = "N/A"
    scan_dns_name: str = "N/A"
    scan_ips: str = "N/A"
    scan_port: str = "N/A"
    scan_tls_port: str = "N/A"
    nsg_ids: str = "N/A"
    cluster_hostname: str = "N/A"
    cluster_storage_size_tb: str = "N/A"
    gi_version: str = "N/A"
    time_created: str = "N/A"
    ocpu_count: str = "N/A"
    node_count: str = "N/A"
    db_node_storage_size_in_gbs: str = "N/A"
    compute_model: str = "N/A"
    availability_domain: str = "N/A"
    zone_id: str = "N/A"
    subscription_id: str = "N/A"
    cloud_providers: str = "OCI (native)"
    tde_key_store_type: str = "N/A"
    client_subnet: SubnetInfo = field(default_factory=SubnetInfo)
    backup_subnet: SubnetInfo = field(default_factory=SubnetInfo)
    db_nodes: list[DBNode] = field(default_factory=list)
    db_homes: list[DBHome] = field(default_factory=list)
    available_updates: list[VMClusterUpdate] = field(default_factory=list)
    updates_unavailable: bool = False   # True when the update lookup failed
    metrics: Optional["ResourceMetrics"] = None


@dataclass
class MaintenanceInfo:
    display_name: str = "N/A"
    time_scheduled: str = "N/A"
    maintenance_type: str = "N/A"
    maintenance_subtype: str = "N/A"
    patching_mode: str = "N/A"
    lifecycle_state: str = "N/A"
    target_db_server_version: str = "N/A"
    target_storage_server_version: str = "N/A"


@dataclass
class ExadataInfrastructure:
    name: str = "N/A"
    region: str = "N/A"
    infra_id: str = ""
    compartment_id: str = ""
    compartment_name: str = ""
    shape: str = "N/A"
    compute_count: str = "N/A"
    max_cpu_count: str = "N/A"
    storage_count: str = "N/A"
    storage_size_tb: str = "N/A"
    storage_server_version: str = "N/A"
    customer_contacts: str = "N/A"
    time_created: str = "N/A"
    cpu_count: str = "N/A"
    compute_model: str = "N/A"
    memory_size_in_gbs: str = "N/A"
    max_memory_in_gbs: str = "N/A"
    db_node_storage_size_in_gbs: str = "N/A"
    max_db_node_storage_in_gbs: str = "N/A"
    db_server_version: str = "N/A"
    monthly_db_server_version: str = "N/A"
    monthly_storage_server_version: str = "N/A"
    availability_domain: str = "N/A"
    subscription_id: str = "N/A"
    next_maintenance: Optional[MaintenanceInfo] = None
    last_maintenance: Optional[MaintenanceInfo] = None
    vm_clusters: list[VMCluster] = field(default_factory=list)
    notes: str = ""


@dataclass
class ResourceMetrics:
    avg_cpu_pct:     Optional[float] = None   # 7-day mean CPU utilisation %
    max_cpu_pct:     Optional[float] = None   # 7-day peak CPU utilisation %
    avg_mem_pct:     Optional[float] = None   # 7-day mean memory util % (VM cluster only)
    max_mem_pct:     Optional[float] = None
    avg_storage_pct: Optional[float] = None   # 7-day mean storage utilisation %
    max_storage_gb:  Optional[float] = None   # 7-day peak storage used (GB)

@dataclass
class CostEntry:
    """One SKU cost row for a compartment covering two time windows."""
    compartment_id: str = ""
    compartment_name: str = ""
    sku_part_number: str = "N/A"
    sku_name: str = "N/A"
    service: str = "N/A"
    cost_daily: float = 0.0    # computed_amount sum for last 1 day (today UTC)
    cost_30d: float = 0.0      # computed_amount sum for last 30 days
    currency: str = "USD"

# ---------------------------------------------------------------------------
# Extended Data Models — Exascale, Autonomous DB, Base Database
# ---------------------------------------------------------------------------

@dataclass
class ExascaleVmCluster:
    name: str = ""
    vm_cluster_id: str = ""
    compartment_id: str = ""
    compartment_name: str = ""
    vault_id: str = ""
    lifecycle_state: str = "N/A"
    cpu_core_count: str = "N/A"
    memory_gb: str = "N/A"
    node_count: str = "N/A"
    gi_version: str = "N/A"
    system_version: str = "N/A"
    time_created: str = "N/A"
    db_homes: list = field(default_factory=list)


@dataclass
class ExascaleStorageVault:
    name: str = ""
    region: str = "N/A"
    vault_id: str = ""
    compartment_id: str = ""
    compartment_name: str = ""
    availability_domain: str = "N/A"
    lifecycle_state: str = "N/A"
    total_storage_gb: str = "N/A"
    free_storage_gb: str = "N/A"
    vm_cluster_count: str = "N/A"
    time_created: str = "N/A"
    vm_clusters: list = field(default_factory=list)


@dataclass
class AutonomousContainerDB:
    name: str = ""
    container_id: str = ""
    compartment_id: str = ""
    compartment_name: str = ""
    lifecycle_state: str = "N/A"
    db_version: str = "N/A"
    compute_model: str = "N/A"
    available_cpus: str = "N/A"
    total_cpus: str = "N/A"
    time_created: str = "N/A"
    avm_cluster_id: str = ""
    databases: list = field(default_factory=list)


@dataclass
class AutonomousDB:
    name: str = ""
    region: str = "N/A"
    db_id: str = ""
    db_name: str = ""
    compartment_id: str = ""
    compartment_name: str = ""
    db_workload: str = "N/A"
    lifecycle_state: str = "N/A"
    db_version: str = "N/A"
    # Compute — cpu_core_count is OCPU; compute_count is ECPU
    cpu_core_count: str = "N/A"
    compute_count: str = "N/A"
    compute_model: str = "N/A"
    # Storage
    data_storage_size_in_tbs: str = "N/A"
    allocated_storage_tbs: str = "N/A"
    is_auto_scaling_enabled: bool = False
    is_auto_scaling_for_storage_enabled: bool = False
    # Licensing
    is_dedicated: bool = False
    license_model: str = "N/A"
    # Backup
    backup_retention_days: str = "N/A"
    backup_destination: str = "N/A"
    # Network
    subnet_id: str = ""
    subnet_name: str = "N/A"
    private_endpoint: str = "N/A"
    private_endpoint_ip: str = "N/A"
    # Access
    is_mtls_connection_required: bool = True
    is_access_control_enabled: bool = False
    # Maintenance
    maintenance_schedule_type: str = "N/A"
    time_maintenance_begin: str = "N/A"
    time_maintenance_end: str = "N/A"
    # Data Safe & Encryption
    data_safe_status: str = "N/A"
    encryption_type: str = "ORACLE_MANAGED"
    # Character set
    character_set: str = "N/A"
    # Open mode
    open_mode: str = "N/A"
    # Availability domain
    availability_domain: str = "N/A"
    # Auto start/stop schedule (list of {day, start, stop})
    scheduled_operations: list = field(default_factory=list)
    # Connection strings
    connection_strings: dict = field(default_factory=dict)
    # Tool configuration: {tool_name: {"status": ..., "url": ...}}
    db_tools: dict = field(default_factory=dict)
    # Meta
    time_created: str = "N/A"
    container_id: str = ""
    metrics: Optional[ResourceMetrics] = None


@dataclass
class CloudAutonomousVmCluster:
    name: str = ""
    region: str = "N/A"
    avm_cluster_id: str = ""
    compartment_id: str = ""
    compartment_name: str = ""
    exadata_infra_id: str = ""
    lifecycle_state: str = "N/A"
    cpu_core_count: str = "N/A"
    memory_size_in_gbs: str = "N/A"
    available_cpus: str = "N/A"
    time_created: str = "N/A"
    containers: list = field(default_factory=list)


@dataclass
class DBNodeInfo:
    hostname: str = "N/A"
    lifecycle_state: str = "N/A"
    fault_domain: str = "N/A"
    cpu_core_count: str = "N/A"
    memory_size_in_gbs: str = "N/A"
    ip_address: str = "N/A"
    backup_ip_address: str = "N/A"
    software_storage_gb: str = "N/A"


@dataclass
class BaseDBPatch:
    version: str = "N/A"
    description: str = "N/A"
    patch_type: str = "N/A"
    last_action: str = "N/A"
    available_actions: str = "N/A"
    time_released: str = "N/A"


@dataclass
class BaseDBPatchHistory:
    patch_id: str = ""
    patch_type: str = "N/A"
    description: str = "N/A"
    action: str = "N/A"
    lifecycle_state: str = "N/A"
    time_started: str = "N/A"
    time_ended: str = "N/A"


@dataclass
class BaseDBUpgrade:
    component: str = "N/A"
    os_version: str = "N/A"
    gi_version: str = "N/A"


@dataclass
class BaseDBUpgradeHistory:
    action: str = "N/A"
    lifecycle_state: str = "N/A"
    time_started: str = "N/A"
    time_ended: str = "N/A"


@dataclass
class BaseDBSystem:
    name: str = ""
    region: str = "N/A"
    system_id: str = ""
    compartment_id: str = ""
    compartment_name: str = ""
    shape: str = "N/A"
    lifecycle_state: str = "N/A"
    availability_domain: str = "N/A"
    cpu_core_count: str = "N/A"
    memory_size_in_gbs: str = "N/A"
    node_count: str = "N/A"
    hostname: str = "N/A"
    domain: str = "N/A"
    scan_dns_name: str = "N/A"
    database_edition: str = "N/A"
    license_model: str = "N/A"
    data_storage_size_in_gbs: str = "N/A"
    reco_storage_size_in_gbs: str = "N/A"
    time_zone: str = "N/A"
    storage_volume_performance_mode: str = "N/A"
    subnet_name: str = "N/A"
    maintenance_preference: str = "N/A"
    maintenance_patching_mode: str = "N/A"
    maintenance_window_schedule: str = "N/A"
    time_created: str = "N/A"
    db_homes: list = field(default_factory=list)
    db_nodes: list = field(default_factory=list)
    available_patches: list = field(default_factory=list)
    patch_history: list = field(default_factory=list)
    available_upgrades: list = field(default_factory=list)
    upgrade_history: list = field(default_factory=list)
    metrics: Optional[ResourceMetrics] = None

# ---------------------------------------------------------------------------
# Scan issues
# ---------------------------------------------------------------------------

# The OCI SDK vendors requests: a ConnectTimeout becomes oci.exceptions.ConnectTimeout and
# every other transport error (read timeouts included) becomes oci.exceptions.RequestException.
OCI_CALL_ERRORS = (
    oci.exceptions.ServiceError,
    oci.exceptions.RequestException,
    oci.exceptions.ConnectTimeout,
    CircuitBreakerError,  # raised by SDK clients while the breaker is open after sustained 429/5xx
)

ISSUE_MESSAGE_LIMIT = 300


@dataclass
class ScanIssue:
    service: str    # discovery | exadata | exascale | adb | basedb | metrics | costs
    operation: str  # SDK method name
    region: str
    scope: str      # compartment name/OCID, resource OCID or "tenancy"
    status: str     # HTTP status, "timeout", "connection" or "error"
    message: str


def issue_status(exc: BaseException) -> str:
    """Classify an exception as an HTTP status, "timeout", "connection", "circuit-open" or "error"."""
    if isinstance(exc, oci.exceptions.ServiceError):
        return str(exc.status)
    if isinstance(exc, oci.exceptions.ConnectTimeout):
        return "timeout"
    if isinstance(exc, oci.exceptions.RequestException):
        inner = exc.args[0] if exc.args else None
        if isinstance(inner, oci._vendor.requests.exceptions.Timeout):
            return "timeout"
        return "connection"
    if isinstance(exc, CircuitBreakerError):
        return "circuit-open"
    return "error"


def _issue_message(exc: BaseException) -> str:
    if isinstance(exc, oci.exceptions.ServiceError):
        text = str(exc.message)
    else:
        text = f"{type(exc).__name__}: {exc}"
    return text[:ISSUE_MESSAGE_LIMIT]


class ScanIssueLog:
    """Thread-safe collection of failed OCI calls."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._issues: list[ScanIssue] = []

    def record(self, exc: BaseException, *, service: str, operation: str,
               region: str, scope: str) -> None:
        self.add(ScanIssue(service=service, operation=operation, region=region,
                           scope=scope, status=issue_status(exc),
                           message=_issue_message(exc)))

    def add(self, issue: ScanIssue) -> None:
        with self._lock:
            self._issues.append(issue)

    def items(self) -> list[ScanIssue]:
        with self._lock:
            copy = list(self._issues)
        return sorted(copy, key=lambda i: (i.service, i.region, i.operation, i.scope))

    def summary(self) -> list[dict]:
        groups: dict[tuple[str, str, str], list[ScanIssue]] = {}
        for issue in self.items():
            groups.setdefault((issue.service, issue.operation, issue.status), []).append(issue)
        rows = [
            {
                "service": service,
                "operation": operation,
                "status": status,
                "count": len(members),
                "regions": sorted({m.region for m in members}),
                "example_scope": min(m.scope for m in members),
            }
            for (service, operation, status), members in groups.items()
        ]
        rows.sort(key=lambda r: (-r["count"], r["service"], r["operation"], r["status"]))
        return rows

    def __len__(self) -> int:
        with self._lock:
            return len(self._issues)


def exit_code_for(issues: ScanIssueLog, resource_count: int) -> int:
    """0 = complete, 3 = partial (issues and some resources), 4 = issues and no resources."""
    if len(issues) == 0:
        return 0
    return 3 if resource_count > 0 else 4


ISSUE_SUMMARY_MAX_ROWS = 10


def print_issue_summary(console: Console, issues: ScanIssueLog, fmt: str,
                        output_file: str | None) -> None:
    """Print the grouped issue summary and a pointer to where the full list is."""
    rows = issues.summary()
    plain = dict(markup=False, highlight=False, soft_wrap=True)
    for r in rows[:ISSUE_SUMMARY_MAX_ROWS]:
        console.print(f"  {r['service']} {r['operation']} {r['status']} x{r['count']}", **plain)
    if len(rows) > ISSUE_SUMMARY_MAX_ROWS:
        console.print(f"  … and {len(rows) - ISSUE_SUMMARY_MAX_ROWS} more", **plain)
    if fmt == "csv":
        where = f"See the ISSUE rows in {output_file or 'the output above'}."
    else:
        where = f"See the Scan issues section in {output_file or 'the output above'}."
    console.print(f"Scan incomplete: {len(issues)} issue(s). {where}", style="yellow", **plain)


ISSUES_TITLE = "Scan issues"
ISSUES_COMPLETE = "Scan complete: no access or API errors."
UPDATES_UNKNOWN = "Unknown (update lookup failed; see Scan issues)"
COST_UNAVAILABLE = "Cost data unavailable; see Scan issues."
ISSUE_SUMMARY_HEADERS = ["Service", "Operation", "Status", "Count", "Regions", "Example scope"]
ISSUE_ITEM_HEADERS = ["Service", "Operation", "Region", "Scope", "Status", "Message"]


def _issues_lead(issues: "ScanIssueLog") -> str:
    return (f"This report is incomplete: {len(issues)} OCI call(s) failed. "
            "Data from the scopes below is missing.")


def _has_cost_issue(issues: "ScanIssueLog | None") -> bool:
    return issues is not None and any(i.service == "costs" for i in issues.items())


COSTS_NOT_REQUESTED = "not_requested"
COSTS_INCLUDED = "included"
COSTS_PARTIAL = "partial"
COSTS_UNAVAILABLE = "unavailable"


def _costs_status(cost_map: dict | None, resource_cost_map: dict | None,
                  issues: "ScanIssueLog | None") -> str:
    """Say whether cost data is in the report: not requested, included, partial or unavailable."""
    has_data = bool(cost_map) or bool(resource_cost_map)
    if _has_cost_issue(issues):
        return COSTS_PARTIAL if has_data else COSTS_UNAVAILABLE
    if cost_map is None and resource_cost_map is None:
        return COSTS_NOT_REQUESTED
    return COSTS_INCLUDED


def _report_generated() -> str:
    """UTC timestamp for the JSON and CSV reports, for example 2026-12-02T10:00:00+00:00."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _resource_cost_rows(resource_cost_map: dict | None) -> list[dict]:
    """One row per resource, sorted by resource id; None gives no rows."""
    return [
        {"resource_id": rid, "currency": entry["currency"],
         "daily": entry["daily"], "30d": entry["30d"]}
        for rid, entry in sorted((resource_cost_map or {}).items())
    ]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _s(val) -> str:
    """Coerce an OCI response value to a display string."""
    if val is None:
        return "N/A"
    return str(val)


def _format_date(raw: Optional[str | datetime]) -> str:
    if raw is None:
        return "N/A"
    if isinstance(raw, datetime):
        return raw.strftime(DATE_FORMAT)
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return dt.strftime(DATE_FORMAT)
    except (ValueError, TypeError):
        return "N/A"


def _fmt_maintenance_window(mw) -> tuple[str, str, str]:
    """Return (preference, patching_mode, schedule_summary) from a MaintenanceWindow object."""
    if mw is None:
        return "N/A", "N/A", "N/A"
    preference = _s(getattr(mw, "preference", None))
    patching_mode = _s(getattr(mw, "patching_mode", None))
    if preference in ("NO_PREFERENCE", "N/A"):
        return preference, patching_mode, "N/A"
    # Build a readable schedule summary for CUSTOM_PREFERENCE
    parts = []
    months = getattr(mw, "months", None) or []
    if months:
        parts.append("months=" + ",".join(getattr(m, "name", str(m)) for m in months))
    weeks = getattr(mw, "weeks_of_month", None) or []
    if weeks:
        parts.append("weeks=" + ",".join(str(w) for w in weeks))
    days = getattr(mw, "days_of_week", None) or []
    if days:
        parts.append("days=" + ",".join(getattr(d, "name", str(d)) for d in days))
    hours = getattr(mw, "hours_of_day", None) or []
    if hours:
        parts.append("hours=" + ",".join(f"{h:02d}:00" for h in hours))
    lead = getattr(mw, "lead_time_in_weeks", None)
    if lead is not None:
        parts.append(f"lead={lead}w")
    return preference, patching_mode, ("  ".join(parts) if parts else "N/A")


def _state_style(state: str) -> str:
    """Return Rich style name for a lifecycle state."""
    if state in GOOD_STATES:
        return "state.good"
    if state in BAD_STATES:
        return "state.bad"
    return "state.other"


def _state_css_class(state: str) -> str:
    if state in GOOD_STATES:
        return "state-available"
    if state in BAD_STATES:
        return "state-stopped"
    return "state-other"


def _state_badge(state: str) -> str:
    """Return an HTML pill badge for a lifecycle state value."""
    css = _state_css_class(state)
    icon = {"state-available": "✓", "state-stopped": "✗", "state-other": "●"}.get(css, "")
    badge_cls = css.replace("state-", "badge badge-")
    return f'<span class="{badge_cls}">{icon} {html.escape(state)}</span>'


# ---------------------------------------------------------------------------
# OCI Authentication
# ---------------------------------------------------------------------------

def build_region_clients(config: dict, signer, region: str):
    """Create OCI clients pointed at a specific region."""
    region_config = {**config, "region": region}
    kwargs = {"config": region_config, "retry_strategy": oci.retry.DEFAULT_RETRY_STRATEGY, "timeout": 60}
    if signer:
        kwargs["signer"] = signer
    return (
        oci.database.DatabaseClient(**kwargs),
        oci.core.VirtualNetworkClient(**kwargs),
        oci.identity.IdentityClient(**kwargs),
        oci.dns.DnsClient(**kwargs),
        oci.tenant_manager_control_plane.SubscriptionClient(**kwargs),
        oci.monitoring.MonitoringClient(**kwargs),
    )


_VALID_AUTH_TYPES = {"config", "instance_principal", "resource_principal"}


def build_oci_clients(profile: str, auth_type: str, *, issues: ScanIssueLog):
    """Return (config_dict, signer, db_client, network_client, identity_client, dns_client,
    tmc_client, mon_client, usage_client, region_subscriptions).

    region_subscriptions is None when the lookup failed (recorded in issues) or no tenancy is known.
    """
    if auth_type not in _VALID_AUTH_TYPES:
        raise ValueError(f"--auth must be one of: {', '.join(sorted(_VALID_AUTH_TYPES))}")
    signer = None

    if auth_type == "instance_principal":
        signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
        config = {"tenancy": signer.tenancy_id, "region": signer.region}
    elif auth_type == "resource_principal":
        signer = oci.auth.signers.get_resource_principals_signer()
        config = {"tenancy": signer.tenancy_id, "region": signer.region}
    else:
        config = oci.config.from_file(profile_name=profile)
        oci.config.validate_config(config)

    db_client, net_client, id_client, dns_client, tmc_client, mon_client = build_region_clients(
        config, signer, config.get("region", "")
    )
    # Usage API only works from the tenancy home region — detect it via region subscriptions
    home_region = config.get("region", "")
    tenancy_id = config.get("tenancy") or (signer.tenancy_id if signer else "")
    region_subscriptions = None
    if tenancy_id:
        try:
            region_subscriptions = id_client.list_region_subscriptions(tenancy_id).data
        except OCI_CALL_ERRORS as e:  # fall back to profile region
            issues.record(e, service="discovery", operation="list_region_subscriptions",
                          region="global", scope="tenancy")
        for sub in region_subscriptions or []:
            if getattr(sub, "is_home_region", False):
                home_region = sub.region_name
                break
    usage_kwargs = {"config": {**config, "region": home_region},
                    "retry_strategy": oci.retry.DEFAULT_RETRY_STRATEGY, "timeout": 60}
    if signer:
        usage_kwargs["signer"] = signer
    usage_client = oci.usage_api.UsageapiClient(**usage_kwargs)
    return (config, signer, db_client, net_client, id_client, dns_client, tmc_client, mon_client,
            usage_client, region_subscriptions)

# ---------------------------------------------------------------------------
# Compartment Discovery
# ---------------------------------------------------------------------------

def discover_compartments(identity_client, root_compartment_id: str,
                          console: Console, *, issues: ScanIssueLog) -> tuple[list[str], dict[str, str]]:
    """Return (compartment_id_list, {id: name}) under the given root."""
    with console.status("[bold cyan]Discovering compartments…", spinner="dots"):
        name_map: dict[str, str] = {}
        try:
            resp = list_call_get_all_results(
                identity_client.list_compartments,
                compartment_id=root_compartment_id,
                compartment_id_in_subtree=True,
                access_level="ACCESSIBLE",
                lifecycle_state="ACTIVE",
            )
            compartments = [root_compartment_id] + [c.id for c in resp.data]
            name_map = {c.id: c.name for c in resp.data}
        except OCI_CALL_ERRORS as e:
            log.debug("Failed to list compartments: %s", _issue_message(e))
            issues.record(e, service="discovery", operation="list_compartments",
                          region="global", scope=root_compartment_id)
            compartments = [root_compartment_id]
        # Resolve root compartment name
        try:
            name_map[root_compartment_id] = identity_client.get_compartment(
                root_compartment_id).data.name
        except OCI_CALL_ERRORS:  # scan-issue: ignore (name lookup; falls back to the OCID)
            name_map[root_compartment_id] = root_compartment_id
    console.print(f"  Found [bold]{len(compartments)}[/bold] accessible compartments")
    return compartments, name_map


def discover_infrastructures(db_client, compartment_ids: list[str], console: Console, *,
                             hide_terminated: bool = True, issues: ScanIssueLog, region: str,
                             comp_name_map: dict[str, str]) -> list[tuple[str, str]]:
    """Return [(infra_ocid, compartment_id), …] across all compartments."""
    results: list[tuple[str, str]] = []

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("Scanning compartments for Exadata infras…", total=len(compartment_ids))

        def _scan(cid: str):
            try:
                resp = list_call_get_all_results(
                    db_client.list_cloud_exadata_infrastructures,
                    compartment_id=cid,
                )
                return [
                    (infra.id, cid) for infra in resp.data
                    if not hide_terminated or infra.lifecycle_state != "TERMINATED"
                ]
            except OCI_CALL_ERRORS as e:
                log.debug("Skipping compartment %s: %s", cid, _issue_message(e))
                issues.record(e, service="exadata", operation="list_cloud_exadata_infrastructures",
                              region=region, scope=comp_name_map.get(cid, cid))
                return []

        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = {pool.submit(_scan, cid): cid for cid in compartment_ids}
            for future in as_completed(futures):
                found = future.result()
                results.extend(found)
                progress.advance(task)

    console.print(f"  Found [bold]{len(results)}[/bold] Exadata infrastructure(s)")
    return results

# ---------------------------------------------------------------------------
# Data Collector
# ---------------------------------------------------------------------------

class ExadataCollector:
    def __init__(self, db_client, net_client, identity_client,
                 dns_client=None, tmc_client=None, mon_client=None,
                 skip_db_info: bool = False, include_metrics: bool = False,
                 hide_terminated: bool = True,
                 comp_name_map: dict | None = None,
                 *, issues: ScanIssueLog, region: str):
        self.db = db_client
        self.net = net_client
        self.identity = identity_client
        self.dns = dns_client
        self.tmc = tmc_client
        self.mon = mon_client
        self.skip_db_info = skip_db_info
        self.include_metrics = include_metrics
        self.hide_terminated = hide_terminated
        self.issues = issues
        self.region = region
        self._comp_name_map: dict = comp_name_map or {}
        self._subnet_cache: dict[str, SubnetInfo] = {}
        self._zone_name_cache: dict[str, str] = {}
        self._sub_name_cache: dict[str, str] = {}
        self._nsg_name_cache: dict[str, str] = {}

    # -- Resolution helpers ---------------------------------------------------

    def _resolve_zone_name(self, zone_ocid: str) -> str:
        """Resolve a DNS zone OCID to its zone name, e.g. 'client.example.oraclevcn.com'."""
        if not zone_ocid or zone_ocid == "N/A":
            return zone_ocid
        if zone_ocid in self._zone_name_cache:
            return self._zone_name_cache[zone_ocid]
        name = zone_ocid
        if self.dns:
            try:
                name = self.dns.get_zone(zone_ocid).data.name
            except OCI_CALL_ERRORS as e:  # scan-issue: ignore (name lookup; falls back to the OCID)
                log.debug("Failed to resolve zone OCID %s: %s", zone_ocid, _issue_message(e))
        self._zone_name_cache[zone_ocid] = name
        return name

    def _resolve_subscription_name(self, sub_ocid: str) -> str:
        """Resolve an OCI subscription OCID to a human-readable name.

        Returns '<service_name> (<classic_id>)' when available,
        e.g. 'ORACLEDBATAWS (34027828)'.
        """
        if not sub_ocid or sub_ocid == "N/A":
            return sub_ocid
        if sub_ocid in self._sub_name_cache:
            return self._sub_name_cache[sub_ocid]
        name = sub_ocid
        if self.tmc:
            try:
                s = self.tmc.get_subscription(sub_ocid).data
                service = _s(s.service_name)
                classic = _s(s.classic_subscription_id)
                if service != "N/A" and classic != "N/A":
                    name = f"{service} ({classic})"
                elif service != "N/A":
                    name = service
                elif classic != "N/A":
                    name = classic
            except OCI_CALL_ERRORS as e:  # scan-issue: ignore (name lookup; falls back to the OCID)
                log.debug("Failed to resolve subscription OCID %s: %s", sub_ocid, _issue_message(e))
        self._sub_name_cache[sub_ocid] = name
        return name

    # -- Infrastructure -------------------------------------------------------

    def _resolve_maintenance_run(self, run_id: str | None) -> MaintenanceInfo | None:
        if not run_id:
            return None
        try:
            resp = self.db.get_maintenance_run(run_id)
            m = resp.data
            return MaintenanceInfo(
                display_name=_s(m.display_name),
                time_scheduled=_format_date(m.time_scheduled),
                maintenance_type=_s(m.maintenance_type),
                maintenance_subtype=_s(m.maintenance_subtype),
                patching_mode=_s(m.patching_mode),
                lifecycle_state=_s(m.lifecycle_state),
                target_db_server_version=_s(m.target_db_server_version),
                target_storage_server_version=_s(m.target_storage_server_version),
            )
        except OCI_CALL_ERRORS as e:
            log.debug("Failed to resolve maintenance run %s: %s", run_id, _issue_message(e))
            self.issues.record(e, service="exadata", operation="get_maintenance_run",
                               region=self.region, scope=run_id)
            return None

    def collect_infrastructure(self, infra_id: str, compartment_id: str, region: str = "N/A") -> ExadataInfrastructure:
        resp = self.db.get_cloud_exadata_infrastructure(infra_id)
        d = resp.data

        # Resolve compartment name — use cached map when available (avoids per-infra API call)
        if compartment_id in self._comp_name_map:
            comp_name = self._comp_name_map[compartment_id]
        else:
            try:
                comp_name = self.identity.get_compartment(compartment_id).data.name
            except OCI_CALL_ERRORS:  # scan-issue: ignore (name lookup; falls back to the OCID)
                comp_name = compartment_id

        contacts = "N/A"
        if d.customer_contacts:
            contacts = ", ".join(c.email for c in d.customer_contacts if c.email)
            if not contacts:
                contacts = "N/A"

        infra = ExadataInfrastructure(
            name=_s(d.display_name),
            region=region,
            infra_id=d.id,
            compartment_id=compartment_id,
            compartment_name=comp_name,
            shape=_s(d.shape),
            compute_count=_s(d.compute_count),
            max_cpu_count=_s(d.max_cpu_count),
            storage_count=_s(d.storage_count),
            storage_size_tb=_s(d.max_data_storage_in_tbs),
            storage_server_version=_s(d.storage_server_version),
            customer_contacts=contacts,
            time_created=_format_date(d.time_created),
            cpu_count=_s(d.cpu_count),
            compute_model=_s(d.compute_model),
            memory_size_in_gbs=_s(d.memory_size_in_gbs),
            max_memory_in_gbs=_s(d.max_memory_in_gbs),
            db_node_storage_size_in_gbs=_s(d.db_node_storage_size_in_gbs),
            max_db_node_storage_in_gbs=_s(d.max_db_node_storage_in_gbs),
            db_server_version=_s(d.db_server_version),
            monthly_db_server_version=_s(d.monthly_db_server_version),
            monthly_storage_server_version=_s(d.monthly_storage_server_version),
            availability_domain=_s(d.availability_domain),
            subscription_id=self._resolve_subscription_name(_s(d.subscription_id)),
            next_maintenance=self._resolve_maintenance_run(d.next_maintenance_run_id),
            last_maintenance=self._resolve_maintenance_run(d.last_maintenance_run_id),
        )

        # Fetch VM clusters. A failed list is recorded and the infrastructure kept with
        # zero clusters (None = the list failed).
        def _list_vm_clusters(**filters) -> list | None:
            try:
                return list_call_get_all_results(
                    self.db.list_cloud_vm_clusters,
                    compartment_id=compartment_id,
                    **filters,
                ).data
            except OCI_CALL_ERRORS as e:
                log.debug("Failed to list VM clusters for %s: %s", infra_id, _issue_message(e))
                self.issues.record(e, service="exadata", operation="list_cloud_vm_clusters",
                                   region=self.region, scope=infra_id)
                return None

        vm_list = _list_vm_clusters(cloud_exadata_infrastructure_id=infra_id)

        # Fallback for legacy fixed-shape Exadata: the infra-ID filter may miss old clusters.
        if vm_list == [] and _is_legacy_shape(infra.shape):
            log.debug(
                "No VM clusters found via infra filter for legacy shape %s; retrying without filter",
                infra.shape,
            )
            all_vms = _list_vm_clusters()
            vm_list = None if all_vms is None else [
                vm for vm in all_vms
                if getattr(vm, "cloud_exadata_infrastructure_id", None) == infra_id
            ]

        if vm_list == [] and _is_legacy_shape(infra.shape):
            infra.notes = (
                f"No VM clusters found for legacy shape '{infra.shape}'. "
                "OCI may not expose cloud VM cluster details for this infrastructure generation."
            )

        vm_data = [
            vm for vm in vm_list or []
            if not self.hide_terminated or vm.lifecycle_state != "TERMINATED"
        ]
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = {
                pool.submit(self._collect_vm_cluster, vm, infra_id, compartment_id): vm.id
                for vm in vm_data
            }
            for f in as_completed(futures):
                try:
                    infra.vm_clusters.append(f.result())
                except Exception as exc:
                    log.debug("Error collecting VM cluster: %s", exc)
                    self.issues.record(exc, service="exadata", operation="collect_vm_cluster",
                                       region=self.region, scope=futures[f])

        return infra

    # -- VM Cluster -----------------------------------------------------------

    def _collect_vm_cluster(self, vm, infra_id: str, compartment_id: str) -> VMCluster:
        scan_ips = self._resolve_scan_ips(vm.scan_ip_ids)
        nsg_ids = self._resolve_nsg_names(vm.nsg_ids)

        connectors = getattr(vm, "multi_cloud_identity_connector_configs", None) or []
        if connectors:
            cloud_providers = ", ".join(
                c.cloud_provider for c in connectors if c.cloud_provider
            ) or "OCI (native)"
        else:
            cloud_providers = "OCI (native)"

        cluster = VMCluster(
            name=_s(vm.display_name),
            vm_cluster_id=vm.id,
            compartment_id=compartment_id,
            system_version=_s(vm.system_version),
            lifecycle_state=_s(vm.lifecycle_state),
            cpu_core_count=_s(vm.cpu_core_count),
            memory_gb=_s(vm.memory_size_in_gbs),
            license_model=_s(vm.license_model),
            data_storage_pct=_s(vm.data_storage_percentage),
            scan_dns_name=_s(vm.scan_dns_name),
            scan_ips=scan_ips,
            scan_port=_s(vm.scan_listener_port_tcp),
            scan_tls_port=_s(vm.scan_listener_port_tcp_ssl),
            nsg_ids=nsg_ids,
            cluster_hostname=_s(vm.hostname),
            cluster_storage_size_tb=_s(vm.data_storage_size_in_tbs),
            gi_version=_s(vm.gi_version),
            time_created=_format_date(vm.time_created),
            ocpu_count=_s(vm.ocpu_count),
            node_count=_s(vm.node_count),
            db_node_storage_size_in_gbs=_s(vm.db_node_storage_size_in_gbs),
            compute_model=_s(vm.compute_model),
            availability_domain=_s(vm.availability_domain),
            zone_id=self._resolve_zone_name(_s(vm.zone_id)),
            subscription_id=self._resolve_subscription_name(_s(vm.subscription_id)),
            cloud_providers=cloud_providers,
            tde_key_store_type=_s(vm.tde_key_store_type),
            client_subnet=self._get_subnet(vm.subnet_id),
            backup_subnet=self._get_subnet(vm.backup_subnet_id),
        )

        # DB nodes
        cluster.db_nodes = self._collect_db_nodes(vm.id, infra_id, vm.db_servers, compartment_id)

        # DB homes / databases / PDBs
        if not self.skip_db_info:
            cluster.db_homes = self._collect_db_homes(vm.id, compartment_id)

        # Available updates (OS / GI)
        cluster.available_updates, updates_ok = self._collect_vm_cluster_updates(vm.id)
        cluster.updates_unavailable = not updates_ok

        # 7-day usage metrics (optional)
        if self.include_metrics and self.mon:
            cluster.metrics = collect_metrics(
                self.mon, compartment_id, vm.id,
                namespace="oci_database", include_memory=True,
                region=self.region, issues=self.issues,
            )

        return cluster

    # -- DB Nodes -------------------------------------------------------------

    def _collect_db_nodes(self, vm_cluster_id: str, infra_id: str,
                          db_server_ids: list | None, compartment_id: str) -> list[DBNode]:
        """Collect DB node details for a VM cluster.

        First try the simpler list_db_nodes API. If it doesn't return useful
        data, fall back to the db-server → db-node → VNIC path used in the
        original bash script.
        """
        nodes: list[DBNode] = []
        list_error = None

        # Try list_db_nodes first (simpler path)
        try:
            resp = list_call_get_all_results(
                self.db.list_db_nodes,
                compartment_id=compartment_id,
                vm_cluster_id=vm_cluster_id,
            )
            if resp.data:
                def _resolve_node(n):
                    client_ip = "N/A"
                    backup_ip = "N/A"
                    try:
                        if n.vnic_id:
                            vnic = self.net.get_vnic(n.vnic_id).data
                            client_ip = _s(vnic.private_ip)
                    except OCI_CALL_ERRORS as e:
                        self.issues.record(e, service="exadata", operation="get_vnic",
                                           region=self.region, scope=n.vnic_id)
                    try:
                        if n.vnic2_id:
                            vnic2 = self.net.get_vnic(n.vnic2_id).data
                            backup_ip = _s(vnic2.private_ip)
                    except OCI_CALL_ERRORS as e:
                        self.issues.record(e, service="exadata", operation="get_vnic",
                                           region=self.region, scope=n.vnic2_id)
                    return DBNode(
                        hostname=_s(n.hostname),
                        client_ip=client_ip,
                        backup_ip=backup_ip,
                        lifecycle_state=_s(n.lifecycle_state),
                        memory_size_in_gbs=_s(n.memory_size_in_gbs),
                        db_node_storage_size_in_gbs=_s(n.db_node_storage_size_in_gbs),
                        cpu_core_count=_s(n.cpu_core_count),
                        fault_domain=_s(n.fault_domain),
                    )

                with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
                    nodes = list(pool.map(_resolve_node, resp.data))
                return nodes
        except OCI_CALL_ERRORS as e:  # scan-issue: ignore (recovering fallback: db-server path records its own failures)
            log.debug("list_db_nodes failed for %s (%s), falling back to db-server path",
                      vm_cluster_id, _issue_message(e))
            list_error = e

        # Fallback: db-server → db-node → VNIC
        if not db_server_ids:
            if list_error is not None:  # no second path to recover through
                self.issues.record(list_error, service="exadata", operation="list_db_nodes",
                                   region=self.region, scope=vm_cluster_id)
            return nodes

        # Step 1: fetch all servers in parallel to collect their node_id lists
        def _fetch_server_node_ids(server_id):
            try:
                srv = self.db.get_db_server(
                    server_id, exadata_infrastructure_id=infra_id
                ).data
                return srv.db_node_ids or []
            except OCI_CALL_ERRORS as e:
                log.debug("Failed to get db server %s: %s", server_id, _issue_message(e))
                self.issues.record(e, service="exadata", operation="get_db_server",
                                   region=self.region, scope=server_id)
                return []

        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            node_id_lists = list(pool.map(_fetch_server_node_ids, db_server_ids))
        all_node_ids = [nid for sublist in node_id_lists for nid in sublist]

        # Step 2: fetch each node + VNICs in parallel
        def _resolve_fallback_node(node_id):
            try:
                nd = self.db.get_db_node(node_id).data
                if _s(nd.db_system_id) != vm_cluster_id:
                    return None
                client_ip = "N/A"
                backup_ip = "N/A"
                if nd.vnic_id:
                    try:
                        client_ip = _s(self.net.get_vnic(nd.vnic_id).data.private_ip)
                    except OCI_CALL_ERRORS as e:
                        self.issues.record(e, service="exadata", operation="get_vnic",
                                           region=self.region, scope=nd.vnic_id)
                if nd.vnic2_id:
                    try:
                        backup_ip = _s(self.net.get_vnic(nd.vnic2_id).data.private_ip)
                    except OCI_CALL_ERRORS as e:
                        self.issues.record(e, service="exadata", operation="get_vnic",
                                           region=self.region, scope=nd.vnic2_id)
                return DBNode(
                    hostname=_s(nd.hostname),
                    client_ip=client_ip,
                    backup_ip=backup_ip,
                    lifecycle_state=_s(nd.lifecycle_state),
                    memory_size_in_gbs=_s(nd.memory_size_in_gbs),
                    db_node_storage_size_in_gbs=_s(nd.db_node_storage_size_in_gbs),
                    cpu_core_count=_s(nd.cpu_core_count),
                    fault_domain=_s(nd.fault_domain),
                )
            except OCI_CALL_ERRORS as e:
                log.debug("Failed to get db node %s: %s", node_id, _issue_message(e))
                self.issues.record(e, service="exadata", operation="get_db_node",
                                   region=self.region, scope=node_id)
                return None

        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            results = list(pool.map(_resolve_fallback_node, all_node_ids))
        nodes.extend(n for n in results if n is not None)
        if not nodes and list_error is not None:  # the fallback recovered nothing
            self.issues.record(list_error, service="exadata", operation="list_db_nodes",
                               region=self.region, scope=vm_cluster_id)
        return nodes

    # -- VM Cluster Updates ---------------------------------------------------

    def _collect_vm_cluster_updates(self, vm_cluster_id: str) -> tuple[list[VMClusterUpdate], bool]:
        """Fetch available OS/GI updates for a Cloud VM Cluster.

        Returns (updates, ok); ok is False when the lookup failed.
        """
        updates: list[VMClusterUpdate] = []
        try:
            resp = list_call_get_all_results(
                self.db.list_cloud_vm_cluster_updates,
                cloud_vm_cluster_id=vm_cluster_id,
            )
            for u in resp.data:
                updates.append(VMClusterUpdate(
                    description=_s(u.description),
                    version=_s(u.version),
                    update_type=_s(u.update_type),
                    time_released=_format_date(u.time_released),
                    lifecycle_state=_s(u.lifecycle_state),
                ))
        except OCI_CALL_ERRORS as e:
            log.debug("Failed to list VM cluster updates for %s: %s", vm_cluster_id, _issue_message(e))
            self.issues.record(e, service="exadata", operation="list_cloud_vm_cluster_updates",
                               region=self.region, scope=vm_cluster_id)
            return updates, False
        return updates, True

    # -- Subnets --------------------------------------------------------------

    def _get_subnet(self, subnet_id: str | None) -> SubnetInfo:
        if not subnet_id:
            return SubnetInfo()
        if subnet_id in self._subnet_cache:
            return self._subnet_cache[subnet_id]
        try:
            s = self.net.get_subnet(subnet_id).data
            info = SubnetInfo(name=_s(s.display_name), cidr_block=_s(s.cidr_block))
        except OCI_CALL_ERRORS as e:
            self.issues.record(e, service="exadata", operation="get_subnet",
                               region=self.region, scope=subnet_id)
            info = SubnetInfo()
        self._subnet_cache[subnet_id] = info
        return info

    # -- SCAN IPs -------------------------------------------------------------

    def _resolve_scan_ips(self, scan_ip_ids: list | None) -> str:
        if not scan_ip_ids:
            return "N/A"
        ips = []
        for ip_id in scan_ip_ids:
            try:
                resp = self.net.get_private_ip(ip_id)
                ips.append(_s(resp.data.ip_address))
            except OCI_CALL_ERRORS as e:
                self.issues.record(e, service="exadata", operation="get_private_ip",
                                   region=self.region, scope=ip_id)
        return ", ".join(ips) if ips else "N/A"

    # -- NSGs -----------------------------------------------------------------

    def _resolve_nsg_names(self, nsg_ids: list | None) -> str:
        if not nsg_ids:
            return "N/A"
        names = []
        for nsg_id in nsg_ids:
            if nsg_id in self._nsg_name_cache:
                names.append(self._nsg_name_cache[nsg_id])
                continue
            try:
                name = _s(self.net.get_network_security_group(nsg_id).data.display_name)
            except OCI_CALL_ERRORS:  # scan-issue: ignore (name lookup; falls back to the OCID)
                name = nsg_id
            self._nsg_name_cache[nsg_id] = name
            names.append(name)
        return ", ".join(names) if names else "N/A"

    # -- DB Homes / Databases / PDBs -----------------------------------------

    def _collect_db_homes(self, vm_cluster_id: str, compartment_id: str) -> list[DBHome]:
        homes: list[DBHome] = []
        try:
            resp = list_call_get_all_results(
                self.db.list_db_homes,
                compartment_id=compartment_id,
                vm_cluster_id=vm_cluster_id,
            )
        except OCI_CALL_ERRORS as e:
            log.debug("Failed to list DB homes: %s", _issue_message(e))
            self.issues.record(e, service="exadata", operation="list_db_homes",
                               region=self.region, scope=vm_cluster_id)
            return homes

        for h in resp.data:
            home = DBHome(name=_s(h.display_name), db_version=_s(h.db_version))
            home.databases = self._collect_databases(vm_cluster_id, compartment_id, h.id)
            homes.append(home)
        return homes

    def _collect_databases(self, vm_cluster_id: str, compartment_id: str,
                           db_home_id: str) -> list[Database]:
        dbs: list[Database] = []
        try:
            resp = list_call_get_all_results(
                self.db.list_databases,
                compartment_id=compartment_id,
                db_home_id=db_home_id,
            )
        except OCI_CALL_ERRORS as e:
            log.debug("Failed to list databases: %s", _issue_message(e))
            self.issues.record(e, service="exadata", operation="list_databases",
                               region=self.region, scope=db_home_id)
            return dbs

        for d in resp.data:
            conn = {}
            if d.connection_strings and d.connection_strings.all_connection_strings:
                conn = dict(d.connection_strings.all_connection_strings)

            backup_enabled = "N/A"
            full_backup_day = "N/A"
            backup_window = "N/A"
            full_backup_window = "N/A"
            recovery_window_days = "N/A"
            backup_destination = "N/A"
            if d.db_backup_config:
                cfg = d.db_backup_config
                backup_enabled = _s(cfg.auto_backup_enabled)
                full_backup_day = _s(cfg.auto_full_backup_day)
                raw_win = _s(cfg.auto_backup_window)
                backup_window = BACKUP_SLOT_MAP.get(raw_win, raw_win)
                raw_full_win = _s(cfg.auto_full_backup_window)
                full_backup_window = BACKUP_SLOT_MAP.get(raw_full_win, raw_full_win)
                recovery_window_days = _s(cfg.recovery_window_in_days)
                if cfg.backup_destination_details:
                    types = [_s(dest.type) for dest in cfg.backup_destination_details]
                    backup_destination = ", ".join(t for t in types if t and t != "N/A") or "N/A"

            # Character set: combine char and nchar
            char_set = _s(d.character_set)
            nchar_set = _s(d.ncharacter_set)
            character_set = f"{char_set} / {nchar_set}" if char_set != "N/A" else "N/A"

            # Data Guard
            dg_role = "None"
            dg_protection_mode = "N/A"
            dg_transport_type = "N/A"
            dg_apply_lag = "N/A"
            if d.data_guard_group:
                dg_protection_mode = _s(d.data_guard_group.protection_mode)
                for member in (d.data_guard_group.members or []):
                    if member.database_id == d.id:
                        dg_role = _s(member.role)
                        dg_transport_type = _s(member.transport_type)
                        dg_apply_lag = _s(member.apply_lag)
                        break

            # Encryption key management
            wallet_name = _s(d.key_store_wallet_name)
            if wallet_name != "N/A":
                encryption = f"External: {wallet_name}"
            elif d.kms_key_id:
                encryption = "OCI KMS"
            elif d.encryption_key_location_details:
                encryption = _s(d.encryption_key_location_details.provider_type)
            else:
                encryption = "Oracle-managed"

            # Storage size — populated for ExaDB-XS; None for classic ExaCS
            data_storage_gb = reco_storage_gb = redo_storage_gb = "N/A"
            ssd = getattr(d, "storage_size_details", None)
            if ssd:
                if ssd.data_storage_size_in_gbs is not None:
                    data_storage_gb = _s(ssd.data_storage_size_in_gbs)
                if ssd.reco_storage_size_in_gbs is not None:
                    reco_storage_gb = _s(ssd.reco_storage_size_in_gbs)
                if ssd.redo_log_storage_size_in_gbs is not None:
                    redo_storage_gb = _s(ssd.redo_log_storage_size_in_gbs)

            db = Database(
                name=_s(d.db_name),
                db_id=d.id,
                db_unique_name=_s(d.db_unique_name),
                lifecycle_state=_s(d.lifecycle_state),
                character_set=character_set,
                dg_role=dg_role,
                dg_protection_mode=dg_protection_mode,
                dg_transport_type=dg_transport_type,
                dg_apply_lag=dg_apply_lag,
                encryption=encryption,
                backup_enabled=backup_enabled,
                full_backup_day=full_backup_day,
                backup_window=backup_window,
                full_backup_window=full_backup_window,
                recovery_window_days=recovery_window_days,
                backup_destination=backup_destination,
                data_storage_gb=data_storage_gb,
                reco_storage_gb=reco_storage_gb,
                redo_storage_gb=redo_storage_gb,
                connection_strings=conn,
            )
            db.pdbs = self._collect_pdbs(d.id, cdb_encryption=encryption)
            dbs.append(db)
        return dbs

    def _collect_pdbs(self, database_id: str, cdb_encryption: str = "N/A") -> list[PDB]:
        pdbs: list[PDB] = []
        try:
            resp = list_call_get_all_results(
                self.db.list_pluggable_databases,
                database_id=database_id,
            )
        except OCI_CALL_ERRORS as e:
            log.debug("Failed to list PDBs for %s: %s", database_id, _issue_message(e))
            self.issues.record(e, service="exadata", operation="list_pluggable_databases",
                               region=self.region, scope=database_id)
            return pdbs

        for p in resp.data:
            conn = {}
            if p.connection_strings and p.connection_strings.all_connection_strings:
                conn = dict(p.connection_strings.all_connection_strings)

            # Per-node open modes (RAC)
            node_open_modes = "N/A"
            node_details = getattr(p, "pdb_node_level_details", None) or []
            if node_details:
                node_open_modes = ", ".join(
                    f"{nd.node_name}: {nd.open_mode}" for nd in node_details
                )

            pdb_encryption = _pdb_encryption(p, cdb_encryption)

            pdbs.append(PDB(
                name=_s(p.pdb_name),
                lifecycle_state=_s(p.lifecycle_state),
                open_mode=_s(p.open_mode),
                is_restricted=_s(p.is_restricted),
                node_open_modes=node_open_modes,
                encryption=pdb_encryption,
                connection_strings=conn,
            ))
        return pdbs

# ---------------------------------------------------------------------------
# Module-level DB Collection Helpers
# (reused by Exascale, Base DB collectors and available for future collectors)
# ---------------------------------------------------------------------------

def _pdb_encryption(pdb_obj, cdb_encryption: str) -> str:
    """Return encryption label for a PDB: own KMS key if set, otherwise inherit from CDB."""
    return "OCI KMS" if getattr(pdb_obj, "kms_key_id", None) else cdb_encryption


def _collect_pdbs_for(db_client, database_id: str, cdb_encryption: str = "N/A", *,
                      issues: ScanIssueLog, service: str, region: str) -> list:
    """Collect pluggable databases for a given CDB database ID."""
    pdbs: list[PDB] = []
    try:
        resp = list_call_get_all_results(
            db_client.list_pluggable_databases,
            database_id=database_id,
        )
    except OCI_CALL_ERRORS as e:
        log.debug("Failed to list PDBs for %s: %s", database_id, _issue_message(e))
        issues.record(e, service=service, operation="list_pluggable_databases",
                      region=region, scope=database_id)
        return pdbs
    for p in resp.data:
        conn = {}
        if p.connection_strings and p.connection_strings.all_connection_strings:
            conn = dict(p.connection_strings.all_connection_strings)
        node_open_modes = "N/A"
        node_details = getattr(p, "pdb_node_level_details", None) or []
        if node_details:
            node_open_modes = ", ".join(
                f"{nd.node_name}: {nd.open_mode}" for nd in node_details
            )
        pdb_encryption = _pdb_encryption(p, cdb_encryption)
        pdbs.append(PDB(
            name=_s(p.pdb_name),
            lifecycle_state=_s(p.lifecycle_state),
            open_mode=_s(p.open_mode),
            is_restricted=_s(p.is_restricted),
            node_open_modes=node_open_modes,
            encryption=pdb_encryption,
            connection_strings=conn,
        ))
    return pdbs


def _collect_databases_for(db_client, compartment_id: str, db_home_id: str, *,
                           issues: ScanIssueLog, service: str, region: str) -> list:
    """Collect databases for a given DB home ID."""
    dbs: list[Database] = []
    try:
        resp = list_call_get_all_results(
            db_client.list_databases,
            compartment_id=compartment_id,
            db_home_id=db_home_id,
        )
    except OCI_CALL_ERRORS as e:
        log.debug("Failed to list databases: %s", _issue_message(e))
        issues.record(e, service=service, operation="list_databases",
                      region=region, scope=db_home_id)
        return dbs

    for d in resp.data:
        conn = {}
        if d.connection_strings and d.connection_strings.all_connection_strings:
            conn = dict(d.connection_strings.all_connection_strings)

        backup_enabled = full_backup_day = backup_window = "N/A"
        full_backup_window = recovery_window_days = backup_destination = "N/A"
        if d.db_backup_config:
            cfg = d.db_backup_config
            backup_enabled = _s(cfg.auto_backup_enabled)
            full_backup_day = _s(cfg.auto_full_backup_day)
            raw_win = _s(cfg.auto_backup_window)
            backup_window = BACKUP_SLOT_MAP.get(raw_win, raw_win)
            raw_full_win = _s(cfg.auto_full_backup_window)
            full_backup_window = BACKUP_SLOT_MAP.get(raw_full_win, raw_full_win)
            recovery_window_days = _s(cfg.recovery_window_in_days)
            if cfg.backup_destination_details:
                types = [_s(dest.type) for dest in cfg.backup_destination_details]
                backup_destination = ", ".join(t for t in types if t and t != "N/A") or "N/A"

        char_set = _s(d.character_set)
        nchar_set = _s(d.ncharacter_set)
        character_set = f"{char_set} / {nchar_set}" if char_set != "N/A" else "N/A"

        dg_role = "None"
        dg_protection_mode = dg_transport_type = dg_apply_lag = "N/A"
        if d.data_guard_group:
            dg_protection_mode = _s(d.data_guard_group.protection_mode)
            for member in (d.data_guard_group.members or []):
                if member.database_id == d.id:
                    dg_role = _s(member.role)
                    dg_transport_type = _s(member.transport_type)
                    dg_apply_lag = _s(member.apply_lag)
                    break

        wallet_name = _s(d.key_store_wallet_name)
        if wallet_name != "N/A":
            encryption = f"External: {wallet_name}"
        elif d.kms_key_id:
            encryption = "OCI KMS"
        elif d.encryption_key_location_details:
            encryption = _s(d.encryption_key_location_details.provider_type)
        else:
            encryption = "Oracle-managed"

        data_storage_gb = reco_storage_gb = redo_storage_gb = "N/A"
        ssd = getattr(d, "storage_size_details", None)
        if ssd:
            if ssd.data_storage_size_in_gbs is not None:
                data_storage_gb = _s(ssd.data_storage_size_in_gbs)
            if ssd.reco_storage_size_in_gbs is not None:
                reco_storage_gb = _s(ssd.reco_storage_size_in_gbs)
            if ssd.redo_log_storage_size_in_gbs is not None:
                redo_storage_gb = _s(ssd.redo_log_storage_size_in_gbs)

        db = Database(
            name=_s(d.db_name),
            db_id=d.id,
            db_unique_name=_s(d.db_unique_name),
            lifecycle_state=_s(d.lifecycle_state),
            character_set=character_set,
            dg_role=dg_role,
            dg_protection_mode=dg_protection_mode,
            dg_transport_type=dg_transport_type,
            dg_apply_lag=dg_apply_lag,
            encryption=encryption,
            backup_enabled=backup_enabled,
            full_backup_day=full_backup_day,
            backup_window=backup_window,
            full_backup_window=full_backup_window,
            recovery_window_days=recovery_window_days,
            backup_destination=backup_destination,
            data_storage_gb=data_storage_gb,
            reco_storage_gb=reco_storage_gb,
            redo_storage_gb=redo_storage_gb,
            connection_strings=conn,
        )
        db.pdbs = _collect_pdbs_for(db_client, d.id, cdb_encryption=encryption,
                                    issues=issues, service=service, region=region)
        dbs.append(db)
    return dbs


def _collect_db_homes_for(db_client, compartment_id: str,
                           vm_cluster_id: str = None,
                           db_system_id: str = None, *,
                           issues: ScanIssueLog, service: str, region: str) -> list:
    """Collect DB homes for a VM cluster or DB system."""
    homes: list[DBHome] = []
    kwargs: dict = {"compartment_id": compartment_id}
    if vm_cluster_id:
        kwargs["vm_cluster_id"] = vm_cluster_id
    if db_system_id:
        kwargs["db_system_id"] = db_system_id
    try:
        resp = list_call_get_all_results(db_client.list_db_homes, **kwargs)
    except OCI_CALL_ERRORS as e:  # scan-issue: ignore (400 = list_db_homes unsupported for this resource; the rest is recorded)
        if isinstance(e, oci.exceptions.ServiceError) and e.status == 400:
            log.debug("Skipping DB homes (unsupported for this resource/shape): %s", e.message)
        else:
            log.debug("Failed to list DB homes: %s", _issue_message(e))
            issues.record(e, service=service, operation="list_db_homes",
                          region=region, scope=vm_cluster_id or db_system_id)
        return homes
    for h in resp.data:
        home = DBHome(name=_s(h.display_name), db_version=_s(h.db_version))
        home.databases = _collect_databases_for(db_client, compartment_id, h.id,
                                                issues=issues, service=service, region=region)
        homes.append(home)
    return homes


# ---------------------------------------------------------------------------
# Capacity Summary Helper
# ---------------------------------------------------------------------------

def _capacity_summary(infra: ExadataInfrastructure) -> dict:
    """Calculate available capacity from infrastructure max vs allocated."""
    def _safe_sub(max_val, used_val):
        try:
            return float(max_val) - float(used_val)
        except (ValueError, TypeError):
            return None

    cpu_label = infra.compute_model if infra.compute_model != "N/A" else "OCPU"
    avail_cpu = _safe_sub(infra.max_cpu_count, infra.cpu_count)
    avail_mem = _safe_sub(infra.max_memory_in_gbs, infra.memory_size_in_gbs)
    avail_local = _safe_sub(infra.max_db_node_storage_in_gbs, infra.db_node_storage_size_in_gbs)

    # ASM storage: max_data_storage_in_tbs minus sum of VM cluster allocations
    total_asm_tb = None
    used_asm_tb = None
    avail_asm_tb = None
    try:
        total_asm_tb = float(infra.storage_size_tb)
        used_asm_tb = sum(
            float(vm.cluster_storage_size_tb)
            for vm in infra.vm_clusters
            if vm.cluster_storage_size_tb != "N/A"
        )
        avail_asm_tb = total_asm_tb - used_asm_tb
    except (ValueError, TypeError):
        pass

    capacity_note = ""
    if avail_cpu is None and _is_legacy_shape(infra.shape):
        capacity_note = "Capacity metrics not available for legacy fixed-shape Exadata"

    return {
        "cpu_label": cpu_label,
        "total_cpu": infra.max_cpu_count,
        "used_cpu": infra.cpu_count,
        "avail_cpu": avail_cpu,
        "total_mem_gb": infra.max_memory_in_gbs,
        "used_mem_gb": infra.memory_size_in_gbs,
        "avail_mem_gb": avail_mem,
        "total_local_gb": infra.max_db_node_storage_in_gbs,
        "used_local_gb": infra.db_node_storage_size_in_gbs,
        "avail_local_gb": avail_local,
        "total_asm_tb": total_asm_tb,
        "used_asm_tb": used_asm_tb,
        "avail_asm_tb": avail_asm_tb,
        "capacity_note": capacity_note,
    }


def _fmt_num(val) -> str:
    """Format a numeric value for display, or N/A if None."""
    if val is None:
        return "N/A"
    try:
        f = float(val)
    except (ValueError, TypeError):
        return str(val)
    if f == int(f):
        return str(int(f))
    return f"{f:.1f}"


def collect_metrics(mon_client, compartment_id: str, resource_id: str,
                    namespace: str, include_memory: bool = False, *,
                    region: str, issues: ScanIssueLog) -> ResourceMetrics:
    """Query OCI Monitoring for 7-day CPU / Memory / Storage metrics.

    Returns ResourceMetrics with None fields on any API error or empty response.
    A failing resource is recorded once: the first failing query.
    """
    end_time   = datetime.now(timezone.utc)
    start_time = end_time - timedelta(days=7)
    m = ResourceMetrics()
    recorded = False

    def _query(ns, mql):
        nonlocal recorded
        try:
            resp = mon_client.summarize_metrics_data(
                compartment_id=compartment_id,
                summarize_metrics_data_details=oci.monitoring.models.SummarizeMetricsDataDetails(
                    namespace=ns,
                    query=mql,
                    start_time=start_time,
                    end_time=end_time,
                    resolution="1h",
                ),
            )
            pts = [dp.value for md in resp.data for dp in md.aggregated_datapoints]
            return pts
        except OCI_CALL_ERRORS as e:  # scan-issue: ignore (records the first failure per resource; repeats are the same failure)
            log.debug("Metrics query failed for %s: %s", resource_id, _issue_message(e))
            if not recorded:
                recorded = True
                issues.record(e, service="metrics", operation="summarize_metrics_data",
                              region=region, scope=resource_id)
            return []

    cpu_mean_pts = _query(namespace, f'CpuUtilization[1h]{{resourceId="{resource_id}"}}.mean()')
    cpu_max_pts  = _query(namespace, f'CpuUtilization[1h]{{resourceId="{resource_id}"}}.max()')
    sto_mean_pts = _query(namespace, f'StorageUtilization[1h]{{resourceId="{resource_id}"}}.mean()')
    sto_max_pts  = _query(namespace, f'StorageUsed[1h]{{resourceId="{resource_id}"}}.max()')

    if cpu_mean_pts:  m.avg_cpu_pct      = round(sum(cpu_mean_pts) / len(cpu_mean_pts), 1)
    if cpu_max_pts:   m.max_cpu_pct      = round(max(cpu_max_pts), 1)
    if sto_mean_pts:  m.avg_storage_pct  = round(sum(sto_mean_pts) / len(sto_mean_pts), 1)
    if sto_max_pts:   m.max_storage_gb   = round(max(sto_max_pts), 1)

    if include_memory:
        mem_mean_pts = _query("oracle_oci_database_cluster",
                              f'MemoryUtilization[1h]{{resourceId="{resource_id}"}}.mean()')
        mem_max_pts  = _query("oracle_oci_database_cluster",
                              f'MemoryUtilization[1h]{{resourceId="{resource_id}"}}.max()')
        if mem_mean_pts: m.avg_mem_pct = round(sum(mem_mean_pts) / len(mem_mean_pts), 1)
        if mem_max_pts:  m.max_mem_pct = round(max(mem_max_pts), 1)

    return m


def collect_costs(usage_client, tenant_id: str,
                  comp_name_map: dict | None = None, *,
                  issues: ScanIssueLog) -> dict[str, list[CostEntry]]:
    """Query OCI Usage API for DB costs in two windows: last 1 day and last 30 days.

    Returns dict mapping compartment_id → list[CostEntry] sorted by 30d cost desc.
    Returns empty dict on any error (recorded once) — costs are optional and never fatal.
    """
    now         = datetime.now(timezone.utc)
    today       = now.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow    = today + timedelta(days=1)   # API requires exact midnight timestamps
    day_start   = today
    month_start = (today - timedelta(days=30))

    def _query(time_start, time_end) -> list | None:
        try:
            resp = usage_client.request_summarized_usages(
                oci.usage_api.models.RequestSummarizedUsagesDetails(
                    tenant_id=tenant_id,
                    time_usage_started=time_start,
                    time_usage_ended=time_end,
                    granularity="DAILY",
                    query_type="COST",
                    group_by=["skuPartNumber", "skuName", "compartmentId", "service"],
                    compartment_depth=6,
                    is_aggregate_by_time=True,
                )
            )
            return resp.data.items if resp.data and resp.data.items else []
        except OCI_CALL_ERRORS as e:
            log.debug("Cost API query failed: %s", _issue_message(e))
            issues.record(e, service="costs", operation="request_summarized_usages",
                          region="global", scope="tenancy")
            return None

    daily_items = _query(day_start, tomorrow)
    if daily_items is None:
        return {}
    monthly_items = _query(month_start, tomorrow)
    if monthly_items is None:
        return {}

    def _is_db_service(service: str) -> bool:
        s = (service or "").upper()
        return any(kw in s for kw in DB_COST_SERVICES)

    # Build lookup keyed by (compartment_id, sku_part_number)
    lookup: dict[tuple, CostEntry] = {}

    _cname = (comp_name_map or {}).get

    for item in monthly_items:
        if not _is_db_service(_s(item.service)):
            continue
        comp_id = _s(item.compartment_id)
        key = (comp_id, _s(item.sku_part_number))
        if key not in lookup:
            lookup[key] = CostEntry(
                compartment_id=comp_id,
                compartment_name=_cname(comp_id, comp_id),
                sku_part_number=_s(item.sku_part_number),
                sku_name=_s(item.sku_name),
                service=_s(item.service),
                currency=_s(item.currency) if item.currency else "USD",
            )
        lookup[key].cost_30d += float(item.computed_amount or 0)

    for item in daily_items:
        if not _is_db_service(_s(item.service)):
            continue
        comp_id = _s(item.compartment_id)
        key = (comp_id, _s(item.sku_part_number))
        if key not in lookup:
            lookup[key] = CostEntry(
                compartment_id=comp_id,
                compartment_name=_cname(comp_id, comp_id),
                sku_part_number=_s(item.sku_part_number),
                sku_name=_s(item.sku_name),
                service=_s(item.service),
                currency=_s(item.currency) if item.currency else "USD",
            )
        lookup[key].cost_daily += float(item.computed_amount or 0)

    # Group by compartment_id, sort each group by 30d cost descending
    result: dict[str, list[CostEntry]] = {}
    for entry in lookup.values():
        result.setdefault(entry.compartment_id, []).append(entry)
    for entries in result.values():
        entries.sort(key=lambda e: e.cost_30d, reverse=True)

    return result


def _exadata_sku_category(sku_name: str) -> str | None:
    """Return ECPU/Storage/Database category for an Exadata SKU, or None."""
    s = sku_name.upper()
    if "EXADATA" not in s:
        return None
    for category, keywords in EXADATA_COST_CATEGORIES:
        if any(kw in s for kw in keywords):
            return category
    return None


def collect_resource_costs(usage_client, tenant_id: str, *,
                           issues: ScanIssueLog) -> dict[str, dict]:
    """Query OCI Usage API grouped by resourceId for Exadata SKU cost breakdown.

    Returns dict mapping resource_id → {
        "daily":    {"ECPU": float, "Storage": float, "Database": float},
        "30d":      {"ECPU": float, "Storage": float, "Database": float},
        "currency": str,
    }
    Only Exadata SKUs (matching EXADATA_COST_CATEGORIES) are included.
    Returns {} on any error (recorded once).
    """
    today       = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow    = today + timedelta(days=1)
    month_start = today - timedelta(days=30)

    def _query(time_start, time_end) -> list | None:
        try:
            resp = usage_client.request_summarized_usages(
                oci.usage_api.models.RequestSummarizedUsagesDetails(
                    tenant_id=tenant_id,
                    time_usage_started=time_start,
                    time_usage_ended=time_end,
                    granularity="DAILY",
                    query_type="COST",
                    group_by=["resourceId", "skuPartNumber", "skuName"],
                    is_aggregate_by_time=True,
                )
            )
            return resp.data.items if resp.data and resp.data.items else []
        except OCI_CALL_ERRORS as e:
            log.debug("Resource cost query failed: %s", _issue_message(e))
            issues.record(e, service="costs", operation="request_summarized_usages",
                          region="global", scope="tenancy")
            return None

    def _zero_cats() -> dict:
        return {cat: 0.0 for cat, _ in EXADATA_COST_CATEGORIES}

    result: dict[str, dict] = {}

    monthly_items = _query(month_start, tomorrow)
    if monthly_items is None:
        return {}
    daily_items = _query(today, tomorrow)
    if daily_items is None:
        return {}

    for window, items in [("30d", monthly_items), ("daily", daily_items)]:
        for item in items:
            cat = _exadata_sku_category(_s(item.sku_name))
            if cat is None:
                continue
            rid = _s(item.resource_id)
            if rid not in result:
                result[rid] = {
                    "daily": _zero_cats(),
                    "30d":   _zero_cats(),
                    "currency": _s(item.currency) if item.currency else "USD",
                }
            result[rid][window][cat] += float(item.computed_amount or 0)

    return result


# ---------------------------------------------------------------------------
# New Type Collectors — Exascale, ADB, Base Database
# ---------------------------------------------------------------------------

def _build_compartment_infra_map(infras, exascale_vaults, avm_clusters,
                                  adb_serverless, base_systems) -> dict[str, list[str]]:
    """Return dict mapping compartment_id → list of infrastructure label strings."""
    mapping: dict[str, list[str]] = {}
    for r in infras:
        mapping.setdefault(r.compartment_id, []).append(f"{r.name} (Exadata)")
    for r in exascale_vaults:
        mapping.setdefault(r.compartment_id, []).append(f"{r.name} (Exascale)")
    for r in avm_clusters:
        mapping.setdefault(r.compartment_id, []).append(f"{r.name} (ADB Dedicated)")
    for r in adb_serverless:
        mapping.setdefault(r.compartment_id, []).append(f"{r.name} (ADB Serverless)")
    for r in base_systems:
        mapping.setdefault(r.compartment_id, []).append(f"{r.name} (Base DB)")
    return mapping


def collect_exascale(db_client, network_client, compartment_ids: list,
                     comp_name_map: dict, err_console, region: str = "N/A",
                     hide_terminated: bool = True, *, issues: ScanIssueLog) -> list:
    """Collect Exascale storage vaults with their VM clusters, DB homes, and databases."""
    vaults: list[ExascaleStorageVault] = []
    subnet_cache: dict = {}

    def _get_subnet(subnet_id):
        if not subnet_id:
            return SubnetInfo()
        if subnet_id in subnet_cache:
            return subnet_cache[subnet_id]
        try:
            s = network_client.get_subnet(subnet_id).data
            info = SubnetInfo(name=_s(s.display_name), cidr_block=_s(s.cidr_block))
        except OCI_CALL_ERRORS as e:
            log.debug("Failed to get subnet %s: %s", subnet_id, _issue_message(e))
            issues.record(e, service="exascale", operation="get_subnet",
                          region=region, scope=subnet_id)
            info = SubnetInfo()
        subnet_cache[subnet_id] = info
        return info

    for comp_id in compartment_ids:
        try:
            resp = list_call_get_all_results(
                db_client.list_exascale_db_storage_vaults,
                compartment_id=comp_id,
            )
        except OCI_CALL_ERRORS as e:
            log.debug("Failed to list Exascale vaults in %s: %s", comp_id, _issue_message(e))
            issues.record(e, service="exascale", operation="list_exascale_db_storage_vaults",
                          region=region, scope=comp_name_map.get(comp_id, comp_id))
            continue

        for v in resp.data:
            if hide_terminated and _s(v.lifecycle_state) == "TERMINATED":
                continue
            vault = ExascaleStorageVault(
                name=_s(v.display_name),
                region=region,
                vault_id=v.id,
                compartment_id=comp_id,
                compartment_name=comp_name_map.get(comp_id, comp_id),
                availability_domain=_s(v.availability_domain),
                lifecycle_state=_s(v.lifecycle_state),
                total_storage_gb=_s(getattr(v, "total_storage_gb", None)),
                free_storage_gb=_s(getattr(v, "free_storage_gb", None)),
                vm_cluster_count=_s(getattr(v, "vm_cluster_count", None)),
                time_created=_format_date(v.time_created),
            )
            try:
                vc_resp = list_call_get_all_results(
                    db_client.list_exadb_vm_clusters,
                    compartment_id=comp_id,
                    exascale_db_storage_vault_id=v.id,
                )
                for vc in vc_resp.data:
                    if hide_terminated and _s(vc.lifecycle_state) == "TERMINATED":
                        continue
                    cluster = ExascaleVmCluster(
                        name=_s(vc.display_name),
                        vm_cluster_id=vc.id,
                        compartment_id=comp_id,
                        compartment_name=comp_name_map.get(comp_id, comp_id),
                        vault_id=v.id,
                        lifecycle_state=_s(vc.lifecycle_state),
                        cpu_core_count=_s(getattr(vc, "cpu_core_count", None)),
                        memory_gb=_s(getattr(vc, "memory_size_in_gbs", None)),
                        node_count=_s(getattr(vc, "node_count", None)),
                        gi_version=_s(getattr(vc, "gi_version", None)),
                        system_version=_s(getattr(vc, "system_version", None)),
                        time_created=_format_date(vc.time_created),
                    )
                    cluster.db_homes = _collect_db_homes_for(
                        db_client, comp_id, vm_cluster_id=vc.id,
                        issues=issues, service="exascale", region=region,
                    )
                    vault.vm_clusters.append(cluster)
            except OCI_CALL_ERRORS as e:
                log.debug("Failed to list Exascale VM clusters for vault %s: %s",
                          v.id, _issue_message(e))
                issues.record(e, service="exascale", operation="list_exadb_vm_clusters",
                              region=region, scope=v.id)
            vaults.append(vault)

    if vaults:
        total_clusters = sum(len(v.vm_clusters) for v in vaults)
        err_console.print(
            f"  Found [bold]{len(vaults)}[/bold] Exascale vault(s) "
            f"with [bold]{total_clusters}[/bold] VM cluster(s)"
        )
    return vaults


def _adb_from_oci(d, comp_id: str, comp_name: str, subnet_cache: dict,
                  network_client, is_dedicated: bool, container_id: str = "",
                  region: str = "N/A", *, issues: ScanIssueLog,
                  scan_region: str) -> "AutonomousDB":
    """Build an AutonomousDB dataclass from an OCI AutonomousDatabase response object."""
    # Compute: ECPU uses compute_count; OCPU uses cpu_core_count / ocpu_count
    compute_model = _s(getattr(d, "compute_model", None))
    cpu_core_count = _s(getattr(d, "cpu_core_count", None))
    compute_count_raw = getattr(d, "compute_count", None)
    compute_count = _s(compute_count_raw) if compute_count_raw is not None else cpu_core_count

    # Backup
    backup_retention = _s(getattr(d, "backup_retention_period_in_days", None))
    backup_cfg = getattr(d, "backup_config", None)
    backup_dest = _s(getattr(backup_cfg, "manual_backup_type", None)) if backup_cfg else "AUTOMATIC"

    # Network
    subnet_id = getattr(d, "subnet_id", None) or ""
    subnet_name = "N/A"
    if subnet_id:
        if subnet_id not in subnet_cache:
            try:
                s = network_client.get_subnet(subnet_id).data
                subnet_cache[subnet_id] = _s(s.display_name)
            except OCI_CALL_ERRORS as e:
                log.debug("Failed to get subnet %s: %s", subnet_id, _issue_message(e))
                issues.record(e, service="adb", operation="get_subnet",
                              region=scan_region, scope=subnet_id)
                subnet_cache[subnet_id] = subnet_id
        subnet_name = subnet_cache[subnet_id]

    private_ep = _s(getattr(d, "private_endpoint", None))
    private_ep_ip = _s(getattr(d, "private_endpoint_ip", None))

    # Maintenance
    maint_begin = _format_date(getattr(d, "time_maintenance_begin", None))
    maint_end = _format_date(getattr(d, "time_maintenance_end", None))
    maint_type = _s(getattr(d, "autonomous_maintenance_schedule_type", None))

    # Encryption
    kms_key = getattr(d, "kms_key_id", None)
    encryption_type = "CUSTOMER_MANAGED" if kms_key else "ORACLE_MANAGED"

    # Character set (combine char / nchar like Base DB)
    char_set = _s(getattr(d, "character_set", None))
    nchar_set = _s(getattr(d, "ncharacter_set", None))
    character_set = f"{char_set} / {nchar_set}" if char_set not in ("N/A", "") else "N/A"

    # Open mode
    open_mode = _s(getattr(d, "open_mode", None))

    # Availability domain
    availability_domain = _s(getattr(d, "availability_domain", None))

    # Auto start/stop schedule
    scheduled_operations = []
    for op in (getattr(d, "scheduled_operations", None) or []):
        day = _s(getattr(getattr(op, "day_of_week", None), "name", None))
        start = _s(getattr(op, "scheduled_start_time", None))
        stop = _s(getattr(op, "scheduled_stop_time", None))
        scheduled_operations.append({"day": day, "start": start, "stop": stop})

    # Connection strings
    conn_strings: dict = {}
    cs = getattr(d, "connection_strings", None)
    if cs and getattr(cs, "all_connection_strings", None):
        conn_strings = dict(cs.all_connection_strings)

    # Tool configuration: URLs from connection_urls + status from db_tools_details
    # OCI enum names in db_tools_details → display name used in url_map
    _OCI_TOOL_NAME = {
        "APEX":              "APEX",
        "DATABASE_ACTIONS":  "Database Actions",
        "GRAPH_STUDIO":      "Graph Studio",
        "OML":               "Machine Learning",
        "ORDS":              "ORDS",
        "DATA_TRANSFORMS":   "Data Transforms",
        "MONGODB_API":       "MongoDB API",
    }
    db_tools: dict = {}
    conn_urls = getattr(d, "connection_urls", None)
    url_map = {
        "APEX":               "apex_url",
        "Database Actions":   "sql_dev_web_url",
        "Graph Studio":       "graph_studio_url",
        "Machine Learning":   "machine_learning_user_management_url",
        "ORDS":               "ords_url",
        "Data Transforms":    "database_transforms_url",
        "MongoDB API":        "mongo_db_url",
    }
    for tool_name, url_attr in url_map.items():
        url = _s(getattr(conn_urls, url_attr, None)) if conn_urls else "N/A"
        db_tools[tool_name] = {"status": "N/A", "url": url}
    for tool in (getattr(d, "db_tools_details", None) or []):
        tname = _s(getattr(tool, "name", None))
        is_enabled = getattr(tool, "is_enabled", None)
        tstatus = "Enabled" if is_enabled else ("Disabled" if is_enabled is not None else "N/A")
        display_name = _OCI_TOOL_NAME.get(tname)
        if display_name and display_name in db_tools:
            db_tools[display_name]["status"] = tstatus

    return AutonomousDB(
        name=_s(d.display_name),
        region=region,
        db_id=d.id,
        db_name=_s(d.db_name),
        compartment_id=comp_id,
        compartment_name=comp_name,
        db_workload=_s(d.db_workload),
        lifecycle_state=_s(d.lifecycle_state),
        db_version=_s(getattr(d, "db_version", None)),
        cpu_core_count=cpu_core_count,
        compute_count=compute_count,
        compute_model=compute_model,
        data_storage_size_in_tbs=_s(getattr(d, "data_storage_size_in_tbs", None)),
        allocated_storage_tbs=_s(getattr(d, "allocated_storage_size_in_tbs", None)),
        is_auto_scaling_enabled=bool(getattr(d, "is_auto_scaling_enabled", False)),
        is_auto_scaling_for_storage_enabled=bool(
            getattr(d, "is_auto_scaling_for_storage_enabled", False)),
        is_dedicated=is_dedicated,
        license_model=_s(getattr(d, "license_model", None)),
        backup_retention_days=backup_retention,
        backup_destination=backup_dest,
        subnet_id=subnet_id,
        subnet_name=subnet_name,
        private_endpoint=private_ep,
        private_endpoint_ip=private_ep_ip,
        is_mtls_connection_required=bool(getattr(d, "is_mtls_connection_required", True)),
        is_access_control_enabled=bool(getattr(d, "is_access_control_enabled", False)),
        maintenance_schedule_type=maint_type,
        time_maintenance_begin=maint_begin,
        time_maintenance_end=maint_end,
        data_safe_status=_s(getattr(d, "data_safe_status", None)),
        encryption_type=encryption_type,
        character_set=character_set,
        open_mode=open_mode,
        availability_domain=availability_domain,
        scheduled_operations=scheduled_operations,
        connection_strings=conn_strings,
        db_tools=db_tools,
        time_created=_format_date(d.time_created),
        container_id=container_id,
    )


def collect_adb(db_client, network_client, compartment_ids: list,
                comp_name_map: dict, err_console, region: str = "N/A",
                mon_client=None, include_metrics: bool = False,
                hide_terminated: bool = True, *, issues: ScanIssueLog) -> tuple:
    """Collect AVM clusters (dedicated ADB) and serverless Autonomous Databases."""
    avm_clusters: list[CloudAutonomousVmCluster] = []
    adb_serverless: list[AutonomousDB] = []
    subnet_cache: dict = {}

    for comp_id in compartment_ids:
        comp_name = comp_name_map.get(comp_id, comp_id)
        # Dedicated ADB: AVM Cluster → Container → ADB
        try:
            resp = list_call_get_all_results(
                db_client.list_cloud_autonomous_vm_clusters,
                compartment_id=comp_id,
            )
            for avm in resp.data:
                if hide_terminated and _s(avm.lifecycle_state) == "TERMINATED":
                    continue
                cluster = CloudAutonomousVmCluster(
                    name=_s(avm.display_name),
                    region=region,
                    avm_cluster_id=avm.id,
                    compartment_id=comp_id,
                    compartment_name=comp_name,
                    exadata_infra_id=_s(getattr(avm, "cloud_exadata_infrastructure_id", None)),
                    lifecycle_state=_s(avm.lifecycle_state),
                    cpu_core_count=_s(getattr(avm, "cpu_core_count", None)),
                    memory_size_in_gbs=_s(getattr(avm, "memory_size_in_gbs", None)),
                    available_cpus=_s(getattr(avm, "available_cpus", None)),
                    time_created=_format_date(avm.time_created),
                )
                try:
                    cont_resp = list_call_get_all_results(
                        db_client.list_autonomous_container_databases,
                        compartment_id=comp_id,
                        cloud_autonomous_vm_cluster_id=avm.id,
                    )
                    for c in cont_resp.data:
                        container = AutonomousContainerDB(
                            name=_s(c.display_name),
                            container_id=c.id,
                            compartment_id=comp_id,
                            compartment_name=comp_name,
                            lifecycle_state=_s(c.lifecycle_state),
                            db_version=_s(getattr(c, "db_version", None)),
                            compute_model=_s(getattr(c, "compute_model", None)),
                            available_cpus=_s(getattr(c, "available_cpus", None)),
                            total_cpus=_s(getattr(c, "total_cpus", None)),
                            time_created=_format_date(c.time_created),
                            avm_cluster_id=avm.id,
                        )
                        try:
                            db_resp = list_call_get_all_results(
                                db_client.list_autonomous_databases,
                                compartment_id=comp_id,
                                autonomous_container_database_id=c.id,
                            )
                            for d in db_resp.data:
                                db_obj = _adb_from_oci(
                                    d, comp_id, comp_name, subnet_cache, network_client,
                                    is_dedicated=True, container_id=c.id,
                                    issues=issues, scan_region=region,
                                )
                                if include_metrics and mon_client:
                                    db_obj.metrics = collect_metrics(
                                        mon_client, comp_id, d.id,
                                        namespace="oci_autonomous_database",
                                        region=region, issues=issues,
                                    )
                                container.databases.append(db_obj)
                        except OCI_CALL_ERRORS as e:
                            log.debug("Failed to list ADBs for container %s: %s",
                                      c.id, _issue_message(e))
                            issues.record(e, service="adb", operation="list_autonomous_databases",
                                          region=region, scope=c.id)
                        cluster.containers.append(container)
                except OCI_CALL_ERRORS as e:
                    log.debug("Failed to list ACDs for AVM cluster %s: %s",
                              avm.id, _issue_message(e))
                    issues.record(e, service="adb",
                                  operation="list_autonomous_container_databases",
                                  region=region, scope=avm.id)
                avm_clusters.append(cluster)
        except OCI_CALL_ERRORS as e:
            log.debug("Failed to list AVM clusters in %s: %s", comp_id, _issue_message(e))
            issues.record(e, service="adb", operation="list_cloud_autonomous_vm_clusters",
                          region=region, scope=comp_name)

        # Serverless ADB (flat list — filter client-side; SDK has no is_dedicated kwarg)
        try:
            srv_resp = list_call_get_all_results(
                db_client.list_autonomous_databases,
                compartment_id=comp_id,
            )
            for d in srv_resp.data:
                if getattr(d, "is_dedicated", False):
                    continue  # dedicated ones already collected above
                if hide_terminated and _s(d.lifecycle_state) == "TERMINATED":
                    continue
                db_obj = _adb_from_oci(
                    d, comp_id, comp_name, subnet_cache, network_client,
                    is_dedicated=False, container_id="", region=region,
                    issues=issues, scan_region=region,
                )
                if include_metrics and mon_client:
                    db_obj.metrics = collect_metrics(
                        mon_client, comp_id, d.id,
                        namespace="oci_autonomous_database",
                        region=region, issues=issues,
                    )
                adb_serverless.append(db_obj)
        except OCI_CALL_ERRORS as e:
            log.debug("Failed to list serverless ADB in %s: %s", comp_id, _issue_message(e))
            issues.record(e, service="adb", operation="list_autonomous_databases",
                          region=region, scope=comp_name)

    # Deduplicate by OCID — OCI may return the same resource for both the
    # tenancy root and the sub-compartment that actually owns it.
    avm_clusters = list({c.avm_cluster_id: c for c in avm_clusters}.values())
    adb_serverless = list({d.db_id: d for d in adb_serverless}.values())

    if avm_clusters or adb_serverless:
        err_console.print(
            f"  Found [bold]{len(avm_clusters)}[/bold] AVM cluster(s), "
            f"[bold]{len(adb_serverless)}[/bold] serverless ADB(s)"
        )
    return avm_clusters, adb_serverless


def collect_base_db(db_client, network_client, compartment_ids: list,
                    comp_name_map: dict, err_console, region: str = "N/A",
                    mon_client=None, include_metrics: bool = False,
                    hide_terminated: bool = True, *, issues: ScanIssueLog) -> list:
    """Collect Base Database Systems with DB homes and databases."""
    systems: list[BaseDBSystem] = []
    subnet_cache: dict = {}

    def _get_subnet(subnet_id):
        if not subnet_id:
            return SubnetInfo()
        if subnet_id in subnet_cache:
            return subnet_cache[subnet_id]
        try:
            s = network_client.get_subnet(subnet_id).data
            info = SubnetInfo(name=_s(s.display_name), cidr_block=_s(s.cidr_block))
        except OCI_CALL_ERRORS as e:
            log.debug("Failed to get subnet %s: %s", subnet_id, _issue_message(e))
            issues.record(e, service="basedb", operation="get_subnet",
                          region=region, scope=subnet_id)
            info = SubnetInfo()
        subnet_cache[subnet_id] = info
        return info

    def _note(e, operation, scope):
        """Record a failed per-system call; a 400 means the call is unsupported there."""
        if isinstance(e, oci.exceptions.ServiceError) and e.status == 400:
            log.debug("Skipping %s (unsupported for %s): %s", operation, scope, e.message)
            return
        log.debug("Failed %s for %s: %s", operation, scope, _issue_message(e))
        issues.record(e, service="basedb", operation=operation, region=region, scope=scope)

    for comp_id in compartment_ids:
        try:
            resp = list_call_get_all_results(
                db_client.list_db_systems,
                compartment_id=comp_id,
            )
        except OCI_CALL_ERRORS as e:
            log.debug("Failed to list DB systems in %s: %s", comp_id, _issue_message(e))
            issues.record(e, service="basedb", operation="list_db_systems",
                          region=region, scope=comp_name_map.get(comp_id, comp_id))
            continue

        for s_data in resp.data:
            if hide_terminated and _s(s_data.lifecycle_state) == "TERMINATED":
                continue
            # storage_volume_performance_mode is often omitted in list responses;
            # fall back to get_db_system to obtain the full detail.
            perf_mode = getattr(s_data, "storage_volume_performance_mode", None)
            if perf_mode is None:
                try:
                    perf_mode = getattr(
                        db_client.get_db_system(s_data.id).data,
                        "storage_volume_performance_mode", None
                    )
                except OCI_CALL_ERRORS as e:
                    log.debug("Failed to get DB system %s: %s", s_data.id, _issue_message(e))
                    issues.record(e, service="basedb", operation="get_db_system",
                                  region=region, scope=s_data.id)

            subnet = _get_subnet(getattr(s_data, "subnet_id", None))
            system = BaseDBSystem(
                name=_s(s_data.display_name),
                region=region,
                system_id=s_data.id,
                compartment_id=comp_id,
                compartment_name=comp_name_map.get(comp_id, comp_id),
                shape=_s(s_data.shape),
                lifecycle_state=_s(s_data.lifecycle_state),
                availability_domain=_s(s_data.availability_domain),
                cpu_core_count=_s(getattr(s_data, "cpu_core_count", None)),
                memory_size_in_gbs=_s(getattr(s_data, "memory_size_in_gbs", None)),
                node_count=_s(getattr(s_data, "node_count", None)),
                hostname=_s(getattr(s_data, "hostname", None)),
                domain=_s(getattr(s_data, "domain", None)),
                scan_dns_name=_s(getattr(s_data, "scan_dns_name", None)),
                database_edition=_s(getattr(s_data, "database_edition", None)),
                license_model=_s(getattr(s_data, "license_model", None)),
                data_storage_size_in_gbs=_s(getattr(s_data, "data_storage_size_in_gbs", None)),
                reco_storage_size_in_gbs=_s(getattr(s_data, "reco_storage_size_in_gb", None)),
                time_zone=_s(getattr(s_data, "time_zone", None)),
                storage_volume_performance_mode=_s(perf_mode),
                subnet_name=subnet.name,
                **dict(zip(
                    ("maintenance_preference", "maintenance_patching_mode", "maintenance_window_schedule"),
                    _fmt_maintenance_window(getattr(s_data, "maintenance_window", None))
                )),
                time_created=_format_date(s_data.time_created),
            )
            system.db_homes = _collect_db_homes_for(
                db_client, comp_id, db_system_id=s_data.id,
                issues=issues, service="basedb", region=region,
            )

            # DB Nodes
            ip_cache: dict = {}
            def _resolve_ip(ip_id):
                if not ip_id or ip_id == "N/A":
                    return "N/A"
                if ip_id in ip_cache:
                    return ip_cache[ip_id]
                try:
                    addr = network_client.get_private_ip(ip_id).data.ip_address
                    ip_cache[ip_id] = _s(addr)
                except OCI_CALL_ERRORS as e:
                    log.debug("Failed to get private IP %s: %s", ip_id, _issue_message(e))
                    issues.record(e, service="basedb", operation="get_private_ip",
                                  region=region, scope=ip_id)
                    ip_cache[ip_id] = "N/A"
                return ip_cache[ip_id]

            try:
                nodes_resp = list_call_get_all_results(
                    db_client.list_db_nodes,
                    compartment_id=comp_id,
                    db_system_id=s_data.id,
                )
                for n in nodes_resp.data:
                    system.db_nodes.append(DBNodeInfo(
                        hostname=_s(getattr(n, "hostname", None)),
                        lifecycle_state=_s(n.lifecycle_state),
                        fault_domain=_s(getattr(n, "fault_domain", None)),
                        cpu_core_count=_s(getattr(n, "cpu_core_count", None)),
                        memory_size_in_gbs=_s(getattr(n, "memory_size_in_gbs", None)),
                        ip_address=_resolve_ip(getattr(n, "host_ip_id", None)),
                        backup_ip_address=_resolve_ip(getattr(n, "backup_ip_id", None)),
                        software_storage_gb=_s(getattr(n, "software_storage_size_in_gb", None)),
                    ))
            except OCI_CALL_ERRORS as e:  # scan-issue: ignore (400 = unsupported call; _note records the rest)
                _note(e, "list_db_nodes", s_data.id)

            # Available patches (OS/GI/DB)
            try:
                patch_resp = list_call_get_all_results(
                    db_client.list_db_system_patches,
                    s_data.id,
                )
                for p in patch_resp.data:
                    avail = [a for a in (getattr(p, "available_actions", None) or []) if a]
                    system.available_patches.append(BaseDBPatch(
                        version=_s(getattr(p, "version", None)),
                        description=_s(getattr(p, "description", None)),
                        patch_type=_s(getattr(p, "patch_type", None)),
                        last_action=_s(getattr(p, "last_action", None)),
                        available_actions=", ".join(avail) if avail else "N/A",
                        time_released=_format_date(getattr(p, "time_released", None)),
                    ))
            except OCI_CALL_ERRORS as e:  # scan-issue: ignore (400 = unsupported call; _note records the rest)
                _note(e, "list_db_system_patches", s_data.id)

            # Patch history
            try:
                hist_resp = list_call_get_all_results(
                    db_client.list_db_system_patch_history_entries,
                    s_data.id,
                )
                for h in hist_resp.data:
                    system.patch_history.append(BaseDBPatchHistory(
                        patch_id=_s(getattr(h, "patch_id", None)),
                        patch_type=_s(getattr(h, "patch_type", None)),
                        description=_s(getattr(h, "lifecycle_details", None)),
                        action=_s(getattr(h, "action", None)),
                        lifecycle_state=_s(h.lifecycle_state),
                        time_started=_format_date(getattr(h, "time_started", None)),
                        time_ended=_format_date(getattr(h, "time_ended", None)),
                    ))
            except OCI_CALL_ERRORS as e:  # scan-issue: ignore (400 = unsupported call; _note records the rest)
                _note(e, "list_db_system_patch_history_entries", s_data.id)

            # Available OS/GI upgrades
            try:
                upg_resp = list_call_get_all_results(
                    db_client.list_db_system_upgrades,
                    s_data.id,
                )
                for u in upg_resp.data:
                    system.available_upgrades.append(BaseDBUpgrade(
                        component=_s(getattr(u, "component", None)),
                        os_version=_s(getattr(u, "os_version", None)),
                        gi_version=_s(getattr(u, "gi_version", None)),
                    ))
            except OCI_CALL_ERRORS as e:  # scan-issue: ignore (400 = unsupported call; _note records the rest)
                _note(e, "list_db_system_upgrades", s_data.id)

            # Upgrade history
            try:
                uphist_resp = list_call_get_all_results(
                    db_client.list_db_system_upgrade_history_entries,
                    s_data.id,
                )
                for uh in uphist_resp.data:
                    system.upgrade_history.append(BaseDBUpgradeHistory(
                        action=_s(getattr(uh, "action", None)),
                        lifecycle_state=_s(uh.lifecycle_state),
                        time_started=_format_date(getattr(uh, "time_started", None)),
                        time_ended=_format_date(getattr(uh, "time_ended", None)),
                    ))
            except OCI_CALL_ERRORS as e:  # scan-issue: ignore (400 = unsupported call; _note records the rest)
                _note(e, "list_db_system_upgrade_history_entries", s_data.id)

            # 7-day usage metrics (optional)
            if include_metrics and mon_client:
                system.metrics = collect_metrics(
                    mon_client, comp_id, s_data.id,
                    namespace="oci_database", region=region, issues=issues,
                )

            systems.append(system)

    # Deduplicate by OCID — same OCI cross-compartment API quirk as ADB.
    systems = list({s.system_id: s for s in systems}.values())

    if systems:
        err_console.print(f"  Found [bold]{len(systems)}[/bold] Base DB system(s)")
    return systems


# ---------------------------------------------------------------------------
# Text Renderer (Rich)
# ---------------------------------------------------------------------------

def render_text(infras, exascale_vaults, avm_clusters, adb_serverless, base_systems,
                output_file: str | None, console: Console, tenancy_name: str = "",
                cost_map: dict | None = None, resource_cost_map: dict | None = None,
                issues: "ScanIssueLog | None" = None):
    """Render all collected database types using Rich tables, panels, and trees."""
    fout = open(output_file, "w") if output_file else None
    try:
        target = Console(file=fout, theme=THEME, force_terminal=False, width=120) if fout else console

        now = datetime.now().strftime("%d-%b-%Y %H:%M:%S")
        tenancy_line = f"\nTenancy: {tenancy_name}" if tenancy_name else ""
        target.print(Panel(
            f"[bold]Oracle Database Cloud Report[/bold]  —  {now}{tenancy_line}",
            style="bold blue", expand=True,
        ))

        if issues is not None:
            _render_issues_text(issues, target)

        # --- Exadata ---
        if infras:
            for infra in infras:
                _render_infra_text(infra, target)
        else:
            target.print("[dim]No Exadata Cloud Infrastructure found.[/dim]")

        # --- Exascale ---
        if exascale_vaults:
            for vault in exascale_vaults:
                _render_exascale_vault_text(vault, target)
        else:
            target.print("[dim]No Exascale storage vaults found.[/dim]")

        # --- Autonomous DB ---
        if avm_clusters or adb_serverless:
            _render_adb_text(avm_clusters, adb_serverless, target)
        else:
            target.print("[dim]No Autonomous Databases found.[/dim]")

        # --- Base Database ---
        if base_systems:
            for system in base_systems:
                _render_base_db_text(system, target)
        else:
            target.print("[dim]No Base Database systems found.[/dim]")

        # --- Cost Summary (only when --include-costs was used) ---
        costs_failed = _has_cost_issue(issues)
        if cost_map or resource_cost_map or costs_failed:
            infra_map = _build_compartment_infra_map(
                infras, exascale_vaults, avm_clusters, adb_serverless, base_systems)
            _render_cost_section_text(cost_map or {}, infra_map, target,
                                      infras=infras, resource_cost_map=resource_cost_map or {},
                                      costs_unavailable=costs_failed)
    finally:
        if fout:
            fout.close()


def _render_issues_text(issues: "ScanIssueLog", console: Console):
    """Scan issues: grouped summary table (the full list is in JSON/XLSX/HTML)."""
    console.print(Panel(f"[bold]{ISSUES_TITLE}[/bold]",
                        style="bold red" if len(issues) else "bold green", expand=True))
    if len(issues) == 0:
        console.print(ISSUES_COMPLETE)
        return
    console.print(_issues_lead(issues))
    tbl = Table(box=box.SIMPLE_HEAVY, show_header=True, header_style="bold magenta")
    for h in ISSUE_SUMMARY_HEADERS:
        tbl.add_column(h, justify="right" if h == "Count" else "left")
    for r in issues.summary():
        tbl.add_row(r["service"], r["operation"], r["status"], str(r["count"]),
                    ", ".join(r["regions"]), r["example_scope"])
    console.print(tbl)


def _render_exascale_vault_text(vault: ExascaleStorageVault, console: Console):
    tbl = Table(show_header=False, box=None, padding=(0, 2))
    tbl.add_column("Label", style="info.label", no_wrap=True)
    tbl.add_column("Value")
    tbl.add_row("Compartment", vault.compartment_id)
    tbl.add_row("Availability Domain", vault.availability_domain)
    tbl.add_row("State", Text(vault.lifecycle_state, style=_state_style(vault.lifecycle_state)))
    tbl.add_row("Total Storage (GB)", vault.total_storage_gb)
    tbl.add_row("Free Storage (GB)", vault.free_storage_gb)
    tbl.add_row("VM Clusters", vault.vm_cluster_count)
    tbl.add_row("Created", f"[dim]{vault.time_created}[/dim]")
    console.print(Panel(tbl, title=f"[bold blue]Exascale Vault: {vault.name}[/bold blue]",
                        border_style="blue"))

    for cluster in vault.vm_clusters:
        c_tbl = Table(show_header=False, box=None, padding=(0, 2))
        c_tbl.add_column("Label", style="info.label", no_wrap=True)
        c_tbl.add_column("Value")
        c_tbl.add_row("State", Text(cluster.lifecycle_state,
                                    style=_state_style(cluster.lifecycle_state)))
        c_tbl.add_row("GI Version", cluster.gi_version)
        c_tbl.add_row("System Version", cluster.system_version)
        c_tbl.add_row("OCPUs", cluster.cpu_core_count)
        c_tbl.add_row("Memory (GB)", cluster.memory_gb)
        c_tbl.add_row("Nodes", cluster.node_count)
        c_tbl.add_row("Created", f"[dim]{cluster.time_created}[/dim]")
        console.print(Panel(c_tbl,
                            title=f"[bold]Exascale VM Cluster: {cluster.name}[/bold]",
                            border_style="cyan"))
        if cluster.db_homes:
            tree = Tree("[bold]Database Details[/bold]", guide_style="dim")
            for home in cluster.db_homes:
                hb = tree.add(f"[bold]DB Home:[/bold] {home.name}  [cyan](v{home.db_version})[/cyan]")
                for db in home.databases:
                    hb.add(Text.assemble(
                        ("Database: ", "bold"), db.name, "  State: ",
                        Text(db.lifecycle_state, style=_state_style(db.lifecycle_state)),
                    ))
            console.print(Panel(tree, border_style="green"))


def _render_metrics_text_panel(m: ResourceMetrics, console: Console,
                                include_memory: bool = False):
    """Render a 7-day usage metrics panel in magenta."""
    tbl = Table(show_header=False, box=None, padding=(0, 2))
    tbl.add_column("Label", style="info.label", no_wrap=True)
    tbl.add_column("Value")

    def _pct(avg, peak):
        parts = []
        if avg is not None:
            parts.append(f"avg: {avg}%")
        if peak is not None:
            parts.append(f"peak: {peak}%")
        return "  ".join(parts) if parts else "N/A"

    tbl.add_row("CPU Utilisation", _pct(m.avg_cpu_pct, m.max_cpu_pct))
    if include_memory:
        tbl.add_row("Memory Util.", _pct(m.avg_mem_pct, m.max_mem_pct))
    tbl.add_row("Storage Util.", _pct(m.avg_storage_pct, None))
    if m.max_storage_gb is not None:
        tbl.add_row("Storage Used", f"peak: {m.max_storage_gb} GB")

    console.print(Panel(tbl, title="[bold]7-Day Usage Metrics[/bold]",
                        border_style="magenta"))


def _build_infra_resource_cost(infra, resource_cost_map: dict) -> dict | None:
    """Aggregate per-resource cost entries for one Exadata infrastructure (totals only).

    Combines costs for the infrastructure OCID (Infrastructure/Storage SKUs) and all
    VM cluster OCIDs under it (Database/OCPUs SKUs).  Returns a dict:
        {"daily": {cat: float}, "30d": {cat: float}, "currency": str}
    or None when no data is available for this infrastructure.
    """
    cats = [cat for cat, _ in EXADATA_COST_CATEGORIES]
    merged: dict = {"daily": {c: 0.0 for c in cats},
                    "30d":   {c: 0.0 for c in cats},
                    "currency": "USD"}
    found = False
    for rid in [infra.infra_id] + [vm.vm_cluster_id for vm in infra.vm_clusters]:
        entry = resource_cost_map.get(rid)
        if not entry:
            continue
        found = True
        merged["currency"] = entry["currency"]
        for window in ("daily", "30d"):
            for cat in cats:
                merged[window][cat] += entry[window].get(cat, 0.0)
    return merged if found else None


def _build_infra_cost_rows(infra, resource_cost_map: dict) -> list[dict] | None:
    """Return per-resource cost rows for one Exadata infrastructure.

    Returns a list of row dicts (or None if no data found):
      - Infra-level rows: vm_cluster_name=None, category=cat, daily=float, 30d=float
      - VM cluster rows:  vm_cluster_name=str, category=cat, daily=float, 30d=float
    Each dict has keys: vm_cluster_name, category, daily, "30d", currency.
    Infra-level costs (Infrastructure/Storage) are aggregated into one row set.
    Per-VM-cluster costs (Database/OCPUs) produce one row per VM cluster.
    """
    cats = [cat for cat, _ in EXADATA_COST_CATEGORIES]
    rows: list[dict] = []
    currency = "USD"
    found = False

    # Infra-level costs (bills against infra OCID: Infrastructure + Storage SKUs)
    infra_entry = resource_cost_map.get(infra.infra_id)
    if infra_entry:
        found = True
        currency = infra_entry["currency"]
        for cat in cats:
            d = infra_entry["daily"].get(cat, 0.0)
            m = infra_entry["30d"].get(cat, 0.0)
            if d or m:
                rows.append({"vm_cluster_name": None, "category": cat,
                             "daily": d, "30d": m, "currency": currency})

    # Per-VM-cluster costs (bills against VM cluster OCID: Database/OCPUs SKUs)
    for vm in infra.vm_clusters:
        vm_entry = resource_cost_map.get(vm.vm_cluster_id)
        if not vm_entry:
            continue
        found = True
        currency = vm_entry["currency"]
        for cat in cats:
            d = vm_entry["daily"].get(cat, 0.0)
            m = vm_entry["30d"].get(cat, 0.0)
            if d or m:
                rows.append({"vm_cluster_name": vm.name, "category": cat,
                             "daily": d, "30d": m, "currency": currency})

    return rows if found else None


def _render_cost_section_text(cost_map: dict, infra_map: dict, console: Console,
                              infras: list | None = None,
                              resource_cost_map: dict | None = None,
                              costs_unavailable: bool = False):
    """Render the standalone Cost Summary section for text (Rich) output."""
    if not cost_map and not resource_cost_map and not costs_unavailable:
        return

    console.print()
    console.print(Panel("[bold]Cost Summary[/bold]  —  OCI Usage API",
                        style="bold magenta", expand=True))
    if costs_unavailable:
        console.print(COST_UNAVAILABLE)

    # --- Per-infrastructure Exadata cost breakdown (resource OCID grouping) ---
    if resource_cost_map and infras:
        console.print("\n[bold cyan]Per-Infrastructure Cost (Exadata SKUs)[/bold cyan]")
        tbl = Table(box=box.SIMPLE_HEAVY, show_header=True,
                    header_style="bold magenta", show_edge=True)
        tbl.add_column("Infrastructure", no_wrap=True, min_width=24)
        tbl.add_column("VM Cluster",     no_wrap=True, min_width=20)
        tbl.add_column("Category",       no_wrap=True, min_width=16)
        tbl.add_column("Daily (USD)",    justify="right", min_width=14)
        tbl.add_column("30-Day (USD)",   justify="right", min_width=14)
        for infra in infras:
            rows = _build_infra_cost_rows(infra, resource_cost_map)
            if rows is None:
                continue
            currency = rows[0]["currency"] if rows else "USD"
            tbl.columns[3].header = f"Daily ({currency})"
            tbl.columns[4].header = f"30-Day ({currency})"
            first = True
            total_d = total_m = 0.0
            for r in rows:
                vm_label = r["vm_cluster_name"] or "—"
                tbl.add_row(
                    infra.name if first else "",
                    vm_label,
                    r["category"],
                    f"{r['daily']:,.2f}",
                    f"{r['30d']:,.2f}",
                )
                first = False
                total_d += r["daily"]
                total_m += r["30d"]
            tbl.add_row("", "", "[bold]TOTAL[/bold]",
                        f"[bold]{total_d:,.2f}[/bold]",
                        f"[bold]{total_m:,.2f}[/bold]")
            tbl.add_section()
        console.print(tbl)

    # --- Compartment-level SKU detail ---
    for comp_id, entries in cost_map.items():
        if not entries:
            continue
        currency  = entries[0].currency
        comp_name = entries[0].compartment_name or comp_id

        console.print(f"\n[bold cyan]Compartment:[/bold cyan] {comp_name}")

        members = infra_map.get(comp_id, [])
        if members:
            console.print("  [dim]Infrastructures in this compartment:[/dim]")
            for m in members:
                console.print(f"    • {m}")
        else:
            console.print("  [dim](No collected infrastructures in this compartment)[/dim]")

        tbl = Table(box=box.SIMPLE_HEAVY, show_header=True,
                    header_style="bold magenta", show_edge=True)
        tbl.add_column("SKU Part #",         style="info.label", no_wrap=True, min_width=14)
        tbl.add_column("SKU Name",           no_wrap=False, min_width=32)
        tbl.add_column("Service",            no_wrap=True,  min_width=14)
        tbl.add_column(f"Daily ({currency})",  justify="right", min_width=14)
        tbl.add_column(f"30-Day ({currency})", justify="right", min_width=14)

        for e in entries:
            tbl.add_row(
                e.sku_part_number,
                e.sku_name,
                e.service,
                f"{e.cost_daily:,.2f}",
                f"{e.cost_30d:,.2f}",
            )
        total_daily = sum(e.cost_daily for e in entries)
        total_30d   = sum(e.cost_30d   for e in entries)
        tbl.add_section()
        tbl.add_row(
            "[bold]TOTAL[/bold]", "", "",
            f"[bold]{total_daily:,.2f}[/bold]",
            f"[bold]{total_30d:,.2f}[/bold]",
        )
        console.print(tbl)


def _adb_text_panel(db: "AutonomousDB") -> Table:
    """Build a Rich table of ADB details (used by both dedicated and serverless)."""
    tbl = Table(show_header=False, box=None, padding=(0, 2))
    tbl.add_column("Label", style="info.label", no_wrap=True)
    tbl.add_column("Value")
    tbl.add_row("State", Text(db.lifecycle_state, style=_state_style(db.lifecycle_state)))
    tbl.add_row("Compartment", db.compartment_name or db.compartment_id)
    tbl.add_row("DB Name", db.db_name)
    tbl.add_row("Workload", db.db_workload)
    tbl.add_row("Version", db.db_version)
    tbl.add_row("Compute Model", db.compute_model)
    if db.compute_model and db.compute_model.upper() == "ECPU":
        tbl.add_row("ECPUs", db.compute_count)
    else:
        tbl.add_row("OCPUs", db.cpu_core_count)
    tbl.add_row("Storage (TB)", db.data_storage_size_in_tbs)
    tbl.add_row("Allocated Storage (TB)", db.allocated_storage_tbs)
    tbl.add_row("CPU Auto-Scale", str(db.is_auto_scaling_enabled))
    tbl.add_row("Storage Auto-Scale", str(db.is_auto_scaling_for_storage_enabled))
    tbl.add_row("License", db.license_model)
    tbl.add_row("Backup Retention (days)", db.backup_retention_days)
    tbl.add_row("Backup Destination", db.backup_destination)
    if db.subnet_name and db.subnet_name != "N/A":
        tbl.add_row("Subnet", db.subnet_name)
    if db.private_endpoint and db.private_endpoint != "N/A":
        tbl.add_row("Private Endpoint", db.private_endpoint)
        tbl.add_row("Private Endpoint IP", db.private_endpoint_ip)
    tbl.add_row("mTLS Required", str(db.is_mtls_connection_required))
    tbl.add_row("Access Control", str(db.is_access_control_enabled))
    tbl.add_row("Maintenance Schedule", db.maintenance_schedule_type)
    if db.time_maintenance_begin and db.time_maintenance_begin != "N/A":
        tbl.add_row("Next Maintenance", db.time_maintenance_begin)
        tbl.add_row("Maintenance End", db.time_maintenance_end)
    tbl.add_row("Data Safe", db.data_safe_status)
    tbl.add_row("Encryption", db.encryption_type)
    if db.character_set != "N/A":
        tbl.add_row("Character Set", db.character_set)
    if db.open_mode != "N/A":
        tbl.add_row("Open Mode", db.open_mode)
    if db.availability_domain != "N/A":
        tbl.add_row("Availability Domain", db.availability_domain)
    if db.scheduled_operations:
        schedule_str = "; ".join(
            f"{op['day']} {op.get('start', '?')}\u2013{op.get('stop', '?')}"
            for op in db.scheduled_operations
        )
        tbl.add_row("Auto Start/Stop", schedule_str)
    if db.db_tools:
        tbl.add_row("Tool Configuration", ", ".join(
            f"{name}: {info.get('status', 'N/A')}" for name, info in db.db_tools.items()
            if info.get("status", "N/A") not in ("N/A", "None", "")
        ) or "N/A")
    tbl.add_row("Created", f"[dim]{db.time_created}[/dim]")
    return tbl


def _render_adb_text(avm_clusters: list, adb_serverless: list, console: Console):
    # Dedicated AVM clusters
    for avm in avm_clusters:
        tbl = Table(show_header=False, box=None, padding=(0, 2))
        tbl.add_column("Label", style="info.label", no_wrap=True)
        tbl.add_column("Value")
        tbl.add_row("State", Text(avm.lifecycle_state, style=_state_style(avm.lifecycle_state)))
        tbl.add_row("Compartment", avm.compartment_name or avm.compartment_id)
        tbl.add_row("OCPUs", avm.cpu_core_count)
        tbl.add_row("Available CPUs", avm.available_cpus)
        tbl.add_row("Memory (GB)", avm.memory_size_in_gbs)
        tbl.add_row("Created", f"[dim]{avm.time_created}[/dim]")
        console.print(Panel(tbl,
                            title=f"[bold blue]AVM Cluster: {avm.name}[/bold blue]",
                            border_style="blue"))
        for container in avm.containers:
            c_tbl = Table(show_header=False, box=None, padding=(0, 2))
            c_tbl.add_column("Label", style="info.label", no_wrap=True)
            c_tbl.add_column("Value")
            c_tbl.add_row("State", Text(container.lifecycle_state,
                                        style=_state_style(container.lifecycle_state)))
            c_tbl.add_row("DB Version", container.db_version)
            c_tbl.add_row("Compute Model", container.compute_model)
            c_tbl.add_row("Total CPUs", container.total_cpus)
            c_tbl.add_row("Available CPUs", container.available_cpus)
            c_tbl.add_row("Created", f"[dim]{container.time_created}[/dim]")
            console.print(Panel(c_tbl,
                                title=f"[bold]Container DB: {container.name}[/bold]",
                                border_style="cyan"))
            for db in container.databases:
                console.print(Panel(_adb_text_panel(db),
                                    title=f"[bold]ADB: {db.name}[/bold]",
                                    border_style="green"))
                if db.metrics is not None:
                    _render_metrics_text_panel(db.metrics, console)

    # Serverless ADB — per-record panels
    for db in adb_serverless:
        console.print(Panel(_adb_text_panel(db),
                            title=f"[bold blue]ADB-S: {db.name}[/bold blue]",
                            border_style="blue"))
        if db.metrics is not None:
            _render_metrics_text_panel(db.metrics, console)


def _render_base_db_text(system: BaseDBSystem, console: Console):
    tbl = Table(show_header=False, box=None, padding=(0, 2))
    tbl.add_column("Label", style="info.label", no_wrap=True)
    tbl.add_column("Value")
    tbl.add_row("Compartment", system.compartment_id)
    tbl.add_row("Shape", system.shape)
    tbl.add_row("Availability Domain", system.availability_domain)
    tbl.add_row("State", Text(system.lifecycle_state, style=_state_style(system.lifecycle_state)))
    tbl.add_row("CPU Cores", system.cpu_core_count)
    tbl.add_row("Memory (GB)", system.memory_size_in_gbs)
    tbl.add_row("Nodes", system.node_count)
    tbl.add_row("Edition", system.database_edition)
    tbl.add_row("License", system.license_model)
    tbl.add_row("Hostname", system.hostname)
    tbl.add_row("SCAN DNS", system.scan_dns_name)
    tbl.add_row("Subnet", system.subnet_name)
    tbl.add_row("Data Storage (GB)", system.data_storage_size_in_gbs)
    tbl.add_row("RECO Storage (GB)", system.reco_storage_size_in_gbs)
    try:
        total_gb = int(float(system.data_storage_size_in_gbs)) + int(float(system.reco_storage_size_in_gbs))
        tbl.add_row("Total Storage (GB)", str(total_gb))
    except (ValueError, TypeError):
        pass
    tbl.add_row("Storage Performance", system.storage_volume_performance_mode)
    tbl.add_row("Time Zone", system.time_zone)
    tbl.add_row("Maintenance Preference", system.maintenance_preference)
    tbl.add_row("Patching Mode", system.maintenance_patching_mode)
    if system.maintenance_window_schedule != "N/A":
        tbl.add_row("Maintenance Schedule", system.maintenance_window_schedule)
    tbl.add_row("Created", f"[dim]{system.time_created}[/dim]")
    console.print(Panel(tbl, title=f"[bold blue]DB System: {system.name}[/bold blue]",
                        border_style="blue"))

    # 7-day metrics panel (optional)
    if system.metrics is not None:
        _render_metrics_text_panel(system.metrics, console)

    # DB Nodes table
    if system.db_nodes:
        node_tbl = Table(title="DB Nodes", box=box.SIMPLE_HEAVY, show_header=True,
                         header_style="bold magenta", expand=False)
        node_tbl.add_column("Hostname", no_wrap=True)
        node_tbl.add_column("State", no_wrap=True)
        node_tbl.add_column("Fault Domain")
        node_tbl.add_column("CPUs", justify="right")
        node_tbl.add_column("Mem (GB)", justify="right")
        node_tbl.add_column("IP")
        node_tbl.add_column("Backup IP")
        for n in system.db_nodes:
            node_tbl.add_row(
                n.hostname,
                Text(n.lifecycle_state, style=_state_style(n.lifecycle_state)),
                n.fault_domain,
                str(n.cpu_core_count), str(n.memory_size_in_gbs),
                n.ip_address, n.backup_ip_address,
            )
        console.print(node_tbl)

    if system.db_homes:
        tree = Tree("[bold]Database Details[/bold]", guide_style="dim")
        for home in system.db_homes:
            hb = tree.add(f"[bold]DB Home:[/bold] {home.name}  [cyan](v{home.db_version})[/cyan]")
            for db in home.databases:
                db_br = hb.add(Text.assemble(
                    ("Database: ", "bold"), db.name,
                    f"  ({db.db_unique_name})" if db.db_unique_name not in (db.name, "N/A") else "",
                    "  State: ",
                    Text(db.lifecycle_state, style=_state_style(db.lifecycle_state)),
                    f"  Charset: {db.character_set}",
                ))
                db_br.add(f"[dim]Encryption:[/dim] {db.encryption}")
                if db.backup_enabled != "N/A":
                    db_br.add(f"[dim]Backup:[/dim] enabled={db.backup_enabled}"
                              f"  Window: {db.backup_window}"
                              f"  Retention: {db.recovery_window_days} days")
        console.print(Panel(tree, border_style="green"))

    # Available patches
    if system.available_patches:
        pat_tbl = Table(title="Available Patches", box=box.SIMPLE_HEAVY, show_header=True,
                        header_style="bold yellow", expand=False)
        pat_tbl.add_column("Version")
        pat_tbl.add_column("Type")
        pat_tbl.add_column("Description")
        pat_tbl.add_column("Available Actions")
        pat_tbl.add_column("Released")
        for p in system.available_patches:
            pat_tbl.add_row(p.version, p.patch_type, p.description,
                            p.available_actions, p.time_released)
        console.print(pat_tbl)

    # Patch history
    if system.patch_history:
        hist_tbl = Table(title="Patch History", box=box.SIMPLE_HEAVY, show_header=True,
                         header_style="bold cyan", expand=False)
        hist_tbl.add_column("Patch ID")
        hist_tbl.add_column("Description")
        hist_tbl.add_column("Action")
        hist_tbl.add_column("State")
        hist_tbl.add_column("Started")
        hist_tbl.add_column("Ended")
        for p in system.patch_history:
            hist_tbl.add_row(
                p.patch_id, p.description, p.action,
                Text(p.lifecycle_state, style=_state_style(p.lifecycle_state)),
                p.time_started, p.time_ended,
            )
        console.print(hist_tbl)

    # Available upgrades
    if system.available_upgrades:
        upg_tbl = Table(title="Available Upgrades", box=box.SIMPLE_HEAVY, show_header=True,
                        header_style="bold green", expand=False)
        upg_tbl.add_column("Component")
        upg_tbl.add_column("OS Version")
        upg_tbl.add_column("GI Version")
        for u in system.available_upgrades:
            upg_tbl.add_row(u.component, u.os_version, u.gi_version)
        console.print(upg_tbl)

    # Upgrade history
    if system.upgrade_history:
        ugh_tbl = Table(title="Upgrade History", box=box.SIMPLE_HEAVY, show_header=True,
                        header_style="bold blue", expand=False)
        ugh_tbl.add_column("Action")
        ugh_tbl.add_column("State")
        ugh_tbl.add_column("Started")
        ugh_tbl.add_column("Ended")
        for u in system.upgrade_history:
            ugh_tbl.add_row(
                u.action,
                Text(u.lifecycle_state, style=_state_style(u.lifecycle_state)),
                u.time_started, u.time_ended,
            )
        console.print(ugh_tbl)


def _render_infra_text(infra: ExadataInfrastructure, console: Console):
    tbl = Table(show_header=False, box=None, padding=(0, 2))
    tbl.add_column("Label", style="info.label", no_wrap=True)
    tbl.add_column("Value")

    tbl.add_row("Infrastructure", f"[bold]{infra.name}[/bold]")
    if infra.compartment_name:
        tbl.add_row("Compartment", infra.compartment_name)
    tbl.add_row("Shape", infra.shape)
    tbl.add_row("Created", f"[dim]{infra.time_created}[/dim]")
    tbl.add_row("Compute", f"{infra.compute_count} Nodes  |  {infra.max_cpu_count} OCPUs")
    tbl.add_row("Storage", f"{infra.storage_count} Nodes  |  {infra.storage_size_tb} TB  |  Server v{infra.storage_server_version}")
    tbl.add_row("DB Server Version", f"v{infra.db_server_version}")
    tbl.add_row("Customer Contacts", infra.customer_contacts)
    tbl.add_row("Availability Domain", infra.availability_domain)
    tbl.add_row("Subscription", infra.subscription_id)

    # Available updates
    updates = []
    if infra.monthly_db_server_version != "N/A" and infra.monthly_db_server_version != infra.db_server_version:
        updates.append(f"DB Server: v{infra.db_server_version} → v{infra.monthly_db_server_version}")
    if infra.monthly_storage_server_version != "N/A" and infra.monthly_storage_server_version != infra.storage_server_version:
        updates.append(f"Storage Server: v{infra.storage_server_version} → v{infra.monthly_storage_server_version}")
    if updates:
        tbl.add_row("Updates Available", Text("  |  ".join(updates), style="bold yellow"))
    else:
        tbl.add_row("Updates Available", Text("Up to date", style="bold green"))

    # Maintenance schedule
    if infra.next_maintenance:
        m = infra.next_maintenance
        parts = [m.time_scheduled, m.maintenance_subtype]
        if m.patching_mode != "N/A":
            parts.append(f"({m.patching_mode})")
        targets = []
        if m.target_db_server_version != "N/A":
            targets.append(f"DB: v{m.target_db_server_version}")
        if m.target_storage_server_version != "N/A":
            targets.append(f"Storage: v{m.target_storage_server_version}")
        if targets:
            parts.append(f"→ {' / '.join(targets)}")
        parts.append(f"[{m.lifecycle_state}]")
        tbl.add_row("Next Maintenance", Text("  ".join(parts), style=_state_style(m.lifecycle_state)))
    else:
        tbl.add_row("Next Maintenance", Text("None scheduled", style="dim"))

    if infra.last_maintenance:
        m = infra.last_maintenance
        tbl.add_row("Last Maintenance", Text(
            f"{m.time_scheduled}  {m.maintenance_subtype}  {m.lifecycle_state}",
            style=_state_style(m.lifecycle_state),
        ))

    console.print(Panel(tbl, title=f"[bold blue]{infra.name}[/bold blue]", border_style="blue"))

    # Advisory note for legacy shapes
    if infra.notes:
        console.print(Panel(
            Text(infra.notes, style="bold yellow"),
            title="[bold yellow]Advisory[/bold yellow]",
            border_style="yellow",
        ))

    # Capacity Available table
    cap = _capacity_summary(infra)
    cap_tbl = Table(title="Capacity Available", show_header=True, header_style="bold cyan")
    cap_tbl.add_column("Resource", style="info.label")
    cap_tbl.add_column("Total", justify="right")
    cap_tbl.add_column("Used", justify="right")
    cap_tbl.add_column("Available", justify="right")

    def _avail_style(val):
        if val is None:
            return "dim"
        return "bold green" if val > 0 else "bold red"

    cap_tbl.add_row(cap["cpu_label"], _fmt_num(cap["total_cpu"]), _fmt_num(cap["used_cpu"]),
                     Text(_fmt_num(cap["avail_cpu"]), style=_avail_style(cap["avail_cpu"])))
    cap_tbl.add_row("Memory (GB)", _fmt_num(cap["total_mem_gb"]), _fmt_num(cap["used_mem_gb"]),
                     Text(_fmt_num(cap["avail_mem_gb"]), style=_avail_style(cap["avail_mem_gb"])))
    cap_tbl.add_row("Local/OS (GB)", _fmt_num(cap["total_local_gb"]), _fmt_num(cap["used_local_gb"]),
                     Text(_fmt_num(cap["avail_local_gb"]), style=_avail_style(cap["avail_local_gb"])))
    cap_tbl.add_row("ASM Storage (TB)", _fmt_num(cap["total_asm_tb"]), _fmt_num(cap["used_asm_tb"]),
                     Text(_fmt_num(cap["avail_asm_tb"]), style=_avail_style(cap["avail_asm_tb"])))

    if cap.get("capacity_note"):
        console.print(Panel(
            Text(cap["capacity_note"], style="yellow"),
            title="[yellow]Capacity Note[/yellow]",
            border_style="yellow",
        ))

    console.print(Panel(cap_tbl, border_style="green"))

    for vm in infra.vm_clusters:
        _render_vm_cluster_text(vm, console)


def _render_vm_cluster_text(vm: VMCluster, console: Console):
    state_txt = Text(vm.lifecycle_state, style=_state_style(vm.lifecycle_state))

    tbl = Table(show_header=False, box=None, padding=(0, 2))
    tbl.add_column("Label", style="info.label", no_wrap=True)
    tbl.add_column("Value")

    tbl.add_row("Version", vm.system_version)
    tbl.add_row("State", state_txt)
    tbl.add_row("OCPUs", vm.cpu_core_count)
    tbl.add_row("Memory", f"{vm.memory_gb} GB")
    tbl.add_row("Node Count", vm.node_count)
    tbl.add_row("Local Storage", f"{vm.db_node_storage_size_in_gbs} GB")
    tbl.add_row("License", vm.license_model)
    tbl.add_row("Data Diskgroup %", f"{vm.data_storage_pct}%")
    tbl.add_row("SCAN DNS", vm.scan_dns_name)
    tbl.add_row("SCAN IPs", vm.scan_ips)
    tbl.add_row("SCAN Port", f"{vm.scan_port}  TCPS: {vm.scan_tls_port}")
    tbl.add_row("NSGs", vm.nsg_ids)
    tbl.add_row("Cluster Name", vm.cluster_hostname)
    tbl.add_row("Storage", f"{vm.cluster_storage_size_tb} TB")
    tbl.add_row("Client Subnet", f"{vm.client_subnet.name}  CIDR: {vm.client_subnet.cidr_block}")
    tbl.add_row("Backup Subnet", f"{vm.backup_subnet.name}  CIDR: {vm.backup_subnet.cidr_block}")
    tbl.add_row("GI Version", vm.gi_version)
    tbl.add_row("Created", f"[dim]{vm.time_created}[/dim]")

    # Multicloud / Subscription
    tbl.add_row("Availability Domain", vm.availability_domain)
    tbl.add_row("Cloud Provider(s)", vm.cloud_providers)
    if vm.zone_id != "N/A":
        tbl.add_row("Zone ID", vm.zone_id)
    tbl.add_row("Subscription", vm.subscription_id)
    if vm.tde_key_store_type != "N/A":
        tbl.add_row("TDE Key Store", vm.tde_key_store_type)

    # Available updates
    if vm.available_updates:
        update_parts = []
        for u in vm.available_updates:
            update_parts.append(f"{u.update_type}: v{u.version} (released {u.time_released}) [{u.lifecycle_state}]")
        tbl.add_row("Available Updates", Text("\n".join(update_parts), style="bold yellow"))
    elif vm.updates_unavailable:
        tbl.add_row("Available Updates", Text(UPDATES_UNKNOWN, style="bold yellow"))
    else:
        tbl.add_row("Available Updates", Text("Up to date", style="bold green"))

    console.print(Panel(tbl, title=f"[bold]VM Cluster: {vm.name}[/bold]", border_style="cyan"))

    # 7-day metrics panel (optional)
    if vm.metrics is not None:
        _render_metrics_text_panel(vm.metrics, console, include_memory=True)

    # DB Node Details table
    if vm.db_nodes:
        node_tbl = Table(show_header=True, header_style="bold cyan", title="DB Node Details")
        node_tbl.add_column("Hostname", style="cyan")
        node_tbl.add_column("State")
        node_tbl.add_column("CPUs", justify="right")
        node_tbl.add_column("Memory (GB)", justify="right")
        node_tbl.add_column("Local Storage (GB)", justify="right")
        node_tbl.add_column("Fault Domain")
        node_tbl.add_column("Client IP")
        node_tbl.add_column("Backup IP")
        for n in vm.db_nodes:
            node_tbl.add_row(
                n.hostname,
                Text(n.lifecycle_state, style=_state_style(n.lifecycle_state)),
                n.cpu_core_count,
                n.memory_size_in_gbs,
                n.db_node_storage_size_in_gbs,
                n.fault_domain,
                n.client_ip,
                n.backup_ip,
            )
        console.print(Panel(node_tbl, border_style="cyan"))

    # DB Homes / Databases / PDBs as a tree
    if vm.db_homes:
        tree = Tree("[bold]Database Details[/bold]", guide_style="dim")
        for home in vm.db_homes:
            home_branch = tree.add(f"[bold]DB Home:[/bold] {home.name}  [cyan](v{home.db_version})[/cyan]")
            for db in home.databases:
                db_state = Text(db.lifecycle_state, style=_state_style(db.lifecycle_state))
                db_branch = home_branch.add(Text.assemble(
                    ("Database: ", "bold"), db.name,
                    f"  ({db.db_unique_name})" if db.db_unique_name != db.name and db.db_unique_name != "N/A" else "",
                    "  State: ", db_state,
                    f"  Charset: {db.character_set}",
                ))
                # Data Guard
                if db.dg_role != "None":
                    dg_branch = db_branch.add("[dim]Data Guard[/dim]")
                    dg_parts = [f"Role: {db.dg_role}"]
                    if db.dg_protection_mode != "N/A":
                        dg_parts.append(f"Mode: {db.dg_protection_mode}")
                    if db.dg_transport_type != "N/A":
                        dg_parts.append(f"Transport: {db.dg_transport_type}")
                    if db.dg_apply_lag != "N/A":
                        dg_parts.append(f"Apply Lag: {db.dg_apply_lag}")
                    dg_branch.add("  ".join(dg_parts))
                else:
                    db_branch.add("[dim]Data Guard:[/dim] None")
                # Encryption
                db_branch.add(f"[dim]Encryption:[/dim] {db.encryption}")
                if any(v != "N/A" for v in (db.data_storage_gb, db.reco_storage_gb, db.redo_storage_gb)):
                    db_branch.add(
                        f"[dim]Storage (GB):[/dim]  DATA: {db.data_storage_gb}"
                        f"  RECO: {db.reco_storage_gb}  Redo: {db.redo_storage_gb}"
                    )
                # Backup config sub-branch (omit if all N/A)
                if any(v != "N/A" for v in (
                    db.backup_enabled, db.backup_window, db.full_backup_window,
                    db.recovery_window_days, db.backup_destination,
                )):
                    bk = db_branch.add(f"[dim]Backup:[/dim] enabled={db.backup_enabled}  full={db.full_backup_day}")
                    bk.add(f"Window: {db.backup_window}  Full Window: {db.full_backup_window}")
                    bk.add(f"Retention: {db.recovery_window_days} days  Destination: {db.backup_destination}")
                # Connection strings
                if db.connection_strings:
                    conn_branch = db_branch.add("[dim]Connection Strings[/dim]")
                    for key, val in db.connection_strings.items():
                        conn_branch.add(f"[bold]{key}:[/bold] {val}")

                for pdb in db.pdbs:
                    pdb_state = Text(pdb.lifecycle_state, style=_state_style(pdb.lifecycle_state))
                    pdb_mode = Text(pdb.open_mode, style=_state_style(pdb.open_mode))
                    pdb_parts = [f"  Restricted: {pdb.is_restricted}"]
                    if pdb.encryption != "N/A":
                        pdb_parts.append(f"  Encryption: {pdb.encryption}")
                    pdb_branch = db_branch.add(Text.assemble(
                        ("PDB: ", "bold"), pdb.name, "  State: ", pdb_state, "  Mode: ", pdb_mode,
                        *pdb_parts,
                    ))
                    if pdb.node_open_modes != "N/A":
                        pdb_branch.add(f"[dim]Node open modes:[/dim] {pdb.node_open_modes}")
                    if pdb.connection_strings:
                        pdb_conn = pdb_branch.add("[dim]Connection Strings[/dim]")
                        for key, val in pdb.connection_strings.items():
                            pdb_conn.add(f"[bold]{key}:[/bold] {val}")

        console.print(Panel(tree, border_style="green"))

# ---------------------------------------------------------------------------
# HTML Renderer
# ---------------------------------------------------------------------------

def _render_topology_html(infras: list, buf: io.StringIO):
    buf.write('  <div class="section">\n')
    buf.write('    <h2>Deployment Topology</h2>\n')
    buf.write('    <div class="topo-root">\n')
    for infra in infras:
        infra_meta = html.escape(infra.shape)
        if infra.availability_domain != "N/A":
            infra_meta += f" &middot; {html.escape(infra.availability_domain)}"
        buf.write('      <div class="topo-infra">\n')
        buf.write(
            f'        <div class="topo-infra-header">'
            f'{html.escape(infra.name)}'
            f'<span class="topo-infra-meta">{infra_meta}</span>'
            f'</div>\n'
        )
        if infra.vm_clusters:
            buf.write('        <div class="topo-clusters-label">VM Clusters</div>\n')
            buf.write('        <div class="topo-clusters">\n')
            for vm in infra.vm_clusters:
                state_class = _state_css_class(vm.lifecycle_state)
                home_count = len(vm.db_homes)
                db_count = sum(len(h.databases) for h in vm.db_homes)
                db_badge = (f"{home_count} home{'s' if home_count != 1 else ''}"
                            f" &middot; {db_count} DB{'s' if db_count != 1 else ''}")
                stats_parts = []
                if vm.cpu_core_count != "N/A":
                    stats_parts.append(f"{html.escape(vm.cpu_core_count)} OCPUs")
                if vm.node_count != "N/A":
                    stats_parts.append(f"{html.escape(vm.node_count)} nodes")
                stats = " &middot; ".join(stats_parts) if stats_parts else "N/A"
                anchor = f"vm-{html.escape(vm.vm_cluster_id)}"
                buf.write(
                    f'          <a class="topo-cluster" href="#{anchor}">\n'
                    f'            <div class="topo-cluster-name">{html.escape(vm.name)}</div>\n'
                    f'            <div class="topo-cluster-state {state_class}">\u25cf {html.escape(vm.lifecycle_state)}</div>\n'
                    f'            <div class="topo-cluster-stats">{stats}</div>\n'
                    f'            <div class="topo-subnet">'
                    f'<span class="topo-subnet-label">Client</span>'
                    f'<span class="topo-subnet-name">{html.escape(vm.client_subnet.name)}</span>'
                    f'<span class="topo-subnet-cidr">{html.escape(vm.client_subnet.cidr_block)}</span>'
                    f'</div>\n'
                    f'            <div class="topo-subnet">'
                    f'<span class="topo-subnet-label">Backup</span>'
                    f'<span class="topo-subnet-name">{html.escape(vm.backup_subnet.name)}</span>'
                    f'<span class="topo-subnet-cidr">{html.escape(vm.backup_subnet.cidr_block)}</span>'
                    f'</div>\n'
                    f'            <div class="topo-db-badge">{db_badge}</div>\n'
                    f'          </a>\n'
                )
            buf.write('        </div>\n')
        else:
            buf.write('        <p style="color:#94a3b8;font-size:.9em">No VM clusters</p>\n')
        buf.write('      </div>\n')
    buf.write('    </div>\n')
    buf.write('  </div>\n')


def _render_exascale_html(vaults: list, buf: io.StringIO):
    if not vaults:
        return
    buf.write('  <div class="section">\n')
    buf.write('    <h2>Exascale Database Service</h2>\n')
    for vault in vaults:
        buf.write('  <div class="sub-section">\n')
        buf.write(f'    <h3>Exascale Storage Vault: {html.escape(vault.name)}</h3>\n')
        buf.write('    <table>\n')
        buf.write(_html_row("Compartment", vault.compartment_name or vault.compartment_id))
        buf.write(_html_row("Availability Domain", vault.availability_domain))
        buf.write(f'          <tr><td class="label">State</td>'
                  f'<td>{_state_badge(vault.lifecycle_state)}</td></tr>\n')
        buf.write(_html_row("Total Storage (GB)", vault.total_storage_gb))
        buf.write(_html_row("Free Storage (GB)", vault.free_storage_gb))
        buf.write(_html_row("VM Cluster Count", vault.vm_cluster_count))
        buf.write(_html_row("Created", vault.time_created))
        buf.write('    </table>\n')
        for cluster in vault.vm_clusters:
            buf.write('    <div class="sub-section">\n')
            buf.write(f'      <h4>Exascale VM Cluster: {html.escape(cluster.name)}</h4>\n')
            buf.write('      <table>\n')
            buf.write(f'          <tr><td class="label">State</td>'
                      f'<td>{_state_badge(cluster.lifecycle_state)}</td></tr>\n')
            buf.write(_html_row("GI Version", cluster.gi_version))
            buf.write(_html_row("System Version", cluster.system_version))
            buf.write(_html_row("OCPUs", cluster.cpu_core_count))
            buf.write(_html_row("Memory (GB)", cluster.memory_gb))
            buf.write(_html_row("Nodes", cluster.node_count))
            buf.write(_html_row("Created", cluster.time_created))
            buf.write('      </table>\n')
            if cluster.db_homes:
                buf.write('      <div class="sub-section">\n')
                buf.write('        <h4>Database Details</h4>\n')
                for home in cluster.db_homes:
                    buf.write(f'      <details open>\n')
                    buf.write(f'        <summary><b>DB Home:</b> {html.escape(home.name)} '
                              f'(Version: {html.escape(home.db_version)})</summary>\n')
                    for db in home.databases:
                        buf.write('        <table>\n')
                        buf.write(_html_row("Database", db.name))
                        if db.db_unique_name != db.name and db.db_unique_name != "N/A":
                            buf.write(_html_row("DB Unique Name", db.db_unique_name))
                        buf.write(f'          <tr><td class="label">Status</td>'
                                  f'<td>{_state_badge(db.lifecycle_state)}</td></tr>\n')
                        buf.write(_html_row("Character Set", db.character_set))
                        buf.write(_html_row("Encryption", db.encryption))
                        buf.write('        </table>\n')
                    buf.write('      </details>\n')
                buf.write('      </div>\n')
            buf.write('    </div>\n')
        buf.write('  </div>\n')
    buf.write('  </div>\n')


def _html_tool_config(tools: dict, buf: io.StringIO, indent: str) -> None:
    """Emit a collapsed <details> block showing tool status and login URL with copy buttons."""
    if not tools:
        return
    buf.write(f'{indent}<details>\n')
    buf.write(f'{indent}  <summary>Tool Configuration</summary>\n')
    for name, info in tools.items():
        status = info.get("status", "N/A")
        url = info.get("url", "N/A")
        status_esc = html.escape(str(status))
        name_esc = html.escape(name)
        if url and url != "N/A":
            url_esc = html.escape(str(url))
            buf.write(f'{indent}  <div class="conn-string">'
                      f'<span><b>{name_esc}</b>: {status_esc}'
                      f' &mdash; <a href="{url_esc}" target="_blank">Open URL</a></span>'
                      f'<button class="copy-btn" data-conn="{url_esc}" onclick="copyConn(this)">Copy URL</button>'
                      f'</div>\n')
        else:
            buf.write(f'{indent}  <div class="conn-string">'
                      f'<span><b>{name_esc}</b>: {status_esc}</span></div>\n')
    buf.write(f'{indent}</details>\n')


def _html_conn_details(conn: dict, buf: io.StringIO, indent: str, label: str = "Connection Strings") -> None:
    """Emit a collapsed <details> block listing connection strings with copy buttons."""
    if not conn:
        return
    buf.write(f'{indent}<details>\n')
    buf.write(f'{indent}  <summary>{html.escape(label)}</summary>\n')
    for k, v in conn.items():
        v_esc = html.escape(str(v))
        v_attr = html.escape(str(v))
        buf.write(f'{indent}  <div class="conn-string"><span><b>{html.escape(k)}</b>: {v_esc}</span>'
                  f'<button class="copy-btn" data-conn="{v_attr}" onclick="copyConn(this)">Copy</button></div>\n')
    buf.write(f'{indent}</details>\n')


def _render_adb_card_html(db: "AutonomousDB", buf: io.StringIO, indent: str = "    "):
    """Write a full-detail ADB card (shared by dedicated and serverless sections)."""
    buf.write(f'{indent}<div class="sub-section">\n')
    buf.write(f'{indent}  <h4>Autonomous Database: {html.escape(db.name)}</h4>\n')
    buf.write(f'{indent}  <table>\n')
    buf.write(f'{indent}    <tr><td class="label">State</td>'
              f'<td>{_state_badge(db.lifecycle_state)}</td></tr>\n')
    if not db.is_dedicated:
        buf.write(_html_row("Compartment", db.compartment_name or db.compartment_id, indent=indent + "  "))
    buf.write(_html_row("DB Name", db.db_name, indent=indent + "  "))
    buf.write(_html_row("Workload", db.db_workload, indent=indent + "  "))
    buf.write(_html_row("Version", db.db_version, indent=indent + "  "))
    buf.write(_html_row("Compute Model", db.compute_model, indent=indent + "  "))
    # CPU: show compute_count for ECPU, cpu_core_count for OCPU
    if db.compute_model and db.compute_model.upper() == "ECPU":
        buf.write(_html_row("ECPUs", db.compute_count, indent=indent + "  "))
    else:
        buf.write(_html_row("OCPUs", db.cpu_core_count, indent=indent + "  "))
    buf.write(_html_row("Storage (TB)", db.data_storage_size_in_tbs, indent=indent + "  "))
    buf.write(_html_row("Allocated Storage (TB)", db.allocated_storage_tbs, indent=indent + "  "))
    buf.write(_html_row("CPU Auto-Scale", str(db.is_auto_scaling_enabled), indent=indent + "  "))
    buf.write(_html_row("Storage Auto-Scale", str(db.is_auto_scaling_for_storage_enabled), indent=indent + "  "))
    buf.write(_html_row("License", db.license_model, indent=indent + "  "))
    # Backup
    buf.write(_html_row("Backup Retention (days)", db.backup_retention_days, indent=indent + "  "))
    buf.write(_html_row("Backup Destination", db.backup_destination, indent=indent + "  "))
    # Network
    if db.subnet_name and db.subnet_name != "N/A":
        buf.write(_html_row("Subnet", db.subnet_name, indent=indent + "  "))
    if db.private_endpoint and db.private_endpoint != "N/A":
        buf.write(_html_row("Private Endpoint", db.private_endpoint, indent=indent + "  "))
        buf.write(_html_row("Private Endpoint IP", db.private_endpoint_ip, indent=indent + "  "))
    buf.write(_html_row("mTLS Required", str(db.is_mtls_connection_required), indent=indent + "  "))
    buf.write(_html_row("Access Control", str(db.is_access_control_enabled), indent=indent + "  "))
    # Maintenance
    buf.write(_html_row("Maintenance Schedule", db.maintenance_schedule_type, indent=indent + "  "))
    if db.time_maintenance_begin and db.time_maintenance_begin != "N/A":
        buf.write(_html_row("Next Maintenance", db.time_maintenance_begin, indent=indent + "  "))
        buf.write(_html_row("Maintenance End", db.time_maintenance_end, indent=indent + "  "))
    # Data Safe & Encryption
    buf.write(_html_row("Data Safe", db.data_safe_status, indent=indent + "  "))
    buf.write(_html_row("Encryption", db.encryption_type, indent=indent + "  "))
    # Character set & open mode
    buf.write(_html_row("Character Set", db.character_set, indent=indent + "  "))
    buf.write(_html_row("Open Mode", db.open_mode, indent=indent + "  "))
    if db.availability_domain and db.availability_domain != "N/A":
        buf.write(_html_row("Availability Domain", db.availability_domain, indent=indent + "  "))
    if db.scheduled_operations:
        schedule_str = "; ".join(
            f"{op['day']} {op.get('start', '?')}\u2013{op.get('stop', '?')}"
            for op in db.scheduled_operations
        )
        buf.write(_html_row("Auto Start/Stop", schedule_str, indent=indent + "  "))
    buf.write(_html_row("Created", db.time_created, indent=indent + "  "))
    buf.write(f'{indent}  </table>\n')
    _html_conn_details(db.connection_strings, buf, indent + "  ")
    _html_tool_config(db.db_tools, buf, indent + "  ")
    if db.metrics is not None:
        _render_metrics_html(db.metrics, buf, indent=indent + "  ")
    buf.write(f'{indent}</div>\n')


def _render_adb_html(avm_clusters: list, adb_serverless: list, buf: io.StringIO):
    if not avm_clusters and not adb_serverless:
        return
    buf.write('  <div class="section">\n')
    buf.write('    <h2>Autonomous Database</h2>\n')

    if avm_clusters:
        buf.write('    <h3>Dedicated (AVM Cluster &#8594; Container &#8594; ADB)</h3>\n')
        for avm in avm_clusters:
            buf.write('    <div class="sub-section">\n')
            buf.write(f'      <h4>AVM Cluster: {html.escape(avm.name)}</h4>\n')
            buf.write('      <table>\n')
            buf.write(f'          <tr><td class="label">State</td>'
                      f'<td>{_state_badge(avm.lifecycle_state)}</td></tr>\n')
            buf.write(_html_row("Compartment", avm.compartment_name or avm.compartment_id))
            buf.write(_html_row("OCPUs", avm.cpu_core_count))
            buf.write(_html_row("Available CPUs", avm.available_cpus))
            buf.write(_html_row("Memory (GB)", avm.memory_size_in_gbs))
            buf.write(_html_row("Created", avm.time_created))
            buf.write('      </table>\n')
            for container in avm.containers:
                buf.write('      <div class="sub-section">\n')
                buf.write(f'        <h4>Container DB: {html.escape(container.name)}</h4>\n')
                buf.write('        <table>\n')
                buf.write(f'          <tr><td class="label">State</td>'
                          f'<td>{_state_badge(container.lifecycle_state)}</td></tr>\n')
                buf.write(_html_row("DB Version", container.db_version))
                buf.write(_html_row("Compute Model", container.compute_model))
                buf.write(_html_row("Total CPUs", container.total_cpus))
                buf.write(_html_row("Available CPUs", container.available_cpus))
                buf.write(_html_row("Created", container.time_created))
                buf.write('        </table>\n')
                for db in container.databases:
                    _render_adb_card_html(db, buf, indent="        ")
                buf.write('      </div>\n')
            buf.write('    </div>\n')

    if adb_serverless:
        buf.write('    <h3>Autonomous Database Serverless (ADB-S)</h3>\n')
        for db in adb_serverless:
            _render_adb_card_html(db, buf, indent="    ")

    buf.write('  </div>\n')


def _render_base_db_html(base_systems: list, buf: io.StringIO):
    if not base_systems:
        return
    buf.write('  <div class="section">\n')
    buf.write('    <h2>Base Database Service (DB Systems)</h2>\n')
    for system in base_systems:
        buf.write('    <div class="sub-section">\n')
        buf.write(f'      <h3>DB System: {html.escape(system.name)}</h3>\n')
        buf.write('      <table>\n')
        buf.write(_html_row("Compartment", system.compartment_name or system.compartment_id))
        buf.write(_html_row("Shape", system.shape))
        buf.write(_html_row("Availability Domain", system.availability_domain))
        buf.write(f'          <tr><td class="label">State</td>'
                  f'<td>{_state_badge(system.lifecycle_state)}</td></tr>\n')
        buf.write(_html_row("CPU Cores", system.cpu_core_count))
        buf.write(_html_row("Memory (GB)", system.memory_size_in_gbs))
        buf.write(_html_row("Nodes", system.node_count))
        buf.write(_html_row("Edition", system.database_edition))
        buf.write(_html_row("License", system.license_model))
        buf.write(_html_row("Hostname", system.hostname))
        buf.write(_html_row("SCAN DNS", system.scan_dns_name))
        buf.write(_html_row("Subnet", system.subnet_name))
        buf.write(_html_row("Data Storage (GB)", system.data_storage_size_in_gbs))
        buf.write(_html_row("RECO Storage (GB)", system.reco_storage_size_in_gbs))
        try:
            total_gb = int(float(system.data_storage_size_in_gbs)) + int(float(system.reco_storage_size_in_gbs))
            buf.write(_html_row("Total Storage (GB)", str(total_gb)))
        except (ValueError, TypeError):
            pass
        buf.write(_html_row("Storage Performance", system.storage_volume_performance_mode))
        buf.write(_html_row("Time Zone", system.time_zone))
        buf.write(_html_row("Maintenance Preference", system.maintenance_preference))
        buf.write(_html_row("Patching Mode", system.maintenance_patching_mode))
        if system.maintenance_window_schedule != "N/A":
            buf.write(_html_row("Maintenance Schedule", system.maintenance_window_schedule))
        buf.write(_html_row("Created", system.time_created))
        buf.write('      </table>\n')

        # 7-day metrics section (optional)
        if system.metrics is not None:
            _render_metrics_html(system.metrics, buf, indent="      ")

        # DB Nodes
        if system.db_nodes:
            buf.write('      <div class="sub-section">\n')
            buf.write('        <h4>DB Nodes</h4>\n')
            buf.write('        <table>\n')
            buf.write('          <tr>'
                      '<td class="label">Hostname</td>'
                      '<td class="label">State</td>'
                      '<td class="label">Fault Domain</td>'
                      '<td class="label">CPUs</td>'
                      '<td class="label">Memory (GB)</td>'
                      '<td class="label">IP</td>'
                      '<td class="label">Backup IP</td>'
                      '</tr>\n')
            for node in system.db_nodes:
                buf.write(
                    f'          <tr>'
                    f'<td>{html.escape(node.hostname)}</td>'
                    f'<td>{_state_badge(node.lifecycle_state)}</td>'
                    f'<td>{html.escape(node.fault_domain)}</td>'
                    f'<td>{html.escape(node.cpu_core_count)}</td>'
                    f'<td>{html.escape(node.memory_size_in_gbs)}</td>'
                    f'<td>{html.escape(node.ip_address)}</td>'
                    f'<td>{html.escape(node.backup_ip_address)}</td>'
                    f'</tr>\n'
                )
            buf.write('        </table>\n')
            buf.write('      </div>\n')

        # Available patches
        if system.available_patches:
            buf.write('      <details>\n')
            buf.write(f'        <summary>Available Patches ({len(system.available_patches)})</summary>\n')
            buf.write('        <table>\n')
            buf.write('          <tr>'
                      '<td class="label">Version</td><td class="label">Type</td>'
                      '<td class="label">Description</td><td class="label">Available Actions</td>'
                      '<td class="label">Last Action</td><td class="label">Released</td></tr>\n')
            for p in system.available_patches:
                buf.write(
                    f'          <tr>'
                    f'<td>{html.escape(p.version)}</td><td>{html.escape(p.patch_type)}</td>'
                    f'<td>{html.escape(p.description)}</td><td>{html.escape(p.available_actions)}</td>'
                    f'<td>{html.escape(p.last_action)}</td><td>{html.escape(p.time_released)}</td>'
                    f'</tr>\n'
                )
            buf.write('        </table>\n')
            buf.write('      </details>\n')

        # Patch history
        if system.patch_history:
            buf.write('      <details>\n')
            buf.write(f'        <summary>Patch History ({len(system.patch_history)})</summary>\n')
            buf.write('        <table>\n')
            buf.write('          <tr>'
                      '<td class="label">Description</td><td class="label">Action</td>'
                      '<td class="label">State</td><td class="label">Started</td>'
                      '<td class="label">Ended</td></tr>\n')
            for h in system.patch_history:
                buf.write(
                    f'          <tr>'
                    f'<td>{html.escape(h.description)}</td><td>{html.escape(h.action)}</td>'
                    f'<td>{_state_badge(h.lifecycle_state)}</td>'
                    f'<td>{html.escape(h.time_started)}</td><td>{html.escape(h.time_ended)}</td>'
                    f'</tr>\n'
                )
            buf.write('        </table>\n')
            buf.write('      </details>\n')

        # Available OS/GI upgrades
        if system.available_upgrades:
            buf.write('      <details>\n')
            buf.write(f'        <summary>Available Upgrades ({len(system.available_upgrades)})</summary>\n')
            buf.write('        <table>\n')
            buf.write('          <tr>'
                      '<td class="label">Component</td><td class="label">Target OS</td>'
                      '<td class="label">Target GI</td></tr>\n')
            for u in system.available_upgrades:
                buf.write(
                    f'          <tr>'
                    f'<td>{html.escape(u.component)}</td>'
                    f'<td>{html.escape(u.os_version)}</td>'
                    f'<td>{html.escape(u.gi_version)}</td>'
                    f'</tr>\n'
                )
            buf.write('        </table>\n')
            buf.write('      </details>\n')

        # Upgrade history
        if system.upgrade_history:
            buf.write('      <details>\n')
            buf.write(f'        <summary>Upgrade History ({len(system.upgrade_history)})</summary>\n')
            buf.write('        <table>\n')
            buf.write('          <tr>'
                      '<td class="label">Action</td><td class="label">State</td>'
                      '<td class="label">Started</td><td class="label">Ended</td></tr>\n')
            for uh in system.upgrade_history:
                buf.write(
                    f'          <tr>'
                    f'<td>{html.escape(uh.action)}</td>'
                    f'<td>{_state_badge(uh.lifecycle_state)}</td>'
                    f'<td>{html.escape(uh.time_started)}</td><td>{html.escape(uh.time_ended)}</td>'
                    f'</tr>\n'
                )
            buf.write('        </table>\n')
            buf.write('      </details>\n')

        if system.db_homes:
            buf.write('      <div class="sub-section">\n')
            buf.write('        <h4>Database Details</h4>\n')
            for home in system.db_homes:
                buf.write(f'      <details open>\n')
                buf.write(f'        <summary><b>DB Home:</b> {html.escape(home.name)} '
                          f'(Version: {html.escape(home.db_version)})</summary>\n')
                for db in home.databases:
                    buf.write('        <table>\n')
                    buf.write(_html_row("Database", db.name))
                    if db.db_unique_name != db.name and db.db_unique_name != "N/A":
                        buf.write(_html_row("DB Unique Name", db.db_unique_name))
                    buf.write(f'          <tr><td class="label">Status</td>'
                              f'<td>{_state_badge(db.lifecycle_state)}</td></tr>\n')
                    buf.write(_html_row("Character Set", db.character_set))
                    # Data Guard
                    if db.dg_role != "None" and db.dg_role != "N/A":
                        dg_val = db.dg_role
                        if db.dg_protection_mode != "N/A":
                            dg_val += f"  |  Mode: {db.dg_protection_mode}"
                        if db.dg_transport_type != "N/A":
                            dg_val += f"  |  Transport: {db.dg_transport_type}"
                        if db.dg_apply_lag != "N/A":
                            dg_val += f"  |  Apply Lag: {db.dg_apply_lag}"
                        buf.write(_html_row("Data Guard Role", dg_val))
                    buf.write(_html_row("Encryption", db.encryption))
                    if any(v != "N/A" for v in (db.data_storage_gb, db.reco_storage_gb, db.redo_storage_gb)):
                        buf.write(_html_row("Storage (GB)",
                            f"DATA: {db.data_storage_gb} | RECO: {db.reco_storage_gb} | Redo: {db.redo_storage_gb}"))
                    buf.write(_html_row("Backups Enabled", db.backup_enabled))
                    buf.write(_html_row("Backup Window", db.backup_window))
                    buf.write(_html_row("Retention (days)", db.recovery_window_days))
                    buf.write(_html_row("Backup Destination", db.backup_destination))
                    buf.write('        </table>\n')
                    _html_conn_details(db.connection_strings, buf, "        ")
                    # PDB details
                    for pdb in db.pdbs:
                        buf.write('        <div class="sub-section">\n')
                        buf.write(f'          <h4>PDB: {html.escape(pdb.name)}</h4>\n')
                        buf.write('          <table>\n')
                        buf.write(f'            <tr><td class="label">PDB State</td>'
                                  f'<td>{_state_badge(pdb.lifecycle_state)}</td></tr>\n')
                        buf.write(f'            <tr><td class="label">Open Mode</td>'
                                  f'<td>{_state_badge(pdb.open_mode)}</td></tr>\n')
                        buf.write(_html_row("Restricted", pdb.is_restricted, indent="            "))
                        if pdb.node_open_modes != "N/A":
                            buf.write(_html_row("Node Open Modes", pdb.node_open_modes, indent="            "))
                        buf.write(_html_row("Encryption", pdb.encryption, indent="            "))
                        buf.write('          </table>\n')
                        _html_conn_details(pdb.connection_strings, buf, "          ", "PDB Connection Strings")
                        buf.write('        </div>\n')
                buf.write('      </details>\n')
            buf.write('      </div>\n')
        buf.write('    </div>\n')
    buf.write('  </div>\n')


def render_html(infras, exascale_vaults, avm_clusters, adb_serverless, base_systems,
                output_file: str | None, tenancy_name: str = "", theme: str = "light",
                cost_map: dict | None = None, resource_cost_map: dict | None = None,
                issues: "ScanIssueLog | None" = None):
    buf = io.StringIO()
    _emit_html_header(buf, theme=theme)

    now = datetime.now().strftime("%d-%b-%Y %H:%M:%S")
    buf.write(f'  <h1>Oracle Database Cloud Report</h1>\n')
    if tenancy_name:
        buf.write(f'  <p class="report-tenancy">Tenancy: {html.escape(tenancy_name)}</p>\n')
    buf.write(f'  <p class="report-meta">Generated: {html.escape(now)}</p>\n')

    if issues is not None:
        _render_issues_html(issues, buf)

    # Collect distinct regions in insertion order
    seen_regions: dict = {}
    for obj in (infras + exascale_vaults + avm_clusters + adb_serverless + base_systems):
        seen_regions.setdefault(getattr(obj, "region", "N/A"), None)
    all_obj_regions = list(seen_regions)
    multi_region = len(all_obj_regions) > 1

    # --- Global sections: Deployment Topology + Infrastructure Summary ---
    # These aggregate all regions so the reader gets a full picture up front.
    if infras:
        _render_topology_html(infras, buf)
        if len(infras) > 1:
            buf.write('  <div class="section">\n')
            buf.write('    <h2>Infrastructure Summary</h2>\n')
            buf.write('    <table>\n')
            buf.write('      <tr>'
                      '<td class="label">Name</td>'
                      '<td class="label">Region</td>'
                      '<td class="label">Compartment</td>'
                      '<td class="label">Shape</td>'
                      '<td class="label">State</td>'
                      '</tr>\n')
            for infra in infras:
                states = set(vm.lifecycle_state for vm in infra.vm_clusters) if infra.vm_clusters else set()
                state_str = ", ".join(sorted(states)) if states else "N/A"
                buf.write(f'      <tr>'
                          f'<td><a href="#{html.escape(infra.infra_id)}">{html.escape(infra.name)}</a></td>'
                          f'<td>{html.escape(infra.region)}</td>'
                          f'<td>{html.escape(infra.compartment_name)}</td>'
                          f'<td>{html.escape(infra.shape)}</td>'
                          f'<td>{html.escape(state_str)}</td>'
                          f'</tr>\n')
            buf.write('    </table>\n')
            buf.write('  </div>\n')

    # --- Per-region detail sections ---
    for region in all_obj_regions:
        r_infras     = [o for o in infras          if getattr(o, "region", "N/A") == region]
        r_vaults     = [o for o in exascale_vaults if getattr(o, "region", "N/A") == region]
        r_avms       = [o for o in avm_clusters    if getattr(o, "region", "N/A") == region]
        r_serverless = [o for o in adb_serverless  if getattr(o, "region", "N/A") == region]
        r_base       = [o for o in base_systems    if getattr(o, "region", "N/A") == region]

        if multi_region:
            buf.write(f'  <div class="region-section">\n')
            buf.write(f'    <h2 class="region-heading">&#127758;&nbsp;{html.escape(region)}</h2>\n')

        for infra in r_infras:
            _render_infra_html(infra, buf)

        _render_exascale_html(r_vaults, buf)
        _render_adb_html(r_avms, r_serverless, buf)
        _render_base_db_html(r_base, buf)

        if multi_region:
            buf.write('  </div>\n')

    try:
        script_mtime = os.path.getmtime(__file__)
        script_date = datetime.fromtimestamp(script_mtime).strftime("%d-%b-%Y")
    except Exception:
        script_date = "N/A"
    costs_failed = _has_cost_issue(issues)
    if cost_map or resource_cost_map or costs_failed:
        infra_map = _build_compartment_infra_map(
            infras, exascale_vaults, avm_clusters, adb_serverless, base_systems)
        _render_cost_section_html(cost_map or {}, infra_map, buf,
                                  infras=infras, resource_cost_map=resource_cost_map or {},
                                  costs_unavailable=costs_failed)

    buf.write(
        f'  <div class="report-footer">\n'
        f'    <span>Version {html.escape(VERSION)}</span>\n'
        f'    <span>Script last updated: {html.escape(script_date)}</span>\n'
        f'  </div>\n'
    )
    _emit_html_footer(buf)

    content = buf.getvalue()
    if output_file:
        with open(output_file, "w", encoding="utf-8") as f:
            f.write(content)
    else:
        print(content)


def _render_issues_html(issues: "ScanIssueLog", buf: io.StringIO):
    """Scan issues section: grouped summary table plus the full list in a closed <details>."""
    esc = html.escape
    buf.write(f'  <div class="section" id="scan-issues"><h2>{ISSUES_TITLE}</h2>\n')
    if len(issues) == 0:
        buf.write(f'    <p>{esc(ISSUES_COMPLETE)}</p>\n')
        buf.write('  </div>\n')
        return
    buf.write(f'    <p>{esc(_issues_lead(issues))}</p>\n')
    buf.write('    <table>\n      <tr>'
              + "".join(f'<td class="label">{esc(h)}</td>' for h in ISSUE_SUMMARY_HEADERS)
              + '</tr>\n')
    for r in issues.summary():
        buf.write('      <tr>'
                  f'<td>{esc(r["service"])}</td><td>{esc(r["operation"])}</td>'
                  f'<td>{esc(r["status"])}</td><td>{esc(str(r["count"]))}</td>'
                  f'<td>{esc(", ".join(r["regions"]))}</td><td>{esc(r["example_scope"])}</td>'
                  '</tr>\n')
    buf.write('    </table>\n')
    buf.write(f'    <details><summary>All {len(issues)} failed call(s)</summary>\n    <table>\n'
              '      <tr>'
              + "".join(f'<td class="label">{esc(h)}</td>' for h in ISSUE_ITEM_HEADERS)
              + '</tr>\n')
    for i in issues.items():
        buf.write('      <tr>'
                  f'<td>{esc(i.service)}</td><td>{esc(i.operation)}</td><td>{esc(i.region)}</td>'
                  f'<td>{esc(i.scope)}</td><td>{esc(i.status)}</td><td>{esc(i.message)}</td>'
                  '</tr>\n')
    buf.write('    </table>\n    </details>\n  </div>\n')


def _render_metrics_html(m: ResourceMetrics, buf: io.StringIO,
                         indent: str = "    ", include_memory: bool = False):
    """Write a metrics section div for HTML output."""
    def _pct(avg, peak):
        parts = []
        if avg is not None:
            parts.append(f"avg {avg}%")
        if peak is not None:
            parts.append(f"peak {peak}%")
        return " / ".join(parts) if parts else "N/A"

    buf.write(f'{indent}<div class="metrics-section">\n')
    buf.write(f'{indent}  <h3>7-Day Usage Metrics</h3>\n')
    buf.write(f'{indent}  <table>\n')
    buf.write(f'{indent}    <tr><td class="label">CPU Utilisation</td>'
              f'<td>{html.escape(_pct(m.avg_cpu_pct, m.max_cpu_pct))}</td></tr>\n')
    if include_memory:
        buf.write(f'{indent}    <tr><td class="label">Memory Util.</td>'
                  f'<td>{html.escape(_pct(m.avg_mem_pct, m.max_mem_pct))}</td></tr>\n')
    buf.write(f'{indent}    <tr><td class="label">Storage Util.</td>'
              f'<td>{html.escape(_pct(m.avg_storage_pct, None))}</td></tr>\n')
    if m.max_storage_gb is not None:
        buf.write(f'{indent}    <tr><td class="label">Storage Used</td>'
                  f'<td>peak {html.escape(str(m.max_storage_gb))} GB</td></tr>\n')
    buf.write(f'{indent}  </table>\n')
    buf.write(f'{indent}</div>\n')


def _render_cost_section_html(cost_map: dict, infra_map: dict, buf: io.StringIO,
                              infras: list | None = None,
                              resource_cost_map: dict | None = None,
                              costs_unavailable: bool = False):
    """Emit the Cost Summary section for HTML output."""
    if not cost_map and not resource_cost_map and not costs_unavailable:
        return

    buf.write('<section id="cost-summary" class="report-section">\n')
    buf.write('<h2 class="section-heading">Cost Summary</h2>\n')
    if costs_unavailable:
        buf.write(f'<p class="cost-unavailable">{html.escape(COST_UNAVAILABLE)}</p>\n')

    # --- Per-infrastructure Exadata breakdown ---
    if resource_cost_map and infras:
        buf.write('<div class="cost-compartment">\n')
        buf.write('<h3 class="cost-compartment-name">Per-Infrastructure Cost (Exadata SKUs)</h3>\n')
        buf.write('<table class="cost-table data-table">\n')
        buf.write('<thead><tr><th>Infrastructure</th><th>VM Cluster</th><th>Category</th>'
                  '<th class="num">Daily (USD)</th><th class="num">30-Day (USD)</th></tr></thead>\n')
        buf.write('<tbody>\n')
        row_idx = 0
        for infra in infras:
            rows = _build_infra_cost_rows(infra, resource_cost_map)
            if rows is None:
                continue
            currency = rows[0]["currency"] if rows else "USD"
            total_d = total_m = 0.0
            for i, r in enumerate(rows):
                alt = ' class="alt"' if row_idx % 2 else ""
                infra_cell = (f'<td rowspan="{len(rows)+1}">{html.escape(infra.name)}</td>'
                              if i == 0 else "")
                vm_label = html.escape(r["vm_cluster_name"] or "—")
                buf.write(
                    f'<tr{alt}>{infra_cell}'
                    f'<td>{vm_label}</td>'
                    f'<td>{html.escape(r["category"])}</td>'
                    f'<td class="num">{r["daily"]:,.2f}</td>'
                    f'<td class="num">{r["30d"]:,.2f}</td></tr>\n'
                )
                total_d += r["daily"]
                total_m += r["30d"]
                row_idx += 1
            buf.write(
                f'<tr class="total-row">'
                f'<td colspan="2"><strong>TOTAL</strong></td>'
                f'<td class="num"><strong>{total_d:,.2f}</strong></td>'
                f'<td class="num"><strong>{total_m:,.2f}</strong></td></tr>\n'
            )
            row_idx += 1
        buf.write('</tbody></table>\n</div>\n')

    for comp_id, entries in cost_map.items():
        if not entries:
            continue
        currency    = entries[0].currency
        comp_name   = html.escape(entries[0].compartment_name or comp_id)
        total_daily = sum(e.cost_daily for e in entries)
        total_30d   = sum(e.cost_30d   for e in entries)

        buf.write('<div class="cost-compartment">\n')
        buf.write(f'<h3 class="cost-compartment-name">{comp_name}</h3>\n')

        # Infrastructure member list
        members = infra_map.get(comp_id, [])
        if members:
            buf.write('<ul class="cost-infra-list">\n')
            for m in members:
                buf.write(f'  <li>{html.escape(m)}</li>\n')
            buf.write('</ul>\n')
        else:
            buf.write('<p class="cost-no-infra">(No collected infrastructures in this compartment)</p>\n')

        # SKU cost table
        buf.write(f'''<table class="cost-table data-table">
<thead><tr>
  <th>SKU Part #</th><th>SKU Name</th><th>Service</th>
  <th class="num">Daily ({html.escape(currency)})</th>
  <th class="num">30-Day ({html.escape(currency)})</th>
</tr></thead>
<tbody>
''')
        for i, e in enumerate(entries):
            row_cls = ' class="alt"' if i % 2 else ""
            buf.write(
                f'<tr{row_cls}>'
                f'<td>{html.escape(e.sku_part_number)}</td>'
                f'<td>{html.escape(e.sku_name)}</td>'
                f'<td>{html.escape(e.service)}</td>'
                f'<td class="num">{e.cost_daily:,.2f}</td>'
                f'<td class="num">{e.cost_30d:,.2f}</td>'
                f'</tr>\n'
            )
        buf.write(
            f'<tr class="total-row">'
            f'<td colspan="3"><strong>TOTAL</strong></td>'
            f'<td class="num"><strong>{total_daily:,.2f}</strong></td>'
            f'<td class="num"><strong>{total_30d:,.2f}</strong></td>'
            f'</tr>\n'
        )
        buf.write('</tbody></table>\n')
        buf.write('</div>\n')  # .cost-compartment

    buf.write('</section>\n')  # #cost-summary


def _html_row(label: str, value: str, css_class: str = "", indent: str = "          ") -> str:
    esc_label = html.escape(label)
    esc_value = html.escape(str(value))
    if css_class:
        return f'{indent}<tr><td class="label">{esc_label}</td><td class="{css_class}">{esc_value}</td></tr>\n'
    return f'{indent}<tr><td class="label">{esc_label}</td><td>{esc_value}</td></tr>\n'


def _render_infra_html(infra: ExadataInfrastructure, buf: io.StringIO):
    buf.write(f'  <div class="section" id="{html.escape(infra.infra_id)}">\n')
    buf.write(f'    <h2>Exadata Cloud Infrastructure: {html.escape(infra.name)}</h2>\n')
    buf.write('    <table>\n')
    if infra.compartment_name:
        buf.write(_html_row("Compartment", infra.compartment_name))
    buf.write(_html_row("Shape", infra.shape))
    buf.write(_html_row("Created", infra.time_created))
    buf.write(_html_row("Compute Nodes", infra.compute_count))
    buf.write(_html_row("OCPUs", infra.max_cpu_count))
    buf.write(_html_row("Storage Nodes", infra.storage_count))
    buf.write(_html_row("Storage Size", f"{infra.storage_size_tb} TB"))
    buf.write(_html_row("Storage Server Version", infra.storage_server_version))
    buf.write(_html_row("DB Server Version", f"v{infra.db_server_version}"))
    buf.write(_html_row("Customer Contacts", infra.customer_contacts))
    buf.write(_html_row("Availability Domain", infra.availability_domain))
    buf.write(_html_row("Subscription", infra.subscription_id))

    # Available updates
    updates = []
    if infra.monthly_db_server_version != "N/A" and infra.monthly_db_server_version != infra.db_server_version:
        updates.append(f"DB Server: v{infra.db_server_version} &rarr; v{html.escape(infra.monthly_db_server_version)}")
    if infra.monthly_storage_server_version != "N/A" and infra.monthly_storage_server_version != infra.storage_server_version:
        updates.append(f"Storage Server: v{infra.storage_server_version} &rarr; v{html.escape(infra.monthly_storage_server_version)}")
    if updates:
        buf.write(f'          <tr><td class="label">Updates Available</td><td class="state-other">{" | ".join(updates)}</td></tr>\n')
    else:
        buf.write(f'          <tr><td class="label">Updates Available</td><td class="state-available">Up to date</td></tr>\n')

    # Maintenance schedule
    if infra.next_maintenance:
        m = infra.next_maintenance
        parts = [html.escape(m.time_scheduled), html.escape(m.maintenance_subtype)]
        if m.patching_mode != "N/A":
            parts.append(f"({html.escape(m.patching_mode)})")
        targets = []
        if m.target_db_server_version != "N/A":
            targets.append(f"DB: v{html.escape(m.target_db_server_version)}")
        if m.target_storage_server_version != "N/A":
            targets.append(f"Storage: v{html.escape(m.target_storage_server_version)}")
        if targets:
            parts.append(f"&rarr; {' / '.join(targets)}")
        state_cls = _state_css_class(m.lifecycle_state)
        buf.write(f'          <tr><td class="label">Next Maintenance</td>'
                  f'<td>{"  ".join(parts)} <span class="{state_cls}">[{html.escape(m.lifecycle_state)}]</span></td></tr>\n')
    else:
        buf.write('          <tr><td class="label">Next Maintenance</td><td>None scheduled</td></tr>\n')

    if infra.last_maintenance:
        m = infra.last_maintenance
        state_cls = _state_css_class(m.lifecycle_state)
        buf.write(f'          <tr><td class="label">Last Maintenance</td>'
                  f'<td>{html.escape(m.time_scheduled)}  {html.escape(m.maintenance_subtype)}  '
                  f'<span class="{state_cls}">{html.escape(m.lifecycle_state)}</span></td></tr>\n')

    buf.write('    </table>\n')

    # Advisory note for legacy shapes
    if infra.notes:
        buf.write(f'    <div class="warning">{html.escape(infra.notes)}</div>\n')

    # Capacity Available table
    cap = _capacity_summary(infra)

    def _avail_class(val):
        if val is None:
            return ""
        return "state-available" if val > 0 else "state-stopped"

    buf.write('    <h3>Capacity Available</h3>\n')
    buf.write('    <table>\n')
    buf.write('      <tr><td class="label">Resource</td><td class="label">Total</td>'
              '<td class="label">Used</td><td class="label">Available</td></tr>\n')
    buf.write(f'      <tr><td>{html.escape(cap["cpu_label"])}</td>'
              f'<td>{html.escape(_fmt_num(cap["total_cpu"]))}</td>'
              f'<td>{html.escape(_fmt_num(cap["used_cpu"]))}</td>'
              f'<td class="{_avail_class(cap["avail_cpu"])}">{html.escape(_fmt_num(cap["avail_cpu"]))}</td></tr>\n')
    buf.write(f'      <tr><td>Memory (GB)</td>'
              f'<td>{html.escape(_fmt_num(cap["total_mem_gb"]))}</td>'
              f'<td>{html.escape(_fmt_num(cap["used_mem_gb"]))}</td>'
              f'<td class="{_avail_class(cap["avail_mem_gb"])}">{html.escape(_fmt_num(cap["avail_mem_gb"]))}</td></tr>\n')
    buf.write(f'      <tr><td>Local/OS (GB)</td>'
              f'<td>{html.escape(_fmt_num(cap["total_local_gb"]))}</td>'
              f'<td>{html.escape(_fmt_num(cap["used_local_gb"]))}</td>'
              f'<td class="{_avail_class(cap["avail_local_gb"])}">{html.escape(_fmt_num(cap["avail_local_gb"]))}</td></tr>\n')
    buf.write(f'      <tr><td>ASM Storage (TB)</td>'
              f'<td>{html.escape(_fmt_num(cap["total_asm_tb"]))}</td>'
              f'<td>{html.escape(_fmt_num(cap["used_asm_tb"]))}</td>'
              f'<td class="{_avail_class(cap["avail_asm_tb"])}">{html.escape(_fmt_num(cap["avail_asm_tb"]))}</td></tr>\n')
    buf.write('    </table>\n')

    if cap.get("capacity_note"):
        buf.write(f'    <div class="warning">{html.escape(cap["capacity_note"])}</div>\n')

    buf.write('  </div>\n')

    for vm in infra.vm_clusters:
        _render_vm_cluster_html(vm, buf)


def _render_vm_cluster_html(vm: VMCluster, buf: io.StringIO):
    buf.write(f'  <div class="section" id="vm-{html.escape(vm.vm_cluster_id)}">\n')
    buf.write(f'    <h2>Cloud VM Cluster: {html.escape(vm.name)}</h2>\n')
    buf.write('    <table>\n')
    buf.write(_html_row("Version", vm.system_version))
    buf.write(f'          <tr><td class="label">Cluster State</td><td>{_state_badge(vm.lifecycle_state)}</td></tr>\n')
    buf.write(_html_row("OCPUs", vm.cpu_core_count))
    buf.write(_html_row("Memory", f"{vm.memory_gb} GB"))
    buf.write(_html_row("Node Count", vm.node_count))
    buf.write(_html_row("Local Storage", f"{vm.db_node_storage_size_in_gbs} GB"))
    buf.write(_html_row("License", vm.license_model))
    buf.write(_html_row("DATA DISKGROUP PCT", f"{vm.data_storage_pct}%"))
    buf.write(_html_row("SCAN DNS", vm.scan_dns_name))
    buf.write(_html_row("SCAN IPs", vm.scan_ips))
    buf.write(_html_row("SCAN Listener Port", vm.scan_port))
    buf.write(_html_row("SCAN TLS Port", vm.scan_tls_port))
    buf.write(_html_row("Network Security Groups", vm.nsg_ids))
    buf.write(_html_row("Cluster Name", vm.cluster_hostname))
    buf.write(_html_row("Cluster Storage Size", f"{vm.cluster_storage_size_tb} TB"))
    buf.write(_html_row("Client Subnet", f"{vm.client_subnet.name} (CIDR: {vm.client_subnet.cidr_block})"))
    buf.write(_html_row("Backup Subnet", f"{vm.backup_subnet.name} (CIDR: {vm.backup_subnet.cidr_block})"))
    buf.write(_html_row("GI Version", vm.gi_version))
    buf.write(_html_row("Created", vm.time_created))
    buf.write(_html_row("Availability Domain", vm.availability_domain))
    buf.write(_html_row("Cloud Provider(s)", vm.cloud_providers))
    if vm.zone_id != "N/A":
        buf.write(_html_row("Zone ID", vm.zone_id))
    buf.write(_html_row("Subscription", vm.subscription_id))
    if vm.tde_key_store_type != "N/A":
        buf.write(_html_row("TDE Key Store", vm.tde_key_store_type))

    # Available updates
    if vm.available_updates:
        update_parts = []
        for u in vm.available_updates:
            update_parts.append(
                f"{html.escape(u.update_type)}: v{html.escape(u.version)} "
                f"(released {html.escape(u.time_released)}) [{html.escape(u.lifecycle_state)}]"
            )
        buf.write(f'          <tr><td class="label">Available Updates</td>'
                  f'<td class="state-other">{"<br>".join(update_parts)}</td></tr>\n')
    elif vm.updates_unavailable:
        buf.write(f'          <tr><td class="label">Available Updates</td>'
                  f'<td class="state-other">{html.escape(UPDATES_UNKNOWN)}</td></tr>\n')
    else:
        buf.write(f'          <tr><td class="label">Available Updates</td>'
                  f'<td class="state-available">Up to date</td></tr>\n')

    buf.write('    </table>\n')

    # 7-day metrics section (optional)
    if vm.metrics is not None:
        _render_metrics_html(vm.metrics, buf, indent="    ", include_memory=True)

    # DB Nodes
    buf.write('    <div class="sub-section">\n')
    buf.write('      <h3>DB Node Details</h3>\n')
    if vm.db_nodes:
        buf.write('      <div class="node-cards">\n')
        for n in vm.db_nodes:
            buf.write(
                f'        <div class="node-card">\n'
                f'          <div class="node-card-header">'
                f'<span class="node-hostname">{html.escape(n.hostname)}</span>'
                f'{_state_badge(n.lifecycle_state)}'
                f'</div>\n'
                f'          <div class="node-card-grid">\n'
                f'            <div class="node-kv"><span class="node-k">CPUs</span><span class="node-v">{html.escape(n.cpu_core_count)}</span></div>\n'
                f'            <div class="node-kv"><span class="node-k">Memory (GB)</span><span class="node-v">{html.escape(n.memory_size_in_gbs)}</span></div>\n'
                f'            <div class="node-kv"><span class="node-k">Local Storage (GB)</span><span class="node-v">{html.escape(n.db_node_storage_size_in_gbs)}</span></div>\n'
                f'            <div class="node-kv"><span class="node-k">Fault Domain</span><span class="node-v">{html.escape(n.fault_domain)}</span></div>\n'
                f'            <div class="node-kv"><span class="node-k">Client IP</span><span class="node-v">{html.escape(n.client_ip)}</span></div>\n'
                f'            <div class="node-kv"><span class="node-k">Backup IP</span><span class="node-v">{html.escape(n.backup_ip)}</span></div>\n'
                f'          </div>\n'
                f'        </div>\n'
            )
        buf.write('      </div>\n')
    else:
        buf.write('      <p>N/A</p>\n')
    buf.write('    </div>\n')

    # DB Homes
    if vm.db_homes:
        buf.write('    <div class="sub-section">\n')
        buf.write('      <h3>Database Details</h3>\n')
        for home in vm.db_homes:
            buf.write(f'      <details open>\n')
            buf.write(f'        <summary><b>DB Home:</b> {html.escape(home.name)} (Version: {html.escape(home.db_version)})</summary>\n')
            for db in home.databases:
                buf.write('        <table>\n')
                buf.write(_html_row("Database", db.name))
                if db.db_unique_name != db.name and db.db_unique_name != "N/A":
                    buf.write(_html_row("DB Unique Name", db.db_unique_name))
                buf.write(f'          <tr><td class="label">Status</td><td>{_state_badge(db.lifecycle_state)}</td></tr>\n')
                buf.write(_html_row("Character Set", db.character_set))
                # Data Guard
                if db.dg_role != "None" and db.dg_role != "N/A":
                    dg_val = db.dg_role
                    if db.dg_protection_mode != "N/A":
                        dg_val += f"  |  Mode: {db.dg_protection_mode}"
                    if db.dg_transport_type != "N/A":
                        dg_val += f"  |  Transport: {db.dg_transport_type}"
                    if db.dg_apply_lag != "N/A":
                        dg_val += f"  |  Apply Lag: {db.dg_apply_lag}"
                    buf.write(_html_row("Data Guard Role", dg_val))
                else:
                    buf.write(_html_row("Data Guard", "None"))
                buf.write(_html_row("Encryption", db.encryption))
                if any(v != "N/A" for v in (db.data_storage_gb, db.reco_storage_gb, db.redo_storage_gb)):
                    buf.write(_html_row("Storage (GB)",
                        f"DATA: {db.data_storage_gb} | RECO: {db.reco_storage_gb} | Redo: {db.redo_storage_gb}"))
                buf.write(_html_row("Backups Enabled", db.backup_enabled))
                buf.write(_html_row("Full Backup Day", db.full_backup_day))
                buf.write(_html_row("Backup Window", db.backup_window))
                buf.write(_html_row("Full Backup Window", db.full_backup_window))
                buf.write(_html_row("Retention (days)", db.recovery_window_days))
                buf.write(_html_row("Backup Destination", db.backup_destination))
                buf.write('          <tr><td class="label">Connection Strings</td><td>')
                if db.connection_strings:
                    for k, v in db.connection_strings.items():
                        v_esc = html.escape(str(v))
                        v_attr = html.escape(str(v))
                        buf.write(f'<div class="conn-string"><span><b>{html.escape(k)}</b>: {v_esc}</span>'
                                  f'<button class="copy-btn" data-conn="{v_attr}" onclick="copyConn(this)">Copy</button></div>')
                else:
                    buf.write('N/A')
                buf.write('</td></tr>\n')
                buf.write('        </table>\n')

                for pdb in db.pdbs:
                    buf.write('        <table>\n')
                    buf.write(_html_row("PDB", pdb.name))
                    buf.write(f'          <tr><td class="label">PDB State</td><td>{_state_badge(pdb.lifecycle_state)}</td></tr>\n')
                    buf.write(f'          <tr><td class="label">Open Mode</td><td>{_state_badge(pdb.open_mode)}</td></tr>\n')
                    buf.write(_html_row("Restricted", pdb.is_restricted))
                    if pdb.node_open_modes != "N/A":
                        buf.write(_html_row("Node Open Modes", pdb.node_open_modes))
                    buf.write(_html_row("Encryption", pdb.encryption))
                    buf.write('          <tr><td class="label">PDB Connection Strings</td><td>')
                    if pdb.connection_strings:
                        for k, v in pdb.connection_strings.items():
                            v_esc = html.escape(str(v))
                            v_attr = html.escape(str(v))
                            buf.write(f'<div class="conn-string"><span><b>{html.escape(k)}</b>: {v_esc}</span>'
                                      f'<button class="copy-btn" data-conn="{v_attr}" onclick="copyConn(this)">Copy</button></div>')
                    else:
                        buf.write('N/A')
                    buf.write('</td></tr>\n')
                    buf.write('        </table>\n')

            buf.write('      </details>\n')
        buf.write('    </div>\n')

    buf.write('  </div>\n')


_HTML_LIGHT_THEME = """
  /* === LIGHT THEME OVERRIDES === */
  body {
    background-color: #f8fafc;
    background-image: linear-gradient(rgba(37,99,235,0.04) 1px, transparent 1px),
                      linear-gradient(90deg, rgba(37,99,235,0.04) 1px, transparent 1px);
    background-size: 48px 48px;
  }
  :root {
    --primary:        #2563eb;
    --primary-light:  #dbeafe;
    --primary-border: #93c5fd;
    --teal:        #0d9488;
    --teal-light:  #ccfbf1;
    --teal-border: #5eead4;
    --orange:        #dc2626;
    --orange-light:  #fee2e2;
    --orange-border: #fca5a5;
    --amber:        #92400e;
    --amber-light:  #fef3c7;
    --amber-border: #fcd34d;
    --surface:  #f1f5f9;
    --surface-alt: #e2e8f0;
    --border:   #e2e8f0;
    --text:  #1e293b;
    --muted: #64748b;
    --faint: #94a3b8;
  }
  #report-nav {
    background: rgba(255,255,255,0.92);
    border-bottom: 1px solid #e2e8f0;
    box-shadow: 0 1px 8px rgba(0,0,0,0.08);
  }
  #report-nav-title { color: var(--primary); }
  .nav-link { color: var(--muted); border-color: transparent; }
  .nav-link:hover, .nav-link.active { background: var(--primary-light); color: var(--primary); border-color: var(--primary-border); }
  .nav-btn { background: #fff; border-color: #e2e8f0; color: var(--muted); }
  .nav-btn:hover { border-color: var(--primary); color: var(--primary); background: var(--primary-light); }
  #report-search { background: #fff; border-color: #93c5fd; color: var(--text); }
  #report-search:focus { border-color: var(--primary); background: var(--primary-light); box-shadow: 0 0 10px rgba(37,99,235,0.12); }
  #report-search::placeholder { color: var(--faint); }
  h1 { color: #0f172a; }
  h1::after { background: linear-gradient(90deg, var(--primary), transparent); }
  h2 { color: var(--text); border-bottom-color: #e2e8f0; }
  h3 { color: #475569; }
  h4 { color: var(--primary); }
  .section { background: #fff; border-color: #e2e8f0; box-shadow: 0 1px 4px rgba(0,0,0,0.06), 0 4px 16px rgba(0,0,0,0.03); }
  .section::before { background: linear-gradient(90deg, transparent, var(--primary), var(--teal), transparent); }
  .section:hover { box-shadow: 0 4px 24px rgba(0,0,0,0.09); }
  .sub-section { background: var(--surface); border-color: #e2e8f0; }
  .sub-section:hover { border-color: #93c5fd; }
  table td { border-bottom-color: #f1f5f9; }
  table tr:nth-child(even) { background: #f8fafc; }
  table tr:hover { background: #eff6ff; }
  td.label { color: #475569; }
  .badge-available { box-shadow: none; }
  details { border-color: #e2e8f0; }
  summary { background: #f0f7ff; color: var(--primary); }
  summary::before { color: var(--primary); }
  details[open] > *:not(summary) { background: #f8fafc; }
  summary:hover { background: #dbeafe; }
  .conn-string { background: #f8fafc; border-color: #dbeafe; color: #1d4ed8; }
  .conn-string:hover { background: #eff6ff; border-color: #93c5fd; }
  .copy-btn { background: #dbeafe; border-color: #93c5fd; color: var(--primary); }
  .copy-btn:hover { background: #bfdbfe; border-color: var(--primary); box-shadow: 0 0 8px rgba(37,99,235,0.15); }
  .topo-cluster { background: #fff; border-color: #e2e8f0; }
  .topo-cluster:hover { box-shadow: 0 4px 16px rgba(37,99,235,0.15); border-color: #93c5fd; }
  .node-card { background: var(--surface); border-color: #e2e8f0; }
  .node-card:hover { border-color: #93c5fd; }
  .region-section { border-left-color: var(--primary); }
  .region-heading { color: var(--primary); border-bottom-color: #93c5fd; }
  .report-tenancy { color: var(--primary); background: var(--primary-light); border-color: var(--primary-border); }
  .report-footer { border-top-color: #e2e8f0; }
  .metrics-section { background: var(--primary-light); border-color: var(--primary-border); }
  .node-detail { background: #eff6ff; border-color: #93c5fd; color: var(--primary); }
  a { color: var(--primary); } a:hover { color: #1d4ed8; }
"""


def _emit_html_header(buf: io.StringIO, theme: str = "light"):
    buf.write("""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Oracle Database Cloud Report</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Syne:wght@600;700;800&family=IBM+Plex+Mono:wght@400;500&family=IBM+Plex+Sans:wght@400;500;600&display=swap" rel="stylesheet">
<style>
  :root {
    /* Accent */
    --primary:        #00ccff;
    --primary-light:  rgba(0,204,255,0.10);
    --primary-border: rgba(0,204,255,0.28);
    /* State: available */
    --teal:        #1ed9a0;
    --teal-light:  rgba(30,217,160,0.10);
    --teal-border: rgba(30,217,160,0.30);
    /* State: stopped */
    --orange:        #ff5a5a;
    --orange-light:  rgba(255,90,90,0.10);
    --orange-border: rgba(255,90,90,0.30);
    /* State: other */
    --amber:        #f7aa30;
    --amber-light:  rgba(247,170,48,0.10);
    --amber-border: rgba(247,170,48,0.30);
    /* Surfaces */
    --surface:  #131d35;
    --surface-alt: #1e2d4a;
    --border:   rgba(255,255,255,0.07);
    /* Text */
    --text:  #d8e3f5;
    --muted: #6e89b0;
    --faint: #334466;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html { scroll-behavior: smooth; }
  body {
    font-family: 'IBM Plex Sans', -apple-system, BlinkMacSystemFont, sans-serif;
    background-color: #07091a;
    background-image: linear-gradient(rgba(0,204,255,0.025) 1px, transparent 1px),
                      linear-gradient(90deg, rgba(0,204,255,0.025) 1px, transparent 1px);
    background-size: 48px 48px;
    color: var(--text);
    line-height: 1.6;
    padding-top: 52px;
    min-height: 100vh;
  }
  /* === NAV === */
  #report-nav {
    position: fixed; top: 0; left: 0; right: 0; height: 48px;
    background: rgba(7,9,26,0.88);
    backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
    border-bottom: 1px solid rgba(0,204,255,0.15);
    display: flex; align-items: center;
    padding: 0 20px; gap: 4px;
    z-index: 100; overflow-x: auto; white-space: nowrap;
    box-shadow: 0 1px 24px rgba(0,0,0,0.5);
  }
  #report-nav-title {
    font-family: 'Syne', sans-serif; font-weight: 700; font-size: .86em;
    color: var(--primary); margin-right: 14px; flex-shrink: 0;
    letter-spacing: .04em; text-transform: uppercase;
  }
  .nav-link {
    color: var(--muted); font-size: .77em; font-family: 'IBM Plex Sans', sans-serif;
    font-weight: 500; text-decoration: none; padding: 3px 10px;
    border-radius: 4px; flex-shrink: 0;
    border: 1px solid transparent;
    transition: background .15s, color .15s, border-color .15s;
  }
  .nav-link:hover, .nav-link.active {
    background: var(--primary-light); color: var(--primary);
    border-color: var(--primary-border); text-decoration: none;
  }
  .nav-controls {
    margin-left: auto; display: flex; gap: 6px; flex-shrink: 0;
    padding-left: 14px; border-left: 1px solid rgba(255,255,255,0.08);
    align-items: center;
  }
  .nav-btn {
    background: rgba(255,255,255,0.04); border: 1px solid rgba(255,255,255,0.10);
    border-radius: 4px; padding: 3px 12px; font-size: .75em;
    font-family: 'IBM Plex Sans', sans-serif; cursor: pointer; color: var(--muted);
    transition: border-color .15s, color .15s, background .15s;
  }
  .nav-btn:hover { border-color: var(--primary); color: var(--primary); background: var(--primary-light); }
  #report-search {
    background: rgba(255,255,255,0.05); border: 1px solid rgba(0,204,255,0.20);
    border-radius: 20px; padding: 3px 14px; color: var(--text);
    font-size: .78em; font-family: 'IBM Plex Sans', sans-serif;
    outline: none; width: 160px; transition: all .2s;
  }
  #report-search:focus {
    border-color: var(--primary); background: var(--primary-light);
    box-shadow: 0 0 12px rgba(0,204,255,0.15); width: 210px;
  }
  #report-search::placeholder { color: var(--faint); }
  /* === LAYOUT === */
  .report-container { max-width: 1280px; margin: 0 auto; padding: 28px; }
  h1 {
    font-family: 'Syne', sans-serif; font-weight: 700; font-size: 1.9em;
    color: #fff; letter-spacing: -.01em; margin-bottom: 12px;
  }
  h1::after {
    content: ''; display: block; height: 2px; width: 56px; margin-top: 8px;
    background: linear-gradient(90deg, var(--primary), transparent);
  }
  h2 {
    font-family: 'Syne', sans-serif; font-weight: 600; font-size: 1.12em;
    color: var(--text); letter-spacing: 0;
    padding-bottom: 8px; margin: 20px 0 12px 0;
    border-bottom: 1px solid var(--border);
  }
  h3 {
    font-family: 'Syne', sans-serif; font-weight: 600; font-size: .88em;
    color: var(--muted); margin: 16px 0 8px 0;
    letter-spacing: .04em; text-transform: uppercase;
  }
  h4 {
    font-family: 'Syne', sans-serif; font-weight: 600; font-size: .88em;
    color: var(--primary); margin: 10px 0 6px 0; letter-spacing: 0;
  }
  /* === SECTION CARDS === */
  .section {
    background: #0d1428; border: 1px solid var(--border);
    border-radius: 12px; padding: 24px; margin-bottom: 24px;
    position: relative; overflow: hidden;
    box-shadow: 0 4px 40px rgba(0,0,0,0.45);
    transition: box-shadow .25s;
  }
  .section::before {
    content: ''; position: absolute; top: 0; left: 0; right: 0; height: 2px;
    background: linear-gradient(90deg, transparent 0%, var(--primary) 40%, var(--teal) 75%, transparent 100%);
    opacity: .7;
  }
  .section:hover { box-shadow: 0 6px 56px rgba(0,0,0,0.55), 0 0 0 1px rgba(0,204,255,0.07); }
  .section > h2:first-child { margin-top: 0; }
  .sub-section {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 8px; padding: 14px 18px; margin: 12px 0;
    transition: border-color .2s;
  }
  .sub-section:hover { border-color: rgba(0,204,255,0.15); }
  /* === TABLES === */
  table { width: 100%; border-collapse: collapse; margin: 8px 0; }
  table td { padding: 7px 14px; border-bottom: 1px solid rgba(255,255,255,0.04); vertical-align: top; font-size: .9em; }
  table tr:nth-child(even) { background: rgba(255,255,255,0.02); }
  table tr:hover { background: rgba(0,204,255,0.04); }
  td.label {
    font-weight: 600; color: var(--muted); white-space: nowrap; width: 210px;
    font-size: .85em;
  }
  /* === BADGES === */
  .badge {
    display: inline-flex; align-items: center; gap: 5px;
    font-family: 'IBM Plex Sans', sans-serif; font-weight: 700; font-size: .82em;
    padding: 3px 12px; border-radius: 999px; border: 1px solid transparent; letter-spacing: .02em;
  }
  .badge-available { color: var(--teal); background: var(--teal-light); border-color: var(--teal-border); box-shadow: 0 0 10px rgba(30,217,160,0.15); }
  .badge-stopped   { color: var(--orange); background: var(--orange-light); border-color: var(--orange-border); }
  .badge-other     { color: var(--amber); background: var(--amber-light); border-color: var(--amber-border); }
  .state-available { color: var(--teal); font-weight: 700; }
  .state-stopped   { color: var(--orange); font-weight: 700; }
  .state-other     { color: var(--amber); font-weight: 700; }
  /* === DETAILS / SUMMARY === */
  details { margin: 10px 0; border: 1px solid var(--border); border-radius: 8px; }
  summary {
    cursor: pointer; font-family: 'Syne', sans-serif; font-weight: 700;
    font-size: .88em; padding: 9px 16px; color: var(--primary);
    letter-spacing: .04em; background: rgba(0,204,255,0.04);
    user-select: none; list-style: none; display: flex; align-items: center; gap: 8px;
    transition: background .15s; border-radius: 8px; line-height: 1.6;
  }
  details[open] > summary { border-radius: 8px 8px 0 0; }
  summary::-webkit-details-marker { display: none; }
  summary::before {
    content: '\\25B6'; font-size: .62em; color: var(--primary);
    transition: transform .2s; flex-shrink: 0;
  }
  details[open] summary::before { transform: rotate(90deg); }
  summary:hover { background: rgba(0,204,255,0.09); }
  details > *:not(summary) { padding: 8px 12px; background: rgba(0,0,0,0.2); animation: slide-in .18s ease; }
  @keyframes slide-in { from { opacity: 0; transform: translateY(-5px); } to { opacity: 1; transform: translateY(0); } }
  /* === CONN-STRINGS / TOOL CONFIG === */
  .conn-string {
    font-family: 'IBM Plex Mono', 'SFMono-Regular', Consolas, monospace;
    font-size: .82em; word-break: break-all;
    background: rgba(0,0,0,0.25); border: 1px solid rgba(0,204,255,0.10);
    padding: 5px 10px; border-radius: 5px;
    display: flex; align-items: flex-start; gap: 8px; margin: 3px 0;
    color: rgba(0,204,255,0.82);
    transition: background .15s, border-color .15s;
  }
  .conn-string:hover { background: rgba(0,204,255,0.05); border-color: rgba(0,204,255,0.22); }
  .conn-string span { flex: 1; }
  .copy-btn {
    flex-shrink: 0; background: rgba(0,204,255,0.08);
    border: 1px solid rgba(0,204,255,0.25); border-radius: 999px;
    padding: 2px 12px; font-size: .74em; font-family: 'IBM Plex Sans', sans-serif;
    font-weight: 600; cursor: pointer; color: var(--primary); line-height: 1.7;
    transition: all .15s;
  }
  .copy-btn:hover { background: rgba(0,204,255,0.18); border-color: var(--primary); box-shadow: 0 0 10px rgba(0,204,255,0.2); }
  .copy-btn.copied { background: var(--teal-light); border-color: var(--teal-border); color: var(--teal); }
  /* === MISC === */
  .report-tenancy {
    font-family: 'Syne', sans-serif; font-size: 1em; font-weight: 700;
    color: var(--primary); background: var(--primary-light);
    border: 1px solid var(--primary-border); border-radius: 6px;
    padding: 6px 16px; display: inline-block; margin-bottom: 8px; letter-spacing: .04em;
  }
  .report-meta { color: var(--faint); font-size: .88em; margin-bottom: 20px; }
  .report-footer {
    border-top: 1px solid var(--border); margin-top: 36px; padding-top: 14px;
    color: var(--faint); font-size: .8em;
    display: flex; justify-content: space-between; flex-wrap: wrap; gap: 6px;
  }
  .warning {
    background: var(--amber-light); border: 1px solid var(--amber-border);
    border-radius: 6px; color: var(--amber); font-weight: 600; padding: 8px 16px; margin: 10px 0;
  }
  .node-detail {
    display: inline-block; background: var(--primary-light);
    border: 1px solid var(--primary-border); border-radius: 4px;
    padding: 2px 8px; margin: 2px 4px 2px 0; font-size: .9em; color: var(--primary);
  }
  a { color: var(--primary); text-decoration: none; }
  a:hover { color: #6ee7ff; text-decoration: underline; }
  /* === REGION === */
  .region-section { border-left: 3px solid var(--primary); padding-left: 20px; margin: 32px 0; }
  .region-heading {
    font-family: 'Syne', sans-serif; font-weight: 700; font-size: 1.28em;
    color: var(--primary); padding-bottom: 8px; margin: 0 0 18px 0;
    border-bottom: 1px solid var(--primary-border); letter-spacing: 0;
  }
  /* === METRICS === */
  .metrics-section { background: var(--primary-light); border: 1px solid var(--primary-border); border-radius: 8px; padding: 14px 18px; margin: 12px 0; }
  .metrics-section h3 { color: var(--primary); margin: 0 0 8px 0; font-size: .92em; }
  /* ── Cost Summary ──────────────────────────────────── */
  #cost-summary { margin-top: 2rem; }
  .cost-compartment { margin: 1.5rem 0 2rem; padding: 1rem 1.2rem;
      border-left: 4px solid var(--primary); background: var(--surface); border-radius: 6px; }
  .cost-compartment-name { font-size: 1.05rem; color: var(--primary); margin: 0 0 .6rem; }
  .cost-infra-list { margin: .2rem 0 .8rem 1.2rem; padding: 0; font-size: .88rem; color: var(--muted); }
  .cost-infra-list li { margin-bottom: .2rem; }
  .cost-no-infra { font-size: .85rem; color: var(--muted); font-style: italic; margin: 0 0 .6rem; }
  .cost-table { width: 100%; border-collapse: collapse; font-size: .85rem; margin-top: .5rem; }
  .cost-table th { background: var(--primary); color: #fff; padding: .4rem .7rem; text-align: left; }
  .cost-table th.num, .cost-table td.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
  .cost-table td { padding: .35rem .7rem; border-bottom: 1px solid var(--border); }
  .cost-table tr.alt td { background: var(--surface-alt); }
  .cost-table tr.total-row td { border-top: 2px solid var(--border); font-weight: 600; background: var(--surface-alt); }
  /* === TOPOLOGY === */
  .topo-root { display: flex; flex-direction: column; gap: 16px; }
  .topo-infra { border: 1px solid var(--primary-border); border-radius: 10px; padding: 16px 18px; background: var(--surface); }
  .topo-infra-header { font-family: 'Syne', sans-serif; font-weight: 600; font-size: 1em; color: var(--text); margin-bottom: 10px; }
  .topo-infra-meta { font-weight: 400; font-size: .84em; color: var(--muted); margin-left: 10px; }
  .topo-clusters-label { font-size: .7em; font-weight: 600; text-transform: uppercase; letter-spacing: .07em; color: var(--muted); margin-bottom: 8px; }
  .topo-clusters { display: flex; flex-wrap: wrap; gap: 12px; }
  .topo-cluster {
    border: 1px solid var(--border); border-radius: 8px; padding: 12px 16px;
    background: #0d1428; min-width: 200px; text-decoration: none; color: inherit;
    transition: box-shadow .2s, border-color .2s, transform .2s; display: block;
  }
  .topo-cluster:hover { box-shadow: 0 4px 24px rgba(0,204,255,0.18); border-color: var(--primary-border); transform: translateY(-2px); text-decoration: none; }
  .topo-cluster-name { font-family: 'Syne', sans-serif; font-weight: 600; font-size: .92em; color: var(--text); margin-bottom: 4px; }
  .topo-cluster-state { font-size: .8em; margin-bottom: 6px; font-weight: 600; }
  .topo-cluster-stats { font-size: .8em; color: var(--muted); margin-bottom: 8px; border-bottom: 1px solid var(--border); padding-bottom: 6px; }
  .topo-subnet { font-size: .78em; margin-bottom: 6px; }
  .topo-subnet-label { display: inline-block; font-size: .7em; font-weight: 700; color: #000; background: var(--primary); border-radius: 3px; padding: 1px 6px; margin-bottom: 3px; text-transform: uppercase; letter-spacing: .05em; }
  .topo-subnet-name { color: var(--text); display: block; word-break: break-word; }
  .topo-subnet-cidr { font-family: 'IBM Plex Mono', monospace; font-size: .85em; color: var(--primary); display: block; }
  .topo-db-badge { display: inline-block; margin-top: 8px; font-size: .76em; background: var(--primary-light); color: var(--primary); border-radius: 4px; padding: 2px 8px; }
  /* === NODE CARDS === */
  .node-cards { display: flex; flex-wrap: wrap; gap: 12px; margin-top: 10px; }
  .node-card { border: 1px solid var(--border); border-radius: 8px; padding: 12px 16px; min-width: 240px; flex: 1 1 240px; background: var(--surface); transition: border-color .2s; }
  .node-card:hover { border-color: var(--primary-border); }
  .node-card-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; padding-bottom: 8px; border-bottom: 1px solid var(--border); gap: 8px; }
  .node-hostname { font-family: 'Syne', sans-serif; font-weight: 600; font-size: .92em; color: var(--text); word-break: break-all; }
  .node-card-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 6px 14px; }
  .node-kv { display: flex; flex-direction: column; }
  .node-k { font-size: .68em; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: .06em; }
  .node-v { font-size: .86em; color: var(--text); word-break: break-all; }
  /* === SEARCH FILTER === */
  .sub-section.search-hidden { display: none; }
  /* === RESPONSIVE === */
  @media (max-width: 768px) {
    body { padding-top: 0; } #report-nav { display: none; }
    td.label { width: auto; display: block; font-size: .72em; padding-bottom: 2px; }
    table td { display: block; width: 100%; }
    .section { padding: 16px; } .report-container { padding: 16px; }
  }
  /* === PRINT (light fallback) === */
  @media print {
    body { padding-top: 0; background: #fff; color: #000; background-image: none; }
    #report-nav { display: none; }
    .section { break-inside: avoid; box-shadow: none; border: 1px solid #ccc; background: #fff; }
    .section::before { display: none; }
    .sub-section { background: #f5f5f5; }
    h1, h2, h3, h4 { font-family: sans-serif; color: #000; }
    h1::after { background: #000; }
    td.label { color: #444; }
    .badge-available { color: #0a7a50; background: #e0fff4; border-color: #0a7a50; box-shadow: none; }
    .badge-stopped   { color: #a00; background: #ffe0e0; border-color: #a00; }
    .badge-other     { color: #7a4a00; background: #fff3cd; border-color: #7a4a00; }
    .conn-string { color: #333; background: #f5f5f5; border-color: #ccc; }
    details { display: block !important; border: 1px solid #ddd; }
    details > * { display: block !important; background: #fff; }
    summary { background: #f0f0f0; color: #0050a0; }
    summary::before { display: none; }
    .copy-btn { display: none; }
    a { color: #0050a0; }
  }
</style>
""")
    if theme == "light":
        buf.write("<style>" + _HTML_LIGHT_THEME + "</style>\n")
    buf.write("""<script>
function copyConn(btn) {
  var text = btn.getAttribute("data-conn");
  var orig = btn.textContent;
  navigator.clipboard.writeText(text).then(function() {
    btn.textContent = "Copied!";
    btn.classList.add("copied");
    setTimeout(function() { btn.textContent = orig; btn.classList.remove("copied"); }, 1500);
  }).catch(function() {
    btn.textContent = "Error"; setTimeout(function() { btn.textContent = orig; }, 1500);
  });
}
function toggleAll(open) {
  document.querySelectorAll('details').forEach(function(d) { d.open = open; });
}
function filterReport(q) {
  q = q.toLowerCase().trim();
  document.querySelectorAll('.sub-section').forEach(function(el) {
    el.classList.toggle('search-hidden', !!(q && !el.textContent.toLowerCase().includes(q)));
  });
  document.querySelectorAll('.section').forEach(function(sec) {
    var subs = sec.querySelectorAll('.sub-section');
    if (!subs.length) return;
    var anyVisible = !q || Array.from(subs).some(function(s) { return !s.classList.contains('search-hidden'); });
    sec.style.display = anyVisible ? '' : 'none';
  });
}
document.addEventListener('DOMContentLoaded', function() {
  var nav = document.getElementById('report-nav');
  var ctrl = document.querySelector('.nav-controls');
  var i = 0;
  var headings = [];
  document.querySelectorAll('.section > h2, .region-heading').forEach(function(h) {
    if (!h.id) { h.id = 'nav-s' + (i++); }
    var a = document.createElement('a');
    a.className = 'nav-link'; a.href = '#' + h.id;
    var txt = h.textContent.trim();
    a.textContent = txt.length > 32 ? txt.slice(0, 30) + '\u2026' : txt;
    a.title = txt;
    nav.insertBefore(a, ctrl);
    headings.push({ el: h, link: a });
  });
  if ('IntersectionObserver' in window && headings.length) {
    var activeLink = null;
    var obs = new IntersectionObserver(function(entries) {
      entries.forEach(function(e) {
        if (e.isIntersecting) {
          if (activeLink) activeLink.classList.remove('active');
          var found = headings.find(function(h) { return h.el === e.target; });
          if (found) { found.link.classList.add('active'); activeLink = found.link; }
        }
      });
    }, { rootMargin: '-10% 0px -80% 0px', threshold: 0 });
    headings.forEach(function(h) { obs.observe(h.el); });
  }
});
</script>
</head>
<body>
<nav id="report-nav">
  <span id="report-nav-title">Oracle DB Cloud</span>
  <div class="nav-controls">
    <input type="search" id="report-search" placeholder="Filter\u2026" oninput="filterReport(this.value)">
    <button class="nav-btn" onclick="toggleAll(true)">Expand all</button>
    <button class="nav-btn" onclick="toggleAll(false)">Collapse all</button>
  </div>
</nav>
<div class="report-container">
""")


def _emit_html_footer(buf: io.StringIO):
    buf.write("</div>\n</body>\n</html>\n")

# ---------------------------------------------------------------------------
# CSV Renderer
# ---------------------------------------------------------------------------

# Child fields never become cells: each is a row type of its own, or flattened columns.
CSV_CHILD_FIELDS = frozenset({
    "vm_clusters", "db_homes", "databases", "pdbs", "db_nodes", "available_updates",
    "containers", "available_patches", "patch_history", "available_upgrades",
    "upgrade_history", "metrics", "next_maintenance", "last_maintenance",
    "client_subnet", "backup_subnet",
})
CSV_HEADER_PREFIX = "RecordType:"

_CAPACITY_KEYS = list(_capacity_summary(ExadataInfrastructure()))
_SUBNET_COLUMNS = ["client_subnet_name", "client_subnet_cidr_block",
                   "backup_subnet_name", "backup_subnet_cidr_block"]
_RESOURCE_COST_WINDOWS = ("daily", "30d")

# (record type, parent columns, dataclass, extra columns), in output order. Columns are the
# parent columns, then the dataclass columns, then the extras.
CSV_SECTIONS = (
    ("REPORT", [], None, ["schema_version", "tool_version", "tenancy", "generated",
                          "scan_complete", "costs_status"]),
    ("INFRA", [], ExadataInfrastructure, []),
    ("MAINTENANCE", ["infra_id", "window"], MaintenanceInfo, []),
    ("CAPACITY", ["infra_id"], None, _CAPACITY_KEYS),
    ("VM_CLUSTER", ["infra_id"], VMCluster, _SUBNET_COLUMNS),
    ("VM_UPDATE", ["vm_cluster_id"], VMClusterUpdate, []),
    ("DB_NODE", ["vm_cluster_id"], DBNode, []),
    ("EXASCALE_VAULT", [], ExascaleStorageVault, []),
    ("EXASCALE_VM_CLUSTER", [], ExascaleVmCluster, []),
    ("AVM_CLUSTER", [], CloudAutonomousVmCluster, []),
    ("ACD", [], AutonomousContainerDB, []),
    ("ADB", [], AutonomousDB, []),
    ("BASEDB_SYSTEM", [], BaseDBSystem, []),
    ("BASEDB_NODE", ["system_id"], DBNodeInfo, []),
    ("BASEDB_PATCH", ["system_id"], BaseDBPatch, []),
    ("BASEDB_PATCH_HISTORY", ["system_id"], BaseDBPatchHistory, []),
    ("BASEDB_UPGRADE", ["system_id"], BaseDBUpgrade, []),
    ("BASEDB_UPGRADE_HISTORY", ["system_id"], BaseDBUpgradeHistory, []),
    ("DB_HOME", ["parent_type", "parent_id"], DBHome, []),
    ("DATABASE", ["parent_type", "parent_id", "db_home_name"], Database, []),
    ("PDB", ["db_id"], PDB, []),
    ("METRICS", ["resource_type", "resource_id", "resource_name"], ResourceMetrics, []),
    ("COST", [], CostEntry, []),
    ("RESOURCE_COST", [], None, ["resource_id", "window", "category", "amount", "currency"]),
    ("ISSUE", [], ScanIssue, []),
)
CSV_RECORD_TYPES = [section[0] for section in CSV_SECTIONS]


def _csv_columns(cls) -> list[str]:
    return [f.name for f in fields(cls) if f.name not in CSV_CHILD_FIELDS]


def _csv_cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True)
    text = str(value)
    # Spreadsheet formula injection (R19): neutralise cells Excel would evaluate.
    # A leading "-" is left alone when the cell is a number (negative capacity values).
    if text.startswith(("=", "+", "@", "\t", "\r")):
        return "'" + text
    if text.startswith("-"):
        try:
            float(text)
        except ValueError:
            return "'" + text
    return text


def render_csv(infras, exascale_vaults, avm_clusters, adb_serverless, base_systems,
               output_file: str | None, tenancy_name: str = "",
               issues: "ScanIssueLog | None" = None, cost_map: dict | None = None,
               resource_cost_map: dict | None = None):
    fh = open(output_file, "w", newline="", encoding="utf-8") if output_file else sys.stdout
    try:
        _render_csv_body(fh, infras, exascale_vaults, avm_clusters, adb_serverless, base_systems,
                         tenancy_name, issues, cost_map, resource_cost_map)
    finally:
        if output_file:
            fh.close()


def _render_csv_body(fh, infras, exascale_vaults, avm_clusters, adb_serverless, base_systems,
                     tenancy_name, issues, cost_map, resource_cost_map):
    rows: dict[str, list[list[str]]] = {name: [] for name in CSV_RECORD_TYPES}

    def add(record_type, *parents, obj=None, extras=()):
        cols = _csv_columns(type(obj)) if obj is not None else []
        rows[record_type].append([record_type, *(_csv_cell(v) for v in (
            *parents, *(getattr(obj, c) for c in cols), *extras))])

    def add_metrics(resource_type, resource_id, resource_name, metrics):
        if metrics is not None:
            add("METRICS", resource_type, resource_id, resource_name, obj=metrics)

    def add_db_homes(parent_type, parent_id, db_homes):
        for home in db_homes:
            add("DB_HOME", parent_type, parent_id, obj=home)
            for db in home.databases:
                add("DATABASE", parent_type, parent_id, home.name, obj=db)
                for pdb in db.pdbs:
                    add("PDB", db.db_id, obj=pdb)

    add("REPORT", extras=[
        SCHEMA_VERSION, VERSION, tenancy_name or "", _report_generated(),
        "" if issues is None else str(len(issues) == 0),
        _costs_status(cost_map, resource_cost_map, issues)])

    for infra in infras:
        add("INFRA", obj=infra)
        for window, maint in (("NEXT", infra.next_maintenance), ("LAST", infra.last_maintenance)):
            if maint is not None:
                add("MAINTENANCE", infra.infra_id, window, obj=maint)
        cap = _capacity_summary(infra)
        add("CAPACITY", infra.infra_id, extras=[
            v if k in ("cpu_label", "capacity_note") else _fmt_num(v) for k, v in cap.items()])
        for vm in infra.vm_clusters:
            add("VM_CLUSTER", infra.infra_id, obj=vm, extras=[
                vm.client_subnet.name, vm.client_subnet.cidr_block,
                vm.backup_subnet.name, vm.backup_subnet.cidr_block])
            for u in vm.available_updates:
                add("VM_UPDATE", vm.vm_cluster_id, obj=u)
            for node in vm.db_nodes:
                add("DB_NODE", vm.vm_cluster_id, obj=node)
            add_db_homes("VM_CLUSTER", vm.vm_cluster_id, vm.db_homes)
            add_metrics("VM_CLUSTER", vm.vm_cluster_id, vm.name, vm.metrics)

    for vault in exascale_vaults:
        add("EXASCALE_VAULT", obj=vault)
        for vm in vault.vm_clusters:
            add("EXASCALE_VM_CLUSTER", obj=vm)
            add_db_homes("EXASCALE_VM_CLUSTER", vm.vm_cluster_id, vm.db_homes)

    dedicated = []
    for avm in avm_clusters:
        add("AVM_CLUSTER", obj=avm)
        for acd in avm.containers:
            add("ACD", obj=acd)
            dedicated.extend(acd.databases)
    for adb in [*adb_serverless, *dedicated]:
        add("ADB", obj=adb)
        add_metrics("ADB", adb.db_id, adb.name, adb.metrics)

    for system in base_systems:
        add("BASEDB_SYSTEM", obj=system)
        for item, record_type in ((system.db_nodes, "BASEDB_NODE"),
                                  (system.available_patches, "BASEDB_PATCH"),
                                  (system.patch_history, "BASEDB_PATCH_HISTORY"),
                                  (system.available_upgrades, "BASEDB_UPGRADE"),
                                  (system.upgrade_history, "BASEDB_UPGRADE_HISTORY")):
            for child in item:
                add(record_type, system.system_id, obj=child)
        add_db_homes("BASEDB_SYSTEM", system.system_id, system.db_homes)
        add_metrics("BASEDB_SYSTEM", system.system_id, system.name, system.metrics)

    for entries in (cost_map or {}).values():
        for entry in entries:
            add("COST", obj=entry)
    for row in _resource_cost_rows(resource_cost_map):
        for window in _RESOURCE_COST_WINDOWS:
            for category, _skus in EXADATA_COST_CATEGORIES:
                add("RESOURCE_COST", extras=[row["resource_id"], window, category,
                                             row[window].get(category, 0.0), row["currency"]])

    if issues is not None:
        for issue in issues.items():
            add("ISSUE", obj=issue)

    writer = csv.writer(fh, quoting=csv.QUOTE_ALL)
    first = True
    for record_type, parents, cls, extras in CSV_SECTIONS:
        if record_type == "ISSUE" and issues is None:
            continue
        if not first:
            writer.writerow([])
        first = False
        columns = parents + (_csv_columns(cls) if cls is not None else []) + extras
        writer.writerow([f"{CSV_HEADER_PREFIX}{record_type}", *columns])
        writer.writerows(rows[record_type])

# ---------------------------------------------------------------------------
# JSON Renderer
# ---------------------------------------------------------------------------

def _json_serializer(obj):
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj)} is not JSON serializable")


def render_json(infras, exascale_vaults, avm_clusters, adb_serverless, base_systems,
                output_file: str | None, tenancy_name: str = "",
                issues: "ScanIssueLog | None" = None, cost_map: dict | None = None,
                resource_cost_map: dict | None = None):
    payload = {
        "schema_version": SCHEMA_VERSION,
        "tool_version": VERSION,
        "tenancy": tenancy_name or None,
        "generated": _report_generated(),
    }
    if issues is not None:
        payload["scan_complete"] = len(issues) == 0
        payload["scan_issues"] = [asdict(i) for i in issues.items()]
    payload.update({
        "costs_status": _costs_status(cost_map, resource_cost_map, issues),
        "exadata_infrastructures": [asdict(i) for i in infras],
        "exascale_vaults": [asdict(v) for v in exascale_vaults],
        "autonomous_vm_clusters": [asdict(c) for c in avm_clusters],
        "autonomous_databases_serverless": [asdict(d) for d in adb_serverless],
        "base_db_systems": [asdict(b) for b in base_systems],
        "costs": {
            "by_compartment": [asdict(e) for entries in (cost_map or {}).values() for e in entries],
            "by_resource": _resource_cost_rows(resource_cost_map),
        },
    })
    content = json.dumps(payload, indent=2, default=_json_serializer)
    if output_file:
        with open(output_file, "w", encoding="utf-8") as f:
            f.write(content)
    else:
        print(content)

# ---------------------------------------------------------------------------
# XLSX Renderer
# ---------------------------------------------------------------------------

def render_xlsx(infras, exascale_vaults, avm_clusters, adb_serverless, base_systems,
                output_file: str, tenancy_name: str = "", cost_map: dict | None = None,
                resource_cost_map: dict | None = None, issues: "ScanIssueLog | None" = None):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.utils import get_column_letter
    except ImportError:
        log.error("openpyxl is required for xlsx output. Install with: pip install openpyxl")
        sys.exit(1)

    # --- Colour constants (no leading #) ---
    CLR_HEADER_FILL = "1F3864"
    CLR_INFRA_ALT   = "EEF2FF"
    CLR_VM_ALT      = "ECFDF5"
    CLR_DB_ALT      = "F8FAFC"
    CLR_PDB_FILL    = "F0F9FF"
    CLR_GOOD        = "15803D"
    CLR_BAD         = "DC2626"
    CLR_OTHER       = "D97706"

    def _fill(hex_color: str) -> PatternFill:
        return PatternFill(fill_type="solid", fgColor=hex_color)

    def _state_color(state: str) -> str:
        if state in GOOD_STATES:
            return CLR_GOOD
        if state in BAD_STATES:
            return CLR_BAD
        return CLR_OTHER

    def hdr_cell(ws, row: int, col: int, value):
        c = ws.cell(row=row, column=col, value=value)
        c.fill = _fill(CLR_HEADER_FILL)
        c.font = Font(bold=True, color="FFFFFF")
        c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
        return c

    def data_cell(ws, row: int, col: int, value, fill_hex: str = None,
                  bold: bool = False, color: str = None):
        c = ws.cell(row=row, column=col, value=value)
        if fill_hex:
            c.fill = _fill(fill_hex)
        if bold or color:
            c.font = Font(bold=bold, color=(color or "000000"))
        c.alignment = Alignment(wrap_text=False, vertical="top")
        return c

    def set_col_widths(ws, widths: list):
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w

    def setup_sheet(ws):
        ws.freeze_panes = "A2"
        ws.row_dimensions[1].height = 30

    # --- Workbook ---
    wb = Workbook()
    wb.remove(wb.active)  # remove default empty sheet

    # ==========================================================================
    # Sheet 0 — Report Info
    # ==========================================================================
    ws_info = wb.create_sheet("Report Info")
    ws_info.column_dimensions["A"].width = 22
    ws_info.column_dimensions["B"].width = 40
    info_rows = [
        ("Report", "Oracle Database Cloud Report"),
        ("Generated", datetime.now().strftime("%d-%b-%Y %H:%M:%S")),
        ("Tenancy", tenancy_name or "N/A"),
        ("Script Version", VERSION),
    ]
    try:
        script_mtime = os.path.getmtime(__file__)
        info_rows.append(("Script Last Updated", datetime.fromtimestamp(script_mtime).strftime("%d-%b-%Y")))
    except Exception:
        pass
    for r, (k, v) in enumerate(info_rows, 1):
        c_k = ws_info.cell(row=r, column=1, value=k)
        c_k.font = Font(bold=True, color="1F3864")
        ws_info.cell(row=r, column=2, value=v)

    # ==========================================================================
    # Sheet 1 — Infrastructure
    # ==========================================================================
    ws_infra = wb.create_sheet("Infrastructure")
    setup_sheet(ws_infra)

    infra_headers = [
        "Region", "Name", "Compartment", "Shape", "Availability Domain", "Subscription", "Created",
        "Compute Nodes", "Max CPUs", "Storage Nodes", "Storage (TB)", "Storage Server", "DB Server",
        "Customer Contacts", "Avail. CPUs", "Avail. Memory (GB)", "Avail. Storage (TB)",
        "Next Maint. Date", "Next Maint. Type", "Next Maint. State",
        "Last Maint. Date", "Last Maint. State",
        "Notes",
    ]
    infra_widths = [
        16, 25, 20, 18, 20, 20, 12,
        14, 10, 14, 12, 18, 18,
        22, 12, 18, 18,
        16, 16, 16,
        16, 16,
        40,
    ]
    for col, h in enumerate(infra_headers, 1):
        hdr_cell(ws_infra, 1, col, h)
    set_col_widths(ws_infra, infra_widths)

    row = 2
    for infra in infras:
        cap = _capacity_summary(infra)
        nm = infra.next_maintenance
        lm = infra.last_maintenance
        alt = CLR_INFRA_ALT if (row % 2 == 0) else None
        vals = [
            infra.region,
            infra.name,
            infra.compartment_name,
            infra.shape,
            infra.availability_domain,
            infra.subscription_id,
            infra.time_created,
            infra.compute_count,
            infra.max_cpu_count,
            infra.storage_count,
            infra.storage_size_tb,
            infra.storage_server_version,
            infra.db_server_version,
            infra.customer_contacts,
            _fmt_num(cap["avail_cpu"]),
            _fmt_num(cap["avail_mem_gb"]),
            _fmt_num(cap["avail_asm_tb"]),
            nm.time_scheduled if nm else "N/A",
            nm.maintenance_type if nm else "N/A",
            nm.lifecycle_state if nm else "N/A",
            lm.time_scheduled if lm else "N/A",
            lm.lifecycle_state if lm else "N/A",
            infra.notes or "",
        ]
        for col, v in enumerate(vals, 1):
            data_cell(ws_infra, row, col, v, fill_hex=alt)
        row += 1

    ws_infra.auto_filter.ref = ws_infra.dimensions

    # ==========================================================================
    # Sheet 2 — VM Clusters
    # ==========================================================================
    ws_vm = wb.create_sheet("VM Clusters")
    setup_sheet(ws_vm)

    vm_headers = [
        "Region", "Infrastructure", "Cluster Name", "State", "System Version", "GI Version", "Compute Model",
        "OCPUs", "Memory (GB)", "Nodes", "Local Storage (GB)", "ASM Storage (TB)",
        "License", "Data Diskgroup %", "SCAN DNS", "SCAN IPs", "SCAN Port", "SCAN TLS Port",
        "NSGs", "Cluster Hostname", "Client Subnet", "Client CIDR", "Backup Subnet", "Backup CIDR",
        "Availability Domain", "Zone", "Cloud Provider(s)", "Subscription", "TDE Key Store", "Created",
    ]
    vm_widths = [
        16, 25, 25, 14, 16, 16, 14,
        10, 12,  8, 18, 16,
        20, 16, 30, 20, 12, 14,
        20, 20, 20, 18, 20, 18,
        20, 20, 16, 20, 16, 12,
    ]
    for col, h in enumerate(vm_headers, 1):
        hdr_cell(ws_vm, 1, col, h)
    set_col_widths(ws_vm, vm_widths)

    row = 2
    for infra in infras:
        for vm in infra.vm_clusters:
            alt = CLR_VM_ALT if (row % 2 == 0) else None
            state = vm.lifecycle_state
            vals = [
                infra.region,
                infra.name,
                vm.name,
                state,
                vm.system_version,
                vm.gi_version,
                vm.compute_model,
                vm.ocpu_count,
                vm.memory_gb,
                vm.node_count,
                vm.db_node_storage_size_in_gbs,
                vm.cluster_storage_size_tb,
                vm.license_model,
                vm.data_storage_pct,
                vm.scan_dns_name,
                vm.scan_ips,
                vm.scan_port,
                vm.scan_tls_port,
                vm.nsg_ids,
                vm.cluster_hostname,
                vm.client_subnet.name,
                vm.client_subnet.cidr_block,
                vm.backup_subnet.name,
                vm.backup_subnet.cidr_block,
                vm.availability_domain,
                vm.zone_id,
                vm.cloud_providers,
                vm.subscription_id,
                vm.tde_key_store_type,
                vm.time_created,
            ]
            for col, v in enumerate(vals, 1):
                if col == 4:  # State column (shifted by +1 for Region)
                    data_cell(ws_vm, row, col, v, fill_hex=alt, bold=True,
                              color=_state_color(state))
                else:
                    data_cell(ws_vm, row, col, v, fill_hex=alt)
            row += 1

    ws_vm.auto_filter.ref = ws_vm.dimensions

    # ==========================================================================
    # Sheet 3 — DB Details
    # ==========================================================================
    ws_db = wb.create_sheet("DB Details")
    setup_sheet(ws_db)

    db_headers = [
        "Region", "Infrastructure", "VM Cluster", "DB Home", "DB Version", "Type",
        "DB Name", "DB Unique Name", "State", "Character Set",
        "DG Role", "DG Protection Mode", "DG Transport", "DG Apply Lag", "DB Encryption",
        "Backup Enabled", "Backup Window", "Full Backup Window", "Retention (days)", "Backup Destination",
        "Data Storage (GB)", "RECO Storage (GB)", "Redo Storage (GB)",
        "PDB Name", "Open Mode", "Restricted", "Node Open Modes", "PDB Encryption",
    ]
    db_widths = [
        16, 25, 25, 20, 14, 10,
        16, 22, 14, 16,
        14, 18, 14, 14, 22,
        14, 18, 18, 16, 20,
        16, 16, 16,
        16, 14, 12, 22, 16,
    ]
    for col, h in enumerate(db_headers, 1):
        hdr_cell(ws_db, 1, col, h)
    set_col_widths(ws_db, db_widths)

    row = 2
    db_row_idx = 0  # separate counter for DATABASE row alternation (PDB rows not counted)
    for infra in infras:
        for vm in infra.vm_clusters:
            for home in vm.db_homes:
                for db in home.databases:
                    db_row_idx += 1
                    db_alt = CLR_DB_ALT if (db_row_idx % 2 == 0) else None
                    state = db.lifecycle_state
                    db_vals = [
                        infra.region,          # 1 Region
                        infra.name,            # 2
                        vm.name,               # 3
                        home.name,             # 4
                        home.db_version,       # 5
                        "DATABASE",            # 6 Type
                        db.name,               # 7
                        db.db_unique_name,     # 8
                        state,                 # 9 State
                        db.character_set,      # 10
                        db.dg_role,            # 11
                        db.dg_protection_mode, # 12
                        db.dg_transport_type,  # 13
                        db.dg_apply_lag,       # 14
                        db.encryption,         # 15
                        db.backup_enabled,     # 16
                        db.backup_window,      # 17
                        db.full_backup_window, # 18
                        db.recovery_window_days, # 19
                        db.backup_destination, # 20
                        db.data_storage_gb,    # 21 Data Storage (GB)
                        db.reco_storage_gb,    # 22 RECO Storage (GB)
                        db.redo_storage_gb,    # 23 Redo Storage (GB)
                        None,                  # 24 PDB Name
                        None,                  # 25 Open Mode
                        None,                  # 26 Restricted
                        None,                  # 27 Node Open Modes
                        None,                  # 28 PDB Encryption
                    ]
                    for col, v in enumerate(db_vals, 1):
                        if col == 9:
                            data_cell(ws_db, row, col, v, fill_hex=db_alt, bold=True,
                                      color=_state_color(state))
                        else:
                            data_cell(ws_db, row, col, v, fill_hex=db_alt)
                    row += 1

                    for pdb in db.pdbs:
                        pdb_state = pdb.lifecycle_state
                        pdb_vals = [
                            infra.region,        # 1 Region
                            infra.name,          # 2
                            vm.name,             # 3
                            home.name,           # 4
                            home.db_version,     # 5
                            "PDB",               # 6 Type
                            db.name,             # 7 parent DB name
                            db.db_unique_name,   # 8 parent DB unique name
                            pdb_state,           # 9 State
                            None,                # 10 Character Set
                            None,                # 11 DG Role
                            None,                # 12 DG Protection Mode
                            None,                # 13 DG Transport
                            None,                # 14 DG Apply Lag
                            None,                # 15 DB Encryption
                            None,                # 16 Backup Enabled
                            None,                # 17 Backup Window
                            None,                # 18 Full Backup Window
                            None,                # 19 Retention (days)
                            None,                # 20 Backup Destination
                            None,                # 21 Data Storage (GB)
                            None,                # 22 RECO Storage (GB)
                            None,                # 23 Redo Storage (GB)
                            pdb.name,            # 24 PDB Name
                            pdb.open_mode,       # 25 Open Mode
                            pdb.is_restricted,   # 26 Restricted
                            pdb.node_open_modes, # 27 Node Open Modes
                            pdb.encryption,      # 28 PDB Encryption
                        ]
                        for col, v in enumerate(pdb_vals, 1):
                            if col == 9:
                                data_cell(ws_db, row, col, v, fill_hex=CLR_PDB_FILL, bold=True,
                                          color=_state_color(pdb_state))
                            else:
                                data_cell(ws_db, row, col, v, fill_hex=CLR_PDB_FILL)
                        row += 1

    ws_db.auto_filter.ref = ws_db.dimensions

    # ==========================================================================
    # Sheet 4 — Exascale
    # ==========================================================================
    if exascale_vaults:
        ws_exs = wb.create_sheet("Exascale")
        setup_sheet(ws_exs)
        exs_headers = [
            "Region", "Vault Name", "Compartment", "Availability Domain", "Vault State",
            "Total Storage (GB)", "Free Storage (GB)",
            "VM Cluster", "Cluster State", "OCPUs", "Memory (GB)", "Nodes",
            "GI Version", "System Version", "DB Homes", "DB Count", "Created",
        ]
        exs_widths = [16, 25, 22, 22, 14, 16, 16, 25, 14, 10, 12, 8, 16, 16, 10, 10, 12]
        for col, h in enumerate(exs_headers, 1):
            hdr_cell(ws_exs, 1, col, h)
        set_col_widths(ws_exs, exs_widths)

        row = 2
        CLR_EXS_ALT = "F0F4FF"
        for vault in exascale_vaults:
            if vault.vm_clusters:
                for cluster in vault.vm_clusters:
                    alt = CLR_EXS_ALT if (row % 2 == 0) else None
                    home_count = len(cluster.db_homes)
                    db_count = sum(len(h.databases) for h in cluster.db_homes)
                    db_version = cluster.db_homes[0].db_version if cluster.db_homes else "N/A"
                    vals = [
                        vault.region,
                        vault.name, vault.compartment_name or vault.compartment_id, vault.availability_domain,
                        vault.lifecycle_state, vault.total_storage_gb, vault.free_storage_gb,
                        cluster.name, cluster.lifecycle_state,
                        cluster.cpu_core_count, cluster.memory_gb, cluster.node_count,
                        cluster.gi_version, cluster.system_version,
                        home_count, db_count, cluster.time_created,
                    ]
                    for col, v in enumerate(vals, 1):
                        if col == 5:
                            data_cell(ws_exs, row, col, v, fill_hex=alt, bold=True,
                                      color=_state_color(vault.lifecycle_state))
                        elif col == 9:
                            data_cell(ws_exs, row, col, v, fill_hex=alt, bold=True,
                                      color=_state_color(cluster.lifecycle_state))
                        else:
                            data_cell(ws_exs, row, col, v, fill_hex=alt)
                    row += 1
            else:
                # Vault with no clusters
                alt = CLR_EXS_ALT if (row % 2 == 0) else None
                vals = [
                    vault.region,
                    vault.name, vault.compartment_name or vault.compartment_id, vault.availability_domain,
                    vault.lifecycle_state, vault.total_storage_gb, vault.free_storage_gb,
                    "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", 0, 0, vault.time_created,
                ]
                for col, v in enumerate(vals, 1):
                    data_cell(ws_exs, row, col, v, fill_hex=alt)
                row += 1
        ws_exs.auto_filter.ref = ws_exs.dimensions

    # ==========================================================================
    # Sheet 5 — Autonomous DB
    # ==========================================================================
    if avm_clusters or adb_serverless:
        ws_adb = wb.create_sheet("Autonomous DB")
        setup_sheet(ws_adb)
        adb_headers = [
            "Region", "Type", "Compartment", "AVM Cluster", "Container DB",
            "DB Name", "Display Name", "Workload", "State", "Version",
            "Compute Model", "CPUs", "Storage (TB)", "Allocated Storage (TB)",
            "CPU Auto-Scale", "Storage Auto-Scale", "License",
            "Backup Retention (days)", "Backup Destination",
            "Subnet", "Private Endpoint", "mTLS", "Access Control",
            "Maintenance Schedule", "Next Maintenance",
            "Data Safe", "Encryption", "Created",
        ]
        adb_widths = [16, 12, 22, 25, 25, 16, 25, 12, 14, 14, 14, 10, 14, 18,
                      12, 15, 18, 18, 18, 22, 22, 10, 14, 18, 18, 16, 18, 12]
        for col, h in enumerate(adb_headers, 1):
            hdr_cell(ws_adb, 1, col, h)
        set_col_widths(ws_adb, adb_widths)

        STATE_COL = 9

        def _adb_row(db, type_label, avm_name="N/A", container_name="N/A"):
            cpu_val = db.compute_count if (db.compute_model or "").upper() == "ECPU" else db.cpu_core_count
            return [
                db.region,
                type_label, db.compartment_name or db.compartment_id,
                avm_name, container_name,
                db.db_name, db.name, db.db_workload, db.lifecycle_state,
                db.db_version, db.compute_model,
                cpu_val, db.data_storage_size_in_tbs, db.allocated_storage_tbs,
                str(db.is_auto_scaling_enabled), str(db.is_auto_scaling_for_storage_enabled),
                db.license_model,
                db.backup_retention_days, db.backup_destination,
                db.subnet_name, db.private_endpoint,
                str(db.is_mtls_connection_required), str(db.is_access_control_enabled),
                db.maintenance_schedule_type, db.time_maintenance_begin,
                db.data_safe_status, db.encryption_type, db.time_created,
            ]

        row = 2
        CLR_ADB_ALT = "FFF7ED"
        CLR_ADB_SRV = "F0FDF4"

        for avm in avm_clusters:
            for container in avm.containers:
                for db in container.databases:
                    alt = CLR_ADB_ALT if (row % 2 == 0) else None
                    state = db.lifecycle_state
                    vals = _adb_row(db, "Dedicated", avm.name, container.name)
                    for col, v in enumerate(vals, 1):
                        if col == STATE_COL:
                            data_cell(ws_adb, row, col, v, fill_hex=alt, bold=True,
                                      color=_state_color(state))
                        else:
                            data_cell(ws_adb, row, col, v, fill_hex=alt)
                    row += 1

        for db in adb_serverless:
            alt = CLR_ADB_SRV if (row % 2 == 0) else None
            state = db.lifecycle_state
            vals = _adb_row(db, "Serverless")
            for col, v in enumerate(vals, 1):
                if col == STATE_COL:
                    data_cell(ws_adb, row, col, v, fill_hex=alt, bold=True,
                              color=_state_color(state))
                else:
                    data_cell(ws_adb, row, col, v, fill_hex=alt)
            row += 1

        ws_adb.auto_filter.ref = ws_adb.dimensions

    # ==========================================================================
    # Sheet 6 — Base Database
    # ==========================================================================
    if base_systems:
        ws_bdb = wb.create_sheet("Base Database")
        setup_sheet(ws_bdb)
        bdb_headers = [
            "Region", "System Name", "Compartment", "Shape", "Availability Domain", "System State",
            "CPU Cores", "Memory (GB)", "Nodes", "Edition", "License",
            "Data Storage (GB)", "RECO Storage (GB)", "Total Storage (GB)",
            "Storage Performance", "Time Zone",
            "Subnet", "SCAN DNS",
            "Maintenance Preference", "Patching Mode", "Maintenance Schedule",
            "DB Home", "DB Version", "DB Name", "DB Unique Name", "DB State", "Created",
        ]
        bdb_widths = [16, 25, 22, 18, 22, 14, 10, 12, 8, 18, 18, 16, 16, 16, 20, 16, 22, 36, 20, 16, 30, 20, 14, 16, 22, 14, 12]
        for col, h in enumerate(bdb_headers, 1):
            hdr_cell(ws_bdb, 1, col, h)
        set_col_widths(ws_bdb, bdb_widths)

        row = 2
        CLR_BDB_ALT = "F0FFF4"
        db_row_idx = 0
        for system in base_systems:
            for home in system.db_homes:
                for db in home.databases:
                    db_row_idx += 1
                    alt = CLR_BDB_ALT if (db_row_idx % 2 == 0) else None
                    state = db.lifecycle_state
                    try:
                        total_gb = str(int(float(system.data_storage_size_in_gbs)) +
                                       int(float(system.reco_storage_size_in_gbs)))
                    except (ValueError, TypeError):
                        total_gb = "N/A"
                    vals = [
                        system.region,
                        system.name, system.compartment_name or system.compartment_id, system.shape,
                        system.availability_domain, system.lifecycle_state,
                        system.cpu_core_count, system.memory_size_in_gbs, system.node_count,
                        system.database_edition, system.license_model,
                        system.data_storage_size_in_gbs, system.reco_storage_size_in_gbs, total_gb,
                        system.storage_volume_performance_mode, system.time_zone,
                        system.subnet_name, system.scan_dns_name,
                        system.maintenance_preference, system.maintenance_patching_mode,
                        system.maintenance_window_schedule,
                        home.name, home.db_version,
                        db.name, db.db_unique_name, state, system.time_created,
                    ]
                    for col, v in enumerate(vals, 1):
                        if col == 6:
                            data_cell(ws_bdb, row, col, v, fill_hex=alt, bold=True,
                                      color=_state_color(system.lifecycle_state))
                        elif col == 26:
                            data_cell(ws_bdb, row, col, v, fill_hex=alt, bold=True,
                                      color=_state_color(state))
                        else:
                            data_cell(ws_bdb, row, col, v, fill_hex=alt)
                    row += 1
            if not system.db_homes:
                # System with no DB homes yet
                try:
                    total_gb = str(int(float(system.data_storage_size_in_gbs)) +
                                   int(float(system.reco_storage_size_in_gbs)))
                except (ValueError, TypeError):
                    total_gb = "N/A"
                alt = CLR_BDB_ALT if (row % 2 == 0) else None
                vals = [
                    system.region,
                    system.name, system.compartment_name or system.compartment_id, system.shape,
                    system.availability_domain, system.lifecycle_state,
                    system.cpu_core_count, system.memory_size_in_gbs, system.node_count,
                    system.database_edition, system.license_model,
                    system.data_storage_size_in_gbs, system.reco_storage_size_in_gbs, total_gb,
                    system.storage_volume_performance_mode, system.time_zone,
                    system.subnet_name, system.scan_dns_name,
                    system.maintenance_preference, system.maintenance_patching_mode,
                    system.maintenance_window_schedule,
                    "N/A", "N/A", "N/A", "N/A", "N/A", system.time_created,
                ]
                for col, v in enumerate(vals, 1):
                    if col == 6:
                        data_cell(ws_bdb, row, col, v, fill_hex=alt, bold=True,
                                  color=_state_color(system.lifecycle_state))
                    else:
                        data_cell(ws_bdb, row, col, v, fill_hex=alt)
                row += 1
        ws_bdb.auto_filter.ref = ws_bdb.dimensions

    # ==========================================================================
    # Sheet 7 — Base DB Nodes
    # ==========================================================================
    if any(s.db_nodes for s in base_systems):
        ws_nodes = wb.create_sheet("Base DB Nodes")
        setup_sheet(ws_nodes)
        node_headers = [
            "Region", "System Name", "Compartment", "Hostname", "State",
            "Fault Domain", "CPUs", "Memory (GB)",
            "IP Address", "Backup IP", "Software Storage (GB)",
        ]
        node_widths = [16, 25, 22, 22, 14, 18, 8, 12, 16, 16, 20]
        for col, h in enumerate(node_headers, 1):
            hdr_cell(ws_nodes, 1, col, h)
        set_col_widths(ws_nodes, node_widths)

        row = 2
        CLR_NODE_ALT = "EFF8FF"
        node_idx = 0
        for system in base_systems:
            for node in system.db_nodes:
                node_idx += 1
                alt = CLR_NODE_ALT if (node_idx % 2 == 0) else None
                state = node.lifecycle_state
                vals = [
                    system.region,
                    system.name, system.compartment_name or system.compartment_id,
                    node.hostname, state, node.fault_domain,
                    node.cpu_core_count, node.memory_size_in_gbs,
                    node.ip_address, node.backup_ip_address,
                    node.software_storage_gb,
                ]
                for col, v in enumerate(vals, 1):
                    if col == 5:
                        data_cell(ws_nodes, row, col, v, fill_hex=alt, bold=True,
                                  color=_state_color(state))
                    else:
                        data_cell(ws_nodes, row, col, v, fill_hex=alt)
                row += 1
        ws_nodes.auto_filter.ref = ws_nodes.dimensions

    # ==========================================================================
    # Sheet 8 — Base DB Patches
    # ==========================================================================
    has_patch_data = any(
        s.available_patches or s.patch_history or s.available_upgrades or s.upgrade_history
        for s in base_systems
    )
    if has_patch_data:
        ws_pat = wb.create_sheet("Base DB Patches")
        setup_sheet(ws_pat)
        pat_headers = [
            "Region", "System Name", "Compartment", "Record Type",
            "Patch Type / Component", "Version / Description",
            "Action / Last Action", "Available Actions",
            "State", "Released / Started", "Ended",
        ]
        pat_widths = [16, 25, 22, 20, 22, 40, 22, 22, 14, 20, 20]
        for col, h in enumerate(pat_headers, 1):
            hdr_cell(ws_pat, 1, col, h)
        set_col_widths(ws_pat, pat_widths)

        # Colour bands per record type
        CLR_AVAIL   = "FFFDE7"   # yellow-ish  — available patches
        CLR_HISTORY = "FFF3E0"   # orange-ish  — patch history
        CLR_UPGRADE = "E8F5E9"   # green-ish   — available upgrades
        CLR_UPG_HIS = "E3F2FD"   # blue-ish    — upgrade history
        TYPE_COLORS = {
            "Available Patch": CLR_AVAIL,
            "Patch History": CLR_HISTORY,
            "Available Upgrade": CLR_UPGRADE,
            "Upgrade History": CLR_UPG_HIS,
        }

        row = 2
        for system in base_systems:
            sys_name = system.name
            comp = system.compartment_name or system.compartment_id
            sys_region = system.region

            for p in system.available_patches:
                rec_type = "Available Patch"
                fill = TYPE_COLORS[rec_type]
                vals = [
                    sys_region, sys_name, comp, rec_type,
                    p.patch_type, f"{p.version} — {p.description}",
                    p.last_action, p.available_actions,
                    "N/A", p.time_released, "N/A",
                ]
                for col, v in enumerate(vals, 1):
                    data_cell(ws_pat, row, col, v, fill_hex=fill)
                row += 1

            for p in system.patch_history:
                rec_type = "Patch History"
                fill = TYPE_COLORS[rec_type]
                vals = [
                    sys_region, sys_name, comp, rec_type,
                    p.patch_type, p.description,
                    p.action, "N/A",
                    p.lifecycle_state, p.time_started, p.time_ended,
                ]
                for col, v in enumerate(vals, 1):
                    if col == 9:
                        data_cell(ws_pat, row, col, v, fill_hex=fill, bold=True,
                                  color=_state_color(p.lifecycle_state))
                    else:
                        data_cell(ws_pat, row, col, v, fill_hex=fill)
                row += 1

            for u in system.available_upgrades:
                rec_type = "Available Upgrade"
                fill = TYPE_COLORS[rec_type]
                vals = [
                    sys_region, sys_name, comp, rec_type,
                    u.component,
                    f"OS: {u.os_version}  GI: {u.gi_version}",
                    "N/A", "N/A",
                    "Available", "N/A", "N/A",
                ]
                for col, v in enumerate(vals, 1):
                    data_cell(ws_pat, row, col, v, fill_hex=fill)
                row += 1

            for u in system.upgrade_history:
                rec_type = "Upgrade History"
                fill = TYPE_COLORS[rec_type]
                vals = [
                    sys_region, sys_name, comp, rec_type,
                    "N/A", "N/A",
                    u.action, "N/A",
                    u.lifecycle_state, u.time_started, u.time_ended,
                ]
                for col, v in enumerate(vals, 1):
                    if col == 9:
                        data_cell(ws_pat, row, col, v, fill_hex=fill, bold=True,
                                  color=_state_color(u.lifecycle_state))
                    else:
                        data_cell(ws_pat, row, col, v, fill_hex=fill)
                row += 1

        ws_pat.auto_filter.ref = ws_pat.dimensions

    # ==========================================================================
    # Sheet 9 — Metrics (only created when --include-metrics was used)
    # ==========================================================================
    CLR_METRICS_ALT = "FAF5FF"
    CLR_METRICS_HDR = "6D28D9"

    metrics_rows = []
    for infra in infras:
        for vm in infra.vm_clusters:
            if vm.metrics is not None:
                m = vm.metrics
                metrics_rows.append([
                    infra.region, "VM Cluster", vm.name,
                    infra.compartment_name or infra.compartment_id,
                    m.avg_cpu_pct, m.max_cpu_pct,
                    m.avg_mem_pct, m.max_mem_pct,
                    m.avg_storage_pct, m.max_storage_gb,
                ])
    for avm in avm_clusters:
        for container in avm.containers:
            for db in container.databases:
                if db.metrics is not None:
                    m = db.metrics
                    metrics_rows.append([
                        db.region, "ADB (Dedicated)", db.name,
                        db.compartment_name or db.compartment_id,
                        m.avg_cpu_pct, m.max_cpu_pct,
                        None, None,
                        m.avg_storage_pct, m.max_storage_gb,
                    ])
    for db in adb_serverless:
        if db.metrics is not None:
            m = db.metrics
            metrics_rows.append([
                db.region, "ADB-S", db.name,
                db.compartment_name or db.compartment_id,
                m.avg_cpu_pct, m.max_cpu_pct,
                None, None,
                m.avg_storage_pct, m.max_storage_gb,
            ])
    for system in base_systems:
        if system.metrics is not None:
            m = system.metrics
            metrics_rows.append([
                system.region, "Base DB System", system.name,
                system.compartment_name or system.compartment_id,
                m.avg_cpu_pct, m.max_cpu_pct,
                None, None,
                m.avg_storage_pct, m.max_storage_gb,
            ])

    if metrics_rows:
        ws_met = wb.create_sheet("Metrics")
        setup_sheet(ws_met)
        met_headers = [
            "Region", "Resource Type", "Resource Name", "Compartment",
            "Avg CPU %", "Peak CPU %",
            "Avg Mem %", "Peak Mem %",
            "Avg Storage %", "Peak Storage GB",
        ]
        met_widths = [16, 16, 30, 22, 12, 12, 12, 12, 14, 16]
        for col, h in enumerate(met_headers, 1):
            c = ws_met.cell(row=1, column=col, value=h)
            c.fill = PatternFill(fill_type="solid", fgColor=CLR_METRICS_HDR)
            c.font = Font(bold=True, color="FFFFFF")
            c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
        set_col_widths(ws_met, met_widths)
        ws_met.row_dimensions[1].height = 30
        ws_met.freeze_panes = "A2"

        for i, row_vals in enumerate(metrics_rows, 2):
            alt = CLR_METRICS_ALT if (i % 2 == 0) else None
            for col, v in enumerate(row_vals, 1):
                data_cell(ws_met, i, col, v, fill_hex=alt)
        ws_met.auto_filter.ref = ws_met.dimensions

    # ==========================================================================
    # Sheet 10 — Infra Costs (per-resource Exadata breakdown, --include-costs)
    # ==========================================================================
    CLR_ICOSTS_HDR = "0F766E"
    CLR_ICOSTS_ALT = "F0FDFA"

    if resource_cost_map and infras:
        icost_rows = []
        currency_ic = "USD"
        for infra in infras:
            rows = _build_infra_cost_rows(infra, resource_cost_map)
            if rows is None:
                continue
            currency_ic = rows[0]["currency"] if rows else currency_ic
            comp_label = infra.compartment_name or infra.compartment_id
            total_d = total_m = 0.0
            for r in rows:
                icost_rows.append([
                    infra.name, r["vm_cluster_name"] or "—", infra.region,
                    comp_label, r["category"], r["daily"], r["30d"],
                ])
                total_d += r["daily"]
                total_m += r["30d"]
            icost_rows.append([infra.name, "TOTAL", infra.region,
                                comp_label, "TOTAL", total_d, total_m])

        if icost_rows:
            ws_ic = wb.create_sheet("Infra Costs")
            setup_sheet(ws_ic)
            ic_headers = ["Infrastructure", "VM Cluster", "Region", "Compartment",
                          "Category", f"Daily Cost ({currency_ic})", f"30-Day Cost ({currency_ic})"]
            ic_widths   = [30, 28, 18, 28, 18, 18, 18]
            for col, h in enumerate(ic_headers, 1):
                c = ws_ic.cell(row=1, column=col, value=h)
                c.fill = PatternFill(fill_type="solid", fgColor=CLR_ICOSTS_HDR)
                c.font = Font(bold=True, color="FFFFFF")
                c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
            set_col_widths(ws_ic, ic_widths)
            ws_ic.row_dimensions[1].height = 30
            ws_ic.freeze_panes = "A2"
            for i, row_vals in enumerate(icost_rows, 2):
                alt = CLR_ICOSTS_ALT if (i % 2 == 0) else None
                for col, v in enumerate(row_vals, 1):
                    data_cell(ws_ic, i, col, v, fill_hex=alt)
            ws_ic.auto_filter.ref = ws_ic.dimensions

    # ==========================================================================
    # Sheet 11 — Costs (only when --include-costs was used)
    # ==========================================================================
    CLR_COSTS_HDR = "7C3AED"
    CLR_COSTS_ALT = "F5F3FF"

    costs_failed = _has_cost_issue(issues)
    if cost_map or costs_failed:
        infra_map = _build_compartment_infra_map(
            infras, exascale_vaults, avm_clusters, adb_serverless, base_systems)
        all_cost_rows = []
        currency_label = "USD"
        for comp_id, entries in (cost_map or {}).items():
            if not entries:
                continue
            currency_label = entries[0].currency
            comp_name    = entries[0].compartment_name or comp_id
            infra_labels = ", ".join(infra_map.get(comp_id, [])) or "—"
            for e in entries:
                all_cost_rows.append([
                    comp_name, infra_labels, e.service,
                    e.sku_part_number, e.sku_name,
                    e.cost_daily, e.cost_30d,
                ])

        if all_cost_rows or costs_failed:
            ws_cost = wb.create_sheet("Costs")
            setup_sheet(ws_cost)
            # With a cost failure the note takes row 1 and the header moves to row 2.
            hdr_row = 2 if costs_failed else 1
            if costs_failed:
                ws_cost.cell(row=1, column=1, value=COST_UNAVAILABLE).font = Font(bold=True, color="DC2626")
            cost_headers = [
                "Compartment", "Infrastructures", "Service",
                "SKU Part #", "SKU Name",
                f"Daily Cost ({currency_label})", f"30-Day Cost ({currency_label})",
            ]
            cost_widths = [28, 40, 18, 16, 44, 16, 16]
            for col, h in enumerate(cost_headers, 1):
                c = ws_cost.cell(row=hdr_row, column=col, value=h)
                c.fill = PatternFill(fill_type="solid", fgColor=CLR_COSTS_HDR)
                c.font = Font(bold=True, color="FFFFFF")
                c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
            set_col_widths(ws_cost, cost_widths)
            ws_cost.row_dimensions[hdr_row].height = 30
            ws_cost.freeze_panes = f"A{hdr_row + 1}"

            for i, row_vals in enumerate(all_cost_rows, hdr_row + 1):
                alt = CLR_COSTS_ALT if (i % 2 == 0) else None
                for col, v in enumerate(row_vals, 1):
                    data_cell(ws_cost, i, col, v, fill_hex=alt)
            ws_cost.auto_filter.ref = (f"A{hdr_row}:{get_column_letter(len(cost_headers))}"
                                       f"{hdr_row + len(all_cost_rows)}")

    # ==========================================================================
    # Last sheet — Scan Issues (only when the caller passes a log)
    # ==========================================================================
    if issues is not None:
        ws_iss = wb.create_sheet("Scan Issues")
        if len(issues) == 0:
            ws_iss.cell(row=1, column=1, value=ISSUES_COMPLETE)
            ws_iss.column_dimensions["A"].width = 50
        else:
            setup_sheet(ws_iss)
            for col, h in enumerate(ISSUE_ITEM_HEADERS, 1):
                hdr_cell(ws_iss, 1, col, h)
            set_col_widths(ws_iss, [14, 36, 18, 44, 10, 80])
            for r, item in enumerate(issues.items(), 2):
                for col, v in enumerate([item.service, item.operation, item.region,
                                         item.scope, item.status, item.message], 1):
                    data_cell(ws_iss, r, col, v)
            ws_iss.auto_filter.ref = ws_iss.dimensions

    wb.save(output_file)

# ---------------------------------------------------------------------------
# PDF Renderer
# ---------------------------------------------------------------------------

def render_pdf(infras, exascale_vaults, avm_clusters, adb_serverless, base_systems,
               output_file: str, tenancy_name: str = "",
               issues: "ScanIssueLog | None" = None):
    """Render report as a PDF file using fpdf2."""
    try:
        from fpdf import FPDF, TextStyle
    except ImportError:
        raise SystemExit(
            "PDF output requires fpdf2. Install it with: pip install fpdf2"
        )

    import warnings as _warnings
    import logging as _logging
    _warnings.filterwarnings("ignore")
    _logging.getLogger("fpdf").setLevel(_logging.ERROR)

    # ── Font setup ──────────────────────────────────────────────────────────
    _SUPP = "/System/Library/Fonts/Supplemental"
    _FONT_REGULAR   = os.path.join(_SUPP, "Arial.ttf")
    _FONT_BOLD      = os.path.join(_SUPP, "Arial Bold.ttf")
    _FONT_ITALIC    = os.path.join(_SUPP, "Arial Italic.ttf")
    _FONT_UNICODE   = "/Library/Fonts/Arial Unicode.ttf"

    _use_arial   = os.path.isfile(_FONT_REGULAR) and os.path.isfile(_FONT_BOLD)
    _use_unicode = os.path.isfile(_FONT_UNICODE)

    # Body font name used throughout
    _FONT = "Arial" if _use_arial else "Helvetica"

    # ── Colour palette (matches HTML CSS vars) ───────────────────────────────
    C_PRIMARY   = (37,  99,  235)   # blue-600
    C_PRIMARY_L = (219, 234, 254)   # blue-100 (light fill)
    C_SURFACE   = (248, 250, 252)   # slate-50
    C_BORDER    = (226, 232, 240)   # slate-200
    C_TEXT      = (30,  41,  59)    # slate-800
    C_LABEL     = (71,  85,  105)   # slate-600
    C_FAINT     = (148, 163, 184)   # slate-400
    C_WHITE     = (255, 255, 255)
    C_AVAIL     = (13,  148, 136)   # teal-600
    C_STOPPED   = (194, 65,  12)    # orange-700
    C_OTHER     = (146, 64,  14)    # amber-800

    def _state_color(state: str):
        if state in GOOD_STATES:
            return C_AVAIL
        if state in BAD_STATES:
            return C_STOPPED
        return C_OTHER

    def _state_text(state: str) -> str:
        """Return state string with icon prefix."""
        if _use_unicode:
            icon = {True: "✓", False: "✗"}.get(state in GOOD_STATES,
                   "✓" if state in GOOD_STATES else ("✗" if state in BAD_STATES else "●"))
            if state in GOOD_STATES:
                icon = "✓"
            elif state in BAD_STATES:
                icon = "✗"
            else:
                icon = "●"
        else:
            if state in GOOD_STATES:
                icon = "(+)"
            elif state in BAD_STATES:
                icon = "(x)"
            else:
                icon = "(-)"
        return f"{icon} {state}"

    # ── OraclePDF class ──────────────────────────────────────────────────────
    class OraclePDF(FPDF):
        def __init__(self, tenancy: str = ""):
            super().__init__("P", "mm", "A4")
            self._tenancy = tenancy

        def header(self):
            self.set_font(_FONT, "B", 9)
            self.set_fill_color(*C_PRIMARY)
            self.set_text_color(*C_WHITE)
            right_text = f"  {self._tenancy}" if self._tenancy else ""
            self.cell(0, 8, f"  Oracle Database Cloud Report{right_text}",
                      fill=True, new_x="LMARGIN", new_y="NEXT")
            self.ln(3)

        def footer(self):
            self.set_y(-14)
            self.set_font(_FONT, "", 8)
            self.set_text_color(*C_FAINT)
            self.cell(0, 5, f"Version {VERSION}")
            self.cell(0, 5, f"Page {self.page_no()}", align="R")

    # ── Layout helpers ────────────────────────────────────────────────────────
    def _h1(pdf, text: str):
        """Top-level section heading, registered with TOC."""
        pdf.start_section(text, level=0)
        pdf.set_draw_color(*C_PRIMARY)
        pdf.set_line_width(0.4)
        pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
        pdf.ln(3)

    def _h2(pdf, text: str):
        """Sub-section heading, registered with TOC."""
        pdf.start_section(text, level=1)
        pdf.set_draw_color(*C_BORDER)
        pdf.set_line_width(0.3)
        pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
        pdf.ln(2)

    def _kv_table(pdf, rows: list[tuple]):
        """Render a 2-column key-value properties table."""
        label_w = 52
        val_w = pdf.w - pdf.l_margin - pdf.r_margin - label_w
        pdf.set_font(_FONT, "", 9)
        for i, (label, value) in enumerate(rows):
            fill = i % 2 == 1
            bg = C_SURFACE if fill else C_WHITE
            pdf.set_fill_color(*bg)
            # Label cell
            pdf.set_text_color(*C_LABEL)
            pdf.set_font(_FONT, "B", 9)
            pdf.cell(label_w, 5.5, str(label), border="B", fill=True)
            # Value cell — use unicode font if value has unicode state chars
            val_str = str(value) if value is not None else "N/A"
            pdf.set_text_color(*C_TEXT)
            pdf.set_font(_FONT, "", 9)
            pdf.cell(val_w, 5.5, val_str, border="B", fill=True,
                     new_x="LMARGIN", new_y="NEXT")
        pdf.ln(3)

    def _kv_state_row(pdf, label: str, state: str):
        """Single KV row where value is a coloured state indicator."""
        label_w = 52
        val_w = pdf.w - pdf.l_margin - pdf.r_margin - label_w
        pdf.set_fill_color(*C_SURFACE)
        pdf.set_text_color(*C_LABEL)
        pdf.set_font(_FONT, "B", 9)
        pdf.cell(label_w, 5.5, label, border="B", fill=True)
        color = _state_color(state)
        text = _state_text(state)
        if _use_unicode:
            pdf.set_font("ArialUni", "", 9)
        else:
            pdf.set_font(_FONT, "B", 9)
        pdf.set_text_color(*color)
        pdf.cell(val_w, 5.5, text, border="B", fill=True, new_x="LMARGIN", new_y="NEXT")
        pdf.ln(0)

    def _data_table(pdf, headers: list[str], rows: list[list], col_widths: list[float],
                    state_cols: set[int] | None = None):
        """Multi-column data table with blue header row and alternating fills."""
        if state_cols is None:
            state_cols = set()
        page_w = pdf.w - pdf.l_margin - pdf.r_margin
        # Scale columns to available width
        total = sum(col_widths)
        if total > 0:
            scale = page_w / total
            col_widths = [w * scale for w in col_widths]

        # Header row
        pdf.set_fill_color(*C_PRIMARY)
        pdf.set_text_color(*C_WHITE)
        pdf.set_font(_FONT, "B", 8)
        for h, w in zip(headers, col_widths):
            pdf.cell(w, 6.5, str(h), fill=True)
        pdf.ln()

        # Data rows
        pdf.set_font(_FONT, "", 8)
        for i, row in enumerate(rows):
            fill = i % 2 == 1
            bg = C_SURFACE if fill else C_WHITE
            pdf.set_fill_color(*bg)
            for j, (cell, w) in enumerate(zip(row, col_widths)):
                cell_str = str(cell) if cell is not None else ""
                if j in state_cols:
                    color = _state_color(cell_str)
                    text = _state_text(cell_str)
                    if _use_unicode:
                        pdf.set_font("ArialUni", "", 8)
                    else:
                        pdf.set_font(_FONT, "", 8)
                    pdf.set_text_color(*color)
                    pdf.cell(w, 5.5, text, fill=fill)
                    pdf.set_font(_FONT, "", 8)
                    pdf.set_text_color(*C_TEXT)
                else:
                    pdf.set_text_color(*C_TEXT)
                    pdf.cell(w, 5.5, cell_str, fill=fill)
            pdf.ln()
        pdf.ln(3)

    def _note(pdf, text: str):
        """Warning/note box."""
        pdf.set_fill_color(254, 243, 199)   # amber-100
        pdf.set_text_color(146, 64, 14)     # amber-800
        pdf.set_font(_FONT, "B", 8)
        pdf.multi_cell(0, 5.5, text, fill=True, new_x="LMARGIN", new_y="NEXT")
        pdf.ln(2)

    # ── Section renderers ─────────────────────────────────────────────────────
    def _render_infra_pdf(pdf, infra):
        _h1(pdf, f"Exadata Infrastructure: {infra.name}")
        rows = [
            ("Region", getattr(infra, "region", "N/A")),
            ("Shape", infra.shape),
            ("Availability Domain", infra.availability_domain),
            ("Compartment", infra.compartment_name or infra.compartment_id),
            ("Compute Nodes", infra.compute_count),
            ("Max OCPUs", infra.max_cpu_count),
            ("Storage Nodes", infra.storage_count),
            ("Storage Size", f"{infra.storage_size_tb} TB"),
            ("DB Server Version", f"v{infra.db_server_version}"),
            ("Storage Server Version", infra.storage_server_version),
            ("Created", infra.time_created),
            ("Subscription", infra.subscription_id),
        ]
        _kv_table(pdf, rows)
        if infra.notes:
            _note(pdf, infra.notes)

        # Capacity table
        cap = _capacity_summary(infra)
        pdf.set_font(_FONT, "B", 10)
        pdf.set_text_color(*C_TEXT)
        pdf.cell(0, 7, "Capacity Available", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(1)
        _data_table(pdf,
            ["Resource", "Total", "Used", "Available"],
            [
                [cap["cpu_label"], _fmt_num(cap["total_cpu"]), _fmt_num(cap["used_cpu"]), _fmt_num(cap["avail_cpu"])],
                ["Memory (GB)", _fmt_num(cap["total_mem_gb"]), _fmt_num(cap["used_mem_gb"]), _fmt_num(cap["avail_mem_gb"])],
                ["Local/OS (GB)", _fmt_num(cap["total_local_gb"]), _fmt_num(cap["used_local_gb"]), _fmt_num(cap["avail_local_gb"])],
                ["ASM Storage (TB)", _fmt_num(cap["total_asm_tb"]), _fmt_num(cap["used_asm_tb"]), _fmt_num(cap["avail_asm_tb"])],
            ],
            [52, 30, 30, 30])
        if cap.get("capacity_note"):
            _note(pdf, cap["capacity_note"])

        for vm in infra.vm_clusters:
            _render_vm_cluster_pdf(pdf, vm)

    def _render_vm_cluster_pdf(pdf, vm):
        _h1(pdf, f"Cloud VM Cluster: {vm.name}")
        rows = [
            ("GI / System Version", vm.system_version),
            ("OCPUs", vm.cpu_core_count),
            ("Memory (GB)", vm.memory_gb),
            ("Node Count", vm.node_count),
            ("Local Storage (GB)", vm.db_node_storage_size_in_gbs),
            ("Cluster Storage (TB)", vm.cluster_storage_size_tb),
            ("License", vm.license_model),
            ("DATA Diskgroup", f"{vm.data_storage_pct}%"),
            ("SCAN DNS", vm.scan_dns_name),
            ("SCAN IPs", vm.scan_ips),
            ("Client Subnet", f"{vm.client_subnet.name} ({vm.client_subnet.cidr_block})"),
            ("Backup Subnet", f"{vm.backup_subnet.name} ({vm.backup_subnet.cidr_block})"),
            ("Availability Domain", vm.availability_domain),
            ("Cloud Provider(s)", vm.cloud_providers),
            ("Created", vm.time_created),
        ]
        _kv_table(pdf, rows)
        _kv_state_row(pdf, "Cluster State", vm.lifecycle_state)
        pdf.ln(2)

        # DB Nodes
        if vm.db_nodes:
            pdf.set_font(_FONT, "B", 10)
            pdf.set_text_color(*C_TEXT)
            pdf.cell(0, 7, "DB Nodes", new_x="LMARGIN", new_y="NEXT")
            pdf.ln(1)
            node_rows = [[n.hostname, n.lifecycle_state, n.cpu_core_count,
                          n.memory_size_in_gbs, n.client_ip, n.fault_domain]
                         for n in vm.db_nodes]
            _data_table(pdf,
                ["Hostname", "State", "CPUs", "Mem (GB)", "Client IP", "Fault Domain"],
                node_rows, [58, 32, 14, 18, 28, 30], state_cols={1})

        # Metrics
        if vm.metrics:
            m = vm.metrics
            pdf.set_font(_FONT, "B", 10)
            pdf.set_text_color(*C_TEXT)
            pdf.cell(0, 7, "7-Day Usage Metrics", new_x="LMARGIN", new_y="NEXT")
            pdf.ln(1)
            def _pct(a, p):
                parts = []
                if a is not None: parts.append(f"avg {a}%")
                if p is not None: parts.append(f"peak {p}%")
                return " / ".join(parts) or "N/A"
            _kv_table(pdf, [
                ("CPU Utilisation", _pct(m.avg_cpu_pct, m.max_cpu_pct)),
                ("Memory Util.", _pct(m.avg_mem_pct, m.max_mem_pct)),
                ("Storage Util.", _pct(m.avg_storage_pct, None)),
                ("Peak Storage Used", f"{m.max_storage_gb} GB" if m.max_storage_gb else "N/A"),
            ])

        # Databases
        for home in vm.db_homes:
            _h2(pdf, f"DB Home: {home.name}  (v{home.db_version})")
            for db in home.databases:
                pdf.set_font(_FONT, "B", 9)
                pdf.set_text_color(*C_TEXT)
                pdf.cell(0, 6, f"Database: {db.name}", new_x="LMARGIN", new_y="NEXT")
                _kv_state_row(pdf, "Status", db.lifecycle_state)
                db_rows = [
                    ("DB Unique Name", db.db_unique_name if db.db_unique_name != db.name else ""),
                    ("Character Set", db.character_set),
                    ("Encryption", db.encryption),
                    ("Backups Enabled", db.backup_enabled),
                    ("Backup Window", db.backup_window),
                    ("Retention (days)", db.recovery_window_days),
                ]
                if db.dg_role not in ("None", "N/A"):
                    db_rows.append(("Data Guard Role", db.dg_role))
                _kv_table(pdf, [(k, v) for k, v in db_rows if v not in ("", "N/A")])
                for pdb in db.pdbs:
                    pdf.set_font(_FONT, "I", 8)
                    pdf.set_text_color(*C_LABEL)
                    pdf.cell(0, 5, f"  PDB: {pdb.name}", new_x="LMARGIN", new_y="NEXT")
                    _kv_state_row(pdf, "  PDB State", pdb.lifecycle_state)
                    _kv_state_row(pdf, "  Open Mode", pdb.open_mode)
                    pdf.ln(1)

    def _render_exascale_pdf(pdf, vaults):
        if not vaults:
            return
        _h1(pdf, "Exascale Database Service")
        for vault in vaults:
            _h2(pdf, f"Storage Vault: {vault.name}")
            _kv_state_row(pdf, "State", vault.lifecycle_state)
            _kv_table(pdf, [
                ("Compartment", vault.compartment_name or vault.compartment_id),
                ("Availability Domain", vault.availability_domain),
                ("Total Storage (GB)", vault.total_storage_gb),
                ("Free Storage (GB)", vault.free_storage_gb),
                ("VM Cluster Count", vault.vm_cluster_count),
                ("Created", vault.time_created),
            ])
            for cluster in vault.vm_clusters:
                _h2(pdf, f"Exascale VM Cluster: {cluster.name}")
                _kv_state_row(pdf, "State", cluster.lifecycle_state)
                _kv_table(pdf, [
                    ("GI Version", cluster.gi_version),
                    ("System Version", cluster.system_version),
                    ("OCPUs", cluster.cpu_core_count),
                    ("Memory (GB)", cluster.memory_gb),
                    ("Nodes", cluster.node_count),
                    ("Created", cluster.time_created),
                ])

    def _render_adb_pdf(pdf, avm_clusters, adb_serverless):
        if not avm_clusters and not adb_serverless:
            return
        _h1(pdf, "Autonomous Database")
        if avm_clusters:
            for avm in avm_clusters:
                _h2(pdf, f"AVM Cluster: {avm.name}")
                _kv_state_row(pdf, "State", avm.lifecycle_state)
                _kv_table(pdf, [
                    ("Compartment", avm.compartment_name or avm.compartment_id),
                    ("OCPUs", avm.cpu_core_count),
                    ("Available CPUs", avm.available_cpus),
                    ("Memory (GB)", avm.memory_size_in_gbs),
                    ("Created", avm.time_created),
                ])
                for container in avm.containers:
                    _h2(pdf, f"Container DB: {container.name}")
                    _kv_state_row(pdf, "State", container.lifecycle_state)
                    _kv_table(pdf, [
                        ("DB Version", container.db_version),
                        ("Compute Model", container.compute_model),
                        ("Total CPUs", container.total_cpus),
                        ("Available CPUs", container.available_cpus),
                        ("Created", container.time_created),
                    ])
                    for db in container.databases:
                        _render_adb_entry_pdf(pdf, db)
        if adb_serverless:
            pdf.set_font(_FONT, "B", 10)
            pdf.set_text_color(*C_TEXT)
            pdf.cell(0, 7, "Autonomous Database Serverless (ADB-S)", new_x="LMARGIN", new_y="NEXT")
            pdf.ln(1)
            for db in adb_serverless:
                _render_adb_entry_pdf(pdf, db)

    def _render_adb_entry_pdf(pdf, db):
        _h2(pdf, f"ADB: {db.name}")
        _kv_state_row(pdf, "State", db.lifecycle_state)
        schedule_str = "; ".join(
            f"{op['day']} {op.get('start', '?')}\u2013{op.get('stop', '?')}"
            for op in db.scheduled_operations
        ) if db.scheduled_operations else "N/A"
        rows = [
            ("DB Name", db.db_name),
            ("Workload", db.db_workload),
            ("Version", db.db_version),
            ("Compute Model", db.compute_model),
            ("OCPUs / ECPUs", db.cpu_core_count if db.compute_model and db.compute_model.upper() == "OCPU" else db.compute_count),
            ("Storage (TB)", db.data_storage_size_in_tbs),
            ("Auto Scaling", db.is_auto_scaling_enabled),
            ("Character Set", db.character_set),
            ("Open Mode", db.open_mode),
            ("Availability Domain", db.availability_domain),
            ("Auto Start/Stop", schedule_str),
            ("Created", db.time_created),
        ]
        _kv_table(pdf, [(k, v) for k, v in rows if str(v) not in ("N/A", "None", "")])
        if db.db_tools:
            _h2(pdf, "Tool Configuration")
            tool_rows = [(name, info.get("status", "N/A")) for name, info in db.db_tools.items()
                         if info.get("status", "N/A") not in ("N/A", "None", "")]
            if tool_rows:
                _kv_table(pdf, tool_rows)

    def _render_base_db_pdf(pdf, base_systems):
        if not base_systems:
            return
        _h1(pdf, "Base Database Service (DB Systems)")
        for system in base_systems:
            _h2(pdf, f"DB System: {system.name}")
            _kv_state_row(pdf, "State", system.lifecycle_state)
            _kv_table(pdf, [
                ("Compartment", system.compartment_name or system.compartment_id),
                ("Shape", system.shape),
                ("Availability Domain", system.availability_domain),
                ("CPU Cores", system.cpu_core_count),
                ("Memory (GB)", system.memory_size_in_gbs),
                ("Nodes", system.node_count),
                ("Edition", system.database_edition),
                ("License", system.license_model),
                ("Hostname", system.hostname),
                ("SCAN DNS", system.scan_dns_name),
                ("Data Storage (GB)", system.data_storage_size_in_gbs),
                ("Time Zone", system.time_zone),
                ("Created", system.time_created),
            ])

            if system.metrics:
                m = system.metrics
                def _pct(a, p=None):
                    parts = []
                    if a is not None: parts.append(f"avg {a}%")
                    if p is not None: parts.append(f"peak {p}%")
                    return " / ".join(parts) or "N/A"
                pdf.set_font(_FONT, "B", 9)
                pdf.set_text_color(*C_TEXT)
                pdf.cell(0, 6, "7-Day Metrics", new_x="LMARGIN", new_y="NEXT")
                _kv_table(pdf, [
                    ("CPU Utilisation", _pct(m.avg_cpu_pct, m.max_cpu_pct)),
                    ("Storage Util.", _pct(m.avg_storage_pct)),
                    ("Peak Storage Used", f"{m.max_storage_gb} GB" if m.max_storage_gb else "N/A"),
                ])

            if system.db_nodes:
                pdf.set_font(_FONT, "B", 9)
                pdf.set_text_color(*C_TEXT)
                pdf.cell(0, 6, "DB Nodes", new_x="LMARGIN", new_y="NEXT")
                pdf.ln(1)
                _data_table(pdf,
                    ["Hostname", "State", "Fault Domain", "CPUs", "Mem (GB)", "IP"],
                    [[n.hostname, n.lifecycle_state, n.fault_domain,
                      n.cpu_core_count, n.memory_size_in_gbs, n.ip_address]
                     for n in system.db_nodes],
                    [55, 30, 30, 14, 18, 25], state_cols={1})

            for home in system.db_homes:
                _h2(pdf, f"DB Home: {home.name}  (v{home.db_version})")
                for db in home.databases:
                    pdf.set_font(_FONT, "B", 9)
                    pdf.set_text_color(*C_TEXT)
                    pdf.cell(0, 6, f"Database: {db.name}", new_x="LMARGIN", new_y="NEXT")
                    _kv_state_row(pdf, "Status", db.lifecycle_state)
                    db_kv = [
                        ("DB Unique Name", db.db_unique_name if db.db_unique_name != db.name else ""),
                        ("Character Set", db.character_set),
                        ("Encryption", db.encryption),
                        ("Backups Enabled", db.backup_enabled),
                        ("Retention (days)", db.recovery_window_days),
                    ]
                    if db.dg_role not in ("None", "N/A"):
                        db_kv.append(("Data Guard Role", db.dg_role))
                    _kv_table(pdf, [(k, v) for k, v in db_kv if str(v) not in ("", "N/A")])
                    for pdb in db.pdbs:
                        pdf.set_font(_FONT, "I", 8)
                        pdf.set_text_color(*C_LABEL)
                        pdf.cell(0, 5, f"  PDB: {pdb.name}", new_x="LMARGIN", new_y="NEXT")
                        _kv_state_row(pdf, "  PDB State", pdb.lifecycle_state)
                        _kv_state_row(pdf, "  Open Mode", pdb.open_mode)
                        pdf.ln(1)

    # ── Build the PDF ─────────────────────────────────────────────────────────
    pdf = OraclePDF(tenancy_name)
    if _use_arial:
        pdf.add_font("Arial", fname=_FONT_REGULAR)
        pdf.add_font("Arial", style="B", fname=_FONT_BOLD)
        if os.path.isfile(_FONT_ITALIC):
            pdf.add_font("Arial", style="I", fname=_FONT_ITALIC)
    if _use_unicode:
        pdf.add_font("ArialUni", fname=_FONT_UNICODE)

    pdf.set_auto_page_break(True, margin=20)
    pdf.set_section_title_styles(
        TextStyle(font_family=_FONT, font_style="B", font_size_pt=13,
                  color=C_PRIMARY, t_margin=8, l_margin=0),
        TextStyle(font_family=_FONT, font_style="B", font_size_pt=10,
                  color=C_TEXT, t_margin=5, l_margin=0),
    )

    pdf.add_page()
    pdf.set_margins(15, 15, 15)

    # Cover block
    now = datetime.now().strftime("%d-%b-%Y %H:%M:%S")
    pdf.set_font(_FONT, "B", 18)
    pdf.set_text_color(*C_PRIMARY)
    pdf.cell(0, 12, "Oracle Database Cloud Report", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font(_FONT, "", 10)
    pdf.set_text_color(*C_TEXT)
    if tenancy_name:
        pdf.cell(0, 7, f"Tenancy: {tenancy_name}", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 7, f"Generated: {now}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)
    # Summary counts
    summary = []
    if infras:          summary.append(f"{len(infras)} Exadata infrastructure(s)")
    if exascale_vaults: summary.append(f"{len(exascale_vaults)} Exascale vault(s)")
    if avm_clusters:    summary.append(f"{len(avm_clusters)} AVM cluster(s)")
    if adb_serverless:  summary.append(f"{len(adb_serverless)} ADB serverless")
    if base_systems:    summary.append(f"{len(base_systems)} Base DB system(s)")
    total_res = sum(len(x) for x in [infras, exascale_vaults, avm_clusters, adb_serverless, base_systems])
    pdf.set_font(_FONT, "", 9)
    pdf.set_text_color(*C_LABEL)
    pdf.cell(0, 6, f"Contains {total_res} resource(s): " + ", ".join(summary),
             new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)

    # TOC is appended after all content (page numbers known at that point)

    if issues is not None:
        _h1(pdf, ISSUES_TITLE)
        pdf.set_font(_FONT, "", 9)
        pdf.set_text_color(*C_TEXT)
        if len(issues) == 0:
            pdf.cell(0, 6, ISSUES_COMPLETE, new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.cell(0, 6, _issues_lead(issues), new_x="LMARGIN", new_y="NEXT")
            pdf.ln(2)
            _data_table(pdf, ISSUE_SUMMARY_HEADERS,
                        [[r["service"], r["operation"], r["status"], r["count"],
                          ", ".join(r["regions"]), r["example_scope"]]
                         for r in issues.summary()],
                        [20, 44, 14, 12, 34, 56])
        pdf.ln(4)

    # Deployment overview (infra summary table)
    if infras:
        _h1(pdf, "Deployment Overview")
        _data_table(pdf,
            ["Name", "Region", "Compartment", "Shape", "State"],
            [[i.name, getattr(i, "region", "N/A"), i.compartment_name or "",
              i.shape, i.lifecycle_state if hasattr(i, "lifecycle_state") else "N/A"]
             for i in infras],
            [52, 36, 40, 30, 22], state_cols={4})

    # Collect distinct regions
    seen_regions: dict = {}
    for obj in (infras + exascale_vaults + avm_clusters + adb_serverless + base_systems):
        seen_regions.setdefault(getattr(obj, "region", "N/A"), None)
    all_regions = list(seen_regions)
    multi_region = len(all_regions) > 1

    for region in all_regions:
        r_infras     = [o for o in infras          if getattr(o, "region", "N/A") == region]
        r_vaults     = [o for o in exascale_vaults if getattr(o, "region", "N/A") == region]
        r_avms       = [o for o in avm_clusters    if getattr(o, "region", "N/A") == region]
        r_serverless = [o for o in adb_serverless  if getattr(o, "region", "N/A") == region]
        r_base       = [o for o in base_systems    if getattr(o, "region", "N/A") == region]

        if multi_region:
            pdf.start_section(f"Region: {region}", level=0)
            pdf.set_draw_color(*C_PRIMARY)
            pdf.set_line_width(0.4)
            pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
            pdf.ln(3)

        for infra in r_infras:
            _render_infra_pdf(pdf, infra)
        _render_exascale_pdf(pdf, r_vaults)
        _render_adb_pdf(pdf, r_avms, r_serverless)
        _render_base_db_pdf(pdf, r_base)

    pdf.output(output_file)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--ocid", default=None, help="Scan a single Exadata Infrastructure by OCID.")
@click.option("--compartment", default=None, help="Scan all infras under this compartment subtree.")
@click.option("--tenancy", is_flag=True, default=False, help="Scan entire tenancy (default if no --ocid/--compartment).")
@click.option("--format", "fmt", type=click.Choice(["text", "html", "csv", "json", "xlsx", "pdf"], case_sensitive=False),
              default="text", help="Output format (default: text).")
@click.option("--output", "output_file", default=None, type=click.Path(), help="Write output to file.")
@click.option("--nodbinfo", is_flag=True, default=False, help="Skip DB Home/Database/PDB collection.")
@click.option("--profile", default="DEFAULT", help="OCI config profile name.")
@click.option("--auth", type=click.Choice(["config", "instance_principal", "resource_principal"], case_sensitive=False),
              default="config", help="OCI authentication method.")
@click.option("--quiet", is_flag=True, default=False, help="Suppress informational messages.")
@click.option("--debug", is_flag=True, default=False, help="Enable debug output.")
@click.option("--type", "db_type",
              type=click.Choice(["all", "exadata", "exascale", "adb", "basedb"], case_sensitive=False),
              default="all", show_default=True,
              help="Limit collection to one database service type (default: all types).")
@click.option("--region", "region_filter", default=None,
              help="Limit scan to a specific OCI region name (default: all subscribed regions).")
@click.option("--include-metrics", "include_metrics", is_flag=True, default=False,
              help="Fetch 7-day CPU/Memory/Storage usage metrics (slower; requires Monitoring read access).")
@click.option("--include-costs", "include_costs", is_flag=True, default=False,
              help="Fetch daily and 30-day DB cost per SKU from OCI Usage API. Adds a Cost Summary section to text/HTML, a Costs sheet to XLSX, the costs block to JSON and COST/RESOURCE_COST rows to CSV. Requires 'read usage-reports' IAM permission.")
@click.option("--show-terminated", "show_terminated", is_flag=True, default=False,
              help="Include TERMINATED resources in output (default: hidden).")
@click.option("--theme", "html_theme", type=click.Choice(["dark", "light"], case_sensitive=False),
              default="light", show_default=True, help="HTML report colour theme (light or dark).")
def main(ocid, compartment, tenancy, fmt, output_file, nodbinfo, profile, auth, quiet, debug, db_type, region_filter, include_metrics, include_costs, show_terminated, html_theme):
    """Oracle Database Cloud Report — multi-service OCI database scanner.

    \b
    Examples:
      # Scan all DB types in entire tenancy, output HTML
      python ora-dbxchecker.py --tenancy --format html

      # Include 7-day CPU/Memory/Storage usage metrics
      python ora-dbxchecker.py --tenancy --include-metrics --format html

      # Exadata only (backwards compatible)
      python ora-dbxchecker.py --tenancy --type exadata --format xlsx

      # Single Exadata infrastructure by OCID
      python ora-dbxchecker.py --ocid ocid1.cloudexadatainfrastructure.oc1...

      # Scan all infras in a compartment tree
      python ora-dbxchecker.py --compartment ocid1.compartment.oc1...

      # Autonomous DB only
      python ora-dbxchecker.py --tenancy --type adb --format xlsx

      # Skip database details (faster)
      python ora-dbxchecker.py --tenancy --type exadata --nodbinfo
    """
    # Configure logging
    level = logging.DEBUG if debug else (logging.WARNING if quiet else logging.INFO)
    logging.basicConfig(level=level, format="%(levelname)s: %(message)s", stream=sys.stderr)

    # Rich console on stderr for progress/status messages
    err_console = Console(stderr=True, theme=THEME, quiet=quiet)

    issues = ScanIssueLog()

    # Build OCI clients
    try:
        (oci_config, oci_signer, db_client, net_client, id_client, dns_client, tmc_client,
         mon_client, usage_client, region_subscriptions) = build_oci_clients(profile, auth, issues=issues)
    except Exception as e:
        err_console.print(f"[bold red]Error:[/bold red] Failed to initialize OCI clients: {e}")
        sys.exit(1)

    tenancy_id = oci_config.get("tenancy")
    cost_map: dict | None = None  # compartment_id → list[CostEntry]; a dict once --include-costs runs

    # Fetch tenancy name for reports
    tenancy_name = ""
    if tenancy_id:
        try:
            tenancy_name = id_client.get_tenancy(tenancy_id).data.name or ""
        except OCI_CALL_ERRORS as e:
            issues.record(e, service="discovery", operation="get_tenancy",
                          region="global", scope="tenancy")

    # Discover which regions to scan (subscriptions were fetched, or recorded as failed, by build_oci_clients)
    if region_subscriptions is not None:
        all_regions = [s.region_name for s in region_subscriptions]
    else:
        all_regions = [oci_config.get("region", "")]
    if region_filter:
        all_regions = [region_filter]

    infras: list = []
    exascale_vaults: list = []
    avm_clusters: list = []
    adb_serverless: list = []
    base_systems: list = []

    if ocid:
        # Single Exadata infrastructure mode — use current region clients
        err_console.print(f"Fetching infrastructure [bold]{ocid}[/bold]…")
        try:
            comp_id = db_client.get_cloud_exadata_infrastructure(ocid).data.compartment_id
        except OCI_CALL_ERRORS as e:
            err_console.print(f"[bold red]Error:[/bold red] {_issue_message(e)}")
            issues.record(e, service="exadata", operation="get_cloud_exadata_infrastructure",
                          region=oci_config.get("region", "N/A"), scope=ocid)
        else:  # collect_infrastructure records its own failed calls
            ocid_region = oci_config.get("region", "N/A")
            collector = ExadataCollector(db_client, net_client, id_client,
                                         dns_client=dns_client, tmc_client=tmc_client,
                                         mon_client=mon_client, skip_db_info=nodbinfo,
                                         include_metrics=include_metrics,
                                         hide_terminated=not show_terminated,
                                         issues=issues, region=ocid_region)
            try:
                infras.append(collector.collect_infrastructure(ocid, comp_id, region=ocid_region))
            except OCI_CALL_ERRORS as e:  # its unguarded re-fetch; same issue label as _collect_all, OCI errors only (no bare Exception here)
                log.debug("Failed to collect infra %s: %s", ocid, _issue_message(e))
                issues.record(e, service="exadata", operation="collect_infrastructure",
                              region=ocid_region, scope=ocid)
    else:
        # Compartments are global; discover once using home-region identity client
        if compartment and not compartment.startswith("ocid1."):
            # Resolve name → OCID by searching the whole tenancy
            if not tenancy_id:
                err_console.print("[bold red]Error:[/bold red] Cannot determine tenancy OCID for name lookup.")
                sys.exit(1)
            with err_console.status(f"[bold cyan]Resolving compartment name '{compartment}'…", spinner="dots"):
                try:
                    all_comps = list_call_get_all_results(
                        id_client.list_compartments,
                        compartment_id=tenancy_id,
                        compartment_id_in_subtree=True,
                        access_level="ACCESSIBLE",
                        lifecycle_state="ACTIVE",
                    ).data
                except OCI_CALL_ERRORS as e:
                    err_console.print(f"[bold red]Error resolving compartment name:[/bold red] {_issue_message(e)}")
                    sys.exit(1)
            matches = [c for c in all_comps if c.name.lower() == compartment.lower()]
            if len(matches) == 0:
                err_console.print(f"[bold red]Error:[/bold red] No compartment named '{compartment}' found.")
                sys.exit(1)
            if len(matches) > 1:
                err_console.print(
                    f"[bold red]Error:[/bold red] Ambiguous name '{compartment}' — "
                    f"{len(matches)} compartments match:"
                )
                for m in matches:
                    err_console.print(f"  {m.id}  ({m.name})")
                sys.exit(1)
            compartment = matches[0].id
            err_console.print(f"  Resolved to [bold]{compartment}[/bold]")
        if compartment:
            compartment_ids, comp_name_map = discover_compartments(id_client, compartment, err_console,
                                                                 issues=issues)
        else:
            if not tenancy_id:
                err_console.print("[bold red]Error:[/bold red] Cannot determine tenancy OCID.")
                sys.exit(1)
            err_console.print(f"Scanning tenancy [bold]{tenancy_id}[/bold]…")
            compartment_ids, comp_name_map = discover_compartments(id_client, tenancy_id, err_console,
                                                                 issues=issues)

        regions_label = region_filter or f"{len(all_regions)} region(s)"
        err_console.print(f"Scanning [bold]{regions_label}[/bold]…")

        for region in all_regions:
            err_console.print(f"  Region [bold cyan]{region}[/bold cyan]…")
            r_db, r_net, r_id, r_dns, r_tmc, r_mon = build_region_clients(oci_config, oci_signer, region)
            hide_terminated = not show_terminated
            collector = ExadataCollector(r_db, r_net, r_id,
                                         dns_client=r_dns, tmc_client=r_tmc, mon_client=r_mon,
                                         skip_db_info=nodbinfo, include_metrics=include_metrics,
                                         hide_terminated=hide_terminated,
                                         comp_name_map=comp_name_map,
                                         issues=issues, region=region)

            if db_type in ("all", "exadata"):
                infra_refs = discover_infrastructures(r_db, compartment_ids, err_console,
                                                      hide_terminated=hide_terminated,
                                                      issues=issues, region=region,
                                                      comp_name_map=comp_name_map)
                infras.extend(_collect_all(collector, infra_refs, err_console,
                                           region=region, issues=issues))

            if db_type in ("all", "exascale"):
                exascale_vaults.extend(
                    collect_exascale(r_db, r_net, compartment_ids, comp_name_map, err_console,
                                     region=region, hide_terminated=hide_terminated,
                                     issues=issues))

            if db_type in ("all", "adb"):
                avms, serverless = collect_adb(r_db, r_net, compartment_ids, comp_name_map,
                                               err_console, region=region,
                                               mon_client=r_mon, include_metrics=include_metrics,
                                               hide_terminated=hide_terminated, issues=issues)
                avm_clusters.extend(avms)
                adb_serverless.extend(serverless)

            if db_type in ("all", "basedb"):
                base_systems.extend(
                    collect_base_db(r_db, r_net, compartment_ids, comp_name_map, err_console,
                                    region=region,
                                    mon_client=r_mon, include_metrics=include_metrics,
                                    hide_terminated=hide_terminated, issues=issues))

    total = (len(infras) + len(exascale_vaults) + len(avm_clusters) +
             len(adb_serverless) + len(base_systems))
    if total == 0:
        err_console.print("[yellow]No database resources found.[/yellow]")
        if len(issues) == 0:
            sys.exit(0)
        # Issues exist: fall through so the report carries the Scan issues section (exit 4).

    # Auto-generate output filename for file-based formats when --output is not given
    fmt_extensions = {"html": ".html", "csv": ".csv", "json": ".json", "xlsx": ".xlsx", "pdf": ".pdf"}
    base_prefix = "exadata_report" if db_type == "exadata" else "oracle_db_report"
    if not output_file and fmt in fmt_extensions:
        # Derive a safe tenancy/compartment name suffix
        root_id = compartment if compartment else tenancy_id
        root_name = ""
        if root_id and "comp_name_map" in dir():
            raw = comp_name_map.get(root_id, "")
            root_name = re.sub(r"[^A-Za-z0-9_-]", "_", raw).strip("_")
        name_part = f"_{root_name}" if root_name else ""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_file = f"{base_prefix}{name_part}_{timestamp}{fmt_extensions[fmt]}"

    # Validate output path: reject absolute paths and directory traversal sequences
    if output_file:
        norm = os.path.normpath(output_file)
        if os.path.isabs(norm) or norm.startswith(".."):
            err_console.print(
                "[bold red]Error:[/bold red] --output path must be a relative path "
                "within the current directory and must not contain '..'."
            )
            sys.exit(1)

    resource_cost_map: dict | None = None  # resource_id → per-category costs; a dict once --include-costs runs
    if include_costs:
        if not tenancy_id:
            err_console.print("[yellow]Warning:[/yellow] Cannot fetch costs — tenancy OCID unknown.")
        else:
            try:
                with err_console.status("[bold cyan]Fetching DB cost data from OCI Usage API…", spinner="dots"):
                    _cmap = comp_name_map if "comp_name_map" in dir() else {}
                    cost_map = collect_costs(usage_client, tenancy_id, comp_name_map=_cmap,
                                             issues=issues)
                    resource_cost_map = collect_resource_costs(usage_client, tenancy_id,
                                                               issues=issues)
                total_skus = sum(len(v) for v in cost_map.values())
                err_console.print(
                    f"  Cost data: [bold]{total_skus}[/bold] SKU entries across "
                    f"{len(cost_map)} compartment(s), "
                    f"{len(resource_cost_map)} resource(s)"
                )
            except Exception as e:  # the one boundary: records, so an OCI status is kept
                err_console.print(f"[yellow]Warning:[/yellow] Cost data unavailable: {escape(_issue_message(e))}")
                issues.record(e, service="costs", operation="cost aggregation",
                              region="global", scope="tenancy")
                cost_map = {}
                resource_cost_map = {}

    err_console.print(f"Collected [bold]{total}[/bold] resource(s). Rendering {fmt} output…")

    # Render
    if fmt == "text":
        out_console = Console(theme=THEME) if not output_file else None
        render_text(infras, exascale_vaults, avm_clusters, adb_serverless, base_systems,
                    output_file, out_console or Console(theme=THEME), tenancy_name=tenancy_name,
                    cost_map=cost_map, resource_cost_map=resource_cost_map, issues=issues)
    elif fmt == "html":
        render_html(infras, exascale_vaults, avm_clusters, adb_serverless, base_systems, output_file,
                    tenancy_name=tenancy_name, theme=html_theme, cost_map=cost_map,
                    resource_cost_map=resource_cost_map, issues=issues)
    elif fmt == "csv":
        render_csv(infras, exascale_vaults, avm_clusters, adb_serverless, base_systems, output_file,
                   tenancy_name=tenancy_name, issues=issues, cost_map=cost_map,
                   resource_cost_map=resource_cost_map)
    elif fmt == "json":
        render_json(infras, exascale_vaults, avm_clusters, adb_serverless, base_systems, output_file,
                    tenancy_name=tenancy_name, issues=issues, cost_map=cost_map,
                    resource_cost_map=resource_cost_map)
    elif fmt == "xlsx":
        render_xlsx(infras, exascale_vaults, avm_clusters, adb_serverless, base_systems, output_file,
                    tenancy_name=tenancy_name, cost_map=cost_map, resource_cost_map=resource_cost_map,
                    issues=issues)
    elif fmt == "pdf":
        render_pdf(infras, exascale_vaults, avm_clusters, adb_serverless, base_systems, output_file,
                   tenancy_name=tenancy_name, issues=issues)

    if output_file:
        abs_path = os.path.abspath(output_file)
        err_console.print(f"[green]Report written to:[/green] {abs_path}")
    else:
        err_console.print("[green]Done.[/green]")

    if len(issues) > 0:
        # Always shown: --quiet must not hide a partial failure.
        print_issue_summary(Console(stderr=True, theme=THEME), issues, fmt, output_file)
    sys.exit(exit_code_for(issues, total))


def _collect_all(collector: ExadataCollector, infra_refs: list[tuple[str, str]],
                 console: Console, region: str = "N/A", *,
                 issues: ScanIssueLog) -> list[ExadataInfrastructure]:
    """Collect full details for a list of (infra_id, compartment_id) pairs."""
    infras: list[ExadataInfrastructure] = []
    if not infra_refs:
        return infras

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("Collecting infrastructure details…", total=len(infra_refs))

        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = {
                pool.submit(collector.collect_infrastructure, iid, cid, region): (iid, cid)
                for iid, cid in infra_refs
            }
            for future in as_completed(futures):
                iid, cid = futures[future]
                try:
                    infras.append(future.result())
                except Exception as exc:
                    log.debug("Failed to collect infra %s: %s", iid, exc)
                    issues.record(exc, service="exadata", operation="collect_infrastructure",
                                  region=region, scope=iid)
                progress.advance(task)

    return infras


if __name__ == "__main__":
    main()
