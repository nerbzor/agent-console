#!/usr/bin/env bash
# Build and start agent-console on http://localhost:8080. Needs only Docker.
# State lives in ~/.agent-console (logins, imported agents, UI state). Optional:
#   CERE_CONFIG_DIR=~/.config/cere ./run.sh   share your terminal's `cere login` as the "default" profile
#   AGENTS_DIR=~/my-agents ./run.sh           also list the cere.agent/v1 files in that folder (read-only)
#   PORT=8081 ./run.sh                        serve on another local port
set -euo pipefail
cd "$(dirname "$0")"
data="$HOME/.agent-console"
login="${CERE_CONFIG_DIR:-$data/cere}"
mkdir -p "$data" "$login"
args=(-v "$login:/home/app/.config/cere" -v "$data:/data")
if [ -n "${AGENTS_DIR:-}" ]; then args+=(-v "$(cd "$AGENTS_DIR" && pwd):/agents:ro"); fi
docker build -q -t agent-console . >/dev/null
docker rm -f agent-console >/dev/null 2>&1 || true
docker run -d --name agent-console -p "127.0.0.1:${PORT:-8080}:8080" "${args[@]}" agent-console >/dev/null
echo "agent-console: http://localhost:${PORT:-8080}  (default login: $login)"
