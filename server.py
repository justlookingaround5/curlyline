#!/usr/bin/env python3
"""
Curly Line Admin v6 — FastAPI Backend (SQLite)
Snooze, connections, requests/invites, last seen, quiet hours.
"""

import re
import secrets
import time
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

# Per-family timezone (2026-07-21). Server runs Central; ~everyone is Eastern, so quiet
# hours / 'until morning' snooze / the dialplan time gate were all ~1h off for real families.
# Time is now evaluated in each family's own zone. Default Eastern (80%+ of phones).
from typing import List

from fastapi import FastAPI, HTTPException, Depends, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from clcore import (
    DEFAULT_TZ,
    SESSION_ABS_MAX,
    SESSION_IDLE_MAX,
    _is_bcrypt,
    _norm_transport,
    cached_trunk_status,
    conn_pair,
    delete_session,
    find_session,
    new_session,
    token_hash,
    STATIC_DIR,
    acmd,
    connectable_phone_ids,
    create_family_connections,
    family_invite_code,
    gen_admin_pw,
    gen_sip_secret,
    get_cached_status,
    get_call_history,
    get_connected_phones,
    get_connection,
    get_db,
    get_family,
    get_family_phone_ids,
    get_family_phones,
    get_snooze_info,
    get_tomorrow_morning,
    get_user_family_id,
    get_user_phones,
    hp,
    load_provision_config,
    load_pstn_config,
    notify_admin_async,
    now_ts,
    phone_tz_name,
    pstn_forward_exts,
    save_provision_config,
    verify_pw,
)
from cldialplan import (apply_config)
# Re-exports for ops scripts that do `import server` (onboard-box.py, ad-hoc python3 on the droplet).
from cldialplan import gen_pjsip, gen_extensions, TRANSPORT_HEADER  # noqa: F401
from clprovision import PROVISION_TEMPLATE  # noqa: F401
from clcore import get_status, get_trunk_status, DATA_DIR, DB_PATH, DOMAIN, APP_URL  # noqa: F401
from clprovision import (
    build_provision_xml,
    record_provision,
)
from clpstn import (
    all_physical_exts,
    family_physical_exts,
    merge_wl_exts,
    next_contact_ext,
    next_free_block,
    normalize_cell,
    purge_ext_from_whitelist,
    wl_exts,
    wl_live_exts,
    wl_log,
    wl_scope,
)

