"""VPN Monitor: fuente Pritunl (API firmada con HMAC, certificado fijado por su huella, usuarios conectados y desconectados).
EN: VPN Monitor: Pritunl source (HMAC-signed API, certificate pinned by its fingerprint, online and offline users)."""
import base64
import hashlib
import hmac
import json
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from tests import support
from tests.support import READONLY

m = support.load("vpn-monitor/server.py")
pt = m.pritunl

TOKEN, SECRET = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6", "S3cr3tS3cr3tS3cr3tS3cr3tS3cr3tAB"
FP = "ab" * 32
ORG = {"id": "5f0c1e2d3b4a59687766554433221100", "name": "Casa"}
USERS = [
    {"id": "u1", "name": "ana", "type": "client", "disabled": False, "last_active": 1700000000,
     "servers": [{"id": "c1", "name": "srv", "status": True, "device_name": "laptop", "platform": "mac",
                  "real_address": "198.51.100.7", "virt_address": "10.8.0.2", "connected_since": 1700000100},
                 {"id": "s2", "name": "srv2", "status": False}]},
    {"id": "u2", "name": "beto", "type": "client", "disabled": True, "last_active": 1690000000,
     "servers": [{"id": "s1", "name": "srv", "status": False, "real_address": None, "virt_address": "10.8.0.3"}]},
    {"id": "u3", "name": "link-srv", "type": "server", "servers": []},
]

def base(**kw):
    return {"type": "pritunl", "name": "pt", "host": "192.0.2.40", "api_token": TOKEN, "api_secret": SECRET, "fingerprint": FP, **kw}

class Validate(unittest.TestCase):
    def test_requires_token_secret_and_confirmed_fingerprint(self):
        c = m.validate(base())
        self.assertEqual((c["port"], c["fingerprint"], c["timeout"]), (443, FP, 10))
        for bad in (base(api_token=""), base(api_secret="x y"), base(fingerprint=""), base(fingerprint="zz"), base(host="-x"), base(port=0)):
            with self.subTest(bad=bad), self.assertRaises(ValueError): m.validate(bad)

    def test_edit_keeps_secrets_and_pin_unless_the_host_moves(self):
        cur = m.validate(base()); cur["id"] = "x"
        c = m.validate({"name": "pt2", "api_token": "", "api_secret": ""}, cur)
        self.assertEqual((c["api_token"], c["api_secret"], c["fingerprint"], c["name"]), (TOKEN, SECRET, FP, "pt2"))
        with self.assertRaises(ValueError): m.validate({"host": "192.0.2.41"}, cur)            # host nuevo: huella nueva / new host: new fingerprint
        self.assertEqual(m.validate({"host": "192.0.2.41", "fingerprint": "CD:" * 31 + "CD"}, cur)["fingerprint"], "cd" * 32)
        self.assertEqual(m.validate({"fingerprint": "ef" * 32}, cur)["fingerprint"], "ef" * 32)  # certificado nuevo aceptado / new certificate accepted

    def test_public_hides_secrets_and_fingerprint(self):
        p = m.public(m.validate(base()))
        self.assertNotIn(TOKEN, json.dumps(p)); self.assertNotIn(SECRET, json.dumps(p)); self.assertNotIn(FP, json.dumps(p))
        self.assertTrue(p["has_api_token"] and p["has_api_secret"] and p["pinned"])

class Parse(unittest.TestCase):
    def test_signature_matches_pritunl(self):
        h = pt.auth_headers(TOKEN, SECRET, "get", "/organization", ts=1700000000, nonce="0123456789abcdef")
        want = base64.b64encode(hmac.new(SECRET.encode(), f"{TOKEN}&1700000000&0123456789abcdef&GET&/organization".encode(), hashlib.sha256).digest()).decode()
        self.assertEqual((h["Auth-Token"], h["Auth-Timestamp"], h["Auth-Signature"]), (TOKEN, "1700000000", want))
        self.assertGreaterEqual(len(pt.auth_headers(TOKEN, SECRET, "GET", "/x")["Auth-Nonce"]), 8)

    def test_users_online_offline_and_links_skipped(self):
        rows = pt.parse_users(ORG, USERS)
        self.assertEqual([(r["name"], r["online"]) for r in rows], [("ana", True), ("beto", False)])
        a, b = rows
        self.assertEqual((a["user"], a["device"], a["os"], a["ip"], a["virtual"], a["since"], a["key"]),
                         ("Casa", "laptop", "mac", "198.51.100.7", "10.8.0.2", 1700000100, "u1:c1"))
        self.assertEqual((b["disabled"], b["last"], b["ip"], b["virtual"], b["key"]), (True, 1690000000, None, None, "u2"))
        self.assertEqual(pt._ip("198.51.100.7:1194"), "198.51.100.7")
        self.assertEqual(pt.parse_users(ORG, {"error": 1}), [])

    def test_fingerprint_format(self):
        self.assertEqual(pt.fp_norm(pt.fp_fmt(FP)), FP)
        self.assertEqual(pt.fp_norm("ab:cd"), "")

