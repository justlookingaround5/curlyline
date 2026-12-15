"""clpstn — family-line whitelist / contact / extension-block helpers (pure DB logic).

Split out of server.py on 2026-09-06. server.py keeps the FastAPI app + routes and re-exports
these names, so `import server; server.apply_config(db)` in ops scripts keeps working.
"""
from fastapi import HTTPException
from clcore import (get_user_family_id, pstn_forward_exts)

# Other COUNTRIES that share +1. US territories (Puerto Rico 787/939, US Virgin Islands 340,
# Guam 671, Northern Marianas 670, American Samoa 684) are deliberately NOT here: a phone with
# dial-out must be able to reach anyone in the United States.
NON_US_CA_AREA_CODES = frozenset("""242 246 264 268 284 345 441 473 649 658 664 721 758 767 784
809 829 849 868 869 876""".split())


def alias_exts(db):
    """Numbers already given to phones on linked servers (see clpeer)."""
    try:
        return {r[0] for r in db.execute("SELECT alias_ext FROM peer_phones").fetchall()}
    except Exception:
        return set()


def normalize_cell(raw):
    digits = "".join(c for c in raw if c in "0123456789")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        raise HTTPException(400, "Enter a 10-digit US/Canada number")
    # Premium (900 area / 976 exchange) and emergency-lookalike (911 area) numbers are
    # refused at the door: every contact/forward/whitelist path normalizes through here,
    # and a stored premium cell would become a kid-dialable per-minute route that the
    # dial-9 premium screen never sees (contacts bypass the 9-prefix entirely).
    if digits[:3] in ("900", "911") or digits[3:6] == "976":
        raise HTTPException(400, "That looks like a premium or emergency number — Curly Line can't call it")
    # +1 is more than the US and Canada: these area codes are other countries, billed at
    # international (sometimes very high) rates, and are a classic toll-fraud target.
    if digits[:3] in NON_US_CA_AREA_CODES:
        raise HTTPException(400, "That area code is outside the US and Canada — Curly Line can't call it")
    return "+1" + digits

def family_physical_exts(db, family_id):
    # Extensions a family may expose to inbound PSTN: their own physical phones only —
    # never WebRTC lines and never PSTN-forward exts (which would dial back out the trunk).
    try:
        fwd = {r["ext"] for r in db.execute("SELECT ext FROM pstn_forward").fetchall()}
    except Exception:
        fwd = set()
    rows = db.execute("SELECT id FROM phones WHERE family_id=? AND webrtc=0", (family_id,)).fetchall()
    return [r["id"] for r in rows if r["id"] not in fwd]

def all_physical_exts(db):
    # Every physical ext across all families. ADMIN SCOPE ONLY — deliberately a separate
    # function rather than a magic argument to family_physical_exts, so a caller that forgets
    # to pass a family can never accidentally get the whole fleet.
    fwd = pstn_forward_exts(db)
    return [r["id"] for r in db.execute("SELECT id FROM phones WHERE webrtc=0").fetchall()
            if r["id"] not in fwd]

def wl_exts(raw):
    """'111, 777, 111' -> ['111','777'] — order-preserving, de-duplicated, whitespace tolerant."""
    out = []
    for e in str(raw or "").split(","):
        e = e.strip()
        if e and e not in out:
            out.append(e)
    return out

def wl_scope(db, user):
    # The extensions this login speaks for: what it may approve callers FOR, and what it may
    # revoke. Fails CLOSED — get_user_family_id can return None for a login with no family,
    # and `family_id = NULL` matches no rows, so the scope is empty rather than fleet-wide.
    if user["role"] == "admin":
        return set(all_physical_exts(db))
    return set(family_physical_exts(db, get_user_family_id(user)))

def wl_live_exts(db, raw):
    # Drop extensions whose phone no longer exists. gen_extensions already ignores them, so
    # carrying them only lets the stored data drift from what the dialplan actually honors.
    known = {r["id"] for r in db.execute("SELECT id FROM phones").fetchall()}
    return [e for e in wl_exts(raw) if e in known]

