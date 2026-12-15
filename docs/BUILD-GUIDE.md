# Build guide: the server

This sets up one server that runs the phone system and the web app. You need to be comfortable with a Linux command line.

**Short version:** do step 1 (DNS), then run `sudo ./install.sh --domain example.com` from the repo folder. It performs steps 2 to 7 and finishes with a health check. The rest of this page explains each step so you can do it by hand or fix it when something differs on your server.

## What you need

- A VPS with a public IPv4 address, 1 GB RAM or more, running Ubuntu 24.04.
- A domain name you control.
- Optional: a SIP trunk account and one phone number, if you want calls to or from regular phones. This guide uses Telnyx.
- At least one Grandstream HT801 or HT802 and an analog phone. See [Box setup](BOX-SETUP.md).

## 1. DNS

Create four A records pointing at the server's IP address:

| Host | Used for |
|---|---|
| `example.com` and `www.example.com` | Landing page |
| `app.example.com` | Admin and parent app |
| `provision.example.com` | Box configuration |

Keep `provision` as its own hostname. If you ever move servers, you repoint that record and every box follows without a house visit.

## 2. Packages

```
apt update
apt install asterisk nginx certbot python3-certbot-nginx fail2ban sqlite3 python3 python3-pip rsyslog
apt install python3-bcrypt
pip3 install --break-system-packages --ignore-installed fastapi==0.129.0 pydantic==2.12.5 uvicorn==0.40.0
```

`--ignore-installed` is needed because Ubuntu ships an older `typing_extensions` that pip cannot replace in place.

Ubuntu's Asterisk also loads an old SIP driver that takes UDP port 5060 away from the one this project uses. Turn it off by adding these two lines directly under `[modules]` in `/etc/asterisk/modules.conf`, then restart Asterisk:

```
noload => chan_sip.so
noload => chan_iax2.so
```

Add the Grandstream resync definition if your `/etc/asterisk/pjsip_notify.conf` lacks it:

```
cat deploy/pjsip_notify-grandstream.conf >> /etc/asterisk/pjsip_notify.conf
```

## 3. Firewall

```
ufw allow 22/tcp
ufw allow 80/tcp
ufw allow 443/tcp
ufw allow 5060/udp          # SIP over UDP
ufw allow 5091/tcp          # SIP over TLS
ufw allow 5092/tcp          # links to other CurlyLine servers
ufw allow 35777/udp         # SIP over UDP on an alternate port
ufw allow 10000:20000/udp   # call audio
ufw allow 514/udp           # box syslog (optional)
ufw enable
```

Firewall rules are not part of the backup. Write them down.

Use key-only SSH. SIP servers attract constant password guessing, so enable fail2ban's `asterisk` jail (`cp deploy/fail2ban-jail.sample /etc/fail2ban/jail.local`). `scripts/auto-recover.py` unbans the addresses your own boxes register from, which matters when a family's ISP changes their address and the box's first attempts fail.

## 4. Install the app

```
git clone <this repo> /opt/curlyline
cd /opt/curlyline
cp deploy/config.sample.env config.env      # then edit: your IP and domain
mkdir -p data backups
chown -R asterisk:asterisk /opt/curlyline
```

The app runs as the `asterisk` user because it writes Asterisk's configuration files. Make those writable:

```
chown -R asterisk:asterisk /etc/asterisk
```

Create the database and the first admin login. The password is printed once.

```
set -a; . ./config.env; set +a
sudo -E -u asterisk python3 scripts/init-db.py "Our Family"
```

Copy the voice prompts to where Asterisk looks for them:

```
cp sounds/*.wav /usr/share/asterisk/sounds/en/
```

The prompts say the system's name and that 911 is unavailable. Re-record them if you rename the project. The file names are referenced in `cldialplan.py`.

## 5. Web server and certificates

```
cp deploy/nginx-proxy-snippet.conf /etc/nginx/snippets/curlyline-proxy.conf
cp deploy/nginx.sample.conf /etc/nginx/sites-available/curlyline      # then replace example.com
ln -s /etc/nginx/sites-available/curlyline /etc/nginx/sites-enabled/
nginx -t && systemctl reload nginx
certbot --nginx -d example.com -d www.example.com -d app.example.com -d provision.example.com
```

The app listens only on `127.0.0.1:8080` and trusts the `X-Real-IP` header from nginx for rate limiting. Never expose port 8080 directly.

Asterisk's TLS listener needs a copy of the certificate it can read:

```
mkdir -p /etc/asterisk/keys
cp /etc/letsencrypt/live/example.com/{fullchain,privkey}.pem /etc/asterisk/keys/
chown -R asterisk:asterisk /etc/asterisk/keys
```

