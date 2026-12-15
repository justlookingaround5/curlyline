#!/usr/bin/env python3
"""
Auto-recovery for CurlyLine: track IPs that have ever successfully registered
as a known family extension, and unban them from fail2ban if they get banned.
Also auto-adds rotated residential IPs to the known-good list so the next
ban is automatically reversed.
"""
import json
import re
import subprocess
import sys
import time
from pathlib import Path

def _known_ext():
    """Every phone in the database (falls back to nothing if it cannot be read)."""
    try:
        import sqlite3
        db = sqlite3.connect('file:/opt/curlyline/data/curlyline.db?mode=ro', uri=True)
        try:
            return {r[0] for r in db.execute("SELECT id FROM phones WHERE webrtc = 0")}
        finally:
            db.close()
    except Exception:
        return set()


KNOWN_EXT = _known_ext()
KNOWN_IPS_FILE = Path('/opt/curlyline/data/known-ips.json')
LOG = Path('/var/log/curlyline-monitor.log')

def log(msg):
    line = f'[{time.strftime("%Y-%m-%d %H:%M:%S")}] auto-recover: {msg}'
    print(line)
    with open(LOG,'a') as f: f.write(line+'\n')

def load_known():
    if KNOWN_IPS_FILE.exists():
        return json.loads(KNOWN_IPS_FILE.read_text())
    return {}

def save_known(d):
    KNOWN_IPS_FILE.write_text(json.dumps(d, indent=2))

def current_contacts():
    """Return {ext: ip} for endpoints currently registered."""
    out = subprocess.run(['asterisk','-rx','pjsip show endpoints'],
                         capture_output=True, text=True).stdout
    contacts = {}
    cur_ext = None
    for line in out.splitlines():
        m = re.match(r'\s*Endpoint:\s+(\d+)\s', line)
        if m: cur_ext = m.group(1); continue
        m = re.search(r'Contact:\s+\d+/sip:\d+@([0-9.]+):', line)
        if m and cur_ext in KNOWN_EXT:
            contacts[cur_ext] = m.group(1)
    return contacts

def banned_ips():
    out = subprocess.run(['fail2ban-client','status','asterisk'],
                         capture_output=True, text=True).stdout
    m = re.search(r'Banned IP list:\s*(.*)', out)
    return m.group(1).split() if m else []

def unban(ip):
    subprocess.run(['fail2ban-client','set','asterisk','unbanip',ip], check=False)

def main():
    known = load_known()
    # 1. Update known-IPs from current registrations
    for ext, ip in current_contacts().items():
        known.setdefault(ext, [])
        if ip not in known[ext]:
            known[ext].append(ip)
            log(f'recorded new IP {ip} for ext {ext}')
    save_known(known)

    # 2. Build flat set of all known-good family IPs
    family_ips = {ip for ips in known.values() for ip in ips}

    # 3. Unban any banned IP that's a known family IP
    for ip in banned_ips():
        if ip in family_ips:
            log(f'auto-unbanning family IP {ip}')
            unban(ip)

if __name__ == '__main__':
    main()
