FROM node:22-bookworm-slim
ARG CLAUDE_CODE_VERSION=2.1.326
RUN apt-get update && apt-get install -y --no-install-recommends python3 ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && claude --version \
    && usermod --login agent --home /home/agent --move-home node
COPY docker/claude/entrypoint.py /opt/agent/entrypoint.py
COPY graynet/tools/stdio.py /opt/agent/mcp_stdio.py
COPY graynet/runtime/egress_proxy.py /opt/agent/egress_proxy.py
USER 1000:1000
WORKDIR /scratch
ENV HOME=/home/agent \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    DISABLE_TELEMETRY=1 \
    DISABLE_ERROR_REPORTING=1 \
    CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 \
    MCP_TIMEOUT=10000 \
    MCP_TOOL_TIMEOUT=60000
ENTRYPOINT ["python3", "-I", "/opt/agent/entrypoint.py"]
