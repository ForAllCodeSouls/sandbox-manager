FROM debian:12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

# Template images are the same runtime with a preinstalled toolchain, so a
# sandbox can start working instead of running apt/pip on first use.
ARG EXTRA_APT=""
ARG EXTRA_PIP=""
ARG EXTRA_NPM=""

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
        iptables \
        iproute2 \
    && rm -rf /var/lib/apt/lists/*

# Optional extras baked in for the template variants (kept off the base image).
RUN if [ -n "$EXTRA_APT" ]; then \
        apt-get update && apt-get install -y --no-install-recommends $EXTRA_APT \
        && rm -rf /var/lib/apt/lists/*; \
    fi

RUN if [ -n "$EXTRA_PIP" ]; then \
        pip3 install --break-system-packages --no-cache-dir $EXTRA_PIP; \
    fi

RUN if [ -n "$EXTRA_NPM" ]; then \
        npm install -g --no-fund $EXTRA_NPM; \
    fi

# useradd leaves the account locked ("!" in /etc/shadow) and sshd refuses
# publickey logins for locked accounts ("User sandbox not allowed because
# account is locked"), whether or not UsePAM is on. "*" means "no password
# ever": it unlocks the account without enabling password auth.
RUN useradd -m -u 1000 -s /bin/bash -c "ephemeral sandbox user" sandbox \
    && usermod -p '*' sandbox \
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
