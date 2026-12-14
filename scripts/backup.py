#!/usr/bin/env python3
"""CurlyLine backup — snapshots DB + configs, keeps 14 local copies,
and emails an off-box copy via the existing Gmail API creds.

Run nightly via cron. Manual run: python3 backup.py
"""
import os
import subprocess
import json
import base64
import tarfile
import sqlite3
import tempfile
import urllib.request
import urllib.parse
import urllib.error
from pathlib import Path
from datetime import datetime
from email.message import EmailMessage

DATA = Path("/opt/curlyline/data")
DB = DATA / "curlyline.db"
GMAIL_CONFIG = DATA / "gmail-oauth.json"
BACKUP_DIR = DATA.parent / "backups"
LOG = Path("/var/log/curlyline-backup.log")
KEEP = 14

# Files to capture for a full restore (skip if missing).
EXTRA_FILES = [
    DATA / "provision-config.json",
    # gmail-oauth.json deliberately EXCLUDED — a backup must never carry the credential used
    # to deliver it (one mailbox compromise would otherwise = total system compromise).
    Path("/etc/asterisk/pjsip.conf"),
    Path("/etc/asterisk/extensions.conf"),
    Path("/etc/asterisk/voicemail.conf"),
    Path("/etc/asterisk/http.conf"),
    Path("/etc/asterisk/modules.conf"),
    Path("/etc/asterisk/pjsip_notify.conf"),
    Path("/etc/nginx/sites-available/curlyline-co"),
    Path("/etc/fail2ban/jail.local"),
    Path("/opt/curlyline/server.py"),
    # Rebuild bits — so a bare droplet can be brought back without DO snapshots:
    Path("/etc/systemd/system/curlyline-admin.service"),
    Path("/etc/cron.d/curlyline-monitor"),
    Path("/etc/cron.d/curlyline-backup"),
    Path("/usr/local/bin/onboard-box"),
    Path("/usr/local/bin/check-box"),
    Path("/usr/local/bin/resync-box"),
]


def gen_manifest():
    """A 'how to rebuild' manifest: versions + key packages to reinstall."""
    def run(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout.strip()
        except Exception as e:
            return f"(error: {e})"
    pkgs = run(["dpkg-query", "-W", "-f=${Package} ${Version}\n",
                "asterisk", "nginx", "certbot", "python3-certbot-nginx",
                "fail2ban", "sqlite3", "python3", "python3-pip"])
    return (
        "CurlyLine — REBUILD MANIFEST\n"
        f"Generated: {datetime.now():%Y-%m-%d %H:%M:%S}\n"
        f"Server: (see CURLYLINE_PUBLIC_IP)\n\n"
        f"Asterisk: {run(['asterisk', '-V'])}\n"
        f"Python:   {run(['python3', '--version'])}\n\n"
        "Service (curlyline-admin) runs:\n"
        "  /usr/bin/python3 -m uvicorn server:app --host 0.0.0.0 --port 8080\n"
        "  (WorkingDirectory=/opt/curlyline)\n\n"
        "Key packages to apt-install on a fresh droplet:\n"
        f"{pkgs}\n\n"
        "FastAPI deps: pip3 install fastapi uvicorn pydantic\n\n"
        "REBUILD STEPS: see docs/BUILD-GUIDE.md, 'Rebuilding from a backup'.\n"
        "TLDR: provision Ubuntu droplet -> apt install the packages above ->\n"
        "untar this backup over / -> systemctl daemon-reload + enable curlyline-admin ->\n"
        "certbot --nginx for the 3 hostnames -> point your DNS A records at the new IP.\n"
    )


def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] backup: {msg}"
    print(line)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def snapshot_db(dest):
    """Consistent copy of the live (WAL-mode) SQLite DB."""
    src = sqlite3.connect(str(DB))
    dst = sqlite3.connect(str(dest))
    with dst:
        src.backup(dst)
    src.close()
    dst.close()


