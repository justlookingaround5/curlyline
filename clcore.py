"""clcore — paths, DB, sessions, secrets, status cache, shared helpers (no HTTP).

Split out of server.py on 2026-09-06. server.py keeps the FastAPI app + routes and re-exports
these names, so `import server; server.apply_config(db)` in ops scripts keeps working.
"""
import os
import re
import csv
import collections
import json
import sqlite3
import subprocess
import hashlib
import bcrypt
import secrets
import time
import threading
import base64
import urllib.request
import urllib.parse
from email.message import EmailMessage
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from fastapi import HTTPException

DEFAULT_TZ = "America/New_York"

# ============================================================
# Config
# ============================================================
APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"


def _load_config_file():
    """Read config.env beside this file for any setting the environment does not already
    give. The service gets these from systemd; this covers scripts run by hand or from cron,
    so they can never fall back to the placeholder name and address."""
    if os.environ.get("CURLYLINE_NO_CONFIG_FILE"):
        return
    try:
        for line in (Path(__file__).resolve().parent / "config.env").read_text().splitlines():
            key, sep, val = line.strip().partition("=")
            if sep and key.startswith("CURLYLINE_"):
                os.environ.setdefault(key, val)
    except OSError:
        pass


_load_config_file()

# Every path is overridable by environment so the test suite and the staging copy can never
# touch the live database or the running PBX.
DATA_DIR = Path(os.environ.get("CURLYLINE_DATA_DIR", "/opt/curlyline/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

ASTERISK_DIR = Path(os.environ.get("CURLYLINE_ASTERISK_DIR", "/etc/asterisk"))
PJSIP_CONF = ASTERISK_DIR / "pjsip.conf"
EXTENSIONS_CONF = ASTERISK_DIR / "extensions.conf"
# Previous successfully-loaded copies, kept by apply_config for automatic rollback.
LAST_GOOD_PJSIP = ASTERISK_DIR / "pjsip.conf.last-good"
LAST_GOOD_EXT = ASTERISK_DIR / "extensions.conf.last-good"
CDR_FILE = Path(os.environ.get("CURLYLINE_CDR_FILE", "/var/log/asterisk/cdr-csv/Master.csv"))
CDR_TAIL_LINES = 5000   # newest rows parsed for the Calls tab; the file itself grows forever
DB_PATH = DATA_DIR / "curlyline.db"
GMAIL_CONFIG = DATA_DIR / "gmail-oauth.json"


# Deployment identity: who this server is on the internet. Set these in the service
# environment (see deploy/config.sample.env). The defaults are documentation-only values.
PUBLIC_IP = os.environ.get("CURLYLINE_PUBLIC_IP", "203.0.113.10")
DOMAIN = os.environ.get("CURLYLINE_DOMAIN", "example.com")
APP_URL = os.environ.get("CURLYLINE_APP_URL", f"https://app.{DOMAIN}")
# Home servers only: the home network's address range(s), comma separated (e.g. 192.168.1.0/24).
# When set, the server is behind a home router: Asterisk is told its public address for
# anything outside that range, and boxes are pointed at the domain name instead of the
# address, because a home address changes.
LOCAL_NET = [n.strip() for n in os.environ.get("CURLYLINE_LOCAL_NET", "").split(",") if n.strip()]


def nat_lines():
    """Extra transport settings for a server behind a home router; empty on a cloud server."""
    if not LOCAL_NET:
        return ""
    return "".join(f"local_net={n}\n" for n in LOCAL_NET) + \
        f"external_media_address={PUBLIC_IP}\nexternal_signaling_address={PUBLIC_IP}\n"

def _send_admin_email(subject, body):
    # Routes set up in the admin app (Settings, Alerts): a push notification and/or SMTP email.
    try:
        import clalert
        for route, ok, detail in clalert.send(subject, body):
            if not ok:
                print(f"admin alert by {route} failed: {detail}", flush=True)
    except Exception as e:
        print(f"admin alert failed: {e}", flush=True)
    # Older route: Gmail API credentials in data/gmail-oauth.json, if present.
    if not GMAIL_CONFIG.exists():
        return
    try:
        cfg = json.loads(GMAIL_CONFIG.read_text())
        data = urllib.parse.urlencode({
            "client_id": cfg["client_id"],
            "client_secret": cfg["client_secret"],
            "refresh_token": cfg["refresh_token"],
            "grant_type": "refresh_token",
        }).encode()
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data)
        with urllib.request.urlopen(req, timeout=15) as r:
            token = json.loads(r.read())["access_token"]
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = cfg["from"]
        msg["To"] = cfg["to"]
        msg.set_content(body)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        req = urllib.request.Request(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
            data=json.dumps({"raw": raw}).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
    except Exception as e:
        print(f"admin email failed: {e}", flush=True)

def notify_admin_async(subject, body):
    threading.Thread(target=_send_admin_email, args=(subject, body), daemon=True).start()

# ============================================================
# Helpers
# ============================================================
def hp(pw):
    # CL-03: all NEW password writes are bcrypt (salted, slow). Legacy unsalted SHA-256
    # hashes still authenticate via verify_pw() and are transparently upgraded on next login.
    return bcrypt.hashpw(pw.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")

def _is_bcrypt(h):
    return isinstance(h, str) and h.startswith("$2")

def verify_pw(pw, stored):
    # Accept bcrypt OR legacy SHA-256 so no one is locked out during the migration.
    if not stored:
        return False
    if _is_bcrypt(stored):
        try:
            return bcrypt.checkpw(pw.encode("utf-8"), stored.encode("utf-8"))
        except Exception:
            return False
    return hashlib.sha256(pw.encode("utf-8")).hexdigest() == stored

def acmd(cmd):
    try:
        return subprocess.run(["asterisk", "-rx", cmd], capture_output=True, text=True, timeout=10).stdout
    except Exception as e:
        return f"Error: {e}"

def now_ts():
    return time.time()

# ============================================================
# Provisioning config + secrets (security hardening)
# ============================================================
PROVISION_CONFIG_PATH = DATA_DIR / "provision-config.json"
PROVISION_DEFAULTS = {
    "sip_server": DOMAIN if LOCAL_NET else PUBLIC_IP,
    # Stable base URL the boxes are told to phone home to (P237). Change this
    # (server-side) to migrate to a different server/domain — boxes pick it up
    # on their next check-in. Prefer a stable DNS name so future moves are DNS-only.
    "provision_base_url": f"https://provision.{DOMAIN}/provision",
    # Secret path token: only boxes pre-staged with this token can fetch configs.
    "provision_token": "",
    # Fallback device admin password for boxes with no per-device password. Change it in
    # the admin app before you provision your first box.
    "default_admin_pw": "change-me-before-provisioning",
    # MAC addresses (lowercase, no separators) of HT80x *V2* boxes. V2-only settings
    # (nightly reboot, SIP header trimming) are sent only to these.
    "v2_macs": [],
}

def save_provision_config(cfg):
    PROVISION_CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    try:
        os.chmod(PROVISION_CONFIG_PATH, 0o600)
    except Exception:
        pass

def load_provision_config():
    cfg = dict(PROVISION_DEFAULTS)
    if PROVISION_CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(PROVISION_CONFIG_PATH.read_text()))
        except Exception:
            pass
    # Generate a provisioning token on first use so the secure path is never empty.
    if not cfg.get("provision_token"):
        cfg["provision_token"] = secrets.token_urlsafe(24)
        if cfg.get("default_admin_pw") == PROVISION_DEFAULTS["default_admin_pw"]:
            # New server: never leave the fallback box password on a published placeholder.
            cfg["default_admin_pw"] = "Cl" + secrets.token_urlsafe(9) + "7x"
        save_provision_config(cfg)
    return cfg

# Strong, dialer-safe secret alphabet (no ambiguous 0/O/1/l/I).
_SECRET_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"

def gen_sip_secret(n=24):
    return "".join(secrets.choice(_SECRET_ALPHABET) for _ in range(n))

def gen_admin_pw(n=14):
    # HT80x V2 firmware REJECTS a password lacking upper+lower+digit (silently strands the box).
    while True:
        pw = "".join(secrets.choice(_SECRET_ALPHABET) for _ in range(n))
        if any(c.isupper() for c in pw) and any(c.islower() for c in pw) and any(c.isdigit() for c in pw):
            return pw

# ============================================================
# Database — SQLite
# ============================================================
def get_db():
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    return db

# Session expiry (CL-04): tokens were immortal in localStorage. A token idle this long,
# or older than the absolute cap, must re-authenticate. Windows are generous so a family
# app rarely surprises anyone with a re-login.
SESSION_IDLE_MAX = 90 * 24 * 3600    # 90 days since last use
SESSION_ABS_MAX = 365 * 24 * 3600    # 1 year since issued

def token_hash(token):
    # 2026-09-06: bearer tokens are stored as sha256 so a copied database (or a backup)
    # can't be replayed as a login. The browser still holds the raw token.
    return hashlib.sha256(token.encode("utf-8")).hexdigest()

def new_session(db, username):
    token = secrets.token_hex(32)
    now = time.time()
    db.execute("INSERT INTO sessions (token, username, created, last_used) VALUES (?,?,?,?)",
               (token_hash(token), username, now, now))
    db.commit()
    return token

def find_session(db, token):
    if not token:
        return None
    row = db.execute("SELECT * FROM sessions WHERE token=?", (token_hash(token),)).fetchone()
    if row:
        return row
    # Only the hash is ever looked up. Accepting the stored value itself would turn a leaked
    # database or backup into working logins, which is what hashing is there to prevent.
    return None

def delete_session(db, token):
    db.execute("DELETE FROM sessions WHERE token=?", (token_hash(token),))

def conn_pair(a, b):
    # Connection rows are stored with phone_a < phone_b (1.5). Readers still accept either
    # order, so this only has to be used on INSERT.
    return (a, b) if a <= b else (b, a)

def _ensure_session_schema():
    # Additive, idempotent: add last_used and seed it to NOW for existing rows so nobody
    # already logged in gets kicked out the moment this ships (the idle clock starts today).
    try:
        db = get_db()
        try:
            cols = [r[1] for r in db.execute("PRAGMA table_info(sessions)").fetchall()]
            if "last_used" not in cols:
                db.execute("ALTER TABLE sessions ADD COLUMN last_used REAL")
                db.execute("UPDATE sessions SET last_used=? WHERE last_used IS NULL", (time.time(),))
                db.commit()
        finally:
            db.close()
    except Exception:
        pass
_ensure_session_schema()

def _ensure_quiet_exception_schema():
    # Additive: callers a parent lets ring through a phone's quiet hours.
    try:
        db = get_db()
        try:
            db.execute("CREATE TABLE IF NOT EXISTS quiet_exceptions (phone_id TEXT NOT NULL, "
                       "caller TEXT NOT NULL, PRIMARY KEY (phone_id, caller))")
            db.commit()
        finally:
            db.close()
    except Exception:
        pass
_ensure_quiet_exception_schema()

def _ensure_family_schema():
    # Additive: invite_code powers private-by-default pairing (families no longer browse the
    # whole directory); address is the service address for future E911 routing.
    try:
        db = get_db()
        try:
            cols = [r[1] for r in db.execute("PRAGMA table_info(families)").fetchall()]
            if "invite_code" not in cols:
                db.execute("ALTER TABLE families ADD COLUMN invite_code TEXT")
            if "address" not in cols:
                db.execute("ALTER TABLE families ADD COLUMN address TEXT")
            if "timezone" not in cols:
                # Existing families backfill to Eastern (the real default today).
                db.execute("ALTER TABLE families ADD COLUMN timezone TEXT NOT NULL DEFAULT 'America/New_York'")
            db.commit()
        finally:
            db.close()
    except Exception:
        pass
_ensure_family_schema()

def _ensure_phone_transport_schema():
    # Additive: per-phone SIP transport ('udp' default, 'tls' for boxes behind SIP-hostile
    # ISPs like T-Mobile Home Internet). Drives the provisioning template so the hourly
    # self-update pull ENFORCES the transport — a factory-reset box self-restores to TLS.
    try:
        db = get_db()
        try:
            cols = [r[1] for r in db.execute("PRAGMA table_info(phones)").fetchall()]
            if "sip_transport" not in cols:
                db.execute("ALTER TABLE phones ADD COLUMN sip_transport TEXT NOT NULL DEFAULT 'udp'")
            db.commit()
        finally:
            db.close()
    except Exception:
        pass
_ensure_phone_transport_schema()

def _ensure_welcome_schema():
    # One-time sign-in links for new families (3.4). Token stored hashed, 7-day expiry, single use.
    try:
        db = get_db()
        try:
            db.execute("CREATE TABLE IF NOT EXISTS welcome_links (token_hash TEXT PRIMARY KEY, username TEXT NOT NULL, "
                       "created REAL NOT NULL, expires REAL NOT NULL, used REAL)")
            db.commit()
        finally:
            db.close()
    except Exception:
        pass
_ensure_welcome_schema()

def _ensure_connections_normalized():
    # 1.5: rows written before conn_pair() could be (b,a). Swap them; if the (a,b) twin already
    # exists keep whichever status is stronger and drop the duplicate. Idempotent.
    rank = {"active": 3, "pending": 2, "revoked": 1, "none": 0}
    try:
        db = get_db()
        try:
            rows = db.execute("SELECT phone_a, phone_b, status, requested_by, type FROM connections WHERE phone_a > phone_b").fetchall()
            for r in rows:
                a, b = r["phone_b"], r["phone_a"]
                dup = db.execute("SELECT status FROM connections WHERE phone_a=? AND phone_b=?", (a, b)).fetchone()
                if dup:
                    if rank.get(r["status"], 0) > rank.get(dup["status"], 0):
                        db.execute("UPDATE connections SET status=?, requested_by=?, type=? WHERE phone_a=? AND phone_b=?",
                                   (r["status"], r["requested_by"], r["type"], a, b))
                    db.execute("DELETE FROM connections WHERE phone_a=? AND phone_b=?", (r["phone_a"], r["phone_b"]))
                else:
                    db.execute("UPDATE connections SET phone_a=?, phone_b=? WHERE phone_a=? AND phone_b=?",
                               (a, b, r["phone_a"], r["phone_b"]))
            if rows:
                db.commit()
                print(f"connections: normalized {len(rows)} row(s) to phone_a<phone_b", flush=True)
        finally:
            db.close()
    except Exception as e:
        print(f"connections normalization skipped: {e}", flush=True)
_ensure_connections_normalized()

# Pairing-code alphabet: unambiguous, uppercase, no 0/O/1/I.
_PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

def family_invite_code(db, family_id):
    if not family_id:
        return None
    row = db.execute("SELECT invite_code FROM families WHERE id=?", (family_id,)).fetchone()
    if row and row["invite_code"]:
        return row["invite_code"]
    code = "".join(secrets.choice(_PAIR_ALPHABET) for _ in range(6))
    db.execute("UPDATE families SET invite_code=? WHERE id=?", (code, family_id))
    db.commit()
    return code

def connectable_phone_ids(db, family_id):
    # Phones in a family that can actually originate/receive guest calls (exclude virtual
    # cell-forwards and the admin line) — the set pairing wires together.
    fwd = pstn_forward_exts(db)
    out = []
    for p in db.execute("SELECT id, webrtc FROM phones WHERE family_id=?", (family_id,)).fetchall():
        pid = p["id"]
        if pid == "100":
            continue
        if pid in fwd and not p["webrtc"]:
            continue
        out.append(pid)
    return out

# ============================================================
# Snooze helpers
# ============================================================
def is_snoozed(db, phone_id):
    row = db.execute("SELECT * FROM snooze WHERE phone_id=?", (phone_id,)).fetchone()
    if not row:
        return False
    if row["expires"] <= now_ts():
        db.execute("DELETE FROM snooze WHERE phone_id=?", (phone_id,))
        db.commit()
        return False
    return True

def get_snooze_info(db, phone_id):
    row = db.execute("SELECT * FROM snooze WHERE phone_id=?", (phone_id,)).fetchone()
    if not row:
        return None
    if row["expires"] <= now_ts():
        db.execute("DELETE FROM snooze WHERE phone_id=?", (phone_id,))
        db.commit()
        return None
    return dict(row)

def get_family_tz_name(db, family_id):
    if not family_id:
        return DEFAULT_TZ
    row = db.execute("SELECT * FROM families WHERE id=?", (family_id,)).fetchone()
    if not row:
        return DEFAULT_TZ
    tz = row["timezone"] if "timezone" in row.keys() else None
    return tz or DEFAULT_TZ

def phone_tz_name(db, phone_id):
    row = db.execute("SELECT family_id FROM phones WHERE id=?", (phone_id,)).fetchone()
    return get_family_tz_name(db, row["family_id"] if row else None)

def get_tomorrow_morning(db, phone_id):
    qh = db.execute("SELECT * FROM quiet_hours WHERE phone_id=?", (phone_id,)).fetchone()
    end_hour = 7
    end_min = 0
    if qh and qh["end"]:
        parts = qh["end"].split(":")
        end_hour = int(parts[0])
        end_min = int(parts[1]) if len(parts) > 1 else 0
    tz = ZoneInfo(phone_tz_name(db, phone_id))
    now = datetime.now(tz)
    morning = now.replace(hour=end_hour, minute=end_min, second=0, microsecond=0)
    if morning <= now:
        morning += timedelta(days=1)
    return morning.timestamp()

# ============================================================
# Connection helpers
# ============================================================
def get_connection(db, a, b):
    row = db.execute(
        "SELECT * FROM connections WHERE (phone_a=? AND phone_b=?) OR (phone_a=? AND phone_b=?)",
        (a, b, b, a)
    ).fetchone()
    return dict(row) if row else None

def get_allowed_targets(db, phone_id):
    rows = db.execute(
        "SELECT phone_a, phone_b FROM connections WHERE status='active' AND (phone_a=? OR phone_b=?)",
        (phone_id, phone_id)
    ).fetchall()
    targets = []
    for r in rows:
        targets.append(r["phone_b"] if r["phone_a"] == phone_id else r["phone_a"])
    return targets

def get_connected_phones(db, phone_id):
    return get_allowed_targets(db, phone_id)

# ============================================================
# Family helpers
# ============================================================
def get_family(db, family_id):
    if not family_id:
        return None
    row = db.execute("SELECT * FROM families WHERE id=?", (family_id,)).fetchone()
    return dict(row) if row else None

def get_family_phones(db, family_id):
    rows = db.execute("SELECT * FROM phones WHERE family_id=?", (family_id,)).fetchall()
    return [dict(r) for r in rows]

def get_user_family_id(user):
    return user.get("family_id", "")

def get_family_phone_ids(db, family_id):
    rows = db.execute("SELECT id FROM phones WHERE family_id=?", (family_id,)).fetchall()
    return [r["id"] for r in rows]

def create_family_connections(db, phone_id, family_id):
    family_phones = get_family_phone_ids(db, family_id)
    for other_id in family_phones:
        if other_id == phone_id:
            continue
        existing = get_connection(db, phone_id, other_id)
        if existing:
            db.execute(
                "UPDATE connections SET type='family', status='active' WHERE (phone_a=? AND phone_b=?) OR (phone_a=? AND phone_b=?)",
                (phone_id, other_id, other_id, phone_id)
            )
        else:
            a, b = conn_pair(phone_id, other_id)
            db.execute(
                "INSERT INTO connections (phone_a, phone_b, status, requested_by, type) VALUES (?,?,?,?,?)",
                (a, b, "active", "system", "family")
            )

def get_user_phones(db, username):
    rows = db.execute("SELECT phone_id FROM user_phones WHERE username=?", (username,)).fetchall()
    return [r["phone_id"] for r in rows]

# ============================================================
# Asterisk Status
# ============================================================
# Cached registration status. A single background thread refreshes this every ~12s so that
# N clients polling /api/status every 15s no longer fork `asterisk -rx` per request (at 14
# families that was the PBX's main constant CPU tax, and it doubled during an outage when
# everyone opens the app at once). Callers read the cache; it self-refreshes if stale.
_status_cache = {"data": {}, "ts": 0.0, "trunk": None}

def get_trunk_status():
    # "Registered" / "Rejected" / "Unregistered" / ... for the Telnyx registration, or None
    # when no trunk section exists (pstn disabled) so a deliberately-off trunk never alarms.
    out = acmd("pjsip show registrations")
    for line in out.split("\n"):
        if "telnyx-reg" in line:
            m = re.search(r"telnyx-auth\s+(\S+)", line)
            return m.group(1) if m else "Unknown"
    return None

def cached_trunk_status():
    return _status_cache.get("trunk")

def get_cached_status(max_age=30):
    if (time.time() - _status_cache["ts"]) > max_age:
        try:
            _status_cache["data"] = get_status()
            _status_cache["ts"] = time.time()
        except Exception:
            pass
        try:
            _status_cache["trunk"] = get_trunk_status()
        except Exception:
            pass
    return _status_cache["data"]

def get_status():
    output = acmd("pjsip show contacts")
    db = get_db()
    try:
        phones = db.execute("SELECT id FROM phones").fetchall()
        s = {p["id"]: "offline" for p in phones}
        for line in output.split("\n"):
            for ext in s:
                if ext + "/" in line and ("Avail" in line or "NonQual" in line):
                    s[ext] = "online"
        if not any(v == "online" for v in s.values()):
            o2 = acmd("pjsip show endpoints")
            for line in o2.split("\n"):
                for ext in s:
                    if f"Endpoint:  {ext}" in line and "Unavailable" not in line:
                        s[ext] = "online"
        for ext, status in s.items():
            if status == "online":
                db.execute(
                    "INSERT OR REPLACE INTO last_seen (phone_id, seen_at) VALUES (?,?)",
                    (ext, now_ts())
                )
        db.commit()
        return s
    finally:
        db.close()

# ============================================================
# Call History
# ============================================================
def get_call_history(phone_ids=None, limit=50):
    if not CDR_FILE.exists():
        return []
    calls = []
    try:
        with open(CDR_FILE, "r") as f:
            reader = csv.reader(collections.deque(f, maxlen=CDR_TAIL_LINES))
            for row in reader:
                if len(row) < 16:
                    continue
                try:
                    # Friendly exts: real source from the channel (trunk calls put the DID
                    # in src), and strip the -ok/-ring dialplan suffixes from the destination.
                    src_ext = row[1]
                    m = re.match(r"PJSIP/(\d+)-", row[5] if len(row) > 5 else "")
                    if m:
                        src_ext = m.group(1)
                    call = {
                        "from_name": row[0], "from_ext": src_ext,
                        "to_ext": re.sub(r"-(ok|ring)$", "", row[2]),
                        "context": row[3], "start": row[9], "answer": row[10],
                        "end": row[11], "duration": int(row[12]) if row[12] else 0,
                        "billsec": int(row[13]) if row[13] else 0, "disposition": row[14],
                    }
                    if phone_ids and call["from_ext"] not in phone_ids and call["to_ext"] not in phone_ids:
                        continue
                    if call["context"] in ("curlyline", "curlyline-gated"):   # rows before 2026-12-08 end in "curlyline"
                        calls.append(call)
                except (ValueError, IndexError):
                    continue
    except Exception:
        return []
    calls.reverse()
    return calls[:limit]


def load_pstn_config(db):
    # PSTN/Telnyx trunk config (single row, id=1). Defensive: returns DISABLED defaults if the
    # table or row is absent, so config generation can never break on it.
    try:
        row = db.execute(
            "SELECT enabled, outbound_enabled, inbound_enabled, did, sip_user, sip_password, sip_domain, default_ext FROM pstn_config WHERE id=1"
        ).fetchone()
        if row:
            return dict(row)
    except Exception:
        pass
    return {"enabled": 0, "outbound_enabled": 0, "inbound_enabled": 0, "did": "", "sip_user": "", "sip_password": "", "sip_domain": "sip.telnyx.com", "default_ext": ""}

def pstn_forward_exts(db):
    # Exts with a PSTN forward target, regardless of the outbound_enabled flag.
    try:
        return {r["ext"] for r in db.execute("SELECT ext FROM pstn_forward").fetchall()}
    except Exception:
        return set()


VALID_TRANSPORTS = ("udp", "udpalt", "tls")
def _norm_transport(v):
    # 2026-09-05: udpalt (UDP on 35777, the T-Mobile/CGNAT fix) was settable only by hand in
    # the DB; the API coerced anything-but-tls to "udp", so an admin toggle on 777 would have
    # silently broken a box on its next hourly pull. Unknown values are rejected, not coerced.
    t = str(v or "udp").strip().lower()
    if t not in VALID_TRANSPORTS:
        raise HTTPException(400, "sip_transport must be one of udp, udpalt, tls")
    return t

