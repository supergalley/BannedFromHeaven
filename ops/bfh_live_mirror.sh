#!/usr/bin/env bash
# Install on online: as /home/supergalley/bin/bfh_live_mirror.sh.
# One-way authority is online -> x4 while the VPS is primary.
set -euo pipefail

source_dir="${BFH_SOURCE_DIR:-/home/supergalley/docker/BannedFromHeaven}"
remote_host="${BFH_MIRROR_HOST:-x4}"
remote_dir="${BFH_MIRROR_DIR:-/home/supergalley/docker/BannedFromHeavenFailover}"
lock_file="${BFH_MIRROR_LOCK:-/tmp/bfh_live_mirror.lock}"
ssh_cmd='ssh -o BatchMode=yes -o ConnectTimeout=30 -o ServerAliveInterval=15'

sync_once() {
  exec 9>"${lock_file}"
  flock -n 9 || return 0

  rsync -az --delete-delay \
    --exclude '.env' \
    --exclude '.git/' \
    --exclude 'archives/' \
    --exclude 'skeleton/' \
    --exclude '__pycache__/' \
    --exclude '*.pyc' \
    --exclude '.DS_Store' \
    --exclude 'data/tusd/' \
    --exclude 'data/jokes.db*' \
    --exclude 'politics/politics.db*' \
    --exclude 'politics/tmp/' \
    -e "${ssh_cmd}" \
    "${source_dir}/" "${remote_host}:${remote_dir}/"

  local snapshot_dir
  snapshot_dir="$(mktemp -d /tmp/bfh_live_mirror_XXXXXX)"
  trap 'rm -rf "${snapshot_dir}"' RETURN
  # Hold read snapshots of both databases together so reputation and political
  # votes represent the same instant. Backups and staging files stay private.
  python3 - "${source_dir}" "${snapshot_dir}" <<'PYBACKUP'
import sqlite3
import sys
from pathlib import Path
root, target = map(Path, sys.argv[1:])
with sqlite3.connect(f"file:{root / 'data/jokes.db'}?mode=ro", uri=True, timeout=30) as source:
    political = root / 'politics/politics.db'
    if political.exists():
        source.execute("ATTACH DATABASE ? AS politics", (f"file:{political}?mode=ro",))
    source.execute('BEGIN')
    source.execute('SELECT COUNT(*) FROM sqlite_master').fetchone()
    if political.exists():
        source.execute('SELECT COUNT(*) FROM politics.sqlite_master').fetchone()
    for name, filename in [('main','jokes.db')] + ([('politics','politics.db')] if political.exists() else []):
        with sqlite3.connect(target / filename) as destination:
            source.backup(destination, name=name)
    source.rollback()
PYBACKUP
  rsync -az --inplace -e "${ssh_cmd}" "${snapshot_dir}/jokes.db" \
    "${remote_host}:${remote_dir}/data/jokes.db"
  if [[ -f "${snapshot_dir}/politics.db" ]]; then
    rsync -az --inplace -e "${ssh_cmd}" "${snapshot_dir}/politics.db" \
      "${remote_host}:${remote_dir}/politics/politics.db"
  fi
  rm -rf "${snapshot_dir}"
  trap - RETURN
}

if [[ "${1:-}" == '--watch' ]]; then
  sync_once
  if command -v inotifywait >/dev/null 2>&1; then
    while inotifywait --recursive --quiet \
      --exclude '(^|/)(\.git|archives|skeleton|__pycache__|tusd)(/|$)|\.pyc$' \
      --event close_write,create,delete,move "${source_dir}"; do
      sleep 5
      sync_once
    done
  else
    while sleep 30; do sync_once; done
  fi
else
  sync_once
fi
