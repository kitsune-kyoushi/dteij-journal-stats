#!/usr/bin/env bash
# LJMU server option: run fetch_stats.py from cron and publish into a web folder.
#
# Crontab entry for the service user (05:17 every day):
#   17 5 * * *  /opt/dteij-stats/cron/run_stats.sh >> /var/log/dteij-stats.log 2>&1
#
# The token lives in a root-owned env file readable only by the service user:
#   /etc/dteij-stats.env   (chmod 600)
#     OJS_BASE_URL=https://openjournals.ljmu.ac.uk/DesignTechnologyEducation
#     OJS_API_TOKEN=...
#     PUBLISH_DIR=/var/www/html/dteij-stats
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="${ENV_FILE:-/etc/dteij-stats.env}"

set -a; . "$ENV_FILE"; set +a
: "${PUBLISH_DIR:?PUBLISH_DIR must be set in $ENV_FILE}"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# Build into a temp folder; publish only if the run succeeded, so a failed
# run leaves yesterday's stats.json in place.
python3 "$APP_DIR/fetch_stats.py" --out "$WORK/stats.json" --snippet "$WORK/stats-snippet.html"

install -d "$PUBLISH_DIR" "$PUBLISH_DIR/archive"
sed 's/data-preview="on"/data-preview="off"/' "$APP_DIR/stats-page.html" > "$PUBLISH_DIR/index.html"
chmod 644 "$PUBLISH_DIR/index.html"
install -m 644 "$WORK/stats-snippet.html"  "$PUBLISH_DIR/stats-snippet.html"
install -m 644 "$WORK/stats.json"          "$PUBLISH_DIR/stats.json.new"
mv -f "$PUBLISH_DIR/stats.json.new" "$PUBLISH_DIR/stats.json"
MONTH=$(python3 -c "import json;print(json.load(open('$WORK/stats.json'))['period']['last_complete_month'])")
cp -f "$PUBLISH_DIR/stats.json" "$PUBLISH_DIR/archive/stats-to-$MONTH.json"

echo "$(date -u +%FT%TZ) stats published to $PUBLISH_DIR"
