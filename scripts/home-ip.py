#!/usr/bin/env python3
"""Home servers only: follow changes to the house's public address.

A home internet connection gets a new public address now and then. When that happens this
script (run every 5 minutes from cron) updates the address CurlyLine tells callers to send
audio to, updates a DuckDNS name if a token is configured, and restarts the phone system
once no call is in progress. It does nothing on a server without CURLYLINE_LOCAL_NET.
"""
import re
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

APP = Path("/opt/curlyline")
ENV = APP / "config.env"
PENDING = APP / "data" / "address-change-pending"
DNS_PENDING = APP / "data" / "dns-update-pending"    # kept until the name really points at the new address


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] home-ip: {msg}")


def read_env():
    return dict(line.split("=", 1) for line in ENV.read_text().splitlines() if "=" in line and not line.startswith("#"))


def public_ip():
    for url in ("https://api.ipify.org", "https://checkip.amazonaws.com"):
        try:
            ip = urllib.request.urlopen(url, timeout=10).read().decode().strip()
            if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ip):
                return ip
        except Exception:
            continue
    return None


def sh(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def calls_in_progress():
    out = sh("asterisk", "-rx", "core show channels count").stdout
    m = re.search(r"(\d+) active call", out)
    return bool(m and int(m.group(1)) > 0)


def main():
    env = read_env()
    if not env.get("CURLYLINE_LOCAL_NET"):
        return 0
    old, now = env.get("CURLYLINE_PUBLIC_IP", ""), public_ip()
    if not now:
        log("could not look up the public address; will try again")
        return 0
    if now != old:
        log(f"public address changed: {old} -> {now}")
        ENV.write_text(re.sub(r"(?m)^CURLYLINE_PUBLIC_IP=.*$", f"CURLYLINE_PUBLIC_IP={now}", ENV.read_text()))
        domain, token = env.get("CURLYLINE_DOMAIN", ""), env.get("CURLYLINE_DUCKDNS_TOKEN", "")
        if token and domain.endswith(".duckdns.org"):
            DNS_PENDING.write_text(now)
        else:
            log(f"make sure {domain} now points at {now} (no DuckDNS token configured)")
        PENDING.write_text(now)
    if DNS_PENDING.exists():
        # Tried on every run until DuckDNS answers OK: one failed call must not leave the
        # name pointing at the old address for good.
        domain, token = env.get("CURLYLINE_DOMAIN", ""), env.get("CURLYLINE_DUCKDNS_TOKEN", "")
        try:
            name = domain[: -len(".duckdns.org")]
            r = urllib.request.urlopen(f"https://www.duckdns.org/update?domains={name}&token={token}&ip={now}", timeout=15).read().decode().strip()
            log(f"DuckDNS update: {r}")
            if r.startswith("OK"):
                DNS_PENDING.unlink()
        except Exception as e:
            log(f"DuckDNS update failed, will retry: {e}")
    if not PENDING.exists():
        return 0
    if calls_in_progress():
        log("a call is in progress; the phone system will pick up the new address when it ends")
        return 0
    # The app reads its settings at start, and Asterisk only re-reads listener settings on restart.
    sh("systemctl", "restart", "curlyline-admin")
    sh("bash", "-c", "for i in 1 2 3 4 5 6 7 8 9 10; do curl -fsS -o /dev/null http://127.0.0.1:8080/ && break; sleep 2; done")
    r = sh("sudo", "-u", "asterisk", "env", *[f"{k}={v}" for k, v in read_env().items()], "sh", "-c",
           f"cd {APP} && python3 -c 'import server; db=server.get_db(); server.apply_config(db, allow_empty=True)'")
    if r.returncode != 0:
        log(f"could not rebuild the phone system configuration: {r.stderr.strip()[-300:]}")
        return 1
    sh("systemctl", "restart", "asterisk")
    PENDING.unlink(missing_ok=True)
    log("phone system restarted with the new address")
    return 0


if __name__ == "__main__":
    sys.exit(main())
