"""
Proxmox Monitor — Proxmox Backup Server: estado del servidor, datastores, trabajos y grupos de respaldo.
Funciones puras (sin red ni disco) para probarlas con datos de ejemplo; server.py las usa con la API real de PBS.
EN: Proxmox Monitor — Proxmox Backup Server: server status, datastores, jobs and backup groups.
    Pure functions (no network, no disk) so they can be tested with sample data; server.py uses them with the real PBS API.
"""
import math
import re

DEFAULT_PORT = 8007
DS_WARN, DS_CRIT = 80, 90       # % de uso de un datastore que da aviso / crítico — EN: datastore usage % for warning / critical
JOB_KINDS = ("gc", "verify", "prune", "sync")
MAX_GROUPS = 1000               # grupos que se guardan por servidor / groups kept per server
MAX_NS = 50                     # namespaces leídos por datastore / namespaces read per datastore

def _n(x):
    try:
        if isinstance(x, bool): return None
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError, OverflowError):
        return None

def _i(x, default=0):
    v = _n(x)
    return int(v) if v is not None else default

def _s(x, n=80):
    return str(x)[:n] if x is not None else ""

def _pct(used, total):
    u, t = _n(used), _n(total)
    return round(u / t * 100, 1) if u is not None and t else None

# Estado del nodo PBS: /nodes/localhost/status (+ versión y paquetes por actualizar).
# EN: PBS node status: /nodes/localhost/status (+ version and packages to update).
def parse_status(st, version=None, updates=None):
    st = st if isinstance(st, dict) else {}
    mem, root = st.get("memory") or {}, st.get("root") or {}
    cpu = _n(st.get("cpu"))
    la = st.get("loadavg")
    ver = version if isinstance(version, dict) else {}
    return {"cpu": round(cpu * 100, 1) if cpu is not None else None,
            "mem": _pct(mem.get("used"), mem.get("total")), "mem_used": _i(mem.get("used")), "mem_total": _i(mem.get("total")),
            "root": _pct(root.get("used"), root.get("total")), "root_used": _i(root.get("used")), "root_total": _i(root.get("total")),
            "uptime": _i(st.get("uptime")), "load": [_n(x) for x in la[:3]] if isinstance(la, list) else [],
            "kernel": _s(st.get("kversion"), 120), "cpu_model": _s((st.get("cpuinfo") or {}).get("model"), 120),
            "version": _s(ver.get("version"), 20) + (("-" + _s(ver.get("release"), 10)) if ver.get("release") else ""),
            "updates": len(updates) if isinstance(updates, list) else None}

# Datastores: /status/datastore-usage. La deduplicación sale del último GC (datos indexados / bytes en disco).
# EN: Datastores: /status/datastore-usage. Deduplication comes from the last GC (indexed data / bytes on disk).
def parse_datastores(items):
    out = []
    for d in items if isinstance(items, list) else []:
        if not isinstance(d, dict) or not d.get("store"): continue
        gc = d.get("gc-status") if isinstance(d.get("gc-status"), dict) else {}
        idx, disk = _n(gc.get("index-data-bytes")), _n(gc.get("disk-bytes"))
        full = _i(d.get("estimated-full-date"))
        out.append({"store": _s(d.get("store"), 64), "total": _i(d.get("total")), "used": _i(d.get("used")), "avail": _i(d.get("avail")),
                    "pct": _pct(d.get("used"), d.get("total")), "dedup": round(idx / disk, 2) if idx and disk else None,
                    "full": full if full > 0 else None, "error": _s(d.get("error"), 160) or None})
    return sorted(out, key=lambda x: x["store"])

# Estado del último resultado de una tarea de PBS: ok · warn («WARNINGS: n») · fail (cualquier otro texto) · None (aún no corre).
# EN: State of a PBS task's last result: ok · warn ("WARNINGS: n") · fail (any other text) · None (never ran yet).
def run_state(s):
    if s is None or s == "": return None
    s = str(s)
    if s == "OK": return "ok"
    if s.upper().startswith("WARNINGS"): return "warn"
    return "fail"

