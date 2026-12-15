#!/usr/bin/env python3
"""Create a fresh CurlyLine database and the first admin login.

Usage: sudo -u asterisk python3 scripts/init-db.py [family-name]

Run once on a new server. Refuses to touch an existing database. Prints the admin
password one time; it is stored only as a bcrypt hash.
"""
import secrets
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import clcore  # noqa: E402


def main():
    family_name = sys.argv[1] if len(sys.argv) > 1 else "Home"
    db = sqlite3.connect(clcore.DB_PATH)
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone():
        print(f"X  {clcore.DB_PATH} is already set up. Nothing changed.")
        sys.exit(1)
    db.executescript((ROOT / "schema.sql").read_text())
    password = secrets.token_urlsafe(12)
    db.execute("INSERT INTO families (id, name, created_at) VALUES ('home', ?, ?)",
               (family_name, int(time.time())))
    db.execute("INSERT INTO users (username, password_hash, role, name, admin, family_id) "
               "VALUES ('admin', ?, 'admin', 'Admin', 1, 'home')", (clcore.hp(password),))
    db.execute("INSERT INTO pstn_config (id, enabled) VALUES (1, 0)")
    db.commit()
    db.close()
    clcore.get_db().close()   # runs the in-app migrations (extra tables and columns)
    (clcore.DATA_DIR / "first-login-pending").write_text("The admin is still using the password made at install.\n")
    print(f"Database created at {clcore.DB_PATH}")
    print("Admin login:  admin")
    print(f"Password:     {password}   (shown once; change it in the app)")


if __name__ == "__main__":
    main()
