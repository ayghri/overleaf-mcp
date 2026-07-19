#!/usr/bin/env bash
# Thin dev launcher for the OverleafMCP server.
#
# In a normal (pip/uvx) install you invoke the server directly:
#   overleaf-mcp --agent-id <id>          # run one agent (stdio)
#   overleaf-mcp --list-agents            # list live agents (pid, id, project)
#
# This script just runs it from the repo checkout (so a local .env / editable
# install is used) and forwards any arguments. Identity and the live registry are
# handled by the server itself: a duplicate --agent-id is refused, and each agent
# deregisters on exit, so there is nothing to stop/restart by hand.
set -euo pipefail
cd "$(dirname "$0")" || exit 1
BIN="${OVERLEAF_MCP_BIN:-overleaf-mcp}"
exec "$BIN" "$@"
