#!/bin/bash
# Starts slider-agent's MCP server over stdio, for Claude Desktop (Phase 7).
# Claude Desktop config: {"mcpServers": {"slider-agent": {"command": "/abs/path/scripts/mcp-server.sh"}}}
#
# stdout is the MCP protocol: nothing here may print to it. No login shell either (a profile
# that echoes would corrupt the stream), so PATH is set here: GUI apps don't get your shell's.
set -euo pipefail

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
cd "$(dirname "$0")/.."

# Secrets come from the repo's env file, never from the client config. Not echoed.
set -a
# shellcheck disable=SC1091
source ./.env
set +a

exec uv run --quiet python mcp_server.py
