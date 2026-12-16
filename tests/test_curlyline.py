"""CurlyLine generator + core tests.

Run on the server (dependencies are installed there):
    cd /opt/curlyline && python3 -m unittest discover -s tests -v
Refresh the golden files after an INTENDED generator change:
    cd /opt/curlyline && UPDATE_GOLDEN=1 python3 -m unittest discover -s tests

Everything runs against a throwaway SQLite fixture in a temp dir; CURLYLINE_* env vars point
every path there, so the live database and /etc/asterisk are never touched.
"""
import pathlib
import os
import sys
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parent
TMP = Path(tempfile.mkdtemp(prefix="curlyline-test-"))
(TMP / "data").mkdir()
(TMP / "asterisk").mkdir()
os.environ["CURLYLINE_DATA_DIR"] = str(TMP / "data")
os.environ["CURLYLINE_ASTERISK_DIR"] = str(TMP / "asterisk")
os.environ["CURLYLINE_CDR_FILE"] = str(TMP / "Master.csv")
# Pin the deployment identity so the snapshots match on a configured server too.
os.environ["CURLYLINE_NO_CONFIG_FILE"] = "1"   # a configured server must not change the snapshots
os.environ["CURLYLINE_PUBLIC_IP"] = "203.0.113.10"
os.environ["CURLYLINE_DOMAIN"] = "example.com"
os.environ.pop("CURLYLINE_APP_URL", None)
sys.path.insert(0, str(APP))

FAR = 4102444800  # 2100-01-01: "snoozed forever"


def build_fixture_db(path):
    db = sqlite3.connect(str(path))
    db.executescript((HERE.parent / "schema.sql").read_text())
    db.executescript(f"""
    INSERT INTO families (id, name, created_at, invite_code, timezone) VALUES
      ('smith', 'The Smith Family', 1, 'SMIT22', 'America/New_York'),
      ('jones', 'The Jones Family', 1, 'JONE22', 'America/Chicago'),
      ('grandparents', 'Grandparents', 1, NULL, 'America/New_York');
    INSERT INTO phones (id, name, sip_password, mac, webrtc, family_id, type, admin_pw, sip_transport, pstn_dialout, dialout_ignore_qh) VALUES
      ('111', 'E & H', 'pw111', '000b82aaaa01', 0, 'smith', 'child', 'adm111', 'udp', 0, 0),
      ('112', 'Dad Cell', 'pw112', '', 0, 'smith', 'parent', '', 'udp', 0, 0),
      ('777', 'Jones Kids', 'pw777', '000b82aaaa02', 0, 'jones', 'child', 'adm777', 'udpalt', 1, 0),
      ('778', 'Mom Cell', 'pw778', '', 0, 'jones', 'parent', '', 'udp', 0, 0),
      ('444', 'Grandma & Papa', 'pw444', '', 0, 'grandparents', 'grandparent', '', 'udp', 1, 1),
      ('100', 'Admin', 'pw100', '', 1, '', 'parent', '', 'udp', 0, 0);
    INSERT INTO pstn_forward (ext, cell, label) VALUES ('112', '+15555550112', 'Dad Cell'), ('778', '+15555550778', 'Mom Cell');
    INSERT INTO connections (phone_a, phone_b, status, requested_by, type) VALUES
      ('111', '777', 'active', 'admin', 'guest'),
      ('111', '112', 'active', 'system', 'family'),
      ('777', '778', 'active', 'system', 'family'),
      ('111', '444', 'pending', '444', 'guest'),
      ('444', '777', 'revoked', 'admin', 'guest');
    INSERT INTO quiet_hours (phone_id, enabled, start, end) VALUES ('111', 1, '20:00', '07:00'), ('777', 0, '20:00', '07:00'), ('444', 0, '20:00', '07:00');
    INSERT INTO snooze (phone_id, expires, label) VALUES ('112', {FAR}, 'Paused');
    INSERT INTO speed_dials (digit, target, label) VALUES ('1', '111', 'Sam');
    INSERT INTO pstn_config (id, enabled, did, sip_user, sip_password, sip_domain, outbound_enabled, inbound_enabled, default_ext)
      VALUES (1, 1, '+15555550100', 'user', 'secret', 'sip.telnyx.com', 1, 1, '');
    INSERT INTO pstn_whitelist (cell, name, family_id, allowed_exts) VALUES
      ('+15555550778', 'Mom', 'jones', '777'),
      ('+15555550000', 'Grandma', 'grandparents', '111,777'),
      ('+15555559999', 'Nobody', 'smith', '999');
    INSERT INTO users (username, password_hash, role, name, admin, family_id) VALUES
      ('admin', 'x', 'admin', 'Admin', 1, 'smith'), ('pat', 'x', 'parent', 'Pat', 0, 'jones');
    INSERT INTO user_phones (username, phone_id) VALUES ('pat', '777');
    """)
    db.commit()
    db.close()


build_fixture_db(TMP / "data" / "curlyline.db")

import clcore        # noqa: E402  (must come after the env + fixture setup)
import cldialplan    # noqa: E402
import clprovision   # noqa: E402
import clpstn        # noqa: E402

GOLDEN = HERE / "golden"


