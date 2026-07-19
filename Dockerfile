# OverleafMCP — runtime container for the stdio MCP server.
#
# Login is NOT performed in the container: it needs a headed browser (Overleaf's
# captcha). Run `overleaf-mcp-login` once on a machine with a display, then mount
# the resulting session file in read-only. The server never imports Playwright,
# which is only an optional `login` extra — so `pip install .` below pulls no
# browser stack at all and this image stays lean.
#
# Build:  docker build -t overleaf-mcp .
# Run  :  see the "Run in Docker" section of the README.
FROM python:3.12-slim

WORKDIR /app

# Only what the build backend needs — deps are pure/manylinux wheels (no apt).
COPY pyproject.toml README.md LICENSE ./
COPY overleaf_mcp ./overleaf_mcp
RUN pip install --no-cache-dir . && rm -rf /root/.cache/pip

# Config + session come from read-only mounts; runtime state is ephemeral per run
# (the agent registry / last-selected project don't need to persist across runs).
ENV OVERLEAF_CONFIG_DIR=/config \
    OVERLEAF_STORAGE_STATE=/session/storage_state.json \
    OVERLEAF_STATE_DIR=/tmp/overleaf-mcp \
    PYTHONUNBUFFERED=1

# stdio server: arguments after the image name are passed to overleaf-mcp, e.g.
#   docker run -i --rm ... overleaf-mcp --agent-id writer
ENTRYPOINT ["overleaf-mcp"]
