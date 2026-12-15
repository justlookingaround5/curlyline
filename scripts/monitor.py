#!/usr/bin/env python3
"""
CurlyLine endpoint health monitor. Runs every 15 min.
Tracks per-extension state. If an ATA endpoint has been Unavailable for >1 hour,
emails an alert via Gmail API (HTTPS, since DigitalOcean blocks SMTP outbound).
Re-emits when it recovers.
"""
import base64
import json
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from email.message import EmailMessage
from pathlib import Path

# 2026-09-05: extension list comes from the DB (every physical box: webrtc=0, not a
# cell-forward, not the admin line) so a newly onboarded family is monitored without
# anyone editing this file. The hard-coded dict is only a fallback if the DB read fails.
FALLBACK_EXTENSIONS = {}   # e.g. {'111': 'Kitchen phone (HT802)'}
DB_PATH = '/opt/curlyline/data/curlyline.db'

def load_extensions():
    try:
        import sqlite3
        db = sqlite3.connect(f'file:{DB_PATH}?mode=ro', uri=True)
        try:
            rows = db.execute(
                "SELECT p.id, p.name, COALESCE(f.name, '') FROM phones p "
                "LEFT JOIN families f ON f.id = p.family_id "
                "WHERE p.webrtc = 0 AND p.id != '100' "
                "AND p.id NOT IN (SELECT ext FROM pstn_forward) ORDER BY p.id").fetchall()
        finally:
            db.close()
        if rows:
            return {r[0]: (f'{r[1]} ({r[2]})' if r[2] else r[1]) for r in rows}
    except Exception as e:
        print(f'monitor: DB read failed ({e}); using fallback extension list')
    return dict(FALLBACK_EXTENSIONS)

EXTENSIONS = load_extensions()
ATA_EXTENSIONS = set(EXTENSIONS)
ALERT_AFTER_SECONDS = 3600  # 1 hour

STATE_FILE = Path('/opt/curlyline/data/endpoint-state.json')
LOG = Path('/var/log/curlyline-monitor.log')
WEBHOOK_FILE = Path('/opt/curlyline/data/gchat-webhook.txt')
GMAIL_CONFIG = Path('/opt/curlyline/data/gmail-oauth.json')

def log(msg):
    line = f'[{time.strftime("%Y-%m-%d %H:%M:%S")}] monitor: {msg}'
    print(line)
    with open(LOG,'a') as f: f.write(line+'\n')

def post_webhook(msg):
    if not WEBHOOK_FILE.exists(): return
    url = WEBHOOK_FILE.read_text().strip()
    if not url.startswith('https://'): return
    try:
        data = json.dumps({'text': msg}).encode()
        req = urllib.request.Request(url, data=data,
                                     headers={'Content-Type':'application/json'})
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        log(f'webhook failed: {e}')

def gmail_access_token(cfg):
    """Trade refresh_token for a fresh access_token."""
    data = urllib.parse.urlencode({
        'client_id': cfg['client_id'],
        'client_secret': cfg['client_secret'],
        'refresh_token': cfg['refresh_token'],
        'grant_type': 'refresh_token',
    }).encode()
    req = urllib.request.Request('https://oauth2.googleapis.com/token', data=data)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())['access_token']