def make_tarball():
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = BACKUP_DIR / f"curlyline-backup-{stamp}.tar.gz"
    with tempfile.TemporaryDirectory() as tmp:
        db_snap = Path(tmp) / "curlyline.db"
        snapshot_db(db_snap)
        manifest = Path(tmp) / "REBUILD-MANIFEST.txt"
        manifest.write_text(gen_manifest())
        with tarfile.open(path, "w:gz") as tar:
            tar.add(db_snap, arcname="data/curlyline.db")
            tar.add(manifest, arcname="REBUILD-MANIFEST.txt")
            for f in EXTRA_FILES:
                if f.exists():
                    tar.add(f, arcname=str(f).lstrip("/"))
            # scripts directory
            scripts = Path("/opt/curlyline/scripts")
            if scripts.exists():
                tar.add(scripts, arcname="opt/curlyline/scripts")
    return path


def rotate():
    backups = sorted(BACKUP_DIR.glob("curlyline-backup-*.tar.gz"))
    for old in backups[:-KEEP]:
        try:
            old.unlink()
            log(f"pruned {old.name}")
        except Exception as e:
            log(f"prune failed {old.name}: {e}")


def gmail_access_token(cfg):
    data = urllib.parse.urlencode({
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
        "refresh_token": cfg["refresh_token"],
        "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())["access_token"]


BACKUP_PASS_FILE = Path("/root/.backup_pass")

def _encrypt(src):
    # AES-256 (openssl enc, PBKDF2) with a passphrase kept only in /root/.backup_pass (mode 600)
    # and in the operator's password manager — so a leaked Gmail inbox yields an OPAQUE blob, not secrets.
    import subprocess
    enc = src.with_suffix(src.suffix + ".enc")
    subprocess.run(
        ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-salt",
         "-in", str(src), "-out", str(enc), "-pass", f"file:{BACKUP_PASS_FILE}"],
        check=True)
    return enc

def email_backup(path):
    if not GMAIL_CONFIG.exists():
        log("no gmail-oauth.json; off-box email skipped (local copy still saved)")
        return
    if not BACKUP_PASS_FILE.exists():
        # Fail SAFE: never email an UNENCRYPTED backup (it contains every cleartext secret).
        log("no /root/.backup_pass; off-box email skipped (refusing to email plaintext secrets)")
        return
    enc_path = None
    try:
        cfg = json.loads(GMAIL_CONFIG.read_text())
        token = gmail_access_token(cfg)
        enc_path = _encrypt(path)
        size_kb = enc_path.stat().st_size / 1024
        # Backups go to backup_to (a dedicated inbox); falls back to the alert address.
        dest = cfg.get("backup_to") or cfg["to"]
        msg = EmailMessage()
        msg["Subject"] = f"CurlyLine backup {enc_path.name} ({size_kb:.0f} KB, encrypted)"
        msg["From"] = cfg["from"]
        msg["To"] = dest
        msg.set_content(
            "Automated CurlyLine off-box backup attached (AES-256 encrypted).\n"
            "Decrypt: openssl enc -d -aes-256-cbc -pbkdf2 -in <file>.enc -out backup.tar.gz "
            "-pass pass:<backup passphrase from your password manager>\n"
        )
        msg.add_attachment(enc_path.read_bytes(), maintype="application",
                           subtype="octet-stream", filename=enc_path.name)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        req = urllib.request.Request(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
            data=json.dumps({"raw": raw}).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
        log(f"emailed off-box (encrypted) to {dest}: {enc_path.name} ({size_kb:.0f} KB)")
    except urllib.error.HTTPError as e:
        log(f"email failed: HTTP {e.code} {e.read().decode()[:200]}")
    except Exception as e:
        log(f"email failed: {e}")
    finally:
        try:
            if enc_path and enc_path.exists():
                enc_path.unlink()
        except Exception:
            pass


def main():
    path = make_tarball()
    log(f"created {path.name} ({path.stat().st_size/1024:.0f} KB)")
    rotate()
    email_backup(path)


if __name__ == "__main__":
    main()
