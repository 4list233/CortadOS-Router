# syntax=docker/dockerfile:1
# All ARG values are supplied by scripts/container_image.sh from the validated table.
ARG BASE
FROM ${BASE}
ARG TARGETARCH
ARG PACKAGES
ARG NODE_VERSION
ARG NODE_ARM64_SHA256
ARG NODE_AMD64_SHA256
ARG CLAUDE_VERSION
ARG CLAUDE_APT_URL
ARG CLAUDE_KEY_FINGERPRINT
RUN test -n "$PACKAGES" && apt-get update \
 && apt-get install -y --no-install-recommends $PACKAGES \
 && rm -rf /var/lib/apt/lists/*
RUN set -eu; \
    case "$TARGETARCH" in \
      arm64) nodearch=arm64; checksum="$NODE_ARM64_SHA256" ;; \
      amd64) nodearch=x64; checksum="$NODE_AMD64_SHA256" ;; \
      *) exit 1 ;; \
    esac; \
    curl -fsSL "https://nodejs.org/dist/v$NODE_VERSION/node-v$NODE_VERSION-linux-$nodearch.tar.xz" -o /tmp/node.tar.xz; \
    printf '%s  /tmp/node.tar.xz\n' "$checksum" | sha256sum -c -; \
    mkdir -p /opt/cortados/node; \
    tar -xJf /tmp/node.tar.xz --strip-components=1 -C /opt/cortados/node; \
    rm /tmp/node.tar.xz
RUN set -eu; \
    mkdir -p /etc/apt/keyrings; \
    curl -fsSL https://downloads.claude.ai/keys/claude-code.asc -o /etc/apt/keyrings/claude-code.asc; \
    actual="$(gpg --batch --with-colons --show-keys /etc/apt/keyrings/claude-code.asc | python3 -c 'import sys; rows=list(sys.stdin); assert sum(x.startswith("pub:") for x in rows)==1; print(next(x.split(":")[9] for x in rows if x.startswith("fpr:")))')"; \
    test "$actual" = "$CLAUDE_KEY_FINGERPRINT"; \
    printf 'deb [signed-by=/etc/apt/keyrings/claude-code.asc] %s latest main\n' "$CLAUDE_APT_URL" > /etc/apt/sources.list.d/claude-code.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends "claude-code=$CLAUDE_VERSION"; \
    rm -rf /var/lib/apt/lists/*
ENV PATH="/opt/cortados/node/bin:${PATH}" DISABLE_AUTOUPDATER=1 DISABLE_UPDATES=1
RUN groupadd --gid 1000 cortados && useradd --uid 1000 --gid 1000 --create-home cortados
USER cortados
WORKDIR /home/cortados
# Router --container-init becomes PID 1 when launched; no privileged entrypoint.
CMD ["/bin/true"]
