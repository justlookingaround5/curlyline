"""cldialplan — pjsip.conf / extensions.conf generators and the guarded apply/reload.

Split out of server.py on 2026-09-06. server.py keeps the FastAPI app + routes and re-exports
these names, so `import server; server.apply_config(db)` in ops scripts keeps working.
"""
import os
import re
import shutil
import threading
import clcore
import clpeer
from clpstn import NON_US_CA_AREA_CODES
from clcore import (
    DEFAULT_TZ,
    EXTENSIONS_CONF,
    LAST_GOOD_EXT,
    LAST_GOOD_PJSIP,
    PJSIP_CONF,
    acmd,
    load_pstn_config,
    notify_admin_async,
    now_ts,
    pstn_forward_exts,
)

GATED = "curlyline-gated"   # see gen_extensions: post-gate entry points, no endpoint lands here

TRANSPORT_HEADER = "[transport-udp]\ntype=transport\nprotocol=udp\nbind=0.0.0.0\n\n[transport-tls]\ntype=transport\nprotocol=tls\nbind=0.0.0.0:5091\ncert_file=/etc/asterisk/keys/fullchain.pem\npriv_key_file=/etc/asterisk/keys/privkey.pem\nmethod=tlsv1_2\n\n[transport-udp-alt]\ntype=transport\nprotocol=udp\nbind=0.0.0.0:35777\n"  # TLS on NONSTANDARD 5091: T-Mobile Home Internet mangles SIP on 5060/5061 (777 fix, 2026-07-15)


# ============================================================
# Asterisk Config Generation
# ============================================================
def gen_telnyx_pjsip(pstn):
    # PSTN trunk (Telnyx) — credential registration. PHASE 1: registers the trunk and lands
    # inbound in [from-telnyx] (which does NOT yet route to family). No outbound dialplan exists,
    # so there is no path for any internal endpoint to dial out = no toll-fraud exposure.
    did = (pstn.get("did") or "").lstrip("+")
    user = pstn.get("sip_user") or ""
    pw = pstn.get("sip_password") or ""
    domain = pstn.get("sip_domain") or "sip.telnyx.com"
    return (
        f"\n[telnyx-auth]\ntype=auth\nauth_type=userpass\n"
        f"username={user}\npassword={pw}\n"
        f"\n[telnyx-aor]\ntype=aor\ncontact=sip:{domain}\nqualify_frequency=60\n"
        f"\n[telnyx]\ntype=endpoint\ntransport=transport-udp\ncontext=from-telnyx\n"
        f"disallow=all\nallow=ulaw\nallow=alaw\n"
        f"outbound_auth=telnyx-auth\naors=telnyx-aor\n"
        f"from_user={did}\nfrom_domain={domain}\n"
        f"direct_media=no\nrtp_symmetric=yes\nforce_rport=yes\nrewrite_contact=yes\n"
        f"\n[telnyx-identify]\ntype=identify\nendpoint=telnyx\nmatch={domain}\n"
        f"\n[telnyx-reg]\ntype=registration\ntransport=transport-udp\n"
        f"outbound_auth=telnyx-auth\nserver_uri=sip:{domain}\n"
        f"client_uri=sip:{user}@{domain}\ncontact_user={user}\n"
        f"retry_interval=60\nmax_retries=10000\nexpiration=600\nline=yes\nendpoint=telnyx\n"
        # 2026-09-05: Telnyx returned one transient 401 and Asterisk (default
        # auth_rejection_permanent=yes) STOPPED registering for 19h - inbound dead, no alert.
        # Keep retrying through 401/403 like any other failure; monitor.py also re-kicks it.
        f"auth_rejection_permanent=no\nfatal_retry_interval=30\nforbidden_retry_interval=30\n"
    )

