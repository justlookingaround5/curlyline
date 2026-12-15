#!/bin/bash
# End-to-end check of install, add-a-phone, backup, restore and update on a real machine.
# Destructive: run only on a throwaway Ubuntu 24.04 machine (this is what CI runs).
#   sudo tests/integration.sh cloud|home <branch to update from>
set -euo pipefail
MODE="${1:?cloud or home}"; BRANCH="${2:-main}"
SRC="$(cd "$(dirname "$0")/.." && pwd)"; APP=/opt/curlyline
step() { echo; echo "######## $*"; }
api() { curl -fsS -H "content-type: application/json" ${TOKEN:+-H "Authorization: Bearer $TOKEN"} "$@"; }

# CI images ship other web servers that hold port 80; a fresh server has none.
systemctl disable --now apache2 2>/dev/null || true

step "Install ($MODE)"
if [ "$MODE" = home ]; then
  bash "$SRC/install.sh" --home --domain ci-home.example.test --no-tls
  grep -q '^CURLYLINE_LOCAL_NET=' $APP/config.env
  asterisk -rx 'pjsip show transport transport-udp' | grep external_media_address
else
  bash "$SRC/install.sh" --ip 203.0.113.10 --no-tls
  grep -q '^CURLYLINE_DOMAIN=203.0.113.10.sslip.io' $APP/config.env
fi
bash $APP/scripts/doctor.sh

step "Sign in and add a phone the way the admin app does"
PW="$(sed -n 's/^Password: *\([^ ]*\).*/\1/p' /root/curlyline-first-login.txt)"
TOKEN="$(api http://127.0.0.1:8080/api/login -d "{\"username\":\"admin\",\"password\":\"$PW\"}" | python3 -c 'import sys,json;print(json.load(sys.stdin)["token"])')"
api http://127.0.0.1:8080/api/phones -d '{"id":"111","name":"CI Kitchen","sip_password":"Aa1ciTestPassword0001","family_id":"home","mac":"000b82aaaa01"}' >/dev/null
PATH_="$(api http://127.0.0.1:8080/api/phones/111/onboard -d '{"mac":"00:0B:82:AA:AA:01","v2":true}' | python3 -c 'import sys,json;d=json.load(sys.stdin);assert d["v2"];print(d["secure_url"])')"
asterisk -rx 'pjsip show endpoints' | grep -q 'Endpoint:  111'
XML="$(curl -fsS "http://127.0.0.1:8080/${PATH_#*://*/}cfg000b82aaaa01.xml")"
echo "$XML" | grep -q '<mac>000b82aaaa01</mac>'
if [ "$MODE" = home ]; then echo "$XML" | grep -q '<P47>ci-home.example.test</P47>'; else echo "$XML" | grep -q '<P47>203.0.113.10</P47>'; fi
api http://127.0.0.1:8080/api/bootstrap | python3 -c 'import sys,json;p=[x for x in json.load(sys.stdin)["phones"]["phones"] if x["id"]=="111"][0];assert p["last_provisioned"],p'

step "Backup, lose the phone, restore"
python3 $APP/scripts/backup.py
B="$(ls -1t $APP/backups/curlyline-backup-*.tar.gz | head -1)"
[ "$(stat -c %a "$B")" = 600 ]
curl -fsS -X DELETE -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/phones/111 >/dev/null
if asterisk -rx 'pjsip show endpoints' | grep -q 'Endpoint:  111'; then echo 'deleted phone is still registered in Asterisk'; exit 1; fi
bash $APP/scripts/restore.sh "$B"
asterisk -rx 'pjsip show endpoints' | grep -q 'Endpoint:  111'
[ "$(sqlite3 $APP/data/curlyline.db 'select name from phones where id="111"')" = "CI Kitchen" ]

step "Ownership: the app cannot rewrite code that root runs"
[ "$(stat -c %U $APP/scripts/monitor.py)" = root ] && [ "$(stat -c %U $APP/server.py)" = root ]
[ "$(stat -c %U $APP/data/curlyline.db)" = asterisk ] && [ "$(stat -c %a $APP/data)" = 700 ]
if sudo -u asterisk test -w $APP/scripts/monitor.py; then echo "app account can write a root-run script"; exit 1; fi
grep -q 'location /provision { return 404; }' /etc/nginx/sites-available/curlyline
sed -i '/location \/provision { return 404; }/d' /etc/nginx/sites-available/curlyline   # pretend to be an older install

