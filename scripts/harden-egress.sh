#!/usr/bin/env bash
# Optional but recommended: stop sandbox containers from reaching the host's
# private network / the default docker bridge while still allowing the public
# internet (so pip/npm/git keep working).
#
# Run on the HOST (not inside a container), as root:
#   sudo ./scripts/harden-egress.sh apply
#   sudo ./scripts/harden-egress.sh show
#   sudo ./scripts/harden-egress.sh remove
#
# Rules live in the DOCKER-USER chain, which Docker never flushes.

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

host_subnets() {
    # every network the host routes to, minus the public internet
    ip -4 route show scope link \
        | awk '{print $1}' \
        | grep -Ev '^(0\.0\.0\.0|[0-9.]+\.[0-9]+\.0\.0/16$)' || true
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

    # 1. block the docker default bridge (172.17.0.0/16) and its gateway
    iptables -I DOCKER-USER -s "$src" -d 172.17.0.0/16 -m comment --comment "$RULE_TAG" -j DROP
    # 2. block every locally routed (private) network
    for dst in $(host_subnets); do
        case "$dst" in
            172.17.0.0/16) continue ;;
        esac
        iptables -I DOCKER-USER -s "$src" -d "$dst" -m comment --comment "$RULE_TAG" -j DROP
    done
    echo "done. verify with: $0 show"
}

show_rules() {
    need_root
    iptables -S DOCKER-USER | grep -F -- "$RULE_TAG" || echo "no rules installed"
}

remove_rules() {
    need_root
    while iptables -S DOCKER-USER | grep -F -- "$RULE_TAG" >/dev/null 2>&1; do
        local line
        line="$(iptables -S DOCKER-USER | grep -F -- "$RULE_TAG" | head -n1)"
        # turn "-A DOCKER-USER ..." into "-D DOCKER-USER ..."
        eval "iptables ${line/-A /-D }" || break
    done
    echo "rules removed"
}

case "${1:-}" in
    apply) apply_rules ;;
    show) show_rules ;;
    remove) remove_rules ;;
    *) echo "usage: $0 {apply|show|remove}" >&2; exit 1 ;;
esac
