#!/bin/sh
# Prepare /data, seed the model directory when needed, then run the command.
set -eu

DATA=/data
SEED_DIR=/opt/osw/model-seed
SEED_KEY_FILE=/opt/osw/seed-key

fail() {
    echo "osw-entrypoint: /data is not writable for UID $(id -u). Make the host folder writable for this UID." >&2
    exit 1
}

[ -w "$DATA" ] || fail
mkdir -p "$DATA/model" "$DATA/downloads" "$DATA/work" "$DATA/state" || fail

key=$(cat "$SEED_KEY_FILE")
current=""
if [ -f "$DATA/model/.seed-version" ]; then
    current=$(cat "$DATA/model/.seed-version")
fi
if [ "$current" != "$key" ]; then
    cp -f "$SEED_DIR/__init__.py" "$SEED_DIR/entity.py" "$SEED_DIR/page_package.py" "$DATA/model/"
    printf '%s\n' "$key" > "$DATA/model/.seed-version"
fi

exec "$@"
