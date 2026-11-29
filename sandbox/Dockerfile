FROM debian:12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

RUN apt-get update && apt-get install -y --no-install-recommends \
        openssh-server \
        ca-certificates \
        curl \
        wget \
        git \
        python3 \
        python3-pip \
        python3-venv \
        nodejs \
        npm \
        build-essential \
        pkg-config \
        libssl-dev \
        vim-tiny \
        nano \
        less \
        jq \
        ripgrep \
        rsync \
        unzip \
        zip \
        tar \
        procps \
        tzdata \
        sqlite3 \
        ncdu \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 1000 -s /bin/bash -c "ephemeral sandbox user" sandbox \
    && mkdir -p /home/sandbox/.ssh /home/sandbox/.cache /workspace /etc/ssh/keys /run/sshd /var/log \
    && touch /home/sandbox/.cache/.keep \
    && ssh-keygen -q -t ed25519 -N '' -C "sandbox-host" -f /etc/ssh/keys/ssh_host_ed25519_key \
    && chmod 600 /etc/ssh/keys/ssh_host_ed25519_key \
    && chmod 644 /etc/ssh/keys/ssh_host_ed25519_key.pub \
    && chown -R 1000:1000 /home/sandbox /workspace

COPY sshd_config /etc/ssh/sshd_config
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh

# Everything below only communicates over the exposed sshd port.
WORKDIR /workspace
EXPOSE 2222

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD bash -c '</dev/tcp/127.0.0.1/2222'

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
