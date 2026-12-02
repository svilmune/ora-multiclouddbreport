"""Fake, ASCII-only sample data covering every report section. Documentation-range IPs only."""

COMP = "ocid1.compartment.oc1.iad.example0001"
INFRA_ID = "ocid1.cloudexadatainfrastructure.oc1.iad.example0001"
VM1_ID = "ocid1.cloudvmcluster.oc1.iad.example0001"
VM2_ID = "ocid1.cloudvmcluster.oc1.iad.example0002"


def _pdb(dbx, name, state="AVAILABLE"):
    return dbx.PDB(name=name, lifecycle_state=state, open_mode="READ WRITE",
                   is_restricted="False", node_open_modes="READ WRITE", encryption="Oracle-managed")


def _database(dbx, name, n, state="AVAILABLE"):
    return dbx.Database(
        name=name, db_id=f"ocid1.database.oc1.iad.example{n:04d}",
        db_unique_name=f"{name}_unq", lifecycle_state=state,
        character_set="AL32UTF8 / AL16UTF16", dg_role="PRIMARY",
        dg_protection_mode="MAXIMUM_PERFORMANCE", dg_transport_type="ASYNC", dg_apply_lag="0 seconds",
        encryption="Oracle-managed", backup_enabled="True", full_backup_day="SUNDAY",
        backup_window="SLOT_TWO", full_backup_window="SLOT_THREE", recovery_window_days="30",
        backup_destination="OBJECT_STORE",
        connection_strings={"cdbDefault": f"db0{n}.example.com:1521/{name}_unq.example.com"},
        pdbs=[_pdb(dbx, f"{name}_PDB1"),
              _pdb(dbx, f"{name}_PDB2", "FAILED" if n == 4 else "AVAILABLE")],
    )


def _vm_cluster(dbx, idx, vm_id, db_names, db_start, available_updates=None,
                cloud_providers="OCI (native)", metrics=None):
    nodes = [
        dbx.DBNode(hostname=f"exa-node-{idx}{j}", client_ip=f"192.0.2.{idx * 10 + j}",
                   backup_ip=f"198.51.100.{idx * 10 + j}", lifecycle_state="AVAILABLE",
                   memory_size_in_gbs="720", db_node_storage_size_in_gbs="200",
                   cpu_core_count="32", fault_domain=f"FAULT-DOMAIN-{j}")
        for j in (1, 2)
    ]
    dbs = [_database(dbx, name, db_start + k, "FAILED" if db_start + k == 3 else "AVAILABLE")
           for k, name in enumerate(db_names)]
    return dbx.VMCluster(
        name=f"exa-vmc-0{idx}", vm_cluster_id=vm_id, compartment_id=COMP,
        system_version="23.1.20.0.0.240101", lifecycle_state="AVAILABLE",
        cpu_core_count="64", memory_gb="1440", license_model="LICENSE_INCLUDED",
        data_storage_pct="80", scan_dns_name=f"scan0{idx}.example.com",
        scan_ips=f"203.0.113.{idx * 10 + 1}, 203.0.113.{idx * 10 + 2}",
        scan_port="1521", scan_tls_port="2484", nsg_ids="N/A",
        cluster_hostname=f"exa-vmc-0{idx}", cluster_storage_size_tb="40", gi_version="19.22.0.0.0",
        time_created="2025-01-15", ocpu_count="64", node_count="2",
        db_node_storage_size_in_gbs="400", compute_model="ECPU",
        availability_domain="AD-1", zone_id="N/A", subscription_id="N/A",
        tde_key_store_type="ORACLE_MANAGED",
        client_subnet=dbx.SubnetInfo(name="client-subnet", cidr_block="192.0.2.0/24"),
        backup_subnet=dbx.SubnetInfo(name="backup-subnet", cidr_block="198.51.100.0/24"),
        db_nodes=nodes,
        db_homes=[dbx.DBHome(name=f"dbhome{idx}", db_version="19.22.0.0.0", databases=dbs)],
        available_updates=available_updates if available_updates is not None else [],
        cloud_providers=cloud_providers,
        metrics=metrics,
    )


