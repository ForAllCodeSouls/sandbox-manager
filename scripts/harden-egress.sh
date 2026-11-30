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
# Three places matter, for different reasons:
#   filter INPUT   - everything the sandbox sends to an address the host owns
#                    (public IP, docker bridge IP -> manager :55221, host sshd).
#                    Blanket drop by source subnet is enough.
#   filter DOCKER-USER - forwarded traffic: other containers, the LAN, VPNs and
#                    the metadata services (169.254/16, 100.100.100.200).
#   raw PREROUTING + mangle PREROUTING - the same destinations, before conntrack
#                    and before NAT rewrites the packet. This is the layer that
#                    actually stops a published port: Docker's nat DOCKER chain
#                    DNATs <host-ip>:55221 to the manager container and the reply
#                    leaves with the bridge gateway as source, so by the time the
#                    packet reaches filter it no longer looks like it came from
#                    the sandbox subnet.
#
# Rules do not survive a reboot unless you install iptables-persistent
# (`netfilter-persistent save`) or re-run `apply` from a systemd unit. With
# SANDBOX_HARDEN_EGRESS=true the manager re-applies them on every create.

set -euo pipefail

NETWORK_NAME="${SANDBOX_NETWORK:-sandbox-net}"
RULE_TAG="sandbox-egress"
FILTER_CHAINS=(INPUT DOCKER-USER)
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

# The binary that talks to the table the engine actually uses. Docker on
# modern distros runs nft; legacy images still have the other one.
ipt() {
    iptables -w 3 "$@"
}

add_rule() {
    local table="$1" chain="$2" dst="$3"
    local args=(-t "$table" -s "$src" -d "$dst" -m comment --comment "$RULE_TAG" -j DROP)
    if ipt -C "$chain" "${args[@]}" 2>/dev/null; then
        return 0
    fi
    ipt -I "$chain" "${args[@]}"
}

apply_rules() {
    need_root
    src="$(sandbox_subnet)"
    if [ -z "$src" ]; then
        echo "network $NETWORK_NAME not found; start the manager once first" >&2
        exit 1
    fi
    echo "sandbox subnet: $src"

    local args=(-s "$src" -m comment --comment "$RULE_TAG" -j DROP)
    if ipt -C INPUT "${args[@]}" 2>/dev/null; then
        echo "  drop $src -> host (already installed)"
    else
        ipt -I INPUT "${args[@]}"
        echo "  drop $src -> host (filter INPUT)"
    fi

    local table chain dst
    for dst in "${FORWARD_TARGETS[@]}"; do
        add_rule filter DOCKER-USER "$dst"
        add_rule raw PREROUTING "$dst"
        add_rule mangle PREROUTING "$dst"
        echo "  drop $src -> $dst"
    done

    local host_ip
    host_ip="$(host_public_ip)"
    if [ -n "$host_ip" ]; then
        add_rule filter DOCKER-USER "$host_ip/32"
        add_rule raw PREROUTING "$host_ip/32"
        add_rule mangle PREROUTING "$host_ip/32"
        echo "  drop $src -> $host_ip/32"
    fi

    echo "done. verify with: $0 show"
}

show_rules() {
    need_root
    local chain
    for chain in "${FILTER_CHAINS[@]}"; do
        echo "[filter:$chain]"
        iptables -w 3 -S "$chain" | grep -F -- "$RULE_TAG" || echo "  no rules installed"
    done
    local table
    for table in raw mangle; do
        echo "[$table:PREROUTING]"
        iptables -w 3 -t "$table" -S PREROUTING | grep -F -- "$RULE_TAG" || echo "  no rules installed"
    done
}

remove_rules() {
    need_root
    local chain line
    for chain in "${FILTER_CHAINS[@]}"; do
        while iptables -w 3 -S "$chain" | grep -F -- "$RULE_TAG" >/dev/null 2>&1; do
            line="$(iptables -w 3 -S "$chain" | grep -F -- "$RULE_TAG" | head -n1)"
            eval "iptables -w 3 ${line/-A /-D }" || break
        done
    done
    local table
    for table in raw mangle; do
        while iptables -w 3 -t "$table" -S PREROUTING | grep -F -- "$RULE_TAG" >/dev/null 2>&1; do
            line="$(iptables -w 3 -t "$table" -S PREROUTING | grep -F -- "$RULE_TAG" | head -n1)"
            eval "iptables -w 3 -t $table ${line/-A /-D }" || break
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
