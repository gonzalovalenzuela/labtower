"""Proxmox Monitor: Proxmox Backup Server. Lectura de estado, datastores, trabajos y grupos; avisos y eventos; rutas de alta, edición,
pausa y borrado; la tarjeta del Resumen y la métrica de las reglas.
EN: Proxmox Monitor: Proxmox Backup Server. Reading status, datastores, jobs and groups; alerts and events; add, edit, pause and delete
routes; the Overview card and the rules metric."""
import unittest
from pathlib import Path
from unittest import mock

from tests import support
from tests.support import ADMIN, READONLY

m = support.load("proxmox-monitor/server.py")
pbs = m.pbs
ROOT = Path(__file__).resolve().parents[1]
FP = "ab" * 32
BASE = {"id": "p1", "name": "Backups", "host": "192.0.2.40", "port": 8007, "user": "mon@pbs", "token_name": "lt",
        "token_value": "11111111-2222-3333-4444-555555555555", "verify_ssl": False, "fingerprint": FP}

DS = [{"store": "main", "total": 1000, "used": 850, "avail": 150, "estimated-full-date": 1900000000,
       "gc-status": {"index-data-bytes": 3000, "disk-bytes": 1000}},
      {"store": "off", "total": 1000, "used": 100, "avail": 900, "estimated-full-date": 0}]
JOBS = {"gc": [{"store": "main", "last-run-state": "OK", "last-run-endtime": 1700000000, "next-run": 1700086400, "schedule": "daily"}],
        "verify": [{"id": "v-main", "store": "main", "last-run-state": "verification failed - 2 errors", "last-run-endtime": 1700000500}],
        "prune": [{"id": "p-main", "store": "main", "last-run-state": "WARNINGS: 1"}],
        "sync": None}
SNAPS = [{"store": "main", "ns": "", "items": [
    {"backup-type": "vm", "backup-id": "101", "backup-time": 100, "size": 50, "verification": {"state": "ok"}},
    {"backup-type": "vm", "backup-id": "101", "backup-time": 200, "size": 60, "verification": {"state": "failed"}},
    {"backup-type": "ct", "backup-id": "9", "backup-time": 150, "size": 10},
    {"backup-type": "vm", "backup-id": "", "backup-time": 150}]},
    {"store": "main", "ns": "lab", "items": [{"backup-type": "host", "backup-id": "nas", "backup-time": 300, "verification": {"state": "ok"}}]}]


class Parse(unittest.TestCase):
    def test_datastores(self):
        d = pbs.parse_datastores(DS + [{"total": 5}, "x"])
        self.assertEqual([x["store"] for x in d], ["main", "off"])
        self.assertEqual((d[0]["pct"], d[0]["dedup"], d[0]["full"]), (85.0, 3.0, 1900000000))
        self.assertEqual((d[1]["dedup"], d[1]["full"]), (None, None))

    def test_status(self):
        st = pbs.parse_status({"cpu": 0.123, "memory": {"used": 2, "total": 8}, "root": {"used": 1, "total": 4}, "uptime": 99,
                               "loadavg": [0.5, "0.4", None, 9], "kversion": "Linux 6.8"}, {"version": "3.4", "release": "1"}, [1, 2, 3])
        self.assertEqual((st["cpu"], st["mem"], st["root"], st["uptime"], st["version"], st["updates"]), (12.3, 25.0, 25.0, 99, "3.4-1", 3))
        self.assertEqual(st["load"], [0.5, 0.4, None])
        self.assertIsNone(pbs.parse_status(None)["updates"])

    def test_jobs_and_states(self):
        j = pbs.parse_jobs(JOBS)
        self.assertEqual([(x["kind"], x["id"], x["state"]) for x in j],
                         [("gc", "main", "ok"), ("verify", "v-main", "fail"), ("prune", "p-main", "warn")])
        self.assertIsNone(pbs.run_state(None)); self.assertIsNone(pbs.run_state(""))

    def test_groups(self):
        g = pbs.parse_groups(SNAPS)
        self.assertEqual([(x["type"], x["id"], x["ns"]) for x in g], [("ct", "9", ""), ("vm", "101", ""), ("host", "nas", "lab")])
        vm = g[1]
        self.assertEqual((vm["count"], vm["last"], vm["size"], vm["verify"], vm["failed"]), (2, 200, 60, "failed", 1))
        self.assertIsNone(g[0]["verify"])

    def test_alerts(self):
        al = pbs.alerts(pbs.parse_datastores(DS), pbs.parse_jobs(JOBS), pbs.parse_groups(SNAPS))
        self.assertEqual(sorted(a["type"] for a in al), ["pbs_full", "pbs_job", "pbs_verify"])
        full = next(a for a in al if a["type"] == "pbs_full")
        self.assertEqual((full["lv"], full["name"], full["value"]), ("warn", "main", 85))
        self.assertEqual(pbs.alerts([{"store": "x", "pct": 95}], [], [])[0]["lv"], "crit")
        self.assertEqual(pbs.alerts([], [{"kind": "gc", "id": "a", "state": "fail", "disabled": True}], []), [])


