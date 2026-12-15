#!/usr/bin/env python3
"""
Net Monitor — Escaneo de red sin nmap + mapeo de host con mac address + evaluacion de sistema operativo y tipo de dispositivo.
Detección: TTL + puertos Python puro + HTTP banner + mDNS

EN: Network scan without nmap + host-to-MAC mapping + operating system and device type assessment.
Detection: TTL + pure-Python ports + HTTP banner + mDNS
"""
# Net Monitor (puerto 8083): descubre los equipos de la LAN SIN nmap, usando solo Python y utilidades básicas.
#
# Cómo identifica cada equipo: ping (da el TTL, que sugiere el sistema operativo), escaneo de puertos TCP,
# banner HTTP, DNS inverso, MAC (tabla ARP, Pi-hole o SNMP de un switch/router) y fabricante por OUI.
# Con esas pistas, identify() puntúa el tipo de dispositivo (router, NAS, cámara, teléfono…) y el SO.
#
# Flujo: un escaneo recorre todas las IP de la red con un pool de hilos → guarda hosts.json → la página lo lee.
# Los escaneos se repiten solos cada SCAN_INTERVAL segundos (o solo a mano si es 0).
#
# Estructura: configuración · sondeos (ping, puertos, banner) · Pi-hole · SNMP · base OUI de fabricantes ·
# reglas de identificación · escáner · salud · manejador HTTP.
# EN: Net Monitor (port 8083): discovers LAN devices WITHOUT nmap, using only Python and basic utilities.
#
#     How it identifies each device: ping (gives the TTL, which hints at the operating system), TCP port scan,
#     HTTP banner, reverse DNS, MAC (ARP table, Pi-hole or SNMP from a switch/router) and vendor from OUI.
#     With those clues, identify() scores the device type (router, NAS, camera, phone…) and the OS.
#
#     Flow: a scan walks every IP of the network with a thread pool → saves hosts.json → the page reads it.
#     Scans repeat by themselves every SCAN_INTERVAL seconds (or only by hand if it is 0).
#
#     Structure: configuration · probes (ping, ports, banner) · Pi-hole · SNMP · OUI vendor database ·
#     identification rules · scanner · health · HTTP handler.
# permite «X | None» en Python 3.9 / allows «X | None» on Python 3.9
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Cola de conexiones pendientes más grande que la de fábrica (5), para no rechazar ráfagas.
# EN: Larger pending-connection queue than the default (5), so bursts are not rejected.
ThreadingHTTPServer.request_queue_size = 128      # default is 5: a burst of simultaneous connections got reset
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import parse_qs, urlparse

try:
    from urllib.request import Request, urlopen
except ImportError:
    pass

# Módulo compartido de autenticación (carpeta hermana /auth).
# EN: Shared authentication module (sibling folder /auth).
sys.path.insert(0, str(Path(__file__).parent.parent / "auth"))
import auth

sys.path.insert(0, str(Path(__file__).parent))
import aps as apmod  # AP Monitor: puntos de acceso Wi-Fi / Wi-Fi access points
import hostwatch as hw
import switches as swmod  # Switch Monitor: drivers, sondeo, historial / drivers, polling, history

# Solo loopback; el acceso desde la red pasa por nginx. hosts.json: equipos descubiertos. config.json: ajustes (SNMP, Pi-hole, intervalo).
# EN: Loopback only; network access goes through nginx. hosts.json: discovered devices. config.json: settings (SNMP, Pi-hole, interval).
HOST          = "127.0.0.1"
PORT          = 8083
STATIC_DIR    = Path(__file__).parent / "static"
# Los datos viven en /var/lib/labtower/net-monitor (el código de /opt es de solo lectura para el servicio).
# EN: The data lives in /var/lib/labtower/net-monitor (the code in /opt is read-only for the service).
DATA_DIR      = auth.module_dir("net-monitor")      # solo la ruta; la carpeta se crea al arrancar (auth.prepare_module en main)
LEGACY_FILES = ("hosts.json", "config.json")
DATA_FILE     = DATA_DIR / "hosts.json"
MACS_FILE     = DATA_DIR / "macs.json"       # alias, group, type and OS edited by hand, per MAC (see hostwatch.sync_profiles)
CONF_FILE     = DATA_DIR / "config.json"

# Candado de config.json. Regla: cargar → modificar → guardar dentro de este candado.
# EN: Lock of config.json. Rule: load → modify → save inside this lock.
_cfg_lock = threading.RLock()     # hold around load_config() → modify → save_config()

# Lee config.json (diccionario vacío si no existe o está dañado).
# EN: Read config.json (empty dictionary if missing or damaged).
def load_config() -> dict:
    return auth.read_json(CONF_FILE, {}, dict)

# Guarda config.json de forma atómica.
# EN: Save config.json atomically.
def save_config(cfg: dict):
    # config.json holds the SNMP community and Pi-hole password: private to the service
    with _cfg_lock:
        auth.write_json(CONF_FILE, cfg)
# Parámetros del escáner; todos se pueden cambiar con variables de entorno. NETWORK es la red a recorrer, SCAN_PORTS los puertos que se sondean por equipo, PORT_TIMEOUT cuánto se espera por puerto y MAX_WORKERS cuántos equipos se escanean a la vez.
# EN: Scanner parameters; all can be changed with environment variables. NETWORK is the network to walk, SCAN_PORTS the ports probed per device, PORT_TIMEOUT how long to wait per port and MAX_WORKERS how many devices are scanned at once.
# Red a escanear por defecto: la /24 de la IP de esta máquina (sin enviar nada: connect() en UDP solo elige la interfaz).
# EN: Default network to scan: the /24 of this machine's IP (nothing is sent: a UDP connect() only picks the interface).
def _default_network():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return str(ipaddress.ip_network(s.getsockname()[0] + "/24", strict=False))
    except (OSError, ValueError):
        return "192.0.2.0/24"
NETWORK       = os.environ.get("SCAN_NETWORK",   _default_network())
SCAN_PORTS    = os.environ.get("SCAN_PORTS",     "21,22,23,25,53,80,111,135,139,443,445,548,554,873,902,1883,2049,3074,3260,3306,3389,3493,5000,5001,5060,5061,5357,5432,5555,5900,6379,7547,8001,8002,8006,8008,8009,8080,8291,8443,9100,9295,27017,62078")
SCAN_INTERVAL = int(os.environ.get("SCAN_INTERVAL", "3600"))
PORT_TIMEOUT  = float(os.environ.get("PORT_TIMEOUT", "0.5"))
MAX_WORKERS   = int(os.environ.get("MAX_WORKERS", "30"))
# Vigilancia de equipos críticos: segundos entre sondeos (0 la desactiva) y días de historial de latencia.
# EN: Watch of critical devices: seconds between probes (0 disables it) and days of latency history.
WATCH_EVERY   = float(os.environ.get("NET_WATCH_EVERY", "30"))
WATCH_MAX     = 40
LAT_KEEP      = auth.keep_days("NET_LATENCY_KEEP_DAYS", 30) * 86400

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("net")

# Pi-hole v6 API
# Pi-hole (API v6) como fuente de nombres, MAC y fabricante. Opcional: sin contraseña no se usa. La caché se refresca cada 30 min.
# EN: Pi-hole (API v6) as a source of names, MACs and vendors. Optional: it is not used without a password. The cache is refreshed every 30 min.
PIHOLE_HOSTS  = os.environ.get("PIHOLE_HOSTS",  "")
PIHOLE_PASS   = os.environ.get("PIHOLE_PASS",   "")
_pihole_cache: dict = {}   # { ip: {hostname, vendor, mac} }
_pihole_lock  = threading.Lock()
_pihole_ts    = 0          # timestamp of last successful fetch
_pihole_diag: dict = {}    # what the last refresh got from each Pi-hole endpoint (shown in the panel so a missing name can be traced)

# Nombre del servicio típico de cada puerto, para mostrarlo en la página.
# EN: Typical service name for each port, to show on the page.
PORT_NAMES = {
    21:"FTP", 22:"SSH", 23:"Telnet", 25:"SMTP", 53:"DNS",
    80:"HTTP", 139:"NetBIOS", 443:"HTTPS", 445:"SMB",
    554:"RTSP", 1883:"MQTT", 3306:"MySQL", 3389:"RDP",
    5432:"PostgreSQL", 5900:"VNC", 6379:"Redis",
    8080:"HTTP-Alt", 8443:"HTTPS-Alt", 27017:"MongoDB", 62078:"iTunes",
    111:"RPC", 135:"MSRPC", 548:"AFP", 873:"rsync", 2049:"NFS", 3260:"iSCSI",
    5000:"DSM/HTTP", 5001:"DSM/HTTPS", 5357:"WSDD", 5555:"ADB", 7547:"TR-069",
    8001:"Tizen", 8002:"Tizen-TLS", 8008:"Cast", 8009:"Cast", 8291:"Winbox", 9100:"Print",
    902:"VMware", 3074:"Xbox Live", 3493:"NUT", 5060:"SIP", 5061:"SIP-TLS", 8006:"Proxmox", 9295:"PS Remote Play"
}

# Grupos de sistema operativo que la página ofrece para filtrar y editar.
# EN: OS groups the page offers for filtering and editing.
OS_GROUPS = ["Windows", "Linux", "macOS", "iOS", "IoT", "Android", "BSD", "Desconocido"]

# ─── Ping con TTL ─────────────────────────────────────────────────────────────
# Un ping con tiempo límite: devuelve (responde, TTL, latencia en ms). Se usa el comando del sistema porque enviar ICMP directo requiere root.
# EN: One ping with a timeout: returns (alive, TTL, latency in ms). The system command is used because sending ICMP directly requires root.
def ping_ttl(ip: str) -> tuple[bool, int, float]:
    """Retorna (alive, ttl, latency_ms). TTL=0, latency=0 si no responde."""
    try:
        r = subprocess.run(
            ["ping", "-c1", "-W1", str(ip)],
            capture_output=True, text=True, timeout=3, check=False
        )
        if r.returncode != 0:
            return False, 0, 0.0
        # Extraer TTL
        m_ttl = re.search(r"ttl=(\d+)", r.stdout, re.IGNORECASE)
        ttl = int(m_ttl.group(1)) if m_ttl else 0
        # Extraer tiempo en ms
        m_t = re.search(r"time[=<]([\d.]+)\s*ms", r.stdout, re.IGNORECASE)
        latency = float(m_t.group(1)) if m_t else 0.0
        return True, ttl, round(latency, 2)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False, 0, 0.0

# ─── Port scan (Python puro) ──────────────────────────────────────────────────
# ¿Acepta conexiones TCP el puerto? (conexión completa, sin paquetes especiales).
# EN: Does the port accept TCP connections? (full connection, no special packets).
def check_port(ip: str, port: int) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=PORT_TIMEOUT):
            return True
    except (OSError, ValueError, OverflowError):
        return False

# Sondea la lista de puertos en paralelo y devuelve los abiertos, ordenados.
# EN: Probe the list of ports in parallel and return the open ones, sorted.
def scan_ports(ip: str, ports: list[int]) -> list[int]:
    """Escanea lista de puertos en paralelo, retorna los abiertos."""
    open_ports = []
    with ThreadPoolExecutor(max_workers=min(len(ports), 20)) as ex:
        futures = {ex.submit(check_port, ip, p): p for p in ports}
        for f in as_completed(futures):
            if f.result():
                open_ports.append(futures[f])
    return sorted(open_ports)

# ─── HTTP banner ──────────────────────────────────────────────────────────────
# Pide solo las cabeceras (HEAD) y devuelve el valor de «Server:», que a menudo delata el producto (nginx, Synology…).
# EN: Ask for the headers only (HEAD) and return the "Server:" value, which often reveals the product (nginx, Synology…).
def http_banner(ip: str, port: int = 80) -> str:
    try:
        with socket.create_connection((ip, port), timeout=2) as s:
            s.sendall(b"HEAD / HTTP/1.0\r\nHost: " + ip.encode() + b"\r\n\r\n")
            banner = s.recv(1024).decode(errors="replace")
        server = re.search(r"Server:\s*(.+)", banner, re.IGNORECASE)
        return server.group(1).strip()[:80] if server else ""
    except (OSError, ValueError, OverflowError):
        return ""

# ─── Pi-hole v6 API ───────────────────────────────────────────────────────────
# Llamada a la API de Pi-hole. Pi-hole usa un certificado propio en la LAN, así que no se valida contra una CA: se FIJA su huella la primera vez que
# se conecta (TOFU) y si después cambia, la conexión se rechaza y la contraseña no se envía. Guardar de nuevo la configuración de Pi-hole borra
# las huellas fijadas (se vuelven a aprender en la siguiente conexión).
# EN: Call to the Pi-hole API. Pi-hole uses its own certificate on the LAN, so it is not validated against a CA: its fingerprint is PINNED the
#     first time it connects (TOFU) and if it later changes the connection is refused and the password is not sent. Saving the Pi-hole
#     configuration again clears the pinned fingerprints (they are learned again on the next connection).
# Vigencia (notBefore, notAfter) de un certificado DER, en epoch; None si no se puede leer.
# EN: Validity window (notBefore, notAfter) of a DER certificate as epoch; None if it can't be read.
def _cert_validity(der: bytes):
    import calendar
    try:
        r = subprocess.run(["openssl", "x509", "-inform", "DER", "-noout", "-startdate", "-enddate"],
                           input=der, capture_output=True, timeout=5, check=False)
        v = dict(l.split("=", 1) for l in r.stdout.decode().splitlines() if "=" in l)
        f = lambda t: calendar.timegm(time.strptime(" ".join(t.split()), "%b %d %H:%M:%S %Y GMT"))
        return f(v["notBefore"]), f(v["notAfter"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return None

# Un certificado fijado que ya VENCIÓ puede reemplazarse solo por uno vigente (renovación normal de Pi-hole); si el fijado sigue vigente, un cambio es sospechoso y se rechaza.
# EN: A pinned certificate that has already EXPIRED may be replaced by a currently valid one (normal Pi-hole renewal); if the pinned one is still valid, a change is suspicious and refused.
def _may_repin(old_exp, new_validity, now=None, same_id=False) -> bool:
    now = int(now if now is not None else time.time())
    valid_now = bool(new_validity) and new_validity[0] <= now <= new_validity[1]
    if not valid_now:
        return False
    return bool(same_id) or (bool(old_exp) and old_exp < now)

# Identidad del certificado (sujeto + emisor). Pi-hole puede regenerar su certificado autofirmado (reinicio, actualización, contenedor sin volumen): el
# nuevo trae el mismo sujeto y emisor. Un certificado con otra identidad sigue rechazado.
# EN: Certificate identity (subject + issuer). Pi-hole can regenerate its self-signed certificate (restart, update, container without a volume): the
#     new one carries the same subject and issuer. A certificate with another identity is still refused.
def _cert_ident(der: bytes) -> str:
    try:
        r = subprocess.run(["openssl", "x509", "-inform", "DER", "-noout", "-subject", "-issuer"],
                           input=der, capture_output=True, timeout=5, check=False)
        t = " | ".join(" ".join(l.split()) for l in r.stdout.decode().splitlines() if "=" in l)
        return t[:300]
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""

PIHOLE_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,251}[A-Za-z0-9])?(?::[0-9]{1,5})?$")
def _pihole_request(host: str, path: str, method: str = "GET",
                    data: bytes | None = None, sid: str | None = None) -> dict:
    import hashlib
    import http.client
    if not PIHOLE_HOST_RE.match(host or ""):
        raise ValueError("invalid Pi-hole host")
    name, _, port = host.partition(":")
    if not auth.valid_target(name):
        raise ValueError("invalid Pi-hole host (this machine and link-local addresses are not allowed)")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode    = ssl.CERT_NONE
    headers = {"Content-Type": "application/json"}
    if sid:
        headers["X-FTL-SID"] = sid
    conn = http.client.HTTPSConnection(name, int(port or 443), timeout=5, context=ctx)
    try:
        conn.connect()
        fp = hashlib.sha256(conn.sock.getpeercert(True)).hexdigest()
        with _cfg_lock:
            cfg = load_config()
            pins = cfg.setdefault("pihole_pins", {}); exps = cfg.setdefault("pihole_pin_exp", {}); ids = cfg.setdefault("pihole_pin_id", {})
            der = conn.sock.getpeercert(True)
            if pins.get(host) is None:
                pins[host] = fp; v = _cert_validity(der); exps[host] = v[1] if v else 0; ids[host] = _cert_ident(der); save_config(cfg)
                log.info(f"Pi-hole {host}: certificate fingerprint pinned ({fp[:16]}…)")
            elif pins[host] != fp:
                v = _cert_validity(der); ident = _cert_ident(der)
                same = bool(ident) and ident == ids.get(host)
                if _may_repin(exps.get(host), v, same_id=same):
                    why = "the same subject and issuer" if same else "the pinned one had expired"
                    pins[host] = fp; exps[host] = v[1]; ids[host] = ident; save_config(cfg)
                    log.warning(f"Pi-hole {host}: the certificate was regenerated ({why}); pinned the new one ({fp[:16]}…)")
                    auth.record_event("net", "warn", f"Pi-hole {host}: certificate changed ({why}) and was re-pinned", "pihole_repin", host=host)
                else:
                    raise RuntimeError(f"Pi-hole {host}: the certificate changed to a different identity and the pinned one is still valid (nothing was sent). Press Save in Pi-hole settings to accept the new certificate")
            elif host not in ids:                                  # pin from an older version: learn its identity while it still matches
                ids[host] = _cert_ident(der); save_config(cfg)
        conn.request(method, path, body=data, headers=headers)
        r = conn.getresponse()
        raw = r.read()
        if r.status >= 400:
            raise RuntimeError(f"HTTP {r.status}")
        return json.loads(raw.decode())
    finally:
        conn.close()

