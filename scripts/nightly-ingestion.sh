#!/usr/bin/env bash
set -euo pipefail

export PATH="/usr/local/bin:/usr/bin:/bin:${PATH:-}"

deployment_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
log_dir="${INGESTION_LOG_DIR:-$deployment_dir/logs/ingestion}"
keep_days="${INGESTION_LOG_DAYS:-14}"
compose=(docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile ingestion)

for tool in docker flock; do
    command -v "$tool" > /dev/null || { echo "falta $tool en el PATH" >&2; exit 1; }
done

mkdir -p "$log_dir"
exec 9>"$log_dir/.lock"

if ! flock -n 9; then
    echo "$(date -u +%FT%TZ) la ingesta anterior sigue en marcha; esta no se lanza" >> "$log_dir/skipped.log"
    exit 0
fi

cd "$deployment_dir"
log_file="$log_dir/$(date -u +%Y%m%dT%H%M%SZ).log"
status=0

"${compose[@]}" run --rm -T peak-ingestion > "$log_file" 2>&1 || status=$?
"${compose[@]}" stop opentopodata >> "$log_file" 2>&1 || true

echo "$(date -u +%FT%TZ) ingesta terminada con codigo $status" >> "$log_file"
find "$log_dir" -maxdepth 1 -name '2*.log' -mtime +"$keep_days" -delete

exit "$status"