def gen_pjsip(db):
    phones = db.execute("SELECT * FROM phones").fetchall()
    fwd_exts = pstn_forward_exts(db)
    # Behind a home router, every listener needs to know the public address.
    nat = clcore.nat_lines()
    s = [re.sub(r"(?m)^(bind=.*\n)", lambda m: m.group(1) + nat, TRANSPORT_HEADER) if nat else TRANSPORT_HEADER]
    for p in phones:
        if p["id"] in fwd_exts and not p["webrtc"]:
            # Virtual PSTN-forward ext (e.g. "Grandma Cell" 556): a dialable name only —
            # no SIP account is generated, so no device can ever register as it.
            continue
        is_webrtc = p["webrtc"]
        endpoint = (
            f"\n[{p['id']}]\ntype=endpoint\ncontext=curlyline\n"
            f"disallow=all\nallow=ulaw\nallow=alaw\n"
            f"auth={p['id']}-auth\naors={p['id']}\n"
            # outbound_auth: HT80x V2 boxes 401-challenge our check-sync NOTIFYs (SIP NOTIFY
            # Authentication is on by default); with this, PJSIP answers the challenge using
            # the box's own SIP creds and remote resync actually works. V1 boxes 200-and-ignore.
            f"outbound_auth={p['id']}-auth\n"
            f"direct_media=no\nrtp_symmetric=yes\nforce_rport=yes\nrewrite_contact=yes\n"
        )
        if is_webrtc:
            endpoint += "webrtc=yes\n"
        elif ("sip_transport" in p.keys()) and p["sip_transport"] == "udpalt":
            endpoint += "transport=transport-udp-alt\n"
        ip_acl = p["ip_acl"] if "ip_acl" in p.keys() else ""
        if ip_acl and not is_webrtc:
            # Pin this endpoint to its home IP(s): a leaked SIP credential is useless from
            # anywhere else. Update phones.ip_acl if the family ISP rotates (monitor alerts).
            endpoint += "deny=0.0.0.0/0.0.0.0\n"
            for ip in ip_acl.split(","):
                endpoint += f"permit={ip.strip()}\n"
        s.append(
            endpoint +
            f"\n[{p['id']}-auth]\ntype=auth\nauth_type=userpass\n"
            f"username={p['id']}\npassword={p['sip_password']}\n"
            f"\n[{p['id']}]\ntype=aor\nmax_contacts=1\nqualify_frequency=30\nqualify_timeout=8.0\n"  # 8s: T-Mobile RTT spikes to 8.5s made 777 flap false-Unavailable (healthy boxes answer in 50ms, unaffected)
            f"remove_existing=yes\n"
            # ATA expiry caps (bench plan 2026-07-20): TLS-phase boxes register every
            # ~3 min so a TMHI NAT rebind is detected fast; WebRTC keeps stock expiry.
            + ("" if is_webrtc else "maximum_expiration=300\nminimum_expiration=60\n")
        )
    pstn = load_pstn_config(db)
    if pstn.get("enabled"):
        s.append(gen_telnyx_pjsip(pstn))
    s.append(clpeer.gen_peers_pjsip(db))
    return "".join(s)

