#!/usr/bin/env bash
set -euo pipefail
umask 077
export LC_ALL=C

prune_options=()
case ${1:-} in
    "") ;;
    --dry-run-retention) prune_options+=(--dry-run) ;;
    *) echo "Usage: bash deployment/nightly-backup.sh [--dry-run-retention]" >&2; exit 2 ;;
esac
if [[ $# -gt 1 || ${FOLIO_BACKUP_AGE_RECIPIENT:-} != age1* ]]; then
    echo "Set FOLIO_BACKUP_AGE_RECIPIENT to your public age1 key." >&2
    exit 2
fi

for program in age docker flock rclone; do
    command -v "$program" >/dev/null || { echo "Missing command: $program" >&2; exit 1; }
done
heartbeat=${FOLIO_BACKUP_HEARTBEAT_URL:-}
if [[ -n $heartbeat ]]; then
    if [[ $heartbeat != https://* ]] || ! command -v curl >/dev/null; then
        echo "Backup heartbeat requires curl and an HTTPS URL." >&2
        exit 2
    fi
fi

state_dir="${FOLIO_BACKUP_STATE_DIR:-$HOME/.local/state/folio-backup}"
destination="folio-drive:Folio Nightly Backups"
backup_script="$(dirname -- "${BASH_SOURCE[0]}")/backup.sh"
mkdir -p -- "$state_dir"
exec 9>"$state_dir/backup.lock"
flock -n 9 || { echo "A Folio backup is already running." >&2; exit 1; }

# Check Cloud access before interrupting production chat.
age -r "$FOLIO_BACKUP_AGE_RECIPIENT" < /dev/null > /dev/null
rclone lsf "$destination" --max-depth 1 >/dev/null
app_id=$(docker inspect --format '{{if .State.Running}}{{.Id}}{{end}}' ka_app)
worker_id=$(docker inspect --format '{{if .State.Running}}{{.Id}}{{end}}' ka_worker)
if [[ -z $app_id || -z $worker_id ]]; then
    echo "Both production writers must be running before a nightly backup." >&2
    exit 1
fi

work_dir=$(mktemp -d -- "$state_dir/working.XXXXXXXX")
archive=""
restart_needed=false
cleanup() {
    local status=$?
    if [[ $restart_needed == true ]]; then
        docker start "$app_id" "$worker_id" >/dev/null || status=1
    fi
    if [[ -n $archive ]]; then
        rm -f -- "$archive" || status=1
    fi
    rmdir -- "$work_dir" || status=1
    exit "$status"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

restart_needed=true
docker stop -t 90 "$app_id" "$worker_id" >/dev/null
archive=$(FOLIO_BACKUP_APP_CONTAINER="$app_id" bash "$backup_script" \
    "$work_dir" "$FOLIO_BACKUP_AGE_RECIPIENT")
docker start "$app_id" "$worker_id" >/dev/null
restart_needed=false

archive_name=${archive##*/}
name="folio-nightly-${archive_name#folio-}"
mv -- "$archive" "$work_dir/$name"
archive="$work_dir/$name"
rclone copyto "$archive" "$destination/$name" --immutable
rclone check "$work_dir" "$destination" --one-way --include "/$name" --max-depth 1
echo "Verified Drive backup $name."

# Only prune the job's own files after checking the new off-VM copy.
remote_files=$(rclone lsf "$destination" --max-depth 1 --files-only | sort -r)
if ! grep -Fxq -- "$name" <<< "$remote_files"; then
    echo "The verified backup was absent from the retention listing." >&2
    exit 1
fi
cutoff=$(date -u -d '7 days ago' +%Y%m%dT%H%M%SZ)
retained=1
while IFS= read -r file; do
    [[ $file != "$name" && $file =~ ^folio-nightly-([0-9]{8}T[0-9]{6}Z)-[a-zA-Z0-9]+\.tar\.age$ ]] || continue
    if [[ ${BASH_REMATCH[1]} < $cutoff ]] || (( retained >= 7 )); then
        rclone deletefile "$destination/$file" --drive-use-trash=false "${prune_options[@]}"
    else
        retained=$((retained + 1))
    fi
done <<< "$remote_files"

if [[ -n $heartbeat && $# -eq 0 ]]; then
    if ! curl --proto '=https' --fail --silent --max-time 15 --output /dev/null -- "$heartbeat"; then
        echo "The backup completed, but its monitoring heartbeat failed." >&2
        exit 1
    fi
fi
