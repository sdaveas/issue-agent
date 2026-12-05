FROM node:22-bookworm

ARG OPENCODE_VERSION=2.4.1
ARG TARGETARCH=amd64

RUN apt-get update \
 && apt-get install -y --no-install-recommends git python3 gh ca-certificates ripgrep curl \
 && rm -rf /var/lib/apt/lists/* \
 && case "$TARGETARCH" in amd64) a=x64 ;; arm64) a=arm64 ;; *) a=x64 ;; esac \
 && curl -fsSL "https://github.com/sst/opencode/releases/download/v${OPENCODE_VERSION}/opencode-linux-${a}.tar.gz" \
    | tar -xz -C /usr/local/bin \
 && opencode --version \
 && useradd -m -u 1001 agent

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm install --no-audit --no-fund \
 && ./node_modules/.bin/playwright install --with-deps chromium \
 && chmod -R a+rX /opt/ms-playwright

RUN git config --system --add safe.directory '*' \
 && git config --system user.name 'issue-agent' \
 && git config --system user.email 'agent@localhost'

COPY agent.py brief.md preview.mjs ./
COPY xdg/ /app/xdg/

ENV IA_CONFIG=/app/config.json \
    IA_DATA=/data \
    IA_XDG=/app/xdg \
    IA_XDG_DATA=/data/opencode-data \
    IA_AGENT_HOME=/home/agent

ENTRYPOINT ["python3", "/app/agent.py"]
CMD ["--loop"]
