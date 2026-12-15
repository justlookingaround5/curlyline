#!/bin/bash
# CurlyLine installer for a fresh Ubuntu 24.04 server. Run as root from the repo folder:
#
#   ./install.sh [--domain example.com] [--ip 203.0.113.10] [--email you@example.com] [--no-tls]
#
# --domain   your domain; example.com, www, app and provision must point at this server.
#            Leave it out to use a free automatic name built from the server's address
#            (<ip>.sslip.io). That name changes if the server's address ever changes.
# --ip       this server's public IPv4 address (detected if omitted)
# --email    address for Let's Encrypt expiry notices (optional)
# --no-tls   skip Let's Encrypt (for testing without DNS). The web app is then plain HTTP
#            and boxes cannot fetch configuration over HTTPS. Not for real use.
#
# Safe to run again: it never overwrites an existing database or config.env.
set -euo pipefail

DOMAIN=""; IP=""; EMAIL=""; TLS=1
while [ $# -gt 0 ]; do
  case "$1" in
    --domain) DOMAIN="$2"; shift 2;;
    --ip) IP="$2"; shift 2;;
    --email) EMAIL="$2"; shift 2;;
    --no-tls) TLS=0; shift;;
    *) echo "Unknown option: $1"; exit 1;;
  esac
done
[ "$(id -u)" = 0 ] || { echo "Run as root."; exit 1; }
APP=/opt/curlyline
# Running again (or updating): reuse the address and name this server was set up with.
if [ -f "$APP/config.env" ]; then
  [ -n "$IP" ] || IP="$(sed -n 's/^CURLYLINE_PUBLIC_IP=//p' "$APP/config.env")"
  [ -n "$DOMAIN" ] || DOMAIN="$(sed -n 's/^CURLYLINE_DOMAIN=//p' "$APP/config.env")"
  grep -q '^CURLYLINE_APP_URL=http://' "$APP/config.env" && TLS=0
fi
[ -n "$IP" ] || IP="$(ip -4 route get 1.1.1.1 | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')"
[ -n "$IP" ] || { echo "Could not detect the public IP; pass --ip."; exit 1; }
case "$IP" in 10.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*|127.*)
  echo "The detected address $IP is a private one. Pass this server's public address with --ip."; exit 1;; esac
if [ -z "$DOMAIN" ]; then
  DOMAIN="$IP.sslip.io"
  echo "No --domain given: using the automatic name $DOMAIN"
fi
SRC="$(cd "$(dirname "$0")" && pwd)"
say() { echo; echo "== $*"; }

say "Packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq asterisk nginx certbot python3-certbot-nginx fail2ban sqlite3 \
  python3 python3-pip python3-bcrypt rsyslog ufw openssl rsync git curl >/dev/null
# --ignore-installed: Ubuntu ships an older typing_extensions that pip cannot replace in place.
pip3 install -q --break-system-packages --ignore-installed fastapi==0.129.0 pydantic==2.12.5 uvicorn==0.40.0

say "App files in $APP"
mkdir -p "$APP"
[ "$SRC" = "$APP" ] || rsync -a --exclude .git --exclude data --exclude config.env "$SRC"/ "$APP"/
mkdir -p "$APP/data" "$APP/backups"
# Record which version is installed, for scripts/update.sh.
if git -C "$SRC" rev-parse HEAD >/dev/null 2>&1; then
  git -C "$SRC" log -1 --format='%H %cs %s' > "$APP/INSTALLED-VERSION"
fi
if [ ! -f "$APP/config.env" ]; then
  printf 'CURLYLINE_PUBLIC_IP=%s\nCURLYLINE_DOMAIN=%s\n' "$IP" "$DOMAIN" > "$APP/config.env"
  [ "$TLS" = 1 ] || echo "CURLYLINE_APP_URL=http://app.$DOMAIN" >> "$APP/config.env"
fi
chown -R asterisk:asterisk "$APP"
chmod 600 "$APP/config.env"