def check_golden(test, name, content):
    GOLDEN.mkdir(exist_ok=True)
    path = GOLDEN / name
    if os.environ.get("UPDATE_GOLDEN") or not path.exists():
        # Write and keep going (no skipTest): a test that checks several goldens must refresh
        # all of them in one UPDATE_GOLDEN run, not stop at the first.
        path.write_text(content)
        print(f"[golden written: {name}]", end=" ")
        return
    expected = path.read_text()
    if content != expected:
        import difflib
        diff = "\n".join(difflib.unified_diff(expected.splitlines(), content.splitlines(), "golden", "generated", lineterm="", n=2))
        test.fail(f"{name} differs from golden:\n{diff}\n(UPDATE_GOLDEN=1 to accept an intended change)")


class GeneratorSnapshots(unittest.TestCase):
    def setUp(self):
        self.db = clcore.get_db()

    def tearDown(self):
        self.db.close()

    def test_extensions_snapshot(self):
        check_golden(self, "extensions.conf", cldialplan.gen_extensions(self.db))

    def test_pjsip_snapshot(self):
        check_golden(self, "pjsip.conf", cldialplan.gen_pjsip(self.db))

    def test_provision_xml_snapshots(self):
        cfg = dict(clcore.PROVISION_DEFAULTS, provision_token="TESTTOKEN", v2_macs=["000b82aaaa02"])
        for pid in ("111", "777"):
            p = self.db.execute("SELECT * FROM phones WHERE id=?", (pid,)).fetchone()
            check_golden(self, f"provision-{pid}.xml", clprovision.build_provision_xml(p, cfg, "https://provision.example.com/provision/TESTTOKEN"))


class GeneratorBehaviour(unittest.TestCase):
    def setUp(self):
        self.db = clcore.get_db()
        self.ext = cldialplan.gen_extensions(self.db)
        self.pjsip = cldialplan.gen_pjsip(self.db)

    def tearDown(self):
        self.db.close()

    def test_emergency_honesty_present(self):
        for n in ("911", "999", "933", "9911"):
            self.assertIn(f"exten => {n},1,Answer()", self.ext)

    def test_connection_gate(self):
        # 777 may ring 111 (active guest), 444 may not (pending), and both orders of a pair work.
        self.assertIn('exten => 111,2,GotoIf($["${CHANNEL(endpoint)}" = "777"]?curlyline-gated,111-ok,1)', self.ext)   # callers in phone order: 112 then 777
        self.assertNotIn('"${CHANNEL(endpoint)}" = "444"]?curlyline-gated,111-ok', self.ext)
        self.assertIn('"${CHANNEL(endpoint)}" = "111"]?curlyline-gated,777-ok,1)', self.ext)

    def test_entry_points_are_not_dialable_by_endpoints(self):
        # Everything a box can dial is in [curlyline]; no -ok / -ring exten may be defined there.
        head, _, rest = self.ext.partition("[curlyline-gated]")
        self.assertTrue(rest, "gated context missing")
        self.assertNotRegex(head, r"(?m)^exten => \d+-(ok|ring),")
        gated = rest.split("\n[", 1)[0]
        self.assertRegex(gated, r"(?m)^exten => 111-ok,1,")
        self.assertRegex(gated, r"(?m)^exten => 111-ring,1,")
        # ...and no endpoint is ever given the gated context.
        self.assertNotIn("context=curlyline-gated", self.pjsip)
        # PSTN inbound still reaches the entry point, by name.
        self.assertIn("?curlyline-gated,777-ok,1)", self.ext)

    def test_quiet_hours_use_family_timezone(self):
        self.assertIn("exten => 111-ok,1,GotoIfTime(07:00-20:00,*,*,*,America/New_York?111-ring,1)", self.ext)
        self.assertIn("exten => 777-ok,1,Noop(No quiet hours)", self.ext)

    def test_paused_contact_dead_ends(self):
        self.assertIn("exten => 112,n,Playback(curlyline-do-not-disturb)", self.ext)   # snoozed forever
        self.assertIn("exten => 778-ok,2,Set(CALLERID(num)=15555550100)", self.ext)  # live forward

    def test_dialout_only_for_flagged_boxes(self):
        self.assertIn('GotoIf($["${CHANNEL(endpoint)}" = "777"]?do_777)', self.ext)
        self.assertIn('GotoIf($["${CHANNEL(endpoint)}" = "444"]?do_444)', self.ext)
        self.assertNotIn("do_111", self.ext)
        self.assertIn("premium", self.ext)

    def test_inbound_whitelist(self):
        self.assertIn('"${CALLERID(num):-10}" = "5555550778"]?wl5555550778,1', self.ext)
        self.assertIn('"${CALLERID(num):-10}" = "5555550000"]?wl5555550000,1', self.ext)
        self.assertNotIn("5555559999", self.ext)      # grants nothing routable -> not a caller
        self.assertIn("exten => wl5555550778,n,Read(CLEXT,silence/1,3,,1,3)", self.ext)  # solo fast path

    def test_pjsip_endpoints_and_trunk(self):
        self.assertIn("[777]\ntype=endpoint", self.pjsip)
        self.assertIn("transport=transport-udp-alt", self.pjsip)
        self.assertNotIn("[112]\ntype=endpoint", self.pjsip)   # virtual: never a SIP account
        self.assertIn("auth_rejection_permanent=no", self.pjsip)
        self.assertIn("fatal_retry_interval=30", self.pjsip)
        self.assertIn("password=pw777", self.pjsip)

    def test_provision_777_is_lean(self):
        cfg = dict(clcore.PROVISION_DEFAULTS, provision_token="T", v2_macs=["000b82aaaa02"])
        p = self.db.execute("SELECT * FROM phones WHERE id='777'").fetchone()
        xml = clprovision.build_provision_xml(p, cfg, "https://x/provision/T")
        self.assertIn("<P40>35777</P40>", xml)          # udpalt local port
        self.assertIn("<P46>8</P46>", xml)              # opus slot filled with PCMA
        self.assertIn("<P21929>1</P21929>", xml)        # V2 nightly reboot
        self.assertIn("<P2338>1</P2338>", xml)          # header trim
        self.assertIn("<mac>000b82aaaa02</mac>", xml)