# Abre sesión en Pi-hole y devuelve el identificador de sesión (o None).
# EN: Log in to Pi-hole and return the session id (or None).
_pihole_last_err: dict = {}
def _pihole_login(host: str, password: str) -> str | None:
    try:
        d = _pihole_request(host, "/api/auth", "POST",
                            json.dumps({"password": password}).encode())
        sid = d.get("session", {}).get("sid")
        if sid:
            log.info(f"Pi-hole login OK: {host}")
            _pihole_last_err.pop(host, None)                          # the old error no longer applies
        else:
            _pihole_last_err[host] = "login failed: Pi-hole did not return a session"
        return sid
    except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
        log.warning(f"Pi-hole login error {host}: {e}")
        _pihole_last_err[host] = str(e)[:200]
        return None

# Cierra la sesión de Pi-hole para no dejar sesiones colgadas.
# EN: Close the Pi-hole session so none are left hanging.
def _pihole_logout(host: str, sid: str):
    try:
        _pihole_request(host, "/api/auth", "DELETE", sid=sid)
    except Exception:  # noqa: BLE001, S110 - limpieza al terminar; un fallo no cambia el resultado / EN: cleanup; a failure does not change the result
        pass

# MAC válida con formato aa:bb:cc:dd:ee:ff.
# EN: Valid MAC in aa:bb:cc:dd:ee:ff format.
MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")

# Nombres que el administrador definió en Pi-hole: «Local DNS» (líneas «IP nombre [alias…]») y concesiones DHCP. Ganan sobre el nombre que Pi-hole
# dedujo por DNS inverso, porque alguien los escribió a propósito.
# EN: Names the administrator defined in Pi-hole: "Local DNS" (lines "IP name [alias…]") and DHCP leases. They win over the name Pi-hole deduced by
#     reverse DNS because someone wrote them on purpose.
def _clean_name(n) -> str:
    n = re.sub(r"[\x00-\x1f\x7f]", "", str(n or "")).strip()
    return re.sub(r"(\.local)?\.?$", "", n)[:80] if n not in ("", "*") else ""

def pihole_parse_local_hosts(lines) -> dict:
    out = {}
    for l in lines if isinstance(lines, list) else []:
        if not isinstance(l, str): continue
        parts = l.split("#", 1)[0].split()
        if len(parts) < 2: continue
        try: ip = str(ipaddress.ip_address(parts[0]))
        except ValueError: continue
        name = _clean_name(parts[1])
        if name and ip not in out: out[ip] = name
    return out

def pihole_parse_leases(leases) -> dict:
    out = {}
    for x in leases if isinstance(leases, list) else []:
        if not isinstance(x, dict): continue
        try: ip = str(ipaddress.ip_address(str(x.get("ip") or "")))
        except ValueError: continue
        name = _clean_name(x.get("name"))
        mac = x.get("hwaddr") if isinstance(x.get("hwaddr"), str) and MAC_RE.match(x.get("hwaddr")) else ""
        if name or mac: out[ip] = {"hostname": name, "mac": mac}
    return out

PIHOLE_TTL = 300             # s: how long the names are kept before they are fetched again

# Descarga de Pi-hole los dispositivos conocidos (nombre, fabricante, MAC por IP). Usa el primer Pi-hole que responda.
# EN: Download the known devices from Pi-hole (name, vendor, MAC per IP). Uses the first Pi-hole that answers.
_pihole_busy = threading.Lock()      # one refresh at a time (every scan worker may ask for it)

def refresh_pihole_cache():
    """Obtiene hostname+vendor+MAC de Pi-hole y llena _pihole_cache."""
    if not _pihole_busy.acquire(blocking=False):
        return
    try: _refresh_pihole_cache()
    finally: _pihole_busy.release()

def _refresh_pihole_cache():
    global _pihole_ts
    password = PIHOLE_PASS
    if not password:
        return

    hosts_list = [h.strip() for h in PIHOLE_HOSTS.split(",") if h.strip()]
    new_cache: dict = {}
    answered = False
    diag = {"ts": int(time.time()), "host": "", "login": False, "devices": None, "leases": None, "local": None, "errors": {}}

    for host in hosts_list:
        diag["host"] = host
        sid = _pihole_login(host, password)
        if not sid:
            diag["errors"]["login"] = _pihole_last_err.get(host, "login failed")
            continue
        diag["login"] = True
        try:
            data = _pihole_request(host, "/api/network/devices", sid=sid)
            answered = True
            devices = data.get("devices", [])
            for dev in devices:
                mac    = dev.get("hwaddr", "") or ""
                if not MAC_RE.match(mac):
                    mac = ""          # Pi-hole uses placeholders like "ip-192.0.2.5"
                vendor = dev.get("macVendor", "")
                for ip_entry in dev.get("ips", []):
                    ip   = ip_entry.get("ip", "")
                    name = _clean_name(ip_entry.get("name"))
                    if ip:
                        new_cache[ip] = {
                            "hostname": name,
                            "vendor":   vendor or (oui_vendor(mac) if mac else ""),
                            "mac":      mac,
                        }
            diag["devices"] = len(new_cache)
            # DHCP leases and Local DNS records (optional: an app password without access to them just skips these two)
            try:
                lz = pihole_parse_leases(_pihole_request(host, "/api/dhcp/leases", sid=sid).get("leases")); diag["leases"] = len(lz)
                for ip, x in lz.items():
                    e = new_cache.setdefault(ip, {"hostname": "", "vendor": "", "mac": ""})
                    if x["hostname"]: e["hostname"] = x["hostname"]
                    if x["mac"] and not e["mac"]:
                        e["mac"] = x["mac"]; e["vendor"] = e["vendor"] or oui_vendor(x["mac"])
            except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
                diag["errors"]["leases"] = str(e)[:80]; log.info(f"Pi-hole dhcp/leases {host}: {e}")
            try:
                lh = _pihole_request(host, "/api/config/dns/hosts", sid=sid)
                lhz = pihole_parse_local_hosts(((lh.get("config") or {}).get("dns") or {}).get("hosts")); diag["local"] = len(lhz)
                for ip, name in lhz.items():
                    new_cache.setdefault(ip, {"hostname": "", "vendor": "", "mac": ""})["hostname"] = name
            except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
                diag["errors"]["local"] = str(e)[:80]; log.info(f"Pi-hole config/dns/hosts {host}: {e}")
            log.info(f"Pi-hole cache: {len(new_cache)} entries from {host}")
            break  # Usar solo el primero que responda
        except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
            log.warning(f"Pi-hole network/devices error {host}: {e}")
            diag["errors"]["login"] = f"network/devices: {e}"[:200]
        finally:
            _pihole_logout(host, sid)

    _pihole_diag.clear(); _pihole_diag.update(diag)
    with _pihole_lock:
        if not answered and _pihole_cache:
            # ES: Pi-hole no respondió: se conservan los nombres que ya había y se reintenta en 1 minuto.
            # EN: Pi-hole did not answer: the names already known are kept and it is retried in 1 minute.
            _pihole_ts = time.time() - PIHOLE_TTL + 60
            return
        _pihole_cache.clear()
        _pihole_cache.update(new_cache)
        _pihole_ts = time.time() if answered else time.time() - PIHOLE_TTL + 60      # failed with nothing known: retry in 1 minute, not 5

# Ciclo propio de Pi-hole: cada 30 s revisa si los datos vencieron (5 min si la última vez respondió, 1 min si falló) y los refresca.
# Antes el refresco dependía de los escaneos (cada hora por defecto, o nunca en modo manual) y un fallo quedaba a la vista hasta guardar.
# EN: Pi-hole's own loop: every 30 s it checks whether the data expired (5 min if the last time answered, 1 min if it failed) and refreshes it.
#     The refresh used to depend on scans (hourly by default, or never in manual mode) and a failure stayed on screen until saving.
PIHOLE_TICK = 30

def _pihole_loop():
    while True:
        time.sleep(PIHOLE_TICK)
        try:
            if PIHOLE_PASS and time.time() - _pihole_ts > PIHOLE_TTL: refresh_pihole_cache()
        except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
            log.warning(f"Pi-hole refresh: {e}")

# Estado de Pi-hole para el punto de la barra: configurado y si la última lectura funcionó (None = todavía sin lectura). El error solo para administradores.
# EN: Pi-hole state for the bar dot: configured and whether the last read worked (None = no read yet). The error only for administrators.
def pihole_state(admin=False) -> dict:
    g = dict(_pihole_diag)
    ok = (bool(g.get("login")) and not (g.get("errors") or {}).get("login")) if g.get("ts") else None
    out = {"enabled": bool(PIHOLE_PASS), "ok": ok, "ts": g.get("ts")}
    if admin and ok is False: out["error"] = str((g.get("errors") or {}).get("login") or "")[:200]
    return out

# Datos de una IP desde la caché; si tiene más de 5 minutos, la refresca en segundo plano sin bloquear.
# EN: Data of an IP from the cache; if it is older than 5 minutes, it is refreshed in the background without blocking.
def pihole_lookup(ip: str) -> dict:
    """Retorna {hostname, vendor, mac} desde cache de Pi-hole."""
    # Refrescar cache si tiene más de 30 minutos
    if time.time() - _pihole_ts > PIHOLE_TTL and PIHOLE_PASS:
        threading.Thread(target=refresh_pihole_cache, daemon=True).start()
    with _pihole_lock:
        return _pihole_cache.get(ip, {})

# ─── DNS inverso ──────────────────────────────────────────────────────────────
# DNS inverso: nombre del equipo a partir de su IP (cadena vacía si no hay).
# EN: Reverse DNS: device name from its IP (empty string if none).
def resolve_dns(ip: str) -> str:
    try:
        return socket.gethostbyaddr(str(ip))[0]
    except (OSError, ValueError):
        return ""

# Pregunta el nombre de una IP (registro PTR) directamente al servidor DNS de Pi-hole por el puerto 53, sin contraseña ni API. Los registros de
# «Local DNS» de Pi-hole también responden aquí, así que sirve aunque la contraseña de aplicación no pueda leer la configuración.
# EN: Ask a DNS server for the name of an IP (PTR record) straight on port 53, no password or API. Pi-hole's "Local DNS" records answer here too, so
#     it works even when the app password cannot read the configuration.
def ptr_query(server: str, ip: str, port: int = 53, timeout: float = 1.5) -> str:
    import os as _os
    import struct
    try:
        parts = str(ipaddress.IPv4Address(ip)).split(".")
        qname = ".".join(reversed(parts)) + ".in-addr.arpa"
        qid = struct.unpack(">H", _os.urandom(2))[0]
        pkt = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0) + b"".join(bytes([len(l)]) + l.encode() for l in qname.split(".")) + b"\x00" + struct.pack(">HH", 12, 1)
        fam, _, _, _, sa = socket.getaddrinfo(server, port, socket.AF_INET, socket.SOCK_DGRAM)[0]
        with socket.socket(fam, socket.SOCK_DGRAM) as sk:
            sk.settimeout(timeout); sk.sendto(pkt, sa)
            data, frm = sk.recvfrom(1500)
        if frm[0] != sa[0] or len(data) < 12: return ""
        rid, flags, qd, an = struct.unpack(">HHHH", data[:8])
        if rid != qid or flags & 0x000F or not an: return ""        # wrong id, error code (NXDOMAIN…) or no answer
        def name(o, depth=0):
            labels = []
            while o < len(data) and depth < 10:
                n = data[o]
                if n == 0: return ".".join(labels), o + 1
                if n & 0xC0 == 0xC0:
                    t, _ = name(((n & 0x3F) << 8) | data[o + 1], depth + 1); labels.append(t) if t else None
                    return ".".join(labels), o + 2
                labels.append(data[o + 1:o + 1 + n].decode("ascii", "ignore")); o += 1 + n
            return "", o
        o = 12
        for _ in range(qd):
            _, o = name(o); o += 4
        for _ in range(an):
            _, o = name(o)
            typ, _cls, _ttl, rl = struct.unpack(">HHIH", data[o:o + 10]); o += 10
            if typ == 12: return name(o)[0].rstrip(".")
            o += rl
    except (OSError, ValueError, IndexError, struct.error):  # respuesta DNS inválida: queda sin nombre / EN: invalid DNS reply: no name
        pass
    return ""

# Nombre por DNS: primero los servidores de Pi-hole configurados (sin API), luego el resolvedor del sistema.
# EN: Name by DNS: first the configured Pi-hole servers (no API), then the system resolver.
def resolve_name(ip: str) -> str:
    for h in [x.strip() for x in PIHOLE_HOSTS.split(",") if x.strip()]:
        srv = h.partition(":")[0]
        if not auth.valid_target(srv): continue            # same rule as the Pi-hole API: not this machine, no link-local addresses
        n = _clean_name(ptr_query(srv, ip))
        if n: return n
    return _clean_name(resolve_dns(ip))

# ─── SNMP: ARP table from a switch/router (MAC for hosts the server cannot see) ───
import shutil
import tempfile

# SNMP: pregunta la tabla ARP de un switch/router para conocer la MAC de equipos que el servidor no ve directamente (otras subredes o VLAN). Los secretos (comunidad, claves) nunca se devuelven al navegador.
# EN: SNMP: asks a switch/router for its ARP table to learn the MAC of devices the server cannot see directly (other subnets or VLANs). Secrets (community, keys) are never returned to the browser.
SNMP_DEFAULT = {"enabled": False, "host": "", "port": 161, "version": "2c", "community": "",
                "user": "", "level": "authPriv", "auth_proto": "SHA", "auth_pass": "",
                "priv_proto": "AES", "priv_pass": "", "timeout": 5}
