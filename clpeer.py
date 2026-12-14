"""Server-to-server links ("peers").

Two separately run CurlyLine servers can be linked so that, later, approved phones on one
can call approved phones on the other. This module owns:

  * the peers / peer_invites tables,
  * the admin routes that create and remove a link,
  * the small server-to-server API the two sides use to exchange credentials,
  * the PJSIP sections for each linked server.

Trust model: linking only creates an authenticated, encrypted SIP path between the two
servers. It grants no calling rights. Inbound calls from a peer land in their own dialplan
context, which has no access to local phones or the phone trunk unless a connection allows it.
"""
import json
import re
import secrets
import time
import urllib.error
import urllib.request

from fastapi import HTTPException, Depends, Request
from pydantic import BaseModel

from clcore import get_db, token_hash, acmd, DOMAIN, APP_URL

PROTO = 1
INVITE_PREFIX = "curlyline-link"
INVITE_TTL = 24 * 3600
PEER_CONTEXT = "curlyline-peer-in"
_HOST_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def slug(domain):
    return re.sub(r"[^a-z0-9]+", "-", domain.lower()).strip("-")


def valid_domain(domain):
    return bool(_HOST_RE.match(domain or ""))


def peer_api_base(domain):
    return f"https://app.{domain}"


def _ensure_schema():
    try:
        db = get_db()
        try:
            db.execute(
                "CREATE TABLE IF NOT EXISTS peers (id TEXT PRIMARY KEY, domain TEXT NOT NULL UNIQUE, "
                "name TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending', "
                "sip_pass_in TEXT NOT NULL DEFAULT '', sip_pass_out TEXT NOT NULL DEFAULT '', "
                "api_key_in_hash TEXT NOT NULL DEFAULT '', api_key_out TEXT NOT NULL DEFAULT '', "
                "created REAL NOT NULL)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS peer_invites (code_hash TEXT PRIMARY KEY, "
                "created REAL NOT NULL, expires REAL NOT NULL, used REAL)")
            db.commit()
        finally:
            db.close()
    except Exception:
        pass


_ensure_schema()


def active_peers(db):
    try:
        return db.execute("SELECT * FROM peers WHERE status='active' ORDER BY id").fetchall()
    except Exception:
        return []


# ============================================================
# Generated Asterisk configuration
# ============================================================
def gen_peers_pjsip(db):
    """One endpoint per linked server, on the TLS transport, with a separate password in
    each direction. The remote side is recognised by its address and must also authenticate."""
    out = []
    me = slug(DOMAIN)
    for p in active_peers(db):
        n = f"peer-{p['id']}"
        out.append(
            f"\n; Linked server: {p['domain']}\n"
            f"[{n}]\ntype=endpoint\ntransport=transport-tls\ncontext={PEER_CONTEXT}\n"
            f"disallow=all\nallow=ulaw\nallow=alaw\n"
            f"auth={n}-in\noutbound_auth={n}-out\naors={n}\n"
            f"direct_media=no\nrtp_symmetric=yes\nfrom_user={me}\nfrom_domain={DOMAIN}\n"
            f"\n[{n}-in]\ntype=auth\nauth_type=userpass\nusername={p['id']}\npassword={p['sip_pass_in']}\n"
            f"\n[{n}-out]\ntype=auth\nauth_type=userpass\nusername={me}\npassword={p['sip_pass_out']}\n"
            f"\n[{n}]\ntype=aor\ncontact=sip:{p['domain']}:5091\\;transport=tls\nqualify_frequency=60\n"
            f"\n[{n}-identify]\ntype=identify\nendpoint={n}\nmatch={p['domain']}\n"
        )
    return "".join(out)


def gen_peers_dialplan(db):
    """Where calls from linked servers land. Nothing is reachable from here yet."""
    if not active_peers(db):
        return []
    return [
        "",
        f"[{PEER_CONTEXT}]",
        "; Calls arriving from linked servers. No local phone and no trunk is reachable from here.",
        "exten => _X.,1,Hangup(21)",
        "exten => _+X.,1,Hangup(21)",
    ]


