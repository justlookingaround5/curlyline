CREATE TABLE users (
            username TEXT PRIMARY KEY,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'parent',
            name TEXT NOT NULL,
            admin INTEGER DEFAULT 0
        , family_id TEXT DEFAULT 'home');
CREATE TABLE user_phones (
            username TEXT NOT NULL,
            phone_id TEXT NOT NULL,
            PRIMARY KEY (username, phone_id)
        );
CREATE TABLE phones (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            sip_password TEXT NOT NULL,
            mac TEXT DEFAULT '',
            webrtc INTEGER DEFAULT 0
        , family_id TEXT DEFAULT 'home', type TEXT DEFAULT 'child', admin_pw TEXT DEFAULT '', last_provisioned REAL DEFAULT 0, provision_secure INTEGER DEFAULT 0, ip_acl TEXT NOT NULL DEFAULT '', sip_transport TEXT NOT NULL DEFAULT 'udp', pstn_dialout INTEGER DEFAULT 0, dialout_ignore_qh INTEGER DEFAULT 0);
CREATE TABLE speed_dials (
            digit TEXT PRIMARY KEY,
            target TEXT NOT NULL,
            label TEXT NOT NULL
        );
CREATE TABLE quiet_hours (
            phone_id TEXT PRIMARY KEY,
            enabled INTEGER DEFAULT 0,
            start TEXT DEFAULT '20:00',
            end TEXT DEFAULT '07:00'
        );
CREATE TABLE connections (
            phone_a TEXT NOT NULL,
            phone_b TEXT NOT NULL,
            status TEXT DEFAULT 'none',
            requested_by TEXT DEFAULT '', type TEXT DEFAULT 'guest',
            PRIMARY KEY (phone_a, phone_b)
        );
CREATE TABLE snooze (
            phone_id TEXT PRIMARY KEY,
            expires REAL NOT NULL,
            label TEXT DEFAULT ''
        );
CREATE TABLE last_seen (
            phone_id TEXT PRIMARY KEY,
            seen_at REAL NOT NULL
        );
CREATE TABLE sessions (
            token TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            created REAL NOT NULL
        , last_used REAL);
CREATE TABLE line_requests (
            id TEXT PRIMARY KEY,
            parent_name TEXT,
            child_name TEXT,
            contact TEXT,
            address TEXT,
            connect_to TEXT DEFAULT '',
            note TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            submitted REAL
        );
CREATE TABLE push_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL,
    endpoint TEXT NOT NULL UNIQUE,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE families (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at INTEGER NOT NULL
, invite_code TEXT, address TEXT, timezone TEXT NOT NULL DEFAULT 'America/New_York');
CREATE TABLE pstn_config (
  id INTEGER PRIMARY KEY CHECK (id=1),
  enabled INTEGER NOT NULL DEFAULT 0,
  did TEXT NOT NULL DEFAULT '',
  sip_user TEXT NOT NULL DEFAULT '',
  sip_password TEXT NOT NULL DEFAULT '',
  sip_domain TEXT NOT NULL DEFAULT 'sip.telnyx.com'
, outbound_enabled INTEGER NOT NULL DEFAULT 0, inbound_enabled INTEGER NOT NULL DEFAULT 0, default_ext TEXT NOT NULL DEFAULT '');
CREATE TABLE pstn_whitelist (cell TEXT PRIMARY KEY, name TEXT DEFAULT '', family_id TEXT NOT NULL DEFAULT '', allowed_exts TEXT NOT NULL DEFAULT '');
CREATE TABLE pstn_forward (ext TEXT PRIMARY KEY, cell TEXT NOT NULL, label TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS peers (id TEXT PRIMARY KEY, domain TEXT NOT NULL UNIQUE, name TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending', sip_pass_in TEXT NOT NULL DEFAULT '', sip_pass_out TEXT NOT NULL DEFAULT '', api_key_in_hash TEXT NOT NULL DEFAULT '', api_key_out TEXT NOT NULL DEFAULT '', created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS peer_invites (code_hash TEXT PRIMARY KEY, created REAL NOT NULL, expires REAL NOT NULL, used REAL);
CREATE TABLE IF NOT EXISTS peer_phones (alias_ext TEXT PRIMARY KEY, peer_id TEXT NOT NULL, remote_ext TEXT NOT NULL, remote_name TEXT NOT NULL DEFAULT '', created REAL NOT NULL, UNIQUE (peer_id, remote_ext));
CREATE TABLE IF NOT EXISTS peer_connections (local_ext TEXT NOT NULL, peer_id TEXT NOT NULL, remote_ext TEXT NOT NULL, remote_name TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, requested_by TEXT NOT NULL DEFAULT '', created REAL NOT NULL, PRIMARY KEY (local_ext, peer_id, remote_ext));
CREATE TABLE IF NOT EXISTS quiet_exceptions (phone_id TEXT NOT NULL, caller TEXT NOT NULL, PRIMARY KEY (phone_id, caller));
