#!/bin/bash
set -eu
cd "$(dirname "$0")"
docker info >/dev/null || { echo '请先启动 Docker Desktop'; exit 1; }
docker compose up -d --build --wait --wait-timeout 120
open "$(docker compose exec -T coda printenv CODA_ORIGIN)"
docker compose exec coda python deploy/service.py setup
