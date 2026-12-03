"""
VPN Monitor — lectura de Pritunl por SSH: una consulta fija de solo lectura a su MongoDB local con mongosh (sirve con la versión gratuita,
que no permite tokens de API). Se piden solo los campos necesarios: de los usuarios id, nombre, organización, deshabilitado y última
actividad (nunca llaves, PIN ni secretos OTP); de las conexiones activas usuario, dispositivo, plataforma, IP real y virtual y «conectado desde».
EN: VPN Monitor — reading Pritunl over SSH: one fixed read-only query to its local MongoDB with mongosh (works with the free edition, which
    has no API tokens). Only the needed fields are requested: for users id, name, organization, disabled and last activity (never keys,
    PIN or OTP secrets); for active connections user, device, platform, real and virtual IP and "connected since".
"""
import json
import re

DEFAULT_URI = "mongodb://localhost:27017/pritunl"
MAX_ROWS    = 2000
# URI sin credenciales (irían a la vista de «ps» y a authorized_keys): host, puerto opcional y base.
# EN: URI without credentials (they would show in "ps" and authorized_keys): host, optional port and database.
_URI = re.compile(r"mongodb://[A-Za-z0-9.-]{1,253}(:\d{1,5})?/[A-Za-z0-9_-]{1,64}")

# Consulta en JavaScript de mongosh. Sin comillas simples ni dobles (los textos van entre `…`), para que quepa intacta entre comillas simples
# en la línea de comandos y entre comillas dobles en el command="…" de authorized_keys.
# EN: mongosh JavaScript query. No single or double quotes (strings use `…`), so it fits as-is inside single quotes on the command line and
#     inside double quotes in the command="…" of authorized_keys.
_JS = ("const o={};db.organizations.find({},{name:1}).forEach(x=>{o[x._id.toString()]=x.name});"
       "const t=v=>v instanceof Date?Math.floor(v.getTime()/1000):typeof v===`number`?v:null;"
       f"const u=db.users.find({{type:`client`}},{{name:1,org_id:1,disabled:1,last_active:1}}).limit({MAX_ROWS}).toArray()"
       ".map(x=>({id:x._id.toString(),name:x.name,org:o[String(x.org_id)]||null,disabled:!!x.disabled,last:t(x.last_active)}));"
       "const c=db.clients.find({},{user_id:1,device_name:1,platform:1,real_address:1,virt_address:1,connected_since:1})"
       f".limit({MAX_ROWS}).toArray()"
       ".map(x=>({id:x._id.toString(),user:String(x.user_id),device:x.device_name||null,os:x.platform||null,ip:x.real_address||null,"
       "virt:x.virt_address||null,since:t(x.connected_since)}));"
       "print(JSON.stringify({users:u,clients:c}))")

def valid_uri(uri) -> bool:
    return isinstance(uri, str) and bool(_URI.fullmatch(uri))

# Plantilla del comando remoto: la página la usa para mostrar la línea de authorized_keys. / EN: Remote command template (the page shows it).
TEMPLATE = "mongosh --quiet {uri} --eval '" + _JS + "'"

def command(uri: str) -> str:
    """Comando remoto fijo (solo cambia la URI, ya validada). / EN: Fixed remote command (only the already validated URI changes)."""
    if not valid_uri(uri): raise ValueError("Invalid MongoDB URI")
    return TEMPLATE.replace("{uri}", uri, 1)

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

def _doc(text: str) -> dict:
    """La última línea JSON de la salida (mongosh puede escribir avisos antes). / EN: The last JSON line (mongosh may print warnings first)."""
    for ln in reversed(str(text or "").splitlines()):
        ln = ln.strip()
        if ln.startswith("{"):
            try: d = json.loads(ln)
            except ValueError: break
            if isinstance(d, dict) and isinstance(d.get("users"), list) and isinstance(d.get("clients"), list): return d
            break
    raise ValueError("Pritunl: unexpected answer from mongosh (is the MongoDB URI right?)")

def parse(text: str) -> list:
    """Salida de la consulta → filas: una por conexión activa, o una sola (desconectado) por usuario sin conexiones.
    EN: Query output → rows: one per active connection, or a single one (offline) for a user without connections."""
    d, out = _doc(text), []
    conns: dict = {}
    for c in d["clients"]:
        if isinstance(c, dict) and c.get("user"): conns.setdefault(str(c["user"]), []).append(c)
    for u in d["users"]:
        if not isinstance(u, dict): continue
        uid, name = _s(u.get("id"), 64), _s(u.get("name"), 80) or "?"
        base = {"name": name, "id": name, "user": _s(u.get("org"), 60), "disabled": bool(u.get("disabled")), "rx": None, "tx": None,
                "last": _epoch(u.get("last"))}
        cl = conns.get(uid) or []
        for c in cl:
            out.append({**base, "key": f"{uid}:{_s(c.get('id'), 64)}", "online": True, "ip": _ip(c.get("ip")),
                        "virtual": _s(c.get("virt"), 64).split("/")[0] or None, "device": _s(c.get("device"), 60),
                        "os": _s(c.get("os"), 30), "since": _epoch(c.get("since"))})
        if not cl:
            out.append({**base, "key": uid or name, "online": False, "ip": None, "virtual": None, "device": "", "os": "", "since": None})
        if len(out) >= MAX_ROWS: break
    return out[:MAX_ROWS]
