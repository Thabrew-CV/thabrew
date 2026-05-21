#!/usr/bin/env bash
# Thabrew trading-DB backup (Phase 7.6 ops).
#
# Layer 1 (this script): consistent daily snapshots of the SQLite trading
# DBs to ~/db-backups/ (OUTSIDE the git repo), gzipped, last 14 kept.
# Uses the sqlite online-backup API (via the venv python) so a snapshot
# taken while the bot is mid-write is still consistent — never a torn cp.
#
# Layer 2 (optional, off-site): if a writable git remote is configured in
# ~/db-backups/ (a private backup repo), the newest snapshots are
# committed + pushed so they survive the droplet dying. Absent that
# remote, this script silently stays Layer-1-only.
#
# Cron (VPS): 0 2 * * *  /home/thabrew/thabrew/tools/backup-db.sh >> /home/thabrew/db-backups/backup.log 2>&1
set -euo pipefail

REPO="${THABREW_HOME:-$HOME/thabrew}"
OUT="${THABREW_BACKUP_DIR:-$HOME/db-backups}"
PY="$REPO/.venv/bin/python"
KEEP=14

mkdir -p "$OUT"
ts="$(date -u +%Y%m%d-%H%M%S)"

snapshot() {
    local name="$1"
    local src="$REPO/data/thabrew-$name.db"
    local dst="$OUT/thabrew-$name-$ts.db"
    [ -f "$src" ] || return 0
    "$PY" - "$src" "$dst" <<'PYEOF'
import sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
s = sqlite3.connect(src)
d = sqlite3.connect(dst)
with d:
    s.backup(d)
d.close(); s.close()
PYEOF
    gzip -f "$dst"
    echo "$(date -u +%FT%TZ) snapshot ok $name -> ${dst}.gz"
    # Rotate: keep the newest $KEEP for this DB.
    # shellcheck disable=SC2012
    ls -1t "$OUT/thabrew-$name-"*.db.gz 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm -f
}

snapshot live
snapshot paper

# Layer 2: push to an off-site backup repo IF one is wired in $OUT.
if [ -d "$OUT/.git" ]; then
    cd "$OUT"
    git add -A
    if ! git diff --cached --quiet; then
        git commit -q -m "db backup $ts" || true
        if git push -q origin HEAD 2>/dev/null; then
            echo "$(date -u +%FT%TZ) offsite push ok"
        else
            echo "$(date -u +%FT%TZ) offsite push FAILED (check deploy key)"
        fi
    fi
fi
