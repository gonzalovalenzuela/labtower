#!/usr/bin/env python3
"""
Overview — resumen de UPS, Proxmox, red y el servidor / Overview of UPS, Proxmox, network and the server
"""
# Resumen (puerto 8085): una sola página con lo más importante de UPS Monitor, Proxmox Monitor y Net Monitor,
# más el estado de la Raspberry Pi y una línea de tiempo de eventos. La página consulta directamente las APIs de
# los otros módulos (con la misma sesión); este servicio solo aporta lo que ellos no tienen:
#   /api/system  → temperatura, CPU, memoria, disco y tiempo encendido del servidor
#   /api/pidetail → detalle completo del servidor (CPU por núcleo, memoria, discos, red, usuarios, procesos)
#   /api/events  → línea de tiempo (los módulos anotan sus cambios de estado con auth.record_event)
# Estructura: salud · HTTP (GET/POST) · arranque.
# EN: Overview (port 8085): a single page with the key points of UPS Monitor, Proxmox Monitor and Net Monitor,
#     plus the Raspberry Pi status and an event timeline. The page queries the other modules' APIs directly (with
#     the same session); this service only adds what they do not have:
#       /api/system  → temperature, CPU, memory, disk and uptime of the server
#       /api/pidetail → full server detail (per-core CPU, memory, disks, network, users, processes)
#       /api/events  → timeline (modules record their state changes with auth.record_event)
#     Structure: health · HTTP (GET/POST) · startup.
import json
import logging
import math
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ThreadingHTTPServer.request_queue_size = 128
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# Módulo compartido de autenticación (carpeta hermana /auth).
# EN: Shared authentication module (sibling folder /auth).
sys.path.insert(0, str(Path(__file__).parent.parent / "auth"))
import auth

logging.basicConfig(level=logging.INFO, format="%(asctime)s [overview] %(message)s")
log = logging.getLogger("overview")

# Solo loopback; el acceso desde la red pasa por nginx.
# EN: Loopback only; network access goes through nginx.
HOST       = "127.0.0.1"
PORT       = 8085
STATIC_DIR = Path(__file__).parent / "static"

# Qué permiso hace falta para ver los eventos de cada módulo.
# EN: Which permission is needed to see each module's events.
EVENT_MODULES = ("nut", "net", "pve", "nas", "dns", "wan", "vpn", "uptime")


# ─── Historial de la Pi (temperatura y bajo voltaje) ─────────────────────────────────────
# Solo en una Raspberry Pi: cada PI_EVERY segundos se guarda en metrics.db (tabla pi_samples) la temperatura y los
# bits de «get_throttled». Banderas: 1 = subtensión ahora, 2 = limitada ahora, 4 = límite de temperatura ahora,
# 8 = hubo subtensión desde la muestra anterior (aunque ya no esté). Se conservan LABTOWER_PI_KEEP_DAYS días (7 por
# defecto). En otros equipos no se crea hilo ni se escribe nada. Si queda un pi-history.json de la versión 1.2.0m/o,
# se importa una vez y se renombra a .migrated.
# EN: ─── Pi history (temperature and under-voltage) ─────────────────────────────────────
#     Raspberry Pi only: every PI_EVERY seconds the temperature and the "get_throttled" bits are stored in
#     metrics.db (table pi_samples). Flags: 1 = under-voltage now, 2 = throttled now, 4 = temperature limit now,
#     8 = there was under-voltage since the previous sample (even if gone now). LABTOWER_PI_KEEP_DAYS days are kept
#     (7 by default). On other machines no thread is created and nothing is written. A leftover pi-history.json from
#     version 1.2.0m/o is imported once and renamed to .migrated.
PI_EVERY    = int(os.environ.get("LABTOWER_PI_EVERY", "60"))
PI_KEEP     = auth.keep_days("LABTOWER_PI_KEEP_DAYS", 7) * 86400
DATA_DIR    = auth.module_dir("overview")      # historial de la Pi (metrics.db) / EN: Pi history (metrics.db); path only, created at startup
PI_LEGACY   = Path(os.environ.get("LABTOWER_PI_HISTORY", str(DATA_DIR / "pi-history.json")))

def pi_enabled():
    return auth._is_raspberry_pi()

def _ok_row(s, now):
    return isinstance(s, list) and len(s) == 3 and isinstance(s[0], (int, float)) and now - PI_KEEP < s[0] <= now + 60 \
        and (s[1] is None or isinstance(s[1], (int, float))) and isinstance(s[2], (int, float))

