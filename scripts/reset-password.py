#!/usr/bin/env python3
"""Reset a Curly Line app login (server-side recovery when nobody knows the password).

Usage (on the droplet, as root or asterisk):
    python3 /opt/curlyline/scripts/reset-password.py <username>

Prints a new random password ONCE, stores only its bcrypt hash, and revokes every existing
session for that user. Re-execs itself as the `asterisk` user so the SQLite WAL/shm files are
never created root-owned (which would lock the running app out of its own database).
"""
import os
import pwd
import secrets
import sqlite3
import sys

DB_PATH = "/opt/curlyline/data/curlyline.db"
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"


def main():
    if len(sys.argv) != 2 or sys.argv[1].startswith("-"):
        print(__doc__)
        sys.exit(2)
    username = sys.argv[1].strip()

    ast = pwd.getpwnam("asterisk")
    if os.geteuid() != ast.pw_uid:
        if os.geteuid() != 0:
            sys.exit("run as root or asterisk")
        os.execvp("sudo", ["sudo", "-u", "asterisk", sys.executable, os.path.abspath(__file__), username])

    import bcrypt  # same lib server.py uses (python3-bcrypt)
    pw = "".join(secrets.choice(ALPHABET) for _ in range(14))
    while not (any(c.isupper() for c in pw) and any(c.islower() for c in pw) and any(c.isdigit() for c in pw)):
        pw = "".join(secrets.choice(ALPHABET) for _ in range(14))
    h = bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()

    db = sqlite3.connect(DB_PATH)
    try:
        row = db.execute("SELECT username, role FROM users WHERE username=?", (username,)).fetchone()
        if not row:
            names = [r[0] for r in db.execute("SELECT username FROM users ORDER BY username")]
            sys.exit(f"no user {username!r}. Known users: {', '.join(names)}")
        db.execute("UPDATE users SET password_hash=? WHERE username=?", (h, username))
        n = db.execute("DELETE FROM sessions WHERE username=?", (username,)).rowcount
        db.commit()
    finally:
        db.close()
    print(f"user:      {row[0]}  (role: {row[1]})")
    print(f"password:  {pw}")
    print(f"sessions revoked: {n}")
    print("Shown once. Change it under Account after signing in.")


if __name__ == "__main__":
    main()
