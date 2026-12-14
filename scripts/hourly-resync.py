#!/usr/bin/env python3
"""Server-driven hourly config pull (2026-07-20). The HT80x V2 on-box "Automatic Upgrade"
timer is unreliable across firmware/enum quirks (777 sat in Check-Every-Day mode and did
zero periodic pulls for hours). So we DRIVE the pull from the server instead: send a
grandstream-check-cfg SIP NOTIFY to every provision-capable box each hour. NOTIFY-triggered
fetch is proven reliable (outbound_auth answers the box's 401 challenge). This is the real
remote-recovery mechanism; the box timer is now just a backstop.
Cron: /etc/cron.d/curlyline-resync (hourly at :07). Logs to /var/log/curlyline-monitor.log.
"""
import sqlite3, subprocess, sys, time

DB = "/opt/curlyline/data/curlyline.db"

def main():
    db = sqlite3.connect(DB)
    rows = db.execute("SELECT id FROM phones WHERE mac != '' AND webrtc = 0 ORDER BY id").fetchall()
    db.close()
    exts = [r[0] for r in rows]
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    for ext in exts:
        try:
            subprocess.run(
                ["asterisk", "-rx", f"pjsip send notify grandstream-check-cfg endpoint {ext}"],
                capture_output=True, text=True, timeout=15,
            )
        except Exception as e:
            print(f"{stamp} resync {ext} ERROR {e}", flush=True)
    print(f"{stamp} hourly-resync sent check-cfg to {exts}", flush=True)

if __name__ == "__main__":
    main()