class Client(unittest.TestCase):
    def test_token_header(self):
        c = m.PBSClient("192.0.2.40", 8007, "mon@pbs", "lt", "secret")
        self.assertEqual(c.headers["Authorization"], "PBSAPIToken=mon@pbs!lt:secret")
        self.assertIs(m._client_for(BASE, None, m.PBSClient).__class__, m.PBSClient)
        a = m._client_for(BASE, None, m.PBSClient)
        self.assertIs(m._client_for(BASE, a, m.PBSClient), a)
        self.assertIsNot(m._client_for(BASE, a), a)                      # a PVE client is never reused for a PBS


class FakePBS:
    def __init__(self, fail=None): self.fail, self.calls = fail or set(), []
    def get(self, path):
        self.calls.append(path)
        if any(path.startswith(f) for f in self.fail): raise m.PVEHTTPError(403, "Forbidden")
        if path == "/version": return {"data": {"version": "3.4", "release": "1"}}
        if path == "/status/datastore-usage": return {"data": DS}
        if path == "/nodes/localhost/status": return {"data": {"cpu": 0.1, "memory": {"used": 1, "total": 4}}}
        if path == "/nodes/localhost/apt/update": return {"data": []}
        if path.startswith("/admin/datastore/main/namespace"): return {"data": [{"ns": ""}, {"ns": "lab"}]}
        if path.startswith("/admin/datastore/off/namespace"): raise m.PVEHTTPError(400, "no ns")
        if path == "/admin/datastore/main/snapshots": return {"data": SNAPS[0]["items"]}
        if path == "/admin/datastore/main/snapshots?ns=lab": return {"data": SNAPS[1]["items"]}
        if path.startswith("/admin/datastore/"): return {"data": []}
        kind = path.rsplit("/", 1)[1]
        return {"data": JOBS.get(kind) or []}


class Round(unittest.TestCase):
    def test_full_round(self):
        st, c = {}, FakePBS()
        with mock.patch.object(m.auth, "metrics_report") as mr:
            m._pbs_round(BASE, c, st)
        self.assertEqual([d["store"] for d in st["datastores"]], ["main", "off"])
        self.assertEqual(len(st["groups"]), 3)
        self.assertEqual(st["errors"], {})                            # no namespaces on "off" is not an error
        self.assertIn("/admin/datastore/off/snapshots", c.calls)
        self.assertEqual(mr.call_args[0][2][0], ("pve_pbs", "Backups/main", 85.0))
        n = len(c.calls)
        m._pbs_round(BASE, c, st)                                       # groups and updates are not read again so soon
        self.assertFalse(any("snapshots" in x or "apt" in x for x in c.calls[n:]))

    def test_permissions_are_noted(self):
        st = {}
        m._pbs_round(BASE, FakePBS(fail={"/nodes/", "/admin/verify", "/admin/datastore/"}), st)
        self.assertEqual(st["errors"].get("status"), "perm")
        self.assertEqual(st["errors"].get("job_verify"), "perm")
        self.assertEqual(st["errors"].get("groups"), "perm")
        self.assertEqual(st["groups"], [])

    def test_connection_failure_raises(self):
        with self.assertRaises(m.PVEHTTPError):
            m._pbs_round(BASE, FakePBS(fail={"/status/datastore-usage"}), {})

    def test_events(self):
        cur = {**BASE, "id": "ev1"}
        with mock.patch.object(m.auth, "record_event") as rec, mock.patch.object(m.auth, "state_changed", side_effect=[("up", "down"), ("down", "up"), None, None]):
            m._pbs_events(cur, {}, False)
            m._pbs_events(cur, {"alerts": [{"type": "pbs_full", "lv": "warn", "name": "main", "value": 85}]}, True)   # first: only remembered
            m._pbs_events(cur, {"alerts": [{"type": "pbs_full", "lv": "warn", "name": "main", "value": 85},
                                           {"type": "pbs_job", "lv": "crit", "id": "verify:v", "kind": "verify", "name": "v", "err": "x"}]}, True)
        codes = [c.args[3] for c in rec.call_args_list]
        self.assertEqual(codes, ["pbs_down", "pbs_up", "pbs_job"])
        self.assertEqual(rec.call_args_list[-1].kwargs, {"c": "Backups", "kind": "verify", "name": "v", "err": "x"})


