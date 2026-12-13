#!/usr/bin/env bash
# Build the frontend, upload it, restart the service and purge Cloudflare's
# cached HTML. Run it from a terminal: the restart asks for the sudo password.
#
# Usage: scripts/deploy_frontend.sh [--no-build]
#
# The target comes from the environment or the repo's .env (gitignored), so the
# origin's hostname stays out of the repo:
#   DEPLOY_HOST=user@origin-host
#   DEPLOY_SSH_KEY=/path/to/private/key
#   DEPLOY_REMOTE_BUILD=/path/to/frontend/build   (on the server)
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SITE="https://kissaten.app"
KEEP_OLD_CHUNKS_DAYS=30

# Value of $1 from the environment, else from $REPO/.env (read, not sourced).
env_value() {
	local name="$1"
	if [[ -n "${!name:-}" ]]; then
		printf '%s' "${!name}"
	elif [[ -f "$REPO/.env" ]]; then
		grep -E "^${name}=" "$REPO/.env" | head -1 | cut -d= -f2- | tr -d "\"'\r"
	fi
}

HOST="$(env_value DEPLOY_HOST)"
SSH_KEY="$(env_value DEPLOY_SSH_KEY)"
SSH_KEY="${SSH_KEY/#\~/$HOME}"
REMOTE_BUILD="$(env_value DEPLOY_REMOTE_BUILD)"
REMOTE_BUILD="${REMOTE_BUILD%/}"

missing=()
[[ -n "$HOST" ]] || missing+=(DEPLOY_HOST)
[[ -n "$SSH_KEY" ]] || missing+=(DEPLOY_SSH_KEY)
[[ -n "$REMOTE_BUILD" ]] || missing+=(DEPLOY_REMOTE_BUILD)
if ((${#missing[@]})); then
	echo "deploy: set ${missing[*]} in the environment or $REPO/.env" >&2
	exit 1
fi

cd "$REPO/frontend"
export PATH="$HOME/.bun/bin:$PATH"

# Build into a separate SvelteKit output dir: rebuilding the default
# .svelte-kit regenerates the route manifest under a running dev server, which
# then hydrates pages with the wrong route's code until it is restarted.
if [[ "${1:-}" != "--no-build" ]]; then
	SVELTEKIT_OUT_DIR=.svelte-kit-test bun run build
fi

entry="$(ls build/client/_app/immutable/entry/ | grep -E '^app\.[A-Za-z0-9_-]+\.js$' | head -1)"
if [[ -z "$entry" ]]; then
	echo "deploy: no entry chunk in build/; build first" >&2
	exit 1
fi
echo "deploy: new entry chunk $entry"

# --delete clears stale files, except old hashed client chunks (protect rule):
# HTML cached at the edge or open in someone's browser still loads them, and
# deleting them leaves those pages without JavaScript until they reload.
rsync -mavz --delete \
	--filter="P /client/_app/immutable/***" \
	--include="*/" \
	-e "ssh -i $SSH_KEY" --progress \
	build/ "$HOST:$REMOTE_BUILD/"

# Drop kept chunks once no cached page can still reference them. Files in the
# current build were just written, so their mtimes are fresh.
ssh -i "$SSH_KEY" "$HOST" \
	"find '$REMOTE_BUILD/client/_app/immutable' -type f -mtime +$KEEP_OLD_CHUNKS_DAYS -delete"

ssh -t -i "$SSH_KEY" "$HOST" sudo systemctl restart kissaten-frontend

# Purge only once the new process serves the new build: purging earlier lets
# the edge re-cache HTML from the old process.
echo -n "deploy: waiting for $SITE to serve $entry"
for _ in $(seq 1 60); do
	if curl -fsS "$SITE/" 2>/dev/null | grep -q "entry/$entry"; then
		echo " ok"
		"$REPO/scripts/cf_purge.sh"
		exit 0
	fi
	echo -n "."
	sleep 2
done
echo
echo "deploy: $SITE still not serving $entry after 2 minutes; cache not purged" >&2
exit 1
