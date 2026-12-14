"""clprovision — Grandstream provisioning template + per-box XML rendering.

Split out of server.py on 2026-09-06. server.py keeps the FastAPI app + routes and re-exports
these names, so `import server; server.apply_config(db)` in ops scripts keeps working.
"""
from clcore import (now_ts, DOMAIN)

PROVISION_TEMPLATE = """<?xml version="1.0" encoding="UTF-8" ?>
<gs_provision version="1">
<mac>{mac}</mac>
<config version="1">
<!-- Account 1 (FXS Port 1) -->
<P271>1</P271>
<P270>{name}</P270>
<P47>{sip_host}</P47>
<P35>{ext}</P35>
<P36>{ext}</P36>
<P34>{sip_password}</P34>
<P3>{name}</P3>
<!-- SIP Registration ON. P31 is a BOOLEAN (bench XML export 2026-07-20): we mis-fed it
     the server IP until then; the box coerced it to 1 so registration accidentally worked. -->
<P31>1</P31>
<!-- Register Expiration in MINUTES (P32). NOTE: P130 below is SIP TRANSPORT, not registration:
     it was mis-set to 30 here until 2026-07-15 (invalid enum value, boxes fell back to UDP). -->
<P32>{reg_expiry_min}</P32>
<!-- SIP Transport: 0=UDP 1=TCP 2=TLS -->
<P130>{transport_enum}</P130>{tls_extra}
{codecs}
<!-- Preferred DTMF: RFC2833 -->
<P73>101</P73>
<!-- Disable Account 2 -->
<P401>0</P401>
<!-- Admin password -->
<P2>{admin_pw}</P2>
<!-- NTP Server -->
<P30>pool.ntp.org</P30>
<!-- Automatic upgrade ON (P194=1), check interval P193 in MINUTES (min 60 => hourly).
     This is the remote-recovery safety net: box re-pulls config hourly on its own. -->
<P194>1</P194>
<!-- P22296 = the Automatic Upgrade key on V2 fw (P194 is V1-only, absent from device
     exports). Enum SETTLED EMPIRICALLY on the bench 2026-07-20 by setting the UI and
     exporting: 0=No, 1=Check at a Period of Time (every P193 min), 2=Check Every Day,
     3=Check Every Week. MUST be 1 for the hourly self-heal loop — we briefly served 2
     (a misread of an earlier export taken while the box was in Day mode) and the box
     visibly flipped to "Check Every Day" after pulling it. P194=1 above kept for V1. -->
<P22296>1</P22296>
<P193>1440</P193>
<!-- P238=0: always check firmware/provisioning at boot (later firmware may default to
     "Always Skip"); P4595=1: keep FXS Port 1 enabled (1.0.7.5+ flips its default to 0). -->
<P238>0</P238>
<P4595>1</P4595>
<!-- Firmware server = config server: we serve no firmware, so checks 404 harmlessly
     and the box can never auto-flash itself from grandstream.com -->
<P192>{provision_server}</P192>
<P237>{provision_server}</P237>
<!-- P212 (Upgrade Via) deliberately NOT served: enum conflicts between doc eras (V1 template
     says 4=FTPS, V2 web UI behaves as if 4=HTTPS). Omitting preserves the box's in-person
     browser-set HTTPS, which is proven working. Set Upgrade Via only ever via web UI/bench. -->
</config>
</gs_provision>"""

def record_provision(db, pid, secure):
    """Track that a box just fetched its config (and via which path)."""
    try:
        db.execute("UPDATE phones SET last_provisioned=?, provision_secure=? WHERE id=?",
                   (now_ts(), 1 if secure else 0, pid))
        db.commit()
    except Exception:
        pass


