#!/bin/sh
# Started as root (the default): make the data directory writable by the app user, then
# drop privileges. Started as another user (compose `user:`): run the command as is.
set -e

APP_UID=1000
APP_GID=1000
DATA_DIR="${DATA_DIR:-/data}"

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$DATA_DIR"
    find "$DATA_DIR" \( ! -user "$APP_UID" -o ! -group "$APP_GID" \) \
        -exec chown "$APP_UID:$APP_GID" {} +
    exec setpriv --reuid="$APP_UID" --regid="$APP_GID" --init-groups "$@"
fi

exec "$@"
