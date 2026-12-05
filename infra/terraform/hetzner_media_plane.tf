# ==============================================================================
# Nexus Agent Platform — Hetzner Media Plane Topology (DEC-005)
# Hosts LiveKit SFU, Voice Workers, CoTURN, and SIP Trunk Media Gateways.
# Declarative template ONLY — not applied locally.
# ==============================================================================

terraform {
  required_version = ">= 1.6.0"
  required_providers {
    hcloud = {
      source  = "hetznercloud/hcloud"
      version = "~> 1.48"
    }
  }
}

variable "hetzner_location" {
  type    = string
  default = "fsn1"
}

resource "hcloud_network" "nexus_media_net" {
  name     = "nexus-media-plane"
  ip_range = "10.20.0.0/16"
}

resource "hcloud_network_subnet" "media_sfu_subnet" {
  network_id   = hcloud_network.nexus_media_net.id
  type         = "cloud"
  network_zone = "eu-central"
  ip_range     = "10.20.1.0/24"
}

resource "hcloud_server" "livekit_sfu" {
  name        = "nexus-livekit-sfu-01"
  image       = "ubuntu-24.04"
  server_type = "cpx31"
  location    = var.hetzner_location
  labels = {
    role = "media-sfu"
    env  = "staging"
  }
}

resource "hcloud_server" "voice_worker" {
  name        = "nexus-voice-worker-01"
  image       = "ubuntu-24.04"
  server_type = "cpx31"
  location    = var.hetzner_location
  labels = {
    role = "voice-worker"
    env  = "staging"
  }
}