def build_provision_xml(phone, cfg, provision_server):
    from xml.sax.saxutils import escape as _xesc
    keys = phone.keys()
    admin_pw = phone["admin_pw"] if ("admin_pw" in keys and phone["admin_pw"]) else cfg["default_admin_pw"]
    # P237 (Config Server Path) is host+path only — no scheme (set by P212) and no
    # trailing slash (the box appends /cfg<MAC>.xml; a trailing slash → double-slash → 404).
    p237 = provision_server.split("://", 1)[-1].rstrip("/")
    # XML-escape free-text fields: an unescaped '&' in a name (e.g. "E & H") renders the
    # whole cfg malformed and the box silently applies nothing.
    # Per-phone SIP transport (phones.sip_transport). TLS values bench-measured on 777
    # 2026-07-20 (diff of device XML exports before/after the UI flip):
    #   P130=2 TLS · P47 must be the HOSTNAME:5091 (cert match; 5091 because T-Mobile keys
    #   its interference to 5060/5061) · P32=3 min registration · P2329=0 URI scheme "sip"
    #   (the "sips" default breaks the Telnyx UDP leg) · P52=2 NAT Traversal Keep-Alive ·
    #   P2397=1/P2398=20 SIP OPTIONS keepalive every 20s (max-lost stays default 3).
    transport = (phone["sip_transport"] if "sip_transport" in keys and phone["sip_transport"] else "udp").lower()
    if transport == "udpalt":
        # UDP on a NON-STANDARD server port to dodge T-Mobile Home Internet's SIP-ALG
        # (keyed to UDP 5060). Stateless UDP self-heals; no TLS connection to wedge or freeze.
        sip_host = cfg.get("sip_server_udpalt") or (cfg["sip_server"] + ":35777")
        reg_expiry_min, transport_enum = 2, 0
        tls_extra = "\n<!-- UDP-alt CGNAT keepalive + local SIP port off 5060 (T-Mobile source-port dodge; P40=Local SIP Port, revert to 5060 to undo) -->\n<P52>2</P52>\n<P84>20</P84>\n<P40>35777</P40>"
    elif transport == "tls":
        sip_host = cfg.get("sip_server_tls") or (DOMAIN + ":5091")
        reg_expiry_min, transport_enum = 3, 2
        tls_extra = (
            "\n<!-- TLS extras: see build_provision_xml -->"
            "\n<P2329>0</P2329>\n<P52>2</P52>\n<P2397>1</P2397>\n<P2398>20</P2398>"
        )
    else:
        sip_host = cfg["sip_server"]
        reg_expiry_min, transport_enum = 30, 0
        tls_extra = ""
    # Resilience standard (2026-08-03, RELIABILITY-PLAN): P-values bench-measured on 777
    # @ fw 1.0.13.5 (UI-set-then-export diff). Fleet-wide: P207/P208 remote syslog INFO to
    # the droplet (rsyslog imudp 514 -> /var/log/curlyline-atas.log); P1409=0 TR-069 OFF
    # (factory default phones home to acsguestb.gdms.cloud daily). V2-ONLY (gated by MAC:
    # meanings unverified on the V1 HT802 train): P21929=1 nightly reboot, P21930=hour
    # (staggered 3am/4am by ext parity) -- the recovery layer against the V2 freeze class.
    V2_MACS = {m.lower() for m in (cfg.get("v2_macs") or [])}
    resil = ("\n<!-- resilience standard: syslog + TR-069 off -->"
             "\n<P207>" + cfg["sip_server"] + "</P207>\n<P208>2</P208>\n<P1409>0</P1409>")
    if (phone["mac"] or "").lower() in V2_MACS:
        # (820 stress-canary no-reboot arm removed 2026-09-05 - soak concluded.)
        hour = 3 if int(phone["id"]) % 2 else 4
        resil += ("\n<!-- nightly reboot (V2 freeze insurance) -->"
                  "\n<P21929>1</P21929>\n<P21930>" + str(hour) + "</P21930>")
    tls_extra += resil
    # ---- Lean SIP offer, fleet-wide (2026-09-08; was 777-only since 2026-08-07) ----
    # Asterisk allows ulaw|alaw for every endpoint, yet a stock box advertises EIGHT payload
    # types (G722/G729/G726/iLBC/opus are pure waste, ~230B). At one house on T-Mobile that bloat pushed
    # the authenticated INVITE past T-Mobile's CGNAT fragment limit and broke outbound entirely.
    # The trimmed offer is correct for every box, so it is now the default; there is no
    # downside on a friendly ISP and it removes a whole failure class on a hostile one.
    # Vocoder slots: Choice 1-8 = P57,P58,P59,P60,P61,P62,P46,P98 (Grandstream's standard
    # mapping; every slot is mandatory, so unused ones hold PCMA duplicates, which the firmware
    # de-duplicates). Result: PCMU + PCMA + telephone-event.
    codecs = ("<!-- Audio Codecs: PCMU + PCMA only (lean offer; slots 3-8 = PCMA duplicates) -->\n"
              "<P57>0</P57>\n<P58>8</P58>\n<P59>8</P59>\n<P60>8</P60>\n"
              "<P61>8</P61>\n<P62>8</P62>\n<P46>8</P46>\n<P98>8</P98>")
    if (phone["mac"] or "").lower() in V2_MACS:
        # Header suppression (~202B) is bench-verified on the V2 1.0.13.5 template only
        # (P2338/P2339: 0=Default 1=No 2=Yes; P26058/P26059: 0=No 1=Yes). Kept V2-only until
        # a V1 export confirms the same P-numbers there.
        tls_extra += ("\n<!-- lean offer: drop unused SIP headers (Privacy / P-Preferred-Identity /"
                      "\n     P-Access-Network-Info / P-Emergency-Info) -->"
                      "\n<P2338>1</P2338>\n<P2339>1</P2339>"
                      "\n<P26058>0</P26058>\n<P26059>0</P26059>")
    return PROVISION_TEMPLATE.format(
        codecs=codecs,
        mac=phone["mac"], name=_xesc(phone["name"]), sip_server=cfg["sip_server"],
        ext=phone["id"], sip_password=phone["sip_password"],
        admin_pw=admin_pw, provision_server=p237,
        sip_host=sip_host, reg_expiry_min=reg_expiry_min,
        transport_enum=transport_enum, tls_extra=tls_extra,
    )
