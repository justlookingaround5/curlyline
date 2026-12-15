#!/usr/bin/env python3
"""CurlyLine box onboarding / standardization helper.

Usage: onboard-box <ext> <mac>

Sets the box's MAC, rotates its SIP + device-admin secrets, reloads Asterisk,
and prints the exact Config Server Path to type into the device's web UI.
Talks straight to the DB — no app login required.
"""
import os
import sys
import subprocess

if os.geteuid() == 0:
    os.execvp("sudo", ["sudo", "-u", "asterisk", "env",
                       *[f"{k}={v}" for k, v in os.environ.items() if k.startswith("CURLYLINE_")],
                       sys.executable, os.path.abspath(__file__), *sys.argv[1:]])
sys.path.insert(0, "/opt/curlyline")
import server


def main():
    if len(sys.argv) != 3:
        print("Usage: onboard-box <ext> <mac>")
        sys.exit(1)
    ext = sys.argv[1].strip()
    mac = sys.argv[2].lower().replace(":", "").replace("-", "").strip()

    db = server.get_db()
    try:
        phone = db.execute("SELECT * FROM phones WHERE id=?", (ext,)).fetchone()
        if not phone:
            print(f"X  No extension '{ext}' exists yet. Create it in the admin panel first.")
            sys.exit(1)

        new_sip = server.gen_sip_secret()
        # V2 firmware requires the admin password to contain upper + lower + a digit,
        # so regenerate until the generated one qualifies (unambiguous alphabet already
        # includes digits, so this loops at most a couple times).
        new_admin = server.gen_admin_pw()
        while not (any(c.isdigit() for c in new_admin)
                   and any(c.islower() for c in new_admin)
                   and any(c.isupper() for c in new_admin)):
            new_admin = server.gen_admin_pw()
        db.execute("UPDATE phones SET mac=?, sip_password=?, admin_pw=? WHERE id=?",
                   (mac, new_sip, new_admin, ext))
        # (removed 2026-07-21) do NOT reset the parent's app-login password to the device SIP
        # secret — coupled two trust domains and silently locked parents out on re-onboard.
        db.commit()
        server.apply_config(db)

        cfg = server.load_provision_config()
        base = cfg["provision_base_url"].rstrip("/")
        # NO trailing slash: the box appends /cfg<MAC>.xml itself; a trailing slash
        # makes a double-slash 404. NO scheme: the HTTPS dropdown supplies it.
        config_path = f"{base}/{cfg['provision_token']}".split("://", 1)[-1]

        bar = "=" * 62
        print(bar)
        print(f"  {phone['name']}   (ext {ext})   MAC {mac}")
        print(bar)
        print(f"  New SIP password    : {new_sip}")
        print(f"  Set box admin pw to : {new_admin}   (has a digit — V2 requires it)")
        print()
        print("  HT801 V2 (newer Vue web UI) — do these IN A BROWSER, in order:")
        print("  (headless can't clear the first-boot password lock — browser is reliable)")
        print()
        print("   1. Wait for a dial tone, then open  http://<box-LAN-IP>")
        print("      (find it:  arp -a | grep -i ec:74:d7 )")
        print("   2. Log in:  admin  /  the 8-char password ON THE BOX'S BOTTOM LABEL")
        print("      (NOT a shared password — each V2 box has its own printed one)")
        print(f"   3. When prompted, change the admin password to:  {new_admin}")
        print("      (this is REQUIRED — until it's changed, config silently reverts")
        print("       on reboot. Must have upper+lower+digit.)")
        print("   4. Upgrade/Provisioning page — set BOTH of these to HTTPS:")
        print("        - Firmware Upgrade Via : HTTPS")
        print("        - Config Upgrade Via   : HTTPS   <-- easy to miss, both needed")
        print(f"        - Config Server Path   : {config_path}")
        print("          (no https://, no trailing slash — the box adds them)")
        print("   5. Save -> Apply -> Reboot")
        print()
        print(f"   Then verify:  check-box {ext}   (should say REGISTERED)")
        print(bar)
    finally:
        db.close()

    # Auto-capture this change off-box (the monthly cron would otherwise miss it).
    print()
    print("  Backing up off-box...")
    try:
        r = subprocess.run(["python3", "/opt/curlyline/scripts/backup.py"],
                           capture_output=True, text=True, timeout=90)
        lines = [l for l in r.stdout.strip().splitlines() if l]
        print("  " + (lines[-1] if lines else "backup done"))
    except Exception as e:
        print(f"  (backup failed: {e} — run manually: python3 /opt/curlyline/scripts/backup.py)")


if __name__ == "__main__":
    main()
