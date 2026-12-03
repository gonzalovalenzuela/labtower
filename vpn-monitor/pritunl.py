"""
VPN Monitor — lectura de Pritunl por su API REST: organizaciones y usuarios, con las conexiones activas de cada uno (dispositivo, plataforma,
IP real y virtual, «conectado desde»). Solo se hacen GET a /organization y /user/<org>.
La API firma cada petición con HMAC-SHA256 (token y secreto de un administrador con «API» habilitada). Pritunl no tiene administradores de
solo lectura: se recomienda uno dedicado sin «super user».
El certificado suele ser autofirmado: se fija su huella SHA-256 (confirmada por el administrador con «Probar») y se comprueba al abrir la
conexión, antes de enviar el token.
EN: VPN Monitor — reading Pritunl through its REST API: organizations and users, with each one's active connections (device, platform,
    real and virtual IP, "connected since"). Only GETs to /organization and /user/<org>.
    The API signs every request with HMAC-SHA256 (token and secret of an administrator with "API" enabled). Pritunl has no read-only
    administrators: a dedicated one without "super user" is recommended.
    The certificate is usually self-signed: its SHA-256 fingerprint is pinned (confirmed by the administrator with "Test") and checked
    when the connection opens, before the token is sent.
"""
import base64
import hashlib
import hmac
import http.client
import json
import re
import socket
import ssl
import time
import urllib.parse
import uuid

DEFAULT_PORT = 443
MAX_BODY     = 8 << 20           # respuesta más grande aceptada / largest answer accepted
MAX_ORGS     = 50
MAX_USERS    = 2000              # filas en total / rows in total
_TOKEN       = re.compile(r"[A-Za-z0-9_-]{8,256}")
_ID          = re.compile(r"[A-Za-z0-9]{1,64}")

class PritunlError(RuntimeError):
    pass

# ─── Huella del certificado / Certificate fingerprint ───────────────────────────
def fp_norm(fp) -> str:
    """Huella SHA-256 → 64 hex en minúscula ('' si no lo es). / EN: SHA-256 fingerprint → 64 lowercase hex ('' if it is not one)."""
    h = re.sub(r"[^0-9a-fA-F]", "", fp).lower() if isinstance(fp, str) else ""
    return h if len(h) == 64 else ""

def fp_fmt(h: str) -> str:
    """Pares hex en mayúscula separados por «:». / EN: Uppercase hex pairs separated by ":"."""
    return ":".join(h[i:i + 2] for i in range(0, 64, 2)).upper()

def _ctx():
    c = ssl.create_default_context()
    c.check_hostname = False
    c.verify_mode = ssl.CERT_NONE      # nosec B501 - la identidad la da la huella fijada, comprobada antes de enviar nada / identity comes from the pinned fingerprint, checked before anything is sent
    return c

