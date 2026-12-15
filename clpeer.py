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
import sqlite3
import json
import re
import secrets
import time
import urllib.error
import urllib.request

from fastapi import HTTPException, Depends, Request
from pydantic import BaseModel

import clcore
from clcore import get_db, token_hash, acmd, DOMAIN, APP_URL

PROTO = 1
INVITE_PREFIX = "curlyline-link"
INVITE_TTL = 24 * 3600
PEER_TRANSPORT = "transport-peer"
PEER_PORT = 5092
CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
_EXT_RE = re.compile(r"[0-9]{2,6}\Z")
# Credentials one server hands another. They are written into pjsip.conf, so the alphabet is strict.
_CRED_RE = re.compile(r"[A-Za-z0-9_-]{20,128}\Z")


def valid_cred(v):
    return isinstance(v, str) and bool(_CRED_RE.match(v))


def peer_context(peer_id):
    return f"curlyline-peer-{peer_id}"

_HOST_RE = re.compile(r"(?=.{4,253}\Z)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z")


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
            # A phone on a linked server, given a local extension so kids dial it like any other.
            db.execute(
                "CREATE TABLE IF NOT EXISTS peer_phones (alias_ext TEXT PRIMARY KEY, peer_id TEXT NOT NULL, "
                "remote_ext TEXT NOT NULL, remote_name TEXT NOT NULL DEFAULT '', created REAL NOT NULL, "
                "UNIQUE (peer_id, remote_ext))")
            # Permission for one local phone and one phone on a linked server to call each other.
            # status: pending_out (we asked), pending_in (they asked), active (both sides agreed).
            db.execute(
                "CREATE TABLE IF NOT EXISTS peer_connections (local_ext TEXT NOT NULL, peer_id TEXT NOT NULL, "
                "remote_ext TEXT NOT NULL, remote_name TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, "
                "requested_by TEXT NOT NULL DEFAULT '', created REAL NOT NULL, "
                "PRIMARY KEY (local_ext, peer_id, remote_ext))")
            db.commit()
        finally:
            db.close()
    except Exception:
        pass


_ensure_schema()


def safe_name(name):
    """Names from another server end up in the dialplan and on caller ID: keep them inert."""
    return re.sub(r"[^A-Za-z0-9 ._-]", "", str(name or ""))[:40].strip() or "Phone"


def _rows(db, sql, args=()):
    try:
        return db.execute(sql, args).fetchall()
    except Exception:
        return []


def active_peer_connections(db):
    return _rows(db, "SELECT c.* FROM peer_connections c JOIN peers p ON p.id=c.peer_id "
                     "WHERE c.status='active' AND p.status='active' ORDER BY c.local_ext, c.peer_id, c.remote_ext")


def peer_inbound_exts(db):
    """Local phones that at least one phone on a linked server may call."""
    return {r["local_ext"] for r in active_peer_connections(db)}


def alias_map(db):
    return {(r["peer_id"], r["remote_ext"]): r for r in _rows(db, "SELECT * FROM peer_phones")}


def _taken_exts(db):
    taken = {r[0] for r in _rows(db, "SELECT id FROM phones")}
    taken |= {r[0] for r in _rows(db, "SELECT ext FROM pstn_forward")}
    taken |= {r[0] for r in _rows(db, "SELECT alias_ext FROM peer_phones")}
    return taken


def ensure_alias(db, peer_id, remote_ext, remote_name):
    row = db.execute("SELECT alias_ext FROM peer_phones WHERE peer_id=? AND remote_ext=?", (peer_id, remote_ext)).fetchone()
    if row:
        return row["alias_ext"]
    taken = _taken_exts(db)
    for n in list(range(800, 900)) + list(range(300, 800)):
        ext = str(n)
        if ext not in taken:
            db.execute("INSERT INTO peer_phones (alias_ext, peer_id, remote_ext, remote_name, created) VALUES (?,?,?,?,?)",
                       (ext, peer_id, remote_ext, safe_name(remote_name), time.time()))
            return ext
    raise HTTPException(409, "No free extension numbers left for linked phones")


def drop_unused_aliases(db):
    db.execute("DELETE FROM peer_phones WHERE NOT EXISTS (SELECT 1 FROM peer_connections c "
               "WHERE c.peer_id=peer_phones.peer_id AND c.remote_ext=peer_phones.remote_ext AND c.status='active')")


