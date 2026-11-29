#!/bin/sh
# Update Drop Sherlock on its server: the latest code, rebuilt and restarted,
# then what the previous build left behind removed, so images and build cache
# do not pile up on a disk the server's other tools share (2026-11-29; the
# same pattern as SERP Monitor's deploy.sh). Container logs are capped in
# docker-compose.yml; backups and the Errors page prune themselves.
#
#   ./deploy.sh              update, restart, clean up
#   FORCE=1 ./deploy.sh      the same while a run is in progress (it stops it)
#
# Behind Traefik, put the compose files in .env, where compose reads them —
# then plain `docker compose ...` commands use them too:
#   COMPOSE_FILE=docker-compose.yml:docker-compose.traefik.yml
set -eu
cd "$(dirname "$0")"

# On a Traefik server, a deploy without the Traefik overlay would bring Caddy
# up on host ports instead of the shared proxy network. Refuse it.
if docker network inspect traefik_proxy >/dev/null 2>&1 \
    && ! docker compose config 2>/dev/null | grep -q traefik_proxy; then
    echo "This server has Traefik, but compose isn't using docker-compose.traefik.yml." >&2
    echo "Add to .env:  COMPOSE_FILE=docker-compose.yml:docker-compose.traefik.yml" >&2
    exit 1
fi

# A rebuild restarts the API, and a restart stops a run in progress. Nothing
# to ask before the first deploy, when there is no API yet.
running=$(docker compose exec -T api python -c '
import os, sqlite3
url = os.environ.get("DATABASE_URL", "sqlite:////data/drop_sherlock.db")
db = sqlite3.connect("file:%s?mode=ro" % url.split("sqlite:///", 1)[1], uri=True)
print(db.execute("SELECT count(*) FROM runs WHERE status IN (?, ?)", ("pending", "running")).fetchone()[0])
' 2>/dev/null || echo 0)
if [ "$running" != "0" ] && [ "${FORCE:-0}" != "1" ]; then
    echo "A run is in progress ($running): a deploy now would stop it. Wait for it, or: FORCE=1 ./deploy.sh" >&2
    exit 1
fi

git pull --ff-only
docker compose up -d --build

# The images this app's earlier builds left untagged, and only this app's.
# Never `-a`: that would also take other tools' images no running container uses.
project=$(docker compose config 2>/dev/null | sed -n 's/^name: *//p' | head -n 1)
docker image prune -f --filter "label=com.docker.compose.project=${project:-drop-sherlock}"
# Build cache unused for a week. Docker keeps one cache for the whole server,
# so this trims the other tools' too: that only makes their next build slower,
# never breaks it.
docker builder prune -f --filter until=168h

docker compose ps
docker system df
