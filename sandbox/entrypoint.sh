#!/bin/sh
# Entrypoint of every sandbox container. It runs as root *inside* the container,
# which is not root on the host: the manager drops all capabilities and only
# re-adds the handful sshd needs.
set -eu

mkdir -p /run/sshd /var/log /home/sandbox/.ssh

# Fresh named volumes are owned by root; hand them to the sandbox user so that
# both `docker exec --user sandbox` and ssh sessions can actually write.
if [ ! -f /home/sandbox/.bashrc ]; then
    cp -a /etc/skel/. /home/sandbox/ 2>/dev/null || true
fi

# Belt and braces: an account still carrying the "!" lock marker in /etc/shadow
# is refused by sshd even when the key matches. Older images could end up here.
usermod -p '*' sandbox 2>/dev/null || true

if [ -n "${SANDBOX_AUTHORIZED_KEYS:-}" ]; then
    printf '%s\n' "$SANDBOX_AUTHORIZED_KEYS" > /home/sandbox/.ssh/authorized_keys
    chmod 700 /home/sandbox/.ssh
    chmod 600 /home/sandbox/.ssh/authorized_keys
fi

chown -R 1000:1000 /home/sandbox /workspace
chmod 755 /workspace 2>/dev/null || true
rm -f /run/sshd.pid

echo "sandbox ${SANDBOX_ID:-unknown} ready" >&2
exec /usr/sbin/sshd -D -e
