# ==============================================================================
# Nexus Agent Platform — Network & Firewall Policy Definitions (DEC-005 / DEC-006)
# Public edge exposes ONLY HTTPS 443 and media WebRTC/TURN/SIP; port 9090 metrics,
# PgBouncer 6432, Postgres 5432, and Redis 6379 are restricted to private/WireGuard.
# ==============================================================================

variable "trusted_prometheus_cidr" {
  type        = string
  default     = "10.200.0.0/24"
  description = "Private WireGuard monitoring subnet permitted to scrape :9090 metrics"
}

variable "twilio_sip_signaling_cidrs" {
  type = list(string)
  default = [
    "54.172.60.0/23",
    "54.244.51.0/24",
    "177.71.206.192/26",
  ]
}

resource "hcloud_firewall" "media_plane_fw" {
  name = "nexus-media-plane-fw"

  # HTTPS TLS 1.3 for LiveKit WSS signaling & TURN-over-TLS
  rule {
    direction  = "in"
    protocol   = "tcp"
    port       = "443"
    source_ips = ["0.0.0.0/0", "::/0"]
  }

  # WebRTC ICE/RTP media UDP range (matches livekit.yaml port_range_start/end)
  rule {
    direction  = "in"
    protocol   = "udp"
    port       = "50000-60000"
    source_ips = ["0.0.0.0/0", "::/0"]
  }

  # Carrier SIP/TLS signaling ONLY from explicit Twilio/Exotel gateway CIDRs
  rule {
    direction  = "in"
    protocol   = "tcp"
    port       = "5061"
    source_ips = var.twilio_sip_signaling_cidrs
  }

  # WireGuard mesh encrypted tunnel between OCI Control Plane & Hetzner Media Plane
  rule {
    direction  = "in"
    protocol   = "udp"
    port       = "51820"
    source_ips = ["0.0.0.0/0"]
  }
}

# Internal-only scrape & DB access rules (NEVER open 9090, 6432, 5432, or 6379 to 0.0.0.0/0)
locals {
  prohibited_public_ports = [5432, 6379, 6432, 9090]
  metrics_allowed_cidrs   = [var.trusted_prometheus_cidr]
}
