#!/bin/bash
# `docker exec ModelHub model-hub reset-password`: runs the command line as the app's own user (PUID:PGID), so the
# database and its -wal/-shm files never end up owned by root.
set -e
cd /srv
if [ "$(id -u)" = "0" ]; then
    exec gosu "${PUID:-99}:${PGID:-100}" python -m app "$@"
fi
exec python -m app "$@"
