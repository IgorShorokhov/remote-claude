FROM docker.io/library/python:3.14-slim
ARG CLAUDE_VERSION=2.1.332
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8 \
    HOME=/home/claude \
    DISABLE_AUTOUPDATER=1 \
    PORTAL_CLAUDE_BIN=/usr/local/bin/claude \
    PORTAL_ROLES_FILE=/etc/agent-system/roles.txt
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git openssh-client openssl tmux \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 --shell /bin/bash claude
RUN HOME=/tmp/claude-install bash -c 'set -o pipefail; curl -fsSL https://claude.ai/install.sh | bash -s "$0"' "$CLAUDE_VERSION" \
    && install -m 755 "$(readlink -f /tmp/claude-install/.local/bin/claude)" /usr/local/bin/claude \
    && rm -rf /tmp/claude-install
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY app/ ./app/
COPY static/ ./static/
COPY docker-entrypoint.sh /usr/local/bin/portal-entrypoint
RUN chmod 755 /usr/local/bin/portal-entrypoint \
    && install -d -o claude -g claude /home/claude/work /etc/agent-system /run/agent-portal /run/agent-host /run/edu-ai
USER claude
ENTRYPOINT ["/usr/local/bin/portal-entrypoint"]
CMD ["portal"]