def build_sample_model(dbx) -> dict:
    vm1 = _vm_cluster(
        dbx, 1, VM1_ID, ["DBONE", "DBTWO"], 1,
        available_updates=[
            dbx.VMClusterUpdate(description="Jan 2026 GI release update", version="19.27.0.0.0",
                                update_type="GI_PATCH", time_released="2026-01-20",
                                lifecycle_state="AVAILABLE"),
            dbx.VMClusterUpdate(description="OS update", version="24.1.5.0.0",
                                update_type="OS_UPDATE", time_released="2026-02-10",
                                lifecycle_state="AVAILABLE"),
        ],
        cloud_providers="AZURE",
    )
    vm2 = _vm_cluster(
        dbx, 2, VM2_ID, ["DBTHREE", "DBFOUR"], 3,
        metrics=dbx.ResourceMetrics(avg_cpu_pct=42.5, max_cpu_pct=88.0, avg_mem_pct=61.2,
                                    max_mem_pct=79.9, avg_storage_pct=55.0, max_storage_gb=20480.0),
    )
    infra = dbx.ExadataInfrastructure(
        name="exa-infra-01", region="us-ashburn-1", infra_id=INFRA_ID, compartment_id=COMP,
        compartment_name="example-compartment", shape="Exadata.X9M", compute_count="2",
        max_cpu_count="248", storage_count="3", storage_size_tb="192",
        storage_server_version="23.1.20.0.0.240101", customer_contacts="admin@example.com",
        time_created="2025-01-10", cpu_count="128", compute_model="ECPU",
        memory_size_in_gbs="2880", max_memory_in_gbs="2880", db_node_storage_size_in_gbs="800",
        max_db_node_storage_in_gbs="1600", db_server_version="23.1.20.0.0.240101",
        monthly_db_server_version="23.1.20.0.0.240101",
        monthly_storage_server_version="23.1.20.0.0.240101",
        availability_domain="AD-1", subscription_id="N/A",
        next_maintenance=dbx.MaintenanceInfo(
            display_name="Quarterly maintenance", time_scheduled="2026-07-15 02:00",
            maintenance_type="SCHEDULED", maintenance_subtype="QUARTERLY", patching_mode="ROLLING",
            lifecycle_state="SCHEDULED", target_db_server_version="23.1.25.0.0",
            target_storage_server_version="23.1.25.0.0"),
        last_maintenance=dbx.MaintenanceInfo(
            display_name="Previous quarterly maintenance", time_scheduled="2026-04-15 02:00",
            maintenance_type="SCHEDULED", maintenance_subtype="QUARTERLY", patching_mode="ROLLING",
            lifecycle_state="SUCCEEDED", target_db_server_version="23.1.20.0.0",
            target_storage_server_version="23.1.20.0.0"),
        vm_clusters=[vm1, vm2],
        notes="Sample infrastructure for tests",
    )

    exs_vm = dbx.ExascaleVmCluster(
        name="exs-vmc-01", vm_cluster_id="ocid1.exascalevmcluster.oc1.iad.example0001",
        compartment_id=COMP, compartment_name="example-compartment",
        vault_id="ocid1.exascalestoragevault.oc1.iad.example0001", lifecycle_state="AVAILABLE",
        cpu_core_count="16", memory_gb="360", node_count="2", gi_version="23.4.0.0.0",
        system_version="23.1.20.0.0", time_created="2025-03-01",
        db_homes=[dbx.DBHome(name="exs-dbhome1", db_version="23.4.0.0.0",
                             databases=[_database(dbx, "EXSDB", 5)])],
    )
    vault = dbx.ExascaleStorageVault(
        name="exs-vault-01", region="us-ashburn-1",
        vault_id="ocid1.exascalestoragevault.oc1.iad.example0001", compartment_id=COMP,
        compartment_name="example-compartment", availability_domain="AD-1",
        lifecycle_state="AVAILABLE", total_storage_gb="10240", free_storage_gb="7168",
        vm_cluster_count="1", time_created="2025-02-20", vm_clusters=[exs_vm],
    )

    dedicated = dbx.AutonomousDB(
        name="adb-dedicated-01", region="us-ashburn-1",
        db_id="ocid1.autonomousdatabase.oc1.iad.example0001", db_name="ADBDED01",
        compartment_id=COMP, compartment_name="example-compartment", db_workload="OLTP",
        lifecycle_state="AVAILABLE", db_version="19c", cpu_core_count="2", compute_count="8",
        compute_model="ECPU", data_storage_size_in_tbs="1", allocated_storage_tbs="0.5",
        is_dedicated=True, license_model="LICENSE_INCLUDED", backup_retention_days="30",
        backup_destination="OBJECT_STORE", subnet_name="adb-subnet",
        private_endpoint="adb-ded.example.com", private_endpoint_ip="192.0.2.50",
        maintenance_schedule_type="REGULAR", data_safe_status="REGISTERED",
        encryption_type="ORACLE_MANAGED", character_set="AL32UTF8", open_mode="READ_WRITE",
        availability_domain="AD-1", time_created="2025-04-01",
        container_id="ocid1.autonomouscontainerdatabase.oc1.iad.example0001",
        connection_strings={"high": "adb-ded-high.example.com:1522/adbded01_high.example.com"},
    )
    container = dbx.AutonomousContainerDB(
        name="acd-01", container_id="ocid1.autonomouscontainerdatabase.oc1.iad.example0001",
        compartment_id=COMP, compartment_name="example-compartment", lifecycle_state="AVAILABLE",
        db_version="19.22.0.1", compute_model="ECPU", available_cpus="24", total_cpus="32",
        time_created="2025-03-15", avm_cluster_id="ocid1.cloudautonomousvmcluster.oc1.iad.example0001",
        databases=[dedicated],
    )
    avm = dbx.CloudAutonomousVmCluster(
        name="avm-cluster-01", region="us-ashburn-1",
        avm_cluster_id="ocid1.cloudautonomousvmcluster.oc1.iad.example0001", compartment_id=COMP,
        compartment_name="example-compartment", exadata_infra_id=INFRA_ID,
        lifecycle_state="AVAILABLE", cpu_core_count="32", memory_size_in_gbs="330",
        available_cpus="24", time_created="2025-03-10", containers=[container],
    )

    serverless = dbx.AutonomousDB(
        name="adb-serverless-01", region="us-phoenix-1",
        db_id="ocid1.autonomousdatabase.oc1.phx.example0002", db_name="ADBSRV01",
        compartment_id="ocid1.compartment.oc1.phx.example0002",
        compartment_name="example-phx-compartment", db_workload="DW", lifecycle_state="AVAILABLE",
        db_version="23ai", cpu_core_count="2", compute_count="4", compute_model="ECPU",
        data_storage_size_in_tbs="2", allocated_storage_tbs="1",
        is_auto_scaling_enabled=True, is_auto_scaling_for_storage_enabled=True,
        is_dedicated=False, license_model="LICENSE_INCLUDED", backup_retention_days="60",
        backup_destination="OBJECT_STORE", subnet_name="N/A",
        private_endpoint="N/A", private_endpoint_ip="N/A",
        is_mtls_connection_required=True, is_access_control_enabled=True,
        maintenance_schedule_type="EARLY", data_safe_status="NOT_REGISTERED",
        encryption_type="ORACLE_MANAGED", character_set="AL32UTF8", open_mode="READ_WRITE",
        availability_domain="AD-2",
        scheduled_operations=[{"day": "MONDAY", "start": "08:00", "stop": "18:00"}],
        connection_strings={"low": "adb-srv-low.example.com:1522/adbsrv01_low.example.com"},
        db_tools={"APEX": {"status": "ENABLED", "url": "https://adb-srv.example.com/ords/apex"}},
        time_created="2025-05-01",
        metrics=dbx.ResourceMetrics(avg_cpu_pct=12.5, max_cpu_pct=47.0,
                                    avg_storage_pct=33.3, max_storage_gb=512.0),
    )

    base = dbx.BaseDBSystem(
        name="basedb-01", region="us-ashburn-1",
        system_id="ocid1.dbsystem.oc1.iad.example0001", compartment_id=COMP,
        compartment_name="example-compartment", shape="VM.Standard.E4.Flex",
        lifecycle_state="AVAILABLE", availability_domain="AD-1", cpu_core_count="4",
        memory_size_in_gbs="64", node_count="1", hostname="basedb01", domain="example.com",
        scan_dns_name="N/A", database_edition="ENTERPRISE_EDITION_EXTREME_PERFORMANCE",
        license_model="LICENSE_INCLUDED", data_storage_size_in_gbs="256",
        reco_storage_size_in_gbs="256", time_zone="UTC",
        storage_volume_performance_mode="BALANCED", subnet_name="base-subnet",
        maintenance_preference="NO_PREFERENCE", maintenance_patching_mode="ROLLING",
        maintenance_window_schedule="N/A", time_created="2025-06-01",
        db_homes=[dbx.DBHome(name="base-dbhome1", db_version="19.22.0.0.0",
                             databases=[_database(dbx, "BASEDB", 6)])],
        db_nodes=[dbx.DBNodeInfo(hostname="basedb01.example.com", lifecycle_state="AVAILABLE",
                                 fault_domain="FAULT-DOMAIN-1", cpu_core_count="4",
                                 memory_size_in_gbs="64", ip_address="203.0.113.60",
                                 backup_ip_address="198.51.100.60", software_storage_gb="60")],
        available_patches=[dbx.BaseDBPatch(version="19.27.0.0.0", description="Jan 2026 release update",
                                           patch_type="DB", last_action="N/A",
                                           available_actions="APPLY, PRECHECK",
                                           time_released="2026-01-20")],
        patch_history=[dbx.BaseDBPatchHistory(patch_id="ocid1.dbpatch.oc1.iad.example0001",
                                              patch_type="DB", description="Oct 2025 release update",
                                              action="APPLY", lifecycle_state="SUCCEEDED",
                                              time_started="2025-10-20 01:00",
                                              time_ended="2025-10-20 01:45")],
        available_upgrades=[dbx.BaseDBUpgrade(component="GI", os_version="N/A",
                                              gi_version="23.4.0.0.0")],
        upgrade_history=[dbx.BaseDBUpgradeHistory(action="PRECHECK", lifecycle_state="SUCCEEDED",
                                                  time_started="2025-11-01 01:00",
                                                  time_ended="2025-11-01 01:20")],
        metrics=dbx.ResourceMetrics(avg_cpu_pct=8.0, max_cpu_pct=30.5,
                                    avg_storage_pct=44.0, max_storage_gb=210.0),
    )

    return {
        "infras": [infra],
        "exascale_vaults": [vault],
        "avm_clusters": [avm],
        "adb_serverless": [serverless],
        "base_systems": [base],
        "tenancy_name": "example-tenancy",
    }


