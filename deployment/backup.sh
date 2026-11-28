#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ $# -ne 2 || $2 != age1* ]]; then
    echo "Usage: bash deployment/backup.sh OUTPUT_DIR AGE_PUBLIC_RECIPIENT" >&2
    exit 2
fi
command -v age >/dev/null
mkdir -p -- "$1"
staging=$(mktemp -d)
stamp="$(date -u +%Y%m%dT%H%M%SZ)-${staging##*.}"
archive="$1/folio-$stamp.tar.age"
partial="$archive.partial"
trap 'rm -f -- "$staging/database.dump" "$staging/uploads.tar" "$partial"; rmdir -- "$staging"' EXIT

# Using the installed nginx image avoids pulling another image during backup.
app_container=${FOLIO_BACKUP_APP_CONTAINER:-ka_app}
postgres_container=${FOLIO_BACKUP_POSTGRES_CONTAINER:-ka_postgres}
nginx_container=${FOLIO_BACKUP_NGINX_CONTAINER:-ka_nginx}
archive_image=$(docker inspect --format '{{.Image}}' "$nginx_container")
upload_mount=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/app/uploads"}}{{.Name}}{{end}}{{end}}' "$app_container")
if [[ -z $upload_mount ]]; then
    echo "The existing app has no named /app/uploads volume." >&2
    exit 1
fi
docker exec "$postgres_container" pg_dump --username=postgres --dbname=knowledge_assistant \
    --format=custom --no-owner --no-privileges > "$staging/database.dump"
docker run --rm --network none --user 0 --volumes-from "$app_container:ro" \
    --entrypoint tar "$archive_image" -C /app/uploads -cf - . > "$staging/uploads.tar"
test -s "$staging/database.dump"
tar -tf "$staging/uploads.tar" >/dev/null
tar -C "$staging" -cf - database.dump uploads.tar | age -r "$2" -o "$partial"
mv -- "$partial" "$archive"
printf '%s\n' "$archive"