def send_email(subject, body):
    if not GMAIL_CONFIG.exists():
        log('no gmail-oauth.json; skipping email')
        return
    try:
        cfg = json.loads(GMAIL_CONFIG.read_text())
        token = gmail_access_token(cfg)
        msg = EmailMessage()
        msg['Subject'] = subject
        msg['From'] = cfg['from']
        msg['To'] = cfg['to']
        msg.set_content(body)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        req = urllib.request.Request(
            'https://gmail.googleapis.com/gmail/v1/users/me/messages/send',
            data=json.dumps({'raw': raw}).encode(),
            headers={'Authorization': f'Bearer {token}',
                     'Content-Type': 'application/json'},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
        log(f'emailed: {subject}')
    except urllib.error.HTTPError as e:
        log(f'email failed: HTTP {e.code} {e.read().decode()[:200]}')
    except Exception as e:
        log(f'email failed: {e}')

def alert(subject, body):
    log(f'ALERT: {subject} — {body[:80]}')
    post_webhook(f'CurlyLine: {subject}\n{body}')
    send_email(f'CurlyLine: {subject}', body)
    # Routes set up in the admin app (Settings, Alerts).
    try:
        sys.path.insert(0, '/opt/curlyline')
        import clalert
        for route, ok, detail in clalert.send(f'CurlyLine: {subject}', body):
            log(f'alert by {route}: ' + ('sent' if ok else f'failed: {detail}'))
    except Exception as e:
        log(f'alert routes failed: {e}')

def get_endpoint_status():
    out = subprocess.run(['asterisk','-rx','pjsip show endpoints'],
                         capture_output=True, text=True).stdout
    statuses = {}
    for line in out.splitlines():
        m = re.match(r'\s*Endpoint:\s+(\d+)\s+(\S+(?:\s+\S+)?)', line)
        if m:
            ext, state = m.group(1), m.group(2).strip()
            if ext in EXTENSIONS:
                statuses[ext] = 'Unavailable' if state.startswith('Unavailable') else 'Registered'
    return statuses

TRUNK_KEY = 'TRUNK'
TRUNK_ALERT_AFTER_SECONDS = 1800  # two consecutive 15-min runs

def get_trunk_status():
    """'Registered' / 'Rejected' / 'Unregistered' / ... for telnyx-reg, or None if the trunk
    section is absent (pstn disabled) so we never alert on a deliberately-off trunk."""
    out = subprocess.run(['asterisk', '-rx', 'pjsip show registrations'],
                         capture_output=True, text=True).stdout
    for line in out.splitlines():
        if 'telnyx-reg' in line:
            m = re.search(r'telnyx-auth\s+(\S+)', line)
            return m.group(1) if m else 'Unknown'
    return None

def check_trunk(state, now):
    cur = get_trunk_status()
    if cur is None:
        state.pop(TRUNK_KEY, None)
        return
    prev = state.get(TRUNK_KEY, {})
    was_alerted = prev.get('alerted', False)
    if cur != 'Registered':
        # Re-kick immediately: harmless if Telnyx is still refusing, instant fix if it was
        # the transient-401 case (Asterisk 20 default auth_rejection_permanent=yes).
        subprocess.run(['asterisk', '-rx', 'pjsip send register telnyx-reg'],
                       capture_output=True, text=True)
        since = prev.get('down_since', now)
        log(f'trunk telnyx-reg is {cur} (down {(now - since)//60}m) - re-sent REGISTER')
        new_state = {'status': cur, 'down_since': since, 'alerted': was_alerted}
        if (now - since) >= TRUNK_ALERT_AFTER_SECONDS and not was_alerted:
            alert('Family line (Telnyx trunk) is DOWN',
                  f'The Telnyx registration has been "{cur}" for {(now - since)//60} minutes.\n'
                  f'Inbound calls to the family number are failing; outbound may still work.\n\n'
                  f'The monitor re-sends REGISTER every run. If this persists: check Telnyx '
                  f'balance/credentials, then `pjsip show registration telnyx-reg` on the droplet.')
            new_state['alerted'] = True
        state[TRUNK_KEY] = new_state
    else:
        if was_alerted:
            alert('Family line (Telnyx trunk) is back UP',
                  'The Telnyx registration is Registered again. No action needed.')
        state[TRUNK_KEY] = {'status': 'Registered', 'alerted': False}

PULL_MARKER = Path('/opt/curlyline/data/last-backup-pull')   # touched by curlyline-backup-shell on every backup-host login
PULL_MAX_AGE = 26 * 3600
PULL_KEY = 'BACKUP_PULL'

def check_backup_pull(state, now):
    """An off-site backup host pulls a snapshot nightly (04:15). If it hasn't logged in for 26h the
    off-site copy is going stale: host down, key broken, cron gone. One email, one recovery email."""
    if not PULL_MARKER.exists() and PULL_KEY not in state:
        return          # no off-site pull has ever been set up on this server
    try:
        last = int(PULL_MARKER.read_text().strip()) if PULL_MARKER.exists() else 0
    except Exception:
        last = 0
    prev = state.get(PULL_KEY, {})
    was_alerted = prev.get('alerted', False)
    age = now - last
    if age > PULL_MAX_AGE:
        if not was_alerted:
            alert('Off-site backup pull is STALE',
                  f'The off-site backup pull last logged in {age // 3600} hours ago '
                  f'({"never" if not last else time.strftime("%Y-%m-%d %H:%M", time.localtime(last))}).\n'
                  f'Check the pull script and its log on the backup host.\n'
                  f'The emailed nightly tarball is unaffected.')
        state[PULL_KEY] = {'last': last, 'alerted': True}
    else:
        if was_alerted:
            alert('Off-site backup pull is back',
                  f'The off-site backup pull ran again at {time.strftime("%Y-%m-%d %H:%M", time.localtime(last))}.')
        state[PULL_KEY] = {'last': last, 'alerted': False}

def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}

def save_state(s):
    STATE_FILE.write_text(json.dumps(s, indent=2))

def main():
    if len(sys.argv) > 1 and sys.argv[1] == 'test':
        alert('Test alert — system OK',
              'This is a test from the CurlyLine monitor. If you are reading this in your '
              'alert inbox, alerts are wired up correctly.\n\n'
              'You will only get real alerts when one of the phone boxes goes offline '
              'for >1 hour.\n\n'
              'A real outage produces 2 emails: "X is DOWN" and later "X is back UP".')
        return

    statuses = get_endpoint_status()
    state = load_state()
    now = int(time.time())

    for ext in ATA_EXTENSIONS:
        name = EXTENSIONS[ext]
        cur = statuses.get(ext, 'Unavailable')
        prev = state.get(ext, {})
        was_alerted = prev.get('alerted', False)
        last_ip = prev.get('last_ip', '?')

        if cur == 'Unavailable':
            since = prev.get('down_since', now)
            duration = now - since
            new_state = {'status':'Unavailable','down_since':since,
                         'alerted':was_alerted,'last_ip':last_ip}
            if duration >= ALERT_AFTER_SECONDS and not was_alerted:
                alert(f'{name} is DOWN',
                      f'Extension {ext} ({name}) has been Unavailable for {duration//60} minutes.\n'
                      f'Last known public IP: {last_ip}\n\n'
                      f'Likely causes: power outage, internet outage, router reboot, or device unplugged.\n'
                      f'You will get one more email when it comes back online.')
                new_state['alerted'] = True
            state[ext] = new_state
        else:
            if was_alerted:
                alert(f'{name} is back UP',
                      f'Extension {ext} ({name}) is registered again. No action needed.')
            new_state = {'status':'Registered','alerted':False,'last_ip':last_ip}
            try:
                out = subprocess.run(['asterisk','-rx',f'pjsip show endpoint {ext}'],
                                     capture_output=True, text=True).stdout
                m = re.search(r'Contact:\s+\d+/sip:\d+@([0-9.]+):', out)
                if m: new_state['last_ip'] = m.group(1)
            except Exception: pass
            state[ext] = new_state

    try:
        check_trunk(state, now)
    except Exception as e:
        log(f'trunk check failed: {e}')
    try:
        check_backup_pull(state, now)
    except Exception as e:
        log(f'backup-pull check failed: {e}')

    save_state(state)

if __name__ == '__main__':
    main()
