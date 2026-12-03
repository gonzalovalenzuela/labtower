"""VPN Monitor: datos de la IP pública de un cliente (PTR, RDAP y GeoIP), su caché de 7 días y el endpoint que solo acepta IPs de clientes.
EN: VPN Monitor: public IP data of a client (PTR, RDAP and GeoIP), its 7-day cache and the endpoint that only accepts client IPs."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import support
from tests.support import NONE, READONLY

m = support.load("vpn-monitor/server.py")
ipl = m.iplookup
import auth  # support pone auth en el path / support puts auth on the path

PUB = "198.51.100.77"                              # tratada como pública en las pruebas / treated as public in the tests
BOOT = {"services": [[["198.0.0.0/8", "198.51.0.0/16"], ["https://rdap.lacnic.net/rdap/"]],
                     [["10.0.0.0/8"], ["http://insecure.example/"]]]}
RDAP = {"handle": "198.51.100.0/24", "name": "198.51.100.0 - 198.51.100.255", "startAddress": "198.51.100.0", "endAddress": "198.51.100.255",
        "cidr0_cidrs": [{"v4prefix": "198.51.100.0", "length": 24}],
        "entities": [{"roles": ["registrant"], "vcardArray": ["vcard", [["version", {}, "text", "4.0"], ["fn", {}, "text", "Example ISP S.A."],
                                                                         ["adr", {"cc": "CL"}, "text", ["", "", "", "", "", "", "Chile"]]]]},
                     {"roles": ["abuse"], "vcardArray": ["vcard", [["fn", {}, "text", "Someone"]]]}]}
GEO = {"ip": PUB, "success": True, "city": "Santiago", "region": "Santiago Metropolitan", "country": "Chile", "country_code": "CL",
       "connection": {"asn": 64500, "org": "Example ISP", "isp": "Example ISP S.A."}}

def fake_get(url, timeout=None):
    if url == ipl.RDAP_BOOT[4]: return BOOT
    if url.startswith("https://rdap.lacnic.net/rdap/ip/"): return RDAP
    if url.startswith(ipl.GEO_URL): return GEO
    raise OSError("unexpected " + url)

class Parse(unittest.TestCase):
    def test_public_only(self):
        for ip in ("10.1.2.3", "192.168.0.5", "100.64.1.1", "127.0.0.1", "169.254.1.1", "192.0.2.4", "::1", "fd00::1", "nope", ""):
            with self.subTest(ip=ip): self.assertFalse(ipl.is_public(ip))
        self.assertTrue(ipl.is_public("8.8.8.8"))

    def test_bootstrap_keeps_https_and_longest_prefix_wins(self):
        b = ipl.parse_boot(BOOT)
        self.assertEqual([c for c, _ in b], ["198.0.0.0/8", "198.51.0.0/16"])
        b.insert(0, ("198.51.100.0/24", ["https://rdap.arin.net/registry/"]))
        self.assertEqual(ipl.rdap_base(b, PUB), "https://rdap.arin.net/registry/")
        self.assertIsNone(ipl.rdap_base(b, "203.0.113.9"))

    def test_rdap_fields(self):
        r = ipl.parse_rdap(RDAP, "https://rdap.lacnic.net/rdap/")
        self.assertEqual(r, {"net": "198.51.100.0/24", "name": None, "owner": "Example ISP S.A.", "country": "CL", "rir": "LACNIC"})
        self.assertIsNone(ipl.parse_rdap({"errorCode": 404}))
        r2 = ipl.parse_rdap({"startAddress": "a", "endAddress": "b", "name": "NET-X", "country": "US"}, "https://rdap.arin.net/registry/")
        self.assertEqual((r2["net"], r2["name"], r2["owner"], r2["country"], r2["rir"]), ("a – b", "NET-X", None, "US", "ARIN"))

    def test_geo_fields(self):
        g = ipl.parse_geo(GEO)
        self.assertEqual((g["city"], g["cc"], g["isp"], g["asn"]), ("Santiago", "CL", "Example ISP S.A.", 64500))
        self.assertIsNone(ipl.parse_geo({"success": False, "message": "Reserved range"}))
        self.assertIsNone(ipl.parse_geo({**GEO, "connection": {"asn": True}})["asn"])

class Cache(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp(), "ipinfo.json")
        self.lk = ipl.Lookup(self.path, auth.read_json, auth.write_json)
        self.p = [mock.patch.object(ipl, "is_public", lambda ip: True), mock.patch.object(ipl, "_ptr", lambda ip, timeout=5: "host.example.net")]
        for p in self.p: p.start()
    def tearDown(self):
        for p in self.p: p.stop()

    def test_lookup_then_cached_for_a_week(self):
        calls = []
        def get(url, timeout=None): calls.append(url); return fake_get(url)
        with mock.patch.object(ipl, "_get_json", get):
            d = self.lk.get(PUB)
            self.assertEqual((d["ptr"], d["rdap"]["owner"], d["geo"]["city"]), ("host.example.net", "Example ISP S.A.", "Santiago"))
            n = len(calls); self.lk.get(PUB); self.assertEqual(len(calls), n)       # de la caché / from the cache
            self.assertEqual(oct(self.path.stat().st_mode & 0o777), "0o600")
        data = auth.read_json(self.path, {}, dict)
        data["ips"][PUB]["ts"] = time.time() - ipl.TTL - 5; auth.write_json(self.path, data)
        with mock.patch.object(ipl, "_get_json", get):
            self.lk.get(PUB); self.assertGreater(len(calls), n)                    # vencida: se consulta otra vez / expired: looked up again

    def test_incomplete_result_is_retried_sooner(self):
        def no_geo(url, timeout=None):
            if url.startswith(ipl.GEO_URL): raise OSError("down")
            return fake_get(url)
        with mock.patch.object(ipl, "_get_json", no_geo): self.assertIsNone(self.lk.get(PUB)["geo"])
        data = auth.read_json(self.path, {}, dict)
        data["ips"][PUB]["ts"] = time.time() - ipl.RETRY - 5; auth.write_json(self.path, data)
        with mock.patch.object(ipl, "_get_json", fake_get): self.assertEqual(self.lk.get(PUB)["geo"]["city"], "Santiago")

    def test_size_is_capped(self):
        with mock.patch.object(ipl, "MAX_IPS", 2), mock.patch.object(ipl, "_get_json", fake_get):
            for ip in ("198.51.100.1", "198.51.100.2", "198.51.100.3"): self.lk.get(ip)
        self.assertEqual(sorted(auth.read_json(self.path, {}, dict)["ips"]), ["198.51.100.2", "198.51.100.3"])

    def test_private_ip_refused(self):
        with mock.patch.object(ipl, "is_public", lambda ip: False), self.assertRaises(ValueError): self.lk.get("10.0.0.1")

class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = support.Server(m.H)
        cls.ro, cls.none = (support.make_user(u, p) for u, p in (("iro", READONLY), ("inone", NONE)))
    @classmethod
    def tearDownClass(cls): cls.srv.close(); m._cache.clear()

    def test_only_ips_of_current_clients(self):
        m._cache.clear(); c = m.Cache("v1"); c.update({"ts": 1, "clients": [{"key": "a", "ip": "8.8.4.4", "online": True}], "online": 1, "total": 1})
        m._cache["v1"] = c
        res = {"ip": "8.8.4.4", "ptr": "dns.example", "rdap": None, "geo": None, "ts": 1}
        with mock.patch.object(m._ipl, "get", lambda ip: res):
            self.assertEqual(self.srv.call("GET", "/api/ipinfo?ip=8.8.4.4")[0], 401)
            self.assertEqual(self.srv.call("GET", "/api/ipinfo?ip=8.8.4.4", token=self.none)[0], 401)
            st, j = self.srv.call("GET", "/api/ipinfo?ip=8.8.4.4", token=self.ro); self.assertEqual((st, j["ptr"]), (200, "dns.example"))
            self.assertEqual(self.srv.call("GET", "/api/ipinfo?ip=1.1.1.1", token=self.ro)[0], 404)      # no es de un cliente / not a client's
            self.assertEqual(self.srv.call("GET", "/api/ipinfo?ip=192.168.0.5", token=self.ro)[0], 400)  # privada / private

class Wiring(unittest.TestCase):
    ROOT = Path(__file__).resolve().parents[1]
    def test_table_marks_public_ips_and_card_reads_them(self):
        js = (self.ROOT / "vpn-monitor/static/app.js").read_text()
        self.assertIn('data-pubip="${esc(c.ip)}"', js)
        card = (self.ROOT / "vpn-monitor/static/ipcard.js").read_text()
        self.assertIn("api/ipinfo?ip=", card)
        self.assertNotIn(".innerHTML", card)

if __name__ == "__main__":
    unittest.main()