def gen_extensions(db):
    phones = db.execute("SELECT * FROM phones").fetchall()
    speed_dials = db.execute("SELECT * FROM speed_dials").fetchall()
    quiet_hours = db.execute("SELECT * FROM quiet_hours").fetchall()
    now = now_ts()
    snooze_rows = db.execute("SELECT * FROM snooze WHERE expires > ?", (now,)).fetchall()
    snoozed_ids = {r["phone_id"] for r in snooze_rows}
    # Active pairs, both directions, loaded ONCE (was a get_allowed_targets query per
    # (caller, callee) pair = ~N^2 queries per regen).
    active_pairs = set()
    for r in db.execute("SELECT phone_a, phone_b FROM connections WHERE status='active'").fetchall():
        active_pairs.add((r["phone_a"], r["phone_b"]))
        active_pairs.add((r["phone_b"], r["phone_a"]))

    phone_map = {p["id"]: dict(p) for p in phones}
    qh_map = {q["phone_id"]: dict(q) for q in quiet_hours}
    # Callers a parent has marked "still rings during quiet hours", per phone. Internal
    # callers are stored by extension, approved outside callers by their last 10 digits.
    # A row only ever takes effect for a caller who is ALSO allowed to ring that phone.
    through = {}
    try:
        for r in db.execute("SELECT phone_id, caller FROM quiet_exceptions").fetchall():
            through.setdefault(r["phone_id"], set()).add(r["caller"])
    except Exception:
        through = {}
    fam_tz = {f["id"]: ((f["timezone"] if "timezone" in f.keys() else None) or DEFAULT_TZ)
              for f in db.execute("SELECT * FROM families").fetchall()}

    # PSTN trunk config. pstn_fwd_map is EMPTY unless outbound is enabled, so when off the
    # dialplan below is byte-identical to the pre-trunk version (verified no-op).
    pstn = load_pstn_config(db)
    pstn_did = (pstn.get("did") or "").lstrip("+")
    fwd_exts = pstn_forward_exts(db)
    pstn_fwd_map = {}
    if pstn.get("outbound_enabled"):
        try:
            pstn_fwd_map = {r["ext"]: r["cell"] for r in db.execute("SELECT ext, cell FROM pstn_forward").fetchall()}
        except Exception:
            pstn_fwd_map = {}
    # Virtual forward exts (no device, webrtc=0): while outbound is staged OFF they must play
    # not-in-service rather than Dial a SIP endpoint that gen_pjsip deliberately doesn't emit.
    virtual_exts = {e for e in fwd_exts if e in phone_map and not phone_map[e].get("webrtc")}

    lines = ["[curlyline]"]
    lines.append("; Direct dial with permissions, snooze, and quiet hours")
    # 2026-12-08: the post-gate entry points ({ext}-ok / {ext}-ring) live in their OWN context.
    # Every box dials into [curlyline]; while the entry points sat there too, anything that
    # could send a SIP INVITE with a box's credentials (a softphone, not an analog handset)
    # could dial "111-ok" or "111-ring" directly and skip the permission gate, quiet hours, or
    # ring another family's saved cell out the trunk. No endpoint has GATED as its context, so
    # the only way in is a Goto from a gate that already passed.
    gated = [f"[{GATED}]", "; Post-gate entry points. Reached ONLY by Goto from [curlyline] / [from-telnyx]."]

    # Emergency-dial honesty: these are internal-only phones and CANNOT reach 911. Without
    # this, dialing 911 fell through to the invalid handler and played "not in service" — a
    # dangerous, confusing silence for a kid in trouble. Answer and say so plainly instead.
    # (Real E911 routing via the trunk is a deliberate opt-in, not enabled here.)
    # NOTE: only non-extension emergency strings — 112 is a real ext (do not add it here).
    for _em in ("911", "999", "933"):
        lines.append(f"exten => {_em},1,Answer()")
        lines.append(f"exten => {_em},n,Wait(1)")
        lines.append(f"exten => {_em},n,Playback(curlyline-no-911)")
        lines.append(f"exten => {_em},n,Playback(curlyline-no-911)")
        lines.append(f"exten => {_em},n,Hangup()")

    # Per-line PSTN dial-out ("9 for outside line") — intended for
    # grandparent/adult lines (phones.pstn_dialout=1). Gated per-endpoint exactly like
    # connection permissions; everything else keeps ZERO trunk reach. Bounded by the
    # Telnyx account caps (US/CA only, $5/day, 2ch). Deliberately NO E911 (a deliberate
    # choice): 9911 gets the same honest no-911 message as 911 above.
    dialout_ids = [p["id"] for p in phones
                   if "pstn_dialout" in p.keys() and p["pstn_dialout"]]
    if dialout_ids and pstn.get("outbound_enabled"):
        lines.append("exten => 9911,1,Answer()")
        lines.append("exten => 9911,n,Wait(1)")
        lines.append("exten => 9911,n,Playback(curlyline-no-911)")
        lines.append("exten => 9911,n,Playback(curlyline-no-911)")
        lines.append("exten => 9911,n,Hangup()")
        for pat, tail in (("_9NXXNXXXXXX", "+1${EXTEN:1}"), ("_91NXXNXXXXXX", "+${EXTEN:1}")):
            first = True
            for did_ in dialout_ids:
                pri = "1" if first else "n"
                lines.append(f'exten => {pat},{pri},GotoIf($["${{CHANNEL(endpoint)}}" = "{did_}"]?do_{did_})')
                first = False
            # Not a dial-out box: no outside line.
            lines.append(f"exten => {pat},n,Playback(ss-noservice)")
            lines.append(f"exten => {pat},n,Hangup()")
            # Per-box entry: apply THAT box's own enabled quiet-hours window to outbound
            # (kids' boxes are gated at night; adults with quiet-hours disabled always pass).
            for did_ in dialout_ids:
                q = qh_map.get(did_)
                ignore_qh = bool(phone_map[did_].get("dialout_ignore_qh"))
                if q and q.get("enabled") and not ignore_qh:
                    qtz = fam_tz.get(phone_map[did_].get("family_id"), DEFAULT_TZ)
                    # GotoIfTime matches during ALLOWED (daytime) hours -> proceed; else quiet msg.
                    lines.append(f"exten => {pat},n(do_{did_}),GotoIfTime({q['end']}-{q['start']},*,*,*,{qtz}?dialout)")
                    lines.append(f"exten => {pat},n,Answer()")
                    lines.append(f"exten => {pat},n,Playback(curlyline-quiet-outbound)")
                    lines.append(f"exten => {pat},n,Hangup()")
                else:
                    lines.append(f"exten => {pat},n(do_{did_}),Goto(dialout)")
            # Shared outbound path + graceful all-lines-busy handling (Telnyx channel limit
            # -> CONGESTION/BUSY/CHANUNAVAIL -> built-in busy prompt instead of dead air).
            # Premium NANPA is refused in-dialplan (area code 900, exchange 976) rather than
            # trusting the Telnyx caps alone — belt and suspenders for a $3.99/min mistake.
            # Area code 911 (a kid mashing 9911 + extra digits matches these patterns, NOT
            # the exact 9911 exten) gets the same no-911 honesty message as bare 911, per
            # the policy above — never trunk signaling that sounds like a busy circuit.
            ac = 1 if pat == "_9NXXNXXXXXX" else 2  # digits before the area code (9 vs 91)
            lines.append(f'exten => {pat},n(dialout),GotoIf($["${{EXTEN:{ac}:3}}" = "911"]?no911)')
            lines.append(f'exten => {pat},n,GotoIf($["${{EXTEN:{ac}:3}}" = "900" | "${{EXTEN:{ac + 3}:3}}" = "976"]?premium)')
            # +1 area codes outside the US and Canada bill as international: refuse them too.
            lines.append(f'exten => {pat},n,GotoIf($[${{REGEX("{"|".join(sorted(NON_US_CA_AREA_CODES))}" ${{EXTEN:{ac}:3}})}}]?premium)')
            lines.append(f"exten => {pat},n,Set(CALLERID(num)={pstn_did})")
            lines.append(f"exten => {pat},n,Dial(PJSIP/{tail}@telnyx,60)")
            lines.append(f'exten => {pat},n,GotoIf($["${{DIALSTATUS}}" = "CONGESTION" | "${{DIALSTATUS}}" = "BUSY" | "${{DIALSTATUS}}" = "CHANUNAVAIL"]?busy)')
            lines.append(f"exten => {pat},n,Hangup()")
            lines.append(f"exten => {pat},n(busy),Answer()")
            lines.append(f"exten => {pat},n,Playback(all-circuits-busy-now)")
            lines.append(f"exten => {pat},n,Hangup()")
            lines.append(f"exten => {pat},n(premium),Answer()")
            lines.append(f"exten => {pat},n,Playback(ss-noservice)")
            lines.append(f"exten => {pat},n,Hangup()")
            lines.append(f"exten => {pat},n(no911),Answer()")
            lines.append(f"exten => {pat},n,Wait(1)")
            lines.append(f"exten => {pat},n,Playback(curlyline-no-911)")
            lines.append(f"exten => {pat},n,Playback(curlyline-no-911)")
            lines.append(f"exten => {pat},n,Hangup()")

    # Inbound (Phase 3) bookkeeping: which extensions a PSTN caller may be routed to, and
    # whether each currently has a `{ext}-ok` entry point (absent when snoozed / no callers).
    inbound_has_ok = {}

    # Phones on linked servers, dialable as local extensions by the phones allowed to.
    lines += clpeer.gen_alias_dialplan(db)
    peer_callees = clpeer.peer_inbound_exts(db)

    for p in phones:
        pid = p["id"]
        qh = qh_map.get(pid)
        qh_enabled = qh and qh.get("enabled")
        currently_snoozed = pid in snoozed_ids

        allowed_callers = [o["id"] for o in phones if o["id"] != pid and (o["id"], pid) in active_pairs]

        if pid in virtual_exts and not pstn.get("outbound_enabled"):
            lines.append(f"exten => {pid},1,Playback(ss-noservice)")
            lines.append(f"exten => {pid},n,Hangup()")
            inbound_has_ok[pid] = False
        elif not allowed_callers and pid not in peer_callees:
            # A real number that nobody is connected to yet: say so, instead of the
            # "not in service" recording that makes a child think the phone is broken.
            lines.append(f"exten => {pid},1,Answer()")
            lines.append(f"exten => {pid},n,Playback(curlyline-not-connected)")
            lines.append(f"exten => {pid},n,Hangup()")
            inbound_has_ok[pid] = False
        elif currently_snoozed:
            lines.append(f"exten => {pid},1,Answer()")
            lines.append(f"exten => {pid},n,Playback(curlyline-do-not-disturb)")
            lines.append(f"exten => {pid},n,Hangup()")
            inbound_has_ok[pid] = False
        else:
            inbound_has_ok[pid] = True
            priority = 1
            for caller in allowed_callers:
                # A caller marked "still rings during quiet hours" skips the time check.
                entry = f"{pid}-ring" if (qh_enabled and caller in through.get(pid, ())) else f"{pid}-ok"
                lines.append(f'exten => {pid},{priority},GotoIf($["${{CHANNEL(endpoint)}}" = "{caller}"]?{GATED},{entry},1)')
                priority += 1
                if caller in phone_map and phone_map[caller].get("webrtc"):
                    lines.append(f'exten => {pid},{priority},GotoIf($["${{CHANNEL(endpoint)}}" = "{caller}-webrtc"]?{GATED},{entry},1)')
                    priority += 1
            lines.append(f"exten => {pid},{priority},Answer()")
            lines.append(f"exten => {pid},{priority+1},Playback(curlyline-not-connected)")
            lines.append(f"exten => {pid},{priority+2},Hangup()")

            if qh_enabled:
                qtz = fam_tz.get(phone_map[pid].get("family_id"), DEFAULT_TZ)
                gated.append(f"exten => {pid}-ok,1,GotoIfTime({qh['end']}-{qh['start']},*,*,*,{qtz}?{pid}-ring,1)")
                gated.append(f"exten => {pid}-ok,2,Answer()")
                gated.append(f"exten => {pid}-ok,3,Playback(curlyline-quiet-hours)")
                gated.append(f"exten => {pid}-ok,4,Hangup()")
            else:
                gated.append(f"exten => {pid}-ok,1,Noop(No quiet hours)")

            ring_label = f"{pid}-ring" if qh_enabled else f"{pid}-ok"
            ring_priority = 1 if qh_enabled else 2

            fwd_cell = pstn_fwd_map.get(pid)
            fwd_digits = "".join(c for c in (fwd_cell or "") if c.isdigit())[-10:]
            if fwd_cell and (fwd_digits[:3] in ("900", "911") or fwd_digits[3:6] == "976"):
                # Defense in depth: normalize_cell refuses premium/emergency numbers at the
                # API, but a row that somehow predates that guard must never become a
                # kid-dialable trunk route. Generate a dead end instead of a Dial.
                gated.append(f"exten => {ring_label},{ring_priority},Playback(ss-noservice)")
                ring_priority += 1
                gated.append(f"exten => {ring_label},{ring_priority},Hangup()")
            elif fwd_cell:
                # PSTN-forward extension (Phase 2): dialing this ext rings the parent's cell
                # out the Telnyx trunk, with outbound caller ID = our DID. Inherits the
                # permission + quiet-hours gating above for free.
                gated.append(f"exten => {ring_label},{ring_priority},Set(CALLERID(num)={pstn_did})")
                ring_priority += 1
                gated.append(f"exten => {ring_label},{ring_priority},Dial(PJSIP/{fwd_cell}@telnyx,60)")
                ring_priority += 1
                gated.append(f"exten => {ring_label},{ring_priority},Hangup()")
            else:
                # (removed 2026-07-20: dead System(curl .../api/internal/push-notify &) on every
                # ring — that route never existed, so it 404d per call and added a dialplan step.)
                dial_target = f"PJSIP/{pid}"
                if phone_map[pid].get("webrtc"):
                    dial_target += f"&PJSIP/{pid}-webrtc"
                gated.append(f"exten => {ring_label},{ring_priority},Dial({dial_target},30)")
                ring_priority += 1
                # Honest no-answer handling: the {pid}@curlyline mailboxes were never
                # provisioned (voicemail.conf has no boxes), so VoiceMail() was a dead letter
                # drop — the caller heard a prompt but nobody could ever retrieve it. Tell the
                # caller nobody was available instead of silently swallowing the message.
                gated.append(f"exten => {ring_label},{ring_priority},Playback(vm-nobodyavail)")
                ring_priority += 1
                gated.append(f"exten => {ring_label},{ring_priority},Hangup()")

    lines.append("")
    lines.append("; Speed dials")
    for sd in sorted(speed_dials, key=lambda x: x["digit"]):
        lines.append(f"exten => {sd['digit']},1,Goto({sd['target']},1)")

    lines += ["", "; Invalid", "exten => i,1,Playback(ss-noservice)", "exten => i,n,Hangup()"]
    lines += [""] + gated

    if pstn.get("enabled") and not pstn.get("inbound_enabled"):
        # PHASE 1: trunk is registered, but inbound PSTN calls are NOT routed to family yet —
        # they are answered and hung up. Outbound routing (the toll-fraud surface) is not present.
        lines += [
            "",
            "; ===== PSTN trunk (Telnyx) inbound — PHASE 1: registered, NOT routing to family yet =====",
            "[from-telnyx]",
            "exten => _[+0-9].,1,NoOp(PSTN inbound from ${CALLERID(num)} to ${EXTEN} - trunk live, routing not yet enabled)",
            "exten => _[+0-9].,n,Hangup()",
            "exten => s,1,Hangup()",
            "exten => i,1,Hangup()",
        ]
    elif pstn.get("enabled") and pstn.get("inbound_enabled"):
        # PHASE 3: whitelisted PSTN callers are answered, listen 5s for a 3-digit extension
        # (saved contacts use pause-dialing, e.g. +15555550123,,111), prompted once if silent,
        # then dropped into the extension's `-ok` entry — quiet hours / snooze still apply,
        # only the caller-identity gate (which a PSTN caller can't satisfy) is bypassed.
        # SECURITY INVARIANTS: caller-ID values never reach System()/shell; unknown callers
        # get an immediate hangup; only physical (non-WebRTC, non-forwarded) extensions in the
        # caller's allowed list are reachable, so inbound can never loop back out the trunk.
        try:
            wl_rows = [dict(r) for r in db.execute(
                "SELECT cell, name, family_id, allowed_exts FROM pstn_whitelist ORDER BY cell"
            ).fetchall()]
        except Exception:
            wl_rows = []
        routable = {
            pid for pid, p in phone_map.items()
            if not p.get("webrtc") and pid not in fwd_exts
        }
        lines += [
            "",
            "; ===== PSTN trunk (Telnyx) inbound — PHASE 3: whitelist + 3-digit extension routing =====",
            "[from-telnyx]",
            "exten => _[+0-9].,1,NoOp(PSTN inbound from ${CALLERID(num)} to ${EXTEN})",
        ]
        # Resolve each row ONCE. A row that grants no currently-routable extension is not a
        # whitelist entry at all and must appear in NEITHER pass — otherwise the caller is
        # still matched, Answer()ed and prompted before being dropped (a billed leg, one of
        # only two Telnyx channels, and an oracle telling a revoked caller they are still known).
        # Key each block on the NUMBER rather than the list index: index keys renumber every
        # block below an insert/delete, and a caller sitting in the Read() window during a
        # `dialplan reload` resumes at the same (exten,priority) in the rebuilt context — i.e.
        # inside a DIFFERENT caller's block. seen10 guards against two rows sharing a last-10,
        # which under a number-derived key would splice two blocks into one.
        wl_eff, seen10 = [], set()
        for w in wl_rows:
            last10 = "".join(c for c in (w.get("cell") or "") if c.isdigit())[-10:]
            if len(last10) != 10 or last10 in seen10:
                continue
            allowed = [e.strip() for e in (w.get("allowed_exts") or "").split(",") if e.strip()]
            allowed = [e for e in dict.fromkeys(allowed) if e in phone_map and e in routable]
            if not allowed:
                continue
            seen10.add(last10)
            wl_eff.append((last10, allowed, w))

        for last10, _allowed, _w in wl_eff:
            lines.append(f'exten => _[+0-9].,n,GotoIf($["${{CALLERID(num):-10}}" = "{last10}"]?wl{last10},1)')
        lines += [
            "exten => _[+0-9].,n,NoOp(PSTN inbound REJECTED - caller not whitelisted)",
            "exten => _[+0-9].,n,Hangup()",
        ]
        for last10, allowed, w in wl_eff:
            key = f"wl{last10}"
            safe_name = "".join(c for c in (w.get("name") or "") if c.isalnum() or c in " -_")
            # Single-target fast path (2026-08-10): a caller whose grant reaches exactly ONE
            # extension shouldn't need to know a code — 3s of silence auto-rings it. Callers
            # with the pause-dial contact (,,777) still land in the same Read and route as
            # before; multi-target callers keep the full 5s listen + prompt flow.
            solo = allowed[0] if len(allowed) == 1 else None
            lines += [
                f"exten => {key},1,NoOp(Whitelisted PSTN caller: {safe_name})",
                f"exten => {key},n,Answer()",
                f"exten => {key},n,Read(CLEXT,silence/1,3,,1,{3 if solo else 5})",
                f"exten => {key},n(check),NoOp(Requested extension: ${{CLEXT}})",
            ]
            def _entry(e, _l10=last10):
                q_ = qh_map.get(e)
                return f"{e}-ring" if (q_ and q_.get("enabled") and _l10 in through.get(e, ())) else f"{e}-ok"
            for e in allowed:
                if inbound_has_ok.get(e):
                    lines.append(f'exten => {key},n,GotoIf($["${{CLEXT}}" = "{e}"]?{GATED},{_entry(e)},1)')
                else:
                    # Exists but currently snoozed / unroutable: silent hangup, same as internal.
                    lines.append(f'exten => {key},n,GotoIf($["${{CLEXT}}" = "{e}"]?quiet,1)')
            if solo:
                solo_tgt = f"{GATED},{_entry(solo)},1" if inbound_has_ok.get(solo) else "quiet,1"
                lines.append(f'exten => {key},n,GotoIf($["${{CLEXT}}" = ""]?{solo_tgt})')
            lines += [
                f'exten => {key},n,GotoIf($["${{CLPROMPTED}}" = "1"]?bye)',
                f"exten => {key},n,Set(CLPROMPTED=1)",
                f"exten => {key},n,Read(CLEXT,enter-curlyline-extension,3,,1,8)",
                f'exten => {key},n,GotoIf($["${{CLEXT}}" != ""]?check)',
                f"exten => {key},n(bye),Playback(ss-noservice)",
                f"exten => {key},n,Hangup()",
            ]
        lines += [
            "exten => quiet,1,Playback(curlyline-do-not-disturb)",
            "exten => quiet,n,Hangup()",
            "exten => s,1,Hangup()",
            "exten => i,1,Hangup()",
        ]
    lines += clpeer.gen_peers_dialplan(db, inbound_has_ok, GATED)
    return "\n".join(lines)

