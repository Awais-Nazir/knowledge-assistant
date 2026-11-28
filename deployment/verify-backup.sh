#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ $# -ne 2 ]]; then
    echo "Usage: bash deployment/verify-backup.sh BACKUP.tar.age AGE_IDENTITY_FILE" >&2
    exit 2
fi
command -v age >/dev/null
staging=$(mktemp -d)
container="folio-restore-${staging##*.}"
restore_id=""
cleanup() {
    if [[ -n $restore_id ]]; then
        docker rm -f -v "$restore_id" >/dev/null
    fi
    rm -f -- "$staging/database.dump" "$staging/uploads.tar"
    rmdir -- "$staging"
}
trap cleanup EXIT

age -d -i "$2" "$1" | tar -C "$staging" -xf - database.dump uploads.tar
restore_id=$(docker run -d --network none --name "$container" \
    -e POSTGRES_HOST_AUTH_METHOD=trust pgvector/pgvector:pg16)
ready=false
for ((attempt = 0; attempt < 30; attempt++)); do
    if docker exec "$restore_id" pg_isready -h 127.0.0.1 -U postgres -q; then
        ready=true
        break
    fi
    sleep 2
done
if [[ $ready != true ]]; then
    echo "The isolated restore database did not become ready." >&2
    exit 1
fi
docker exec "$restore_id" createdb -U postgres folio_restore
docker exec -i "$restore_id" pg_restore -U postgres -d folio_restore \
    --exit-on-error --no-owner --no-privileges < "$staging/database.dump"
docker exec "$restore_id" psql -X -U postgres -d folio_restore -v ON_ERROR_STOP=1 -c \
    'SELECT version_num FROM alembic_version; SELECT count(*) AS documents FROM documents;'

docker exec "$restore_id" psql -X -U postgres -d folio_restore -v ON_ERROR_STOP=1 -At \
    -c 'SELECT storage_path FROM documents' | python3 -c '
import posixpath
import sys
import tarfile

with tarfile.open(sys.argv[1]) as archive:
    files = {posixpath.normpath(member.name) for member in archive if member.isfile()}
expected = {line.rstrip("\n") for line in sys.stdin}
missing = expected - files
if missing:
    raise SystemExit(f"Restore verification failed: {len(missing)} document files are missing.")
print(f"Restored PostgreSQL and verified all {len(expected)} referenced uploads.")
' "$staging/uploads.tar"