def wl_log(action, user, cell, detail=""):
    # Whitelist edits change who may ring a child's phone. Leave a journald breadcrumb so
    # "who let this number call my kid?" is answerable after the fact.
    print(f"WHITELIST {action} cell={cell} by={user.get('username', '?')} "
          f"family={get_user_family_id(user) or '-'} {detail}", flush=True)

def merge_wl_exts(db, cell, name, family_id, exts):
    """Additive upsert for the ADMIN onboarding paths, which used to SKIP whitelisting entirely
    when the number already existed — so onboarding a family whose parent cell was already
    approved by someone else silently left that parent unable to call their own kid. Never
    clobbers an existing entry's name or owner. `exts` must be a list. Caller commits."""
    want = wl_live_exts(db, ",".join(exts))
    row = db.execute("SELECT allowed_exts FROM pstn_whitelist WHERE cell=?", (cell,)).fetchone()
    if not row:
        if want:
            db.execute("INSERT INTO pstn_whitelist (cell, name, family_id, allowed_exts) VALUES (?,?,?,?)",
                       (cell, name, family_id, ",".join(want)))
        return want
    merged = wl_live_exts(db, row["allowed_exts"])
    merged += [e for e in want if e not in merged]
    if merged:
        db.execute("UPDATE pstn_whitelist SET allowed_exts=? WHERE cell=?", (",".join(merged), cell))
    else:
        db.execute("DELETE FROM pstn_whitelist WHERE cell=?", (cell,))
    return merged

def purge_ext_from_whitelist(db, exts):
    """A deleted extension must come off EVERY family's grant list, not just rows its own
    family happens to own. del_phone never did this, and next_free_block reuses freed blocks,
    so a stale '111' could later re-grant a stranger's number access to a different child.
    Rows left granting nothing are removed. Caller commits."""
    exts = {e for e in exts if e}
    if not exts:
        return
    for r in db.execute("SELECT cell, allowed_exts FROM pstn_whitelist").fetchall():
        have = wl_exts(r["allowed_exts"])
        keep = [e for e in have if e not in exts]
        if keep == have:
            continue
        if keep:
            db.execute("UPDATE pstn_whitelist SET allowed_exts=? WHERE cell=?", (",".join(keep), r["cell"]))
        else:
            db.execute("DELETE FROM pstn_whitelist WHERE cell=?", (r["cell"],))


_RESERVED_EXTS = {"911", "933", "999"}  # emergency-honesty extens; never assignable

def contact_blocks(db, family_id):
    phys = family_physical_exts(db, family_id)
    if not phys:
        raise HTTPException(400, "Your family has no phone to anchor an extension block")
    base = int(min(phys)[:2])
    return [b for b in (base, base + 1, base - 1) if 10 <= b <= 98]

def next_contact_ext(db, family_id):
    rows = db.execute("SELECT id, family_id FROM phones").fetchall()
    used = {r["id"] for r in rows} | alias_exts(db)
    block_owner = {}
    for r in rows:
        if len(r["id"]) == 3 and r["id"][:2].isdigit() and (r["family_id"] or ""):
            block_owner.setdefault(int(r["id"][:2]), r["family_id"])
    for b in contact_blocks(db, family_id):
        if block_owner.get(b, family_id) != family_id:
            continue  # another family already lives in this block — never squat on it
        for d in range(10):
            ext = f"{b}{d}"
            if ext not in used and ext not in _RESERVED_EXTS:
                return ext
    raise HTTPException(400, "No free extension slots in your family's blocks — ask the admin")


def next_free_block(db):
    used = {int(p["id"][:2]) for p in db.execute("SELECT id FROM phones").fetchall()
            if p["id"][:2].isdigit()}
    used |= set(range(80, 90))      # 800-899 is where phones on linked servers are numbered
    used |= {int(e[:2]) for e in alias_exts(db) if e[:2].isdigit()}
    for b in list(range((max(used) + 1) if used else 12, 99)) + list(range(12, 99)):
        if b not in used:
            return b
    raise HTTPException(400, "No free extension blocks left")