class ApplyConfigRollback(unittest.TestCase):
    """1.3: a reload that halves the live plan restores the previous file and alerts."""

    def setUp(self):
        self.db = clcore.get_db()
        self.calls = []
        self.alerts = []
        self.counts = {"dialplan": [52, 52], "pjsip": [8, 8]}
        self._acmd, self._notify = cldialplan.acmd, cldialplan.notify_admin_async
        cldialplan.acmd = self.fake_acmd
        cldialplan.notify_admin_async = lambda s, b: self.alerts.append(s)
        for f in (clcore.PJSIP_CONF, clcore.EXTENSIONS_CONF, clcore.LAST_GOOD_EXT, clcore.LAST_GOOD_PJSIP):
            if f.exists():
                f.unlink()
        cldialplan._reload_pending["ext"] = cldialplan._reload_pending["pjsip"] = False

    def tearDown(self):
        cldialplan.acmd, cldialplan.notify_admin_async = self._acmd, self._notify
        self.db.close()

    def fake_acmd(self, cmd):
        self.calls.append(cmd)
        if cmd == "dialplan show curlyline-gated":
            # The size check sums both family contexts; the scripted counts are the total, so
            # report the second context as absent (counts as 0).
            return "There is no existence of 'curlyline-gated' context\n"
        if cmd.startswith("dialplan show"):
            n = self.counts["dialplan"].pop(0) if self.counts["dialplan"] else 52
            return f"-= {n} extensions ({n*5} priorities) in 1 context. =-\n"
        if cmd == "pjsip show endpoints":
            n = self.counts["pjsip"].pop(0) if self.counts["pjsip"] else 8
            return "".join(f" Endpoint:  {i}  Not in use\n" for i in range(n))
        return ""

    def test_first_apply_writes_both_files(self):
        cldialplan.apply_config(self.db)
        self.assertTrue(clcore.EXTENSIONS_CONF.exists() and clcore.PJSIP_CONF.exists())
        self.assertIn("dialplan reload", self.calls)
        self.assertIn("pjsip reload", self.calls)
        self.assertEqual(self.alerts, [])

    def test_unchanged_config_does_not_reload(self):
        cldialplan.apply_config(self.db)
        self.calls.clear()
        cldialplan.apply_config(self.db)
        self.assertNotIn("dialplan reload", self.calls)
        self.assertNotIn("pjsip reload", self.calls)

    def test_empty_config_only_allowed_on_a_server_with_no_phones_yet(self):
        real_gen = cldialplan.gen_pjsip
        cldialplan.gen_pjsip = lambda db: cldialplan.TRANSPORT_HEADER
        try:
            # Fresh server: Asterisk's stock file (commented samples only) may be replaced.
            clcore.PJSIP_CONF.write_text(";[6001]\n;type=endpoint\n")
            cldialplan.apply_config(self.db)                       # default: refused
            self.assertIn(";type=endpoint", clcore.PJSIP_CONF.read_text())
            cldialplan.apply_config(self.db, allow_empty=True)     # installer: allowed
            self.assertNotIn("type=endpoint", clcore.PJSIP_CONF.read_text())
            # Live fleet: an empty regen is refused even when the flag is passed.
            cldialplan.gen_pjsip = real_gen
            cldialplan.apply_config(self.db)
            live = clcore.PJSIP_CONF.read_text()
            cldialplan.gen_pjsip = lambda db: cldialplan.TRANSPORT_HEADER
            cldialplan.apply_config(self.db, allow_empty=True)
            self.assertEqual(clcore.PJSIP_CONF.read_text(), live)
        finally:
            cldialplan.gen_pjsip = real_gen

    def test_linked_server_sections(self):
        import clpeer
        d = self.db
        d.execute("INSERT INTO peers (id, domain, name, status, sip_pass_in, sip_pass_out, api_key_in_hash, "
                  "api_key_out, created) VALUES ('other-example-org','other.example.org','Other','active',"
                  "'IN-SECRET-0123456789abcd','OUT-SECRET-0123456789abc','h','k',0)")
        d.execute("INSERT INTO peers (id, domain, name, status, created) VALUES ('p2','pending.example.org','P','pending',0)")
        # 111 <-> their 444 is approved; 777 -> their 444 is only requested.
        d.execute("INSERT INTO peer_connections VALUES ('111','other-example-org','444','Far Kid','active','x',0)")
        d.execute("INSERT INTO peer_connections VALUES ('777','other-example-org','444','Far Kid','pending_out','x',0)")
        d.execute("INSERT INTO peer_phones VALUES ('801','other-example-org','444','Far Kid; evil)',0)")
        try:
            pj = cldialplan.gen_pjsip(d)
            ext = cldialplan.gen_extensions(d)
        finally:
            for t in ("peers", "peer_connections", "peer_phones"):
                d.execute(f"DELETE FROM {t}")
        # Link endpoint: own verified TLS listener, a password each way, pending links get nothing.
        self.assertIn("[transport-peer]\ntype=transport\nprotocol=tls\nbind=0.0.0.0:5092", pj)
        self.assertIn("verify_server=yes", pj)
        self.assertIn("[peer-other-example-org]\ntype=endpoint\ntransport=transport-peer\ncontext=curlyline-peer-other-example-org", pj)
        self.assertIn("username=other-example-org\npassword=IN-SECRET-0123456789abcd\n", pj)
        self.assertIn("username=example-com\npassword=OUT-SECRET-0123456789abc\n", pj)
        self.assertIn("contact=sip:other.example.org:5092\\;transport=tls", pj)
        self.assertNotIn("pending.example.org", pj)
        self.assertNotIn("from_user", pj.split("[transport-peer]")[1])
        # Outbound: only the approved local phone may dial the alias; caller ID is set by the server.
        home = ext.split("[curlyline]")[1].split("[curlyline-gated]")[0]
        self.assertIn('exten => 801,n,GotoIf($["${CHANNEL(endpoint)}" = "111"]?ok)', home)
        self.assertNotIn('"777"]?ok', home)
        self.assertIn("exten => 801,n(ok),Set(CALLERID(num)=${CHANNEL(endpoint)})", home)
        self.assertIn("exten => 801,n,Dial(PJSIP/444@peer-other-example-org,45)", home)
        self.assertIn("NoOp(Linked server phone: Far Kid evil)", home)        # hostile name made inert
        # Inbound: their 444 may ring our 111 and nothing else; no trunk, no other phone.
        peer_ctx = ext.split("[curlyline-peer-other-example-org]")[1]
        self.assertIn('exten => 111,n,GotoIf($["${CALLERID(num)}" = "444"]?c444)', peer_ctx)
        self.assertIn("exten => 111,n(c444),Set(CALLERID(num)=801)", peer_ctx)
        self.assertIn("exten => 111,n,Goto(curlyline-gated,111-ok,1)", peer_ctx)
        self.assertNotIn("exten => 777", peer_ctx)
        self.assertNotIn("Dial(", peer_ctx)
        self.assertNotIn("telnyx", peer_ctx)
        self.assertIn("exten => 111-ok,1,", ext)                                # the entry point it jumps to exists
        self.assertEqual(clpeer.gen_peers_dialplan(d), [])                      # no links -> no context at all
        self.assertTrue(clpeer.valid_domain("a.example.org"))
        for bad in ("localhost", "10.0.0.1", "a b.com", "x.com/evil", "x.com:8080", ""):
            self.assertFalse(clpeer.valid_domain(bad), bad)

    def test_home_server_tells_asterisk_its_public_address(self):
        import clpeer
        d = self.db
        self.assertNotIn("external_media_address", cldialplan.gen_pjsip(d))      # cloud server: nothing added
        d.execute("INSERT INTO peers (id, domain, name, status, sip_pass_in, sip_pass_out, api_key_in_hash, "
                  "api_key_out, created) VALUES ('o','other.example.org','Other','active','a-0123456789-0123456789','b-0123456789-0123456789','h','k',0)")
        clcore.LOCAL_NET = ["192.168.1.0/24"]
        try:
            pj = cldialplan.gen_pjsip(d)
        finally:
            clcore.LOCAL_NET = []
            d.execute("DELETE FROM peers")
        nat = "local_net=192.168.1.0/24\nexternal_media_address=203.0.113.10\nexternal_signaling_address=203.0.113.10\n"
        for bind in ("bind=0.0.0.0\n", "bind=0.0.0.0:5091\n", "bind=0.0.0.0:35777\n", "bind=0.0.0.0:5092\n"):
            self.assertIn(bind + nat, pj)
        self.assertEqual(pj.count("external_media_address"), 4)

    def test_linked_server_cannot_ring_a_snoozed_phone(self):
        import clpeer
        d = self.db
        d.execute("INSERT INTO peers (id, domain, name, status, sip_pass_in, sip_pass_out, api_key_in_hash, "
                  "api_key_out, created) VALUES ('o','other.example.org','Other','active','a-0123456789-0123456789','b-0123456789-0123456789','h','k',0)")
        d.execute("INSERT INTO peer_connections VALUES ('111','o','444','Far Kid','active','x',0)")
        d.execute("INSERT INTO peer_phones VALUES ('801','o','444','Far Kid',0)")
        try:
            lines = clpeer.gen_peers_dialplan(d, {"111": False})
        finally:
            for t in ("peers", "peer_connections", "peer_phones"):
                d.execute(f"DELETE FROM {t}")
        self.assertIn("exten => 111,1,Hangup(21)", lines)
        self.assertFalse([l for l in lines if "Goto(" in l])

    def test_shrunken_dialplan_is_rolled_back(self):
        cldialplan.apply_config(self.db)
        good = clcore.EXTENSIONS_CONF.read_text()
        # Simulate a generator regression: the next regen is tiny, and Asterisk reports 3 extens.
        real_gen = cldialplan.gen_extensions
        cldialplan.gen_extensions = lambda db: "[curlyline]\nexten => 911,1,Hangup()\n"
        self.counts["dialplan"] = [52, 3]
        try:
            cldialplan.apply_config(self.db)
        finally:
            cldialplan.gen_extensions = real_gen
        self.assertEqual(clcore.EXTENSIONS_CONF.read_text(), good, "previous dialplan must be restored")
        self.assertEqual(self.calls.count("dialplan reload"), 3)   # first apply, bad apply, rollback
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("ROLLED BACK", self.alerts[0])

    def test_cli_timeout_leaves_reload_pending_without_rollback(self):
        cldialplan.apply_config(self.db)
        cldialplan.acmd = lambda cmd: "Error: timeout" if "reload" in cmd else self.fake_acmd(cmd)
        real_gen = cldialplan.gen_extensions
        cldialplan.gen_extensions = lambda db: real_gen(db) + "; touched\n"
        try:
            cldialplan.apply_config(self.db)
        finally:
            cldialplan.gen_extensions = real_gen
        self.assertTrue(cldialplan._reload_pending["ext"])
        self.assertEqual(self.alerts, [])

    def test_size_check_sums_both_contexts(self):
        # Moving extens from [curlyline] into the gated context must not look like a shrink.
        cldialplan.acmd = lambda cmd: {
            "dialplan show curlyline": "-= 20 extensions (99 priorities) in 1 context. =-\n",
            "dialplan show curlyline-gated": "-= 32 extensions (99 priorities) in 1 context. =-\n",
        }.get(cmd, "")
        self.assertEqual(cldialplan._exten_count(), 52)
        cldialplan.acmd = lambda cmd: "Error: timeout"
        self.assertIsNone(cldialplan._exten_count())


