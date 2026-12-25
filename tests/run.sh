#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
id=$(docker run -d --rm --platform linux/amd64 --label coda.test=disposable \
  --read-only --tmpfs /data:uid=10001,gid=10001,mode=0700 --tmpfs /tmp \
  -e CODA_ORIGIN=http://127.0.0.1:28779 -e TZ=Asia/Shanghai \
  -p 127.0.0.1:28779:18779 "${1:?pass the test image name}")
trap 'docker stop -t 2 "$id" >/dev/null' EXIT
for i in $(seq 1 30); do
  if docker exec "$id" python deploy/health.py >/dev/null 2>&1; then break; fi
  sleep 1
done
docker exec "$id" python deploy/health.py
node tests/browser.cjs "$id"