# Servidor Pritunl de prueba con HTTPS (certificado autofirmado) que comprueba la firma igual que Pritunl.
# EN: Test Pritunl server over HTTPS (self-signed certificate) that checks the signature the way Pritunl does.
@unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
class Live(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        d = Path(tempfile.mkdtemp())
        cls.crt, key = d / "c.pem", d / "k.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=pritunl.test",
                        "-keyout", str(key), "-out", str(cls.crt)], check=True, capture_output=True, timeout=60)
        cls.fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cls.crt.read_text())).hexdigest()
        cls.seen = []
        seen = cls.seen
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                hd = self.headers
                msg = "&".join((hd.get("Auth-Token", ""), hd.get("Auth-Timestamp", ""), hd.get("Auth-Nonce", ""), "GET", self.path))
                good = base64.b64encode(hmac.new(SECRET.encode(), msg.encode(), hashlib.sha256).digest()).decode()
                seen.append(self.path)
                if hd.get("Auth-Token") != TOKEN or not hmac.compare_digest(hd.get("Auth-Signature", ""), good) or abs(int(hd.get("Auth-Timestamp", "0")) - time.time()) > 45:
                    self.send_response(401); self.send_header("Content-Length", "0"); self.end_headers(); return
                body = json.dumps([ORG] if self.path == "/organization" else USERS if self.path == "/user/" + ORG["id"] else {}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body)))
                self.end_headers(); self.wfile.write(body)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain(cls.crt, key)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        cls.srv.handle_error = lambda *a: None       # fetch_fingerprint cierra sin hablar HTTP / closes without speaking HTTP
        cls.srv.socket = ctx.wrap_socket(cls.srv.socket, server_side=True)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
    @classmethod
    def tearDownClass(cls): cls.srv.shutdown(); cls.srv.server_close()

    def cfg(self, **kw):
        return {"host": "127.0.0.1", "port": self.port, "api_token": TOKEN, "api_secret": SECRET, "fingerprint": self.fp, "timeout": 5, **kw}

    def test_fingerprint_then_signed_read(self):
        self.assertEqual(pt.fetch_fingerprint("127.0.0.1", self.port), self.fp)
        rows = pt.fetch(self.cfg())
        self.assertEqual([(r["name"], r["online"]) for r in rows], [("ana", True), ("beto", False)])

    def test_wrong_pin_sends_nothing(self):
        n = len(self.seen)
        with self.assertRaisesRegex(pt.PritunlError, "certificate changed"): pt.fetch(self.cfg(fingerprint=FP))
        self.assertEqual(len(self.seen), n)

    def test_bad_secret_is_explained(self):
        with self.assertRaisesRegex(pt.PritunlError, "unauthorized"): pt.fetch(self.cfg(api_secret="WrongWrongWrong1"))

    def test_collect_has_no_traffic_totals(self):
        s = m.collect({**self.cfg(), "type": "pritunl"})
        self.assertEqual((s["online"], s["total"], s["rx"], s["tx"]), (1, 2, None, None))

class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = support.Server(m.H)
        cls.ro = support.make_user("pro", READONLY)
    @classmethod
    def tearDownClass(cls): cls.srv.close()

    def test_fingerprint_endpoint_is_admin_only(self):
        self.assertEqual(self.srv.call("POST", "/api/fingerprint", {"host": "192.0.2.40", "port": 443}, token=self.ro)[0], 403)

    def test_fingerprint_endpoint_refuses_this_machine(self):
        adm = support.make_user("padm", {"vpn": "admin"})
        with mock.patch.object(m.auth, "valid_target", support.real_valid_target):          # la función real, sin el relajo de las pruebas / the real function
            self.assertEqual(self.srv.call("POST", "/api/fingerprint", {"host": "127.0.0.1", "port": 443}, token=adm)[0], 400)
        with mock.patch.object(pt, "fetch_fingerprint", lambda h, p: FP):
            st, j = self.srv.call("POST", "/api/fingerprint", {"host": "192.0.2.40", "port": 443}, token=adm)
        self.assertEqual((st, j["ok"], j["fingerprint"]), (200, True, pt.fp_fmt(FP)))

class Wiring(unittest.TestCase):
    ROOT = Path(__file__).resolve().parents[1]
    def test_ui_knows_pritunl(self):
        html = (self.ROOT / "vpn-monitor/static/index.html").read_text()
        js = (self.ROOT / "vpn-monitor/static/app.js").read_text()
        self.assertIn('<option value="pritunl">', html)
        for k in ("api/fingerprint", "fpConfirm", "fpReset", "api_secret"): self.assertIn(k, js)
        self.assertIn("pritunl:'Pritunl'", (self.ROOT / "overview/static/app.js").read_text())

if __name__ == "__main__":
    unittest.main()
