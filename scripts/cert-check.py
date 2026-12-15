#!/usr/bin/env python3
"""Cert-expiry alarm (2026-07-20). The certbot deploy-hook copies the renewed cert to
/etc/asterisk/keys and restarts Asterisk — but if a RENEWAL silently fails (cron broken,
ACME challenge fails) nothing alerts until TLS handshakes start failing and every TLS box
(777 and every future new-family box) goes dark at once. This alarms while there's still
time to fix it. Also flags DIVERGENCE (live cert renewed but asterisk copy stale = the hook
didn't fire). Cron: /etc/cron.d/curlyline-certcheck (daily 08:00). One alert per condition
per run; re-alerts daily while unhealthy.
"""
import os, ssl, subprocess, sys, time, importlib.util
from datetime import datetime

DOMAIN = os.environ.get("CURLYLINE_DOMAIN", "example.com")
LIVE = "/etc/letsencrypt/live/" + DOMAIN + "/fullchain.pem"
COPY = "/etc/asterisk/keys/fullchain.pem"
PROVISION = "/etc/letsencrypt/live/provision." + DOMAIN + "/fullchain.pem"  # boxes fetch config over this; unmonitored before
WARN_DAYS = 20

def enddate(path):
    out = subprocess.run(["openssl", "x509", "-enddate", "-noout", "-in", path],
                         capture_output=True, text=True).stdout.strip()
    # notAfter=Sep 18 01:26:50 2026 GMT
    s = out.split("=", 1)[1]
    return datetime.strptime(s, "%b %d %H:%M:%S %Y %Z")

def email(subj, body):
    spec = importlib.util.spec_from_file_location("monitor", "/opt/curlyline/scripts/monitor.py")
    mon = importlib.util.module_from_spec(spec); spec.loader.exec_module(mon)
    mon.alert(subj.replace('CurlyLine: ', '').replace('CurlyLine ', ''), body)

if not os.path.exists(LIVE):
    print(f"no certificate at {LIVE} (installed without TLS?); nothing to check", flush=True)
    sys.exit(0)
try:
    live_end = enddate(LIVE)
    copy_end = enddate(COPY)
except Exception as e:
    email("CurlyLine CERT CHECK FAILED", f"Could not read a cert: {e}\nThe SIP-TLS fleet may be at risk.")
    sys.exit(0)

now = datetime.utcnow()
days_live = (live_end - now).days
days_copy = (copy_end - now).days

problems = []
if days_live < WARN_DAYS:
    problems.append(f"Let's Encrypt cert (main domain) expires in {days_live} days ({live_end} UTC) — renewal may be failing. Check: certbot renew --dry-run; systemctl status certbot.timer.")
# the provision hostname: a SEPARATE cert lineage; a silent lapse disables fleet self-heal.
try:
    if not os.path.exists(PROVISION):
        raise FileNotFoundError      # one certificate covers every name (the installer's default)
    prov_end = enddate(PROVISION)
    days_prov = (prov_end - now).days
    if days_prov < WARN_DAYS:
        problems.append(f"the provision hostname cert expires in {days_prov} days ({prov_end} UTC) — a lapse silently disables remote box config-pull/recovery. Check certbot renewal for that domain.")
except FileNotFoundError:
    pass
except Exception as e:
    problems.append(f"Could not read the the provision hostname cert ({PROVISION}): {e}")
if days_copy < WARN_DAYS:
    problems.append(f"Asterisk TLS cert copy expires in {days_copy} days ({copy_end} UTC) — every TLS box (777 +) will lose registration when it lapses.")
if live_end != copy_end:
    problems.append(f"Cert DIVERGENCE: live cert ends {live_end}, Asterisk copy ends {copy_end}. The renew deploy-hook did not sync the copy. Fix: run /etc/letsencrypt/renewal-hooks/deploy/curlyline-asterisk-tls.sh")

if problems:
    email("CurlyLine: SIP-TLS cert needs attention",
          "\n\n".join(problems) + "\n\n(TLS boxes: 777 and any new-family box on TLS:5091.)")
    print(f"{now} CERT ALARM: " + " | ".join(problems), flush=True)
else:
    print(f"{now} cert OK: live {days_live}d, copy {days_copy}d, in sync", flush=True)
