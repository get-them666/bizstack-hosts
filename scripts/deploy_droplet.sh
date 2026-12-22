#!/usr/bin/env bash
# Deploy this repo to the DigitalOcean droplet. The repo is the only source of truth:
# never edit /opt/bizstack/hosts by hand. Run tests first, then this script.
set -euo pipefail

HOST="${DROPLET:-root@159.203.175.39}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
STAMP="$(date -u +%Y%m%d-%H%M%S)"

echo "1/4 backing up the live app folder to /opt/bizstack/backups/hosts-$STAMP.tar.gz"
ssh -o BatchMode=yes "$HOST" "mkdir -p /opt/bizstack/backups && tar -czf /opt/bizstack/backups/hosts-$STAMP.tar.gz -C /opt/bizstack hosts"

echo "2/4 syncing $REPO to /opt/bizstack/hosts/ (secrets stay in /opt/bizstack/hosts.env)"
rsync -a --exclude .env --exclude .venv --exclude .git --exclude __pycache__ --exclude .pytest_cache \
  "$REPO/" "$HOST:/opt/bizstack/hosts/"

echo "3/4 rebuilding and restarting the hosts container"
ssh -o BatchMode=yes "$HOST" "cd /opt/bizstack && docker compose up -d --build hosts && sleep 6 && docker logs --tail 40 bizstack-hosts-1"

echo "4/4 health check"
curl -fsS https://bizstackperks.com/health && echo
echo "deployed $STAMP"


