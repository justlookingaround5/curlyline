#!/bin/bash
# Remove CurlyLine from this server. Run as root:
#
#   /opt/curlyline/scripts/uninstall.sh --yes
#
# Every phone stops working. A final backup is saved in /root first, so the system can be
# rebuilt later with install.sh and restore.sh. This removes the app, its data, its scheduled
# jobs, its web site and its firewall openings, and switches the phone system off.
# It leaves installed packages (Asterisk, nginx and so on), security certificates, the
# firewall itself and SSH access alone.
set -uo pipefail
APP=/opt/curlyline
[ "$(id -u)" = 0 ] || { echo "Run as root."; exit 1; }
[ "${1:-}" = "--yes" ] || { sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; echo; echo "Nothing was changed. Add --yes to go ahead."; exit 1; }
[ -d "$APP" ] || { echo "CurlyLine is not installed here."; exit 1; }
# This script deletes its own folder, so run from a private copy.
if [ "${CURLYLINE_UNINSTALL_COPY:-}" != 1 ]; then
  SELF="$(mktemp)"; cp "$0" "$SELF"; CURLYLINE_UNINSTALL_COPY=1 exec bash "$SELF" "$@"
fi
cd /

FINAL=""
if [ -f "$APP/data/curlyline.db" ] && python3 "$APP/scripts/backup.py" >/dev/null 2>&1; then
  NEWEST="$(ls -1t "$APP"/backups/curlyline-backup-*.tar.gz 2>/dev/null | head -1)"
  if [ -n "$NEWEST" ]; then FINAL="/root/curlyline-final-backup-$(date +%Y%m%d-%H%M%S).tar.gz"; cp -p "$NEWEST" "$FINAL"; chmod 600 "$FINAL"; fi
fi
[ -n "$FINAL" ] && echo "Final backup: $FINAL" || echo "No backup could be made (no database found)."

systemctl disable --now curlyline-admin 2>/dev/null
rm -f /etc/systemd/system/curlyline-admin.service; rm -rf /etc/systemd/system/curlyline-admin.service.d; systemctl daemon-reload
rm -f /etc/cron.d/curlyline /etc/rsyslog.d/40-curlyline-atas.conf /etc/logrotate.d/curlyline-atas \
      /etc/letsencrypt/renewal-hooks/deploy/curlyline-asterisk-tls.sh /root/curlyline-first-login.txt
systemctl restart rsyslog 2>/dev/null

# Web site: remove ours; nginx itself stays installed.
rm -f /etc/nginx/sites-enabled/curlyline /etc/nginx/sites-available/curlyline /etc/nginx/snippets/curlyline-proxy.conf
nginx -t -q 2>/dev/null && systemctl reload nginx 2>/dev/null

# Phone system: forget every phone and switch it off.
systemctl disable --now asterisk 2>/dev/null
for f in pjsip.conf extensions.conf; do [ -f /etc/asterisk/$f ] && printf '; CurlyLine was uninstalled.\n' > /etc/asterisk/$f; done
sed -i '/^\[grandstream-check-cfg\]/,$d' /etc/asterisk/pjsip_notify.conf 2>/dev/null
rm -rf /etc/asterisk/keys
for w in "$APP"/sounds/*.wav; do find /usr/share/asterisk/sounds -name "$(basename "$w")" -delete 2>/dev/null; done

# Firewall: close what the installer opened. SSH and the firewall itself are left as they are.
for r in 80/tcp 443/tcp 5060/udp 5091/tcp 5092/tcp 35777/udp 10000:20000/udp 514/udp; do ufw delete allow "$r" >/dev/null 2>&1; done

rm -rf "$APP"
echo
echo "CurlyLine is removed. Still installed: the Asterisk, nginx, certbot and fail2ban packages,"
echo "any security certificates, and the firewall (SSH stays open)."
echo "If this server did nothing else, the simplest clean-up is to delete the server itself."
