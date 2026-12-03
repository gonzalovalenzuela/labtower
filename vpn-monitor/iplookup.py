"""
VPN Monitor — datos de la IP pública de un cliente: nombre inverso (PTR), red y titular (RDAP del registro regional) y ubicación aproximada
(GeoIP de ipwho.is). Solo se consultan IPs públicas, y cada resultado se guarda una semana en disco.
EN: VPN Monitor — data of a client's public IP: reverse name (PTR), network and registrant (RDAP of the regional registry) and approximate
    location (GeoIP from ipwho.is). Only public IPs are looked up, and each result is kept on disk for a week.
"""
import ipaddress
import json
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request

RDAP_BOOT = {4: "https://data.iana.org/rdap/ipv4.json", 6: "https://data.iana.org/rdap/ipv6.json"}
GEO_URL   = "https://ipwho.is/"
UA        = "LabTower-VPN"
TTL       = 7 * 86400        # resultado completo / complete result
RETRY     = 3600             # resultado incompleto (falló RDAP o GeoIP): se reintenta antes / incomplete result: retried sooner
BOOT_TTL  = 7 * 86400
MAX_IPS   = 500              # IPs guardadas en disco / IPs kept on disk
MAX_BODY  = 1 << 20
TIMEOUT   = 8
RIRS      = {"lacnic": "LACNIC", "arin": "ARIN", "ripe": "RIPE NCC", "apnic": "APNIC", "afrinic": "AFRINIC"}

def is_public(ip) -> bool:
    """True solo para direcciones globales (ni privadas, ni CGNAT, ni loopback, ni documentación). / EN: True only for global addresses."""
    try: return ipaddress.ip_address(str(ip)).is_global
    except ValueError: return False

def _s(x, n=120):
    return str(x).strip()[:n] if x not in (None, "") else None

# ─── Lectura de respuestas (funciones puras) / Parsing answers (pure functions) ──────────────────
def parse_boot(doc) -> list:
    """Bootstrap de la IANA → [(red, [urls https])]. / EN: IANA bootstrap → [(network, [https urls])]."""
    out = []
    for svc in (doc or {}).get("services") or []:
        if not (isinstance(svc, list) and len(svc) == 2): continue
        urls = [u for u in svc[1] if isinstance(u, str) and u.startswith("https://")]
        for cidr in svc[0]:
            try: out.append((str(ipaddress.ip_network(cidr, strict=False)), urls))
            except (TypeError, ValueError): continue
    return [x for x in out if x[1]]

def rdap_base(boot: list, ip: str):
    """URL base del registro que tiene la IP (el prefijo más largo). / EN: Base URL of the registry holding the IP (longest prefix)."""
    a, best = ipaddress.ip_address(ip), None
    for cidr, urls in boot:
        n = ipaddress.ip_network(cidr)
        if n.version == a.version and a in n and (best is None or n.prefixlen > best[0].prefixlen): best = (n, urls)
    return best[1][0] if best else None

def _vcard(ent, key):
    for v in ((ent.get("vcardArray") or [None, []])[1] or []):
        if isinstance(v, list) and len(v) >= 4 and v[0] == key: return v
    return None

def _country_of(ent):
    adr = _vcard(ent, "adr")
    if adr:
        cc = (adr[1] or {}).get("cc") if isinstance(adr[1], dict) else None
        if cc: return _s(cc, 2)
        if isinstance(adr[3], list) and adr[3]: return _s(adr[3][-1], 40)
    return None

def parse_rdap(doc, base=None):
    """Red, nombre, titular y país de una respuesta RDAP de IP. / EN: Network, name, registrant and country of an IP RDAP answer."""
    if not isinstance(doc, dict) or not (doc.get("startAddress") or doc.get("handle")): return None
    cidrs = []
    for c in doc.get("cidr0_cidrs") or []:
        if isinstance(c, dict) and (c.get("v4prefix") or c.get("v6prefix")) and c.get("length") is not None:
            cidrs.append(f"{c.get('v4prefix') or c.get('v6prefix')}/{c['length']}")
    net = ", ".join(cidrs[:3]) or (f"{doc['startAddress']} – {doc['endAddress']}" if doc.get("startAddress") and doc.get("endAddress") else None)
    owner, cc = None, _s(doc.get("country"), 2)
    for e in doc.get("entities") or []:
        if isinstance(e, dict) and "registrant" in (e.get("roles") or []):
            fn = _vcard(e, "fn")
            owner = _s(fn[3]) if fn else _s(e.get("handle"))
            cc = cc or _country_of(e)
            break
    host = urllib.parse.urlparse(base or "").hostname or ""
    rir = next((v for k, v in RIRS.items() if k in host), None)
    name = _s(doc.get("name"), 80)
    if name and (name == net or (doc.get("startAddress") and str(doc["startAddress"]) in name)): name = None   # LACNIC repite el rango / repeats the range
    return {"net": _s(net, 160), "name": name, "owner": owner, "country": cc, "rir": rir}

