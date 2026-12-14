#!/usr/bin/env python3
"""CurlyLine registration checker.

Usage: check-box <ext>

Shows whether a box is currently registered (reachable) and from what IP.
"""
import sys
import re
import subprocess


def main():
    if len(sys.argv) != 2:
        print("Usage: check-box <ext>")
        sys.exit(1)
    ext = sys.argv[1].strip()
    out = subprocess.run(["asterisk", "-rx", f"pjsip show endpoint {ext}"],
                         capture_output=True, text=True).stdout

    state = "unknown"
    contact = ""
    rtt = ""
    for line in out.splitlines():
        if "Endpoint:" in line and ext in line:
            m = re.search(r"(Not in use|Unavailable|Available|In use|Busy)", line)
            if m:
                state = m.group(1)
        if "Contact:" in line and "sip:" in line:
            cm = re.search(r"sip:[^ ;]+", line)
            if cm:
                contact = cm.group(0)
            rm = re.search(r"(\d+\.\d+)\s*$", line.strip())
            if rm:
                rtt = rm.group(1)

    if contact:
        print(f"ext {ext}: REGISTERED (state={state})")
        print(f"  contact: {contact}" + (f"  RTT {rtt}ms" if rtt else ""))
    else:
        print(f"ext {ext}: NOT registered (state={state}) — box hasn't checked in / pulled config yet")


if __name__ == "__main__":
    main()