class CoreHelpers(unittest.TestCase):
    def setUp(self):
        self.db = clcore.get_db()

    def tearDown(self):
        self.db.close()

    def test_norm_transport(self):
        self.assertEqual(clcore._norm_transport("TLS"), "tls")
        self.assertEqual(clcore._norm_transport("udpalt"), "udpalt")
        self.assertEqual(clcore._norm_transport(None), "udp")
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            clcore._norm_transport("bogus")

    def test_normalize_cell_refuses_premium_and_emergency(self):
        from fastapi import HTTPException
        self.assertEqual(clpstn.normalize_cell("(555) 555-1234"), "+15555551234")
        self.assertEqual(clpstn.normalize_cell("1 555 555 1234"), "+15555551234")
        for bad in ("900 555 1234", "911 555 1234", "616 976 1234", "555-1234"):
            with self.assertRaises(HTTPException):
                clpstn.normalize_cell(bad)

    def test_conn_pair_and_normalization_migration(self):
        self.assertEqual(clcore.conn_pair("777", "111"), ("111", "777"))
        self.db.execute("INSERT INTO connections VALUES ('999','111','pending','111','guest')")
        self.db.execute("INSERT INTO connections VALUES ('998','111','active','admin','guest')")
        self.db.execute("INSERT INTO connections VALUES ('111','998','revoked','admin','guest')")
        self.db.commit()
        clcore._ensure_connections_normalized()
        rows = {(r[0], r[1]): r[2] for r in self.db.execute("SELECT phone_a, phone_b, status FROM connections")}
        self.assertEqual(rows[("111", "999")], "pending")
        self.assertEqual(rows[("111", "998")], "active")      # stronger status wins the merge
        self.assertNotIn(("998", "111"), rows)
        self.assertEqual(self.db.execute("SELECT count(*) FROM connections WHERE phone_a > phone_b").fetchone()[0], 0)

    def test_sessions_hashed_and_stored_value_is_not_a_login(self):
        tok = clcore.new_session(self.db, "pat")
        stored = self.db.execute("SELECT token FROM sessions WHERE username='pat'").fetchone()[0]
        self.assertNotEqual(stored, tok)
        self.assertEqual(stored, clcore.token_hash(tok))
        self.assertEqual(clcore.find_session(self.db, tok)["username"], "pat")
        self.assertIsNone(clcore.find_session(self.db, "nope"))
        # the stored value itself is NOT a login: a leaked database must not yield sessions
        self.assertIsNone(clcore.find_session(self.db, stored))
        self.db.execute("INSERT INTO sessions (token, username, created, last_used) VALUES ('legacyRAW','admin',1,1)")
        self.db.commit()
        self.assertIsNone(clcore.find_session(self.db, "legacyRAW"))
        clcore.delete_session(self.db, tok)
        self.db.commit()
        self.assertIsNone(clcore.find_session(self.db, tok))

    def test_contact_ext_assignment_respects_blocks(self):
        # jones owns 77x: next free is 770 (777/778 taken)
        self.assertEqual(clpstn.next_contact_ext(self.db, "jones"), "770")
        self.assertEqual(clpstn.next_contact_ext(self.db, "smith"), "110")

    def test_call_history_is_bounded_and_parses(self):
        row = '"","111","777-ok","curlyline","","PJSIP/111-0000","PJSIP/777-0001","Dial","x","2026-09-01 10:00:00","2026-09-01 10:00:05","2026-09-01 10:01:05",65,60,"ANSWERED",3,"id",""\n'
        Path(os.environ["CURLYLINE_CDR_FILE"]).write_text(row * 7000)
        calls = clcore.get_call_history(limit=10)
        self.assertEqual(len(calls), 10)
        self.assertEqual(calls[0]["from_ext"], "111")
        self.assertEqual(calls[0]["to_ext"], "777")
        self.assertEqual(calls[0]["disposition"], "ANSWERED")
        # Rows written after the 2026-12-08 context split end in the gated context.
        Path(os.environ["CURLYLINE_CDR_FILE"]).write_text(row.replace('"curlyline"', '"curlyline-gated"') * 3)
        calls = clcore.get_call_history(limit=10)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0]["to_ext"], "777")