def parse_geo(doc):
    """Respuesta de ipwho.is → ciudad, región, país, proveedor y ASN. / EN: ipwho.is answer → city, region, country, provider and ASN."""
    if not isinstance(doc, dict) or doc.get("success") is False: return None
    con = doc.get("connection") if isinstance(doc.get("connection"), dict) else {}
    asn = con.get("asn")
    return {"city": _s(doc.get("city"), 80), "region": _s(doc.get("region"), 80), "country": _s(doc.get("country"), 60),
            "cc": _s(doc.get("country_code"), 2), "isp": _s(con.get("isp")), "org": _s(con.get("org")),
            "asn": int(asn) if isinstance(asn, int) and not isinstance(asn, bool) and asn > 0 else None}

# ─── Consultas / Lookups ───────────────────────────────────────────────────────
def _get_json(url, timeout=TIMEOUT):
    if not url.startswith("https://"): raise ValueError("not HTTPS")
    req = urllib.request.Request(url, headers={"Accept": "application/rdap+json, application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as r:   # nosec B310 - https only, checked above
        if not r.geturl().startswith("https://"): raise ValueError("redirected away from HTTPS")
        raw = r.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY: raise ValueError("answer too large")
    return json.loads(raw)

def _ptr(ip, timeout=5):
    """Nombre inverso con un tope de tiempo (gethostbyaddr no tiene timeout propio). / EN: Reverse name with a time cap."""
    box = {}
    def run():
        try: box["n"] = socket.gethostbyaddr(ip)[0]
        except (OSError, UnicodeError): box["n"] = None
    t = threading.Thread(target=run, daemon=True, name="ptr"); t.start(); t.join(timeout)
    n = box.get("n")
    return _s(n.rstrip("."), 253) if n and n != ip else None

class Lookup:
    """Caché en disco de los datos de cada IP pública (una consulta a la vez por IP). / EN: On-disk cache of each public IP's data."""
    def __init__(self, path, read_json, write_json, log=None):
        self.path, self._read, self._write, self.log = path, read_json, write_json, log
        self._lock, self._busy = threading.Lock(), {}

    def _load(self):
        d = self._read(self.path, {}, dict)
        return d if isinstance(d.get("ips"), dict) else {"ips": {}, "boot": d.get("boot") or {}}

    def _boot(self, data, ver):
        b = (data.get("boot") or {}).get(str(ver)) or {}
        if b.get("ts", 0) > time.time() - BOOT_TTL and b.get("map"): return b["map"]
        try: m = parse_boot(_get_json(RDAP_BOOT[ver]))
        except (OSError, ValueError) as e:
            if self.log: self.log.info(f"RDAP bootstrap: {e}")
            return b.get("map") or []
        data.setdefault("boot", {})[str(ver)] = {"ts": int(time.time()), "map": m}
        return m

    def _fetch(self, ip, boot):
        out = {"ip": ip, "ptr": None, "rdap": None, "geo": None}
        def rd():
            base = rdap_base(boot, ip)
            if base:
                try: out["rdap"] = parse_rdap(_get_json(base.rstrip("/") + "/ip/" + ip), base)
                except (OSError, ValueError) as e:
                    if self.log: self.log.info(f"RDAP {ip}: {e}")
        def geo():
            try: out["geo"] = parse_geo(_get_json(GEO_URL + urllib.parse.quote(ip)))
            except (OSError, ValueError) as e:
                if self.log: self.log.info(f"GeoIP {ip}: {e}")
        ts = [threading.Thread(target=f, daemon=True, name="iplookup") for f in (rd, geo)]
        for t in ts: t.start()
        out["ptr"] = _ptr(ip)
        for t in ts: t.join(TIMEOUT + 4)
        out["ts"] = int(time.time())
        return out

    def get(self, ip):
        """Datos de la IP: de la caché si siguen vigentes, si no se consultan. / EN: IP data: from the cache if still fresh, otherwise looked up."""
        ip = str(ipaddress.ip_address(ip))
        if not is_public(ip): raise ValueError("Not a public IP")
        with self._lock:
            e = self._load()["ips"].get(ip)
            if e and e.get("ts", 0) > time.time() - (TTL if e.get("rdap") and e.get("geo") else RETRY): return e
            ev = self._busy.get(ip)
            mine = ev is None
            if mine: ev = self._busy[ip] = threading.Event()
        if not mine:                                   # otra petición ya la está consultando / another request is already looking it up
            ev.wait(TIMEOUT * 2 + 6)
            with self._lock: return self._load()["ips"].get(ip) or {"ip": ip, "ptr": None, "rdap": None, "geo": None}
        try:
            with self._lock: data = self._load()
            boot = self._boot(data, ipaddress.ip_address(ip).version)
            res = self._fetch(ip, boot)
            with self._lock:
                cur = self._load()
                cur["boot"] = data.get("boot") or cur.get("boot") or {}
                if res["rdap"] or res["geo"] or res["ptr"]: cur["ips"][ip] = res
                if len(cur["ips"]) > MAX_IPS:
                    for k in sorted(cur["ips"], key=lambda k: cur["ips"][k].get("ts", 0))[:len(cur["ips"]) - MAX_IPS]: cur["ips"].pop(k)
                self._write(self.path, cur)
            return res
        finally:
            with self._lock: self._busy.pop(ip, None)
            ev.set()
