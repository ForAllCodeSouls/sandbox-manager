#!/usr/bin/env bash
# Optional but recommended: keep sandbox containers away from the host itself
# and from private / metadata endpoints, while leaving the public internet
# reachable (pip/npm/git keep working).
#
# Run on the HOST (not inside a container), as root:
#   sudo ./scripts/harden-egress.sh apply
#   sudo ./scripts/harden-egress.sh show
#   sudo ./scripts/harden-egress.sh remove
#
# Rules live in the DOCKER-USER chain, which Docker never flushes.
#
# What gets blocked, as seen from a sandbox:
#   - the host's own addresses (public IP included), i.e. every port the host
#     publishes: manager :55221, the host sshd, other containers' ports
#   - the whole docker network the sandbox lives on (no sandbox-to-sandbox)
#   - docker0 (172.17.0.0/16) and every private network the host routes to
#   - cloud metadata endpoints (169.254.0.0/16, 100.100.100.200), which would
#     otherwise hand out instance credentials
#
# These rules do not survive a reboot unless you install iptables-persistent
# (`netfilter-persistent save`) or re-run `apply` from a systemd unit.

set -euo pipefail

NETWORK_NAME="${SANDBOX_NETWORK:-sandbox-net}"
RULE_TAG="sandbox-egress"

need_root() {
    if [ "$(id -u)" -ne 0 ]; then
        echo "must run as root" >&2
        exit 1
    fi
}

sandbox_subnet() {
    docker network inspect "$NETWORK_NAME" \
        -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null | awk '{print $1}'
}

host_public_ip() {
    ip -4 route get 8.8.8.8 2>/dev/null \
        | awk '{for (i = 1; i <= NF; i++) if ($i == "src") { print $(i + 1); exit }}'
}

host_subnets() {
    # every network the host routes to: docker bridges, LAN, VPNs
    ip -4 route show scope link \
        | awk '{print $1}' \
        | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$' || true
}

# DOCKER-USER only sees forwarded traffic; anything aimed at an address the host
# itself owns (public IP, the docker bridge IP -> manager :55221, host sshd)
# is delivered locally and traverses INPUT, so the rule goes in both chains.
CHAINS=(DOCKER-USER INPUT)

add_rule() {
    local dst="$1" chain
    for chain in "${CHAINS[@]}"; do
        if iptables -C "$chain" -s "$src" -d "$dst" -m comment --comment "$RULE_TAG" -j DROP 2>/dev/null; then
            continue
        fi
        iptables -I "$chain" -s "$src" -d "$dst" -m comment --comment "$RULE_TAG" -j DROP
    done
}

apply_rules() {
    need_root
    local src
    src="$(sandbox_subnet)"
    if [ -z "$src" ]; then
        echo "network $NETWORK_NAME not found; start the manager once first" >&2
        exit 1
    fi
    echo "sandbox subnet: $src"

    local targets=()
    # the sandbox network itself: no lateral movement, no gateway services
    targets+=("$src")
    targets+=("172.17.0.0/16")
    # cloud metadata services: instance credentials live there
    targets+=("169.254.0.0/16")
    targets+=("100.100.100.200/32")
    local dst
    for dst in $(host_subnets); do
        targets+=("$dst")
    done
    local host_ip
    host_ip="$(host_public_ip)"
    if [ -n "$host_ip" ]; then
        targets+=("$host_ip/32")
        echo "host address: $host_ip (its published ports are blocked too)"
    fi

    local seen=" "
    for dst in "${targets[@]}"; do
        [ -n "$dst" ] || continue
        case "$seen" in *" $dst "*) continue ;; esac
        seen="$seen$dst "
        add_rule "$dst"
        echo "  drop $src -> $dst"
    done

    echo "done. verify with: $0 show"
}

show_rules() {
    need_root
    local chain
    for chain in "${CHAINS[@]}"; do
        echo "[$chain]"
        iptables -S "$chain" | grep -F -- "$RULE_TAG" || echo "  no rules installed"
    done
}

remove_rules() {
    need_root
    local chain line
    for chain in "${CHAINS[@]}"; do
        while iptables -S "$chain" | grep -F -- "$RULE_TAG" >/dev/null 2>&1; do
            line="$(iptables -S "$chain" | grep -F -- "$RULE_TAG" | head -n1)"
            # turn "-A CHAIN ..." into "-D CHAIN ..."
            eval "iptables ${line/-A /-D }" || break
        done
    done
    echo "rules removed"
}

case "${1:-}" in
    apply) apply_rules ;;
    show) show_rules ;;
    remove) remove_rules ;;
    *) echo "usage: $0 {apply|show|remove}" >&2; exit 1 ;;
esac
