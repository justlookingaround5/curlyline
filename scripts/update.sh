#!/bin/bash
# Update this CurlyLine server to the latest published version. Run as root:
#
#   /opt/curlyline/scripts/update.sh            update
#   /opt/curlyline/scripts/update.sh --check    only say whether an update is available
#
# What it does: backs up the database, saves a copy of the current code, downloads the new
# version, runs its tests, installs it with the installer (which keeps your database, name and
# settings), then runs the health check. If the health check fails it puts the old code back.
# Phones are offline for about a minute while the phone system restarts.
#
# CURLYLINE_REPO / CURLYLINE_BRANCH choose a different source (for forks).
set -euo pipefail
# This script replaces its own file partway through, so run from a private copy.
if [ "${CURLYLINE_UPDATE_COPY:-}" != 1 ]; then
  SELF="$(mktemp)"; cp "$0" "$SELF"
  CURLYLINE_UPDATE_COPY=1 exec bash "$SELF" "$@"
fi
APP=/opt/curlyline
REPO="${CURLYLINE_REPO:-https://github.com/justlookingaround5/curlyline}"
BRANCH="${CURLYLINE_BRANCH:-main}"
[ "$(id -u)" = 0 ] || { echo "Run as root."; exit 1; }
[ -f "$APP/config.env" ] || { echo "CurlyLine is not installed here."; exit 1; }
[ ! -f "$APP/HAND-MANAGED" ] || { echo "This server is marked as managed by hand ($APP/HAND-MANAGED), so it is not updated automatically:"; cat "$APP/HAND-MANAGED"; exit 1; }
command -v git >/dev/null || apt-get install -y -qq git >/dev/null

HAVE="$(cut -d' ' -f1 "$APP/INSTALLED-VERSION" 2>/dev/null || true)"
LATEST="$(git ls-remote "$REPO" "refs/heads/$BRANCH" | cut -f1)"
[ -n "$LATEST" ] || { echo "Could not reach $REPO."; exit 1; }
if [ "$HAVE" = "$LATEST" ]; then echo "Already up to date ($(cut -d' ' -f2- "$APP/INSTALLED-VERSION"))."; exit 0; fi
echo "Installed: ${HAVE:-unknown}"
echo "Available: $LATEST"
[ "${1:-}" = "--check" ] && { echo "An update is available. Run this script without --check to install it."; exit 0; }

STAMP="$(date +%Y%m%d-%H%M%S)"
NEW="$(mktemp -d)"; trap 'rm -rf "$NEW"' EXIT
git clone -q --depth 1 --branch "$BRANCH" "$REPO" "$NEW/src"

echo "== Backup"
python3 "$APP/scripts/backup.py"
CODE="$APP/backups/code-before-update-$STAMP.tar.gz"
tar -czf "$CODE" -C "$APP" --exclude=./data --exclude=./backups --exclude=./config.env .
ls -1t "$APP"/backups/code-before-update-*.tar.gz | tail -n +4 | xargs -r rm -f

echo "== Tests on the new version"
if ! (cd "$NEW/src" && python3 -m unittest discover -s tests >"$NEW/tests.log" 2>&1); then
  tail -20 "$NEW/tests.log"
  echo "The new version fails its own tests on this server. Nothing was changed."
  exit 1
fi
tail -1 "$NEW/tests.log"

echo "== Install"
if bash "$NEW/src/install.sh" > "$NEW/install.log" 2>&1 && bash "$APP/scripts/doctor.sh"; then
  echo
  echo "Updated to: $(cut -d' ' -f2- "$APP/INSTALLED-VERSION")"
  exit 0
fi
tail -30 "$NEW/install.log"
echo
echo "== The update did not pass the health check. Putting the previous code back."
find "$APP" -mindepth 1 -maxdepth 1 ! -name data ! -name backups ! -name config.env -exec rm -rf {} +
tar -xzf "$CODE" -C "$APP"
# The code belongs to root; the app's account owns only its data. Scheduled jobs run these
# scripts as root, so a break-in to the web app must not be able to rewrite them.
chown -R root:root "$APP"
chown -R asterisk:asterisk "$APP/data"
chmod 700 "$APP/data" "$APP/backups"
chown root:asterisk "$APP/config.env"; chmod 640 "$APP/config.env"
systemctl restart curlyline-admin
for i in 1 2 3 4 5 6 7 8 9 10; do curl -fsS -o /dev/null http://127.0.0.1:8080/ 2>/dev/null && break; sleep 2; done
sudo -u asterisk env $(cat "$APP/config.env" | xargs) sh -c "cd $APP && python3 -c 'import server; db=server.get_db(); server.apply_config(db, allow_empty=True)'" || true
bash "$APP/scripts/doctor.sh" || true
echo "The previous code is back in place. The database was not changed by the rollback;"
echo "the backup made before this update is the newest file in $APP/backups."
exit 1