Repeat that copy after each renewal. `deploy/certbot-deploy-hook.sh` does it; put it in `/etc/letsencrypt/renewal-hooks/deploy/` with your domain filled in. `scripts/cert-check.py` warns you if the copy goes stale.

## 6. Start it

```
cp deploy/curlyline-admin.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now asterisk curlyline-admin
```

Open `https://app.example.com`, sign in as `admin`, and change the password. If you are installing by hand, replace Asterisk's sample configuration with this project's now:

```
set -a; . ./config.env; set +a
sudo -E -u asterisk python3 -c "import server; db=server.get_db(); server.apply_config(db, allow_empty=True)"
systemctl restart asterisk
```

Run `scripts/doctor.sh` to check the result.

The fallback box password is made at random when the server is installed. You can see or change it in the admin app's box settings.

## 7. Scheduled jobs

```
cp deploy/cron.sample /etc/cron.d/curlyline        # then set your domain
cp deploy/rsyslog-ata.conf /etc/rsyslog.d/40-curlyline-atas.conf
cp deploy/logrotate-ata /etc/logrotate.d/curlyline-atas
systemctl restart rsyslog
```

Alerts are optional and are set up in the admin app under Settings, Alerts. The easiest route is a push notification: install the free ntfy app on your phone, subscribe to a topic name nobody could guess, and enter `https://ntfy.sh/<that-topic>`. Email works through any ordinary mail account (for Gmail: `smtp.gmail.com`, port 587, and an app password). The settings are kept in `data/alerts.json`. The older Gmail API route (`data/gmail-oauth.json`) still works if that file exists.

## 8. First phones

1. In the admin app, create a family and add a phone. Pick three-digit extensions and leave gaps between families (111, 222, and so on) so each family has room to grow.
2. Follow [Box setup](BOX-SETUP.md) to connect the box.
3. Add a second phone, then create a connection between the two. Two phones can call each other only when an active connection exists. A recording that says the number is not in service almost always means a missing connection.

## 9. Optional: calls to and from regular phones

Create a SIP connection with credential (username and password) authentication at your trunk provider, buy a number, and point the number at that connection. Then set the single trunk row:

```
sqlite3 /opt/curlyline/data/curlyline.db "UPDATE pstn_config SET enabled=1, inbound_enabled=1,
  outbound_enabled=0, did='+15555550100', sip_user='YOUR_USER', sip_password='YOUR_PASSWORD',
  sip_domain='sip.telnyx.com' WHERE id=1"
cd /opt/curlyline && set -a && . ./config.env && set +a && \
  sudo -u asterisk env $(cat /opt/curlyline/config.env | xargs) python3 -c "import server; db=server.get_db(); server.apply_config(db)"
```

- **Inbound:** only numbers on the approved list are answered. Parents add numbers in the app and choose which phones each number may ring. Everyone else is rejected.
- **Outbound:** off unless you set `outbound_enabled=1`, and then only phones you flag for dial-out can dial 9 plus a number.
- Set spending limits at the provider: restrict destinations to your own country, cap daily spend, and cap concurrent calls. That is your protection if a box's SIP password leaks.
- 911 and 9-911 play the no-emergency-calls message. Leave that in place.

## Day-to-day

| Task | Command |
|---|---|
| Is a box online? | `python3 scripts/check-box.py <ext>` |
| Reset someone's app password | `python3 scripts/reset-password.py <username>` |
| Regenerate and reload the phone configuration | `cd /opt/curlyline && sudo -u asterisk env $(cat config.env \| xargs) python3 -c "import server; db=server.get_db(); server.apply_config(db)"` (never as root) |
| Back up now | `python3 scripts/backup.py` |
| Run the tests | `python3 -m unittest discover -s tests` |

Run the tests before restarting the app after any change to `cldialplan.py` or `clprovision.py`.

## Rebuilding from a backup

`scripts/backup.py` saves the database, the box configuration settings and secret token, the Asterisk and nginx configuration, and a manifest of installed versions. To rebuild on a new server: repeat steps 2 to 7, restore `data/` from the backup, run certbot again, then repoint DNS. Boxes reconnect on their own once DNS updates, as long as the `provision` hostname and the secret token are unchanged.

## Things that will bite you

- **Do not rotate the box configuration token casually.** Every box that knows the old path stops receiving configuration until someone re-enters the path on the box itself.
- **Do not hand-edit `pjsip.conf` or `extensions.conf`.** The app overwrites them.
- **Never publish `data/`.** It holds the database, SIP passwords and the token.
