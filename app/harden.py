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
# DOCKER-USER sees only *forwarded* traffic. Packets aimed at an address the
# host owns (its public IP, the docker bridge IP -> manager :55221, host sshd)
# are delivered locally and traverse INPUT, so both chains need the rule.
apply() {
    for chain in DOCKER-USER INPUT; do
        iptables -C "$chain" -s "$SRC" -d "$1" -m comment --comment sandbox-egress -j DROP 2>/dev/null \
            || iptables -I "$chain" -s "$SRC" -d "$1" -m comment --comment sandbox-egress -j DROP
    done
}
apply "$SRC"
apply 172.17.0.0/16
apply 169.254.0.0/16
apply 100.100.100.200/32
for s in $(ip -4 route show scope link | awk '{print $1}' | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$'); do
    [ "$s" = "$SRC" ] || apply "$s"
done
HIP=$(ip -4 route get 8.8.8.8 2>/dev/null | awk '{for (i = 1; i <= NF; i++) if ($i == "src") { print $(i + 1); exit }}')
[ -n "$HIP" ] && apply "$HIP/32"
echo "sandbox-egress rules: $(iptables -S DOCKER-USER INPUT | grep -c sandbox-egress || true)"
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