# Importa el JSON antiguo si la tabla está vacía.
# EN: Import the old JSON if the table is empty.
def pi_migrate(c):
    if not PI_LEGACY.is_file(): return
    try:
        if c.execute("SELECT 1 FROM pi_samples LIMIT 1").fetchone() is None:
            now = time.time()
            rows = [(int(s[0]), s[1], int(s[2])) for s in auth.read_json(PI_LEGACY, [], list) if _ok_row(s, now)]
            c.executemany("INSERT OR IGNORE INTO pi_samples (ts,temp,flags) VALUES (?,?,?)", rows); c.commit()
            log.info(f"Pi history: imported {len(rows)} samples from {PI_LEGACY.name}")
        PI_LEGACY.rename(PI_LEGACY.with_name(PI_LEGACY.name + ".migrated"))
    except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
        log.warning(f"could not import the old Pi history: {e}")

# Una muestra: [hora, temperatura, banderas].
# EN: One sample: [time, temperature, flags].
def pi_sample(prev_since):
    st = auth.system_stats()
    bits = auth._read_throttled()
    flags, since = 0, prev_since
    if bits is not None:
        if bits & 0x1: flags |= 1
        if bits & 0x4: flags |= 2
        if bits & 0x8: flags |= 4
        since = bool(bits & 0x10000)
        if since and prev_since is False and not (bits & 0x1): flags |= 8      # new under-voltage between two samples
    return [int(time.time()), st.get("temp"), flags], since

def pi_store(s):
    c = auth.metrics_conn()
    try:
        c.execute("INSERT OR REPLACE INTO pi_samples (ts,temp,flags) VALUES (?,?,?)", tuple(s))
        c.commit()
    finally: c.close()

def pi_prune():
    c = auth.metrics_conn()
    try:
        c.execute("DELETE FROM pi_samples WHERE ts < ?", (int(time.time()) - PI_KEEP,)); c.commit()
    finally: c.close()

def pi_loop():
    since, n = None, 0
    try:
        c = auth.metrics_conn()
        try: pi_migrate(c)
        finally: c.close()
        pi_prune()
    except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
        log.warning(f"Pi history unavailable: {e}")
    while True:
        try:
            s, since = pi_sample(since)
            pi_store(s)
            n += 1
            if n % 360 == 0: pi_prune()
        except Exception as e:  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running
            log.warning(f"Pi sample failed: {e}")
        time.sleep(PI_EVERY)