_config_lock = threading.Lock()

# Set when an Asterisk reload could not be confirmed, so the next apply_config forces one
# even though the file on disk is already up to date.
_reload_pending = {"pjsip": False, "ext": False}

def _atomic_write_if_changed(path, content, last_good=None):
    # Write via a temp file + os.replace so a concurrent reader/reload never sees a
    # half-written config. Returns True only if the file actually changed. The outgoing
    # file is kept as `last_good` so _guarded_reload can put it back.
    try:
        if path.exists() and path.read_text() == content:
            return False
    except Exception:
        pass
    if last_good is not None and path.exists():
        try:
            shutil.copyfile(str(path), str(last_good))
        except Exception as e:
            print(f"apply_config: could not keep last-good copy of {path.name}: {e}", flush=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content)
    os.replace(str(tmp), str(path))
    return True

def _exten_count_one(context):
    # Extensions loaded in a context, 0 if the context vanished, None if the CLI didn't answer.
    out = acmd(f"dialplan show {context}")
    if out.startswith("Error:"):
        return None
    if "no existence" in out.lower():
        return 0
    m = re.search(r"(\d+) extensions? \(", out)
    return int(m.group(1)) if m else None

def _exten_count():
    # Family dialplan size across BOTH contexts. Summed so that moving extensions between the
    # two (as the 2026-12-08 split did) is not mistaken for a shrunken plan and rolled back.
    a = _exten_count_one("curlyline")
    if a is None:
        return None
    b = _exten_count_one(GATED)
    return a + (b or 0)

