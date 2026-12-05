# ==============================================================================
# Nexus Agent Platform — OCI Control Plane Topology (DEC-002, DEC-003, DEC-005)
# Declarative IaC specification (DO NOT apply in local Phase 3B.2 environment).
# ==============================================================================

terraform {
  required_version = ">= 1.6.0"
  required_providers {
    oci = {
      source  = "oracle/oci"
      version = "~> 6.0"
    }
  }
}

variable "compartment_ocid" { type = string }
variable "region" {
  type    = string
  default = "ap-hyderabad-1"
}
variable "wireguard_cidr" {
  type    = string
  default = "10.200.0.0/24"
}

resource "oci_core_vcn" "nexus_control_vcn" {
  compartment_id = var.compartment_ocid
  cidr_blocks    = ["10.10.0.0/16"]
  display_name   = "nexus-control-plane-vcn"
  dns_label      = "nexusctrl"
}

resource "oci_core_subnet" "edge_public" {
  compartment_id             = var.compartment_ocid
  vcn_id                     = oci_core_vcn.nexus_control_vcn.id
  cidr_block                 = "10.10.1.0/24"
  display_name               = "nexus-edge-caddy-public"
  prohibit_public_ip_on_vnic = false
}

resource "oci_core_subnet" "app_private" {
  compartment_id             = var.compartment_ocid
  vcn_id                     = oci_core_vcn.nexus_control_vcn.id
  cidr_block                 = "10.10.2.0/24"
  display_name               = "nexus-control-plane-private"
  prohibit_public_ip_on_vnic = true
}

resource "oci_core_subnet" "data_private" {
  compartment_id             = var.compartment_ocid
  vcn_id                     = oci_core_vcn.nexus_control_vcn.id
  cidr_block                 = "10.10.3.0/24"
  display_name               = "nexus-postgres-pgbouncer-redis-private"
  prohibit_public_ip_on_vnic = true
}

# OCI Vault & Master KEK (DEC-002)
resource "oci_kms_vault" "nexus_vault" {
  compartment_id = var.compartment_ocid
  display_name   = "nexus-kms-vault"
  vault_type     = "DEFAULT"
}

resource "oci_kms_key" "nexus_root_kek" {
  compartment_id      = var.compartment_ocid
  display_name        = "nexus-master-root-kek"
  management_endpoint = oci_kms_vault.nexus_vault.management_endpoint
  protection_mode     = "SOFTWARE"
  key_shape {
    algorithm = "AES"
    length    = 32
  }
}

# Least-privilege Dynamic Group policy granting control-plane instances KMS wrap/unwrap ONLY
resource "oci_identity_dynamic_group" "nexus_control_plane_dg" {
  compartment_id = var.compartment_ocid
  name           = "nexus-control-plane-dg"
  description    = "Compute instances permitted to call OCI Vault KMS Encrypt/Decrypt on nexus_root_kek"
  matching_rule  = "ALL {instance.compartment.id = '${var.compartment_ocid}'}"
}

resource "oci_identity_policy" "nexus_kms_policy" {
  compartment_id = var.compartment_ocid
  name           = "nexus-control-plane-kms-policy"
  description    = "Allow control-plane nodes to use approved KMS keys only"
  statements = [
    "Allow dynamic-group nexus-control-plane-dg to use key-delegate in compartment id ${var.compartment_ocid}",
    "Allow dynamic-group nexus-control-plane-dg to use keys in compartment id ${var.compartment_ocid} where target.key.id = '${oci_kms_key.nexus_root_kek.id}'"
  ]
}
