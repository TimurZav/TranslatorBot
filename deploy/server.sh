#!/bin/bash
# Called only by the release pipeline. Keep containers on the old version until preflight.
set -euo pipefail
: "${RELEASE:?}"
compose() { docker compose --project-name translatorbot "$@"; }
compose config -q
compose build api
compose up -d --wait db
compose run --rm --no-deps api python configure.py schema
compose run --rm --no-deps api python configure.py preflight
compose up -d --no-deps --wait api
previous=$(compose run --rm --no-deps -T api python configure.py cutover)
if ! compose up -d --no-deps --wait --wait-timeout 110 poller; then
    if [ "$previous" = webhook ]; then
        compose stop poller
        compose run --rm --no-deps api python configure.py webhook
    fi
    exit 1
fi
compose ps --format '{{.Service}} {{.Health}}'
ln -sfn "$PWD" /opt/translatorbot/current