def pi_history(hours=24):
    cut = int(time.time()) - max(1, min(PI_KEEP // 3600, hours)) * 3600
    c = auth.metrics_conn()
    try: rows = [list(r) for r in c.execute("SELECT ts,temp,flags FROM pi_samples WHERE ts >= ? ORDER BY ts", (cut,))]
    finally: c.close()
    return {"pi": True, "every": PI_EVERY, "samples": rows}


# El detalle lee /proc dos veces con una pausa de 0,4 s: se comparte el resultado 2 s entre todas las sesiones y solo un hilo lo calcula a la vez, para que muchas peticiones no carguen el servidor.
# EN: The detail reads /proc twice with a 0.4 s pause: the result is shared for 2 s among all sessions and only one thread computes it at a time, so many requests cannot load the server.
_pd_lock = threading.Lock(); _pd_cache = {}
def pi_detail_cached(full):
    with _pd_lock:
        t, d = _pd_cache.get(full, (0, None))
        if d is None or time.time() - t > 2:
            d = auth.system_detail(full); _pd_cache[full] = (time.time(), d)
        return d


# ─── Reglas de alerta / alert rules ───
# Umbrales que el administrador define sobre las métricas que el Resumen ya lee de los módulos (temperatura, CPU, batería, etc.). La página
# los evalúa en cada actualización y los que se cumplen aparecen en el panel de atención. Se guardan enteras en rules.json:
# [{"m": métrica, "o": ">" o "<", "v": número, "lv": "warn" o "crit", "on": true/false}].
# EN: Thresholds the administrator defines on the metrics the Overview already reads from the modules (temperature, CPU, battery, ...). The page
#     evaluates them on every refresh and the ones that hold show in the attention panel. Stored whole in rules.json.
RULES_FILE = DATA_DIR / "rules.json"
RULE_METRICS = ("pi_temp", "pi_cpu", "pi_mem", "pi_disk", "ups_charge", "ups_load", "ups_temp", "ups_runtime", "nas_cpu", "nas_mem", "nas_vol",
                "nas_temp", "pve_cpu", "pve_ram", "pve_pbs", "dns_pct", "wan_rtt", "wan_loss")
RULES_MAX = 40
_rules_lock = threading.Lock()

def clean_rules(d):
    """Return (list, error). Strict: a wrong rule rejects the whole save so the editor can show the problem."""
    if not isinstance(d, list): return None, "Invalid rules"
    if len(d) > RULES_MAX: return None, f"At most {RULES_MAX} rules"
    out = []
    for x in d:
        if not isinstance(x, dict): return None, "Invalid rules"
        m, o, v, lv, on = x.get("m"), x.get("o"), x.get("v"), x.get("lv"), x.get("on", True)
        if m not in RULE_METRICS or o not in (">", "<") or lv not in ("warn", "crit") or not isinstance(on, bool): return None, "Invalid rule"
        if isinstance(v, bool) or not isinstance(v, (int, float)) or math.isnan(v) or abs(v) > 1e9: return None, "Invalid value"
        out.append({"m": m, "o": o, "v": v, "lv": lv, "on": on})
    return out, ""

def load_rules():
    out, _err = clean_rules(auth.read_json(RULES_FILE, [], list))
    return out if out is not None else []

# ─── Reglas evaluadas en el servidor / rules evaluated on the server ───
# ES: Cada RULE_EVERY segundos se evalúan las reglas activas con las lecturas que informan los módulos (auth.metrics_all) y las del propio
#     servidor. Una regla que se cumple RULE_HITS lecturas seguidas anota un evento en la línea de tiempo («rule_on», con el nivel de la regla)
#     y, cuando deja de cumplirse, otro informativo («rule_off»). Un módulo con las alarmas en pausa no se evalúa.
# EN: Every RULE_EVERY seconds the active rules are evaluated with the readings the modules report (auth.metrics_all) and the server's own.
#     A rule that holds RULE_HITS readings in a row records a timeline event ("rule_on", with the rule level) and, when it stops holding,
#     an informative one ("rule_off"). A module with its alarms paused is not evaluated.
RULE_EVERY = int(os.environ.get("LABTOWER_RULE_EVERY", "60"))
RULE_HITS  = 3
RULE_MOD   = {"pi": "pi", "ups": "nut", "nas": "nas", "pve": "pve", "dns": "dns", "wan": "wan"}    # metric prefix → module
_rule_state = {}                                 # (metric, op, value, level, who) → {"n": readings in a row, "on": event open}

def rule_module(metric): return RULE_MOD.get(metric.split("_", 1)[0], "")

def rule_readings(now=None) -> list:
    """[(metric, who, value)]: the server's own readings plus the ones the modules report."""
    out, s = [], auth.system_stats()
    for m, v in (("pi_temp", s.get("temp")), ("pi_cpu", s.get("cpu")), ("pi_mem", (s.get("mem") or {}).get("pct")), ("pi_disk", (s.get("disk") or {}).get("pct"))):
        if isinstance(v, (int, float)): out.append((m, "", float(v)))
    for rows in auth.metrics_all(now).values():
        out += [(r[0], r[1], r[2]) for r in rows]
    return out

def rules_tick(rules, readings, muted=(), state=None) -> list:
    """Advance the rule state with one round of readings. Returns the events to record: [(level, kind, params)]."""
    state = _rule_state if state is None else state
    events = []
    for r in rules:
        if not r.get("on"): continue
        mod = rule_module(r["m"])
        for m, who, v in readings:
            if m != r["m"]: continue
            key = (r["m"], r["o"], r["v"], r["lv"], who)
            st = state.setdefault(key, {"n": 0, "on": False})
            st["miss"] = 0
            if mod in muted: st["n"] = 0; continue                       # paused module: no counting and no events
            p = {"n": r["m"], "w": who, "v": round(v, 1), "o": r["o"], "t": r["v"], "mod": mod}
            if (v > r["v"]) if r["o"] == ">" else (v < r["v"]):
                st["n"] += 1
                if st["n"] >= RULE_HITS and not st["on"]: st["on"] = True; events.append((r["lv"], "rule_on", p))
            else:
                st["n"] = 0
                if st["on"]: st["on"] = False; events.append(("info", "rule_off", p))
    # Regla activa cuyo equipo dejó de informar RULE_HITS vueltas seguidas: se cierra con «rule_nodata». Solo si llegaron lecturas de algún
    # módulo en esta vuelta (si no, falló la consulta y no se cierra nada). / EN: Active rule whose device stopped reporting RULE_HITS rounds
    # in a row: closed with "rule_nodata". Only when some module sent readings this round (otherwise the query failed and nothing is closed).
    seen = {(m, who) for m, who, _ in readings}
    if any(rule_module(m) != "pi" for m, _, _ in readings):
        for key, st in state.items():
            if not st["on"] or (key[0], key[4]) in seen or rule_module(key[0]) in muted: continue
            st["miss"] = st.get("miss", 0) + 1
            if st["miss"] >= RULE_HITS:
                st.update(on=False, n=0, miss=0)
                events.append(("info", "rule_nodata", {"n": key[0], "w": key[4], "o": key[1], "t": key[2], "mod": rule_module(key[0])}))
    active = {(r["m"], r["o"], r["v"], r["lv"]) for r in rules if r.get("on")}
    for k in [k for k in state if k[:4] not in active]: del state[k]   # removed or switched-off rule: forgotten without an event
    return events

def _rules_loop():
    while True:
        time.sleep(RULE_EVERY)
        try:
            rules = [r for r in load_rules() if r["on"]]
            if not rules: _rule_state.clear(); continue
            muted = set(auth.mutes())
            for lv, kind, p in rules_tick(rules, rule_readings(), muted):
                val = "no data" if kind == "rule_nodata" else p["v"]
                txt = f'Alert rule {p["n"]}{" " + p["w"] if p["w"] else ""}: {val} ({p["o"]} {p["t"]})' + (" back to normal" if kind == "rule_off" else "")
                auth.record_event("overview", lv, txt, kind, **p)
        except Exception as e: log.warning(f"rules: {e}")  # noqa: BLE001 - se registra y el servicio sigue / logged, the service keeps running


# ─── Salud ───────────────────────────────────────────────────────────────────
# Chequeos comunes (usuarios, sesiones, disco) y que el archivo de eventos se pueda leer y escribir.
# EN: ─── Health ──────────────────────────────────────────────────────────────
#     Common checks (users, sessions, disk) and that the events file is readable and writable.
def health_report(detailed=False):
    c = auth.check_common()
    c["events"] = auth.events_check()
    return auth.health_reply("overview", c, detailed)


def is_admin(tok):
    return auth.check_permission(tok, "wol", "admin") or auth.check_permission(tok, "nut", "admin")


# ─── HTTP Handler ────────────────────────────────────────────────────────────
# Manejador HTTP. Cada petición se atiende en su propio hilo.
# EN: HTTP handler. Each request is served in its own thread.
class H(BaseHTTPRequestHandler):
    timeout = 30
    def log_message(self, fmt, *a):
        # send_error() llega aquí con (código, mensaje) y un 501 de HEAD trae el mensaje en a[1]: solo se registra un código numérico.
        # EN: send_error() arrives here with (code, message) and a HEAD 501 carries the message in a[1]: only a numeric code is logged.
        c = str(a[1]) if len(a) > 1 else ""
        if c.isdigit() and int(c) >= 400: log.warning(f"{self.client_address[0]} {c}")

    def _json(self, code, payload, extra_headers=()):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in extra_headers: self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)

    def _body(self):
        limit = 8192
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n < 0 or n > limit: return None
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
            self.end_headers(); self.wfile.write(c)
        except FileNotFoundError: self._json(404, {"error": "Not found"})

    # GET: página, versión y salud son públicos; /api/system, /api/events y /api/me piden sesión.
    # EN: GET: page, version and health are public; /api/system, /api/events and /api/me need a session.
    def do_GET(self):
        u = urlparse(self.path); path = u.path.rstrip("/") or "/"
        tok = self._tok()
        if auth.serve_asset(self, STATIC_DIR, path): return   # .js / .css de la página

        if path in ("/", "/index.html"):
            return self._file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
        if path == "/api/version":
            return self._json(200, {"version": auth.version()} if (auth.get_session(tok) or auth.is_local_request(self)) else {})
        if path == "/api/health":
            code, body = health_report(auth.health_mode(self, tok))
            return self._json(code, body)
        sess = auth.get_session(tok)
        if path == "/api/me":
            return self._json(200, {"username": sess["username"], "permissions": sess["permissions"],
                      "disabled": auth.disabled_modules()} if sess else {})
        if not sess:
            return self._json(401, {"error": "Unauthorized"})

        if path == "/api/system":
            return self._json(200, auth.system_stats())

        # Detalle completo del equipo. Usuarios conectados, procesos y servicios fallidos: solo administradores (WOL o UPS).
        # EN: Full host detail. Logged-in users, processes and failed services: administrators only (WOL or UPS).
        if path == "/api/pidetail":
            full = auth.check_permission(tok, "wol", "admin") or auth.check_permission(tok, "nut", "admin")
            try: return self._json(200, pi_detail_cached(full))
            except Exception as e:  # noqa: BLE001 - error de la petición: se responde sin caer / request error: answered without crashing
                log.warning(f"pidetail: {e}"); return self._json(500, {"error": "unavailable"})

        # Historial de temperatura y subtensión: solo existe en una Raspberry Pi.
        # EN: Temperature and under-voltage history: it exists only on a Raspberry Pi.
        if path == "/api/pihistory":
            if not pi_enabled(): return self._json(200, {"pi": False, "samples": []})
            try: hours = int(parse_qs(u.query).get("hours", ["24"])[0])
            except ValueError: hours = 24
            try: return self._json(200, pi_history(hours))
            except Exception as e:  # noqa: BLE001 - error de la petición: se responde sin caer / request error: answered without crashing
                log.warning(f"Pi history unavailable: {e}"); return self._json(200, {"pi": True, "every": PI_EVERY, "samples": []})

        if path == "/api/rules":
            return self._json(200, {"rules": load_rules(), "can_edit": is_admin(tok)})

        # Eventos: solo los de módulos sobre los que el usuario tiene al menos «solo lectura».
        # EN: Events: only those of modules where the user has at least "readonly".
        if path == "/api/events":
            try: limit = max(1, min(200, int(parse_qs(u.query).get("limit", ["60"])[0])))
            except ValueError: limit = 60
            allowed = [m for m in EVENT_MODULES if auth.LEVELS.get(sess["permissions"].get(m, ""), 0) >= auth.LEVELS["readonly"]]
            only = parse_qs(u.query).get("m", [""])[0]          # optional: events of ONE module (chart annotations)
            if only: return self._json(200, {"events": auth.read_events([m for m in allowed if m == only], limit)})
            # Los eventos de reglas («overview») solo los ve quien puede ver el módulo de la métrica. / EN: Rule events only for who can see the metric's module.
            ev = [e for e in auth.read_events(allowed + ["overview"], limit)
                  if e.get("m") != "overview" or (e.get("p") or {}).get("mod") in allowed + ["pi"]]
            return self._json(200, {"events": ev})
        self._json(404, {"error": "Not found"})

    # POST: login y logout (mismo comportamiento que en los otros módulos).
    # EN: POST: login and logout (same behaviour as in the other modules).
    def do_POST(self):
        if auth.cross_origin(self.headers): return self._json(403, {"error": "Cross-origin request blocked"})
        path = urlparse(self.path).path.rstrip("/")
        tok  = self._tok()
        body = self._body()
        if body is None: return self._json(400, {"error": "Invalid request body"})
        if path == "/api/login":
            r, err = auth.login_session(self, body.get("username", ""), body.get("password", ""), body.get("remember"), body.get("code"))   # the service checks the password and opens the session
            if not r: return self._json(err[0], {"error": err[1]})
            return self._json(200, {"ok": True, "username": r["username"],
                                    "permissions": r["permissions"], "must_change_password": r["must_change_password"]},
                              [("Set-Cookie", auth.session_cookie(r["token"], r["ttl"]))])
        if path == "/api/logout":
            auth.delete_session(tok); return self._json(200, {"ok": True})
        if path == "/api/rules":
            if not is_admin(tok): return self._json(403, {"error": "Admin permission required"})
            items, err = clean_rules(body.get("rules"))
            if items is None: return self._json(400, {"error": err})
            with _rules_lock: auth.write_json(RULES_FILE, items)
            who = (auth.get_session(tok) or {}).get("username", "?")
            auth.audit(who, "alert_rules_saved", "", f"{len(items)} rules", auth.client_ip(self), module="overview")
            return self._json(200, {"ok": True, "rules": items})
        self._json(404, {"error": "Not found"})


# Arranque: sirve en loopback.
# EN: Startup: serves on loopback.
if __name__ == "__main__":
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    auth.prepare_module(DATA_DIR, Path(__file__).parent, ())
    auth.system_stats()           # primes the CPU counter so the first reading is meaningful
    if pi_enabled():
        threading.Thread(target=pi_loop, daemon=True, name="pi-history").start()
    threading.Thread(target=_rules_loop, daemon=True, name="rules").start()
    log.info(f"Overview en http://{HOST}:{PORT}")
    try:
        srv = ThreadingHTTPServer((HOST, PORT), H)
        srv.daemon_threads = True
        srv.serve_forever()
    except KeyboardInterrupt: sys.exit(0)