class Routes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        m.DATA_DIR.mkdir(parents=True, exist_ok=True)
        cls.admin, cls.ro = support.make_user("pbsadm", ADMIN), support.make_user("pbsro", READONLY)
        cls.srv = support.Server(m.H)
        cls.p = mock.patch.object(m, "pbs_ensure"); cls.p.start()
    @classmethod
    def tearDownClass(cls): cls.p.stop(); cls.srv.close(); m.save_pbs([])
    def setUp(self): m.save_pbs([dict(BASE)]); m._pbs.pop("p1", None)

    def test_add_needs_admin_fingerprint_and_no_duplicate(self):
        c = self.srv.call
        body = {**BASE, "host": "192.0.2.41"}; body.pop("id")
        self.assertEqual(c("POST", "/api/pbs", body, token=self.ro)[0], 403)
        self.assertEqual(c("POST", "/api/pbs", {**body, "fingerprint": None}, token=self.admin)[0], 400)
        self.assertEqual(c("POST", "/api/pbs", {**body, "host": "192.0.2.40"}, token=self.admin)[0], 409)
        s, j = c("POST", "/api/pbs", {**body, "port": None}, token=self.admin)
        self.assertEqual(s, 400)
        b2 = dict(body); b2.pop("port")
        s, j = c("POST", "/api/pbs", b2, token=self.admin)
        self.assertEqual(s, 201, j); self.assertNotIn("token_value", j["cluster"])
        new = next(x for x in m.load_pbs() if x["host"] == "192.0.2.41")
        self.assertEqual((new["port"], new["fingerprint"]), (8007, FP))
        self.assertFalse(any(x.get("host") == "192.0.2.41" for x in m.load_clusters()))         # it does not land in clusters.json

    def test_list_hides_token_and_groups(self):
        m._pbs["p1"] = {"ts": 1, "datastores": [], "groups": [{"failed": 1}, {"failed": 0}], "updates": [1], "alerts": [{"type": "pbs_verify"}]}
        s, j = self.srv.call("GET", "/api/clusters", token=self.ro)
        self.assertEqual(s, 200)
        p = j["pbs"][0]
        self.assertNotIn("token_value", p); self.assertNotIn("groups", p["snap"]); self.assertNotIn("updates", p["snap"])
        self.assertEqual((p["kind"], p["pinned"], p["groups_n"], p["groups_failed"], len(p["alerts"])), ("pbs", True, 2, 1, 1))
        s, g = self.srv.call("GET", "/api/pbs/p1/groups", token=self.ro)
        self.assertEqual((s, len(g["groups"])), (200, 2))
        self.assertEqual(self.srv.call("GET", "/api/pbs/zz/groups", token=self.ro)[0], 404)

    def test_edit_pause_delete(self):
        c = self.srv.call
        s, _ = c("POST", "/api/pbs/p1", {**BASE, "name": "Renamed", "token_value": ""}, token=self.admin)
        self.assertEqual(s, 200)
        self.assertEqual((m.load_pbs()[0]["name"], m.load_pbs()[0]["token_value"]), ("Renamed", BASE["token_value"]))
        self.assertEqual(c("POST", "/api/pbs/p1", {**BASE, "host": "192.0.2.50", "fingerprint": None, "token_value": ""}, token=self.admin)[0], 400)
        m._pbs["p1"] = {"ts": 1, "alerts": [{"type": "pbs_full"}]}
        s, j = c("POST", "/api/pbs/p1/pause", {"paused": True}, token=self.admin)
        self.assertEqual((s, j["cluster"]["paused"]), (200, True))
        p = c("GET", "/api/clusters", token=self.ro)[1]["pbs"][0]
        self.assertEqual((p["paused"], p["snap"], p["alerts"]), (True, {}, []))
        self.assertEqual(c("DELETE", "/api/pbs/p1", token=self.ro)[0], 403)
        self.assertEqual(c("DELETE", "/api/pbs/p1", token=self.admin)[0], 200)
        self.assertEqual(m.load_pbs(), [])

    def test_connection_test(self):
        seen = {}
        class Fake:
            def __init__(self, host, port, user, tname, tval, fingerprint=None): seen.update(tval=tval, port=port)
            def get(self, path): return {"data": {"version": "3.4"}} if path == "/version" else {"data": [1, 2]}
            def close(self): seen["closed"] = True
        with mock.patch.object(m, "PBSClient", Fake):
            s, j = self.srv.call("POST", "/api/test", {**BASE, "kind": "pbs", "token_value": "", "id": "p1", "fingerprint": FP}, token=self.admin)
        self.assertEqual((s, j, seen["tval"], seen.get("closed")), (200, {"ok": True, "version": "3.4", "datastores": 2}, BASE["token_value"], True))


class Wiring(unittest.TestCase):
    def test_backups_and_rules(self):
        for f in ("scripts/teleporter.sh", "debian/preinst", "debian/prerm"):
            self.assertIn("proxmox-monitor/pbs.json", (ROOT / f).read_text(), f)
        self.assertIn("*pbs.json", (ROOT / "scripts/teleporter.sh").read_text())
        ov = support.load("overview/server.py")
        self.assertIn("pve_pbs", ov.RULE_METRICS)
        self.assertEqual(ov.rule_module("pve_pbs"), "pve")
        self.assertIn("pve_pbs:", (ROOT / "overview/static/rules.js").read_text())

    def test_texts(self):
        ov = (ROOT / "overview/static/app.js").read_text()
        for k in ("issue_pbs", "pa_pbs_full", "pa_pbs_job", "pa_pbs_verify", "pbs_down", "pbs_up", "pbs_full", "pbs_job", "pbs_verify"):
            self.assertEqual(ov.count("," + k + ":"), 2, k)                                          # en y es / en and es


if __name__ == "__main__":
    unittest.main()
