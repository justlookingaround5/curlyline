# Instructions for AI coding agents

You are helping someone set up their own CurlyLine server. Read `README.md` first. This file tells you what to ask, what to run, and where people get stuck.

## Before you do anything

Tell the person plainly, and get their acknowledgement:

- This phone system **cannot call 911**. It must not be anyone's only phone.
- They will run a server on the public internet and are responsible for it.
- Nobody offers support for this project.

## What you need from the person

Ask for these up front. Do not guess any of them.

1. Whether they have a domain name. It is optional: without one the installer uses a free automatic name (`<ip>.sslip.io`). Tell them the trade-off in `docs/BACKUP-RESTORE.md` (the automatic name changes if the server's address ever changes, and every box must then be re-pointed).
2. A fresh Ubuntu 24.04 server with a public IPv4 address (1 GB of memory is enough) and root SSH access by key.
3. Whether they want calls to and from regular phone numbers. If yes, they need a SIP trunk account; that costs money and is their purchase to make.
4. Which Grandstream box they have (HT801 or HT802, and whether the label says V2) and its MAC address.

Things only the person can do: buy the domain, server, box and trunk; change DNS; log in to the box's own web page on their home network, unless you are running on a computer on that same network.

## Steps

1. **DNS, only with their own domain.** Have them create A records for `@`, `www`, `app` and `provision`, all pointing at the server. Verify each one resolves to the server's address before continuing. Certificates fail if any is missing.
2. **Install.** On the server, clone this repo and run `sudo ./install.sh --domain <their domain>`, or `sudo ./install.sh` with no domain for the automatic name. It is safe to run again.
3. **Check.** Every line of `sudo scripts/doctor.sh` must say `ok`. Fix failures before moving on; see the table below.
4. **First login.** The installer prints the admin password and saves it in `/root/curlyline-first-login.txt`. Have the person sign in at `https://app.<domain>`, change the password, then delete that file.
5. **Alerts.** In the admin app under Settings, Alerts, have them set up a notification address (the free ntfy app is the easiest) or email, and send the test. Without this nobody is told when a phone goes offline. The fallback box password is made at random on a new server; nothing to change.
6. **First phone and box.** Have the person follow the Getting started checklist on the admin app's home screen. "Add a phone" asks for a name, family, number and the box's MAC address (and whether the label says V2), then shows the exact values to type into the box and updates by itself when the box checks in. `docs/BOX-SETUP.md` has the same steps with more detail.
7. **Or from the command line.** `sudo python3 /opt/curlyline/scripts/onboard-box.py <ext> <mac>` (it switches to the app's own account by itself) prints the Config Server Path for a phone that already exists.
8. **Verify.** `python3 scripts/check-box.py <ext>` must report the box registered. Then add a second phone, connect the two in the admin app, and have the person place a call.
9. **Trunk, only if wanted.** See step 9 of `docs/BUILD-GUIDE.md`. Have them set spending limits at the provider before you enable outbound calling.

## When a check fails

| Symptom | Likely cause |
|---|---|
| `SIP UDP listener (5060)` fails | The old `chan_sip` driver is loaded. `noload => chan_sip.so` must be directly under `[modules]` in `/etc/asterisk/modules.conf`; restart Asterisk. |
| `dial plan loaded` fails on a new install | Asterisk still has its sample files. Run the `apply_config(db, allow_empty=True)` command from `docs/BUILD-GUIDE.md` step 6 and restart Asterisk. |
| `SIP TLS listener (5091)` fails | `/etc/asterisk/keys/fullchain.pem` or `privkey.pem` is missing or not readable by the `asterisk` user. |
| certbot fails | A DNS record is missing or has not propagated, or port 80 is blocked. |
| Admin app returns `Forbidden` for the admin | The user's `role` column must be `admin`. |
| Box registered, calls say "not in service" | No active connection between the two phones. |
| Box never registers | Wrong Config Server Path, "Config Upgrade Via" not set to HTTPS, or the box's factory password was never changed. Then check `fail2ban-client status asterisk` for the house's address. |
| Box registers but audio is one-way or drops | Home router interference. Change the phone's transport setting in the admin app. See `docs/HANDSETS-AND-NETWORKS.md`. |

## A server in the person's house

If they want to use a computer at home instead of a cloud server, read `docs/HOME-SERVER.md` with them first. Confirm their router's WAN address matches their public address (no CGNAT) before anything else; if it does not match, stop and recommend a cloud server. Use `sudo ./install.sh --home --domain <name> [--duckdns-token <token>]`. Only the person can set up port forwarding on their router.

## Updates and backups

`sudo /opt/curlyline/scripts/update.sh` updates a server and rolls back if the health check fails. Backups are nightly; `scripts/restore.sh <file>` restores one. See `docs/BACKUP-RESTORE.md`. Copy a backup off the server before any risky change.

## Rules

- Never print or commit anything under `data/`. It holds SIP passwords and the box configuration token.
- Never rotate the box configuration token on a system with boxes in other houses. Every box stops receiving configuration until someone re-enters the path on the box.
- Never hand-edit `/etc/asterisk/pjsip.conf` or `extensions.conf`. The app overwrites them.
- Do not remove or weaken the 911 message.
- After changing `cldialplan.py` or `clprovision.py`, run `python3 -m unittest discover -s tests` before restarting the app.
- Do not enable outbound calling to regular numbers without the person's explicit request.

## Linking to another CurlyLine server

Read `docs/SERVER-LINKS.md`. Both servers need a real certificate and port 5092/tcp open. The admin creates or enters an invite in the admin app (Boxes tab); parents then connect phones from the Connect tab of the parent app. The admin login does not have that screen: sign in as a parent of the family.