class _Req:
    """Just enough of a Starlette Request for the route functions called directly below."""
    class _Headers(dict):
        def get(self, key, default=None):      # header names are case-insensitive
            return dict.get(self, key.lower(), default)

    def __init__(self, headers=None):
        self.headers = self._Headers({k.lower(): v for k, v in (headers or {}).items()})
        self.client = None


class RouteGuards(unittest.TestCase):
    """2026-12-08 review fixes. Calls the route functions directly (no HTTP server). Every row
    this class adds is removed again so the golden snapshots never see it."""

    @classmethod
    def setUpClass(cls):
        import server
        cls.server = server

    def setUp(self):
        self.db = clcore.get_db()
        self.db.execute("INSERT INTO families (id, name, created_at, invite_code, timezone) VALUES ('stranger','Strangers',1,NULL,'America/New_York')")
        self.db.execute("INSERT INTO phones (id, name, sip_password, mac, webrtc, family_id, type, admin_pw, sip_transport, pstn_dialout, dialout_ignore_qh) "
                        "VALUES ('330','Secret Kid','pw330','',0,'stranger','child','','udp',0,0)")
        self.db.execute("INSERT INTO users (username, password_hash, role, name, admin, family_id) VALUES ('pwtest',?,'parent','PW',0,'stranger')",
                        (clcore.hp("old-password-1"),))
        self.db.commit()
        self.pat = {"username": "pat", "role": "parent", "family_id": "jones", "phones": ["777"]}

    def tearDown(self):
        self.db.execute("DELETE FROM connections WHERE phone_a='330' OR phone_b='330'")
        self.db.execute("UPDATE connections SET status='revoked', requested_by='admin' WHERE phone_a='444' AND phone_b='777'")
        self.db.execute("DELETE FROM phones WHERE id='330'")
        self.db.execute("DELETE FROM families WHERE id='stranger'")
        self.db.execute("DELETE FROM sessions WHERE username='pwtest'")
        self.db.execute("DELETE FROM users WHERE username='pwtest'")
        self.db.commit()
        self.db.close()

    def _request(self, a, b):
        return self.server.request_connection(self.server.ConnectionReq(phone_a=a, phone_b=b), self.pat)

    def test_parent_cannot_request_an_unpaired_family(self):
        from fastapi import HTTPException
        for a, b in (("777", "330"), ("330", "777")):
            with self.assertRaises(HTTPException) as cm:
                self._request(a, b)
            self.assertEqual(cm.exception.status_code, 403)
        self.assertIsNone(clcore.get_connection(self.db, "777", "330"))

    def test_unknown_extension_looks_the_same_as_unpaired(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as cm:
            self._request("777", "999")
        self.assertEqual(cm.exception.status_code, 403)

    def test_parent_can_rerequest_inside_a_paired_family(self):
        # 444<->777 is a revoked row in the fixture: the families already know each other.
        self.assertEqual(self._request("777", "444"), {"ok": True})
        self.assertEqual(clcore.get_connection(self.db, "777", "444")["status"], "pending")

    def test_admin_can_still_request_anything(self):
        admin = {"username": "admin", "role": "admin", "family_id": "smith", "phones": []}
        self.assertEqual(self.server.request_connection(
            self.server.ConnectionReq(phone_a="111", phone_b="330"), admin), {"ok": True})

    def test_rate_limit_key_ignores_client_supplied_forwarded_for(self):
        ip = self.server._client_ip(_Req({"X-Forwarded-For": "6.6.6.6, 9.9.9.9", "X-Real-IP": "9.9.9.9"}))
        self.assertEqual(ip, "9.9.9.9")
        self.assertEqual(self.server._client_ip(_Req({"X-Forwarded-For": "6.6.6.6"})), "?")

    def test_password_change_floor_and_other_sessions_signed_out(self):
        from fastapi import HTTPException
        here = clcore.new_session(self.db, "pwtest")
        elsewhere = clcore.new_session(self.db, "pwtest")
        user = dict(self.db.execute("SELECT * FROM users WHERE username='pwtest'").fetchone())
        req = _Req({"Authorization": "Bearer " + here})
        PR = self.server.PasswordReq
        for bad in ("short", "x" * 73):
            with self.assertRaises(HTTPException) as cm:
                self.server.change_password(PR(current_password="old-password-1", new_password=bad), req, user)
            self.assertEqual(cm.exception.status_code, 400)
        with self.assertRaises(HTTPException):
            self.server.change_password(PR(current_password="wrong", new_password="new-password-2"), req, user)
        self.assertEqual(self.server.change_password(
            PR(current_password="old-password-1", new_password="new-password-2"), req, user), {"ok": True})
        self.assertIsNotNone(clcore.find_session(self.db, here))
        self.assertIsNone(clcore.find_session(self.db, elsewhere))
        row = self.db.execute("SELECT password_hash FROM users WHERE username='pwtest'").fetchone()
        self.assertTrue(clcore.verify_pw("new-password-2", row["password_hash"]))


def load_tests(loader, tests, pattern):
    return tests




class FriendlyMessagesAndQuietExceptions(unittest.TestCase):
    """Callers hear why a call did not go through, and a parent can let chosen callers ring
    a phone during its quiet hours."""

    def setUp(self):
        self.db = clcore.get_db()

    def tearDown(self):
        self.db.execute("DELETE FROM quiet_exceptions")
        self.db.commit()

    def test_refusals_say_why(self):
        ext = cldialplan.gen_extensions(self.db)
        self.assertIn("exten => 111-ok,3,Playback(curlyline-quiet-hours)", ext)   # quiet hours
        self.assertIn("Playback(curlyline-not-connected)", ext)                   # not connected
        self.assertIn("exten => 112,n,Playback(curlyline-do-not-disturb)", ext)   # snoozed
        self.assertIn("exten => i,1,Playback(ss-noservice)", ext)                 # no such number

    def test_marked_callers_skip_the_quiet_hours_check(self):
        gate777 = 'exten => 111,2,GotoIf($["${CHANNEL(endpoint)}" = "777"]?curlyline-gated,111-%s,1)'
        self.assertIn(gate777 % "ok", cldialplan.gen_extensions(self.db))
        self.db.execute("INSERT INTO quiet_exceptions VALUES ('111','777'), ('111','5555550000')")
        ext = cldialplan.gen_extensions(self.db)
        self.assertIn(gate777 % "ring", ext)
        # the approved outside caller, for the phone with quiet hours only
        self.assertIn('"${CLEXT}" = "111"]?curlyline-gated,111-ring,1)', ext)
        self.assertIn('"${CLEXT}" = "777"]?curlyline-gated,777-ok,1)', ext)
        # everyone else is still checked against the clock
        self.assertIn('exten => 111-ok,1,GotoIfTime(', ext)

    def test_a_mark_never_lets_in_someone_who_is_not_allowed_to_call(self):
        self.db.execute("INSERT INTO quiet_exceptions VALUES ('111','444'), ('111','5550001111')")
        ext = cldialplan.gen_extensions(self.db)
        self.assertNotIn('= "444"]?curlyline-gated,111-', ext)      # 444 is only pending
        self.assertNotIn("wl5550001111", ext)

    def test_api_only_accepts_callers_who_can_ring_the_phone(self):
        import server
        from fastapi import HTTPException
        old = server.apply_config
        server.apply_config = lambda *a, **k: None
        try:
            pat = {"username": "pat", "role": "parent", "family_id": "jones", "phones": []}
            admin = {"username": "admin", "role": "admin", "family_id": "smith", "phones": []}
            with self.assertRaises(HTTPException) as e:           # not pat's phone
                server.update_qh_through(server.QHThroughReq(phone_id="111", caller="777", on=True), pat)
            self.assertEqual(e.exception.status_code, 403)
            with self.assertRaises(HTTPException) as e:           # 444 is not connected to 777
                server.update_qh_through(server.QHThroughReq(phone_id="777", caller="444", on=True), pat)
            self.assertEqual(e.exception.status_code, 400)
            server.update_qh_through(server.QHThroughReq(phone_id="777", caller="111", on=True), pat)
            server.update_qh_through(server.QHThroughReq(phone_id="111", caller="5555550000", on=True), admin)
            rows = {r["phone_id"]: r for r in server.list_qh(admin)["quiet_hours"]}
            self.assertEqual({t["id"] for t in rows["777"]["through"] if t["on"]}, {"111"})
            self.assertEqual({t["id"] for t in rows["111"]["through"] if t["on"]}, {"5555550000"})
            # pat sees only the jones family's own outside callers on the list
            mine = {r["phone_id"]: r for r in server.list_qh(pat)["quiet_hours"]}
            self.assertEqual({t["name"] for t in mine["777"]["through"] if t["kind"] == "number"}, {"Mom"})
            server.update_qh_through(server.QHThroughReq(phone_id="777", caller="111", on=False), pat)
            self.assertFalse(self.db.execute("SELECT 1 FROM quiet_exceptions WHERE phone_id='777'").fetchone())
        finally:
            server.apply_config = old


class ReviewFixes(unittest.TestCase):
    """One test per confirmed finding from the December 2026 security and correctness review."""

    def setUp(self):
        self.db = clcore.get_db()

    def tearDown(self):
        for t in ("peers", "peer_connections", "peer_phones"):
            self.db.execute(f"DELETE FROM {t}")
        self.db.commit()

    def _peer(self, pid="o", pw_out="b-0123456789-0123456789"):
        self.db.execute("INSERT INTO peers (id, domain, name, status, sip_pass_in, sip_pass_out, api_key_in_hash, "
                        "api_key_out, created) VALUES (?,?,?,?,?,?,?,?,0)",
                        (pid, "other.example.org", "Other", "active", "a-0123456789-0123456789", pw_out, "h", "k"))

    def test_link_credentials_cannot_carry_config(self):
        import clpeer
        evil = "x" * 24 + "\n\n[zz]\ntype=endpoint\ncontext=curlyline-gated\n"
        self.assertFalse(clpeer.valid_cred(evil))
        self.assertFalse(clpeer.valid_cred("x" * 24 + "\n"))
        self.assertFalse(clpeer.valid_cred("short"))
        self.assertTrue(clpeer.valid_cred("A-b_0123456789abcdefghij"))
        # Even if one reached the database, the generator must not write it.
        self._peer(pw_out=evil)
        pj = cldialplan.gen_pjsip(self.db)
        self.assertNotIn("[zz]", pj)
        self.assertNotIn("curlyline-gated", pj)

    def test_removing_most_phones_on_purpose_is_not_rolled_back(self):
        import tempfile as _t, pathlib as _p
        d = _p.Path(_t.mkdtemp()); live, good = d / "pjsip.conf", d / "pjsip.last-good"
        live.write_text("NEW"); good.write_text("OLD")
        counts = iter([3, 1])                      # 3 loaded before, 1 after: a family left
        old = cldialplan.acmd
        cldialplan.acmd = lambda c: "ok"
        try:
            cldialplan._guarded_reload("pjsip", live, "pjsip reload", lambda: next(counts), good, expected=1)
            self.assertEqual(live.read_text(), "NEW")
            counts = iter([3, 0])                  # but loading nothing of an expected 3 still is
            cldialplan._guarded_reload("pjsip", live, "pjsip reload", lambda: next(counts), good, expected=3)
            self.assertEqual(live.read_text(), "OLD")
        finally:
            cldialplan.acmd = old

    def test_names_that_differ_only_in_punctuation(self):
        import clpeer
        self.assertEqual(clpeer.slug("a.b.org"), clpeer.slug("a-b.org"))     # why a clash must be refused, not replaced
        self.assertFalse(clpeer.valid_domain("evil.example.com\n"))
        self.assertIsNone(clpeer._EXT_RE.match("123\n"))

    def test_deleted_phone_takes_its_cross_server_approvals_with_it(self):
        import clpeer
        self._peer()
        self.db.execute("INSERT INTO peer_connections VALUES ('111','o','444','Far Kid','active','x',0)")
        self.db.execute("INSERT INTO peer_phones VALUES ('801','o','444','Far Kid',0)")
        clpeer.forget_phone(self.db, "111")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM peer_connections").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM peer_phones").fetchone()[0], 0)

    def test_linked_server_never_reaches_a_cell_forward_number(self):
        import clpeer
        self._peer()
        fwd = self.db.execute("SELECT ext FROM pstn_forward LIMIT 1").fetchone()[0]
        self.db.execute("INSERT INTO peer_connections VALUES (?,'o','444','Far Kid','active','x',0)", (fwd,))
        self.db.execute("INSERT INTO peer_phones VALUES ('801','o','444','Far Kid',0)")
        lines = clpeer.gen_peers_dialplan(self.db, {fwd: True})
        self.assertIn(f"exten => {fwd},1,Hangup(21)", lines)
        self.assertFalse([x for x in lines if f"{fwd}-ok" in x])

    def test_alias_numbers_are_not_reused_for_contacts_or_blocks(self):
        import clpstn
        self._peer()
        self.db.execute("INSERT INTO peer_phones VALUES ('800','o','444','Far Kid',0)")
        self.assertIn("800", clpstn.alias_exts(self.db))
        self.assertNotIn(clpstn.next_free_block(self.db), range(80, 90))

    def test_plus_one_numbers_outside_us_and_canada_are_refused(self):
        import clpstn
        from fastapi import HTTPException
        for bad in ("8765550123", "18095550123", "\u0662\u0662\u0662\u0662\u0662\u0662\u0662\u0662\u0662\u0662"):
            with self.assertRaises(HTTPException):
                clpstn.normalize_cell(bad)
        self.assertEqual(clpstn.normalize_cell("(616) 555-0125"), "+16165550125")
        for us in ("7875550123", "9395550123", "3405550123", "6715550123", "6705550123", "6845550123", "8085550123", "9075550123"):
            self.assertTrue(clpstn.normalize_cell(us).startswith("+1"))     # territories, Hawaii, Alaska: all US
            self.assertNotIn(us[:3], clpstn.NON_US_CA_AREA_CODES)
        self.assertIn("876", cldialplan.gen_extensions(self.db))      # and dial-9 screens them too