def _endpoint_count():
    out = acmd("pjsip show endpoints")
    if out.startswith("Error:"):
        return None
    # Phones only: the header row, the trunk and linked servers are not part of the fleet
    # this check protects, and unlinking the only peer must not look like a collapse.
    return len(re.findall(r"^\s*Endpoint:\s+(?!peer-|telnyx|<)\S+", out, re.M))

def _guarded_reload(kind, path, reload_cmd, count_fn, last_good, expected=None):
    """1.3: reload, then compare what Asterisk actually loaded against what it had before.
    A drop of more than half means the generator shipped a near-empty plan to every family
    at once; put the previous file back and reload again. Returns True when the reload
    itself could not be confirmed (caller keeps it pending), False otherwise."""
    before = count_fn()
    out = acmd(reload_cmd)
    if out.startswith("Error:"):
        return True
    after = count_fn()
    # When the caller knows how many entries the NEW file holds, judge the reload against that:
    # removing most of the phones on purpose (a family leaving, a restore) is not a collapse,
    # and treating it as one would restore the old file on every later change, forever.
    baseline = before if expected is None else expected
    if baseline and after is not None and after < baseline * 0.5:
        msg = f"{kind} reload left {after} loaded where {baseline} were expected (was {before})"
        try:
            if last_good.exists():
                shutil.copyfile(str(last_good), str(path))
                acmd(reload_cmd)
                msg += "; restored the previous config and reloaded"
            else:
                msg += "; NO last-good copy to restore"
        except Exception as e:
            msg += f"; rollback FAILED: {e}"
        print("apply_config ROLLBACK: " + msg, flush=True)
        notify_admin_async("CurlyLine: PBX config ROLLED BACK",
                           msg + "\n\nThe database change that produced it is still in place, so the next "
                           "apply will try again. Check `journalctl -u curlyline-admin` and the generator.")
    return False

