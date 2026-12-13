#!/usr/bin/env bash
# Purge kissaten.app pages from Cloudflare's edge cache.
#
# HTML responses carry `Cache-Tag: html` (frontend/src/hooks.server.ts), so the
# default purge clears every cached page, query strings included, and leaves
# cached images and /cdn-cgi/image resizes alone.
#
# Usage:
#   scripts/cf_purge.sh                                          # tag "html"
#   scripts/cf_purge.sh '{"prefixes":["kissaten.app/search"]}'   # any purge body
#
# Token: CF_CLOUD_PURGE_TOKEN from the environment or the repo's .env
# (Zone > Cache Purge > Purge permission on kissaten.app).
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ZONE_ID="${CF_ZONE_ID:-c397dcd5596ef661488355321503f8e2}" # kissaten.app

token="${CF_CLOUD_PURGE_TOKEN:-}"
if [[ -z "$token" && -f "$REPO/.env" ]]; then
	token="$(grep -E '^CF_CLOUD_PURGE_TOKEN=' "$REPO/.env" | head -1 | cut -d= -f2- | tr -d "\"' \r")"
fi
if [[ -z "$token" ]]; then
	echo "cf_purge: CF_CLOUD_PURGE_TOKEN not set (environment or $REPO/.env)" >&2
	exit 1
fi

if [[ $# -gt 0 ]]; then
	payload="$1"
else
	payload='{"tags":["html"]}'
fi

response="$(curl -sS -X POST "https://api.cloudflare.com/client/v4/zones/$ZONE_ID/purge_cache" \
	-H "Authorization: Bearer $token" \
	-H "Content-Type: application/json" \
	--data "$payload")"

if python3 -c 'import json, sys; sys.exit(0 if json.loads(sys.argv[1]).get("success") else 1)' "$response"; then
	echo "cf_purge: purged $payload"
else
	echo "cf_purge: purge failed for $payload: $response" >&2
	exit 1
fi