def forget_peer(db, peer_id):
    db.execute("DELETE FROM peer_connections WHERE peer_id=?", (peer_id,))
    db.execute("DELETE FROM peer_phones WHERE peer_id=?", (peer_id,))
    db.execute("DELETE FROM peers WHERE id=?", (peer_id,))


def forget_phone(db, ext):
    """A local phone is going away: its approvals with linked servers must not outlive it, or
    whoever is given the number next would inherit them."""
    try:
        db.execute("DELETE FROM peer_connections WHERE local_ext=?", (str(ext),))
        drop_unused_aliases(db)
    except sqlite3.OperationalError:
        pass


def active_peers(db):
    try:
        rows = db.execute("SELECT * FROM peers WHERE status='active' ORDER BY id").fetchall()
    except Exception:
        return []
    # Backstop: never write a credential or name into pjsip.conf that could start a new line or section.
    return [p for p in rows if valid_cred(p["sip_pass_in"]) and valid_cred(p["sip_pass_out"])
            and valid_domain(p["domain"]) and re.match(r"[a-z0-9-]{1,253}\Z", p["id"])]


# ============================================================
# Generated Asterisk configuration
# ============================================================
def gen_peers_pjsip(db):
    """One endpoint per linked server, with a separate password in each direction. Links use
    their own TLS listener (5092) so that certificate checking can be switched on without
    touching the listener the phone boxes use. The remote side is recognised by its address
    and must also authenticate."""
    peers = active_peers(db)
    if not peers:
        return ""
    me = slug(DOMAIN)
    out = [
        f"\n[{PEER_TRANSPORT}]\ntype=transport\nprotocol=tls\nbind=0.0.0.0:{PEER_PORT}\n{clcore.nat_lines()}"
        f"cert_file=/etc/asterisk/keys/fullchain.pem\npriv_key_file=/etc/asterisk/keys/privkey.pem\n"
        f"method=tlsv1_2\nca_list_file={CA_BUNDLE}\nverify_server=yes\n"
    ]
    for p in peers:
        n = f"peer-{p['id']}"
        out.append(
            f"\n; Linked server: {p['domain']}\n"
            f"[{n}]\ntype=endpoint\ntransport={PEER_TRANSPORT}\ncontext={peer_context(p['id'])}\n"
            f"disallow=all\nallow=ulaw\nallow=alaw\n"
            f"auth={n}-in\noutbound_auth={n}-out\naors={n}\n"
            f"direct_media=no\nrtp_symmetric=yes\nfrom_domain={DOMAIN}\n"
            f"\n[{n}-in]\ntype=auth\nauth_type=userpass\nusername={p['id']}\npassword={p['sip_pass_in']}\n"
            f"\n[{n}-out]\ntype=auth\nauth_type=userpass\nusername={me}\npassword={p['sip_pass_out']}\n"
            f"\n[{n}]\ntype=aor\ncontact=sip:{p['domain']}:{PEER_PORT}\\;transport=tls\nqualify_frequency=60\n"
            f"\n[{n}-identify]\ntype=identify\nendpoint={n}\nmatch={p['domain']}\n"
        )
    return "".join(out)


def gen_alias_dialplan(db):
    """Lines for the [curlyline] context: each phone on a linked server is a local extension.
    Only local phones with an approved connection may dial it; the caller ID sent across the
    link is the caller's own extension, set here by the server and not taken from the box."""
    conns = active_peer_connections(db)
    lines = []
    for (peer_id, remote_ext), a in sorted(alias_map(db).items(), key=lambda kv: kv[1]["alias_ext"]):
        callers = sorted({c["local_ext"] for c in conns if c["peer_id"] == peer_id and c["remote_ext"] == remote_ext})
        if not callers:
            continue
        al = a["alias_ext"]
        lines.append(f"exten => {al},1,NoOp(Linked server phone: {safe_name(a['remote_name'])})")
        for c in callers:
            lines.append(f'exten => {al},n,GotoIf($["${{CHANNEL(endpoint)}}" = "{c}"]?ok)')
        lines += [
            f"exten => {al},n,Playback(ss-noservice)",
            f"exten => {al},n,Hangup()",
            f"exten => {al},n(ok),Set(CALLERID(num)=${{CHANNEL(endpoint)}})",
            f"exten => {al},n,Dial(PJSIP/{remote_ext}@peer-{peer_id},45)",
            f"exten => {al},n,Hangup()",
        ]
    return lines


