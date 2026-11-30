"""Close the sandbox -> host path with DOCKER-USER rules, automatically.

The manager container has no NET_ADMIN of its own, so the rules are installed by
a short-lived privileged container that shares the host network namespace: it
sees the same addresses the host sees and its changes land in the host's
netfilter tables. The container is removed immediately afterwards.

Dropped, as traffic *from* the sandbox subnet:

- the sandbox network itself and docker0: no lateral movement, no gateway
  services (this is what makes 172.28.0.1:55221 unreachable from a sandbox)
- every scope-link network the host routes to: LAN, VPNs, other bridges
- the host's own public address: manager :55221, host sshd, published ports
- cloud metadata endpoints (169.254.0.0/16, 100.100.100.200)

Public internet (0.0.0.0/0) stays reachable, so pip/npm/git keep working.
"""

from __future__ import annotations

import logging

log = logging.getLogger("sandbox.harden")

RULE_TAG = "sandbox-egress"

SCRIPT = r"""set -eu
SRC="$1"
# 1) Anything addressed to the host itself is delivered locally and traverses
#    INPUT, so one blanket drop per source subnet closes every published port
#    (manager :55221, host sshd, docker-proxy sockets, ...).
iptables -C INPUT -s "$SRC" -m comment --comment sandbox-egress -j DROP 2>/dev/null \
    || iptables -I INPUT -s "$SRC" -m comment --comment sandbox-egress -j DROP
# 2) Forwarded traffic (which is what a published-port DNAT turns into, and what
#    lateral movement looks like) must not land on private space: RFC1918 covers
#    docker0, every docker network (the manager's included), the LAN and VPNs;
#    169.254/16 + 100.100.100.200 are the cloud metadata endpoints.
for dst in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.100.100.200/32; do
    iptables -C DOCKER-USER -s "$SRC" -d "$dst" -m comment --comment sandbox-egress -j DROP 2>/dev/null \
        || iptables -I DOCKER-USER -s "$SRC" -d "$dst" -m comment --comment sandbox-egress -j DROP
done
HIP=$(ip -4 route get 8.8.8.8 2>/dev/null | awk '{for (i = 1; i <= NF; i++) if ($i == "src") { print $(i + 1); exit }}')
if [ -n "$HIP" ]; then
    iptables -C DOCKER-USER -s "$SRC" -d "$HIP/32" -m comment --comment sandbox-egress -j DROP 2>/dev/null \
        || iptables -I DOCKER-USER -s "$SRC" -d "$HIP/32" -m comment --comment sandbox-egress -j DROP
fi
echo "sandbox-egress rules: $(iptables -S INPUT DOCKER-USER | grep -c sandbox-egress || true)"
"""


def subnet_of(client, network_name: str) -> str:
    """First IPv4 subnet of ``network_name``, or "" when it does not exist yet."""
    try:
        network = client.networks.get(network_name)
    except Exception:
        return ""
    configs = ((network.attrs.get("IPAM") or {}).get("Config")) or []
    for entry in configs:
        subnet = (entry or {}).get("Subnet")
        if subnet and ":" not in subnet:
            return subnet
    return ""


def apply(client, image: str, network_name: str) -> str:
    """Install/refresh the rules; returns docker output or "" when skipped."""
    src = subnet_of(client, network_name)
    if not src:
        return ""
    container = client.containers.run(
        image,
        ["-lc", SCRIPT, "harden-egress", src],
        entrypoint=["bash"],
        network_mode="host",
        privileged=True,
        detach=False,
        remove=True,
        read_only=True,
        labels={"sandbox-manager": "egress-guard"},
    )
    output = container.decode() if isinstance(container, bytes) else str(container)
    log.info("egress guard applied for %s: %s", src, output.strip().splitlines()[-1:])
    return output