SNMP_SECRETS = ("community", "auth_pass", "priv_pass")
# Caché ip → MAC obtenida por SNMP y estado de la última consulta.
# EN: Cache of ip → MAC obtained by SNMP and the state of the last query.
_snmp_macs: dict = {}                       # { ip: mac }
_snmp_status = {"ts": 0, "count": 0, "error": ""}
_snmp_lock = threading.Lock()
OID_ARP_V4  = "1.3.6.1.2.1.4.22.1.2"        # ipNetToMediaPhysAddress
# OID de la tabla ARP: la MIB clásica (ipNetToMedia) y la más nueva (ipNetToPhysical).
# EN: OID of the ARP table: the classic MIB (ipNetToMedia) and the newer one (ipNetToPhysical).
OID_ARP_NEW = "1.3.6.1.2.1.4.35.1.4"        # ipNetToPhysicalPhysAddress
RE_ARP_V4  = re.compile(r"\.?1\.3\.6\.1\.2\.1\.4\.22\.1\.2\.\d+\.(\d+\.\d+\.\d+\.\d+)\s*=\s*[A-Za-z-]+:\s*(.*)")
RE_ARP_NEW = re.compile(r"\.?1\.3\.6\.1\.2\.1\.4\.35\.1\.4\.\d+\.1\.4\.(\d+\.\d+\.\d+\.\d+)\s*=\s*[A-Za-z-]+:\s*(.*)")

# Configuración SNMP guardada. Sin include_secrets se vacían los secretos y solo se indica si existen (has_*).
# EN: Stored SNMP configuration. Without include_secrets the secrets are blanked and only their existence is indicated (has_*).
def snmp_config(include_secrets: bool = False) -> dict:
    cfg = dict(SNMP_DEFAULT)
    cfg.update(load_config().get("snmp", {}) or {})
    if not include_secrets:
        for k in SNMP_SECRETS:
            cfg["has_" + k] = bool(cfg.get(k))
            cfg[k] = ""
    return cfg

# Combina la petición con lo guardado y valida cada campo. Un secreto vacío significa «conservar el actual».
# EN: Merge the request with what is stored and validate every field. An empty secret means "keep the current one".
def snmp_validate(body: dict, current: dict) -> dict:
    """Merge a request over the stored config and validate every field (raises ValueError)."""
    cfg = dict(current)
    for k in SNMP_DEFAULT:
        if k not in body: continue
        v = body[k]
        if k in SNMP_SECRETS and (v is None or v == ""):
            continue                                  # empty secret = keep the stored one
        cfg[k] = v
    cfg["enabled"] = bool(cfg["enabled"])
    cfg["host"] = str(cfg["host"]).strip()
    if cfg["host"] and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}", cfg["host"]):
        raise ValueError("Invalid host")
    try:    cfg["port"] = int(cfg["port"])
    except Exception: raise ValueError("Invalid port")  # noqa: BLE001 - se convierte en un error con mensaje / turned into an error with a message
    if not 1 <= cfg["port"] <= 65535: raise ValueError("Invalid port")
    try:    cfg["timeout"] = int(cfg["timeout"])
    except Exception: raise ValueError("Invalid timeout")  # noqa: BLE001 - se convierte en un error con mensaje / turned into an error with a message
    if not 1 <= cfg["timeout"] <= 30: raise ValueError("Timeout must be 1-30 seconds")
    cfg["version"] = str(cfg["version"])
    if cfg["version"] not in ("1", "2c", "3"): raise ValueError("Invalid SNMP version")
    for k in ("community", "user", "auth_pass", "priv_pass"):
        cfg[k] = str(cfg.get(k) or "")
        if re.search(r"[\x00-\x1f\x7f]", cfg[k]) or len(cfg[k]) > 128:
            raise ValueError(f"Invalid {k}")
    if cfg["version"] in ("1", "2c"):
        if cfg["enabled"] and not cfg["community"]: raise ValueError("Community required")
    else:
        if not re.fullmatch(r"[\w.@-]{1,32}", cfg["user"]): raise ValueError("Username required (v3)")
        if cfg["level"] not in ("noAuthNoPriv", "authNoPriv", "authPriv"): raise ValueError("Invalid security level")
        if cfg["auth_proto"] not in ("MD5", "SHA", "SHA-224", "SHA-256", "SHA-384", "SHA-512"): raise ValueError("Invalid auth protocol")
        if cfg["priv_proto"] not in ("DES", "AES", "AES-192", "AES-256"): raise ValueError("Invalid privacy protocol")
        if cfg["level"] != "noAuthNoPriv" and len(cfg["auth_pass"]) < 8: raise ValueError("Auth password must be at least 8 characters")
        if cfg["level"] == "authPriv" and len(cfg["priv_pass"]) < 8: raise ValueError("Privacy password must be at least 8 characters")
    if cfg["enabled"] and not cfg["host"]: raise ValueError("Host required")
    return cfg

# Ejecuta snmpwalk. Las credenciales van en un snmp.conf temporal privado (0600) y NO en la línea de comandos, donde cualquier usuario las vería con ps.
# EN: Run snmpwalk. Credentials go in a private temporary snmp.conf (0600) and NOT on the command line, where any user could see them with ps.
def _snmp_walk(cfg: dict, oid: str, regex) -> dict:
    """Run snmpwalk (net-snmp) with credentials in a private temp snmp.conf, not on the command line."""
    exe = shutil.which("snmpwalk")
    if not exe:
        raise RuntimeError("snmpwalk not installed (apt install snmp)")
    d = tempfile.mkdtemp(prefix="pc-snmp-")
    try:
        os.chmod(d, 0o700)
        lines = []
        if cfg["version"] == "3":
            lines += [f"defSecurityName {cfg['user']}", f"defSecurityLevel {cfg['level']}"]
            if cfg["level"] != "noAuthNoPriv":
                lines += [f"defAuthType {cfg['auth_proto']}", f"defAuthPassphrase {cfg['auth_pass']}"]
            if cfg["level"] == "authPriv":
                lines += [f"defPrivType {cfg['priv_proto']}", f"defPrivPassphrase {cfg['priv_pass']}"]
        else:
            lines += [f"defCommunity {cfg['community']}"]
        conf = Path(d) / "snmp.conf"
        fd = os.open(conf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(lines) + "\n")
        env = dict(os.environ, SNMPCONFPATH=d, SNMP_PERSISTENT_DIR=d, MIBS="")
        cmd = [exe, f"-v{cfg['version']}", "-t", str(cfg["timeout"]), "-r", "1",
               "-On", "-Ox", "-m", "", f"udp:{cfg['host']}:{cfg['port']}", oid]
        r = subprocess.run(cmd, capture_output=True, text=True, env=env,
                           timeout=cfg["timeout"] * 2 + 30, check=False)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    if r.returncode != 0 and not r.stdout.strip():
        msg = [l.strip() for l in (r.stderr or r.stdout).splitlines()
               if l.strip() and not l.startswith(("Created directory", "Cannot adopt"))]
        raise RuntimeError((msg[-1] if msg else "snmpwalk failed")[:200])
    out = {}
    for line in r.stdout.splitlines():
        m = regex.match(line.strip())
        if not m: continue
        raw = re.findall(r"[0-9A-Fa-f]{2}", m.group(2).replace('"', ""))
        if len(raw) != 6: continue
        mac = ":".join(raw).lower()
        if mac != "00:00:00:00:00:00" and mac != "ff:ff:ff:ff:ff:ff":
            out[m.group(1)] = mac
    return out

# Tabla ip → MAC del equipo SNMP; prueba la MIB clásica y, si viene vacía, la nueva.
# EN: ip → MAC table of the SNMP device; tries the classic MIB and, if empty, the new one.
def snmp_fetch_arp(cfg: dict) -> dict:
    """ip → mac from the device's ARP table (tries the classic MIB, then the newer one)."""
    res = _snmp_walk(cfg, OID_ARP_V4, RE_ARP_V4)
    if not res:
        try:    res = _snmp_walk(cfg, OID_ARP_NEW, RE_ARP_NEW)
        except Exception: pass  # noqa: BLE001, S110 - la segunda tabla ARP es opcional / EN: the second ARP table is optional
    return res

# Actualiza la caché SNMP al inicio de cada escaneo (si está habilitado). Un fallo se anota pero no detiene el escaneo.
# EN: Update the SNMP cache at the start of each scan (if enabled). A failure is logged but does not stop the scan.
def refresh_snmp():
    """Refresh the SNMP MAC cache (called at the start of each scan, if enabled)."""
    cfg = snmp_config(include_secrets=True)
    if not cfg["enabled"] or not cfg["host"]:
        return
    try:
        res = snmp_fetch_arp(cfg)
        with _snmp_lock:
            _snmp_macs.clear(); _snmp_macs.update(res)
            _snmp_status.update(ts=int(time.time()), count=len(res), error="")
        log.info(f"SNMP: {len(res)} ARP entries from {cfg['host']}")
    except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
        with _snmp_lock:
            _snmp_status.update(ts=int(time.time()), count=0, error=str(e)[:200])
        log.warning(f"SNMP error: {e}")

# ─── Device identification (OS + device type, no nmap) ───────────────────────
# Tipos de dispositivo que identify() puede asignar (y que el usuario puede elegir a mano).
# EN: Device types identify() can assign (and the user can choose by hand).
DEVICE_TYPES = ["computer", "phone", "router", "switch", "ap", "storage", "tv", "camera", "appliance", "printer", "tablet",
                "console", "server", "voip", "ups", "speaker", "other"]

# OUI = los 3 primeros bytes de una MAC identifican al fabricante. Fuentes: la lista de Wireshark (se descarga y se actualiza cada semana) y, opcional, el paquete ieee-data del sistema.
# EN: OUI = the first 3 bytes of a MAC identify the manufacturer. Sources: the Wireshark list (downloaded and updated weekly) and, optionally, the system's ieee-data package.
_OUI_PATHS = ["/usr/share/ieee-data/oui.txt", "/var/lib/ieee-data/oui.txt",
              "/usr/share/misc/oui.txt"]
OUI_URL   = os.environ.get("OUI_URL", "https://www.wireshark.org/download/automated/data/manuf.gz")
OUI_FILE  = Path(os.environ.get("LABTOWER_OUI", str(auth.module_dir("net-monitor") / "manuf")))
OUI_MAX_AGE = 7 * 24 * 3600
_oui_db: dict | None = None            # { 24-bit prefix hex: vendor }
_oui_ext: dict = {28: {}, 36: {}}      # longer prefixes (MA-M / MA-S blocks)
_oui_lock = threading.Lock()
_oui_status = {"ts": 0, "count": 0, "error": "", "source": ""}

# Deja solo los dígitos hexadecimales de una MAC, en minúscula.
# EN: Keep only the hexadecimal digits of a MAC, lowercase.
def _hex_only(mac: str) -> str:
    return re.sub(r"[^0-9A-Fa-f]", "", mac or "").upper()