app = FastAPI(title="Curly Line Admin")
# CL-08: restrict CORS to our own origins (the app/landing pages call the API same-origin,
# so this changes nothing for us but stops arbitrary sites from invoking the API cross-origin).
app.add_middleware(
    CORSMiddleware,
    allow_origins=[APP_URL, f"https://{DOMAIN}", f"https://www.{DOMAIN}"],
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def _security_headers(request, call_next):
    # Token lives in localStorage; add the cheap browser hardening (no CSP — the app
    # uses inline <script>/<style> and would break under a strict policy).
    resp = await call_next(request)
    # nginx already sets X-Frame-Options / X-Content-Type-Options / Referrer-Policy;
    # only add HSTS here (the one it lacks) to avoid conflicting duplicate headers.
    resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return resp

# --- simple in-memory abuse limiters (single uvicorn worker) ---
def _client_ip(request):
    # X-Real-IP is set by nginx to the connecting address and overwrites anything the client
    # sent. X-Forwarded-For is NOT used: nginx appends to it, so its first element is whatever
    # the client typed, which let a script dodge the login lockout by rotating a fake value.
    return (request.headers.get("x-real-ip", "").strip()
            or (request.client.host if request.client else "?"))

_login_fails = {}
LOGIN_MAX_FAILS, LOGIN_WINDOW = 8, 900  # 8 fails / 15 min -> locked out that window
def _rl_ok(key):
    now = time.time()
    arr = [t for t in _login_fails.get(key, []) if now - t < LOGIN_WINDOW]
    _login_fails[key] = arr
    return len(arr) < LOGIN_MAX_FAILS
def _rl_fail(key):
    _login_fails.setdefault(key, []).append(time.time())
def _rl_clear(key):
    _login_fails.pop(key, None)

_lr_hits = {}
LR_MAX, LR_WINDOW = 5, 3600  # 5 line-requests / hr / IP
def _lr_ok(ip):
    now = time.time()
    arr = [t for t in _lr_hits.get(ip, []) if now - t < LR_WINDOW]
    arr.append(now)
    _lr_hits[ip] = arr
    return len(arr) <= LR_MAX

# ============================================================
# Auth
# ============================================================
def get_user(request: Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    if not token:
        raise HTTPException(401)
    db = get_db()
    try:
        sess = find_session(db, token)
        if not sess:
            raise HTTPException(401)
        # Expire idle / very old sessions (CL-04).
        now = time.time()
        created = sess["created"] or 0
        skeys = sess.keys()
        last_used = (sess["last_used"] if "last_used" in skeys and sess["last_used"] else created)
        if (now - created) > SESSION_ABS_MAX or (now - last_used) > SESSION_IDLE_MAX:
            db.execute("DELETE FROM sessions WHERE token=?", (sess["token"],))
            db.commit()
            raise HTTPException(401)
        # Sliding window: bump last_used at most once/hour to avoid a write per request.
        if "last_used" in skeys and (now - last_used) > 3600:
            db.execute("UPDATE sessions SET last_used=? WHERE token=?", (now, sess["token"]))
            db.commit()
        user = db.execute("SELECT * FROM users WHERE username=?", (sess["username"],)).fetchone()
        if not user:
            raise HTTPException(401)
        user_dict = dict(user)
        user_dict["phones"] = get_user_phones(db, user["username"])
        return user_dict
    finally:
        db.close()

def req_admin(user=Depends(get_user)):
    if user["role"] != "admin":
        raise HTTPException(403)
    return user

# ============================================================
# Snooze expiry checker — runs in background
# ============================================================
def snooze_checker():
    while True:
        time.sleep(25)   # cache max_age is 30s; the UI polls at 15s and reads the cache
        try:
            get_cached_status(max_age=0)  # keep the registration cache warm off the request path
        except Exception:
            pass
        try:
            db = get_db()
            try:
                now = now_ts()
                expired = db.execute("SELECT phone_id FROM snooze WHERE expires <= ?", (now,)).fetchall()
                if expired:
                    db.execute("DELETE FROM snooze WHERE expires <= ?", (now,))
                    db.commit()
                    apply_config(db)
                # Reap expired sessions (CL-04). Cheap delete, no PBX reload.
                try:
                    db.execute("DELETE FROM sessions WHERE created < ? OR COALESCE(last_used, created) < ?",
                               (now - SESSION_ABS_MAX, now - SESSION_IDLE_MAX))
                    db.commit()
                except Exception:
                    pass
            finally:
                db.close()
        except Exception:
            pass

import clalert  # noqa: E402
from clpstn import alias_exts  # noqa: E402
from clpeer import forget_phone as clpeer_forget_phone  # noqa: E402
clalert.register(app, req_admin)

# Created by scripts/init-db.py; present until the installer-made admin password is replaced.
FIRST_LOGIN_MARKER = DATA_DIR / "first-login-pending"


@app.get("/api/setup-status")
def setup_status(user=Depends(req_admin)):
    return {"must_change_password": FIRST_LOGIN_MARKER.exists(), "alerts_configured": clalert.configured()}


import clpeer  # noqa: E402
clpeer.register(app, req_admin, apply_config, _client_ip, get_user)

checker_thread = threading.Thread(target=snooze_checker, daemon=True)
checker_thread.start()

# ============================================================
# API Models
# ============================================================
class LoginReq(BaseModel):
    username: str
    password: str

class PhoneReq(BaseModel):
    id: str
    name: str
    sip_password: str
    mac: str = ""
    webrtc: bool = False
    family_id: str = ""
    type: str = "child"
    sip_transport: str = "udp"   # 'udp' | 'udpalt' | 'tls' (see build_provision_xml)

class TransportReq(BaseModel):
    sip_transport: str

class SDReq(BaseModel):
    digit: str
    target: str
    label: str

class WLReq(BaseModel):
    cell: str
    name: str
    allowed_exts: List[str] = []
    family_id: str = ""  # admins may set; ignored for regular users

class FwdReq(BaseModel):
    ext: str
    name: str
    cell: str
    family_id: str = ""
    callers: List[str] = []       # extensions allowed to dial this contact
    inbound_exts: List[str] = []  # if set, also whitelist this cell inbound to these exts

class ContactReq(BaseModel):
    name: str
    cell: str
    family_id: str = ""  # admins may set; ignored for regular users

class DialoutReq(BaseModel):
    enabled: bool

class IpAclReq(BaseModel):
    ip_acl: str = ""  # comma-separated IPs/CIDRs; empty = unpinned

class QHReq(BaseModel):
    phone_id: str
    enabled: bool
    start: str
    end: str

class QHThroughReq(BaseModel):
    phone_id: str
    caller: str
    on: bool

class UserReq(BaseModel):
    username: str
    password: str
    name: str
    family_id: str = ""
    role: str = "parent"
    phones: list = []

class PasswordReq(BaseModel):
    current_password: str
    new_password: str

class ConnectionReq(BaseModel):
    phone_a: str
    phone_b: str

class SnoozeReq(BaseModel):
    phone_id: str
    mode: str

class LineRequestReq(BaseModel):
    parent_name: str
    child_name: str
    contact: str
    address: str
    connect_to: List[str] = []
    note: str = ""

class FamilyReq(BaseModel):
    name: str = ""
    address: str = None
    timezone: str = None

# ============================================================
# Routes — Auth
# ============================================================
PASSWORD_MIN = 8

_DUMMY_HASH = hp(secrets.token_urlsafe(16))


@app.post("/api/login")
def login(req: LoginReq, request: Request):
    ip = _client_ip(request)
    if not _rl_ok(ip):
        raise HTTPException(429, "Too many attempts. Wait a few minutes and try again.")
    db = get_db()
    try:
        user = db.execute("SELECT * FROM users WHERE username=?", (req.username,)).fetchone()
        if not user:
            verify_pw(req.password, _DUMMY_HASH)     # same work either way: timing must not reveal usernames
        if not user or not verify_pw(req.password, user["password_hash"]):
            _rl_fail(ip)
            raise HTTPException(401, "Invalid credentials")
        _rl_clear(ip)
        # Transparent upgrade: re-hash a legacy SHA-256 password to bcrypt on successful login.
        if not _is_bcrypt(user["password_hash"]):
            db.execute("UPDATE users SET password_hash=? WHERE username=?", (hp(req.password), user["username"]))
        db.commit()
        token = new_session(db, user["username"])
        phones = get_user_phones(db, user["username"])
        return {
            "token": token,
            "user": {"username": user["username"], "name": user["name"], "role": user["role"], "phones": phones, "family_id": user["family_id"] or ""},
        }
    finally:
        db.close()

@app.post("/api/logout")
def logout(request: Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    db = get_db()
    try:
        delete_session(db, token)
        db.commit()
        return {"ok": True}
    finally:
        db.close()

@app.get("/api/me")
def get_me(user=Depends(get_user)):
    return {"username": user["username"], "name": user["name"], "role": user["role"], "phones": user.get("phones", []), "family_id": user.get("family_id", "")}

@app.put("/api/me/password")
def change_password(req: PasswordReq, request: Request, user=Depends(get_user)):
    if not verify_pw(req.current_password, user["password_hash"]):
        raise HTTPException(400, "Current password incorrect")
    # The length floor used to live only in the browser. 72 bytes is bcrypt's hard input limit.
    if len(req.new_password) < PASSWORD_MIN:
        raise HTTPException(400, f"New password must be at least {PASSWORD_MIN} characters")
    if len(req.new_password.encode("utf-8")) > 72:
        raise HTTPException(400, "New password is too long (72 characters max)")
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    db = get_db()
    try:
        db.execute("UPDATE users SET password_hash=? WHERE username=?", (hp(req.new_password), user["username"]))
        # A password change signs out every OTHER device; the one making the change stays in.
        db.execute("DELETE FROM sessions WHERE username=? AND token!=?", (user["username"], token_hash(token)))
        db.commit()
        if user["role"] == "admin":
            FIRST_LOGIN_MARKER.unlink(missing_ok=True)
        return {"ok": True}
    finally:
        db.close()

# ============================================================
# Routes — Status & Phones
# ============================================================
@app.get("/api/status")
def api_status(user=Depends(get_user)):
    db = get_db()
    try:
        live = get_cached_status()
        is_admin = user["role"] == "admin"
        if is_admin:
            visible_ids = [p["id"] for p in db.execute("SELECT id FROM phones").fetchall()]
        else:
            my_family_id = get_user_family_id(user)
            family_phone_ids = get_family_phone_ids(db, my_family_id) if my_family_id else list(user.get("phones", []))
            visible_ids = list(family_phone_ids)
            for pid in family_phone_ids:
                visible_ids.extend(get_connected_phones(db, pid))
            visible_ids = list(set(visible_ids))

        result = []
        for pid in visible_ids:
            p = db.execute("SELECT * FROM phones WHERE id=?", (pid,)).fetchone()
            if not p:
                continue
            snz = get_snooze_info(db, pid)
            ls = db.execute("SELECT seen_at FROM last_seen WHERE phone_id=?", (pid,)).fetchone()
            fam = get_family(db, p["family_id"])
            result.append({
                "id": p["id"], "name": p["name"],
                "status": live.get(p["id"], "offline"),
                "snoozed": snz is not None,
                "snooze_until": snz["expires"] if snz else None,
                "snooze_label": snz.get("label", "") if snz else None,
                "last_seen": ls["seen_at"] if ls else None,
                "family_id": p["family_id"] or "",
                "family_name": fam["name"] if fam else "",
                "type": p["type"] or "child",
            })
        pstn = load_pstn_config(db)
        trunk = cached_trunk_status()
        out = {"phones": result, "outbound": bool(pstn.get("outbound_enabled")), "inbound": bool(pstn.get("inbound_enabled")),
               # trunk_ok is True when there is no trunk at all; only a present-but-unregistered trunk is a problem.
               "trunk_ok": (trunk is None or trunk == "Registered")}
        if is_admin:
            out["trunk"] = trunk
        return out
    finally:
        db.close()

@app.get("/api/phones")
def list_phones(user=Depends(get_user)):
    db = get_db()
    try:
        live = get_cached_status()
        fwd_exts = pstn_forward_exts(db)
        is_admin = user["role"] == "admin"
        if is_admin:
            rows = db.execute("SELECT * FROM phones").fetchall()
        else:
            # Cross-tenant scope: a non-admin sees ONLY their own family's phones + phones
            # they share an active connection with — identical scope to /api/status (was
            # leaking every family's kids' names+exts to any logged-in user).
            my_family_id = get_user_family_id(user)
            visible = set(get_family_phone_ids(db, my_family_id) if my_family_id else list(user.get("phones", [])))
            for pid in list(visible):
                visible.update(get_connected_phones(db, pid))
            rows = [r for r in (db.execute("SELECT * FROM phones WHERE id=?", (pid,)).fetchone() for pid in visible) if r]
        _v2_macs = {m.lower() for m in (load_provision_config().get("v2_macs") or [])} if is_admin else set()
        phones = []
        for p in rows:
            d = {"id": p["id"], "name": p["name"], "status": live.get(p["id"], "offline"),
                 "virtual": p["id"] in fwd_exts and not p["webrtc"]}
            if is_admin:
                keys = p.keys()
                # SIP secret intentionally omitted from the bulk list (no workflow needs all
                # 17 on screen at once, and it leaked into demos/screenshots). Reveal one on
                # demand via GET /api/phones/{pid}/secret.
                d["mac"] = p["mac"] or ""
                d["v2"] = (p["mac"] or "").lower() in _v2_macs
                d["webrtc"] = bool(p["webrtc"])
                d["last_provisioned"] = (p["last_provisioned"] if "last_provisioned" in keys else 0) or 0
                d["provision_secure"] = bool(p["provision_secure"]) if "provision_secure" in keys else False
                d["ip_acl"] = (p["ip_acl"] if "ip_acl" in keys else "") or ""
                d["family_id"] = p["family_id"] or ""
                d["sip_transport"] = (p["sip_transport"] if "sip_transport" in keys else "udp") or "udp"
            phones.append(d)
        return {"phones": phones}
    finally:
        db.close()

@app.post("/api/phones")
def add_phone(phone: PhoneReq, user=Depends(req_admin)):
    db = get_db()
    try:
        existing = db.execute("SELECT id FROM phones WHERE id=?", (phone.id,)).fetchone()
        if existing:
            raise HTTPException(400, "Extension already exists")
        if not re.fullmatch(r"[0-9]{3}", phone.id or ""):
            raise HTTPException(400, "Extension must be 3 digits")
        if phone.id in ("911", "933", "999") or phone.id in alias_exts(db):
            raise HTTPException(400, "That extension number is reserved or already in use")
        # The SIP password guards a child's line against the open internet: never accept a weak one.
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", phone.sip_password or ""):
            phone.sip_password = gen_sip_secret()
        # Ext blocks: a 2-digit prefix (11x, 22x, 77x…) belongs to at most one family.
        # The namespace is otherwise free-text and has already collided once.
        owner = db.execute(
            "SELECT family_id FROM phones WHERE substr(id,1,2)=substr(?,1,2) AND family_id!='' LIMIT 1",
            (phone.id,)).fetchone()
        if owner and phone.family_id and owner["family_id"] != phone.family_id:
            raise HTTPException(400, f"Extension block {phone.id[:2]}x belongs to family '{owner['family_id']}' — pick a free block")
        mac = phone.mac.lower().replace(":", "").replace("-", "").strip()
        if mac and not re.fullmatch(r"[0-9a-f]{12}", mac):
            raise HTTPException(400, "The box serial (MAC) must be 12 characters, 0-9 and A-F")
        tport = _norm_transport(phone.sip_transport)
        db.execute(
            "INSERT INTO phones (id, name, sip_password, mac, webrtc, family_id, type, admin_pw, sip_transport) VALUES (?,?,?,?,?,?,?,?,?)",
            (phone.id, phone.name, phone.sip_password, mac, 1 if phone.webrtc else 0, phone.family_id, phone.type, gen_admin_pw(), tport)
        )
        db.execute(
            "INSERT INTO quiet_hours (phone_id, enabled, start, end) VALUES (?,0,'20:00','07:00')",
            (phone.id,)
        )
        uname = phone.name.lower().replace(" & ", "").replace(" ", "")
        login = None
        existing_user = db.execute("SELECT username FROM users WHERE username=?", (uname,)).fetchone()
        if not existing_user:
            # The app login gets its OWN password (not the device SIP secret) so box
            # maintenance can never change it. Returned once here so the admin can share it.
            login_pw = gen_admin_pw()
            db.execute(
                "INSERT INTO users (username, password_hash, role, name, admin, family_id) VALUES (?,?,?,?,0,?)",
                (uname, hp(login_pw), "parent", phone.name, phone.family_id)
            )
            db.execute("INSERT INTO user_phones (username, phone_id) VALUES (?,?)", (uname, phone.id))
            login = {"username": uname, "password": login_pw, "welcome_link": _make_welcome_link(db, uname)}
        if phone.family_id:
            create_family_connections(db, phone.id, phone.family_id)
        db.commit()
        apply_config(db)
        return {"ok": True, "login": login}
    finally:
        db.close()

@app.delete("/api/phones/{pid}")
def del_phone(pid: str, user=Depends(req_admin)):
    db = get_db()
    try:
        db.execute("DELETE FROM phones WHERE id=?", (pid,))
        db.execute("DELETE FROM speed_dials WHERE target=?", (pid,))
        db.execute("DELETE FROM quiet_hours WHERE phone_id=?", (pid,))
        db.execute("DELETE FROM quiet_exceptions WHERE phone_id=? OR caller=?", (pid, pid))
        db.execute("DELETE FROM connections WHERE phone_a=? OR phone_b=?", (pid, pid))
        db.execute("DELETE FROM snooze WHERE phone_id=?", (pid,))
        db.execute("DELETE FROM last_seen WHERE phone_id=?", (pid,))
        db.execute("DELETE FROM user_phones WHERE phone_id=?", (pid,))
        db.execute("DELETE FROM pstn_forward WHERE ext=?", (pid,))
        # A deleted ext must also come off every whitelist grant — this table was the one
        # place del_phone never cleaned, and freed ext blocks get reused.
        purge_ext_from_whitelist(db, [pid])
        clpeer_forget_phone(db, pid)
        db.commit()
        apply_config(db, emptied=not db.execute("SELECT 1 FROM phones LIMIT 1").fetchone())
        return {"ok": True}
    finally:
        db.close()

# ============================================================
# Routes — Snooze
# ============================================================
@app.get("/api/snooze")
def get_snooze_route(user=Depends(get_user)):
    db = get_db()
    try:
        is_admin = user["role"] == "admin"
        if is_admin:
            visible_phone_ids = [p["id"] for p in db.execute("SELECT id FROM phones").fetchall()]
        else:
            my_family_id = get_user_family_id(user)
            visible_phone_ids = get_family_phone_ids(db, my_family_id) if my_family_id else list(user.get("phones", []))
        result = {}
        for pid in visible_phone_ids:
            snz = get_snooze_info(db, pid)
            result[pid] = snz
        return {"snooze": result}
    finally:
        db.close()

@app.post("/api/snooze")
def set_snooze(req: SnoozeReq, user=Depends(get_user)):
    db = get_db()
    try:
        if user["role"] != "admin":
            my_family_id = get_user_family_id(user)
            family_phones = get_family_phone_ids(db, my_family_id) if my_family_id else list(user.get("phones", []))
            if req.phone_id not in family_phones:
                raise HTTPException(403, "Not your phone")

        if req.mode == "off":
            db.execute("DELETE FROM snooze WHERE phone_id=?", (req.phone_id,))
        elif req.mode == "pause":
            # Indefinite pause (no auto-resume) — used to disable dialing OUT to a contact
            # while, e.g., grandparents are travelling. Reuses the snooze table (a snoozed
            # contact ext already dead-ends in the dialplan); the far-future expiry keeps
            # snooze_checker from ever sweeping it, and "off" resumes it. INBOUND from that
            # cell is unaffected — its whitelist grant rings the kids' phone, gated by the
            # kids' phone's own snooze, not this ext's.
            db.execute(
                "INSERT OR REPLACE INTO snooze (phone_id, expires, label) VALUES (?,?,?)",
                (req.phone_id, 4102444800, "Paused")  # 2100-01-01, effectively indefinite
            )
        elif req.mode == "30min":
            db.execute(
                "INSERT OR REPLACE INTO snooze (phone_id, expires, label) VALUES (?,?,?)",
                (req.phone_id, now_ts() + 1800, "30 minutes")
            )
        elif req.mode == "morning":
            morning_ts = get_tomorrow_morning(db, req.phone_id)
            morning_dt = datetime.fromtimestamp(morning_ts, ZoneInfo(phone_tz_name(db, req.phone_id)))
            label = morning_dt.strftime("until %I:%M %p").lstrip("0").replace(" 0", " ")
            db.execute(
                "INSERT OR REPLACE INTO snooze (phone_id, expires, label) VALUES (?,?,?)",
                (req.phone_id, morning_ts, label)
            )
        else:
            raise HTTPException(400, "Invalid snooze mode")

        db.commit()
        apply_config(db)
        return {"ok": True}
    finally:
        db.close()

# ============================================================
# Routes — Connections
# ============================================================
@app.get("/api/connections")
def list_connections(user=Depends(get_user)):
    db = get_db()
    try:
        phone_lookup = {}
        for p in db.execute("SELECT * FROM phones").fetchall():
            phone_lookup[p["id"]] = dict(p)
        result = []
        if user["role"] == "admin":
            for c in db.execute("SELECT * FROM connections").fetchall():
                pa = phone_lookup.get(c["phone_a"])
                pb = phone_lookup.get(c["phone_b"])
                result.append({
                    "phone_a": c["phone_a"], "phone_a_name": pa["name"] if pa else c["phone_a"],
                    "phone_b": c["phone_b"], "phone_b_name": pb["name"] if pb else c["phone_b"],
                    "status": c["status"],
                    "requested_by": c["requested_by"] or "",
                    "type": c["type"] or "guest",
                    "phone_a_family": pa.get("family_id", "") if pa else "",
                    "phone_b_family": pb.get("family_id", "") if pb else "",
                })
        else:
            my_family_id = get_user_family_id(user)
            family_phones = get_family_phone_ids(db, my_family_id) if my_family_id else list(user.get("phones", []))
            seen = set()
            for c in db.execute("SELECT * FROM connections").fetchall():
                if c["phone_a"] in family_phones or c["phone_b"] in family_phones:
                    key = (min(c["phone_a"], c["phone_b"]), max(c["phone_a"], c["phone_b"]))
                    if key in seen:
                        continue
                    seen.add(key)
                    pa = phone_lookup.get(c["phone_a"])
                    pb = phone_lookup.get(c["phone_b"])
                    result.append({
                        "phone_a": c["phone_a"],
                        "phone_a_name": pa["name"] if pa else c["phone_a"],
                        "phone_b": c["phone_b"],
                        "phone_b_name": pb["name"] if pb else c["phone_b"],
                        "status": c["status"],
                        "requested_by": c["requested_by"] or "",
                        "type": c["type"] or "guest",
                        "phone_a_family": pa.get("family_id", "") if pa else "",
                        "phone_b_family": pb.get("family_id", "") if pb else "",
                    })
        return {"connections": result}
    finally:
        db.close()

@app.post("/api/connections/request")
def request_connection(req: ConnectionReq, user=Depends(get_user)):
    db = get_db()
    try:
        if user["role"] != "admin":
            my_family_id = get_user_family_id(user)
            family_phones = get_family_phone_ids(db, my_family_id) if my_family_id else list(user.get("phones", []))
            if req.phone_a not in family_phones and req.phone_b not in family_phones:
                raise HTTPException(403, "Not your phone")
            # PRIVACY: the other phone must be in the caller's own family or in a family they
            # ALREADY share a connection row with (i.e. they paired by code, or the admin
            # introduced them). Without this any parent could request any extension and read the
            # child's name and family back off the pending row, walking the whole directory.
            # Unknown extensions get the same 403, so this is not an "is that ext real" oracle.
            other = req.phone_b if req.phone_a in family_phones else req.phone_a
            if other not in family_phones:
                orow = db.execute("SELECT family_id FROM phones WHERE id=?", (other,)).fetchone()
                other_side = []
                if orow:
                    ofam = orow["family_id"] or ""
                    other_side = get_family_phone_ids(db, ofam) if ofam else [other]
                if not any(get_connection(db, a, b) for a in family_phones for b in other_side):
                    raise HTTPException(403, "Pair with that family first — ask them for their pairing code")
        ids = [p["id"] for p in db.execute("SELECT id FROM phones").fetchall()]
        if req.phone_a not in ids or req.phone_b not in ids:
            raise HTTPException(400, "Phone not found")
        if req.phone_a == req.phone_b:
            raise HTTPException(400, "Cannot connect phone to itself")
        existing = get_connection(db, req.phone_a, req.phone_b)
        if existing:
            if existing["status"] == "active":
                raise HTTPException(400, "Already connected")
            if existing["status"] == "pending":
                raise HTTPException(400, "Request already pending")
            if user["role"] != "admin":
                my_family_id = get_user_family_id(user)
                family_phones = get_family_phone_ids(db, my_family_id) if my_family_id else list(user.get("phones", []))
                requester = req.phone_a if req.phone_a in family_phones else req.phone_b
            else:
                requester = "admin"
            db.execute(
                "UPDATE connections SET status='pending', requested_by=?, type='guest' WHERE (phone_a=? AND phone_b=?) OR (phone_a=? AND phone_b=?)",
                (requester, existing["phone_a"], existing["phone_b"], existing["phone_b"], existing["phone_a"])
            )
        else:
            if user["role"] != "admin":
                my_family_id = get_user_family_id(user)
                family_phones = get_family_phone_ids(db, my_family_id) if my_family_id else list(user.get("phones", []))
                requester = req.phone_a if req.phone_a in family_phones else req.phone_b
            else:
                requester = "admin"
            db.execute(
                "INSERT INTO connections (phone_a, phone_b, status, requested_by, type) VALUES (?,?,?,?,?)",
                (*conn_pair(req.phone_a, req.phone_b), "pending", requester, "guest")
            )
        db.commit()
        return {"ok": True}
    finally:
        db.close()

@app.post("/api/connections/approve")
def approve_connection(req: ConnectionReq, user=Depends(get_user)):
    db = get_db()
    try:
        user_phones = user.get("phones", [])
        conn = get_connection(db, req.phone_a, req.phone_b)
        if not conn:
            raise HTTPException(404, "No connection request found")
        if conn["status"] == "active":
            raise HTTPException(400, "Already connected")
        if user["role"] == "admin":
            db.execute(
                "UPDATE connections SET status='active' WHERE (phone_a=? AND phone_b=?) OR (phone_a=? AND phone_b=?)",
                (req.phone_a, req.phone_b, req.phone_b, req.phone_a)
            )
            db.commit()
            apply_config(db)
            return {"ok": True}
        if conn["status"] != "pending":
            raise HTTPException(400, "Connection not pending")
        # Family-scoped double-opt-in: you may approve only a request that came from a
        # DIFFERENT family (and only if one of your phones is in the connection). Phone-only
        # scoping let a newly-onboarded family approve its own outgoing request.
        approver_family = get_user_family_id(user)
        fam_phones = set(get_family_phone_ids(db, approver_family)) if approver_family else set(user_phones)
        in_conn = bool(fam_phones & {conn["phone_a"], conn["phone_b"]})
        rrow = db.execute("SELECT family_id FROM phones WHERE id=?", (conn["requested_by"],)).fetchone()
        requester_family = rrow["family_id"] if rrow else None
        same_family = bool(requester_family) and bool(approver_family) and requester_family == approver_family
        is_requester = (not requester_family) and any(pid == conn["requested_by"] for pid in user_phones)
        if not in_conn or same_family or is_requester:
            raise HTTPException(403, "You cannot approve your own family's request")
        db.execute(
            "UPDATE connections SET status='active' WHERE (phone_a=? AND phone_b=?) OR (phone_a=? AND phone_b=?)",
            (req.phone_a, req.phone_b, req.phone_b, req.phone_a)
        )
        db.commit()
        apply_config(db)
        return {"ok": True}
    finally:
        db.close()

@app.post("/api/connections/revoke")
def revoke_connection(req: ConnectionReq, user=Depends(get_user)):
    db = get_db()
    try:
        conn = get_connection(db, req.phone_a, req.phone_b)
        if not conn:
            raise HTTPException(404, "Connection not found")
        if user["role"] == "admin":
            db.execute(
                "UPDATE connections SET status='revoked' WHERE (phone_a=? AND phone_b=?) OR (phone_a=? AND phone_b=?)",
                (req.phone_a, req.phone_b, req.phone_b, req.phone_a)
            )
            db.commit()
            apply_config(db)
            return {"ok": True}
        if conn.get("type") == "family":
            raise HTTPException(403, "Cannot revoke family connections")
        my_family_id = get_user_family_id(user)
        family_phones = get_family_phone_ids(db, my_family_id) if my_family_id else list(user.get("phones", []))
        if not any(pid in [conn["phone_a"], conn["phone_b"]] for pid in family_phones):
            raise HTTPException(403, "Not your phone")
        db.execute(
            "UPDATE connections SET status='revoked' WHERE (phone_a=? AND phone_b=?) OR (phone_a=? AND phone_b=?)",
            (req.phone_a, req.phone_b, req.phone_b, req.phone_a)
        )
        db.commit()
        apply_config(db)
        return {"ok": True}
    finally:
        db.close()

@app.post("/api/connections/force")
def force_connection(req: ConnectionReq, user=Depends(req_admin)):
    db = get_db()
    try:
        ids = [p["id"] for p in db.execute("SELECT id FROM phones").fetchall()]
        if req.phone_a not in ids or req.phone_b not in ids:
            raise HTTPException(400, "Phone not found")
        pa_phone = db.execute("SELECT family_id FROM phones WHERE id=?", (req.phone_a,)).fetchone()
        pb_phone = db.execute("SELECT family_id FROM phones WHERE id=?", (req.phone_b,)).fetchone()
        pa_fam = pa_phone["family_id"] if pa_phone else ""
        pb_fam = pb_phone["family_id"] if pb_phone else ""
        conn_type = "family" if pa_fam and pa_fam == pb_fam else "guest"
        conn = get_connection(db, req.phone_a, req.phone_b)
        if conn:
            db.execute(
                "UPDATE connections SET status='active', requested_by='admin', type=? WHERE (phone_a=? AND phone_b=?) OR (phone_a=? AND phone_b=?)",
                (conn_type, req.phone_a, req.phone_b, req.phone_b, req.phone_a)
            )
        else:
            db.execute(
                "INSERT INTO connections (phone_a, phone_b, status, requested_by, type) VALUES (?,?,?,?,?)",
                (*conn_pair(req.phone_a, req.phone_b), "active", "admin", conn_type)
            )
        db.commit()
        apply_config(db)
        return {"ok": True}
    finally:
        db.close()

# ============================================================
# Routes — Speed Dials
# ============================================================
@app.get("/api/speed-dials")
def list_sd(user=Depends(get_user)):
    db = get_db()
    try:
        rows = db.execute("SELECT * FROM speed_dials").fetchall()
        if user["role"] != "admin":
            # Only show speed dials whose target is a phone this user can actually see
            # (own family + connected) — same scope as /api/status and /api/phones.
            fam = get_user_family_id(user)
            visible = set(get_family_phone_ids(db, fam) if fam else list(user.get("phones", [])))
            for pid in list(visible):
                visible.update(get_connected_phones(db, pid))
            rows = [r for r in rows if r["target"] in visible]
        return {"speed_dials": [dict(r) for r in rows]}
    finally:
        db.close()

@app.post("/api/speed-dials")
def add_sd(sd: SDReq, user=Depends(req_admin)):
    db = get_db()
    try:
        if not (sd.digit.isdigit() and 1 <= len(sd.digit) <= 3):
            raise HTTPException(400, "Speed-dial digit must be 1-3 digits")
        if not db.execute("SELECT 1 FROM phones WHERE id=?", (sd.target,)).fetchone():
            raise HTTPException(400, "Speed-dial target must be an existing extension")
        existing = db.execute("SELECT digit FROM speed_dials WHERE digit=?", (sd.digit,)).fetchone()
        if existing:
            raise HTTPException(400, "Digit taken")
        db.execute("INSERT INTO speed_dials (digit, target, label) VALUES (?,?,?)", (sd.digit, sd.target, sd.label))
        db.commit()
        apply_config(db)
        return {"ok": True}
    finally:
        db.close()

@app.delete("/api/speed-dials/{digit}")
def del_sd(digit: str, user=Depends(req_admin)):
    db = get_db()
    try:
        db.execute("DELETE FROM speed_dials WHERE digit=?", (digit,))
        db.commit()
        apply_config(db)
        return {"ok": True}
    finally:
        db.close()

# ============================================================
# ============================================================
# Routes — Family Line (PSTN inbound whitelist, shared across families)
# ============================================================
# ONE ROW PER NUMBER is structural: inbound calls are matched on caller-ID, so a number can
# never have two rows. allowed_exts is therefore a SHARED GRANT LIST — each extension on it
# was approved by whichever family owns that extension. Every write below is a set operation
# on that list, scoped to the extensions the caller's own family owns, so a parent can add or
# revoke their own kids' access to a shared number without touching another family's grant.
@app.get("/api/pstn/whitelist")
def list_whitelist(user=Depends(get_user)):
    # Visibility follows STAKE, not ownership: a parent sees every caller who can ring one of
    # THEIR phones, plus rows their own family entered. A row shared with another family comes
    # back with that family's extensions stripped out, so nobody browses another family's
    # contact list. Previously this was `WHERE family_id=?`, which hid four of the six numbers
    # that can ring a family's phone from that family's own parents.
    db = get_db()
    try:
        is_admin = (user["role"] == "admin")
        my_fam = get_user_family_id(user)
        scope = wl_scope(db, user)
        known = {r["id"] for r in db.execute("SELECT id FROM phones").fetchall()}
        rows = db.execute(
            "SELECT * FROM pstn_whitelist ORDER BY family_id, name" if is_admin
            else "SELECT * FROM pstn_whitelist ORDER BY name"
        ).fetchall()
        out = []
        for r in rows:
            live = [e for e in wl_exts(r["allowed_exts"]) if e in known]
            mine = live if is_admin else [e for e in live if e in scope]
            owns = bool(my_fam) and (r["family_id"] or "") == my_fam
            if not is_admin and not mine and not owns:
                continue                       # another family's private entry
            # A family that OWNS a row but has no phone on it — the grandparents' own cells are
            # approved to ring the GRANDKIDS' phones — would otherwise read "can reach —" on
            # every line. Owning the entry means you entered it, so show what it grants.
            shown = mine if (mine or is_admin) else live
            d = dict(r)
            d["allowed_exts"] = ",".join(shown)      # comma string, as the UI already expects
            d["my_exts"] = mine                      # what this login may revoke
            d["shared"] = len(live) > len(shown)     # bool, not a count: no metadata to mine
            d["mine"] = owns
            d["can_revoke"] = is_admin or bool(mine) or (owns and not live)
            if not is_admin:
                d["family_id"] = ""                  # never name the household that owns it
            out.append(d)
        pstn = load_pstn_config(db)
        return {
            "whitelist": out,
            "did": pstn.get("did") or "",
            "inbound_enabled": bool(pstn.get("inbound_enabled")),
            "family_exts": family_physical_exts(db, my_fam),
        }
    finally:
        db.close()

@app.post("/api/pstn/whitelist")
def add_whitelist(req: WLReq, user=Depends(get_user)):
    # Adding a number that is already approved MERGES this family's own extensions into the
    # existing grant instead of raising 400 on a row the caller cannot see. It never renames
    # or re-homes another family's entry, and the response is the same shape whether the row
    # was created or merged, so it cannot be used to probe whether a number is registered.
    db = get_db()
    try:
        is_admin = (user["role"] == "admin")
        cell = normalize_cell(req.cell)
        name = (req.name or "").strip()[:60]
        family_id = req.family_id if (is_admin and req.family_id) else get_user_family_id(user)
        valid_exts = set(family_physical_exts(db, family_id))
        if is_admin and req.allowed_exts:
            # Admin may whitelist any physical ext across families (e.g. grandparents).
            valid_exts = set(all_physical_exts(db))
        asked = [e.strip() for e in (req.allowed_exts or []) if e.strip()]
        if asked:
            grant = [e for e in asked if e in valid_exts]
            if not grant:
                # Do NOT fall back to "every phone in the family" here: that silently widens
                # the grant past what the parent actually picked.
                raise HTTPException(400, "Those aren't your phones to approve callers for")
        else:
            grant = sorted(valid_exts)          # no list sent = all my phones (unchanged)
        if not grant:
            raise HTTPException(400, "No eligible extensions for this family")

        # allowed_exts is read-modify-write, so take the write lock before reading it: two
        # parents approving the same number at once must not silently drop one of the grants.
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM pstn_whitelist WHERE cell=?", (cell,)).fetchone()
        if not row:
            if not name:
                raise HTTPException(400, "Give this caller a name so everyone knows who it is")
            db.execute(
                "INSERT INTO pstn_whitelist (cell, name, family_id, allowed_exts) VALUES (?,?,?,?)",
                (cell, name, family_id, ",".join(grant)),
            )
            db.commit()
            wl_log("ADD", user, cell, "exts=" + ",".join(grant))
            apply_config(db)
            return {"ok": True, "cell": cell, "action": "added",
                    "allowed_exts": grant, "added_exts": grant}

        existing = wl_live_exts(db, row["allowed_exts"])
        added = [e for e in grant if e not in existing]
        merged = existing + added
        # family_id is STICKY: the family that entered a number keeps it even once the number
        # becomes shared. Only an admin naming a family explicitly may re-home an entry.
        new_owner = family_id if (is_admin and req.family_id) else (row["family_id"] or "")
        # Renaming is limited to the owning family (or an admin) — deterministic, and we never
        # echo a stored name back to a caller who is not entitled to set it.
        may_rename = is_admin or (bool(family_id) and (row["family_id"] or "") == family_id)
        new_name = name if (name and may_rename) else row["name"]
        changed = (merged != wl_exts(row["allowed_exts"])
                   or new_name != row["name"] or new_owner != (row["family_id"] or ""))
        if changed:
            db.execute(
                "UPDATE pstn_whitelist SET name=?, family_id=?, allowed_exts=? WHERE cell=?",
                (new_name, new_owner, ",".join(merged), cell),
            )
            db.commit()
            wl_log("MERGE", user, cell, "added=" + (",".join(added) or "-"))
            apply_config(db)
        else:
            db.rollback()   # a true no-op must not reload the PBX for every family
        return {"ok": True, "cell": cell, "action": ("added" if added else "unchanged"),
                "allowed_exts": grant, "added_exts": added}
    finally:
        db.close()

@app.delete("/api/pstn/whitelist/{cell}")
def del_whitelist(cell: str, user=Depends(get_user)):
    # REVOKE, not delete: only THIS family's extensions come off the grant list, and the row
    # is removed only once nothing is left on it. A parent taking a number off their kid's phone
    # must not cut that caller off from other families' kids. Admin behaviour is unchanged
    # (the whole row goes), since an admin speaks for every extension.
    db = get_db()
    try:
        is_admin = (user["role"] == "admin")
        my_fam = get_user_family_id(user)
        cell = normalize_cell(cell)
        scope = wl_scope(db, user)
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM pstn_whitelist WHERE cell=?", (cell,)).fetchone()
        if not row:
            raise HTTPException(404, "Not found")
        live = wl_live_exts(db, row["allowed_exts"])
        owns = bool(my_fam) and (row["family_id"] or "") == my_fam
        if is_admin:
            keep = []
        else:
            mine = [e for e in live if e in scope]
            if mine:
                keep = [e for e in live if e not in scope]
            elif owns and not live:
                keep = []      # every phone on this row is gone; it protects nobody
            elif owns:
                raise HTTPException(409, "This number only rings a phone outside your family — "
                                         "they can remove it themselves, or ask an admin.")
            else:
                raise HTTPException(403, "Not your family's entry")
        if keep:
            db.execute("UPDATE pstn_whitelist SET allowed_exts=? WHERE cell=?", (",".join(keep), cell))
        else:
            db.execute("DELETE FROM pstn_whitelist WHERE cell=?", (cell,))
        db.commit()
        removed = [e for e in live if e not in keep]
        wl_log("REVOKE" if keep else "DELETE", user, cell, "removed=" + (",".join(removed) or "-"))
        apply_config(db)
        return {"ok": True, "cell": cell, "action": ("revoked" if keep else "deleted"),
                "removed_exts": removed, "others_remain": bool(keep)}
    finally:
        db.close()

# ============================================================
# Routes — Cell Contacts (virtual PSTN-forward extensions, admin)
# ============================================================
@app.get("/api/pstn/forwards")
def list_forwards(user=Depends(req_admin)):
    db = get_db()
    try:
        fwds = []
        for f in db.execute("SELECT * FROM pstn_forward ORDER BY ext").fetchall():
            p = db.execute("SELECT * FROM phones WHERE id=?", (f["ext"],)).fetchone()
            callers = [
                (r["phone_a"] if r["phone_b"] == f["ext"] else r["phone_b"])
                for r in db.execute(
                    "SELECT phone_a, phone_b FROM connections WHERE (phone_a=? OR phone_b=?) AND status='active'",
                    (f["ext"], f["ext"]),
                ).fetchall()
            ]
            wl = db.execute("SELECT allowed_exts FROM pstn_whitelist WHERE cell=?", (f["cell"],)).fetchone()
            fwds.append({
                "ext": f["ext"], "cell": f["cell"], "label": f["label"],
                "name": p["name"] if p else f["label"],
                "family_id": (p["family_id"] or "") if p else "",
                "virtual": bool(p and not p["webrtc"]),
                "callers": sorted(callers),
                "inbound_exts": wl["allowed_exts"] if wl else "",
            })
        return {"forwards": fwds}
    finally:
        db.close()

@app.post("/api/pstn/forwards")
def add_forward(req: FwdReq, user=Depends(req_admin)):
    db = get_db()
    try:
        ext = req.ext.strip()
        if not (ext.isdigit() and len(ext) == 3):
            raise HTTPException(400, "Extension must be 3 digits")
        if db.execute("SELECT 1 FROM phones WHERE id=?", (ext,)).fetchone():
            raise HTTPException(400, "Extension already exists")
        owner = db.execute(
            "SELECT family_id FROM phones WHERE substr(id,1,2)=substr(?,1,2) AND family_id!='' LIMIT 1",
            (ext,)).fetchone()
        if owner and req.family_id and owner["family_id"] != req.family_id:
            raise HTTPException(400, f"Extension block {ext[:2]}x belongs to family '{owner['family_id']}' — pick a free block")
        cell = normalize_cell(req.cell)
        name = req.name.strip()[:60]
        if not name:
            raise HTTPException(400, "Name required")
        phone_ids = {p["id"]: p["family_id"] for p in db.execute("SELECT id, family_id FROM phones").fetchall()}
        callers = [c for c in req.callers if c in phone_ids]
        if not callers:
            raise HTTPException(400, "Pick at least one phone that may call this contact")
        db.execute(
            "INSERT INTO phones (id, name, sip_password, webrtc, family_id, type) VALUES (?,?,?,0,?,?)",
            (ext, name, gen_sip_secret(), req.family_id or "", "parent"),
        )
        for c in callers:
            ctype = "family" if req.family_id and phone_ids[c] == req.family_id else "guest"
            db.execute(
                "INSERT INTO connections (phone_a, phone_b, status, requested_by, type) VALUES (?,?,?,?,?)",
                (*conn_pair(c, ext), "active", "admin", ctype),
            )
        db.execute("INSERT INTO pstn_forward (ext, cell, label) VALUES (?,?,?)", (ext, cell, name))
        inbound = [e for e in req.inbound_exts if e in phone_ids]
        if inbound:
            # Additive for the same reason as onboard_family: never skip whitelisting just
            # because the number is already approved by someone else.
            merge_wl_exts(db, cell, name, req.family_id or "", inbound)
        db.commit()
        apply_config(db)
        return {"ok": True, "ext": ext, "cell": cell}
    finally:
        db.close()

@app.delete("/api/pstn/forwards/{ext}")
def del_forward(ext: str, user=Depends(req_admin)):
    db = get_db()
    try:
        f = db.execute("SELECT * FROM pstn_forward WHERE ext=?", (ext,)).fetchone()
        if not f:
            raise HTTPException(404, "Not found")
        p = db.execute("SELECT webrtc FROM phones WHERE id=?", (ext,)).fetchone()
        if p and p["webrtc"]:
            raise HTTPException(400, "Refusing to delete a real (WebRTC) phone via this endpoint")
        db.execute("DELETE FROM pstn_forward WHERE ext=?", (ext,))
        db.execute("DELETE FROM connections WHERE phone_a=? OR phone_b=?", (ext, ext))
        db.execute("DELETE FROM phones WHERE id=?", (ext,))
        db.execute("DELETE FROM quiet_hours WHERE phone_id=?", (ext,))
        db.execute("DELETE FROM quiet_exceptions WHERE phone_id=? OR caller=?", (ext, ext))
        db.execute("DELETE FROM snooze WHERE phone_id=?", (ext,))
        # The inbound whitelist entry (if any) is managed separately on the Line tab.
        db.commit()
        apply_config(db)
        return {"ok": True}
    finally:
        db.close()

# ============================================================
# Routes — Family Contacts (self-service dial-out + inbound, one entry)
# ============================================================
# A "contact" bundles what the admin Cell Contacts flow does by hand: a virtual 3-digit
# extension the family's phones can dial (out the trunk), plus the inbound whitelist grant so
# the same person can call back in. Extensions are AUTO-assigned from the family's own block,
# then the block above, then the block below (77X -> 78X -> 76X for a 77X family) — a parent
# never types a number, so they can never squat on another family's block.

@app.get("/api/pstn/contacts")
def list_contacts(user=Depends(get_user)):
    # Family-scoped view of the same rows the admin Cell Contacts tools manage: only VIRTUAL
    # forwards owned by the caller's family (admins see all), with the inbound grant the
    # caller's own phones hold for that cell resolved onto the row.
    db = get_db()
    try:
        is_admin = user["role"] == "admin"
        fam = get_user_family_id(user)
        if not is_admin and not fam:
            return {"contacts": []}
        scope = wl_scope(db, user)
        out = []
        for f in db.execute("SELECT * FROM pstn_forward ORDER BY ext").fetchall():
            p = db.execute("SELECT * FROM phones WHERE id=?", (f["ext"],)).fetchone()
            if not p or p["webrtc"]:
                continue
            if not is_admin and (p["family_id"] or "") != fam:
                continue
            callers = [
                (r["phone_a"] if r["phone_b"] == f["ext"] else r["phone_b"])
                for r in db.execute(
                    "SELECT phone_a, phone_b FROM connections WHERE (phone_a=? OR phone_b=?) AND status='active'",
                    (f["ext"], f["ext"])).fetchall()
            ]
            wl = db.execute("SELECT allowed_exts FROM pstn_whitelist WHERE cell=?", (f["cell"],)).fetchone()
            grants = wl_live_exts(db, wl["allowed_exts"]) if wl else []
            out.append({
                "ext": f["ext"], "name": p["name"], "cell": f["cell"],
                "family_id": p["family_id"] or "",
                "callers": sorted(callers),
                "inbound_exts": [e for e in grants if e in scope],
                # Grants on extensions outside this login's scope — e.g. the grandparents'
                # own cells ring the GRANDKIDS' phones. Without this, their contacts would
                # falsely read "dial-out only" and the family that entered a cross-family
                # grant would lose its only view of it.
                "inbound_other": [e for e in grants if e not in scope],
            })
        return {"contacts": out}
    finally:
        db.close()

@app.post("/api/pstn/contacts")
def add_contact(req: ContactReq, user=Depends(get_user)):
    db = get_db()
    try:
        is_admin = user["role"] == "admin"
        family_id = req.family_id if (is_admin and req.family_id) else get_user_family_id(user)
        if not family_id:
            raise HTTPException(403, "No family on this login")
        name = (req.name or "").strip()[:60]
        if not name:
            raise HTTPException(400, "Give this contact a name")
        cell = normalize_cell(req.cell)
        phys = family_physical_exts(db, family_id)
        if not phys:
            raise HTTPException(400, "Your family has no phone that could dial this contact")
        # Ext assignment is read-then-insert: take the write lock so two parents adding at
        # once can't both be handed the same free slot.
        db.execute("BEGIN IMMEDIATE")
        dup = db.execute(
            "SELECT f.ext FROM pstn_forward f JOIN phones p ON p.id=f.ext WHERE f.cell=? AND p.family_id=?",
            (cell, family_id)).fetchone()
        if dup:
            raise HTTPException(400, f"That number is already contact {dup['ext']}")
        ext = next_contact_ext(db, family_id)
        db.execute(
            "INSERT INTO phones (id, name, sip_password, webrtc, family_id, type) VALUES (?,?,?,0,?,?)",
            (ext, name, gen_sip_secret(), family_id, "parent"))
        for c in phys:
            db.execute(
                "INSERT INTO connections (phone_a, phone_b, status, requested_by, type) VALUES (?,?,?,?,?)",
                (*conn_pair(c, ext), "active", user.get("username", "parent"), "family"))
        db.execute("INSERT INTO pstn_forward (ext, cell, label) VALUES (?,?,?)", (ext, cell, name))
        inbound = [e for e in merge_wl_exts(db, cell, name, family_id, phys) if e in phys]
        db.commit()
        # for_family: the grant's TARGET family — wl_log's own family= field is the acting
        # user's, which misleads on admin adds done on another family's behalf.
        wl_log("CONTACT-ADD", user, cell, f"for_family={family_id} ext={ext} inbound={','.join(inbound) or '-'}")
        apply_config(db)
        return {"ok": True, "ext": ext, "name": name, "cell": cell, "inbound_exts": inbound}
    finally:
        db.close()

@app.delete("/api/pstn/contacts/{ext}")
def del_contact(ext: str, user=Depends(get_user)):
    # Tears down BOTH directions for the caller's own family: the dialable extension goes
    # away entirely (it belongs to this family), and the inbound grant loses only this
    # family's extensions — a number shared with another household keeps ringing theirs.
    db = get_db()
    try:
        is_admin = user["role"] == "admin"
        fam = get_user_family_id(user)
        f = db.execute("SELECT * FROM pstn_forward WHERE ext=?", (ext,)).fetchone()
        p = db.execute("SELECT * FROM phones WHERE id=?", (ext,)).fetchone()
        if not f or not p:
            raise HTTPException(404, "Not found")
        if p["webrtc"]:
            raise HTTPException(400, "Refusing to delete a real phone via this endpoint")
        if not is_admin and (p["family_id"] or "") != fam:
            raise HTTPException(403, "Not your family's contact")
        # Revoke scope is the CONTACT'S family, never the caller's: an admin's wl_scope is
        # every extension fleet-wide, which would empty `keep` below and delete grants OTHER
        # families hold on a shared number (e.g. removing contact 113 would cut one parent's cell
        # off from another family's kids). For a parent this is identical to their own scope, since
        # the ownership check above guarantees the contact belongs to their family. Empty
        # family_id fails closed: scope=∅ leaves every grant intact.
        scope = set(family_physical_exts(db, p["family_id"] or "")) if (p["family_id"] or "") else set()
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM pstn_forward WHERE ext=?", (ext,))
        db.execute("DELETE FROM connections WHERE phone_a=? OR phone_b=?", (ext, ext))
        db.execute("DELETE FROM phones WHERE id=?", (ext,))
        db.execute("DELETE FROM quiet_hours WHERE phone_id=?", (ext,))
        db.execute("DELETE FROM quiet_exceptions WHERE phone_id=? OR caller=?", (ext, ext))
        db.execute("DELETE FROM snooze WHERE phone_id=?", (ext,))
        purge_ext_from_whitelist(db, [ext])
        clpeer_forget_phone(db, ext)
        row = db.execute("SELECT allowed_exts FROM pstn_whitelist WHERE cell=?", (f["cell"],)).fetchone()
        if row:
            live = wl_live_exts(db, row["allowed_exts"])
            keep = [e for e in live if e not in scope]
            if keep:
                db.execute("UPDATE pstn_whitelist SET allowed_exts=? WHERE cell=?", (",".join(keep), f["cell"]))
            else:
                db.execute("DELETE FROM pstn_whitelist WHERE cell=?", (f["cell"],))
        db.commit()
        wl_log("CONTACT-DEL", user, f["cell"], f"for_family={p['family_id'] or '-'} ext={ext}")
        apply_config(db)
        return {"ok": True}
    finally:
        db.close()

@app.put("/api/phones/{pid}/dialout")
def set_dialout(pid: str, req: DialoutReq, user=Depends(req_admin)):
    # "9 for an outside line" — deliberately admin-only: this is the one flag that turns a
    # closed handset into an open PSTN dialer (kids included), so granting it is a policy
    # decision, not self-service.
    db = get_db()
    try:
        p = db.execute("SELECT * FROM phones WHERE id=?", (pid,)).fetchone()
        if not p:
            raise HTTPException(404, "Unknown extension")
        if pid in pstn_forward_exts(db):
            raise HTTPException(400, "Virtual contacts can't dial out")
        db.execute("UPDATE phones SET pstn_dialout=? WHERE id=?", (1 if req.enabled else 0, pid))
        db.commit()
        apply_config(db)
        return {"ok": True, "id": pid, "pstn_dialout": bool(req.enabled)}
    finally:
        db.close()

@app.put("/api/phones/{pid}/ip-acl")
def set_ip_acl(pid: str, req: IpAclReq, user=Depends(req_admin)):
    db = get_db()
    try:
        if not db.execute("SELECT 1 FROM phones WHERE id=?", (pid,)).fetchone():
            raise HTTPException(404, "Unknown extension")
        acl = req.ip_acl.strip()
        for part in filter(None, [s.strip() for s in acl.split(",")]):
            ip = part.split("/")[0]
            octets = ip.split(".")
            if len(octets) != 4 or not all(o.isdigit() and 0 <= int(o) <= 255 for o in octets):
                raise HTTPException(400, f"Invalid IP: {part}")
        db.execute("UPDATE phones SET ip_acl=? WHERE id=?", (acl, pid))
        db.commit()
        apply_config(db)
        return {"ok": True, "ip_acl": acl}
    finally:
        db.close()

@app.put("/api/phones/{pid}/transport")
def set_transport(pid: str, req: TransportReq, user=Depends(req_admin)):
    db = get_db()
    try:
        if not db.execute("SELECT 1 FROM phones WHERE id=?", (pid,)).fetchone():
            raise HTTPException(404, "Unknown extension")
        tport = _norm_transport(req.sip_transport)
        db.execute("UPDATE phones SET sip_transport=? WHERE id=?", (tport, pid))
        db.commit()
        # Provisioning template (build_provision_xml) reads sip_transport; the box picks it up
        # on its next hourly pull. Verify the box actually flips before relying on it.
        return {"ok": True, "sip_transport": tport}
    finally:
        db.close()

# ============================================================
# Routes — Quiet Hours
# ============================================================
def _qh_through_candidates(db, phone_id, family_id=None):
    """Who could be marked "still rings during quiet hours" for this phone: the phones
    connected to it, and the approved outside callers allowed to ring it. family_id limits
    outside callers to that family's own list (None = admin, no limit)."""
    names = {p["id"]: p["name"] for p in db.execute("SELECT id, name FROM phones").fetchall()}
    out, seen = [], set()
    for c in db.execute(
            "SELECT phone_a, phone_b FROM connections WHERE status='active' AND (phone_a=? OR phone_b=?)",
            (phone_id, phone_id)).fetchall():
        other = c["phone_b"] if c["phone_a"] == phone_id else c["phone_a"]
        if other in names and other != phone_id and other not in seen:
            seen.add(other)
            out.append({"id": other, "name": names[other], "kind": "phone"})
    try:
        rows = db.execute("SELECT cell, name, family_id, allowed_exts FROM pstn_whitelist ORDER BY name").fetchall()
    except Exception:
        rows = []
    for w in rows:
        if family_id is not None and w["family_id"] != family_id:
            continue
        last10 = "".join(ch for ch in (w["cell"] or "") if ch.isdigit())[-10:]
        exts = [e.strip() for e in (w["allowed_exts"] or "").split(",")]
        if len(last10) == 10 and phone_id in exts and last10 not in seen:
            seen.add(last10)
            out.append({"id": last10, "name": w["name"] or last10, "kind": "number"})
    return out

@app.get("/api/quiet-hours")
def list_qh(user=Depends(get_user)):
    db = get_db()
    try:
        if user["role"] == "admin":
            visible_phone_ids = [p["id"] for p in db.execute("SELECT id FROM phones").fetchall()]
        else:
            my_family_id = get_user_family_id(user)
            visible_phone_ids = get_family_phone_ids(db, my_family_id) if my_family_id else list(user.get("phones", []))
        result = []
        scope = None if user["role"] == "admin" else (get_user_family_id(user) or "")
        through = {}
        try:
            for r in db.execute("SELECT phone_id, caller FROM quiet_exceptions").fetchall():
                through.setdefault(r["phone_id"], set()).add(r["caller"])
        except Exception:
            pass
        for qh in db.execute("SELECT * FROM quiet_hours").fetchall():
            if qh["phone_id"] not in visible_phone_ids:
                continue
            phone = db.execute("SELECT name FROM phones WHERE id=?", (qh["phone_id"],)).fetchone()
            cands = _qh_through_candidates(db, qh["phone_id"], scope)
            for c in cands:
                c["on"] = c["id"] in through.get(qh["phone_id"], ())
            result.append({
                "through": cands,
                "phone_id": qh["phone_id"],
                "enabled": bool(qh["enabled"]),
                "start": qh["start"],
                "end": qh["end"],
                "label": phone["name"] if phone else qh["phone_id"],
            })
        return {"quiet_hours": result}
    finally:
        db.close()

@app.put("/api/quiet-hours")
def update_qh(qh: QHReq, user=Depends(get_user)):
    db = get_db()
    try:
        if user["role"] != "admin":
            my_family_id = get_user_family_id(user)
            family_phones = get_family_phone_ids(db, my_family_id) if my_family_id else list(user.get("phones", []))
            if qh.phone_id not in family_phones:
                raise HTTPException(403, "Not your phone")
        # SECURITY: start/end are interpolated verbatim into the shared dialplan (GotoIfTime).
        # Enforce strict HH:MM so a newline can't inject a trunk-dialing exten that bypasses the
        # connection gate (mirrors the ZoneInfo() timezone guard on the family-tz path).
        _HHMM = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")
        if not _HHMM.fullmatch(qh.start or "") or not _HHMM.fullmatch(qh.end or ""):
            raise HTTPException(400, "Quiet-hours times must be HH:MM (24-hour)")
        if qh.enabled and qh.start == qh.end:
            raise HTTPException(400, "Quiet hours need a start and an end that differ")
        db.execute(
            "UPDATE quiet_hours SET enabled=?, start=?, end=? WHERE phone_id=?",
            (1 if qh.enabled else 0, qh.start, qh.end, qh.phone_id)
        )
        db.commit()
        apply_config(db)
        return {"ok": True}
    finally:
        db.close()

@app.put("/api/quiet-hours/through")
def update_qh_through(req: QHThroughReq, user=Depends(get_user)):
    """Mark (or unmark) one caller as still ringing this phone during its quiet hours.
    Only someone already allowed to ring the phone can be marked; snooze still wins."""
    db = get_db()
    try:
        scope = None
        if user["role"] != "admin":
            scope = get_user_family_id(user) or ""
            family_phones = get_family_phone_ids(db, scope) if scope else list(user.get("phones", []))
            if req.phone_id not in family_phones:
                raise HTTPException(403, "Not your phone")
        if not db.execute("SELECT 1 FROM quiet_hours WHERE phone_id=?", (req.phone_id,)).fetchone():
            raise HTTPException(404, "No such phone")
        if req.on:
            if req.caller not in {c["id"] for c in _qh_through_candidates(db, req.phone_id, scope)}:
                raise HTTPException(400, "That caller cannot ring this phone")
            db.execute("INSERT OR IGNORE INTO quiet_exceptions (phone_id, caller) VALUES (?,?)",
                       (req.phone_id, req.caller))
        else:
            db.execute("DELETE FROM quiet_exceptions WHERE phone_id=? AND caller=?",
                       (req.phone_id, req.caller))
        db.commit()
        apply_config(db)
        return {"ok": True}
    finally:
        db.close()

# ============================================================
# Routes — Call History
# ============================================================
@app.get("/api/calls")
def get_calls(user=Depends(get_user)):
    if user["role"] == "admin":
        return {"calls": get_call_history(limit=100)}
    # Non-admins see ONLY their own family's call history — never the whole network.
    # Scope to family phones (falling back to the user's own phone rows); an account
    # with neither gets an empty list, NOT a global dump.
    db = get_db()
    try:
        my_family_id = get_user_family_id(user)
        scope = get_family_phone_ids(db, my_family_id) if my_family_id else list(user.get("phones", []))
    finally:
        db.close()
    if not scope:
        return {"calls": []}
    return {"calls": get_call_history(phone_ids=scope, limit=100)}

# ============================================================
# Routes — Users
# ============================================================
@app.get("/api/users")
def list_users(user=Depends(req_admin)):
    db = get_db()
    try:
        users = []
        for u in db.execute("SELECT * FROM users").fetchall():
            phones = get_user_phones(db, u["username"])
            users.append({"username": u["username"], "name": u["name"], "role": u["role"], "phones": phones, "family_id": u["family_id"] or ""})
        return {"users": users}
    finally:
        db.close()

@app.post("/api/users")
def add_user(nu: UserReq, user=Depends(req_admin)):
    db = get_db()
    try:
        existing = db.execute("SELECT username FROM users WHERE username=?", (nu.username,)).fetchone()
        if existing:
            raise HTTPException(400, "Username taken")
        db.execute(
            "INSERT INTO users (username, password_hash, role, name, admin, family_id) VALUES (?,?,?,?,0,?)",
            (nu.username, hp(nu.password), nu.role, nu.name, nu.family_id)
        )
        for pid in nu.phones:
            db.execute("INSERT OR IGNORE INTO user_phones (username, phone_id) VALUES (?,?)", (nu.username, pid))
        db.commit()
        return {"ok": True}
    finally:
        db.close()

@app.delete("/api/users/{username}")
def del_user(username: str, user=Depends(req_admin)):
    if username == user["username"]:
        raise HTTPException(400, "Cannot delete yourself")
    db = get_db()
    try:
        db.execute("DELETE FROM users WHERE username=?", (username,))
        db.execute("DELETE FROM user_phones WHERE username=?", (username,))
        db.execute("DELETE FROM sessions WHERE username=?", (username,))
        db.execute("DELETE FROM welcome_links WHERE username=?", (username,))
        db.commit()
        return {"ok": True}
    finally:
        db.close()

@app.post("/api/users/{username}/reset-password")
def reset_user_password(username: str, user=Depends(req_admin)):
    # Admin-only recovery for forgotten passwords (no self-service reset by design —
    # the human identity check is the admin). Temp password is returned ONCE and
    # never stored in plaintext; all existing sessions for the user are revoked.
    db = get_db()
    try:
        target = db.execute("SELECT username FROM users WHERE username=?", (username,)).fetchone()
        if not target:
            raise HTTPException(404, "User not found")
        temp_pw = gen_admin_pw()
        db.execute("UPDATE users SET password_hash=? WHERE username=?", (hp(temp_pw), username))
        db.execute("DELETE FROM sessions WHERE username=?", (username,))
        db.execute("DELETE FROM welcome_links WHERE username=?", (username,))
        db.commit()
        return {"ok": True, "username": username, "password": temp_pw}
    finally:
        db.close()

# ============================================================
# Routes — Families
# ============================================================
@app.get("/api/families")
def list_families(user=Depends(req_admin)):
    db = get_db()
    try:
        result = []
        for fam in db.execute("SELECT * FROM families").fetchall():
            phones = get_family_phones(db, fam["id"])
            users = [dict(u) for u in db.execute("SELECT username, name, role FROM users WHERE family_id=?", (fam["id"],)).fetchall()]
            fkeys = fam.keys()
            result.append({
                "id": fam["id"], "name": fam["name"],
                "address": (fam["address"] if "address" in fkeys else "") or "",
                "timezone": (fam["timezone"] if "timezone" in fkeys else "") or DEFAULT_TZ,
                "invite_code": (fam["invite_code"] if "invite_code" in fkeys else "") or "",
                "phone_count": len(phones), "user_count": len(users),
                "phones": [{"id": p["id"], "name": p["name"], "type": p.get("type", "child")} for p in phones],
                "users": [{"username": u["username"], "name": u["name"], "role": u["role"]} for u in users],
            })
        return {"families": result}
    finally:
        db.close()

@app.post("/api/families")
def create_family(req: FamilyReq, user=Depends(req_admin)):
    db = get_db()
    try:
        name = (req.name or "").strip()
        fid = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
        if not fid or len(name) > 60:
            raise HTTPException(400, "Give the family a name using letters or numbers")
        existing = db.execute("SELECT id FROM families WHERE id=?", (fid,)).fetchone()
        if existing:
            raise HTTPException(400, "Family already exists")
        db.execute("INSERT INTO families (id, name, created_at) VALUES (?,?,?)", (fid, req.name, int(time.time())))
        db.commit()
        return {"ok": True, "id": fid}
    finally:
        db.close()

@app.put("/api/families/{fid}")
def rename_family(fid: str, req: FamilyReq, user=Depends(req_admin)):
    db = get_db()
    try:
        fam = db.execute("SELECT id FROM families WHERE id=?", (fid,)).fetchone()
        if not fam:
            raise HTTPException(404, "Family not found")
        if req.name:
            db.execute("UPDATE families SET name=? WHERE id=?", (req.name, fid))
        # Service address (for E911). Optional; only written when provided.
        if req.address is not None:
            db.execute("UPDATE families SET address=? WHERE id=?", (req.address, fid))
        if req.timezone is not None:
            try:
                ZoneInfo(req.timezone)  # reject garbage before it lands in the dialplan
            except Exception:
                raise HTTPException(400, "Unknown timezone")
            db.execute("UPDATE families SET timezone=? WHERE id=?", (req.timezone, fid))
            apply_config(db)  # quiet-hours dialplan bakes in the tz — regenerate it
        db.commit()
        return {"ok": True}
    finally:
        db.close()

@app.delete("/api/families/{fid}")
def delete_family(fid: str, user=Depends(req_admin)):
    db = get_db()
    try:
        fam = db.execute("SELECT id FROM families WHERE id=?", (fid,)).fetchone()
        if not fam:
            raise HTTPException(404, "Family not found")
        phones = get_family_phones(db, fid)
        if phones:
            raise HTTPException(400, "Cannot delete family with phones assigned")
        db.execute("DELETE FROM families WHERE id=?", (fid,))
        db.commit()
        return {"ok": True}
    finally:
        db.close()

class OnboardCell(BaseModel):
    name: str
    cell: str

class OnboardFamilyReq(BaseModel):
    family_name: str
    kid_name: str
    kid_ext: str = ""            # blank = auto-assign from the next free block
    cells: List[OnboardCell] = []  # parent cells → forward exts + inbound whitelist to the kid
    connect_to: List[str] = []     # existing phone ids → PENDING guest connections (double-opt-in)
    request_id: str = ""

@app.post("/api/onboard-family")
def onboard_family(req: OnboardFamilyReq, user=Depends(req_admin)):
    # The wizard: what used to be ~9 manual steps across 4 tabs (family, phone,
    # login, cell contacts, whitelist, connections) in one transaction.
    db = get_db()
    try:
        fname = req.family_name.strip()
        if not fname:
            raise HTTPException(400, "Family name required")
        fid = fname.lower().replace(" ", "_")
        if db.execute("SELECT 1 FROM families WHERE id=?", (fid,)).fetchone():
            raise HTTPException(400, "Family already exists")
        kid_name = req.kid_name.strip()
        if not kid_name:
            raise HTTPException(400, "Kid line name required")

        kid_ext = req.kid_ext.strip()
        if kid_ext:
            if not (kid_ext.isdigit() and len(kid_ext) == 3):
                raise HTTPException(400, "Extension must be 3 digits")
            if db.execute("SELECT 1 FROM phones WHERE id=?", (kid_ext,)).fetchone():
                raise HTTPException(400, "Extension already exists")
            owner = db.execute(
                "SELECT family_id FROM phones WHERE substr(id,1,2)=substr(?,1,2) AND family_id!='' LIMIT 1",
                (kid_ext,)).fetchone()
            if owner:
                raise HTTPException(400, f"Extension block {kid_ext[:2]}x belongs to family '{owner['family_id']}'")
            block = int(kid_ext[:2])
        else:
            block = next_free_block(db)
            kid_ext = f"{block}0"
        if len(req.cells) > 8:
            raise HTTPException(400, "Too many cell contacts")

        db.execute("INSERT INTO families (id, name, created_at) VALUES (?,?,?)",
                   (fid, fname, int(time.time())))

        # Kid line: physical box ext + disabled default quiet hours + its own parent login.
        # New families default to TLS transport: their box will be provisioned onto TLS:5091
        # (survives ISP SIP-ALG mangling — the T-Mobile failure). The template renders
        # the TLS profile from sip_transport; the box must also be set to TLS at first setup
        # (new-box runbook) since a fresh box won't flip transport from provisioning alone.
        db.execute(
            "INSERT INTO phones (id, name, sip_password, mac, webrtc, family_id, type, admin_pw, sip_transport) VALUES (?,?,?,?,0,?,?,?,?)",
            (kid_ext, kid_name, gen_sip_secret(), "", fid, "child", gen_admin_pw(), "tls"))
        db.execute("INSERT INTO quiet_hours (phone_id, enabled, start, end) VALUES (?,0,'20:00','07:00')", (kid_ext,))
        # Disambiguate the username so a slug collision can NEVER leave a family with a box
        # but no login (previously returned ok:true with login:null and locked them out).
        base_uname = fid.replace("_", "") or "family"
        uname, _n = base_uname, 1
        while db.execute("SELECT 1 FROM users WHERE username=?", (uname,)).fetchone():
            _n += 1
            uname = f"{base_uname}{_n}"
        login_pw = gen_admin_pw()
        db.execute(
            "INSERT INTO users (username, password_hash, role, name, admin, family_id) VALUES (?,?,?,?,0,?)",
            (uname, hp(login_pw), "parent", fname, fid))
        db.execute("INSERT INTO user_phones (username, phone_id) VALUES (?,?)", (uname, kid_ext))
        login = {"username": uname, "password": login_pw, "welcome_link": _make_welcome_link(db, uname)}

        # Parent cells: virtual forward exts in the same block, kid may dial them,
        # and each cell is inbound-whitelisted to reach the kid.
        cells_out, next_ext = [], int(kid_ext) + 1
        for c in req.cells:
            cell = normalize_cell(c.cell)
            cname = c.name.strip()[:60] or "Cell"
            while db.execute("SELECT 1 FROM phones WHERE id=?", (str(next_ext),)).fetchone():
                next_ext += 1
            if next_ext >= (block + 1) * 10:
                raise HTTPException(400, "Extension block full — too many cells")
            cext = str(next_ext)
            db.execute(
                "INSERT INTO phones (id, name, sip_password, webrtc, family_id, type) VALUES (?,?,?,0,?,?)",
                (cext, cname, gen_sip_secret(), fid, "parent"))
            db.execute(
                "INSERT INTO connections (phone_a, phone_b, status, requested_by, type) VALUES (?,?,?,?,?)",
                (*conn_pair(kid_ext, cext), "active", "admin", "family"))
            db.execute("INSERT INTO pstn_forward (ext, cell, label) VALUES (?,?,?)", (cext, cell, cname))
            # Additive: if this parent's cell is already approved by another family, add the
            # new kid's ext to that row instead of skipping (which silently left the newly
            # onboarded parent unable to call their own child).
            merge_wl_exts(db, cell, cname, fid, [kid_ext])
            cells_out.append({"ext": cext, "name": cname, "cell": cell})
            next_ext += 1

        # Friend requests stay double-opt-in: pending until the other family approves.
        pending = []
        for target in req.connect_to:
            if target != kid_ext and db.execute("SELECT 1 FROM phones WHERE id=?", (target,)).fetchone():
                # requested_by = the NEW family's kid (the real originator). Was 'admin',
                # which let the new family self-approve its own outgoing request (the other
                # family never consented). Now the approve guard sees a real requesting family.
                db.execute(
                    "INSERT OR IGNORE INTO connections (phone_a, phone_b, status, requested_by, type) VALUES (?,?,?,?,?)",
                    (*conn_pair(kid_ext, target), "pending", kid_ext, "guest"))
                pending.append(target)

        if req.request_id:
            db.execute("UPDATE line_requests SET status=? WHERE id=?", ("approved", req.request_id))
        db.commit()
        apply_config(db)
        return {"ok": True, "family_id": fid, "kid_ext": kid_ext, "login": login,
                "cells": cells_out, "pending_connections": pending}
    finally:
        db.close()

@app.post("/api/families/{fid}/offboard")
def offboard_family(fid: str, user=Depends(req_admin)):
    # Full cascade for a departed family. Plain delete_family refuses when phones
    # exist, and deleting pieces by hand orphaned working logins with network
    # visibility — this removes everything in one transaction.
    db = get_db()
    try:
        fam = db.execute("SELECT id, name FROM families WHERE id=?", (fid,)).fetchone()
        if not fam:
            raise HTTPException(404, "Family not found")
        if (user["family_id"] or "") == fid:
            raise HTTPException(400, "Refusing to offboard your own family")
        phone_ids = [p["id"] for p in db.execute("SELECT id FROM phones WHERE family_id=?", (fid,)).fetchall()]
        usernames = [u["username"] for u in db.execute("SELECT username FROM users WHERE family_id=?", (fid,)).fetchall()]
        for pid in phone_ids:
            for tbl, col in (("phones", "id"), ("speed_dials", "target"), ("quiet_hours", "phone_id"),
                             ("snooze", "phone_id"), ("last_seen", "phone_id"),
                             ("user_phones", "phone_id"), ("pstn_forward", "ext")):
                db.execute(f"DELETE FROM {tbl} WHERE {col}=?", (pid,))
            db.execute("DELETE FROM connections WHERE phone_a=? OR phone_b=?", (pid, pid))
        for uname in usernames:
            db.execute("DELETE FROM sessions WHERE username=?", (uname,))
            db.execute("DELETE FROM user_phones WHERE username=?", (uname,))
            db.execute("DELETE FROM users WHERE username=?", (uname,))
        # Whitelist rows are shared across families (one row per number), so the old blanket
        # DELETE ... WHERE family_id=? cut OTHER families' kids off from numbers they still
        # approve — offboarding 'grandparents' would have deleted a shared contact outright and taken
        # it away from the other families' kids. Strip only this family's extensions (their
        # phones are deleted above), drop a row only when nothing is left, and re-home a
        # surviving row this family owned so it is never left owned by a family that is gone.
        purge_ext_from_whitelist(db, phone_ids)
        for _pid in phone_ids:
            clpeer_forget_phone(db, _pid)
        for r in db.execute("SELECT cell, allowed_exts FROM pstn_whitelist WHERE family_id=?", (fid,)).fetchall():
            owner = ""
            for e in wl_exts(r["allowed_exts"]):
                o = db.execute("SELECT family_id FROM phones WHERE id=?", (e,)).fetchone()
                if o and o["family_id"]:
                    owner = o["family_id"]
                    break
            db.execute("UPDATE pstn_whitelist SET family_id=? WHERE cell=?", (owner, r["cell"]))
        db.execute("DELETE FROM families WHERE id=?", (fid,))
        db.commit()
        apply_config(db)
        return {"ok": True, "removed": {"family": fam["name"], "phones": phone_ids, "users": usernames}}
    finally:
        db.close()

@app.get("/api/families/my-code")
def my_family_code(user=Depends(get_user)):
    # The caller's family pairing code — share it with a family you want to connect with.
    fam_id = get_user_family_id(user)
    if not fam_id:
        return {"code": None}
    db = get_db()
    try:
        return {"code": family_invite_code(db, fam_id)}
    finally:
        db.close()

class PairReq(BaseModel):
    code: str

@app.post("/api/families/pair")
def pair_family(req: PairReq, user=Depends(get_user)):
    # Private-by-default pairing: instead of browsing every family, you enter another
    # family's code. That creates PENDING guest connections between the two families'
    # connectable phones — still double-opt-in, so the other side approves what it wants.
    my_fam = get_user_family_id(user)
    if not my_fam:
        raise HTTPException(400, "Your account isn't in a family yet")
    code = (req.code or "").strip().upper()
    if not code:
        raise HTTPException(400, "Enter a pairing code")
    if not _rl_ok("pair:" + user["username"]):
        raise HTTPException(429, "Too many wrong codes. Wait a few minutes and try again.")
    db = get_db()
    try:
        target = db.execute("SELECT id, name FROM families WHERE UPPER(invite_code)=?", (code,)).fetchone()
        if not target:
            _rl_fail("pair:" + user["username"])
            raise HTTPException(404, "No family has that code — double-check it with them")
        if target["id"] == my_fam:
            raise HTTPException(400, "That's your own family's code")
        mine = connectable_phone_ids(db, my_fam)
        theirs = connectable_phone_ids(db, target["id"])
        if not mine or not theirs:
            raise HTTPException(400, "One of the families has no connectable phones yet")
        requester = mine[0]
        created = 0
        for a in mine:
            for b in theirs:
                if get_connection(db, a, b):
                    continue
                db.execute(
                    "INSERT INTO connections (phone_a, phone_b, status, requested_by, type) VALUES (?,?,?,?,?)",
                    (*conn_pair(a, b), "pending", requester, "guest"))
                created += 1
        db.commit()
        return {"ok": True, "family_name": target["name"], "created": created}
    finally:
        db.close()

@app.get("/api/families/available")
def available_families(user=Depends(get_user)):
    db = get_db()
    try:
        my_family_id = get_user_family_id(user)
        my_family_phones = get_family_phone_ids(db, my_family_id) if my_family_id else list(user.get("phones", []))
        # Guest connections only make sense between phones that can originate calls:
        # exclude virtual cell-forwards (they never dial) and the admin line.
        fwd_exts = pstn_forward_exts(db)
        webrtc_map = {p["id"]: p["webrtc"] for p in db.execute("SELECT id, webrtc FROM phones").fetchall()}
        def connectable(pid):
            return pid != "100" and not (pid in fwd_exts and not webrtc_map.get(pid))
        my_family_phones = [pid for pid in my_family_phones if connectable(pid)]
        my_family_phone_names = {}
        for pid in my_family_phones:
            p = db.execute("SELECT name FROM phones WHERE id=?", (pid,)).fetchone()
            if p:
                my_family_phone_names[pid] = p["name"]
        is_admin = user["role"] == "admin"
        result = []
        for fam in db.execute("SELECT * FROM families").fetchall():
            if fam["id"] == my_family_id:
                continue
            fam_phones = [p for p in get_family_phones(db, fam["id"]) if connectable(p["id"])]
            # PRIVACY: a non-admin only sees a family they ALREADY share a connection with
            # (to manage it). Discovering + connecting to a new family happens via its pairing
            # code, never by browsing the whole directory. Admins still see everyone.
            if not is_admin:
                shares = False
                for p in fam_phones:
                    for my_pid in my_family_phones:
                        conn = get_connection(db, p["id"], my_pid)
                        if conn and conn["status"] in ("active", "pending", "revoked"):
                            shares = True
                            break
                    if shares:
                        break
                if not shares:
                    continue
            available_phones = []
            for p in fam_phones:
                connected_to = []
                not_connected_to = []
                for my_pid in my_family_phones:
                    conn = get_connection(db, p["id"], my_pid)
                    if conn and conn["status"] in ("active", "pending"):
                        connected_to.append({"id": my_pid, "name": my_family_phone_names.get(my_pid, my_pid), "status": conn["status"]})
                    else:
                        not_connected_to.append({"id": my_pid, "name": my_family_phone_names.get(my_pid, my_pid)})
                available_phones.append({
                    "id": p["id"], "name": p["name"],
                    "type": p.get("type", "child"),
                    "connected_to": connected_to,
                    "not_connected_to": not_connected_to,
                    "fully_connected": len(not_connected_to) == 0,
                })
            has_available = any(not ph["fully_connected"] for ph in available_phones)
            result.append({
                "id": fam["id"], "name": fam["name"],
                "phones": available_phones, "has_available": has_available,
            })
        return {"families": result}
    finally:
        db.close()

# ============================================================
# Routes — Phone/User Family Assignment
# ============================================================
@app.put("/api/phones/{pid}/family")
async def set_phone_family(pid: str, request: Request, user=Depends(req_admin)):
    body = await request.json()
    new_family_id = body.get("family_id", "")
    db = get_db()
    try:
        phone = db.execute("SELECT * FROM phones WHERE id=?", (pid,)).fetchone()
        if not phone:
            raise HTTPException(404, "Phone not found")
        old_family_id = phone["family_id"] or ""
        if old_family_id:
            old_family_phones = get_family_phone_ids(db, old_family_id)
            for other_id in old_family_phones:
                if other_id != pid:
                    db.execute(
                        "DELETE FROM connections WHERE type='family' AND ((phone_a=? AND phone_b=?) OR (phone_a=? AND phone_b=?))",
                        (pid, other_id, other_id, pid)
                    )
        db.execute("UPDATE phones SET family_id=? WHERE id=?", (new_family_id, pid))
        if new_family_id:
            create_family_connections(db, pid, new_family_id)
        db.commit()
        apply_config(db)
        return {"ok": True}
    finally:
        db.close()

@app.put("/api/users/{username}/family")
async def set_user_family(username: str, request: Request, user=Depends(req_admin)):
    body = await request.json()
    new_family_id = body.get("family_id", "")
    db = get_db()
    try:
        target_user = db.execute("SELECT username FROM users WHERE username=?", (username,)).fetchone()
        if not target_user:
            raise HTTPException(404, "User not found")
        db.execute("UPDATE users SET family_id=? WHERE username=?", (new_family_id, username))
        db.commit()
        return {"ok": True}
    finally:
        db.close()

# ============================================================
# Routes — Server Info
# ============================================================
@app.get("/api/server-info")
def server_info(user=Depends(req_admin)):
    uptime = acmd("core show uptime")
    channels = acmd("core show channels count")
    return {"uptime": uptime.strip(), "channels": channels.strip()}

# ============================================================
# Routes — Provisioning
# ============================================================
@app.get("/provision/{token}/cfg{mac}.xml", response_class=Response)
def provision_device_secure(token: str, mac: str):
    # Authenticated path: only boxes pre-staged with the secret token can fetch.
    cfg = load_provision_config()
    if not secrets.compare_digest(token, cfg["provision_token"]):
        raise HTTPException(404, "Not found")
    mac_clean = mac.lower().replace(":", "").replace("-", "").strip()
    if not re.fullmatch(r"[0-9a-f]{12}", mac_clean):
        raise HTTPException(404, "Unknown device")     # never match a phone whose serial is still blank
    db = get_db()
    try:
        phone = db.execute("SELECT * FROM phones WHERE lower(mac)=?", (mac_clean,)).fetchone()
        if not phone:
            raise HTTPException(404, "Unknown device")
        # Tell the box to keep using the secure (tokened) path on every future check-in.
        server = cfg["provision_base_url"].rstrip("/") + "/" + token
        record_provision(db, phone["id"], secure=True)
        return Response(content=build_provision_xml(phone, cfg, server), media_type="application/xml")
    finally:
        db.close()

@app.get("/api/provision/config")
def get_provision_config(user=Depends(req_admin)):
    cfg = load_provision_config()
    base = cfg["provision_base_url"].rstrip("/")
    return {
        "sip_server": cfg["sip_server"],
        "provision_base_url": base,
        "provision_token": cfg["provision_token"],
        # The exact "Config Server Path" to set on a new box during pre-stage:
        "secure_server_path": f"{base}/{cfg['provision_token']}/",
        "default_admin_pw": cfg["default_admin_pw"],
    }

@app.put("/api/provision/config")
async def set_provision_config(request: Request, user=Depends(req_admin)):
    body = await request.json()
    cfg = load_provision_config()
    if body.get("sip_server"):
        cfg["sip_server"] = body["sip_server"].strip()
    if body.get("provision_base_url"):
        cfg["provision_base_url"] = body["provision_base_url"].strip().rstrip("/")
    if body.get("default_admin_pw"):
        cfg["default_admin_pw"] = body["default_admin_pw"].strip()
    if body.get("rotate_token"):
        cfg["provision_token"] = secrets.token_urlsafe(24)
    save_provision_config(cfg)
    base = cfg["provision_base_url"].rstrip("/")
    return {"ok": True, "sip_server": cfg["sip_server"], "secure_server_path": f"{base}/{cfg['provision_token']}/"}

@app.post("/api/phones/{pid}/rotate-secret")
def rotate_phone_secret(pid: str, user=Depends(req_admin)):
    # Generate strong random SIP + admin secrets for a device, then reload Asterisk.
    # The box picks up the new SIP password on its next provisioning check-in.
    db = get_db()
    try:
        phone = db.execute("SELECT * FROM phones WHERE id=?", (pid,)).fetchone()
        if not phone:
            raise HTTPException(404, "Phone not found")
        new_sip, new_admin = gen_sip_secret(), gen_admin_pw()
        db.execute("UPDATE phones SET sip_password=?, admin_pw=? WHERE id=?", (new_sip, new_admin, pid))
        # NOTE: device SIP secret is intentionally NOT coupled to the parent's app login.
        # (It used to reset the login password to the SIP secret, silently locking parents
        # out on routine box maintenance.) Use the admin "Reset PW" button to change a login.
        db.commit()
        apply_config(db)
        return {"ok": True, "sip_password": new_sip, "admin_pw": new_admin}
    finally:
        db.close()

@app.post("/api/phones/{pid}/onboard")
async def onboard_phone(pid: str, request: Request, user=Depends(req_admin)):
    # Web equivalent of the `onboard-box` CLI: set MAC + rotate strong secrets,
    # reload Asterisk, and return the creds + the exact Config Server Path to enter.
    body = await request.json()
    mac = body.get("mac", "").lower().replace(":", "").replace("-", "").strip()
    db = get_db()
    try:
        phone = db.execute("SELECT * FROM phones WHERE id=?", (pid,)).fetchone()
        if not phone:
            raise HTTPException(404, "Phone not found")
        new_sip, new_admin = gen_sip_secret(), gen_admin_pw()
        db.execute("UPDATE phones SET mac=?, sip_password=?, admin_pw=? WHERE id=?",
                   (mac, new_sip, new_admin, pid))
        # Device secret is NOT coupled to the parent's app login (see rotate_phone_secret):
        # re-onboarding a box must never silently change a parent's password.
        db.commit()
        apply_config(db)
        cfg = load_provision_config()
        if "v2" in body and mac:
            # Newer "V2" boxes need two extra settings; remember which boxes are V2.
            v2 = {m.lower() for m in (cfg.get("v2_macs") or [])}
            (v2.add if body.get("v2") else v2.discard)(mac)
            if v2 != {m.lower() for m in (cfg.get("v2_macs") or [])}:
                cfg["v2_macs"] = sorted(v2)
                save_provision_config(cfg)
        base = cfg["provision_base_url"].rstrip("/")
        secure_url = f"{base}/{cfg['provision_token']}/"
        return {
            "ok": True, "v2": mac in {m.lower() for m in (cfg.get("v2_macs") or [])},
            "name": phone["name"], "mac": mac,
            "sip_password": new_sip, "admin_pw": new_admin,
            "current_box_login": cfg.get("default_admin_pw", ""),
            "config_server_path": secure_url.split("://", 1)[-1],  # host+path for the box field
            "secure_url": secure_url,
        }
    finally:
        db.close()

@app.get("/api/phones/{pid}/secret")
def reveal_phone_secret(pid: str, user=Depends(req_admin)):
    # On-demand single-secret reveal for admins (replaces the always-on plaintext list).
    db = get_db()
    try:
        p = db.execute("SELECT sip_password, admin_pw FROM phones WHERE id=?", (pid,)).fetchone()
        if not p:
            raise HTTPException(404, "Phone not found")
        return {"id": pid, "sip_password": p["sip_password"], "admin_pw": p["admin_pw"] or ""}
    finally:
        db.close()

@app.put("/api/phones/{pid}/mac")
async def update_phone_mac(pid: str, request: Request, user=Depends(req_admin)):
    body = await request.json()
    mac = body.get("mac", "").lower().replace(":", "").replace("-", "").strip()
    db = get_db()
    try:
        db.execute("UPDATE phones SET mac=? WHERE id=?", (mac, pid))
        db.commit()
        return {"ok": True}
    finally:
        db.close()

# ============================================================
# Routes — Line Requests (public + admin)
# ============================================================
@app.get("/api/phones-public")
def public_phones():
    # REMOVED: this unauthenticated endpoint enumerated every child's name + extension to
    # the open internet. The /request page now asks in free text who the family already
    # knows; the admin resolves connections at approval time.
    raise HTTPException(410, "Gone")

@app.post("/api/line-requests")
def submit_line_request(req: LineRequestReq, request: Request):
    if not _lr_ok(_client_ip(request)):
        raise HTTPException(429, "Too many requests. Please try again later.")
    db = get_db()
    try:
        # This is an UNAUTHENTICATED public endpoint — cap every field so a script can't
        # bloat the DB or flood the admin inbox with megabyte payloads.
        req.parent_name = (req.parent_name or "")[:80]
        req.child_name = (req.child_name or "")[:80]
        req.contact = (req.contact or "")[:80]
        req.address = (req.address or "")[:200]
        req.note = (req.note or "")[:500]
        req.connect_to = [str(x)[:8] for x in (req.connect_to or [])][:20]
        connect_to = ",".join(req.connect_to) if req.connect_to else ""
        db.execute(
            "INSERT INTO line_requests (id, parent_name, child_name, contact, address, connect_to, note, status, submitted) VALUES (?,?,?,?,?,?,?,?,?)",
            (secrets.token_hex(8), req.parent_name, req.child_name, req.contact, req.address, connect_to, req.note, "pending", time.time())
        )
        db.commit()
        notify_admin_async(
            "CurlyLine: new line request",
            f"Parent: {req.parent_name}\nChild: {req.child_name}\nContact: {req.contact}\n"
            f"Address: {req.address}\nKnows: {connect_to or '-'}\nNote: {req.note or '-'}\n\n"
            f"Review at {APP_URL} (Requests).",
        )
        return {"ok": True, "message": "Request submitted! You'll hear back soon."}
    finally:
        db.close()

@app.get("/api/line-requests")
def list_line_requests(user=Depends(req_admin)):
    db = get_db()
    try:
        reqs = []
        for r in db.execute("SELECT * FROM line_requests").fetchall():
            rd = dict(r)
            connect_to_ids = [x for x in (rd.get("connect_to") or "").split(",") if x]
            rd["connect_to"] = connect_to_ids
            names = []
            for pid in connect_to_ids:
                p = db.execute("SELECT name FROM phones WHERE id=?", (pid,)).fetchone()
                names.append(p["name"] if p else pid)
            rd["connect_to_names"] = names
            reqs.append(rd)
        return {"requests": reqs}
    finally:
        db.close()

@app.delete("/api/line-requests/{req_id}")
def dismiss_line_request(req_id: str, user=Depends(req_admin)):
    db = get_db()
    try:
        db.execute("DELETE FROM line_requests WHERE id=?", (req_id,))
        db.commit()
        return {"ok": True}
    finally:
        db.close()

@app.put("/api/line-requests/{req_id}")
async def update_line_request_status(req_id: str, request: Request, user=Depends(req_admin)):
    body = await request.json()
    new_status = body.get("status", "pending")
    db = get_db()
    try:
        db.execute("UPDATE line_requests SET status=? WHERE id=?", (new_status, req_id))
        db.commit()
        return {"ok": True}
    finally:
        db.close()

# ============================================================
# Public request page
# ============================================================
REQUEST_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>Request a Curly Line</title>
<meta name="description" content="Request a private phone line for your child on the Curly Line family network.">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,400;9..144,600;9..144,700;9..144,800&family=DM+Sans:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root{--cream:#faf6f0;--warm:#d4a853;--warmDark:#b8923a;--brown:#3d2e1a;--brownLight:#5c4a32;--brownSoft:#8b7355;--green:#5a9e5a;--greenSoft:#e8f2e8;--red:#c0392b;--bg:#fdfbf7;--cardBg:#fff;--border:#e8dcc8}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'DM Sans',-apple-system,sans-serif;color:var(--brown);background:var(--bg);-webkit-font-smoothing:antialiased;min-height:100vh}
h1,h2,h3{font-family:'Fraunces',Georgia,serif}
nav{position:fixed;top:0;left:0;right:0;z-index:100;background:rgba(253,251,247,0.9);backdrop-filter:blur(12px);border-bottom:1px solid var(--border);padding:14px 24px;display:flex;align-items:center;justify-content:space-between}
.nav-logo{font-family:'Fraunces',serif;font-size:20px;font-weight:700;color:var(--brown);text-decoration:none;display:flex;align-items:center;gap:8px}
.nav-logo span{font-size:22px}
.nav-cta{background:var(--brown);color:var(--cream);padding:8px 20px;border-radius:100px;font-size:14px;font-weight:600;text-decoration:none;transition:all .2s}
.nav-cta:hover{background:var(--brownLight);color:#fff}
.wrap{max-width:560px;margin:0 auto;padding:100px 20px 60px}
.card{background:var(--cardBg);border:1px solid var(--border);border-radius:16px;padding:28px 24px;margin-bottom:20px;box-shadow:0 2px 12px rgba(61,46,26,0.06)}
.card h2{font-size:20px;font-weight:700;color:var(--brown);margin-bottom:4px}
.card .sub{color:var(--brownSoft);font-size:14px;margin-bottom:20px;line-height:1.5}
.features{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:16px}
.feature{background:var(--bg);border-radius:12px;padding:16px 14px;border:1px solid var(--border)}
.feature .icon{font-size:24px;margin-bottom:6px}
.feature .title{font-size:13px;font-weight:600;color:var(--brown);margin-bottom:2px}
.feature .desc{font-size:12px;color:var(--brownSoft);line-height:1.4}
.how-it-works{margin-top:20px}
.how-label{font-size:14px;font-weight:700;color:var(--warm);margin-bottom:10px;margin-top:16px;font-family:'Fraunces',serif}
.step{display:flex;gap:12px;padding:8px 0;align-items:flex-start}
.step-num{width:28px;height:28px;border-radius:50%;background:var(--warm);color:#fff;font-size:13px;font-weight:700;display:flex;align-items:center;justify-content:center;flex-shrink:0;font-family:'Fraunces',serif}
.step-text{font-size:14px;color:var(--brown);line-height:1.4}
.step-text span{color:var(--brownSoft);font-size:12px;display:block;margin-top:2px}
label{display:block;font-size:13px;color:var(--brownSoft);margin-bottom:5px;margin-top:16px;font-weight:500}
label:first-of-type{margin-top:0}
.input{width:100%;background:var(--bg);border:1px solid var(--border);color:var(--brown);border-radius:10px;padding:11px 14px;font-size:15px;outline:none;font-family:'DM Sans',sans-serif;transition:border-color .2s}
.input:focus{border-color:var(--warm);box-shadow:0 0 0 3px rgba(212,168,83,0.12)}
textarea.input{min-height:70px;resize:vertical}
.check-group{display:flex;flex-direction:column;gap:10px;margin-top:6px}
.check-item{display:flex;align-items:center;gap:10px;font-size:15px;color:var(--brown)}
.check-item input[type=checkbox]{width:18px;height:18px;accent-color:var(--warm);cursor:pointer}
.submit-btn{width:100%;padding:14px;border-radius:100px;border:none;background:var(--warm);color:#fff;font-size:16px;font-weight:600;cursor:pointer;margin-top:24px;font-family:'DM Sans',sans-serif;transition:all .3s;box-shadow:0 4px 24px rgba(212,168,83,0.3)}
.submit-btn:hover{background:var(--warmDark);transform:translateY(-2px);box-shadow:0 8px 32px rgba(212,168,83,0.4)}
.submit-btn:disabled{opacity:.5;cursor:not-allowed;transform:none}
.success{text-align:center;padding:40px 20px}
.success .icon{font-size:48px;margin-bottom:16px}
.success h2{color:var(--green);font-size:22px;margin-bottom:10px}
.success p{color:var(--brownSoft);font-size:15px;line-height:1.5}
.error{color:var(--red);font-size:13px;margin-top:8px}
footer{padding:32px 24px;text-align:center;border-top:1px solid var(--border);margin-top:20px}
footer p{font-size:13px;color:var(--brownSoft)}
footer a{color:var(--warm);text-decoration:none}
footer a:hover{text-decoration:underline}
@keyframes fadeUp{from{opacity:0;transform:translateY(16px)}to{opacity:1;transform:translateY(0)}}
.card{animation:fadeUp .5s ease-out both}
.card:nth-child(2){animation-delay:.15s}
@media(max-width:500px){.features{grid-template-columns:1fr}.wrap{padding:90px 16px 40px}.card{padding:22px 18px}}
</style>
</head>
<body>
<nav>
<a href="/" class="nav-logo"><span>📞</span> Curly Line</a>
<a href="/" class="nav-cta">← Back to Home</a>
</nav>
<div class="wrap" id="app">
<div class="card">
<h2>What is Curly Line?</h2>
<div class="sub">A private phone network for kids and family — no screens, no internet, no strangers. Just real phone calls between the people who matter.</div>
<div class="features">
<div class="feature"><div class="icon">📞</div><div class="title">Real Phones</div><div class="desc">A dedicated corded phone your child can use to call grandma, cousins, or friends.</div></div>
<div class="feature"><div class="icon">🔒</div><div class="title">Private Network</div><div class="desc">No outside calls in or out. Only approved connections can ring each other.</div></div>
<div class="feature"><div class="icon">👨‍👩‍👧</div><div class="title">Parent Controls</div><div class="desc">You decide who your child can call. Set quiet hours and snooze when needed.</div></div>
<div class="feature"><div class="icon">🔌</div><div class="title">Plug & Play</div><div class="desc">We ship you a pre-configured phone adapter. Plug into your router and go.</div></div>
</div>
<div class="how-it-works">
<div class="how-label">How it works</div>
<div class="step"><div class="step-num">1</div><div class="step-text">Fill out the request form below<span>Tell us who's calling and who they want to reach</span></div></div>
<div class="step"><div class="step-num">2</div><div class="step-text">We'll set up your line and ship your phone adapter<span>A small box that plugs into your home router</span></div></div>
<div class="step"><div class="step-num">3</div><div class="step-text">Plug in, pick up, and start calling<span>Connect a corded phone and you're on the network</span></div></div>
</div>
</div>
<div class="card">
<h2>Request a Curly Line</h2>
<div class="sub">Interested? Fill out this form and we'll get back to you!</div>
<form id="reqForm" onsubmit="return submitForm(event)">
<label>Your Name (Parent)</label>
<input class="input" id="f_parent" required placeholder="Jane Smith">
<label>Child's Name</label>
<input class="input" id="f_child" required placeholder="Lily">
<label>Email or Phone Number</label>
<input class="input" id="f_contact" required placeholder="jane@email.com or (555) 123-4567">
<label>Mailing Address (for phone hardware)</label>
<textarea class="input" id="f_address" required placeholder="123 Main St&#10;Grand Rapids, MI 49503"></textarea>
<label>Who does your child already know on Curly Line?</label>
<input class="input" id="f_known" placeholder="e.g. the Smith kids, Grandma Jo — we'll set up the connections">
<label>Anything else we should know?</label>
<textarea class="input" id="f_note" placeholder="Optional notes..."></textarea>
<div id="formError" class="error" style="display:none"></div>
<button type="submit" class="submit-btn" id="submitBtn">📞 Request a Curly Line</button>
</form>
</div>
</div>
<div class="wrap" id="successMsg" style="display:none">
<div class="card success">
<div class="icon">✅</div>
<h2>Request Submitted!</h2>
<p>Thanks! We'll review your request and get back to you soon with next steps. We can't wait to get your family connected.</p>
</div>
</div>
<footer>
<p>📞 <a href="/">Curly Line</a> — A family phone network</p>
</footer>
<script>
async function submitForm(e){
  e.preventDefault();
  const btn=document.getElementById('submitBtn');
  const err=document.getElementById('formError');
  btn.disabled=true;err.style.display='none';
  const known=document.getElementById('f_known').value.trim();
  const note=document.getElementById('f_note').value.trim();
  const combinedNote=known?('Already knows: '+known+(note?('\n\n'+note):'')):note;
  try{
    const r=await fetch('/api/line-requests',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({
        parent_name:document.getElementById('f_parent').value,
        child_name:document.getElementById('f_child').value,
        contact:document.getElementById('f_contact').value,
        address:document.getElementById('f_address').value,
        connect_to:[],
        note:combinedNote,
      })
    });
    if(r.ok){document.getElementById('app').style.display='none';document.getElementById('successMsg').style.display='block'}
    else{const d=await r.json();err.textContent=d.detail||'Error submitting';err.style.display='block';btn.disabled=false}
  }catch(ex){err.textContent='Network error';err.style.display='block';btn.disabled=false}
  return false;
}
</script>
</body>
</html>"""

@app.get("/request", response_class=HTMLResponse)
def request_page():
    return REQUEST_PAGE

# ============================================================
# Serve frontend
# ============================================================
def _read_static(name, fallback="index.html"):
    p = STATIC_DIR / name
    if p.exists():
        return p.read_text()
    fb = STATIC_DIR / fallback
    return fb.read_text() if fb.exists() else "<h1>Curly Line</h1>"

@app.get("/", response_class=HTMLResponse)
def serve():
    # Default = the minimal FAMILY app. Admins are redirected to /admin (full app) by family.html;
    # parents who land on /admin are redirected back here by index.html.
    return _read_static("family.html")

@app.get("/admin", response_class=HTMLResponse)
def serve_admin():
    # The full app (box provisioning, families, users, etc.) — parents get redirected to / by index.html.
    return _read_static("index.html")

@app.get("/family", response_class=HTMLResponse)
def serve_family():
    return _read_static("family.html")

@app.get("/manifest.json")
def manifest():
    p = STATIC_DIR / "manifest.json"
    return Response(content=p.read_text() if p.exists() else "{}", media_type="application/json")

@app.get("/icon-{size}.png")
def icon(size: str):
    p = STATIC_DIR / f"icon-{size}.png"
    if p.exists():
        return Response(content=p.read_bytes(), media_type="image/png")
    raise HTTPException(404)

# ============================================================
# Bootstrap — one round trip for everything the app needs on load (2.1)
# ============================================================
@app.get("/api/bootstrap")
def bootstrap(user=Depends(get_user)):
    out = {
        "status": api_status(user), "phones": list_phones(user), "speed_dials": list_sd(user),
        "quiet_hours": list_qh(user), "calls": get_calls(user), "connections": list_connections(user),
        "whitelist": list_whitelist(user), "contacts": list_contacts(user),
        "families_available": available_families(user), "my_code": my_family_code(user),
    }
    if user["role"] == "admin":
        out.update({"users": list_users(user), "server_info": server_info(user),
                    "line_requests": list_line_requests(user), "families": list_families(user),
                    "forwards": list_forwards(user)})
    return out

# ============================================================
# Ring it — make a box ring so a parent can prove it works / find it (3.2)
# ============================================================
_ring_last = {}
RING_COOLDOWN = 30

@app.post("/api/phones/{pid}/ring")
def ring_phone(pid: str, user=Depends(get_user)):
    db = get_db()
    try:
        p = db.execute("SELECT * FROM phones WHERE id=?", (pid,)).fetchone()
        if not p:
            raise HTTPException(404, "Unknown phone")
        if user["role"] != "admin":
            fam = get_user_family_id(user)
            mine = get_family_phone_ids(db, fam) if fam else list(user.get("phones", []))
            if pid not in mine:
                raise HTTPException(403, "Not your phone")
        if p["webrtc"] or pid in pstn_forward_exts(db):
            raise HTTPException(400, "Only a real Curly Line phone can be rung")
        if get_cached_status().get(pid) != "online":
            raise HTTPException(409, "That phone is offline right now")
        now = time.time()
        if now - _ring_last.get(pid, 0) < RING_COOLDOWN:
            raise HTTPException(429, "Already ringing — give it half a minute")
        _ring_last[pid] = now
        # Direct channel originate: bypasses the dialplan (no permission/quiet-hour gate, this
        # is the owner asking), rings up to 30s, plays a short test clip if picked up.
        out = acmd(f"channel originate PJSIP/{pid} application Playback tt-monkeys")
        if out.startswith("Error:"):
            raise HTTPException(500, "Could not reach the phone system")
        print(f"RING {pid} by {user.get('username', '?')}", flush=True)
        return {"ok": True, "id": pid, "seconds": 30}
    finally:
        db.close()

# ============================================================
# Welcome links — one-time sign-in for a new family (3.4)
# ============================================================
WELCOME_TTL = 7 * 24 * 3600
WELCOME_BASE = APP_URL

def _make_welcome_link(db, username):
    raw = secrets.token_urlsafe(24)
    now = time.time()
    db.execute("INSERT INTO welcome_links (token_hash, username, created, expires, used) VALUES (?,?,?,?,NULL)",
               (token_hash(raw), username, now, now + WELCOME_TTL))
    return f"{WELCOME_BASE}/welcome/{raw}"

@app.post("/api/users/{username}/welcome-link")
def make_welcome_link(username: str, user=Depends(req_admin)):
    db = get_db()
    try:
        if not db.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            raise HTTPException(404, "User not found")
        # One live link per user: issuing a new one voids the old.
        db.execute("DELETE FROM welcome_links WHERE username=? AND used IS NULL", (username,))
        link = _make_welcome_link(db, username)
        db.commit()
        return {"ok": True, "username": username, "welcome_link": link, "expires_days": 7}
    finally:
        db.close()

_WELCOME_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Curly Line</title>
<style>body{font-family:-apple-system,system-ui,sans-serif;background:#FBF6EC;color:#2A2622;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
.card{background:#FFFDF8;border:1px solid #EADFC9;border-radius:16px;padding:32px 24px;max-width:360px;text-align:center}h1{color:#0E6E6E;font-size:22px;margin:0 0 8px}p{color:#8C7F6B;font-size:14px;line-height:1.5}</style></head>
<body><div class="card"><h1>__TITLE__</h1><p>__BODY__</p></div>__SCRIPT__</body></html>"""

@app.get("/welcome/{token}", response_class=HTMLResponse)
def welcome(token: str, request: Request):
    ip = _client_ip(request)
    if not _rl_ok("welcome:" + ip):
        raise HTTPException(429, "Too many attempts")
    db = get_db()
    try:
        row = db.execute("SELECT * FROM welcome_links WHERE token_hash=?", (token_hash(token),)).fetchone()
        now = time.time()
        if not row or row["used"] or row["expires"] < now or not db.execute("SELECT 1 FROM users WHERE username=?", (row["username"],)).fetchone():
            _rl_fail("welcome:" + ip)
            return _WELCOME_PAGE.replace("__TITLE__", "This link has expired").replace(
                "__BODY__", "Welcome links work once and for 7 days. Ask the person who set up your phones to send a new one, or sign in with your username and password.").replace("__SCRIPT__", "")
        db.execute("UPDATE welcome_links SET used=? WHERE token_hash=?", (now, row["token_hash"]))
        db.commit()
        session = new_session(db, row["username"])
        print(f"WELCOME redeemed for {row['username']} from {ip}", flush=True)
        script = ("<script>try{localStorage.setItem('cl_token'," + repr(session) + ");localStorage.removeItem('cl_welcome_seen')}catch(e){}"
                  "setTimeout(function(){location.replace('/')},600);</script>")
        return _WELCOME_PAGE.replace("__TITLE__", "Welcome to Curly Line 👋").replace(
            "__BODY__", "Signing you in&hellip; You can change your password any time under Account.").replace("__SCRIPT__", script)
    finally:
        db.close()

@app.get("/health")
def health():
    return {"status": "ok"}