step "Update from branch $BRANCH"
echo "0000000000000000000000000000000000000000 old" > $APP/INSTALLED-VERSION
CURLYLINE_BRANCH="$BRANCH" bash $APP/scripts/update.sh --check | grep -q "An update is available"
CURLYLINE_BRANCH="$BRANCH" bash $APP/scripts/update.sh
if grep -q '^0000000' $APP/INSTALLED-VERSION; then echo 'CHECK FAILED (expected not to hold): grep -q "^0000000" $APP/INSTALLED-VERSION'; exit 1; fi
CURLYLINE_BRANCH="$BRANCH" bash $APP/scripts/update.sh | grep -q "Already up to date"
asterisk -rx 'pjsip show endpoints' | grep -q 'Endpoint:  111'
ls $APP/backups/code-before-update-*.tar.gz >/dev/null

step "A broken update is rolled back"
echo "0000000000000000000000000000000000000000 old" > $APP/INSTALLED-VERSION
BROKEN="$(mktemp -d)"; git clone -q "$SRC" "$BROKEN/repo" 2>/dev/null || { cp -r "$SRC" "$BROKEN/repo"; git -C "$BROKEN/repo" init -q; }
cd "$BROKEN/repo"; git checkout -q -b broken
sed -i 's/^exit \$FAIL$/exit 1/' scripts/doctor.sh; grep -q '^exit 1$' scripts/doctor.sh
git -c user.name=ci -c user.email=ci@example.test commit -qam "break the health check"
if CURLYLINE_REPO="$BROKEN/repo" CURLYLINE_BRANCH=broken bash $APP/scripts/update.sh; then echo "A broken update was accepted"; exit 1; fi
cd /
bash $APP/scripts/doctor.sh
grep -q '^0000000' $APP/INSTALLED-VERSION || { echo "Version marker changed after a rollback"; exit 1; }
asterisk -rx 'pjsip show endpoints' | grep -q 'Endpoint:  111'

step "The update patched the older web server config and kept ownership"
grep -q 'location /provision { return 404; }' /etc/nginx/sites-available/curlyline
nginx -t 2>/dev/null
[ "$(stat -c %U $APP/scripts/monitor.py)" = root ]
[ "$(curl -s -o /dev/null -w '%{http_code}' -H 'Host: app.'"$(sed -n 's/^CURLYLINE_DOMAIN=//p' $APP/config.env)" http://127.0.0.1/provision/x/cfg000b82aaaa01.xml)" = 404 ]

step "First-run safety: random fallback box password, first-login marker, alerts off"
if grep -q "change-me-before" $APP/data/provision-config.json; then echo 'CHECK FAILED (expected not to hold): grep -q "change-me-before" $APP/data/provision-config.json'; exit 1; fi
[ ! -f $APP/data/first-login-pending ]   # cleared by the restore earlier in this run
python3 -c "import sys; sys.path.insert(0,'$APP'); import clalert; assert not clalert.configured(); assert clalert.send('s','b') == []"

step "Uninstall"
{ bash $APP/scripts/uninstall.sh || true; } | grep -q "Nothing was changed"
[ -d $APP ]
bash $APP/scripts/uninstall.sh --yes
[ ! -d $APP ]
ls /root/curlyline-final-backup-*.tar.gz >/dev/null
if systemctl is-active -q curlyline-admin; then echo 'CHECK FAILED (expected not to hold): systemctl is-active -q curlyline-admin'; exit 1; fi
if systemctl is-active -q asterisk; then echo 'CHECK FAILED (expected not to hold): systemctl is-active -q asterisk'; exit 1; fi
[ ! -f /etc/cron.d/curlyline ] && [ ! -f /etc/nginx/sites-enabled/curlyline ]
systemctl is-active -q nginx
ufw status | grep -q "Status: active"
if ufw status | grep -q "5060/udp"; then echo 'CHECK FAILED (expected not to hold): ufw status | grep -q "5060/udp"'; exit 1; fi

step "Reinstall and restore the final backup"
bash "$SRC/install.sh" --ip 203.0.113.10 --no-tls >/dev/null
bash $APP/scripts/restore.sh "$(ls -1t /root/curlyline-final-backup-*.tar.gz | head -1)" >/dev/null
asterisk -rx 'pjsip show endpoints' | grep -q 'Endpoint:  111'
bash $APP/scripts/doctor.sh

echo; echo "ALL INTEGRATION CHECKS PASSED ($MODE)"