class AlertsAndFirstRun(unittest.TestCase):
    def test_alert_settings_validate_and_roundtrip(self):
        import clalert
        self.assertIsNotNone(clalert.validate({"push_url": "http://ntfy.sh/x"}))
        self.assertIsNotNone(clalert.validate({"email_to": "a@b.c"}))
        self.assertIsNone(clalert.validate({"push_url": "https://ntfy.sh/x"}))
        old = clalert.ALERTS_FILE
        clalert.ALERTS_FILE = pathlib.Path(tempfile.mkdtemp()) / "alerts.json"
        try:
            self.assertFalse(clalert.configured())
            self.assertEqual(clalert.send("s", "b"), [])
            clalert.save({"push_url": "https://ntfy.sh/x", "junk": "dropped"})
            self.assertTrue(clalert.configured())
            self.assertNotIn("junk", clalert.load())
            self.assertEqual(oct(clalert.ALERTS_FILE.stat().st_mode)[-3:], "600")
        finally:
            clalert.ALERTS_FILE = old

    def test_alert_failure_is_reported_not_raised(self):
        import clalert
        cfg = dict.fromkeys(clalert.FIELDS, "")
        cfg["push_url"] = "https://127.0.0.1:1/nothing-listens-here"
        res = clalert.send("s", "b", cfg)
        self.assertEqual([(r, ok) for r, ok, _ in res], [("notification", False)])

    def test_new_server_gets_a_random_fallback_box_password(self):
        import clcore
        old = clcore.PROVISION_CONFIG_PATH
        clcore.PROVISION_CONFIG_PATH = pathlib.Path(tempfile.mkdtemp()) / "provision-config.json"
        try:
            pw = clcore.load_provision_config()["default_admin_pw"]
            self.assertNotEqual(pw, clcore.PROVISION_DEFAULTS["default_admin_pw"])
            self.assertGreaterEqual(len(pw), 12)
            self.assertEqual(clcore.load_provision_config()["default_admin_pw"], pw)
        finally:
            clcore.PROVISION_CONFIG_PATH = old

if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
