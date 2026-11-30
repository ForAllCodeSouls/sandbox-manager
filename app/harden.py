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
# $0=argv0 $1=src, extra args are ignored by bash -lc.

# A host can carry two independent rulesets (nft and legacy) and Docker drives
# only one of them. Writing to the other one looks successful but changes
# nothing, so apply to every binary that exists and report what each sees: the
# live ruleset is the one whose DOCKER chain has Docker's port publishing rules.
apply_to() {  # apply_to <iptables binary>
    bin="$1"
    command -v "$bin" >/dev/null 2>&1 || return 0
    [ "$("$bin" -w 3 -S INPUT >/dev/null 2>&1; echo $?)" = 0 ] || return 0

    ensure() {  # ensure <table> <chain> <rule body...>
        tbl="$1"; chain="$2"; shift 2
        "$bin" -w 3 -t "$tbl" -S "$chain" >/dev/null 2>&1 || return 0  # table/chain absent
        "$bin" -w 3 -t "$tbl" -C "$chain" "$@" -m comment --comment sandbox-egress -j DROP 2>/dev/null \
            || "$bin" -w 3 -t "$tbl" -I "$chain" "$@" -m comment --comment sandbox-egress -j DROP
    }

    HIP=$(ip -4 route get 8.8.8.8 2>/dev/null | awk '{for (i = 1; i <= NF; i++) if ($i == "src") { print $(i + 1); exit }}')

    # 1) Anything addressed to the host itself is delivered locally and
    #    traverses INPUT, so one blanket drop per source subnet closes every
    #    published port (manager :55221, host sshd, docker-proxy sockets).
    ensure filter INPUT -s "$SRC"
    # 2) Forwarded traffic (what a published-port DNAT turns into, and what
    #    lateral movement looks like) must not land on private space: RFC1918
    #    covers docker0, every docker network (the manager's included), the LAN
    #    and VPNs; 169.254/16 + 100.100.100.200 are the cloud metadata endpoints.
    # 3) The same list again in raw and mangle PREROUTING: a published port can
    #    be rewritten by nat/DNAT (and hairpin SNAT'ed) before filter sees it,
    #    and by then the source or destination no longer matches the filter
    #    rules. raw (pre-conntrack) and mangle (pre-nat) still have the original
    #    source, so the drop sticks whichever way Docker rewrote it.
    for dst in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.100.100.200/32; do
        ensure filter DOCKER-USER -s "$SRC" -d "$dst"
        ensure raw PREROUTING -s "$SRC" -d "$dst"
        ensure mangle PREROUTING -s "$SRC" -d "$dst"
    done
    if [ -n "$HIP" ]; then
        ensure filter DOCKER-USER -s "$SRC" -d "$HIP/32"
        ensure raw PREROUTING -s "$SRC" -d "$HIP/32"
        ensure mangle PREROUTING -s "$SRC" -d "$HIP/32"
    fi

    echo "$bin: input=$("$bin" -w 3 -S INPUT 2>/dev/null | grep -c -- sandbox-egress || true)" \
         "docker-user=$("$bin" -w 3 -S DOCKER-USER 2>/dev/null | grep -c -- sandbox-egress || true)" \
         "raw=$("$bin" -w 3 -t raw -S PREROUTING 2>/dev/null | grep -c -- sandbox-egress || true)" \
         "mangle=$("$bin" -w 3 -t mangle -S PREROUTING 2>/dev/null | grep -c -- sandbox-egress || true)" \
         "nat-docker=$("$bin" -w 3 -t nat -S DOCKER 2>/dev/null | grep -c DNAT || true)"
}

for bin in iptables iptables-nft iptables-legacy; do
    apply_to "$bin"
done
echo "src=$SRC host=$(ip -4 route get 8.8.8.8 2>/dev/null | awk '{for (i = 1; i <= NF; i++) if ($i == "src") { print $(i + 1); exit }}')"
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
        # A read-only rootfs leaves iptables nowhere to put /run/xtables.lock,
        # which makes every insert fail with a permission error. Give it a
        # writable /run (and /tmp for the awk-less helpers).
        tmpfs={"/run": "rw,exec,nosuid,size=4m", "/tmp": "rw,exec,nosuid,size=4m"},
        labels={"sandbox-manager": "egress-guard"},
    )
    output = container.decode() if isinstance(container, bytes) else str(container)
    log.info("egress guard for %s:\n%s", src, output.strip())
    return output