def link_states():
    """{peer_id: True/False} from Asterisk: is the other server answering on the link?"""
    states = {}
    for line in acmd("pjsip show contacts").splitlines():
        m = re.search(r"Contact:\s+peer-([a-z0-9-]+)/\S+\s+\S+\s+(\S+)", line)
        if m:
            states[m.group(1)] = (m.group(2) == "Avail")
    return states


# ============================================================
# HTTP between servers
# ============================================================
def _call_peer(domain, path, body=None, api_key=None, method=None):
    req = urllib.request.Request(
        peer_api_base(domain) + path,
        data=(json.dumps(body).encode() if body is not None else None),
        method=method or ("POST" if body is not None else "GET"),
        headers={"Content-Type": "application/json", "User-Agent": "curlyline-peer/1"},
    )
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except Exception:
            return e.code, {}
    except Exception as e:
        return 0, {"detail": str(e)}


def _peer_from_key(db, request):
    key = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    if not key:
        raise HTTPException(401)
    row = db.execute("SELECT * FROM peers WHERE api_key_in_hash=?", (token_hash(key),)).fetchone()
    if not row:
        raise HTTPException(401)
    return row


class JoinReq(BaseModel):
    invite: str


class LinkReq(BaseModel):
    proto: int = PROTO
    code: str
    domain: str
    name: str = ""
    sip_password: str
    api_key: str


_link_attempts = {}


def _link_rate_ok(ip):
    now = time.time()
    arr = [t for t in _link_attempts.get(ip, []) if now - t < 900]
    arr.append(now)
    _link_attempts[ip] = arr
    return len(arr) <= 10