say "Asterisk"
cp "$APP"/sounds/*.wav /usr/share/asterisk/sounds/en/ 2>/dev/null || {
  SND="$(dirname "$(find /usr/share/asterisk/sounds -name 'hello-world.*' | head -1)")"
  cp "$APP"/sounds/*.wav "$SND"/
}
grep -q '^\[grandstream-check-cfg\]' /etc/asterisk/pjsip_notify.conf 2>/dev/null || \
  cat "$APP/deploy/pjsip_notify-grandstream.conf" >> /etc/asterisk/pjsip_notify.conf
# The old SIP driver (chan_sip) grabs UDP 5060 and blocks the one this project uses (PJSIP).
for m in chan_sip.so chan_iax2.so; do
  grep -q "^noload => $m" /etc/asterisk/modules.conf || sed -i "/^\[modules\]/a noload => $m" /etc/asterisk/modules.conf
done
chown -R asterisk:asterisk /etc/asterisk
mkdir -p /etc/asterisk/keys
if [ ! -f /etc/asterisk/keys/fullchain.pem ]; then
  # Placeholder so the TLS listener can start; replaced by the real certificate below.
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=$DOMAIN" \
    -keyout /etc/asterisk/keys/privkey.pem -out /etc/asterisk/keys/fullchain.pem 2>/dev/null
fi
chown -R asterisk:asterisk /etc/asterisk/keys; chmod 750 /etc/asterisk/keys; chmod 640 /etc/asterisk/keys/*.pem

say "Database"
TMPLOGIN="$(mktemp)"
if sudo -u asterisk env $(cat "$APP/config.env" | xargs) python3 "$APP/scripts/init-db.py" "Home" > "$TMPLOGIN" 2>/dev/null; then
  mv "$TMPLOGIN" /root/curlyline-first-login.txt
  chmod 600 /root/curlyline-first-login.txt
  NEWDB=1
else
  rm -f "$TMPLOGIN"; NEWDB=0
  echo "Existing database kept."
fi

say "Firewall"
for r in 22/tcp 80/tcp 443/tcp 5060/udp 5091/tcp 5092/tcp 35777/udp 10000:20000/udp 514/udp; do ufw allow "$r" >/dev/null; done
ufw --force enable >/dev/null

say "fail2ban"
[ -f /etc/fail2ban/jail.local ] || cp "$APP/deploy/fail2ban-jail.sample" /etc/fail2ban/jail.local
mkdir -p /var/log/asterisk; touch /var/log/asterisk/messages.log; chown asterisk:asterisk /var/log/asterisk/messages.log

say "Services"
cp "$APP/deploy/curlyline-admin.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable -q asterisk curlyline-admin fail2ban
systemctl restart asterisk curlyline-admin fail2ban
for i in 1 2 3 4 5 6 7 8 9 10; do curl -fsS -o /dev/null http://127.0.0.1:8080/ 2>/dev/null && break; sleep 2; done
# Replace Asterisk's stock sample configuration with this project's (empty until you add a phone).
sudo -u asterisk env $(cat "$APP/config.env" | xargs) sh -c "cd $APP && python3 -c 'import server; db=server.get_db(); server.apply_config(db, allow_empty=True)'"
systemctl restart asterisk
for i in 1 2 3 4 5 6 7 8 9 10; do asterisk -rx "core show version" >/dev/null 2>&1 && break; sleep 2; done

say "Web server"
cp "$APP/deploy/nginx-proxy-snippet.conf" /etc/nginx/snippets/curlyline-proxy.conf
[ -f /etc/nginx/sites-available/curlyline ] || sed "s/example\.com/$DOMAIN/g" "$APP/deploy/nginx.sample.conf" > /etc/nginx/sites-available/curlyline
ln -sf /etc/nginx/sites-available/curlyline /etc/nginx/sites-enabled/curlyline
rm -f /etc/nginx/sites-enabled/default
nginx -t -q && systemctl reload nginx
if [ "$TLS" = 1 ]; then
  if [ -n "$EMAIL" ]; then CB_EMAIL="-m $EMAIL"; else CB_EMAIL="--register-unsafely-without-email"; fi
  certbot --nginx --non-interactive --agree-tos $CB_EMAIL --redirect \
    -d "$DOMAIN" -d "www.$DOMAIN" -d "app.$DOMAIN" -d "provision.$DOMAIN"
  sed "s/__DOMAIN__/$DOMAIN/" "$APP/deploy/certbot-deploy-hook.sh" > /etc/letsencrypt/renewal-hooks/deploy/curlyline-asterisk-tls.sh
  chmod +x /etc/letsencrypt/renewal-hooks/deploy/curlyline-asterisk-tls.sh
  /etc/letsencrypt/renewal-hooks/deploy/curlyline-asterisk-tls.sh
fi

say "Scheduled jobs and box syslog"
[ -f /etc/cron.d/curlyline ] || sed "s/example\.com/$DOMAIN/" "$APP/deploy/cron.sample" > /etc/cron.d/curlyline
# Older installs backed up monthly; make it nightly.
sed -i "s|^30 3 1 \* \* root python3 /opt/curlyline/scripts/backup.py|30 3 * * * root python3 /opt/curlyline/scripts/backup.py|" /etc/cron.d/curlyline
cp "$APP/deploy/rsyslog-ata.conf" /etc/rsyslog.d/40-curlyline-atas.conf
cp "$APP/deploy/logrotate-ata" /etc/logrotate.d/curlyline-atas
systemctl restart rsyslog

say "Check"
bash "$APP/scripts/doctor.sh" || true

SCHEME=https; [ "$TLS" = 1 ] || SCHEME=http
echo
echo "Done. Open $SCHEME://app.$DOMAIN and sign in."
if [ "$NEWDB" = 1 ]; then
  echo "First login (also saved in /root/curlyline-first-login.txt; delete that file after you change the password):"
  grep -E "^(Admin login|Password)" /root/curlyline-first-login.txt
fi
