#!/bin/bash
# Installed to /etc/letsencrypt/renewal-hooks/deploy/ by install.sh.
# Refreshes Asterisk's copy of the certificate after each renewal. Asterisk reads the
# certificate only when it starts, so this restarts it (about 10 seconds, drops active calls).
DOMAIN="__DOMAIN__"
if [ -d "/etc/letsencrypt/live/$DOMAIN" ]; then
  cp -L "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" /etc/asterisk/keys/fullchain.pem
  cp -L "/etc/letsencrypt/live/$DOMAIN/privkey.pem" /etc/asterisk/keys/privkey.pem
  chown asterisk:asterisk /etc/asterisk/keys/*.pem && chmod 640 /etc/asterisk/keys/*.pem
  systemctl restart asterisk
fi