def fetch_fingerprint(host, port, timeout=8) -> str:
    """Huella del certificado que presenta el servidor, sin enviar el token. / EN: Fingerprint of the presented certificate, no token sent."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as raw, _ctx().wrap_socket(raw, server_hostname=host) as tls:
            der = tls.getpeercert(binary_form=True)
    except ssl.SSLError as e: raise PritunlError(f"Pritunl: TLS error ({getattr(e, 'reason', None) or e})")
    except OSError as e: raise PritunlError(f"Pritunl: {e}"[:160])
    if not der: raise PritunlError("Pritunl: the server sent no certificate")
    return hashlib.sha256(der).hexdigest()

# ─── Firma de la API / API signature ───────────────────────────────────────────
def auth_headers(token: str, secret: str, method: str, path: str, ts=None, nonce=None) -> dict:
    """Cabeceras Auth-* de Pritunl: base64(HMAC-SHA256(secreto, «token&hora&nonce&MÉTODO&ruta»)).
    EN: Pritunl Auth-* headers: base64(HMAC-SHA256(secret, "token&time&nonce&METHOD&path"))."""
    ts = str(int(time.time()) if ts is None else ts)
    nonce = nonce or uuid.uuid4().hex
    msg = f"{token}&{ts}&{nonce}&{method.upper()}&{path}"
    sig = base64.b64encode(hmac.new(secret.encode(), msg.encode(), hashlib.sha256).digest()).decode()
    return {"Auth-Token": token, "Auth-Timestamp": ts, "Auth-Nonce": nonce, "Auth-Signature": sig}

class Client:
    """Una conexión HTTPS con la huella comprobada antes del primer envío. / EN: One HTTPS connection, fingerprint checked before sending."""
    def __init__(self, cfg: dict):
        self.cfg, self.conn = cfg, None
        self.fp = fp_norm(cfg.get("fingerprint"))
        if not self.fp: raise PritunlError("Pritunl: no pinned certificate; run Test and confirm the fingerprint")

    def __enter__(self): return self
    def __exit__(self, *a): self.close()
    def close(self):
        if self.conn:
            try: self.conn.close()
            except OSError: pass
        self.conn = None

    def _open(self):
        c = http.client.HTTPSConnection(self.cfg["host"], int(self.cfg.get("port") or DEFAULT_PORT), timeout=int(self.cfg.get("timeout", 10)), context=_ctx())
        try:
            c.connect()
            der = c.sock.getpeercert(binary_form=True) if c.sock else None
        except ssl.SSLError as e:
            c.close(); raise PritunlError(f"Pritunl: TLS error ({getattr(e, 'reason', None) or e})")
        except OSError as e:
            c.close(); raise PritunlError(f"Pritunl: {e}"[:160])
        if not der or hashlib.sha256(der).hexdigest() != self.fp:
            c.close()
            raise PritunlError("Pritunl: the server's certificate changed (pinned fingerprint mismatch); nothing was sent. "
                               "Edit the VPN and press Test to confirm the new one")
        self.conn = c

    def get(self, path: str):
        if self.conn is None: self._open()
        h = auth_headers(self.cfg["api_token"], self.cfg["api_secret"], "GET", path)
        h.update({"Accept": "application/json", "User-Agent": "labtower-vpn"})
        try:
            self.conn.request("GET", path, headers=h)
            r = self.conn.getresponse()
            body = r.read(MAX_BODY + 1)
        except (http.client.HTTPException, OSError) as e:
            self.close(); raise PritunlError(f"Pritunl: {e}"[:160])
        if r.status == 401:
            raise PritunlError("Pritunl: unauthorized — check the token and secret, that the administrator has API access enabled "
                               "and that both clocks are in sync")
        if r.status >= 400: raise PritunlError(f"Pritunl: HTTP {r.status} on {path.split('/')[1]}")
        if len(body) > MAX_BODY: raise PritunlError("Pritunl: answer too large")
        try: return json.loads(body)
        except ValueError: raise PritunlError("Pritunl: the answer is not JSON (is this the Pritunl web port?)")

# ─── Lectura / Reading ─────────────────────────────────────────────────────────
def _s(x, n=80):
    return str(x).strip()[:n] if x not in (None, "") else ""

def _epoch(x):
    return int(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0 else None

def _ip(x):
    """IP real sin puerto («1.2.3.4:5» → «1.2.3.4»). / EN: Real IP without port."""
    a = _s(x, 64)
    m = re.fullmatch(r"(\d+\.\d+\.\d+\.\d+):\d+", a) or re.fullmatch(r"\[([^\]]+)\](?::\d+)?", a)
    return (m.group(1) if m else a) or None

def parse_users(org: dict, users) -> list:
    """Usuarios de una organización → filas: una por conexión activa, o una sola (desconectado) si no tiene ninguna.
    EN: Users of an organization → rows: one per active connection, or a single one (offline) when there is none."""
    out, oname = [], _s(org.get("name"), 60)
    for u in users if isinstance(users, list) else []:
        if not isinstance(u, dict) or u.get("type") not in (None, "client"): continue      # los usuarios «server» son enlaces / "server" users are links
        uid, name = _s(u.get("id"), 64), _s(u.get("name"), 80) or "?"
        base = {"name": name, "id": name, "user": oname, "disabled": bool(u.get("disabled")), "rx": None, "tx": None,
                "last": _epoch(u.get("last_active"))}
        conns = [s for s in (u.get("servers") or []) if isinstance(s, dict) and s.get("status") is True]
        for s in conns:
            out.append({**base, "key": f"{uid}:{_s(s.get('id'), 64)}", "online": True, "ip": _ip(s.get("real_address")),
                        "virtual": _s(s.get("virt_address"), 64) or None, "device": _s(s.get("device_name"), 60),
                        "os": _s(s.get("platform"), 30), "since": _epoch(s.get("connected_since"))})
        if not conns:
            out.append({**base, "key": uid or name, "online": False, "ip": None, "virtual": None, "device": "", "os": "", "since": None})
    return out

def fetch(cfg: dict) -> list:
    """Todas las organizaciones y sus usuarios. / EN: Every organization and its users."""
    with Client(cfg) as c:
        orgs = c.get("/organization")
        if not isinstance(orgs, list): raise PritunlError("Pritunl: unexpected answer from /organization")
        out = []
        for o in orgs[:MAX_ORGS]:
            oid = _s(o.get("id") if isinstance(o, dict) else "", 64)
            if not _ID.fullmatch(oid): continue
            out += parse_users(o, c.get("/user/" + urllib.parse.quote(oid, safe="")))
            if len(out) >= MAX_USERS: break
    return out[:MAX_USERS]

def valid_secret(x) -> bool:
    return isinstance(x, str) and bool(_TOKEN.fullmatch(x))
