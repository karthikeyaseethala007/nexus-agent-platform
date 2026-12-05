# ==============================================================================
# Encrypted WireGuard Mesh Tunnel Template: OCI Control Plane <-> Hetzner Media Plane
# Populate private/public keys out-of-band during provisioning; never commit keys.
# ==============================================================================

[Interface]
Address = ${WG_LOCAL_IP} # e.g., 10.200.0.1/24 (OCI) or 10.200.0.2/24 (Hetzner)
ListenPort = 51820
PrivateKey = ${WG_PRIVATE_KEY_FROM_VAULT}
MTU = 1420

[Peer]
# Opposite Plane Peer (Voice Worker / LiveKit SFU <-> PgBouncer / Redis / Control API)
PublicKey = ${WG_PEER_PUBLIC_KEY}
Endpoint = ${WG_PEER_PUBLIC_ENDPOINT}:51820
AllowedIPs = 10.200.0.0/24, 10.10.2.0/24, 10.10.3.0/24
PersistentKeepalive = 25
