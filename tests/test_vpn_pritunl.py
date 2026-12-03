"""VPN Monitor: fuente Pritunl leída por SSH con una consulta fija de solo lectura a su MongoDB (mongosh).
EN: VPN Monitor: Pritunl source read over SSH with one fixed read-only query to its MongoDB (mongosh)."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import support

m = support.load("vpn-monitor/server.py")
pt = m.pritunl

OUT = json.dumps({"users": [
    {"id": "u1", "name": "ana", "org": "Casa", "disabled": False, "last": 1700000000},
    {"id": "u2", "name": "beto", "org": "Casa", "disabled": True, "last": None}],
    "clients": [{"id": "c1", "user": "u1", "device": "laptop", "os": "mac", "ip": "198.51.100.7", "virt": "10.8.0.2/24", "since": 1700000100},
                {"id": "c9", "user": "gone", "device": None, "os": None, "ip": None, "virt": None, "since": None}]})

def base(**kw):
    return {"type": "pritunl", "name": "pt", "host": "192.0.2.40", "ssh_user": "vpnread", **kw}

class Validate(unittest.TestCase):
    def test_defaults_and_uri_rules(self):
        c = m.validate(base())
        self.assertEqual((c["port"], c["mongo_uri"], c["use_sudo"]), (22, pt.DEFAULT_URI, False))
        self.assertEqual(m.validate(base(mongo_uri="mongodb://db.example.lan:27018/pritunl2"))["mongo_uri"], "mongodb://db.example.lan:27018/pritunl2")
        for bad in ("mongodb://user:pass@localhost/pritunl", "mongodb://localhost/pritunl;id", "mongodb://localhost/x y", "http://localhost/pritunl",
                    "mongodb://localhost/pritunl'", "mongodb://localhost/pritunl?authSource=admin"):
            with self.subTest(uri=bad), self.assertRaises(ValueError): m.validate(base(mongo_uri=bad))

    def test_sudo_never_applies(self):
        self.assertFalse(m.validate(base(use_sudo=True))["use_sudo"])

class Command(unittest.TestCase):
    def test_fixed_and_fits_authorized_keys(self):
        cmd = pt.command(pt.DEFAULT_URI)
        self.assertTrue(cmd.startswith("mongosh --quiet mongodb://localhost:27017/pritunl --eval '") and cmd.endswith("'"))
        self.assertEqual(cmd.count("'"), 2)                       # solo las que encierran la consulta / only those around the query
        self.assertNotIn('"', cmd)                                # cabe en command="…" / fits in command="…"
        self.assertNotIn("\\", cmd)
        for secret in ("private_key", "otp_secret", "pin", "certificate", "sync_secret"): self.assertNotIn(secret, cmd)
        with self.assertRaises(ValueError): pt.command("mongodb://x/y;rm")
        self.assertEqual(pt.TEMPLATE.replace("{uri}", pt.DEFAULT_URI), cmd)

    def test_collect_runs_only_that_command(self):
        cfg = m.validate(base())
        with mock.patch.object(m, "ssh_run", return_value="Warning: something\n" + OUT) as run:
            s = m.collect(cfg)
        self.assertEqual(run.call_args[0][1], pt.command(pt.DEFAULT_URI))
        self.assertEqual((s["online"], s["total"], s["rx"], s["tx"]), (1, 2, None, None))

    # La consulta pasa por «sh -c» como en sshd y se ejecuta con Node sobre una base falsa: comprueba las comillas y la lógica.
    # EN: The query goes through "sh -c" as with sshd and runs with Node on a fake database: checks quoting and logic.
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_query_runs_through_the_shell(self):
        d = Path(tempfile.mkdtemp())
        fake = d / "mongosh"
        fake.write_text('#!/bin/sh\n[ "$1" = "--quiet" ] && [ "$3" = "--eval" ] || exit 9\nprintf "%s" "$4" > "$(dirname "$0")/q.js"\n')
        fake.chmod(0o700)
        subprocess.run(["sh", "-c", pt.command(pt.DEFAULT_URI)], env={"PATH": f"{d}:/usr/bin:/bin"}, check=True, timeout=20)
        prelude = """
class Oid{constructor(h){this.h=h}toString(){return this.h}}
const cur=a=>({forEach:f=>a.forEach(f),limit:()=>({toArray:()=>a})});
const D={organizations:[{_id:new Oid('o1'),name:'Casa'}],
 users:[{_id:new Oid('u1'),name:'ana',org_id:new Oid('o1'),disabled:false,last_active:new Date(1700000000000),private_key:'NO'},
        {_id:new Oid('u2'),name:'beto',org_id:new Oid('o1'),disabled:true}],
 clients:[{_id:new Oid('c1'),user_id:new Oid('u1'),device_name:'laptop',platform:'mac',real_address:'198.51.100.7',virt_address:'10.8.0.2/24',connected_since:1700000100}]};
const db={organizations:{find:()=>cur(D.organizations)},users:{find:(q)=>cur(D.users.filter(u=>q.type==='client'))},clients:{find:()=>cur(D.clients)}};
const print=s=>process.stdout.write(s+'\\n');
"""
        r = subprocess.run(["node", "-e", prelude + (d / "q.js").read_text()], capture_output=True, text=True, timeout=20, check=True)
        self.assertNotIn("NO", r.stdout)
        rows = pt.parse(r.stdout)
        self.assertEqual([(x["name"], x["online"], x["user"]) for x in rows], [("ana", True, "Casa"), ("beto", False, "Casa")])
        self.assertEqual((rows[0]["virtual"], rows[0]["since"], rows[0]["last"]), ("10.8.0.2", 1700000100, 1700000000))

class Parse(unittest.TestCase):
    def test_rows(self):
        a, b = pt.parse(OUT)
        self.assertEqual((a["name"], a["user"], a["device"], a["os"], a["ip"], a["virtual"], a["since"], a["key"], a["online"]),
                         ("ana", "Casa", "laptop", "mac", "198.51.100.7", "10.8.0.2", 1700000100, "u1:c1", True))
        self.assertEqual((b["name"], b["online"], b["disabled"], b["ip"], b["key"]), ("beto", False, True, None, "u2"))
        self.assertEqual(pt._ip("198.51.100.7:1194"), "198.51.100.7")

    def test_bad_output_is_explained(self):
        for bad in ("", "MongoServerError: auth failed", '{"users": 1}', "{broken"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "mongosh"): pt.parse(bad)

class Wiring(unittest.TestCase):
    ROOT = Path(__file__).resolve().parents[1]
    def test_ui_knows_pritunl(self):
        html = (self.ROOT / "vpn-monitor/static/index.html").read_text()
        js = (self.ROOT / "vpn-monitor/static/app.js").read_text()
        self.assertIn('<option value="pritunl">', html); self.assertIn('id="f-mongo-uri"', html)
        for k in ("mongo_uri", "pritunl_cmd", "hint_pritunl"): self.assertIn(k, js)
        self.assertNotIn("api/fingerprint", js)
        self.assertIn("pritunl:'Pritunl'", (self.ROOT / "overview/static/app.js").read_text())

if __name__ == "__main__":
    unittest.main()
