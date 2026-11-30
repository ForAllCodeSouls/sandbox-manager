#!/usr/bin/env bash
# Optional but recommended: keep sandbox containers away from the host itself,
# from any private network and from cloud metadata endpoints, while leaving the
# public internet reachable (pip/npm/git keep working).
#
# Run on the HOST (not inside a container), as root:
#   sudo ./scripts/harden-egress.sh apply
#   sudo ./scripts/harden-egress.sh show
#   sudo ./scripts/harden-egress.sh remove
#
# Two chains matter, for different reasons:
#   INPUT        - everything the sandbox sends to an address the host owns
#                  (public IP, docker bridge IP -> manager :55221, host sshd,
#                  docker-proxy sockets). Those packets are delivered locally,
#                  so a blanket drop by source subnet stops them all.
#   DOCKER-USER  - forwarded traffic: published-port DNAT results, other
#                  containers, the LAN. Dropping RFC1918 + link-local covers
#                  every docker network, docker0, VPNs and the metadata
#                  services (169.254/16, 100.100.100.200).
#
# Rules do not survive a reboot unless you install iptables-persistent
# (`netfilter-persistent save`) or re-run `apply` from a systemd unit. With
# SANDBOX_HARDEN_EGRESS=true the manager re-applies them on every create.

set -euo pipefail

NETWORK_NAME="${SANDBOX_NETWORK:-sandbox-net}"
RULE_TAG="sandbox-egress"
CHAINS=(INPUT DOCKER-USER)
FORWARD_TARGETS=(10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.100.100.200/32)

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

add_rule() {
    local chain="$1" dst="$2"
    if iptables -C "$chain" -s "$src" -d "$dst" -m comment --comment "$RULE_TAG" -j DROP 2>/dev/null; then
        return 0
    fi
    iptables -I "$chain" -s "$src" -d "$dst" -m comment --comment "$RULE_TAG" -j DROP
}

apply_rules() {
    need_root
    src="$(sandbox_subnet)"
    if [ -z "$src" ]; then
        echo "network $NETWORK_NAME not found; start the manager once first" >&2
        exit 1
    fi
    echo "sandbox subnet: $src"

    if iptables -C INPUT -s "$src" -m comment --comment "$RULE_TAG" -j DROP 2>/dev/null; then
        echo "  drop $src -> host (already installed)"
    else
        iptables -I INPUT -s "$src" -m comment --comment "$RULE_TAG" -j DROP
        echo "  drop $src -> host (INPUT)"
    fi

    local dst
    for dst in "${FORWARD_TARGETS[@]}"; do
        add_rule DOCKER-USER "$dst"
        echo "  drop $src -> $dst"
    done

    local host_ip
    host_ip="$(host_public_ip)"
    if [ -n "$host_ip" ]; then
        add_rule DOCKER-USER "$host_ip/32"
        echo "  drop $src -> $host_ip/32"
    fi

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