# Lee el archivo manuf de Wireshark (prefijos de 24, 28 y 36 bits) y llena las tablas. Devuelve cuántas entradas leyó.
# EN: Read Wireshark's manuf file (24, 28 and 36-bit prefixes) and fill the tables. Returns how many entries it read.
def _parse_manuf(path: str, db: dict, ext: dict) -> int:
    """Wireshark 'manuf': `00:00:0C<TAB>Cisco<TAB>Cisco Systems, Inc` (and `AA:BB:CC:D0:00:00/28` blocks)."""
    n = 0
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip() or line.startswith("#"): continue
            c = line.rstrip("\n").split("\t")
            if len(c) < 2: continue
            pre, _, mask = c[0].partition("/")
            h = _hex_only(pre)
            name = (c[2] if len(c) > 2 and c[2].strip() else c[1]).strip()
            if not h or not name: continue
            bits = int(mask) if mask.isdigit() else 24
            if bits == 24 and len(h) >= 6:
                db[h[:6]] = name; n += 1
            elif bits in (28, 36) and len(h) >= bits // 4:
                ext[bits][h[:bits // 4]] = name; n += 1
    return n

# Lee el oui.txt del paquete ieee-data; solo agrega prefijos que aún no estén.
# EN: Read the oui.txt of the ieee-data package; only adds prefixes that are not there yet.
def _parse_ieee(path: str, db: dict) -> int:
    n = 0
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if "(hex)" in line:
                pre, _, name = line.partition("(hex)")
                k = _hex_only(pre)[:6]
                if k and k not in db:
                    db[k] = name.strip(); n += 1
    return n

# Carga perezosa de la base de fabricantes (la primera vez que se necesita).
# EN: Lazy load of the vendor database (the first time it is needed).
def _load_oui() -> dict:
    """Lazy-load: Wireshark manuf (downloaded) first, ieee-data (optional package) fills the gaps."""
    global _oui_db, _oui_ext
    with _oui_lock:
        if _oui_db is not None:
            return _oui_db
        db, ext, src = {}, {28: {}, 36: {}}, []
        if OUI_FILE.exists():
            try:
                if _parse_manuf(str(OUI_FILE), db, ext): src.append("wireshark")
            except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
                log.warning(f"OUI manuf read error: {e}")
        for p in _OUI_PATHS:
            try:
                if os.path.exists(p) and _parse_ieee(p, db): src.append("ieee-data"); break
            except (OSError, ValueError):  # archivo OUI ilegible: se prueba el siguiente / EN: unreadable OUI file: try the next one
                continue
        _oui_db, _oui_ext = db, ext
        _oui_status["source"] = "+".join(src)
        _oui_status["count"] = len(db) + len(ext[28]) + len(ext[36])
        try:    _oui_status["ts"] = int(OUI_FILE.stat().st_mtime)
        except OSError: pass  # lectura opcional del sistema; si falta, el dato queda vacío / EN: optional system read; if missing, the value stays empty
        return db

# Fabricante de una MAC; se prueba primero el prefijo más específico (36 bits), luego 28 y al final 24.
# EN: Vendor of a MAC; the most specific prefix (36 bits) is tried first, then 28 and finally 24.
def oui_vendor(mac: str) -> str:
    m = _hex_only(mac)
    if len(m) < 6: return ""
    db = _load_oui()
    return (_oui_ext[36].get(m[:9]) or _oui_ext[28].get(m[:7]) or db.get(m[:6], ""))

# Descarga la base de Wireshark (máx. 10 MB), la valida (≥ 1000 entradas) y reemplaza la caché de forma atómica; luego completa el fabricante de los equipos ya conocidos.
# EN: Download Wireshark's database (max 10 MB), validate it (≥ 1000 entries) and replace the cache atomically; then fill in the vendor of already known devices.
def oui_update() -> dict:
    """Download the Wireshark manuf file, validate it, replace the cache atomically, backfill hosts."""
    global _oui_db
    req = Request(OUI_URL, headers={"User-Agent": "labtower-net-monitor"})
    with urlopen(req, timeout=60) as r:  # constant https URL  # nosec B310
        data = r.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        raise RuntimeError("Downloaded file too large")
    if data[:2] == b"\x1f\x8b":                       # manuf.gz
        import zlib
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:    data = d.decompress(data, 40 * 1024 * 1024)
        except zlib.error: raise RuntimeError("Corrupt gzip download")
        if d.unconsumed_tail: raise RuntimeError("Downloaded file too large")
    OUI_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUI_FILE.with_suffix(".tmp")
    tmp.write_bytes(data)
    try:
        n = _parse_manuf(str(tmp), {}, {28: {}, 36: {}})
        if n < 1000:
            raise RuntimeError("Downloaded file does not look like a manuf database")
        tmp.replace(OUI_FILE)
    finally:
        tmp.unlink(missing_ok=True)
    with _oui_lock:
        _oui_db = None                       # force reload
    _load_oui()
    filled = oui_backfill()
    log.info(f"OUI database updated: {_oui_status['count']} prefixes, {filled} hosts got a vendor")
    return {"count": _oui_status["count"], "filled": filled}

# Completa el fabricante de equipos que tienen MAC pero no fabricante.
# EN: Fill in the vendor of devices that have a MAC but no vendor.
def oui_backfill() -> int:
    """Fill the vendor of known hosts that have a MAC but no vendor."""
    n = 0
    with _hosts_lock:
        hosts = _live_hosts if _live_hosts is not None else load_hosts()
        for h in hosts.values():
            if h.get("mac") and not h.get("vendor"):
                v = oui_vendor(h["mac"])
                if v: h["vendor"] = v; n += 1
        if n: save_hosts(hosts)
    return n

# Actualización semanal automática, en un hilo aparte para no demorar el escaneo. Si falla, reintenta la semana siguiente.
# EN: Automatic weekly update, in a separate thread so the scan is not delayed. If it fails, it retries next week.
def oui_maybe_update():
    """Weekly auto-update (called at scan start); never blocks the scan."""
    cfg = load_config().get("oui", {})
    if cfg.get("auto", True) is False: return
    try:    age = time.time() - OUI_FILE.stat().st_mtime
    except OSError: age = 1e12
    if age < OUI_MAX_AGE or _oui_status.get("_busy"): return
    def job():
        _oui_status["_busy"] = True
        try:    oui_update(); _oui_status["error"] = ""
        except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
            _oui_status["error"] = str(e)[:200]
            try: OUI_FILE.touch() if OUI_FILE.exists() else None   # retry next week, not every scan
            except OSError: pass  # lectura opcional del sistema; si falta, el dato queda vacío / EN: optional system read; if missing, the value stays empty
            log.warning(f"OUI update failed: {e}")
        finally: _oui_status["_busy"] = False
    threading.Thread(target=job, daemon=True).start()

# Si el bit «administrada localmente» está activo, la MAC es aleatoria/privada (típico de teléfonos), y no sirve para deducir el fabricante.
# EN: If the "locally administered" bit is set, the MAC is random/private (typical of phones) and cannot be used to deduce the vendor.
def mac_is_private(mac: str) -> bool:
    """Locally-administered bit set → randomized / private address (phones)."""
    m = re.sub(r"[^0-9A-Fa-f]", "", mac or "")
    try:    return bool(int(m[:2], 16) & 0x02)
    except (ValueError, TypeError): return False

# MAC de una IP leyendo la tabla ARP del kernel (/proc/net/arp), que el ping recién llenó.
# EN: MAC of an IP read from the kernel ARP table (/proc/net/arp), which the ping just filled.
def arp_mac(ip: str) -> str:
    try:
        with open("/proc/net/arp") as f:
            for line in list(f)[1:]:
                c = line.split()
                if len(c) >= 4 and c[0] == ip and c[3] != "00:00:00:00:00:00":
                    return c[3].lower()
    except (OSError, ValueError, IndexError):  # lectura opcional del sistema; si falta, el dato queda vacío / EN: optional system read; if missing, the value stays empty
        pass
    return ""

_gw_cache = {"ts": 0, "ip": ""}
# IP de la puerta de enlace (ruta por defecto en /proc/net/route); se cachea 5 min. Ayuda a reconocer al router.
# EN: Gateway IP (default route in /proc/net/route); cached for 5 min. Helps to recognise the router.
def default_gateway() -> str:
    if time.time() - _gw_cache["ts"] < 300:
        return _gw_cache["ip"]
    gw = ""
    try:
        with open("/proc/net/route") as f:
            for line in list(f)[1:]:
                c = line.split()
                if len(c) > 2 and c[1] == "00000000":
                    gw = socket.inet_ntoa(struct.pack("<L", int(c[2], 16)))
                    break
    except (OSError, ValueError, struct.error):  # lectura opcional del sistema; si falta, el dato queda vacío / EN: optional system read; if missing, the value stays empty
        pass
    _gw_cache.update(ts=time.time(), ip=gw)
    return gw

# ¿Alguna de las palabras aparece en el texto?
# EN: Does any of the words appear in the text?
def _has(text: str, words) -> bool:
    return any(w in text for w in words)

# Palabras clave por categoría. V_* se buscan en el fabricante y H_* en el nombre del equipo (hostname). Son pistas; el puntaje final decide.
# EN: Keywords per category. V_* are searched in the vendor and H_* in the device name (hostname). They are clues; the final score decides.
V_STORAGE = ("synology", "qnap", "western digital", "buffalo", "asustor", "terramaster",
             "drobo", "seagate", "lacie", "ixsystems", "readynas", "thecus", "iomega", "ugreen")
V_ROUTER  = ("mikrotik", "routerboard", "sagemcom", "technicolor", "arris", "zyxel", "tenda",
             "fortinet", "juniper", "draytek", "peplink", "sierra wireless", "teltonika", "netcomm")
V_AP      = ("ruckus", "aruba", "engenius", "cambium", "meraki", "aerohive", "grandstream networks")
V_NETGEAR = ("ubiquiti", "tp-link", "tp link", "d-link", "netgear", "cisco", "linksys", "huawei technologies", "hewlett packard enterprise")
V_ANDROID = ("samsung", "xiaomi", "oppo", "oneplus", "vivo", "motorola", "realme", "honor",
             "tecno", "infinix", "hmd global", "nokia", "zte", "lenovo mobile", "google, inc", "google llc")
V_CAMERA  = ("hikvision", "dahua", "axis communications", "reolink", "amcrest", "foscam", "ezviz",
             "vivotek", "uniview", "annke", "hanwha", "wyze", "lorex", "swann", "tp-link tapo")
V_TV      = ("roku", "vizio", "hisense", "tcl ", "tcl,", "lg electronics", "sony visual", "skyworth")
V_APPL    = ("espressif", "tuya", "shelly", "allterco", "sonoff", "itead", "irobot", "roborock", "ecovacs",
             "dyson", "signify", "philips lighting", "amazon technologies", "ecobee", "nest labs",
             "lifx", "meross", "govee", "bsh", "miele", "whirlpool", "electrolux", "smartthings", "xiaomi communications")
H_CAMERA  = re.compile(r"cam(era)?([-_.\d]|$)|^ipc|nvr|dvr|doorbell|hikvision|dahua|reolink", re.IGNORECASE)
H_TV      = re.compile(r"(^|[-_.])tv([-_.\d]|$)|bravia|roku|fire-?tv|apple-?tv|chromecast|webos|tizen|android-?tv|shield|smarttv", re.IGNORECASE)
H_APPL    = re.compile(r"^esp[-_]?\d|esp32|esp8266|shelly|tasmota|roomba|homekit|plug|bulb|lamp|fridge|washer|dryer|oven|vacuum|robot|aspirad|thermostat", re.IGNORECASE)
V_PRINTER = ("brother industries", "canon", "seiko epson", "epson", "lexmark", "xerox", "ricoh", "kyocera",
             "konica minolta", "oki data", "zebra technologies", "fuji xerox", "toshiba tec", "pantum", "sindoh")
H_PRINTER = re.compile(r"print|laserjet|officejet|deskjet|photosmart|pixma|(^|[-_])mfc-?\d|(^|[-_])dcp-?\d|^npi[0-9a-f]|^hp[0-9a-f]{6}|epson|brother|xerox|lexmark|ricoh|kyocera|(^|[-_.])mfp([-_.\d]|$)", re.IGNORECASE)
H_TABLET  = re.compile(r"ipad|tablet|galaxy[-_ ]?tab|^sm-[tx]\d|kindle|(^|[-_])tab([-_.\d]|$)|mi-?pad|matepad|lenovo[-_ ]?tab", re.IGNORECASE)
H_WIN     = re.compile(r"^(desktop|laptop|win|pc|workstation|surface)[-_]", re.IGNORECASE)
H_ANDROID = re.compile(r"android|galaxy|pixel|redmi|xiaomi|poco|oneplus|oppo|realme|huawei|honor|moto[-_ ]|^sm-|^sm[a-z]\d", re.IGNORECASE)
H_STORAGE = re.compile(r"nas|diskstation|synology|qnap|truenas|freenas|openmediavault|\bomv\b|unraid|storage|backup", re.IGNORECASE)
H_ROUTER  = re.compile(r"router|gateway|gw\d*\b|firewall|opnsense|pfsense|mikrotik|openwrt|fritz|^rt[-_]", re.IGNORECASE)
H_AP      = re.compile(r"(^|[-_.])(ap|uap|wap|wifi|wlan|unifi)([-_.\d]|$)|access.?point|eap\d", re.IGNORECASE)
H_SWITCH  = re.compile(r"switch|(^|[-_.])(sw|usw)([-_.\d]|$)|poe", re.IGNORECASE)

# Consolas de juegos, servidores, telefonía IP, UPS y altavoces: categorías que antes caían en «other».
# EN: Game consoles, servers, IP telephony, UPS and speakers: categories that used to end up as "other".
V_CONSOLE = ("nintendo", "sony interactive entertainment", "sony computer entertainment", "valve corp", "oculus vr",
             "meta platforms technologies")
H_CONSOLE = re.compile(r"nintendo|(^|[-_.])(ps[2-5]|psp|psvita|vita)([-_.\d]|$)|playstation|xbox|steam-?deck|(^|[-_.])(oculus|quest)([-_.\d]|$)|(^|[-_.])wii(u)?([-_.\d]|$)", re.IGNORECASE)
V_SERVER  = ("vmware", "super micro", "supermicro", "proxmox")
H_SERVER  = re.compile(r"(^|[-_.])(pve|proxmox|esxi|vcenter|hyperv|docker|k8s|kube|srv|server|node|vm|sql|plex|jellyfin|emby|grafana|nextcloud|gitea|portainer|homeassistant|hass|pihole|pi-hole)([-_.\d]|$)", re.IGNORECASE)
V_VOIP    = ("yealink", "polycom", "fanvil", "snom", "avaya", "mitel", "sangoma", "digium", "obihai", "alcatel-lucent enterprise")
H_VOIP    = re.compile(r"voip|(^|[-_.])sip([-_.\d]|$)|ip-?phone|yealink|polycom|snom|fanvil|asterisk|freepbx|(^|[-_.])(sep|spa)[0-9a-f]{6,}|^gxp\d|^ht\d{3}|^phone[-_]", re.IGNORECASE)
V_UPS     = ("american power conversion", "cyber power", "cyberpower", "tripp lite", "eaton", "riello", "apc ")
H_UPS     = re.compile(r"(^|[-_.])ups([-_.\d]|$)|apc[-_]?\d|^(smt|srt|smx)\d|cyberpower|eaton|powerware|^pdu", re.IGNORECASE)
V_SPEAKER = ("sonos", "bose", "harman", "denon", "marantz", "libratone", "bang & olufsen")
H_SPEAKER = re.compile(r"sonos|homepod|(^|[-_.])echo([-_.\d]|$)|echo[-_ ]?(dot|show|studio|pop|flex)|alexa|google[-_ ]?home|nest[-_ ]?(mini|audio|hub)|bose|soundbar|speaker|airplay|chromecast-?audio", re.IGNORECASE)

# Decide (SO, tipo) sumando puntos por cada pista: fabricante, banner, nombre, puertos abiertos y TTL. Gana el tipo con más puntos; sin pistas suficientes queda «other».
# EN: Decide (OS, type) by adding points for each clue: vendor, banner, name, open ports and TTL. The type with the most points wins; without enough clues it stays "other".
def identify(ip: str, open_ports: list, ttl: int, hostname: str, banner: str,
             vendor: str, mac: str) -> tuple[str, str]:
    """Return (os, device_type) from scored heuristics."""
    ports = set(open_ports)
    host  = (hostname or "").lower().split(".")[0]
    ban   = (banner or "").lower()
    ven   = (vendor or "").lower()
    gw    = (ip == default_gateway())
    web   = bool(ports & {80, 443, 8080, 8443})
    smb   = bool(ports & {445, 139})
    private_mac = mac_is_private(mac)

    # ── Device type scoring ──
    s = {t: 0 for t in DEVICE_TYPES}
    # storage
    if _has(ven, V_STORAGE):                          s["storage"] += 4
    if _has(ban, ("synology", "qnap", "dsm", "openmediavault", "truenas", "nas")): s["storage"] += 4
    if H_STORAGE.search(host):                        s["storage"] += 4
    if ports & {5000, 5001}:                          s["storage"] += 2
    if ports & {2049, 548, 3260, 873}:                s["storage"] += 3
    if smb and ttl and ttl <= 64 and 3389 not in ports and 135 not in ports:
        s["storage"] += 2
    # router
    if gw:                                            s["router"] += 6
    if _has(ven, V_ROUTER):                           s["router"] += 4
    if _has(ban, ("mikrotik", "routeros", "openwrt", "dd-wrt", "pfsense", "opnsense", "fortigate")): s["router"] += 4
    if H_ROUTER.search(host):                         s["router"] += 4
    if ports & {8291, 8728, 7547}:                    s["router"] += 4
    if 53 in ports and web and not smb:               s["router"] += 1
    # access point
    if _has(ven, V_AP):                               s["ap"] += 4
    if _has(ban, ("unifi", "ruckus", "aruba", "cambium", "ubnt")): s["ap"] += 3
    if H_AP.search(host):                             s["ap"] += 5
    # switch
    if H_SWITCH.search(host):                         s["switch"] += 5
    if _has(ban, ("procurve", "switch", "cisco", "netgear gs", "crs")): s["switch"] += 3
    # generic network-gear vendors: need web UI and no general-purpose ports
    if _has(ven, V_NETGEAR) and web and not (ports & {445, 3389, 5900}):
        for t in ("switch",): s[t] += 2
        s["router"] += 1
        s["ap"] += 1
        if "ubiquiti" in ven: s["ap"] += 3
    if ttl > 128 and len(ports) <= 4 and not gw:      s["switch"] += 2
    # computers
    if ports & {3389, 5900} or (22 in ports and not web): s["computer"] += 1
    if H_WIN.search(host) or "iphone" in host or "macbook" in host: s["computer"] += 3
    if "windows" in ban or "microsoft" in ban:        s["computer"] += 3

    # camera
    if _has(ven, V_CAMERA):                           s["camera"] += 4
    if 554 in ports:                                  s["camera"] += 4
    if _has(ban, ("hikvision", "dahua", "ipcam", "netcam", "dnvrs", "app-webs")): s["camera"] += 4
    if H_CAMERA.search(host):                         s["camera"] += 4
    # tv / media
    if _has(ven, V_TV):                               s["tv"] += 3
    if H_TV.search(host):                             s["tv"] += 5
    s["tv"] += 2 * len(ports & {8008, 8009})
    if ports & {8001, 8002}:                          s["tv"] += 4
    # appliance / smart home
    if _has(ven, V_APPL):                             s["appliance"] += 4
    if H_APPL.search(host):                           s["appliance"] += 4
    if 1883 in ports:                                 s["appliance"] += 2

    # printer
    if _has(ven, V_PRINTER):                          s["printer"] += 4
    if H_PRINTER.search(host):                        s["printer"] += 5
    if ports & {9100, 515}:                           s["printer"] += 4
    if 631 in ports:                                  s["printer"] += 3
    if _has(ban, ("printer", "jetdirect", "laserjet", "officejet", "cups", "brother", "lexmark", "xerox", "ricoh")): s["printer"] += 3
    # tablet
    if H_TABLET.search(host):                         s["tablet"] += 5
    # game console (Nintendo, PlayStation, Xbox, Steam Deck, Quest)
    if _has(ven, V_CONSOLE):                          s["console"] += 6
    if H_CONSOLE.search(host):                        s["console"] += 8
    if 3074 in ports:                                 s["console"] += 2
    if ports & {9295, 9296, 9297}:                    s["console"] += 4
    if s["console"] >= 6:                             # «Nintendo-Switch» no es un switch de red / a "Nintendo-Switch" is not a network switch
        s["switch"] = s["tv"] = s["appliance"] = s["tablet"] = 0
    # server / hypervisor / self-hosted services
    if _has(ven, V_SERVER):                           s["server"] += 3
    if H_SERVER.search(host):                         s["server"] += 4
    if 8006 in ports:                                 s["server"] += 5
    if 902 in ports:                                  s["server"] += 3
    if _has(ban, ("proxmox", "esxi", "vmware", "idrac", "supermicro", "cockpit", "portainer")): s["server"] += 4
    if ports & {3306, 5432, 6379, 27017}:             s["server"] += 2
    # IP phone / PBX
    if _has(ven, V_VOIP):                             s["voip"] += 5
    if H_VOIP.search(host):                           s["voip"] += 5
    if ports & {5060, 5061}:                          s["voip"] += 5
    # UPS / power
    if _has(ven, V_UPS):                              s["ups"] += 5
    if H_UPS.search(host):                            s["ups"] += 5
    if 3493 in ports:                                 s["ups"] += 5
    if _has(ban, ("apc", "powernet", "network management card", "eaton", "cyberpower")): s["ups"] += 4
    if "schneider electric" in ven:                   s["ups"] += 3
    # smart speaker
    if _has(ven, V_SPEAKER):                          s["speaker"] += 5
    if H_SPEAKER.search(host):                        s["speaker"] += 6

    best = max(DEVICE_TYPES[:-1], key=lambda t: s[t])
    dtype = best if s[best] >= 4 else ("computer" if s["computer"] >= 1 else "other")

    # ── OS ──
    win_strong = ("windows" in ban or "microsoft" in ban or "iis" in ban or H_WIN.search(host)
                  or "microsoft" in ven)
    if dtype in ("router", "switch", "ap", "tv", "camera", "appliance", "printer", "console", "voip", "ups", "speaker"):
        os_name = "IoT"
    elif dtype == "storage":
        os_name = "Linux"
    elif 62078 in ports or "iphone" in host or "ipad" in host:
        os_name = "iOS"
    elif "apple" in ven or _has(host, ("macbook", "imac", "mac-mini", "macmini", "mac-pro")):
        os_name = "macOS" if not (62078 in ports) else "iOS"
    elif ((win_strong and (not ttl or ttl > 64 or "windows" in ban))
          or (64 < ttl <= 128 and (3389 in ports or (135 in ports and smb) or 5357 in ports))
          or (64 < ttl <= 128 and smb and 22 not in ports)):
        os_name = "Windows"
    elif (((H_ANDROID.search(host) or _has(ven, V_ANDROID) or 5555 in ports) and 22 not in ports and not smb)
          or (private_mac and not ports and ttl and ttl <= 64 and (not host or H_ANDROID.search(host)))):
        os_name = "Android"
    elif (554 in ports or 1883 in ports or 9100 in ports or 8009 in ports) and 22 not in ports:
        os_name = "IoT"
    elif "freebsd" in ban or "openbsd" in ban:
        os_name = "BSD"
    elif 22 in ports or (ttl and ttl <= 64 and ports):
        os_name = "Linux"
    elif ttl > 128:
        os_name = "IoT"
    elif ttl > 64:
        os_name = "Windows" if ports else "Desconocido"
    else:
        os_name = "Desconocido"

    if dtype == "other" and os_name in ("Windows", "Linux", "macOS", "Android", "iOS"):
        dtype = "computer"
    if os_name in ("Android", "iOS") and dtype in ("computer", "other"):
        dtype = "tablet" if H_TABLET.search(host) else "phone"
    return os_name, dtype

# ─── Scan host completo ───────────────────────────────────────────────────────
# Escanea una IP: si no responde al ping, se descarta. Si responde, junta nombre (Pi-hole o DNS), puertos, banner, MAC y fabricante, y devuelve el registro completo del equipo.
# EN: Scan one IP: if it does not answer ping, it is discarded. If it answers, it gathers name (Pi-hole or DNS), ports, banner, MAC and vendor, and returns the full device record.
def scan_host(ip: str) -> dict | None:
    ip_str = str(ip)
    alive, ttl, latency = ping_ttl(ip_str)
    if not alive:
        return None

    # Pi-hole lookup primero (más confiable que DNS inverso)
    ph        = pihole_lookup(ip_str)
    hostname  = ph.get("hostname") or resolve_name(ip_str)
    # MAC: primero la tabla ARP de esta máquina (lo que se ve hoy en la red; el ping recién la llenó), después Pi-hole y SNMP.
    # Pi-hole puede guardar otra interfaz del mismo equipo o un dato viejo, y al reiniciar el servicio su caché parte vacía:
    # usarlo primero hacía que la MAC cambiara de fuente y avisara «MAC changed» sin que nada cambiara.
    # EN: MAC: first this machine's ARP table (what is on the network today; the ping just filled it), then Pi-hole and SNMP.
    #     Pi-hole may keep another interface of the same device or a stale value, and its cache starts empty after a restart:
    #     using it first made the MAC switch source and raise "MAC changed" with nothing changed.
    mac       = arp_mac(ip_str) or ph.get("mac", "")
    if not mac:
        with _snmp_lock:
            mac = _snmp_macs.get(ip_str, "")
    vendor    = ph.get("vendor", "") if mac and hw.same_mac(mac, ph.get("mac")) else ""

    port_list  = [int(p) for p in SCAN_PORTS.split(",") if p.strip()]
    open_ports = scan_ports(ip_str, port_list)

    # HTTP banner en puertos web abiertos
    banner = ""
    for p in [80, 8080, 443, 8443]:
        if p in open_ports:
            banner = http_banner(ip_str, p)
            if banner: break

    # Fabricante por OUI si Pi-hole no lo dio para esta MAC. / EN: Vendor from OUI when Pi-hole did not give it for this MAC.
    if not vendor and mac:
        vendor = oui_vendor(mac)

    os_guess, dev_type = identify(ip_str, open_ports, ttl, hostname, banner, vendor, mac)

    ports_info = [{"port": p, "service": PORT_NAMES.get(p, "unknown")} for p in open_ports]

    return {
        "ip":         ip_str,
        "hostname":   hostname,
        "vendor":     vendor,
        "mac":        mac,
        "os":         os_guess,
        "device_type": dev_type,
        "os_raw":     f"TTL={ttl}" + (f" | {banner[:40]}" if banner else ""),
        "ttl":        ttl,
        "latency":    latency,
        "banner":     banner,
        "ports":      ports_info,
        "online":     True,
        "last_seen":  int(time.time()),
        "first_seen": int(time.time()),
    }

# ─── Persistencia ─────────────────────────────────────────────────────────────
# Equipos de WOL Console (solo lectura): se usa para marcar en la página qué equipos tienen Wake-on-LAN configurado.
# EN: WOL Console devices (read-only): used to mark on the page which devices have Wake-on-LAN configured.
WOL_DEVICES_FILE = Path(os.environ.get("WOL_DEVICES_FILE", str(auth.DATA_ROOT / "wol-console" / "devices.json")))

# MAC reducida a 12 dígitos hexadecimales en minúscula (clave para cruzar con WOL).
# EN: MAC reduced to 12 lowercase hex digits (key to match against WOL).
def _mac_key(raw) -> str:
    h = re.sub(r"[^0-9a-fA-F]", "", raw or "").lower()
    return h if len(h) == 12 else ""

# Conjunto de MAC registradas en WOL Console.
# EN: Set of MACs registered in WOL Console.
def _wol_macs() -> set:
    """MACs registered in WOL Console (shared info, read-only)."""
    d = auth.read_published(WOL_DEVICES_FILE, [], list)        # published by WOL Console: untrusted input
    try:
        return {k for k in (_mac_key(x.get("mac")) for x in d[:5000] if isinstance(x, dict)) if k}
    except (TypeError, ValueError):
        return set()

# Lee hosts.json: diccionario ip → registro del equipo.
# EN: Read hosts.json: dictionary of ip → device record.
def load_hosts() -> dict:
    return auth.read_json(DATA_FILE, {}, dict)

# Candado de hosts.json. _live_hosts apunta a la tabla en memoria mientras corre un escaneo, así una edición manual y el escaneo comparten los mismos datos y no se pisan.
# EN: Lock of hosts.json. _live_hosts points to the in-memory table while a scan runs, so a manual edit and the scan share the same data and do not overwrite each other.
_hosts_lock = threading.RLock()
_live_hosts = None   # the scan's in-memory table while a scan runs, so manual edits are not overwritten
_profiles = None     # macs.json in memory (loaded on first use); read and changed only under _hosts_lock

# Lo editado a mano por MAC (macs.json, modo 600). Se usa siempre bajo _hosts_lock, así escaneo y ediciones comparten los mismos datos.
# EN: What was edited by hand per MAC (macs.json, mode 600). Always used under _hosts_lock, so scan and edits share the same data.
def mac_profiles() -> dict:
    global _profiles
    with _hosts_lock:
        if _profiles is None: _profiles = auth.read_json(MACS_FILE, {}, dict)
        return _profiles

def save_profiles():
    with _hosts_lock:
        auth.write_json(MACS_FILE, mac_profiles(), mode=0o600)

# Guarda hosts.json con permisos 0640 (grupo labtower), porque WOL Console (otro proceso) también lo lee.
# EN: Save hosts.json with 0640 permissions (group labtower), because WOL Console (another process) also reads it.
def save_hosts(hosts: dict):
    with _hosts_lock:
        auth.write_json(DATA_FILE, hosts, mode=0o640)   # group labtower: WOL Console reads this file

# ─── Switch Monitor ───────────────────────────────────────────────
# El gestor se crea la primera vez que se usa (importar este archivo no lanza hilos) y se arranca en __main__.
# EN: The manager is created on first use (importing this file starts no threads) and started in __main__.
_sw_mgr = None
_sw_lock = threading.Lock()

# Equipos conocidos por MAC (sin separadores), para mostrar qué hay conectado a cada puerto.
# EN: Known devices by MAC (no separators), to show what is connected to each port.
def _sw_hosts() -> dict:
    out = {}
    for ip, h in load_hosts().items():
        k = _mac_key(h.get("mac"))
        if k: out[k] = {"ip": ip, "name": h.get("alias") or h.get("hostname") or h.get("vendor") or ""}
    return out

def sw_manager():
    global _sw_mgr
    with _sw_lock:
        if _sw_mgr is None:
            _sw_mgr = swmod.Manager(DATA_DIR, hooks={"event": auth.record_event, "changed": auth.state_changed, "hosts": _sw_hosts}, log=log)
        return _sw_mgr

# AP Monitor: un gestor por proceso, como Switch Monitor. Los clientes se cruzan con los equipos conocidos por MAC (_sw_hosts).
# EN: AP Monitor: one manager per process, like Switch Monitor. Clients are matched to known devices by MAC (_sw_hosts).
_ap_mgr = None
_ap_lock = threading.Lock()
def ap_manager():
    global _ap_mgr
    with _ap_lock:
        if _ap_mgr is None:
            _ap_mgr = apmod.Manager(DATA_DIR, hooks={"event": auth.record_event, "changed": auth.state_changed, "hosts": _sw_hosts}, log=log)
        return _ap_mgr

# ─── Scanner ──────────────────────────────────────────────────────────────────
# Estado del escáner (para la barra de progreso), temporizador del próximo escaneo automático e intervalo actual.
# EN: Scanner state (for the progress bar), timer of the next automatic scan and current interval.
_scan_lock        = threading.Lock()
_scan_status      = {"running": False, "progress": 0, "total": 0,
                     "started": None, "finished": None, "error": None}
_scan_timer       = None
_saved            = {}
_current_interval = SCAN_INTERVAL
# Ajustes guardados y modo manual de una instalación nueva. Se ejecuta al arrancar (después de preparar la carpeta de datos), no al importar el módulo.
# EN: Saved settings and the manual mode of a fresh install. It runs at startup (after the data folder is prepared), not when the module is imported.
def init_runtime():
    global _saved, _current_interval, PIHOLE_PASS, PIHOLE_HOSTS
    _saved = load_config()
    _current_interval = _saved.get("scan_interval", SCAN_INTERVAL)
    # Instalación nueva (sin escaneos previos, sin intervalo guardado y sin SCAN_INTERVAL en el entorno): modo manual, no se escanea nada hasta que el usuario lo pida desde la página. Se guarda scan_interval=0 para que los reinicios no vuelvan al escaneo automático.
    # EN: Fresh install (no previous scan, no saved interval and no SCAN_INTERVAL in the environment): manual mode, nothing is scanned until the user asks from the page. scan_interval=0 is saved so restarts do not go back to automatic scanning.
    if "scan_interval" not in _saved and "SCAN_INTERVAL" not in os.environ and not DATA_FILE.exists():
        _current_interval = 0
        try:
            with _cfg_lock:
                _c = load_config(); _c["scan_interval"] = 0; save_config(_c)
        except Exception as _e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
            log.warning(f"could not save the default manual scan mode: {_e}")
    # Equipos descubiertos antes de que existiera el concepto de «conocido» cuentan como conocidos; solo los nuevos quedan sin revisar.
    # EN: Devices discovered before the "known" concept existed count as known; only new ones are left unreviewed.
    if "known_baseline" not in _saved:
        try:
            with _cfg_lock:
                _c = load_config(); _c.setdefault("known_baseline", int(time.time())); save_config(_c); _saved = _c
        except Exception as _e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
            log.warning(f"could not save the known-devices baseline: {_e}")
    # Cargar credenciales Pi-hole guardadas
    # Credenciales de Pi-hole guardadas desde la página; una variable de entorno tiene prioridad.
    # EN: Pi-hole credentials saved from the page; an environment variable takes priority.
    if not PIHOLE_PASS and _saved.get("pihole_pass"):
        PIHOLE_PASS = _saved["pihole_pass"]
    if _saved.get("pihole_hosts"):
        PIHOLE_HOSTS = _saved["pihole_hosts"]


# Escaneo completo (o de una sola IP). Reserva el escaneo de forma atómica para que dos disparos no corran a la vez, recorre las IP con un pool de hilos y mezcla cada resultado con lo ya conocido:
# conserva alias, tipo y SO editados a mano, MAC/fabricante previos y el historial de conexión/desconexión. Guarda cada 20 equipos y al final. Pase lo que pase deja el estado en «no corriendo» y rearma el temporizador.
# EN: Full scan (or of a single IP). It reserves the scan atomically so two triggers cannot run at once, walks the IPs with a thread pool and merges each result with what is already known:
#     it keeps hand-edited alias, type and OS, previous MAC/vendor and the connect/disconnect history. It saves every 20 devices and at the end. Whatever happens it leaves the state as "not running" and re-arms the timer.
# Anota en la línea de tiempo del Resumen lo que cambió en un escaneo: hosts nuevos, que volvieron o que dejaron de responder.
# El primer escaneo se resume en una sola línea; si hay más de 5 cambios del mismo tipo se agrupan en un evento.
# EN: Record on the Overview timeline what a scan changed: new hosts, hosts back or no longer answering.
#     The first scan is summarised in one line; more than 5 changes of the same kind are grouped into one event.
def _record_scan_events(changes, first_inventory, online, single_ip=None):
    try:
        if first_inventory:
            if online: auth.record_event("net", "info", f"First scan: {online} hosts found", "net_first", n=online)
            return
        label = {"new": ("warn", "New device"), "up": ("info", "Back online"), "down": ("info", "Went offline")}
        for kind in ("new", "up", "down"):
            items = [(ip, h) for k, ip, h in changes if k == kind]
            if not items: continue
            lv, txt = label[kind]
            if len(items) > 5:
                auth.record_event("net", lv, f"{txt}: {len(items)} hosts", f"net_{kind}_n", n=len(items))
                continue
            for ip, h in items:
                name = h.get("alias") or h.get("hostname") or ""
                extra = h.get("vendor") or "" if kind == "new" else ""
                auth.record_event("net", lv, f"{txt}: {ip}" + (f" ({name})" if name else "") + (f" {extra}" if extra else ""),
                                  f"net_{kind}", ip=ip, n=name, v=extra)
    except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
        log.debug(f"scan events: {e}")

# Elimina los equipos que llevan más de `days` días sin responder (0 = nunca). Se usa la última vez que se vieron conectados.
# EN: Remove devices that have not answered for more than `days` days (0 = never). Uses the last time they were seen online.
def purge_offline(hosts: dict, days: int, now: float | None = None) -> list:
    if not days or days < 1: return []
    now = now or time.time()
    gone = [ip for ip, h in hosts.items()
            if isinstance(h, dict) and not h.get("online") and isinstance(h.get("last_seen"), (int, float)) and now - h["last_seen"] > days * 86400]
    for ip in gone: del hosts[ip]
    return gone

def purge_after_scan(hosts: dict, days: int, now: float | None = None) -> list:
    """ES: si no respondió ningún equipo, probablemente fue la red del servidor: no se purga nada.
    EN: if no device answered, it was probably the server's own network: nothing is purged."""
    if not any(h.get("online") for h in hosts.values() if isinstance(h, dict)): return []
    return purge_offline(hosts, days, now)

def name_offline_hosts(hosts: dict, limit: int = 60) -> int:
    """ES: los equipos apagados no responden al ping y por eso el escaneo nunca les pedía el nombre (por ejemplo la interfaz AMT de un servidor
    apagado). Aquí se les pone el nombre de Pi-hole (lo definido por el administrador gana) o, si no tienen ninguno, el del DNS. Devuelve cuántos cambió.
    EN: powered-off devices do not answer ping, so the scan never asked for their name (for example the AMT interface of a switched-off server).
    Here they get the Pi-hole name (what the administrator defined wins) or, if they have none, the DNS one. Returns how many it changed."""
    with _hosts_lock:
        todo = [(ip, h.get("hostname", "")) for ip, h in hosts.items() if isinstance(h, dict) and not h.get("online")]
    found, asked = {}, 0
    for ip, cur in todo:
        n = pihole_lookup(ip).get("hostname", "")
        if not n and not cur and asked < limit:
            asked += 1; n = resolve_name(ip)
        if n and n != cur: found[ip] = n
    with _hosts_lock:
        for ip, n in found.items():
            if ip in hosts and isinstance(hosts[ip], dict) and not hosts[ip].get("online"): hosts[ip]["hostname"] = n
    return len(found)

def run_scan(network: str | None = None, single_ip: str | None = None):
    global _live_hosts
    with _scan_lock:                      # reserve the scan atomically: two triggers can't both start
        if _scan_status["running"]:
            return
        _scan_status.update({"running": True, "progress": 0, "total": 0,
                             "started": int(time.time()), "finished": None, "error": None})
    try:
        if single_ip:
            ips = [ipaddress.ip_address(single_ip)]
        else:
            ips = list(ipaddress.ip_network(network or NETWORK, strict=False).hosts())
        with _hosts_lock:
            hosts = load_hosts()
            _live_hosts = hosts
            if hw.sync_profiles(hosts, mac_profiles()): save_profiles()       # keep what was edited by hand before a device's IP is reused
        refresh_snmp()
        if PIHOLE_PASS and time.time() - _pihole_ts > 60:        # names changed in Pi-hole show up in this very scan
            try: refresh_pihole_cache()
            except Exception as e: log.debug(f"Pi-hole refresh: {e}")  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
        oui_maybe_update()
    except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
        log.error(f"Scan setup failed: {e}")
        with _hosts_lock: _live_hosts = None
        _scan_status.update({"running": False, "error": str(e), "finished": int(time.time())})
        if not single_ip: _schedule_next_scan()
        return

    _scan_status.update({"total": len(ips)})
    log.info(f"Starting scan: {len(ips)} hosts in {network or NETWORK}")
    _sec_events = []                     # MAC changes and new ports found by this scan
    _scan_events = []                    # changes found by this scan: ("new"|"up"|"down", ip, host)
    first_inventory = not hosts          # first scan ever: every host is "new", so it is summarised instead

    # Trabajo de cada hilo del pool: escanear una IP.
    # EN: Job of each pool thread: scan one IP.
    def scan_one(ip):
        return str(ip), scan_host(str(ip))

    try:
        completed = 0
        _last_save = 0.0
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futures = {ex.submit(scan_one, ip): ip for ip in ips}
            for future in as_completed(futures):
                completed += 1
                _scan_status["progress"] = completed
                found = False
                try:
                    ip_str, result = future.result()
                    found = bool(result)
                    with _hosts_lock:
                        if result:
                            existing = hosts.get(ip_str, {})
                            is_new = ip_str not in hosts
                            result["first_seen"] = existing.get("first_seen", result["first_seen"])
                            # Lo editado a mano solo se hereda si es el mismo equipo (misma MAC o sin MAC); si la MAC tiene perfil, manda el perfil.
                            # EN: What was edited by hand is inherited only by the same device (same MAC or no MAC); a MAC with a profile uses the profile.
                            inherit = hw.same_device(existing, result)
                            result["alias"]      = existing.get("alias", "") if inherit else ""
                            # Marcar como "nuevo" si nunca se vio antes o apareció en últimas 48h
                            new_threshold = int(time.time()) - 48 * 3600
                            result["new_device"] = is_new or (result["first_seen"] > new_threshold and is_new)
                            # Respetar latencia anterior si ahora no hay datos
                            if result.get("latency", 0) == 0 and existing.get("latency", 0) > 0:
                                result["latency"] = existing["latency"]
                            # Keep MAC/vendor from earlier scans when this one found none
                            for k in ("mac", "vendor"):
                                if not result.get(k) and existing.get(k):
                                    result[k] = existing[k]
                            # Keep manually chosen device type
                            if inherit and existing.get("type_manual"):
                                result["device_type"] = existing.get("device_type", result["device_type"])
                                result["type_manual"] = True
                            # Respetar OS editado manualmente
                            if inherit and existing.get("os_manual"):
                                result["os"]        = existing["os"]
                                result["os_manual"] = True
                            # Lo editado a mano y las marcas de este módulo sobreviven al escaneo
                            for k in ("group", "known", "watch", "mac_prev", "mac_changed", "macs_seen"):
                                if k in existing and k not in result and (inherit or k != "group"): result[k] = existing[k]
                            result["ports_seen"], newp = hw.port_news(existing, result)
                            if existing and not first_inventory:
                                mc = hw.mac_change(existing, result)
                                if mc:
                                    result["mac_prev"], result["mac_changed"] = mc["old"], int(time.time())
                                    _sec_events.append(("mac", ip_str, result, mc))
                                if newp: _sec_events.append(("port", ip_str, result, newp))
                            result["macs_seen"] = hw.macs_seen(existing, result)
                            # Historial de disponibilidad: registrar evento si cambió estado
                            history = existing.get("uptime_history", [])
                            was_online = existing.get("online", False)
                            if not was_online and result["online"]:
                                history.append({"ts": int(time.time()), "event": "up"})
                            history = history[-200:]  # max 200 eventos
                            result["uptime_history"] = history
                            hosts[ip_str] = result
                            _flaky_check(ip_str, result)
                            if is_new:
                                _scan_events.append(("new", ip_str, result))
                            elif not was_online and result["online"]:
                                _scan_events.append(("up", ip_str, result))
                            log.debug(f"[{completed}/{len(ips)}] {ip_str} → {result['os']} | TTL={result['ttl']} | {len(result['ports'])} puertos")
                        else:
                            if ip_str in hosts:
                                if hosts[ip_str].get("online"):  # was online, now offline
                                    _scan_events.append(("down", ip_str, hosts[ip_str]))
                                    history = hosts[ip_str].get("uptime_history", [])
                                    history.append({"ts": int(time.time()), "event": "down"})
                                    hosts[ip_str]["uptime_history"] = history[-200:]
                                    _flaky_check(ip_str, hosts[ip_str])
                                hosts[ip_str]["online"] = False
                                hosts[ip_str]["last_seen_offline"] = int(time.time())
                except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
                    log.error(f"Scan error: {e}")

                # Guardado parcial: si el servicio se corta a mitad de escaneo, no se pierde todo. Además, cada equipo encontrado se guarda enseguida (como máximo una vez cada 2 s) para que la página vaya mostrando la lista mientras el escaneo avanza, sin esperar a que termine toda la red.
                # EN: Partial save: if the service stops mid-scan, not everything is lost. In addition, each device found is saved right away (at most once every 2 s) so the page fills the list as the scan advances, without waiting for the whole network to finish.
                if (found and time.time() - _last_save >= 2) or completed % 20 == 0:
                    save_hosts(hosts); _last_save = time.time()

        try: name_offline_hosts(hosts)
        except Exception as e: log.debug(f"offline names: {e}")  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
        with _hosts_lock:
            try:
                gone = purge_after_scan(hosts, int(load_config().get("purge_days", 0) or 0))
                if gone: log.info(f"Removed {len(gone)} devices offline for too long")
            except Exception as e: log.debug(f"purge: {e}")  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
            if hw.sync_profiles(hosts, mac_profiles()): save_profiles()
            save_hosts(hosts)
            _live_hosts = None
        online = sum(1 for h in hosts.values() if h.get("online"))
        _record_scan_events(_scan_events, first_inventory, online, single_ip)
        _record_security_events(_sec_events)
        _scan_status.update({"running": False, "finished": int(time.time())})
        log.info(f"Scan finished: {online} hosts online out of {len(ips)} scanned")

    except BaseException as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
        with _hosts_lock: _live_hosts = None
        _scan_status.update({"running": False, "error": str(e), "finished": int(time.time())})
        log.error(f"Scan failed: {e}")
    finally:
        with _hosts_lock: _live_hosts = None
        _scan_status["running"] = False                   # never leave the scanner "running"
        if not single_ip:                                 # a one-host rescan must not stack another timer
            _schedule_next_scan()

# Seguridad y estabilidad de cada equipo: cambio de MAC en una IP conectada, puertos que nunca había mostrado y equipos que se caen seguido.
# EN: Security and stability of each device: MAC change on an online IP, ports it had never shown and devices that drop often.
_PORT_TXT = lambda ports: ", ".join(f"{p} {PORT_NAMES.get(p, '')}".strip() + (" ⚠" if p in hw.RISKY else "") for p in ports[:6])

def _record_security_events(items):
    if not items: return
    macs = [i for i in items if i[0] == "mac"]; ports = [i for i in items if i[0] == "port"]
    try:
        for _, ip, h, mc in macs[:5]:
            auth.record_event("net", "warn", f"MAC changed on {ip}: {mc['old']} → {mc['new']}", "net_mac_changed", ip=ip, n=h.get("alias") or h.get("hostname") or "", a=str(mc["old"]), b=str(mc["new"]))
        if len(macs) > 5: auth.record_event("net", "warn", f"MAC changed on {len(macs)} hosts", "net_mac_changed_n", n=len(macs))
        for _, ip, h, newp in ports[:8]:
            risky = any(p in hw.RISKY for p in newp)
            auth.record_event("net", "warn" if risky else "info", f"New open port on {ip}: {_PORT_TXT(newp)}", "net_port_new", ip=ip, n=h.get("alias") or h.get("hostname") or "", p=_PORT_TXT(newp))
        if len(ports) > 8: auth.record_event("net", "info", f"New open ports on {len(ports)} hosts", "net_port_new_n", n=len(ports))
    except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
        log.debug(f"security events: {e}")

FLAKY_DROPS = 4              # drops in 24 h that make a device "unstable"
def _flaky_check(ip, h):
    try:
        now = int(time.time())
        n = sum(1 for e in h.get("uptime_history", []) if e.get("event") == "down" and e.get("ts", 0) >= now - 86400)
        ch = auth.state_changed(f"net-flaky:{ip}", "flaky" if n >= FLAKY_DROPS else "ok")
        if ch and ch[1] == "flaky":
            auth.record_event("net", "warn", f"{ip} dropped {n} times in 24 h", "net_flaky", ip=ip, n=h.get("alias") or h.get("hostname") or "", c=n)
    except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
        log.debug(f"flaky check: {e}")

# ─── Equipos vigilados ────────────────────────────────────────────────────────
# Los equipos marcados con «vigilar» se sondean cada WATCH_EVERY s (mucho más seguido que el escaneo completo): cada resultado guarda
# su latencia, y tras 2 fallos seguidos se anota un evento crítico (y otro al volver). El estado vive en memoria; la latencia, en la base.
# EN: Devices marked "watch" are probed every WATCH_EVERY s (far more often than the full scan): each result stores its latency,
#     and after 2 failures in a row a critical event is recorded (and another when it is back). State lives in memory; latency in the database.
_watch: dict = {}            # ip -> {"fails", "down", "since", "rtt", "ts"}

def _watch_round():
    now = int(time.time())
    try: hosts = load_hosts()
    except (OSError, ValueError): return
    ips = [ip for ip, h in hosts.items() if isinstance(h, dict) and h.get("watch")][:WATCH_MAX]
    for ip in list(_watch):
        if ip not in ips: _watch.pop(ip, None)
    rows = []
    results = {}
    def one(ip): results[ip] = ping_ttl(ip)
    th = [threading.Thread(target=one, args=(ip,), daemon=True) for ip in ips]
    for t in th: t.start()
    for t in th: t.join(15)
    for ip in ips:
        alive, _ttl, ms = results.get(ip, (False, 0, 0.0))
        w = _watch.setdefault(ip, {"fails": 0, "down": False, "since": None, "rtt": None, "ts": now})
        w["ts"] = now
        rows.append((ip, now, float(ms) if alive else None, 1 if alive else 0))
        if alive:
            w["fails"], w["rtt"] = 0, ms
            if w["down"]:
                w["down"], w["since"] = False, None
        else:
            w["fails"] += 1
            if w["fails"] >= 2 and not w["down"]:
                w["down"], w["since"] = True, now - int(WATCH_EVERY)
        h = hosts.get(ip, {})
        ch = auth.state_changed(f"net-watch:{ip}", "down" if w["down"] else "up")
        nm = h.get("alias") or h.get("hostname") or ""
        if ch and ch[1] == "down": auth.record_event("net", "crit", f"Watched device {ip}{' (' + nm + ')' if nm else ''} is not responding", "net_watch_down", ip=ip, n=nm)
        elif ch: auth.record_event("net", "info", f"Watched device {ip}{' (' + nm + ')' if nm else ''} is responding again", "net_watch_up", ip=ip, n=nm)
    if rows:
        try:
            c = auth.metrics_conn()
            try: c.executemany("INSERT OR REPLACE INTO net_latency (ip,ts,ms,ok) VALUES (?,?,?,?)", rows); c.commit()
            finally: c.close()
        except Exception as e: log.warning(f"could not store the watch samples: {e}")  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running

def _watch_loop():
    last_prune = 0
    while True:
        t0 = time.time()
        try:
            _watch_round()
            if t0 - last_prune > 3600:
                last_prune = t0
                c = auth.metrics_conn()
                try: c.execute("DELETE FROM net_latency WHERE ts < ?", (int(t0) - LAT_KEEP,)); c.commit()
                finally: c.close()
        except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
            log.warning(f"watch round: {e}")
        time.sleep(max(5.0, WATCH_EVERY - (time.time() - t0)))

def start_watch():
    if WATCH_EVERY > 0: threading.Thread(target=_watch_loop, daemon=True, name="net-watch").start()

def latency_points(ip, secs):
    now = int(time.time())
    c = auth.metrics_conn()
    try: rows = c.execute("SELECT ts,ms,ok FROM net_latency WHERE ip=? AND ts>=? ORDER BY ts", (ip, now - secs)).fetchall()
    finally: c.close()
    return [(r[0], r[1], r[2]) for r in rows]

# Arma el único temporizador de escaneo automático (cancela el anterior). Con intervalo 0 el modo es manual.
# EN: Arm the single automatic-scan timer (cancelling the previous one). With interval 0 the mode is manual.
def _schedule_next_scan():
    """(Re)arm the single automatic-scan timer."""
    global _scan_timer
    with _scan_lock:
        if _scan_timer:
            _scan_timer.cancel(); _scan_timer = None
        if _current_interval > 0:
            _scan_timer = threading.Timer(
                _current_interval,
                lambda: threading.Thread(target=run_scan, daemon=True).start()
            )
            _scan_timer.daemon = True
            _scan_timer.start()
            log.info(f"Next scan in {_current_interval//60} minutes")
        else:
            log.info("Auto-scan disabled (manual mode)")

# Al arrancar: carga la caché de Pi-hole y lanza el primer escaneo en segundo plano.
# EN: On startup: load the Pi-hole cache and launch the first scan in the background.
def start_auto_scan():
    # Cargar cache de Pi-hole antes del primer escaneo, y después mantenerla al día. / EN: Load the Pi-hole cache before the first scan, then keep it fresh.
    if PIHOLE_PASS:
        threading.Thread(target=refresh_pihole_cache, daemon=True).start()
    threading.Thread(target=_pihole_loop, daemon=True, name="net-pihole").start()
    # Con intervalo 0 (modo manual) no se escanea al arrancar: solo cuando el usuario lo pide.
    # EN: With interval 0 (manual mode) nothing is scanned at startup: only when the user asks.
    if _current_interval > 0:
        threading.Thread(target=run_scan, daemon=True).start()
    else:
        log.info("Auto-scan disabled (manual mode): no scan at startup")

# ─── Health ───────────────────────────────────────────────────────────────────
# Chequeos de salud de Net Monitor: archivos de datos, escáner (¿atascado más de 2 h?) y que el temporizador automático esté armado y al día.
# EN: Net Monitor health checks: data files, scanner (stuck for more than 2 h?) and that the automatic timer is armed and up to date.
def health_report(detailed=False):
    c = auth.check_common()
    c["hosts_file"]  = auth.check_file(DATA_FILE)
    c["config_file"] = auth.check_file(CONF_FILE)
    now = time.time(); st = dict(_scan_status)
    if st.get("running"):
        age = now - (st.get("started") or now)
        c["scanner"] = (auth.chk(auth.FAIL, f"scan running for {int(age)} s ({st.get('progress')}/{st.get('total')})")
                        if age > 7200 else auth.chk(auth.OK, f"scanning {st.get('progress')}/{st.get('total')}"))
    elif st.get("error"):
        c["scanner"] = auth.chk(auth.WARN, f"last scan failed: {st['error']}")
    else:
        c["scanner"] = auth.chk(auth.OK, "idle")
    iv = _current_interval
    if iv > 0:
        t = _scan_timer
        armed = (t is not None and t.is_alive()) or st.get("running")
        fin = st.get("finished")
        if not armed:
            c["auto_scan"] = auth.chk(auth.FAIL, "auto-scan is enabled but no timer is armed")
        elif fin and now - fin > 2 * iv + 600:
            c["auto_scan"] = auth.chk(auth.WARN, f"last scan finished {int(now - fin)} s ago (interval {iv} s)")
        else:
            c["auto_scan"] = auth.chk(auth.OK, f"every {iv} s")
    else:
        c["auto_scan"] = auth.chk(auth.OK, "manual mode")
    try:
        cfgs = [x for x in sw_manager().list_config()["switches"] if x.get("enabled", True)]
        if cfgs:
            st = {x["id"]: x for x in sw_manager().state()["switches"]}
            bad = [x["name"] for x in cfgs if not st.get(x["id"], {}).get("online")]
            c["switches"] = (auth.chk(auth.WARN, f"{len(bad)} of {len(cfgs)} switches unreachable: {', '.join(bad)[:120]}") if bad
                             else auth.chk(auth.OK, f"{len(cfgs)} switches reachable"))
    except Exception as e:  # noqa: BLE001 - el error queda guardado y se muestra / the error is kept and shown
        c["switches"] = auth.chk(auth.WARN, f"switch monitor: {str(e)[:100]}")
    try:
        aps = [a for a in ap_manager().state()["aps"] if not a["paused"]]
        if aps:
            bad = [a["name"] for a in aps if a["down"]]
            c["access_points"] = (auth.chk(auth.WARN, f"{len(bad)} of {len(aps)} access points unreachable: {', '.join(bad)[:120]}") if bad
                                  else auth.chk(auth.OK, f"{len(aps)} access points"))
    except Exception as e:  # noqa: BLE001 - el error queda guardado y se muestra / the error is kept and shown
        c["access_points"] = auth.chk(auth.WARN, f"AP monitor: {str(e)[:100]}")
    return auth.health_reply("net", c, detailed)

# ─── HTTP Handler ─────────────────────────────────────────────────────────────
# Manejador HTTP. Cada petición se atiende en su propio hilo.
# EN: HTTP handler. Each request is served in its own thread.
class H(auth.Audited, BaseHTTPRequestHandler):
    AUDIT_MODULE = "net"          # accepted changes go to the audit log (auth.Audited)
    timeout = 30      # a stalled client must not hold a thread forever
    def log_message(self, fmt, *a):
        # send_error() llega aquí con (código, mensaje) y un 501 de HEAD trae el mensaje en a[1]: solo se registra un código numérico.
        # EN: send_error() arrives here with (code, message) and a HEAD 501 carries the message in a[1]: only a numeric code is logged.
        c = str(a[1]) if len(a) > 1 else ""
        if c.isdigit() and int(c) >= 400: log.warning(f"{self.client_address[0]} {c}")

    def _json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers(); self.wfile.write(body)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n < 0 or n > 8192: return None
            d = json.loads(self.rfile.read(n)) if n else {}
            return d if isinstance(d, dict) else None      # EN: a list/number would crash the handlers (500); reject it (400)
        except (ValueError, TypeError, OSError, RecursionError): return None

    def _tok(self):
        return auth.token_from_request(dict(self.headers), self.headers.get("Cookie", ""))

    def _file(self, path, mime):
        try:
            c = Path(path).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(c)))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.end_headers(); self.wfile.write(c)
        except FileNotFoundError: self._json(404, {"error": "Not found"})

    # GET: página, versión y salud son públicos; el resto exige sesión con Net «readonly».
    # Rutas: /api/hosts, /api/snmp, /api/oui, /api/scan/status, /api/config, /api/me.
    # EN: GET: page, version and health are public; the rest requires a session with Net "readonly".
    #     Routes: /api/hosts, /api/snmp, /api/oui, /api/scan/status, /api/config, /api/me.
    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        tok  = self._tok()
        if auth.serve_asset(self, STATIC_DIR, path): return   # .js / .css de la página

        if path in ("/", "/index.html"):
            return self._file(STATIC_DIR / "index.html", "text/html; charset=utf-8")

        if path == "/api/version":     # shown in the page footer; only with a session (or from this machine)
            return self._json(200, {"version": auth.version()} if (auth.get_session(tok) or auth.is_local_request(self)) else {})
        if path == "/api/health":      # public: levels only; details need a valid session
            code, body = health_report(auth.health_mode(self, tok))
            return self._json(code, body)

        if not auth.check_permission(tok, "net", "readonly"):
            return self._json(401, {"error": "Unauthorized"})

        # Lista de equipos con el estado del escaneo. Si el usuario tiene acceso a WOL, marca los que ya están configurados allí.
        # EN: List of devices with the scan state. If the user has WOL access, it marks the ones already configured there.
        if path == "/api/hosts":
            hosts = load_hosts()
            out = list(hosts.values())
            if auth.check_permission(tok, "wol", "readonly"):
                wol = _wol_macs()
                for h in out:
                    k = _mac_key(h.get("mac"))
                    if k and k in wol: h["wol"] = True
            now = int(time.time()); base = load_config().get("known_baseline")
            # Switch y puerto de cada equipo según las tablas MAC de Switch Monitor. / EN: Switch and port of each device from the Switch Monitor MAC tables.
            mgr = _sw_mgr
            loc = mgr.locate() if mgr is not None else {}
            for h in out:
                h["known"] = hw.known(h, base)
                sp = loc.get(_mac_key(h.get("mac")))
                if sp: h["swport"] = sp
                if h.get("watch"):
                    w = _watch.get(h.get("ip"))
                    h["watch_state"] = {"down": bool(w and w["down"]), "since": w and w["since"], "rtt": w and w["rtt"]} if w else None
                hist = h.get("uptime_history") or []
                h["conn"] = hw.conn_stats(hist, h.get("first_seen"), h.get("online"), now)
                h["week"] = hw.week_bar(hist, h.get("first_seen"), h.get("online"), now) if h["conn"]["7d"]["observed"] >= 3600 else []
                h["unstable"] = h["conn"]["7d"]["drops"] >= FLAKY_DROPS * 2
            self._json(200, {
                "hosts":   out,
                "scan":    _scan_status,
                "network": NETWORK,
                "switches": bool(mgr is not None and mgr.cfg.get("switches")),
                "pihole":  pihole_state(auth.check_permission(tok, "net", "admin")),
            })
        # Latencia de un equipo vigilado: puntos (reducidos a ~300) y resumen. Parámetros: ip y range (1d, 7d, 30d).
        # EN: Latency of a watched device: points (reduced to ~300) and a summary. Parameters: ip and range (1d, 7d, 30d).
        elif path == "/api/hosts/latency":
            q = parse_qs(urlparse(self.path).query)
            ip = q.get("ip", [""])[0]; rng = q.get("range", ["1d"])[0]
            if rng not in ("1d", "7d", "30d") or not re.fullmatch(r"[0-9.]{7,15}", ip): return self._json(400, {"error": "Invalid request"})
            pts = latency_points(ip, {"1d": 86400, "7d": 604800, "30d": 2592000}[rng])
            step = max(1, -(-len(pts) // 300)); out = []
            for i in range(0, len(pts), step):
                g = pts[i:i + step]; v = [m for _, m, ok in g if ok and m is not None]
                out.append({"ts": g[len(g) // 2][0], "ms": round(sum(v) / len(v), 1) if v else None, "fail": sum(1 for _, _, ok in g if not ok)})
            return self._json(200, {"ip": ip, "range": rng, "points": out, "summary": hw.latency_summary(pts)})
        # Switch Monitor: estado de todos los switches, resumen para el Resumen, configuración (sin secretos) e historial.
        # EN: Switch Monitor: state of all switches, summary for the Overview, configuration (no secrets) and history.
        elif path == "/api/switches":
            self._json(200, sw_manager().state())
        elif path == "/api/switches/summary":
            self._json(200, sw_manager().summary())
        elif path == "/api/switches/macs":
            self._json(200, sw_manager().macs())
        elif path == "/api/switches/totals":
            self._json(200, sw_manager().totals())
        elif path == "/api/switches/config":
            self._json(200, sw_manager().list_config())
        # AP Monitor: estado de los AP (el número de serie solo con su permiso) y configuración sin claves (admin).
        # EN: AP Monitor: AP state (serial number only with its permission) and configuration without passwords (admin).
        elif path == "/api/aps":
            self._json(200, ap_manager().state(serials=auth.can_see_serials(tok)))
        elif path == "/api/aps/config":
            if not auth.check_permission(tok, "net", "admin"):
                return self._json(403, {"error": "Admin permission required"})
            self._json(200, ap_manager().list_config())
        elif re.fullmatch(r"/api/switches/[a-z0-9-]+/history", path):
            q = parse_qs(urlparse(self.path).query)
            rng = (q.get("range") or ["1d"])[0]
            port = (q.get("port") or [None])[0]
            if rng not in ("1h", "1d", "1w", "1mo", "all") or (port is not None and not port.isdigit()):
                return self._json(400, {"error": "Invalid range or port"})
            self._json(200, sw_manager().history(path.split("/")[3], rng, port))
        elif path == "/api/snmp":
            with _snmp_lock:
                st = dict(_snmp_status)
            self._json(200, {"config": snmp_config(), "available": bool(shutil.which("snmpwalk")), "status": st})

        elif path == "/api/oui":
            _load_oui()
            self._json(200, {"count": _oui_status["count"], "source": _oui_status["source"],
                             "updated": _oui_status["ts"], "error": _oui_status["error"],
                             "auto": load_config().get("oui", {}).get("auto", True)})

        elif path == "/api/scan/status":
            self._json(200, _scan_status)

        # Configuración de Pi-hole y del intervalo.
        # EN: Pi-hole and interval configuration.
        elif path == "/api/config":
            cfg = load_config()
            self._json(200, {
                "scan_interval":   _current_interval,
                "purge_days":      int(cfg.get("purge_days", 0) or 0),
                "network":         NETWORK,
                "pihole_hosts":    PIHOLE_HOSTS,
                "pihole_enabled":  bool(PIHOLE_PASS or cfg.get("pihole_pass")),
                "pihole_cache_ts": _pihole_ts,
                "pihole_entries":  len(_pihole_cache),
                "pihole_diag":     dict(_pihole_diag),
            })

        elif path == "/api/me":
            sess = auth.get_session(tok)
            self._json(200, {"username": sess["username"],
                              "permissions": sess["permissions"],
                      "disabled": auth.disabled_modules()} if sess else {})
        else:
            self._json(404, {"error": "Not found"})

    # POST: login/logout, iniciar escaneo y, solo para admin, OUI, SNMP, Pi-hole, editar/borrar equipos e intervalo.
    # Orden: login (público) → exigir sesión → rutas protegidas.
    # EN: POST: login/logout, start scan and, for admin only, OUI, SNMP, Pi-hole, edit/delete devices and interval.
    #     Order: login (public) → require a session → protected routes.
    def do_POST(self):
        if auth.cross_origin(self.headers): return self._json(403, {"error": "Cross-origin request blocked"})
        path = urlparse(self.path).path.rstrip("/")
        tok  = self._tok()
        body = self._body()
        if body is None: return self._json(400, {"error": "Invalid request body"})

        # Login con límite de intentos (auth.login); la cookie es HttpOnly y SameSite=Strict.
        # EN: Login with attempt limiting (auth.login); the cookie is HttpOnly and SameSite=Strict.
        if path == "/api/login":
            r, err = auth.login_session(self, body.get("username", ""), body.get("password", ""), body.get("remember"), body.get("code"))   # the service checks the password and opens the session
            if not r: return self._json(err[0], {"error": err[1]})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie",
                auth.session_cookie(r["token"], r["ttl"]))
            br = json.dumps({"ok": True, "username": r["username"],
                             "permissions": r["permissions"],
                             "must_change_password": r["must_change_password"]}).encode()
            self.send_header("Content-Length", str(len(br)))
            self.end_headers(); self.wfile.write(br); return

        if path == "/api/logout":
            auth.delete_session(tok); return self._json(200, {"ok": True})

        if not auth.check_permission(tok, "net", "readonly"):
            return self._json(401, {"error": "Unauthorized"})

        # Inicia un escaneo completo o de una sola IP (409 si ya hay uno corriendo).
        # EN: Start a full scan or one of a single IP (409 if one is already running).
        if path == "/api/scan/start":
            if not auth.check_permission(tok, "net", "execute"):
                return self._json(403, {"error": "Execute permission required"})
            if _scan_status["running"]:
                return self._json(409, {"error": "Scan already running"})
            single = str(body.get("ip") or "").strip() or None
            if single:
                try: ip_obj = ipaddress.ip_address(single)
                except ValueError: return self._json(400, {"error": "Invalid IP"})
                # Solo equipos de la red escaneada: así el servidor no sirve para sondear Internet ni ella misma (127.0.0.1, 169.254.x).
                # EN: Only hosts of the scanned network: so the server cannot be used to probe the Internet or itself (127.0.0.1, 169.254.x).
                if ip_obj.version != ipaddress.ip_network(NETWORK, strict=False).version or ip_obj not in ipaddress.ip_network(NETWORK, strict=False):
                    return self._json(400, {"error": "IP outside the scanned network"})
            threading.Thread(target=run_scan, kwargs={"single_ip": single}, daemon=True).start()
            self._json(200, {"ok": True, "message": single or NETWORK})

        # OUI: activar/desactivar la actualización automática o forzar la descarga ahora (admin).
        # EN: OUI: enable/disable the automatic update or force the download now (admin).
        elif path in ("/api/oui", "/api/oui/update"):
            if not auth.check_permission(tok, "net", "admin"):
                return self._json(403, {"error": "Admin permission required"})
            if path == "/api/oui":
                with _cfg_lock:
                    cfg = load_config(); cfg.setdefault("oui", {})["auto"] = bool(body.get("auto", True))
                    save_config(cfg)
                return self._json(200, {"ok": True})
            try:
                res = oui_update(); _oui_status["error"] = ""
                return self._json(200, {"ok": True, **res})
            except Exception as e:  # noqa: BLE001 - error de la petición: se responde sin caer / request error: answered without crashing
                _oui_status["error"] = str(e)[:200]
                return self._json(502, {"error": str(e)[:200]})

        # Switch Monitor: «actualizar ahora» (cualquiera con acceso a Net) y, solo admin, guardar, borrar, probar, etiquetar puertos,
        # dar por revisada una velocidad baja y cambiar el intervalo. Las contraseñas nunca se devuelven.
        # EN: Switch Monitor: "refresh now" (anyone with Net access) and, admin only, save, delete, test, label ports, acknowledge a
        #     low speed and change the interval. Passwords are never returned.
        elif path == "/api/switches/refresh":
            return self._json(200, {"ok": True, "n": sw_manager().refresh(body.get("id") or None)})
        elif path.startswith("/api/switches/"):
            if not auth.check_permission(tok, "net", "admin"):
                return self._json(403, {"error": "Admin permission required"})
            m, act = sw_manager(), path[len("/api/switches/"):]
            try:
                if act == "save":
                    return self._json(200, {"ok": True, "switch": m.save_switch(body)})
                if act == "delete":
                    m.delete_switch(str(body.get("id") or ""))
                    return self._json(200, {"ok": True})
                if act == "test":
                    return self._json(200, m.test(body))
                if act == "port":
                    m.set_port_meta(str(body.get("id") or ""), body.get("port"), body.get("label", ""), bool(body.get("uplink")), bool(body.get("watch")),
                                    body.get("mute") is True)
                    return self._json(200, {"ok": True})
                if act == "speedack":
                    m.ack_speed(str(body.get("id") or ""), body.get("port"))
                    return self._json(200, {"ok": True})
                if act == "poll":
                    m.set_poll(body.get("seconds"))
                    return self._json(200, {"ok": True})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:  # noqa: BLE001 - error de la petición: se responde sin caer / request error: answered without crashing
                log.warning(f"switches/{act}: {e}")
                return self._json(502, {"error": f"{type(e).__name__}: {e}"[:200]})
            return self._json(404, {"error": "Not found"})

        # AP Monitor: «actualizar ahora» (cualquiera con acceso a Net) y, solo admin, guardar, borrar, probar y cambiar el intervalo.
        # EN: AP Monitor: "refresh now" (anyone with Net access) and, admin only, save, delete, test and change the interval.
        elif path == "/api/aps/refresh":
            return self._json(200, {"ok": True, "n": ap_manager().refresh()})
        elif path.startswith("/api/aps/"):
            if not auth.check_permission(tok, "net", "admin"):
                return self._json(403, {"error": "Admin permission required"})
            m, act = ap_manager(), path[len("/api/aps/"):]
            try:
                if act == "save":
                    return self._json(200, {"ok": True, "ap": m.save(body)})
                if act == "delete":
                    m.delete(str(body.get("id") or ""))
                    return self._json(200, {"ok": True})
                if act == "test":
                    return self._json(200, m.test(body))
                if act == "poll":
                    m.set_poll(body.get("seconds"))
                    return self._json(200, {"ok": True})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:  # noqa: BLE001 - error de la petición: se responde sin caer / request error: answered without crashing
                log.warning(f"aps/{act}: {e}")
                return self._json(502, {"error": str(e)[:200] if isinstance(e, apmod.APError) else f"{type(e).__name__}: {e}"[:200]})
            return self._json(404, {"error": "Not found"})

        # SNMP: guardar la configuración o solo probarla sin guardar (admin).
        # EN: SNMP: save the configuration or only test it without saving (admin).
        elif path in ("/api/snmp", "/api/snmp/test"):
            if not auth.check_permission(tok, "net", "admin"):
                return self._json(403, {"error": "Admin permission required"})
            try:
                cfg = snmp_validate(body, snmp_config(include_secrets=True))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            if path == "/api/snmp/test":
                if not cfg["host"]:
                    return self._json(400, {"error": "Host required"})
                try:
                    res = snmp_fetch_arp(cfg)
                except Exception as e:  # noqa: BLE001 - error de la petición: se responde sin caer / request error: answered without crashing
                    return self._json(502, {"error": str(e)})
                sample = [{"ip": k, "mac": v} for k, v in list(res.items())[:5]]
                return self._json(200, {"ok": True, "count": len(res), "sample": sample})
            with _cfg_lock:
                allcfg = load_config()
                allcfg["snmp"] = cfg
                save_config(allcfg)
            try: os.chmod(CONF_FILE, 0o600)
            except OSError as e: log.warning(f"config permissions not set to 600: {e}")
            if cfg["enabled"]:
                threading.Thread(target=refresh_snmp, daemon=True).start()
            else:
                with _snmp_lock:
                    _snmp_macs.clear()
            self._json(200, {"ok": True})

        # Guarda la contraseña y los hosts de Pi-hole y refresca la caché de inmediato (admin).
        # EN: Save the Pi-hole password and hosts and refresh the cache immediately (admin).
        elif path == "/api/pihole/config":
            if not auth.check_permission(tok, "net", "admin"):
                return self._json(403, {"error": "Admin permission required"})
            global PIHOLE_PASS, PIHOLE_HOSTS
            if "password" in body and (not isinstance(body["password"], str) or len(body["password"]) > 256):
                return self._json(400, {"error": "Invalid password"})
            if "hosts" in body:
                hl = [h.strip() for h in str(body["hosts"]).split(",") if h.strip()] if isinstance(body["hosts"], str) else None
                if hl is None or len(hl) > 5 or not all(PIHOLE_HOST_RE.match(h) for h in hl):
                    return self._json(400, {"error": "Invalid Pi-hole host (name or IP, optional :port; up to 5, comma separated)"})
                body["hosts"] = ",".join(hl)
            with _cfg_lock:
                cfg = load_config()
                # ES: Una contraseña vacía significa «dejar la guardada» (la página nunca la muestra, así que al guardar solo los hosts llega vacía); antes la borraba y Pi-hole quedaba desconectado sin avisar.
                # EN: An empty password means "keep the stored one" (the page never shows it, so saving only the hosts sends it empty); it used to erase it and silently leave Pi-hole disconnected.
                if body.get("password"):
                    PIHOLE_PASS = body["password"]
                    cfg["pihole_pass"] = body["password"]
                elif "password" in body and not cfg.get("pihole_pass") and not PIHOLE_PASS:
                    return self._json(400, {"error": "Enter the Pi-hole password"})
                if "hosts" in body:
                    PIHOLE_HOSTS = body["hosts"]
                    cfg["pihole_hosts"] = body["hosts"]
                cfg.pop("pihole_pins", None); cfg.pop("pihole_pin_exp", None); cfg.pop("pihole_pin_id", None)          # saving again = the administrator accepts the current certificates
                save_config(cfg)
            # Refrescar cache inmediatamente; hasta la nueva lectura el punto queda «conectando». / EN: Refresh now; until the new read the dot shows "connecting".
            _pihole_diag.clear()
            if PIHOLE_PASS:
                threading.Thread(target=refresh_pihole_cache, daemon=True).start()
            self._json(200, {"ok": True})

        # Edita alias, SO, tipo o grupo de un equipo (admin). Lo editado a mano queda marcado para que los siguientes escaneos no lo sobrescriban.
        # EN: Edit alias, OS, type or group of a device (admin). What is edited by hand is flagged so later scans do not overwrite it.
        elif path == "/api/hosts/update":
            if not auth.check_permission(tok, "net", "admin"):
                return self._json(403, {"error": "Admin permission required"})
            ip = str(body.get("ip") or "").strip()
            if body.get("known_all") is True:                 # mark every device as known (admin reviewed the list)
                with _hosts_lock:
                    hosts = _live_hosts if _live_hosts is not None else load_hosts()
                    for hh in hosts.values():
                        if isinstance(hh, dict): hh["known"] = True
                    save_hosts(hosts)
                return self._json(200, {"ok": True})
            if not ip: return self._json(400, {"error": "IP required"})
            dt = None
            if "device_type" in body:
                dt = str(body["device_type"])
                if dt != "auto" and dt not in DEVICE_TYPES:
                    return self._json(400, {"error": "Invalid device type"})
            with _hosts_lock:
                hosts = _live_hosts if _live_hosts is not None else load_hosts()
                if ip not in hosts: return self._json(404, {"error": "Host not found"})
                h = hosts[ip]
                if "alias" in body:
                    h["alias"] = str(body["alias"])[:40]
                if "os" in body:
                    os_v = str(body["os"]).strip()[:30]
                    if not re.fullmatch(r"[\w .+/()-]{1,30}", os_v):
                        return self._json(400, {"error": "Invalid OS name"})
                    h["os"]        = os_v
                    h["os_manual"] = True   # marked as manually edited
                if dt is not None:
                    if dt == "auto":
                        h.pop("type_manual", None)   # back to auto-detection on next scan
                    else:
                        h["device_type"] = dt
                        h["type_manual"] = True
                if "known" in body: h["known"] = bool(body["known"])
                # Revisado: quita el aviso «MAC cambió»; las dos MAC quedan como conocidas y no vuelven a avisar en esta IP.
                # EN: Reviewed: removes the "MAC changed" alert; both MACs stay known and do not warn again on this IP.
                if body.get("mac_ack") is True:
                    h.pop("mac_changed", None)
                    h["macs_seen"] = hw.macs_seen(h, h)
                if "watch" in body:
                    on = bool(body["watch"])
                    if on and sum(1 for x in hosts.values() if isinstance(x, dict) and x.get("watch") and x is not h) >= WATCH_MAX:
                        return self._json(400, {"error": f"At most {WATCH_MAX} watched devices"})
                    h["watch"] = on
                    if not on: _watch.pop(ip, None)
                if "group" in body:
                    grp = str(body["group"]).strip()[:20]
                    if grp and not re.fullmatch(r"[\w .+/()-]{1,20}", grp):
                        return self._json(400, {"error": "Invalid group name"})
                    h["group"] = grp
                # Con MAC conocida, lo editado se guarda por MAC y se aplica a todas sus IP. / EN: With a known MAC, the edit is kept per MAC and applied to all its IPs.
                if any(k in body for k in ("alias", "os", "device_type", "group")) and hw.set_profile(mac_profiles(), h, hosts):
                    hw.sync_profiles(hosts, mac_profiles()); save_profiles()
                save_hosts(hosts)
            self._json(200, {"ok": True})

        # Cambia el intervalo de escaneo automático (mínimo 60 s, 0 = solo manual) y rearma el temporizador (admin).
        # EN: Change the automatic scan interval (minimum 60 s, 0 = manual only) and re-arm the timer (admin).
        elif path == "/api/scan/interval":
            if not auth.check_permission(tok, "net", "admin"):
                return self._json(403, {"error": "Admin permission required"})
            global _current_interval
            try: interval = int(body.get("interval", 3600))
            except (TypeError, ValueError): return self._json(400, {"error": "Invalid interval"})
            if interval < 0 or (interval > 0 and interval < 60):
                return self._json(400, {"error": "Minimum 60 seconds or 0 for manual"})
            _current_interval = interval
            with _cfg_lock:                       # merge: don't wipe the SNMP / OUI / Pi-hole settings
                cfg = load_config(); cfg["scan_interval"] = interval
                save_config(cfg)
            _schedule_next_scan()
            self._json(200, {"ok": True, "interval": interval})

        # Días sin conexión tras los cuales un equipo se elimina solo de la lista (0 = nunca) (admin).
        # EN: Days offline after which a device is removed from the list by itself (0 = never) (admin).
        elif path == "/api/hosts/purge":
            if not auth.check_permission(tok, "net", "admin"):
                return self._json(403, {"error": "Admin permission required"})
            try: days = int(body.get("days", 0))
            except (TypeError, ValueError): return self._json(400, {"error": "Invalid days"})
            if days < 0 or days > 3650: return self._json(400, {"error": "Days must be 0 (never) to 3650"})
            with _cfg_lock:
                cfg = load_config(); cfg["purge_days"] = days; save_config(cfg)
            removed = 0
            if days and not _scan_status.get("running"):
                with _hosts_lock:
                    hosts = load_hosts(); gone = purge_offline(hosts, days)
                    if gone: save_hosts(hosts)
                    removed = len(gone)
            self._json(200, {"ok": True, "days": days, "removed": removed})

        # Elimina un equipo de la lista (admin). Si sigue conectado, el próximo escaneo lo vuelve a descubrir.
        # EN: Remove a device from the list (admin). If it is still connected, the next scan discovers it again.
        elif path == "/api/hosts/delete":
            if not auth.check_permission(tok, "net", "admin"):
                return self._json(403, {"error": "Admin permission required"})
            ip = str(body.get("ip") or "").strip()
            with _hosts_lock:
                hosts = _live_hosts if _live_hosts is not None else load_hosts()
                if ip in hosts:
                    old = hosts.pop(ip)
                    save_hosts(hosts)
                    # Se olvida también lo guardado para su MAC: si vuelve, aparece sin alias. / EN: Its MAC profile goes too: if it returns, it has no alias.
                    if isinstance(old, dict) and hw.drop_profile(mac_profiles(), hosts, old.get("mac")): save_profiles()
            self._json(200, {"ok": True})

        else:
            self._json(404, {"error": "Not found"})

# Arranque: completa el permiso «net» de usuarios antiguos (una vez), lanza el primer escaneo y sirve en loopback.
# EN: Startup: fills in the "net" permission of old users (once), launches the first scan and serves on loopback.
if __name__ == "__main__":
    auth.prepare_module(DATA_DIR, Path(__file__).parent, LEGACY_FILES)
    init_runtime()
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    # Explicit 'net' level for users that predate the module (one-time migration)
    try:
        if auth.ensure_permissions(("net",)): log.info("'net' permissions updated")
    except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
        log.warning(f"Could not update permissions: {e}")

    log.info(f"Net Monitor at http://{HOST}:{PORT}")
    log.info(f"Network: {NETWORK} | Workers: {MAX_WORKERS} | Auto-scan: {_current_interval//60}min (0 = manual)")
    log.info("Detection: TTL + Python ports + HTTP banner (no nmap)")
    start_auto_scan()
    start_watch()
    try: sw_manager().start()
    except Exception as e: log.warning(f"Switch Monitor did not start: {e}")  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
    try: ap_manager().start()
    except Exception as e: log.warning(f"AP Monitor did not start: {e}")  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
    try:
        srv = ThreadingHTTPServer((HOST, PORT), H)
        srv.daemon_threads = True
        srv.serve_forever()
    except KeyboardInterrupt: sys.exit(0)
