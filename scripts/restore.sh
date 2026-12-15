#!/bin/bash
# Restore a CurlyLine backup onto this server. Run as root:
#
#   /opt/curlyline/scripts/restore.sh /path/to/curlyline-backup-YYYYMMDD-HHMMSS.tar.gz
#
# Puts back the database (families, phones, users, connections, passwords) and the box
# settings, then rebuilds the phone system's configuration from them. The server's own name
# and address (config.env) are NOT replaced, so a backup can be restored onto a new server.
# The current database is kept as data/curlyline.db.before-restore.
set -euo pipefail
APP=/opt/curlyline
F="${1:-}"
[ "$(id -u)" = 0 ] || { echo "Run as root."; exit 1; }
[ -n "$F" ] && [ -f "$F" ] || { echo "Usage: $0 <backup file>"; ls -1t "$APP"/backups/curlyline-backup-*.tar.gz 2>/dev/null | head -5; exit 1; }
[ -f "$APP/config.env" ] || { echo "CurlyLine is not installed here. Run install.sh first."; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
tar -xzf "$F" -C "$TMP" data/curlyline.db opt/curlyline/data/provision-config.json 2>/dev/null || tar -xzf "$F" -C "$TMP" data/curlyline.db
[ "$(sqlite3 "$TMP/data/curlyline.db" 'PRAGMA integrity_check')" = ok ] || { echo "The database in this backup is damaged. Nothing was changed."; exit 1; }
PHONES="$(sqlite3 "$TMP/data/curlyline.db" 'SELECT count(*) FROM phones')"
echo "Backup holds $PHONES phone(s). Restoring..."

systemctl stop curlyline-admin
[ -f "$APP/data/curlyline.db" ] && cp -p "$APP/data/curlyline.db" "$APP/data/curlyline.db.before-restore"
rm -f "$APP/data/curlyline.db-wal" "$APP/data/curlyline.db-shm"
cp "$TMP/data/curlyline.db" "$APP/data/curlyline.db"
OLD_DOMAIN=""
if [ -f "$TMP/opt/curlyline/data/provision-config.json" ]; then
  cp "$TMP/opt/curlyline/data/provision-config.json" "$APP/data/provision-config.json"
  OLD_DOMAIN="$(python3 -c 'import json,sys,urllib.parse as u; print(u.urlparse(json.load(open(sys.argv[1])).get("provision_base_url","")).hostname or "")' "$APP/data/provision-config.json")"
fi
DOMAIN="$(sed -n 's/^CURLYLINE_DOMAIN=//p' "$APP/config.env")"
if [ -n "$OLD_DOMAIN" ] && [ "$OLD_DOMAIN" != "provision.$DOMAIN" ]; then
  # Keep the secret token (boxes know it) but point the settings at this server's name.
  python3 - "$APP/data/provision-config.json" "$OLD_DOMAIN" "$DOMAIN" <<'PY'
import json, sys
path, old, new = sys.argv[1:]
old_base = old[len("provision."):] if old.startswith("provision.") else old
text = open(path).read().replace(old_base, new)
json.loads(text)
open(path, "w").write(text)
PY
  MOVED=1
else
  MOVED=0
fi
chown -R asterisk:asterisk "$APP/data"; chmod 600 "$APP/data/curlyline.db" 2>/dev/null || true

systemctl start curlyline-admin
for i in 1 2 3 4 5 6 7 8 9 10; do curl -fsS -o /dev/null http://127.0.0.1:8080/ 2>/dev/null && break; sleep 2; done
sudo -u asterisk env $(cat "$APP/config.env" | xargs) sh -c "cd $APP && python3 -c 'import server; db=server.get_db(); server.apply_config(db, allow_empty=True)'"
bash "$APP/scripts/doctor.sh" || true
echo
echo "Restored $PHONES phone(s) from $(basename "$F")."
if [ "$MOVED" = 1 ]; then
  echo "This server's name ($DOMAIN) differs from the one in the backup (${OLD_DOMAIN#provision.})."
  echo "Every box still points at the old name. Either point the old name's DNS at this server,"
  echo "or re-enter the Config Server Path on each box (admin app, Boxes tab, Re-provision)."
fi
