#!/bin/sh
# Prepare /data, seed the model directory when needed, then run the command.
set -eu

DATA=/data
SEED_DIR=/opt/osw/model-seed
SEED_KEY_FILE=/opt/osw/seed-key

fail() {
    echo "osw-entrypoint: /data is not writable for UID $(id -u). Make the host folder writable for this UID, or run the container as the folder owner (Compose user:, docker run --user)." >&2
    exit 1
}

[ -w "$DATA" ] || fail
mkdir -p "$DATA/model" "$DATA/downloads" "$DATA/files" "$DATA/work" "$DATA/state" || fail

key=$(cat "$SEED_KEY_FILE")
current=""
if [ -f "$DATA/model/.seed-version" ]; then
    current=$(cat "$DATA/model/.seed-version")
fi
missing=0
for f in __init__.py entity.py page_package.py; do
    [ -f "$DATA/model/$f" ] || missing=1
done
if [ "$current" != "$key" ] || [ "$missing" = 1 ]; then
    cp -f "$SEED_DIR/__init__.py" "$SEED_DIR/entity.py" "$SEED_DIR/page_package.py" "$DATA/model/"
    printf '%s\n' "$key" > "$DATA/model/.seed-version"
fi

exec "$@"
