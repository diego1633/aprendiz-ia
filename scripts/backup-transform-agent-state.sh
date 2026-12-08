#!/bin/sh
set -eu

DESTINATION="${1:-}"
if [ -z "$DESTINATION" ]; then
  echo "usage: $0 /absolute/backup/directory" >&2
  exit 2
fi

mkdir -p "$DESTINATION"
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
ARCHIVE="/tmp/transform-agent-$STAMP.tar.gz"
docker exec aprendiz-ia-transform-agent-1 \
  tar -czf "$ARCHIVE" -C /tmp/transform-agent .
docker cp "aprendiz-ia-transform-agent-1:$ARCHIVE" "$DESTINATION/transform-agent-$STAMP.tar.gz"
docker exec aprendiz-ia-transform-agent-1 rm -f "$ARCHIVE"
