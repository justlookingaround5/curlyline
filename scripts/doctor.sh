#!/bin/bash
# Health check for a CurlyLine server. Run as root. Exits non-zero if anything fails.
APP=/opt/curlyline; FAIL=0
ok()  { echo "  ok    $*"; }
bad() { echo "  FAIL  $*"; FAIL=1; }
chk() { if eval "$2" >/dev/null 2>&1; then ok "$1"; else bad "$1"; fi; }
chk "asterisk service running"        "systemctl is-active -q asterisk"
chk "admin app service running"       "systemctl is-active -q curlyline-admin"
chk "nginx service running"           "systemctl is-active -q nginx"
chk "fail2ban service running"        "systemctl is-active -q fail2ban"
chk "admin app answers on 8080"       "curl -fsS -o /dev/null http://127.0.0.1:8080/"
chk "nginx forwards to the app"       "curl -fsS -o /dev/null -H 'Host: app.'\$(. $APP/config.env; echo \$CURLYLINE_DOMAIN) http://127.0.0.1/api/status -o /dev/null || curl -sS -o /dev/null -w '%{http_code}' -H 'Host: app.'\$(. $APP/config.env; echo \$CURLYLINE_DOMAIN) http://127.0.0.1/ | grep -qE '200|301'"
chk "database present"                "test -s $APP/data/curlyline.db"
chk "dial plan loaded"                "asterisk -rx 'dialplan show curlyline' | grep -q 'extensions'"
chk "SIP UDP listener (5060)"         "asterisk -rx 'pjsip show transports' | grep -q 'transport-udp '"
chk "SIP alternate UDP listener"      "asterisk -rx 'pjsip show transports' | grep -q 'transport-udp-alt'"
chk "SIP TLS listener (5091)"         "ss -ltn | grep -q ':5091 '"
chk "box resync command available"    "grep -q '^\[grandstream-check-cfg\]' /etc/asterisk/pjsip_notify.conf"
chk "voice prompts installed"         "find /usr/share/asterisk/sounds -name 'curlyline-no-911.wav' | grep -q ."
chk "firewall active"                 "ufw status | grep -q 'Status: active'"
chk "app can write Asterisk config"   "sudo -u asterisk test -w /etc/asterisk"
exit $FAIL
