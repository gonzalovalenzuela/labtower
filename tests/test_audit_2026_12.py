"""Auditoría de diciembre de 2026: MAC compartidas, reglas sin datos, aviso de PBS, plazo de las redirecciones y socket de DoH.
EN: December 2026 audit: shared MACs, rules without data, PBS alert, redirect deadline and DoH socket."""
import socket
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

from tests import support

net = support.load("net-monitor/server.py"); hw = net.hw
ov = support.load("overview/server.py")
pve = support.load("proxmox-monitor/server.py"); pbs = pve.pbs
upt = support.load("uptime-monitor/server.py")
dns = support.load("dns-monitor/server.py"); dnsq = dns.dnsq
ROOT = Path(__file__).resolve().parent.parent
MAC = "aa:bb:cc:dd:ee:01"
K = hw._mac(MAC)                     # forma guardada / stored form

def host(mac, alias="", online=True, **kw):
    return {"mac": mac, "alias": alias, "online": online, **kw}

class SharedMac(unittest.TestCase):
    def test_mac_on_two_online_ips_keeps_aliases_per_ip(self):
        hosts = {"192.0.2.10": host(MAC, "Ana"), "192.0.2.11": host(MAC, "Beto")}
        prof = {}
        self.assertEqual(hw.shared_macs(hosts), {K})
        self.assertFalse(hw.set_profile(prof, hosts["192.0.2.10"], hosts))
        self.assertFalse(hw.sync_profiles(hosts, prof))
        self.assertEqual((hosts["192.0.2.10"]["alias"], hosts["192.0.2.11"]["alias"]), ("Ana", "Beto"))
        self.assertEqual(prof, {})

    def test_existing_profile_is_not_spread_to_a_shared_mac(self):
        hosts = {"192.0.2.10": host(MAC, "Ana"), "192.0.2.11": host(MAC, "Beto")}
        hw.sync_profiles(hosts, {K: {"alias": "Viejo", "group": ""}})
        self.assertEqual((hosts["192.0.2.10"]["alias"], hosts["192.0.2.11"]["alias"]), ("Ana", "Beto"))

    def test_device_that_moved_still_follows_its_mac(self):
        hosts = {"192.0.2.10": host(MAC, "", online=True), "192.0.2.11": host(MAC, "Ana", online=False, last_seen=1)}
        prof = {K: {"alias": "Ana", "group": ""}}
        hw.sync_profiles(hosts, prof)
        self.assertEqual((hosts["192.0.2.10"]["alias"], hosts["192.0.2.11"]["alias"]), ("Ana", ""))

class DeleteDropsProfile(unittest.TestCase):
    def test_drop_profile(self):
        prof = {K: {"alias": "Ana", "group": ""}}
        self.assertFalse(hw.drop_profile(prof, {"192.0.2.11": host(MAC)}, MAC))     # another IP still has it
        self.assertTrue(hw.drop_profile(prof, {}, MAC)); self.assertEqual(prof, {})
        self.assertFalse(hw.drop_profile(prof, {}, None))

    def test_delete_handler_uses_it(self):
        src = (ROOT / "net-monitor/server.py").read_text()
        blk = src[src.index('elif path == "/api/hosts/delete"'):][:900]
        self.assertIn("hw.drop_profile(mac_profiles(), hosts, old.get(\"mac\"))", blk)
        self.assertNotIn("prof = mac_profiles().get(hw._mac(result.get(\"mac\")))", src)   # the scan no longer applies it per result

class RuleWithoutData(unittest.TestCase):
    R: ClassVar[list] = [{"m": "ups_load", "o": ">", "v": 80, "lv": "warn", "on": True}]
    def test_closes_after_three_rounds_without_readings(self):
        st, hi, other = {}, [("ups_load", "ups1", 90.0)], [("nas_temp", "nas1", 40.0)]
        for _ in range(ov.RULE_HITS): ev = ov.rules_tick(self.R, hi, state=st)
        self.assertEqual([e[1] for e in ev], ["rule_on"])
        self.assertEqual(ov.rules_tick(self.R, other, state=st), []); self.assertEqual(ov.rules_tick(self.R, other, state=st), [])
        ev = ov.rules_tick(self.R, other, state=st)
        self.assertEqual([(e[0], e[1], e[2]["w"]) for e in ev], [("info", "rule_nodata", "ups1")])
        self.assertEqual(ov.rules_tick(self.R, other, state=st), [])                       # only once

    def test_reading_back_resets_the_count_and_failed_query_closes_nothing(self):
        st, hi = {}, [("ups_load", "ups1", 90.0)]
        for _ in range(ov.RULE_HITS): ov.rules_tick(self.R, hi, state=st)
        pi_only = [("pi_temp", "", 50.0)]                                                  # the module readings failed to arrive
        for _ in range(ov.RULE_HITS + 2): self.assertEqual(ov.rules_tick(self.R, pi_only, state=st), [])
        self.assertEqual(ov.rules_tick(self.R, hi, state=st), [])                          # still on, no repeat

    def test_texts_exist(self):
        js = (ROOT / "overview/static/app.js").read_text()
        self.assertEqual(js.count("rule_nodata:'"), 2)

class PbsNewestOnly(unittest.TestCase):
    def test_old_failure_with_newest_ok_raises_nothing(self):
        g = [{"store": "s", "ns": "", "type": "vm", "id": "101", "failed": 1, "verify": "ok"}]
        self.assertEqual(pbs.alerts([], [], g), [])
        g[0]["verify"] = "failed"
        self.assertEqual([a["type"] for a in pbs.alerts([], [], g)], ["pbs_verify"])

class RedirectDeadline(unittest.TestCase):
    def test_hops_share_one_deadline(self):
        clock = [100.0]
        def once(url, m, want, to):
            got.append(to); clock[0] += 4
            return 302, "/next", b"", None
        got = []
        m = {"url": "https://example.com/", "follow": True, "timeout": 10}
        with mock.patch.object(upt, "_http_once", once), mock.patch.object(upt.time, "monotonic", lambda: clock[0]), \
             self.assertRaisesRegex(upt.CheckError, "timed out"):
            upt.check_http(m)
        self.assertEqual(got, [10.0, 6.0, 2.0])

class DohSocket(unittest.TestCase):
    def test_raw_socket_closed_when_tls_fails(self):
        raw = mock.MagicMock(spec=socket.socket)
        c = dnsq._PinnedHTTPS("192.0.2.53", "dns.example", 443, 1)
        ctx = mock.MagicMock(); ctx.wrap_socket.side_effect = OSError("handshake")
        c._context = ctx
        with mock.patch.object(dnsq.socket, "create_connection", return_value=raw), self.assertRaises(OSError): c.connect()
        raw.close.assert_called_once()

if __name__ == "__main__":
    unittest.main()
