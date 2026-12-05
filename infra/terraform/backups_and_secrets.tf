# ==============================================================================
# Nexus Agent Platform — Backups, Secret Rotation & Retention Baseline (DEC-002/004)
# Declarative template — no real cloud resources created locally.
# ==============================================================================

locals {
  kek_rotation_cadence_days         = 90
  postgres_wal_retention_days       = 35
  call_recording_default_ttl_days   = 30
  kms_key_access_audit_retention_yd = 365
}

resource "oci_kms_key_version" "nexus_kek_initial" {
  key_id              = oci_kms_key.nexus_root_kek.id
  management_endpoint = oci_kms_vault.nexus_vault.management_endpoint
}

# Encrypted PostgreSQL backup bucket with customer-managed KMS key
resource "oci_objectstorage_bucket" "pg_encrypted_backups" {
  compartment_id = var.compartment_ocid
  namespace      = "nexus-backup-namespace"
  name           = "nexus-pg-wal-backups"
  access_type    = "NoPublicAccess"
  kms_key_id     = oci_kms_key.nexus_root_kek.id
  versioning     = "Enabled"
}