def register(app, req_admin, apply_config, client_ip):
    """Attach the routes. Called once from server.py (which owns auth and apply_config)."""

    @app.get("/api/peers")
    def list_peers(user=Depends(req_admin)):
        db = get_db()
        try:
            states = link_states()
            rows = db.execute("SELECT id, domain, name, status, created FROM peers ORDER BY created").fetchall()
            return {"this_server": DOMAIN,
                    "peers": [dict(r, link_up=states.get(r["id"])) for r in rows]}
        finally:
            db.close()

    @app.post("/api/peers/invite")
    def create_invite(user=Depends(req_admin)):
        code = secrets.token_urlsafe(18)
        now = time.time()
        db = get_db()
        try:
            db.execute("DELETE FROM peer_invites WHERE expires < ? OR used IS NOT NULL", (now,))
            db.execute("INSERT INTO peer_invites (code_hash, created, expires, used) VALUES (?,?,?,NULL)",
                       (token_hash(code), now, now + INVITE_TTL))
            db.commit()
        finally:
            db.close()
        return {"invite": f"{INVITE_PREFIX}:{DOMAIN}:{code}", "expires_in_hours": INVITE_TTL // 3600}

    @app.post("/api/peers/join")
    def join_peer(req: JoinReq, user=Depends(req_admin)):
        parts = req.invite.strip().split(":")
        if len(parts) != 3 or parts[0] != INVITE_PREFIX or not valid_domain(parts[1]):
            raise HTTPException(400, "That does not look like a server invite")
        domain, code = parts[1].lower(), parts[2]
        if domain == DOMAIN.lower():
            raise HTTPException(400, "That invite is from this server")
        pid = slug(domain)
        sip_in, key_in = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
        db = get_db()
        try:
            if db.execute("SELECT 1 FROM peers WHERE id=? AND status='active'", (pid,)).fetchone():
                raise HTTPException(409, "Already linked with that server")
            db.execute("DELETE FROM peers WHERE id=?", (pid,))
            db.execute("INSERT INTO peers (id, domain, name, status, sip_pass_in, api_key_in_hash, created) "
                       "VALUES (?,?,?,?,?,?,?)", (pid, domain, domain, "pending", sip_in, token_hash(key_in), time.time()))
            db.commit()
            status, body = _call_peer(domain, "/api/peer/v1/link", {
                "proto": PROTO, "code": code, "domain": DOMAIN, "name": DOMAIN,
                "sip_password": sip_in, "api_key": key_in})
            if status != 200 or not body.get("sip_password") or not body.get("api_key"):
                db.execute("DELETE FROM peers WHERE id=?", (pid,))
                db.commit()
                why = body.get("detail") or f"no answer (HTTP {status})"
                raise HTTPException(502, f"The other server did not accept the invite: {why}")
            db.execute("UPDATE peers SET status='active', name=?, sip_pass_out=?, api_key_out=? WHERE id=?",
                       (str(body.get("name") or domain)[:80], body["sip_password"], body["api_key"], pid))
            db.commit()
            apply_config(db, allow_empty=True)
            return {"ok": True, "peer": pid, "domain": domain}
        finally:
            db.close()

    @app.delete("/api/peers/{pid}")
    def unlink_peer(pid: str, user=Depends(req_admin)):
        db = get_db()
        try:
            row = db.execute("SELECT * FROM peers WHERE id=?", (pid,)).fetchone()
            if not row:
                raise HTTPException(404, "No such linked server")
            told = False
            if row["api_key_out"]:
                status, _ = _call_peer(row["domain"], "/api/peer/v1/unlink", {}, api_key=row["api_key_out"])
                told = (status == 200)
            db.execute("DELETE FROM peers WHERE id=?", (pid,))
            db.commit()
            apply_config(db, allow_empty=True)
            return {"ok": True, "other_server_notified": told}
        finally:
            db.close()

    # ---- called by the other server, not by a browser ----

    @app.post("/api/peer/v1/link")
    def peer_link(req: LinkReq, request: Request):
        if not _link_rate_ok(client_ip(request)):
            raise HTTPException(429, "Too many attempts")
        if req.proto != PROTO:
            raise HTTPException(400, "Unsupported link protocol version")
        domain = (req.domain or "").lower()
        if not valid_domain(domain) or domain == DOMAIN.lower():
            raise HTTPException(400, "Invalid server name")
        if len(req.sip_password) < 20 or len(req.api_key) < 20:
            raise HTTPException(400, "Credentials too short")
        pid = slug(domain)
        now = time.time()
        db = get_db()
        try:
            inv = db.execute("SELECT * FROM peer_invites WHERE code_hash=?", (token_hash(req.code),)).fetchone()
            if not inv or inv["used"] is not None or inv["expires"] < now:
                raise HTTPException(403, "Invite is invalid, used or expired")
            # Prove the caller controls the name it claims: that name must recognise the key.
            status, body = _call_peer(domain, "/api/peer/v1/verify", api_key=req.api_key)
            if status != 200 or (body.get("domain") or "").lower() != domain:
                raise HTTPException(403, "Could not verify the calling server at that name")
            sip_in, key_in = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
            db.execute("UPDATE peer_invites SET used=? WHERE code_hash=?", (now, inv["code_hash"]))
            db.execute("DELETE FROM peers WHERE id=?", (pid,))
            db.execute("INSERT INTO peers (id, domain, name, status, sip_pass_in, sip_pass_out, api_key_in_hash, "
                       "api_key_out, created) VALUES (?,?,?,?,?,?,?,?,?)",
                       (pid, domain, (req.name or domain)[:80], "active", sip_in, req.sip_password,
                        token_hash(key_in), req.api_key, now))
            db.commit()
            apply_config(db, allow_empty=True)
            return {"proto": PROTO, "name": DOMAIN, "sip_password": sip_in, "api_key": key_in}
        finally:
            db.close()

    @app.get("/api/peer/v1/verify")
    def peer_verify(request: Request):
        db = get_db()
        try:
            _peer_from_key(db, request)
            return {"ok": True, "domain": DOMAIN, "proto": PROTO}
        finally:
            db.close()

    @app.post("/api/peer/v1/unlink")
    def peer_unlink(request: Request):
        db = get_db()
        try:
            row = _peer_from_key(db, request)
            db.execute("DELETE FROM peers WHERE id=?", (row["id"],))
            db.commit()
            apply_config(db, allow_empty=True)
            return {"ok": True}
        finally:
            db.close()