def gen_peers_dialplan(db, inbound_has_ok=None, gated="curlyline-gated"):
    """One context per linked server: where its calls land. A call gets through only when the
    called phone and the calling extension have an approved connection on THIS server; then it
    joins the same post-permission entry point local calls use, so quiet hours and snooze apply.
    Nothing else, and never the phone trunk, is reachable from here."""
    inbound_has_ok = inbound_has_ok or {}
    conns = active_peer_connections(db)
    aliases = alias_map(db)
    # Only real phones. A number reused for a cell-forward contact must never be reachable from a
    # linked server: that would be a call out the paid trunk.
    real_phones = {r[0] for r in _rows(db, "SELECT id FROM phones")} - {r[0] for r in _rows(db, "SELECT ext FROM pstn_forward")}
    lines = []
    for p in active_peers(db):
        pid = p["id"]
        lines += ["", f"[{peer_context(pid)}]", f"; Calls arriving from linked server {p['domain']}."]
        mine = [c for c in conns if c["peer_id"] == pid]
        for local in sorted({c["local_ext"] for c in mine}):
            if local not in real_phones or not inbound_has_ok.get(local):
                lines.append(f"exten => {local},1,Hangup(21)")     # snoozed, removed or not ringable
                continue
            callers = [c for c in mine if c["local_ext"] == local and (pid, c["remote_ext"]) in aliases]
            lines.append(f"exten => {local},1,NoOp(From linked server {p['domain']})")
            for c in callers:
                lines.append(f'exten => {local},n,GotoIf($["${{CALLERID(num)}}" = "{c["remote_ext"]}"]?c{c["remote_ext"]})')
            lines.append(f"exten => {local},n,Hangup(21)")
            for c in callers:
                a = aliases[(pid, c["remote_ext"])]
                lines += [
                    # Show the callee the local number they can dial to call back.
                    f"exten => {local},n(c{c['remote_ext']}),Set(CALLERID(num)={a['alias_ext']})",
                    f"exten => {local},n,Set(CALLERID(name)={safe_name(a['remote_name'])})",
                    f"exten => {local},n,Goto({gated},{local}-ok,1)",
                ]
        lines += ["exten => _X.,1,Hangup(21)", "exten => _+X.,1,Hangup(21)"]
    return lines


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
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None          # a linked server must not be able to point us (and our key) elsewhere


_OPENER = urllib.request.build_opener(_NoRedirect)
_MAX_REPLY = 256 * 1024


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
        with _OPENER.open(req, timeout=12) as r:
            return r.status, json.loads(r.read(_MAX_REPLY).decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read(_MAX_REPLY).decode() or "{}")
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


class LookupReq(BaseModel):
    code: str          # FAMILYCODE@their-domain.com


class PeerConnReq(BaseModel):
    local_ext: str
    peer_id: str
    remote_ext: str
    code: str = ""     # the other family's pairing code; needed only when requesting


class PeerConnMsg(BaseModel):
    """Sent between servers. `ext` is the receiving server's phone, `from_ext` the sender's."""
    ext: str
    from_ext: str
    from_name: str = ""
    code: str = ""


def _local_phone(db, ext):
    """A real, ringable local phone (not a cell-forward entry), or None."""
    if not _EXT_RE.match(ext or ""):
        return None
    row = db.execute("SELECT * FROM phones WHERE id=?", (ext,)).fetchone()
    if not row or db.execute("SELECT 1 FROM pstn_forward WHERE ext=?", (ext,)).fetchone():
        return None
    return row


def _may_manage(db, user, ext):
    if user["role"] == "admin":
        return True
    row = db.execute("SELECT family_id FROM phones WHERE id=?", (ext,)).fetchone()
    return bool(row and row["family_id"] and row["family_id"] == (user.get("family_id") or ""))


def _family_by_code(db, code):
    code = (code or "").strip().upper()
    if not re.match(r"^[A-Z0-9]{4,12}$", code):
        return None
    return db.execute("SELECT * FROM families WHERE invite_code=?", (code,)).fetchone()


_code_misses = {}


def _code_guess_ok(peer_id, hit):
    """A linked server gets a limited number of wrong pairing codes per hour."""
    now = time.time()
    arr = [t for t in _code_misses.get(peer_id, []) if now - t < 3600]
    if not hit:
        arr.append(now)
    _code_misses[peer_id] = arr
    return len(arr) <= 20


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