def _live_has_phones():
    # Phone endpoints are the ones in the [curlyline] context; trunk and linked-server
    # endpoints use their own contexts and do not count.
    try:
        return bool(re.search(r"^context=curlyline$", PJSIP_CONF.read_text(), re.M))
    except Exception:
        return True   # unreadable: assume a live fleet and stay cautious

def apply_config(db, allow_empty=False, emptied=False):
    # emptied: the caller has just deliberately removed the last phone, so an endpoint-free
    # file is the correct result and the previous phone must not stay registered.
    # allow_empty lets a server with no phones yet write its configuration (first-time setup,
    # and linking or unlinking another server before any phone exists). It is ignored once the
    # live file has phone endpoints, so it can never de-register a working fleet.
    # Serialize regen+reload across request threads AND the background checker so two
    # writers can't interleave and truncate a live config (blast radius = all families).
    # Skip the Asterisk reload entirely when nothing actually changed (a snooze toggle that
    # produced byte-identical output shouldn't reload the PBX for everyone).
    with _config_lock:
        try:
            new_pjsip = gen_pjsip(db)
            new_ext = gen_extensions(db)
        except Exception as e:
            print(f"apply_config ABORT (generation failed; keeping live config): {e}", flush=True)
            return
        # Safety floor: never install a near-empty pjsip.conf. If a DB read ever returns empty
        # mid-regen, writing TRANSPORT_HEADER-only + reloading would DE-REGISTER the whole fleet.
        if "type=endpoint" not in new_pjsip and not emptied and not (allow_empty and not _live_has_phones()):
            print("apply_config ABORT: generated pjsip.conf has no endpoints — refusing to de-register the fleet", flush=True)
            return
        # Reload ONLY the subsystem whose file actually changed (snooze/quiet/connection edits
        # touch only extensions.conf, so they no longer needlessly re-parse every PJSIP endpoint).
        p_changed = _atomic_write_if_changed(PJSIP_CONF, new_pjsip, LAST_GOOD_PJSIP)
        e_changed = _atomic_write_if_changed(EXTENSIONS_CONF, new_ext, LAST_GOOD_EXT)
        if p_changed or _reload_pending["pjsip"]:
            _reload_pending["pjsip"] = _guarded_reload(
                "pjsip", PJSIP_CONF, "pjsip reload", _endpoint_count, LAST_GOOD_PJSIP,
                expected=len(re.findall(r"^context=curlyline$", new_pjsip, re.M)))
        if e_changed or _reload_pending["ext"]:
            # Fire-and-forget was a silent-desync trap: a reload that timed out left the file,
            # the DB and the UI all saying "approved" while the running dialplan still rejected
            # the caller — and because the file already matched, no later apply_config ever
            # retried. Only acmd's own timeout/exception sets the flag, so there is no
            # false-positive retry loop.
            _reload_pending["ext"] = _guarded_reload("dialplan", EXTENSIONS_CONF, "dialplan reload", _exten_count, LAST_GOOD_EXT)
            if _reload_pending["ext"]:
                print("apply_config WARN: dialplan reload could not be confirmed — the DB and "
                      "the PBX are out of sync; retrying on the next config change", flush=True)