def build_sample_costs(dbx) -> tuple[dict, dict]:
    """Return (cost_map, resource_cost_map) in the shapes collect_costs / collect_resource_costs return."""
    cost_map = {
        COMP: [
            dbx.CostEntry(compartment_id=COMP, compartment_name="example-compartment",
                          sku_part_number="B90777", sku_name="Exadata Cloud Infrastructure - ECPU",
                          service="DATABASE", cost_daily=12.34, cost_30d=370.2, currency="USD"),
            dbx.CostEntry(compartment_id=COMP, compartment_name="example-compartment",
                          sku_part_number="B90778", sku_name="Exadata Storage Server",
                          service="DATABASE", cost_daily=2.5, cost_30d=75.0, currency="USD"),
        ],
    }
    resource_cost_map = {
        INFRA_ID: {
            "daily": {"Infrastructure": 10.0, "Storage": 2.5, "Database/OCPUs": 0.0},
            "30d": {"Infrastructure": 300.0, "Storage": 75.0, "Database/OCPUs": 0.0},
            "currency": "USD",
        },
        VM1_ID: {
            "daily": {"Infrastructure": 0.0, "Storage": 0.0, "Database/OCPUs": 2.34},
            "30d": {"Infrastructure": 0.0, "Storage": 0.0, "Database/OCPUs": 70.2},
            "currency": "USD",
        },
    }
    return cost_map, resource_cost_map