def register(app, req_admin, apply_config, client_ip, get_user):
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
            old = db.execute("SELECT domain, status FROM peers WHERE id=?", (pid,)).fetchone()
            if old and (old["status"] == "active" or old["domain"] != domain):
                raise HTTPException(409, "Already linked with that server, or with one whose name is too similar. Unlink it first.")
            forget_peer(db, pid)      # a half-finished earlier attempt: nothing from it may survive
            db.execute("INSERT INTO peers (id, domain, name, status, sip_pass_in, api_key_in_hash, created) "
                       "VALUES (?,?,?,?,?,?,?)", (pid, domain, domain, "pending", sip_in, token_hash(key_in), time.time()))
            db.commit()
            status, body = _call_peer(domain, "/api/peer/v1/link", {
                "proto": PROTO, "code": code, "domain": DOMAIN, "name": DOMAIN,
                "sip_password": sip_in, "api_key": key_in})
            if status != 200 or not valid_cred(body.get("sip_password")) or not valid_cred(body.get("api_key")):
                db.execute("DELETE FROM peers WHERE id=?", (pid,))
                db.commit()
                why = (body.get("detail") if status != 200 else "it sent credentials in an unexpected form") or f"no answer (HTTP {status})"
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
            forget_peer(db, pid)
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
        if not valid_cred(req.sip_password) or not valid_cred(req.api_key):
            raise HTTPException(400, "Credentials must be 20 to 128 letters, digits, '-' or '_'")
        pid = slug(domain)
        now = time.time()
        db = get_db()
        try:
            inv = db.execute("SELECT * FROM peer_invites WHERE code_hash=?", (token_hash(req.code),)).fetchone()
            if not inv or inv["used"] is not None or inv["expires"] < now:
                raise HTTPException(403, "Invite is invalid, used or expired")
            # Prove the caller controls the name it claims: that name must recognise the key.
            status, body = _call_peer(domain, "/api/peer/v1/verify", api_key=req.api_key)
            if status != 200 or (body.get("domain") or "").lower() != domain \
                    or (body.get("issued_to") or "").lower() != DOMAIN.lower():
                # issued_to stops a third server replaying a key that the named server gave to IT.
                raise HTTPException(403, "Could not verify the calling server at that name")
            old = db.execute("SELECT domain, status FROM peers WHERE id=?", (pid,)).fetchone()
            if old and (old["status"] == "active" or old["domain"] != domain):
                raise HTTPException(409, "Already linked with that server, or with one whose name is too similar. Unlink it first.")
            forget_peer(db, pid)
            sip_in, key_in = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
            db.execute("UPDATE peer_invites SET used=? WHERE code_hash=?", (now, inv["code_hash"]))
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
            peer = _peer_from_key(db, request)
            return {"ok": True, "domain": DOMAIN, "issued_to": peer["domain"], "proto": PROTO}
        finally:
            db.close()

    @app.post("/api/peer/v1/unlink")
    def peer_unlink(request: Request):
        db = get_db()
        try:
            row = _peer_from_key(db, request)
            forget_peer(db, row["id"])
            db.commit()
            apply_config(db, allow_empty=True)
            return {"ok": True}
        finally:
            db.close()

    # ============================================================
    # Connections between a local phone and a phone on a linked server
    # ============================================================
    def _get_peer(db, peer_id):
        row = db.execute("SELECT * FROM peers WHERE id=? AND status='active'", (peer_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Not linked with that server")
        return row

    @app.post("/api/peer-connections/lookup")
    def peer_lookup(req: LookupReq, user=Depends(get_user)):
        code, _, domain = req.code.strip().partition("@")
        domain = domain.strip().lower()
        db = get_db()
        try:
            peer = db.execute("SELECT * FROM peers WHERE domain=? AND status='active'", (domain,)).fetchone()
            if not peer:
                raise HTTPException(404, "This server is not linked with that one. Ask whoever runs your phones to link the two servers first.")
            status, body = _call_peer(domain, "/api/peer/v1/directory", {"code": code.strip().upper()}, api_key=peer["api_key_out"])
            if status != 200:
                raise HTTPException(404, body.get("detail") or "That pairing code was not recognised")
            return {"peer_id": peer["id"], "server": peer["domain"], "family": safe_name(body.get("family")),
                    "phones": [{"ext": str(x.get("ext")), "name": safe_name(x.get("name"))}
                               for x in (body.get("phones") or []) if _EXT_RE.match(str(x.get("ext")))]}
        finally:
            db.close()

    @app.get("/api/peer-connections")
    def list_peer_connections(user=Depends(get_user)):
        db = get_db()
        try:
            aliases = alias_map(db)
            out = []
            for c in _rows(db, "SELECT c.*, p.domain FROM peer_connections c JOIN peers p ON p.id=c.peer_id ORDER BY c.created"):
                if not _may_manage(db, user, c["local_ext"]):
                    continue
                a = aliases.get((c["peer_id"], c["remote_ext"]))
                out.append({"local_ext": c["local_ext"], "peer_id": c["peer_id"], "server": c["domain"],
                            "remote_ext": c["remote_ext"], "remote_name": c["remote_name"], "status": c["status"],
                            "dial": a["alias_ext"] if (a and c["status"] == "active") else None})
            servers = [{"peer_id": r["id"], "server": r["domain"]} for r in active_peers(db)]
            return {"connections": out, "this_server": DOMAIN, "servers": servers}
        finally:
            db.close()

    @app.post("/api/peer-connections/request")
    def request_peer_connection(req: PeerConnReq, user=Depends(get_user)):
        db = get_db()
        try:
            peer = _get_peer(db, req.peer_id)
            phone = _local_phone(db, req.local_ext)
            if not phone or not _may_manage(db, user, req.local_ext):
                raise HTTPException(403, "That is not one of your phones")
            if not _EXT_RE.match(req.remote_ext):
                raise HTTPException(400, "Invalid extension")
            if db.execute("SELECT 1 FROM peer_connections WHERE local_ext=? AND peer_id=? AND remote_ext=?",
                          (req.local_ext, peer["id"], req.remote_ext)).fetchone():
                raise HTTPException(409, "Already requested or connected")
            status, body = _call_peer(peer["domain"], "/api/peer/v1/connection-request",
                                      {"ext": req.remote_ext, "from_ext": req.local_ext,
                                       "from_name": safe_name(phone["name"]), "code": req.code.strip().upper()},
                                      api_key=peer["api_key_out"])
            if status != 200:
                raise HTTPException(502 if status in (0, 500, 502) else 403,
                                    body.get("detail") or "The other server did not accept the request")
            db.execute("INSERT INTO peer_connections (local_ext, peer_id, remote_ext, remote_name, status, requested_by, created) "
                       "VALUES (?,?,?,?,?,?,?)", (req.local_ext, peer["id"], req.remote_ext, safe_name(body.get("name")),
                                                  "pending_out", user["username"], time.time()))
            db.commit()
            return {"ok": True, "status": "pending_out"}
        finally:
            db.close()

    @app.post("/api/peer-connections/approve")
    def approve_peer_connection(req: PeerConnReq, user=Depends(get_user)):
        db = get_db()
        try:
            peer = _get_peer(db, req.peer_id)
            row = db.execute("SELECT * FROM peer_connections WHERE local_ext=? AND peer_id=? AND remote_ext=?",
                             (req.local_ext, peer["id"], req.remote_ext)).fetchone()
            if not row or row["status"] != "pending_in":
                raise HTTPException(404, "No request waiting for approval")
            phone = _local_phone(db, req.local_ext)
            if not phone or not _may_manage(db, user, req.local_ext):
                raise HTTPException(403, "That is not one of your phones")
            # Tell the other side first: a connection must never be live on one server only.
            status, body = _call_peer(peer["domain"], "/api/peer/v1/connection-approved",
                                      {"ext": req.remote_ext, "from_ext": req.local_ext, "from_name": safe_name(phone["name"])},
                                      api_key=peer["api_key_out"])
            if status != 200:
                raise HTTPException(502, body.get("detail") or "Could not reach the other server; try again")
            db.execute("UPDATE peer_connections SET status='active' WHERE local_ext=? AND peer_id=? AND remote_ext=?",
                       (req.local_ext, peer["id"], req.remote_ext))
            dial = ensure_alias(db, peer["id"], req.remote_ext, row["remote_name"])
            db.commit()
            apply_config(db, allow_empty=True)
            return {"ok": True, "dial": dial}
        finally:
            db.close()

    @app.post("/api/peer-connections/revoke")
    def revoke_peer_connection(req: PeerConnReq, user=Depends(get_user)):
        db = get_db()
        try:
            row = db.execute("SELECT c.*, p.domain, p.api_key_out FROM peer_connections c JOIN peers p ON p.id=c.peer_id "
                             "WHERE c.local_ext=? AND c.peer_id=? AND c.remote_ext=?",
                             (req.local_ext, req.peer_id, req.remote_ext)).fetchone()
            if not row:
                raise HTTPException(404, "No such connection")
            if not _may_manage(db, user, req.local_ext):
                raise HTTPException(403, "That is not one of your phones")
            # Remove locally first: this server stops honouring it even if the other is unreachable.
            db.execute("DELETE FROM peer_connections WHERE local_ext=? AND peer_id=? AND remote_ext=?",
                       (req.local_ext, req.peer_id, req.remote_ext))
            drop_unused_aliases(db)
            db.commit()
            apply_config(db, allow_empty=True)
            status, _ = _call_peer(row["domain"], "/api/peer/v1/connection-revoked",
                                   {"ext": req.remote_ext, "from_ext": req.local_ext}, api_key=row["api_key_out"])
            return {"ok": True, "other_server_notified": status == 200}
        finally:
            db.close()

    # ---- called by the other server ----

    @app.post("/api/peer/v1/directory")
    def peer_directory(body: dict, request: Request):
        db = get_db()
        try:
            peer = _peer_from_key(db, request)
            fam = _family_by_code(db, body.get("code"))
            if not _code_guess_ok(peer["id"], bool(fam)):
                raise HTTPException(429, "Too many wrong pairing codes; try again later")
            if not fam:
                raise HTTPException(404, "That pairing code was not recognised")
            phones = [r for r in _rows(db, "SELECT id, name FROM phones WHERE family_id=? ORDER BY id", (fam["id"],))
                      if _local_phone(db, r["id"])]
            return {"family": safe_name(fam["name"]), "phones": [{"ext": r["id"], "name": safe_name(r["name"])} for r in phones]}
        finally:
            db.close()

    @app.post("/api/peer/v1/connection-request")
    def peer_connection_request(msg: PeerConnMsg, request: Request):
        db = get_db()
        try:
            peer = _peer_from_key(db, request)
            if peer["status"] != "active":
                raise HTTPException(403, "Link is not active")
            fam = _family_by_code(db, msg.code)
            if not _code_guess_ok(peer["id"], bool(fam)):
                raise HTTPException(429, "Too many wrong pairing codes; try again later")
            phone = _local_phone(db, msg.ext)
            if not fam or not phone or phone["family_id"] != fam["id"] or not _EXT_RE.match(msg.from_ext):
                raise HTTPException(403, "Pairing code does not match that phone")
            existing = db.execute("SELECT status FROM peer_connections WHERE local_ext=? AND peer_id=? AND remote_ext=?",
                                  (msg.ext, peer["id"], msg.from_ext)).fetchone()
            if not existing:
                db.execute("INSERT INTO peer_connections (local_ext, peer_id, remote_ext, remote_name, status, requested_by, created) "
                           "VALUES (?,?,?,?,?,?,?)", (msg.ext, peer["id"], msg.from_ext, safe_name(msg.from_name),
                                                      "pending_in", f"server:{peer['domain']}", time.time()))
                db.commit()
            return {"ok": True, "name": safe_name(phone["name"])}
        finally:
            db.close()

    @app.post("/api/peer/v1/connection-approved")
    def peer_connection_approved(msg: PeerConnMsg, request: Request):
        db = get_db()
        try:
            peer = _peer_from_key(db, request)
            # Only a request THIS server sent can be approved by the other side.
            row = db.execute("SELECT * FROM peer_connections WHERE local_ext=? AND peer_id=? AND remote_ext=? "
                             "AND status IN ('pending_out','active')", (msg.ext, peer["id"], msg.from_ext)).fetchone()
            if not row or peer["status"] != "active":
                raise HTTPException(404, "No matching request")
            if row["status"] == "active":
                return {"ok": True}      # a repeat of an approval we already recorded
            db.execute("UPDATE peer_connections SET status='active' WHERE local_ext=? AND peer_id=? AND remote_ext=?",
                       (msg.ext, peer["id"], msg.from_ext))
            ensure_alias(db, peer["id"], msg.from_ext, row["remote_name"] or msg.from_name)
            db.commit()
            apply_config(db, allow_empty=True)
            return {"ok": True}
        finally:
            db.close()

    @app.post("/api/peer/v1/connection-revoked")
    def peer_connection_revoked(msg: PeerConnMsg, request: Request):
        db = get_db()
        try:
            peer = _peer_from_key(db, request)
            db.execute("DELETE FROM peer_connections WHERE local_ext=? AND peer_id=? AND remote_ext=?",
                       (msg.ext, peer["id"], msg.from_ext))
            drop_unused_aliases(db)
            db.commit()
            apply_config(db, allow_empty=True)
            return {"ok": True}
        finally:
            db.close()