# Trabajos de GC, verificación, poda y sincronización: /admin/gc, /admin/verify, /admin/prune y /admin/sync.
# raw = {"gc": [...], "verify": [...], ...}; un tipo que no se pudo leer viene como None y se omite.
# EN: GC, verify, prune and sync jobs. raw = {"gc": [...], ...}; a kind that could not be read comes as None and is skipped.
def parse_jobs(raw):
    out = []
    for kind in JOB_KINDS:
        for j in (raw or {}).get(kind) or []:
            if not isinstance(j, dict): continue
            jid = _s(j.get("id") or j.get("store"), 64)
            if not jid: continue
            last = j.get("last-run-state")
            out.append({"kind": kind, "id": jid, "store": _s(j.get("store"), 64), "remote": _s(j.get("remote"), 64) or None,
                        "schedule": _s(j.get("schedule"), 80) or None, "next": _i(j.get("next-run")) or None,
                        "last": _i(j.get("last-run-endtime")) or None, "state": run_state(last), "result": _s(last, 160) or None,
                        "disabled": bool(j.get("disable"))})
    return out

# Grupos de respaldo a partir de los snapshots de cada datastore/namespace.
# snaps = [{"store", "ns", "items": [/admin/datastore/{store}/snapshots]}]
# Por grupo: último snapshot, cantidad, tamaño del último, estado de su verificación y cuántos snapshots tienen la verificación fallida.
# EN: Backup groups from the snapshots of each datastore/namespace. Per group: newest snapshot, count, size of the newest, its
#     verification state and how many snapshots have a failed verification.
def parse_groups(snaps):
    g = {}
    for blk in snaps if isinstance(snaps, list) else []:
        if not isinstance(blk, dict): continue
        store, ns = _s(blk.get("store"), 64), _s(blk.get("ns"), 120)
        for s in blk.get("items") or []:
            if not isinstance(s, dict): continue
            bt, bid, ts = _s(s.get("backup-type"), 8), _s(s.get("backup-id"), 80), _i(s.get("backup-time"))
            if not bt or not bid or ts <= 0: continue
            ver = s.get("verification") if isinstance(s.get("verification"), dict) else {}
            vs = _s(ver.get("state"), 10).lower() or None
            e = g.setdefault((store, ns, bt, bid), {"store": store, "ns": ns, "type": bt, "id": bid, "count": 0, "last": 0,
                                                    "size": None, "verify": None, "failed": 0})
            e["count"] += 1
            if vs == "failed": e["failed"] += 1
            if ts > e["last"]:
                e.update(last=ts, size=_i(s.get("size")) or None, verify=vs if vs in ("ok", "failed") else None)
    out = sorted(g.values(), key=lambda x: (x["store"], x["ns"], x["type"], _natural(x["id"])))
    return out[:MAX_GROUPS]

def _natural(s):
    return [(0, int(p), "") if p.isdigit() else (1, 0, p.lower()) for p in re.split(r"(\d+)", s) if p]

# Avisos de un PBS: datastore lleno, trabajo con error y grupos cuyo último snapshot falló la verificación (los fallidos antiguos se ven en
# la tabla de grupos, pero no avisan: el aviso se va apenas el último verifica bien).
# EN: Alerts of a PBS: full datastore, job with an error and groups whose newest snapshot failed verification (older failed ones show in the
#     groups table but raise no alert: the alert clears as soon as the newest one verifies fine).
def alerts(datastores, jobs, groups):
    out = []
    for d in datastores or []:
        p = d.get("pct")
        if p is not None and p >= DS_WARN:
            out.append({"type": "pbs_full", "lv": "crit" if p >= DS_CRIT else "warn", "name": d["store"], "value": round(p)})
    for j in jobs or []:
        if j.get("state") == "fail" and not j.get("disabled"):
            out.append({"type": "pbs_job", "lv": "crit", "id": f"{j['kind']}:{j['id']}", "kind": j["kind"], "name": j["id"],
                        "err": _s(j.get("result"), 80)})
    for gr in groups or []:
        if gr.get("verify") == "failed":
            who = f"{gr['type']}/{gr['id']}"
            out.append({"type": "pbs_verify", "lv": "crit", "id": f"{gr['store']}:{gr['ns']}:{who}", "name": who,
                        "store": gr["store"], "n": gr["failed"]})
    return out
