# Terraform & WireGuard Publication Review (G-03)
## Phase 3C.4D Step 2J

**Directory inspected:** `infra/terraform/`  
**File added:** `infra/terraform/terraform.tfvars.example`  
**Status:** `VERIFIED` (no credentials or private keys present; Terraform apply NOT run)

---

## File-by-File Publication Recommendation

| File | Findings | Recommendation |
|------|----------|----------------|
| `oci_control_plane.tf` | Uses `var.compartment_ocid` (no real OCID); defines `ap-hyderabad-1` default region, VCN `10.10.0.0/16`, subnets `10.10.1-3.0/24`, `10.200.0.0/24`. No secrets or keys. | Safe as parameterized template; document that CIDRs/region are reference topology. |
| `hetzner_media_plane.tf` | Uses `var.hetzner_location` (`fsn1`), `10.20.0.0/16`, `10.20.1.0/24`. No secrets or public IPs. | Safe as parameterized template. |
| `network_firewalls.tf` | Defines `var.trusted_prometheus_cidr` (`10.200.0.0/24`) and `var.twilio_sip_signaling_cidrs`. No secrets. | Safe; carrier CIDRs are public Twilio ranges, parameterized via variables. |
| `backups_and_secrets.tf` | Defines KMS key rotation/retention locals and OCI object storage bucket names. No secrets or OCIDs. | Safe as declarative template. |
| `wireguard_mesh.conf.tpl` | Uses `${WG_LOCAL_IP}`, `${WG_PRIVATE_KEY_FROM_VAULT}`, `${WG_PEER_PUBLIC_KEY}`, `${WG_PEER_PUBLIC_ENDPOINT}` placeholders and RFC1918 CIDRs. | Safe template; never commit rendered `.conf` with real keys or endpoints. |
| `terraform.tfvars.example` | Added in Step 2J with clearly marked placeholder OCID and example values. | Safe for public repository. |
