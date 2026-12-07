"""Consultas sobre el SITP: paraderos, rutas, próximos buses y planeación de viajes."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from functools import cache, lru_cache
from math import ceil
from pathlib import Path

from .gtfs_db import readonly_uri
from .realtime import Alert, RealtimeClient, ServiceAlerts
from .text import haversine_m, normalize, route_key, secs_to_hhmm, walk_minutes

BOGOTA = timezone(timedelta(hours=-5), "America/Bogota")  # Colombia no tiene horario de verano

WALK_SPEED = 1.25            # m/s (~4.5 km/h)
FIRST_BOARD_WINDOW = timedelta(hours=1)
TRANSFER_BOARD_WINDOW = timedelta(hours=3)  # desde la hora consultada
MAX_TRANSFER_WALK = 300      # metros entre paraderos para hacer transbordo
ORIGIN_RADIUS = 600          # metros alrededor de una coordenada de origen/destino
SLOW_FACTOR = 1.5            # no ofrecer opciones que tarden más de 1.5× la mejor...
SLOW_MARGIN = 15 * 60        # ...salvo que la diferencia sea de menos de 15 min
ALERT_MIN_SPAN = 5 * 60      # un periodo de alerta más corto que esto no tiene fin real

AGENCY_LABEL = {
    "1": "TransMilenio troncal",
    "2": "Alimentador",
    "3": "SITP zonal urbano",
    "4": "SITP complementario",
    "5": "SITP especial",
    "6": "Ruta dual",
    "7": "TransMiCable",
}
_DAY_COLS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DAY_ES = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")


class NotFound(ValueError):
    """No se encontró el paradero o la ruta pedida."""


@dataclass
class Stop:
    stop_id: str
    code: str | None
    name: str
    norm: str
    lat: float
    lon: float
    parent: str | None
    location_type: int


@dataclass
class Place:
    """Un origen/destino resuelto: paraderos candidatos con metros a caminar."""
    label: str
    stops: dict[str, float]
    kind: str
    alternatives: list[str] = field(default_factory=list)
    note: str | None = None


@dataclass(frozen=True)
class Leg:
    route: str
    board: str
    alight: str
    stops: int
    departure: datetime
    arrival: datetime
    ready: datetime
    walk_m: float
    frequency: int | None


def bogota_now() -> datetime:
    return datetime.now(BOGOTA)


def parse_when(fecha: str | None, hora: str | None) -> datetime:
    now = bogota_now()
    d = now.date()
    if fecha:
        d = date.fromisoformat(fecha.strip())
    t = now.timetz().replace(second=0, microsecond=0)
    if hora:
        m = re.fullmatch(r"\s*(\d{1,2})[:.h](\d{2})\s*(am|pm|a\.m\.|p\.m\.)?\s*", hora.lower())
        if not m:
            raise ValueError("La hora debe tener formato HH:MM, por ejemplo 07:30 o 6:15 pm.")
        h, mi = int(m.group(1)), int(m.group(2))
        if m.group(3) and m.group(3).startswith("p") and h < 12:
            h += 12
        if m.group(3) and m.group(3).startswith("a") and h == 12:
            h = 0
        t = dtime(h, mi, tzinfo=BOGOTA)
    return datetime.combine(d, t).replace(tzinfo=BOGOTA)


def _service_hhmm(secs: int) -> str:
    """Hora del día de servicio; las de 24:00 en adelante son de la madrugada siguiente."""
    return secs_to_hhmm(secs) + (" (día siguiente)" if secs >= 86400 else "")


class Transit:
    def __init__(self, db_file: Path | str, realtime: RealtimeClient | None = None):
        self.con = sqlite3.connect(readonly_uri(db_file), uri=True, check_same_thread=False)
        self.realtime = realtime or RealtimeClient()
        self.meta = dict(self.con.execute("SELECT key, value FROM meta"))
        self.agencies = dict(self.con.execute("SELECT agency_id, name FROM agencies"))
        self.stops: dict[str, Stop] = {
            r[0]: Stop(*r) for r in self.con.execute(
                "SELECT stop_id, code, name, norm, lat, lon, parent, location_type FROM stops")
        }
        self.children: dict[str, list[str]] = defaultdict(list)
        for s in self.stops.values():
            if s.parent:
                self.children[s.parent].append(s.stop_id)
        self.routes = {
            r[0]: {"route_id": r[0], "short": r[1], "long": r[2], "agency": r[3], "key": r[4],
                   "display": r[5] or r[1], "dest": r[6] if r[6] is not None else r[2]}
            for r in self.con.execute(
                "SELECT route_id, short_name, long_name, agency_id, norm_short,"
                " display_name, dest FROM routes")
        }
        # Clave de búsqueda -> rutas: el código del feed y sus alias (K635 y H635 de HK635).
        self.route_keys: dict[str, list[str]] = defaultdict(list)
        for rid, r in self.routes.items():
            self.route_keys[r["key"]].append(rid)
        for rid, norm in self.con.execute("SELECT route_id, norm_alias FROM route_aliases"):
            if rid not in self.route_keys[norm]:
                self.route_keys[norm].append(rid)
        self.pattern_route: dict[int, str] = {}
        self.pattern_trips: dict[int, int] = {}
        for pid, rid, ntrips in self.con.execute(
                "SELECT pattern_id, route_id, n_trips FROM patterns"):
            self.pattern_route[pid] = rid
            self.pattern_trips[pid] = ntrips
        self.pattern_stops: dict[int, list[tuple[str, int]]] = defaultdict(list)
        self.stop_patterns: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for pid, idx, sid, off in self.con.execute(
                "SELECT pattern_id, idx, stop_id, offset FROM pattern_stops ORDER BY pattern_id, idx"):
            self.pattern_stops[pid].append((sid, off))
            self.stop_patterns[sid].append((pid, idx))

        # Viajes que salen de cada paradero (sin contar donde terminan): sirve para
        # preferir, ante nombres ambiguos, el paradero con más servicio.
        self.stop_weight: dict[str, int] = defaultdict(int)
        for sid, pats in self.stop_patterns.items():
            for pid, idx in pats:
                if idx < len(self.pattern_stops[pid]) - 1:
                    self.stop_weight[sid] += self.pattern_trips[pid]
        for sid, kids in self.children.items():
            self.stop_weight[sid] = sum(self.stop_weight.get(k, 0) for k in kids)
        self.freq_trips = {r[0] for r in self.con.execute("SELECT DISTINCT trip_idx FROM frequencies")}
        # Rejilla espacial (~220 m) para buscar paraderos cercanos rápido.
        self._grid: dict[tuple[int, int], list[str]] = defaultdict(list)
        for s in self.stops.values():
            if s.location_type == 0:
                self._grid[self._cell(s.lat, s.lon)].append(s.stop_id)

    # ------------------------------------------------------------------ utilidades
    @staticmethod
    def _cell(lat: float, lon: float) -> tuple[int, int]:
        return int(lat / 0.002), int(lon / 0.002)

    def _near(self, lat: float, lon: float, radius: float) -> list[tuple[float, str]]:
        cy, cx = self._cell(lat, lon)
        span = int(radius / 220) + 1
        out = []
        for dy in range(-span, span + 1):
            for dx in range(-span, span + 1):
                for sid in self._grid.get((cy + dy, cx + dx), ()):
                    s = self.stops[sid]
                    d = haversine_m(lat, lon, s.lat, s.lon)
                    if d <= radius:
                        out.append((d, sid))
        out.sort()
        return out

    def stop_kind(self, s: Stop) -> str:
        if s.location_type == 1:
            return "estación"
        if s.parent:
            return "vagón/acceso de estación"
        return "paradero"

    def route_label(self, route_id: str) -> dict:
        r = self.routes[route_id]
        return {
            "ruta": r["display"],
            "hacia": r["dest"],
            "tipo": AGENCY_LABEL.get(r["agency"], self.agencies.get(r["agency"], "")),
        }

    def _boarding_stops(self, stop_id: str) -> list[str]:
        s = self.stops[stop_id]
        if s.location_type == 1:
            return self.children.get(stop_id, [])
        return [stop_id]

    def routes_serving(self, stop_ids: list[str], include_terminal: bool = False) -> list[str]:
        seen: dict[str, int] = {}
        for sid in stop_ids:
            for pid, idx in self.stop_patterns.get(sid, ()):
                if not include_terminal and idx == len(self.pattern_stops[pid]) - 1:
                    continue
                rid = self.pattern_route[pid]
                seen[rid] = seen.get(rid, 0) + self.pattern_trips[pid]
        return sorted(seen, key=lambda r: (-seen[r], self.routes[r]["short"]))

    def _stop_summary(self, s: Stop, distance: float | None = None, max_routes: int = 12) -> dict:
        boarding = self._boarding_stops(s.stop_id)
        rids = self.routes_serving(boarding)
        shorts = list(dict.fromkeys(self.routes[r]["display"] for r in rids))
        out = {
            "id": s.stop_id,
            "nombre": s.name,
            "tipo": self.stop_kind(s),
        }
        if s.code:
            out["codigo"] = s.code
        if s.parent:
            out["estacion"] = self.stops[s.parent].name
        if distance is not None:
            out["distancia_m"] = round(distance)
        out["lat"], out["lon"] = round(s.lat, 6), round(s.lon, 6)
        out["rutas"] = shorts[:max_routes]
        if len(shorts) > max_routes:
            out["rutas_adicionales"] = len(shorts) - max_routes
        return out

    # ------------------------------------------------------------------ búsqueda
    def search_stops(self, query: str, limit: int = 10) -> list[dict]:
        q = query.strip()
        if not q:
            raise ValueError("Escribe el nombre, código o id de un paradero o estación.")
        exact = [s for s in self.stops.values()
                 if s.stop_id == q or (s.code and s.code.lower() == q.lower())]
        nq = normalize(q)
        tokens = nq.split()
        scored: list[tuple[tuple, Stop]] = []
        for s in self.stops.values():
            if not tokens or not all(t in s.norm for t in tokens):
                continue
            words = s.norm.split()
            score = (
                0 if s.norm == nq else 1 if s.norm.startswith(nq) else
                2 if all(t in words for t in tokens) else 3,
                0 if s.location_type == 1 else 1,
                -self.stop_weight.get(s.stop_id, 0),
                len(s.norm),
            )
            scored.append((score, s))
        scored.sort(key=lambda x: x[0])
        out, seen = [], set()
        for s in exact + [s for _, s in scored]:
            shown = self.stops[s.parent] if s.parent and s not in exact else s
            if shown.stop_id in seen:
                continue
            seen.add(shown.stop_id)
            out.append(self._stop_summary(shown))
            if len(out) >= limit:
                break
        return out

    def nearby_stops(self, lat: float, lon: float, radius_m: float = 400, limit: int = 15) -> list[dict]:
        radius_m = max(50.0, min(float(radius_m), 2000.0))
        out, seen = [], set()
        for d, sid in self._near(lat, lon, radius_m):
            s = self.stops[sid]
            shown = self.stops[s.parent] if s.parent else s
            if shown.stop_id in seen:
                continue
            seen.add(shown.stop_id)
            out.append(self._stop_summary(shown, distance=d))
            if len(out) >= limit:
                break
        return out

    def resolve_stop(self, ref: str) -> Stop:
        ref = ref.strip()
        if ref in self.stops:
            return self.stops[ref]
        for s in self.stops.values():
            if s.code and s.code.lower() == ref.lower():
                return s
        hits = self.search_stops(ref, limit=1)
        if not hits:
            raise NotFound(f"No encontré ningún paradero o estación que coincida con «{ref}».")
        return self.stops[hits[0]["id"]]

    def _match_note(self, ref: str, s: Stop) -> str | None:
        """Aviso si `ref` no es el id, el código ni el nombre exacto del paradero."""
        ref = ref.strip()
        shown = self.stops[s.parent] if s.parent else s
        if (ref in (s.stop_id, shown.stop_id) or (s.code and s.code.lower() == ref.lower())
                or normalize(ref) in (s.norm, shown.norm)):
            return None
        return (f"No hay un paradero o estación llamado exactamente «{ref}»; usé «{s.name}». "
                "Si no es el que buscas, revisa otras_coincidencias o indica coordenadas.")

    def resolve_place(self, ref: str) -> Place:
        """Interpreta 'lat,lon', un id/código o un nombre de paradero/estación."""
        m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", ref)
        if m:
            lat, lon = float(m.group(1)), float(m.group(2))
            near = self._near(lat, lon, ORIGIN_RADIUS)
            if not near:
                raise NotFound("No hay paraderos del SITP a menos de 600 m de esa ubicación.")
            return Place(label=f"{lat:.5f},{lon:.5f}", kind="coordenadas",
                         stops={sid: d for d, sid in near[:40]})
        s = self.resolve_stop(ref)
        note = self._match_note(ref, s)
        alternatives = list(dict.fromkeys(
            f"{h['nombre']} (id {h['id']})" for h in self.search_stops(ref, limit=6)
            if h["id"] != s.stop_id))[:3]
        if s.location_type == 1:
            return Place(label=s.name, kind="estación", alternatives=alternatives, note=note,
                         stops={c: 0.0 for c in self.children.get(s.stop_id, [])})
        stops = {s.stop_id: 0.0}
        # El paradero del frente suele tener el mismo nombre: lo incluimos.
        for d, sid in self._near(s.lat, s.lon, 150):
            if self.stops[sid].norm == s.norm:
                stops.setdefault(sid, d)
        return Place(label=s.name, kind=self.stop_kind(s), stops=stops,
                     alternatives=alternatives, note=note)

    # ------------------------------------------------------------------ rutas
    def routes_at_stop(self, ref: str) -> dict:
        s = self.resolve_stop(ref)
        place = self.resolve_place(s.stop_id)
        rids = self.routes_serving(list(place.stops))
        terminal_only = [r for r in self.routes_serving(list(place.stops), include_terminal=True)
                         if r not in rids]
        summary = self._stop_summary(s)
        summary.pop("rutas", None)
        summary.pop("rutas_adicionales", None)
        note = self._match_note(ref, s)
        return ({"aviso": note} if note else {}) | {
            "paradero": summary,
            "rutas": [self.route_label(r) for r in rids],
            "rutas_que_solo_terminan_aqui": [self.route_label(r) for r in terminal_only],
        } | ({} if not place.alternatives else {"otras_coincidencias": place.alternatives})

    def find_routes(self, ref: str) -> list[str]:
        key = route_key(ref)
        rids = list(self.route_keys.get(key, ()))
        if not rids:
            raise NotFound(f"No encontré la ruta «{ref}». Revisa el código (ej. B72, G12, 1-1, H75).")
        # Primero las rutas cuyo código del feed es exactamente el pedido (la troncal
        # K86 antes que la dual M86 · K86), luego por número de viajes.
        return sorted(rids, key=lambda r: (self.routes[r]["key"] != key, -sum(
            self.pattern_trips[p] for p in self.pattern_route if self.pattern_route[p] == r)))

    def _service_label(self, service_id: str) -> str:
        row = self.con.execute(
            "SELECT mon,tue,wed,thu,fri,sat,sun FROM calendar WHERE service_id=?",
            (service_id,)).fetchone()
        if not row:
            return f"servicio {service_id}"
        days = [d for d, on in zip(_DAY_ES, row) if int(on)]
        if days == list(_DAY_ES[:5]):
            label = "lunes a viernes"
        elif days == list(_DAY_ES[:6]):
            label = "lunes a sábado"
        elif days == list(_DAY_ES):
            label = "todos los días"
        elif len(days) == 1:
            label = {"sáb": "sábados", "dom": "domingos"}.get(days[0], days[0])
        else:
            label = ", ".join(days)
        holiday = self.con.execute(
            "SELECT 1 FROM calendar_dates WHERE service_id=? AND exception_type=1 LIMIT 1",
            (service_id,)).fetchone()
        return label + (" y festivos" if holiday else "")

    def route_info(self, ref: str) -> dict:
        variants = []
        for rid in self.find_routes(ref):
            pids = [p for p, r in self.pattern_route.items() if r == rid]
            main = max(pids, key=lambda p: (self.pattern_trips[p], len(self.pattern_stops[p])))
            stops = self.pattern_stops[main]
            first_stop = stops[0][0]
            schedule = []
            for sid, first, last, n in self.con.execute(
                    "SELECT t.service_id, MIN(st.dep), MAX(st.dep), COUNT(*) "
                    "FROM stop_times st JOIN trips t ON t.trip_idx = st.trip_idx "
                    "WHERE st.stop_id = ? AND t.pattern_id = ? GROUP BY t.service_id",
                    (first_stop, main)):
                item = {"dias": self._service_label(sid), "primer_bus": _service_hhmm(first),
                        "ultimo_bus": _service_hhmm(last), "salidas": n}
                if n > 1:
                    item["frecuencia_promedio_min"] = max(1, round((last - first) / (n - 1) / 60))
                schedule.append(item)
            for trip_idx, start, end, headway in self.con.execute(
                    "SELECT f.trip_idx, f.start, f.end, f.headway FROM frequencies f "
                    "JOIN trips t ON t.trip_idx = f.trip_idx WHERE t.route_id = ? "
                    "ORDER BY f.start", (rid,)):
                schedule.append({"desde": _service_hhmm(start), "hasta": _service_hhmm(end),
                                 "cada_seg": headway})
            variants.append(self.route_label(rid) | {
                "route_id": rid,
                "recorrido": [
                    {"min": round(off / 60), "paradero": self.stops[sid].name, "id": sid}
                    for sid, off in stops
                ],
                "duracion_aprox_min": round(stops[-1][1] / 60),
                "horario": schedule,
                "variantes_de_recorrido": len(pids),
            })
        out = {"ruta": ref, "sentidos_o_variantes": variants}
        alerts = self.alerts_for(route_ids={v["route_id"] for v in variants})
        if alerts:
            out["alertas_vigentes"] = alerts
        return out

    # ------------------------------------------------------------------ horarios
    def active_services(self, d: date) -> set[str]:
        ymd = d.strftime("%Y%m%d")
        col = _DAY_COLS[d.weekday()]
        active = {r[0] for r in self.con.execute(
            f"SELECT service_id FROM calendar WHERE {col}=1 AND start_date<=? AND end_date>=?",
            (ymd, ymd))}
        for sid, exc in self.con.execute(
                "SELECT service_id, exception_type FROM calendar_dates WHERE date=?", (ymd,)):
            if exc == 1:
                active.add(sid)
            else:
                active.discard(sid)
        return active

    def _scheduled(self, stop_ids: list[str], start: datetime, end: datetime,
                   route_ids: set[str] | None = None) -> list[dict]:
        """Salidas programadas (sin terminales) entre start y end."""
        out = []
        qmarks = ",".join("?" * len(stop_ids))
        for day_shift in range(-1, (end.date() - start.date()).days + 1):
            sday = start.date() + timedelta(days=day_shift)
            services = self.active_services(sday)
            if not services:
                continue
            base = datetime.combine(sday, dtime(0, tzinfo=BOGOTA))
            lo = int((start - base).total_seconds())
            hi = int((end - base).total_seconds())
            if hi < 0:
                continue
            smarks = ",".join("?" * len(services))
            rows = self.con.execute(
                f"SELECT st.trip_idx, st.stop_id, st.dep, t.trip_id, t.route_id, st.seq, "
                f"st.seq = (SELECT MAX(x.seq) FROM stop_times x WHERE x.trip_idx = st.trip_idx) "
                f"FROM stop_times st JOIN trips t ON t.trip_idx = st.trip_idx "
                f"WHERE st.stop_id IN ({qmarks}) AND st.dep BETWEEN ? AND ? "
                f"AND t.service_id IN ({smarks})",
                (*stop_ids, lo, hi, *services))
            for trip_idx, sid, dep, trip_id, rid, seq, is_last in rows:
                if trip_idx in self.freq_trips:
                    continue
                if route_ids and rid not in route_ids:
                    continue
                if is_last:
                    continue  # el bus termina aquí (también en rutas circulares)
                out.append({"trip_id": trip_id, "trip_idx": trip_idx, "seq": seq,
                            "stop_id": sid, "route_id": rid, "when": base + timedelta(seconds=dep)})
            # Rutas por frecuencia (TransMiCable): generamos las salidas.
            for trip_idx, f_start, f_end, headway, trip_id, rid, service in self.con.execute(
                    "SELECT f.trip_idx, f.start, f.end, f.headway, t.trip_id, t.route_id, t.service_id "
                    "FROM frequencies f JOIN trips t ON t.trip_idx = f.trip_idx"):
                if headway <= 0 or service not in services or (route_ids and rid not in route_ids):
                    continue
                trip_rows = self.con.execute(
                    "SELECT stop_id, dep, seq FROM stop_times WHERE trip_idx=? ORDER BY seq",
                    (trip_idx,)).fetchall()
                if not trip_rows:
                    continue
                t0 = trip_rows[0][1]
                for sid, dep, seq in trip_rows[:-1]:
                    if sid not in stop_ids:
                        continue
                    off = dep - t0
                    k = max(0, -(-(lo - off - f_start) // headway))
                    t = f_start + k * headway
                    while t < f_end and t + off <= hi:
                        out.append({"trip_id": trip_id, "trip_idx": trip_idx, "seq": seq,
                                    "stop_id": sid, "route_id": rid,
                                    "when": base + timedelta(seconds=t + off),
                                    "frecuencia_seg": headway})
                        t += headway
        return out

    def next_departures(self, ref: str, fecha: str | None = None, hora: str | None = None,
                        ventana_min: int = 60, ruta: str | None = None, limite: int = 20) -> dict:
        place = self.resolve_place(ref)
        when = parse_when(fecha, hora)
        ventana_min = max(5, min(int(ventana_min), 240))
        route_ids = set(self.find_routes(ruta)) if ruta else None
        stop_ids = list(place.stops)
        live_mode = not fecha and not hora
        deps = self._scheduled(stop_ids, when - timedelta(minutes=15 if live_mode else 0),
                               when + timedelta(minutes=ventana_min), route_ids)
        rt = self.realtime.trip_updates() if live_mode else None
        results = []
        for d in deps:
            item_when, source = d["when"], "horario programado"
            if rt and rt.ok:
                if d["trip_id"] in rt.canceled:
                    continue
                epoch = rt.stop_times.get((d["trip_id"], d["stop_id"]))
                if epoch:
                    item_when, source = datetime.fromtimestamp(epoch, BOGOTA), "tiempo real"
                elif d["trip_id"] in rt.delays:
                    item_when = d["when"] + timedelta(seconds=rt.delays[d["trip_id"]])
                    source = "tiempo real"
            if item_when < when:
                continue
            item = self.route_label(d["route_id"]) | {
                "hora": item_when.strftime("%H:%M"),
                "en_min": round((item_when - when).total_seconds() / 60),
                "fuente": source,
            }
            stop = self.stops[d["stop_id"]]
            if stop.stop_id != next(iter(place.stops)) or len(place.stops) > 1:
                item["desde"] = stop.name
            if "frecuencia_seg" in d:
                item["nota"] = f"pasa cada {d['frecuencia_seg']} s aprox."
            results.append((item_when, item))
        results.sort(key=lambda x: x[0])
        # Evita repetir la misma ruta más de 3 veces para que quepan otras rutas.
        per_route: dict[str, int] = defaultdict(int)
        shown = []
        for _, item in results:
            k = item["ruta"] + item["hacia"]
            if per_route[k] >= 3:
                continue
            per_route[k] += 1
            shown.append(item)
            if len(shown) >= limite:
                break
        out = {
            "paradero": place.label,
            "tipo": place.kind,
            "consulta": when.strftime("%Y-%m-%d %H:%M"),
            "proximos": shown,
        }
        if live_mode:
            out["tiempo_real"] = ("disponible" if rt and rt.ok else
                                  f"no disponible ({rt.error if rt else 'sin datos'}); "
                                  "se muestran horarios programados")
            shown_routes = {d["route_id"] for d in deps}
            alerts = self.alerts_for(route_ids=shown_routes,
                                     stop_ids=self._stops_with_parents(stop_ids))
            if alerts:
                out["alertas"] = alerts
        if not shown:
            out["nota"] = "No hay salidas programadas en esa ventana de tiempo."
        if place.note:
            out["aviso"] = place.note
        if place.alternatives:
            out["otras_coincidencias"] = place.alternatives
        return out

    # ------------------------------------------------------------------ planeación
    def plan_trip(self, origen: str, destino: str, fecha: str | None = None,
                  hora: str | None = None, max_opciones: int = 5) -> dict:
        o, d = self.resolve_place(origen), self.resolve_place(destino)
        when = parse_when(fecha, hora)
        out = {"origen": o.label, "destino": d.label, "consulta": when.strftime("%Y-%m-%d %H:%M"),
               "opciones": []}
        if o.note or d.note:
            out["aviso"] = " ".join(n for n in (o.note, d.note) if n)
        if o.alternatives or d.alternatives:
            out["otras_coincidencias"] = {"origen": o.alternatives, "destino": d.alternatives}
        if o.stops.keys() & d.stops.keys():
            out["nota"] = "El origen y el destino son el mismo paradero o están pegados."
            return out

        @lru_cache(maxsize=2048)
        def times(trip_idx):
            rows = self.con.execute("SELECT seq, stop_id, dep, arr FROM stop_times "
                                    "WHERE trip_idx=? ORDER BY seq", (trip_idx,)).fetchall()
            return rows, {row[0]: i for i, row in enumerate(rows)}

        def legs(dep, ready, meters, destinations=None):
            rows, positions = times(dep["trip_idx"])
            i = positions[dep["seq"]]
            for j in range(i + 1, len(rows)):
                _, sid, _, arrival = rows[j]
                if sid == dep["stop_id"] or (destinations is not None and sid not in destinations):
                    continue
                duration = arrival - rows[i][2]
                if duration >= 0:
                    yield Leg(dep["route_id"], dep["stop_id"], sid, j - i, dep["when"],
                              dep["when"] + timedelta(seconds=duration), ready, meters,
                              dep.get("frecuencia_seg"))

        def walk(meters):
            return timedelta(seconds=ceil(meters / WALK_SPEED))

        def code(leg):
            return self.routes[leg.route]["short"]

        best = {}

        def offer(path):
            last = path[-1]
            finish = last.arrival + walk(d.stops[last.alight])
            key = tuple(code(leg) for leg in path)
            score = (finish, sum(leg.walk_m for leg in path) + d.stops[last.alight])
            if key not in best or score < best[key][0]:
                best[key] = (score, path)

        # Llegar antes por la misma ruta permite tomar cualquiera de las conexiones posteriores.
        reached = {}
        for dep in self._scheduled(list(o.stops), when, when + FIRST_BOARD_WINDOW):
            meters = o.stops[dep["stop_id"]]
            ready = when + walk(meters)
            if dep["when"] < ready:
                continue
            for leg in legs(dep, ready, meters):
                if leg.alight in d.stops:
                    offer((leg,))
                key = (leg.alight, code(leg))
                if key not in reached or leg.arrival < reached[key].arrival:
                    reached[key] = leg

        # Solo interesan subidas de la segunda ronda con el destino más adelante.
        toward = defaultdict(set)
        for sid in d.stops:
            for pid, end in self.stop_patterns.get(sid, ()):
                for board, _ in self.pattern_stops[pid][:end]:
                    toward[board].add(self.pattern_route[pid])

        @cache
        def neighbors(sid):
            s = self.stops[sid]
            return [(m, b) for m, b in self._near(s.lat, s.lon, MAX_TRANSFER_WALK) if b in toward]

        transfers = defaultdict(dict)
        deadline = when + TRANSFER_BOARD_WINDOW
        for (sid, first_code), leg in reached.items():
            for meters, board in neighbors(sid):
                ready = leg.arrival + walk(meters)
                if ready > deadline:
                    continue
                previous = transfers[board].get(first_code)
                if previous is None or (ready, meters) < previous[:2]:
                    transfers[board][first_code] = (ready, meters, leg)

        for board, firsts in transfers.items():
            earliest = min(ready for ready, _, _ in firsts.values())
            for dep in self._scheduled([board], earliest, deadline, toward[board]):
                for first_code, (ready, meters, first) in firsts.items():
                    if dep["when"] < ready or self.routes[dep["route_id"]]["short"] == first_code:
                        continue
                    for second in legs(dep, ready, meters, d.stops):
                        offer((first, second))

        if not best:
            out["nota"] = ("No encontré un viaje directo ni con un transbordo alcanzable. "
                           "Busqué la primera salida en una hora y la conexión dentro de tres horas.")
            return out

        direct = [score[0] for score, path in best.values() if len(path) == 1]
        # Un transbordo que usa una ruta que ya va directa no tiene sentido, aunque
        # alcance un bus anterior de esa misma ruta y llegue unos minutos antes.
        direct_codes = {key[0] for key in best if len(key) == 1}
        ranked = []
        for (finish, meters), path in best.values():
            if len(path) == 2 and ((direct and min(direct) <= finish)
                                   or any(code(leg) in direct_codes for leg in path)):
                continue
            duration = (finish - when).total_seconds()
            rank = duration + (240 if len(path) == 2 else 0)
            ranked.append((rank, finish, meters, path))
        ranked.sort(key=lambda entry: entry[:3])
        cutoff = max(ranked[0][0] * SLOW_FACTOR, ranked[0][0] + SLOW_MARGIN)
        for rank, finish, _, path in ranked[:max_opciones]:
            if rank > cutoff:
                break
            option = {"transbordos": len(path) - 1, "tramos": [self._leg_info(leg) for leg in path],
                      "tiempo_total_estimado_min": round((finish - when).total_seconds() / 60),
                      "llegada_estimada": finish.strftime("%Y-%m-%d %H:%M"),
                      "caminar_al_inicio_min": walk_minutes(path[0].walk_m),
                      "caminar_al_final_min": walk_minutes(d.stops[path[-1].alight])}
            if len(path) == 2:
                option["caminar_en_transbordo_min"] = walk_minutes(path[1].walk_m)
            if any(leg.frequency for leg in path):
                option["nota"] = "Servicio por frecuencia: la espera y la conexión son aproximadas."
            out["opciones"].append(option)
        out["nota"] = "Incluye caminatas y esperas según el horario programado, no demoras en vivo."
        return out

    def _leg_info(self, leg: Leg) -> dict:
        board = self.stops[leg.board]
        label = self.route_label(leg.route) | {
            "subir_en": board.name + (f" ({board.code})" if board.code and board.code != board.name else ""),
            "bajar_en": self.stops[leg.alight].name, "paradas": leg.stops,
            "min_en_bus": round((leg.arrival - leg.departure).total_seconds() / 60),
            "espera_estimada_min": round((leg.departure - leg.ready).total_seconds() / 60),
            "proxima_salida_programada": "por frecuencia" if leg.frequency else leg.departure.strftime("%H:%M"),
            "llegada_estimada": leg.arrival.strftime("%Y-%m-%d %H:%M"),
        }
        if leg.frequency:
            label["frecuencia_seg"] = leg.frequency
        return label

    # ------------------------------------------------------------------ alertas
    def _alert_info(self, a: Alert) -> dict:
        starts = [s for s, _ in a.periods if s]
        # El feed de TransMilenio suele poner el fin segundos después del inicio
        # (registra cuándo se publicó, no cuánto dura). Solo mostramos fines reales.
        ends = [e for s, e in a.periods if e and (s is None or e - s > ALERT_MIN_SPAN)]
        out: dict = {"titulo": a.header or a.description or "(sin título)"}
        if a.description and a.description != a.header:
            out["detalle"] = a.description
        if a.effect:
            out["efecto"] = a.effect
        if a.cause:
            out["causa"] = a.cause
        if starts:
            out["desde"] = datetime.fromtimestamp(min(starts), BOGOTA).strftime("%Y-%m-%d %H:%M")
        if ends:
            out["hasta"] = datetime.fromtimestamp(max(ends), BOGOTA).strftime("%Y-%m-%d %H:%M")
        routes = []
        for rid in a.route_ids:
            if rid in self.routes:
                routes.append(self.routes[rid]["display"])
            else:
                routes.append(f"id {rid} (no está en el GTFS publicado)")
        if routes:
            out["rutas"] = list(dict.fromkeys(routes))
        stops = []
        for sid in a.stop_ids:
            s = self.stops.get(sid)
            stops.append({"id": sid} if s is None else
                         {"id": sid, "nombre": s.name} | ({"codigo": s.code} if s.code else {}))
        if stops:
            out["paraderos"] = stops
        if a.url:
            out["url"] = a.url
        return out

    def _current_alerts(self) -> tuple[ServiceAlerts, list[Alert]]:
        """Alertas del feed que no han vencido, de la más reciente a la más antigua."""
        feed = self.realtime.service_alerts()
        if not feed.ok:
            return feed, []
        now = bogota_now().timestamp()
        alive = []
        for a in feed.alerts:
            ends = [e for s, e in a.periods if e and (s is None or e - s > ALERT_MIN_SPAN)]
            if ends and max(ends) < now:
                continue
            alive.append(a)
        alive.sort(key=lambda a: -max((s for s, _ in a.periods if s), default=0))
        return feed, alive

    @staticmethod
    def _alerts_status(feed: ServiceAlerts) -> str:
        return "disponible" if feed.ok else f"no disponible ({feed.error})"

    def _stops_with_parents(self, stop_ids) -> set[str]:
        out = set(stop_ids)
        for sid in stop_ids:
            s = self.stops.get(sid)
            if s and s.parent:
                out.add(s.parent)
        return out

    def alerts_for(self, route_ids: set[str] | None = None,
                   stop_ids: set[str] | None = None, limit: int = 5) -> list[dict] | None:
        """Alertas vigentes que tocan alguna de esas rutas o paraderos (None si no hay feed)."""
        feed, alerts = self._current_alerts()
        if not feed.ok:
            return None
        route_ids, stop_ids = route_ids or set(), stop_ids or set()
        hits = [a for a in alerts
                if route_ids.intersection(a.route_ids) or stop_ids.intersection(a.stop_ids)]
        return [self._alert_info(a) for a in hits[:limit]]

    def service_alerts(self, ruta: str | None = None, paradero: str | None = None,
                       limite: int = 30) -> dict:
        feed, alerts = self._current_alerts()
        out: dict = {"estado": self._alerts_status(feed)}
        if ruta:
            try:
                rids = set(self.find_routes(ruta))
            except NotFound:
                # Acepta también el route_id crudo del feed (muchos no están en el GTFS).
                if not any(ruta.strip() in a.route_ids for a in alerts):
                    raise
                rids = {ruta.strip()}
            alerts = [a for a in alerts if rids.intersection(a.route_ids)]
            out["ruta"] = ruta
        if paradero:
            place = self.resolve_place(paradero)
            sids = self._stops_with_parents(place.stops)
            alerts = [a for a in alerts if sids.intersection(a.stop_ids)]
            out["paradero"] = place.label
            if place.note:
                out["aviso"] = place.note
        out["total"] = len(alerts)
        out["alertas"] = [self._alert_info(a) for a in alerts[:limite]]
        if feed.ok and not alerts:
            out["nota"] = "No hay alertas vigentes" + (" para esa consulta." if ruta or paradero else ".")
        return out

    def info(self) -> dict:
        return {
            "fuente": "GTFS estático oficial de TransMilenio S.A. (Portal de Datos Abiertos)",
            "version_gtfs": self.meta.get("feed_date") or self.meta.get("feed_version"),
            "url": self.meta.get("source_url"),
            "base_construida": self.meta.get("built_at"),
            "paraderos": sum(1 for s in self.stops.values() if s.location_type == 0),
            "estaciones": sum(1 for s in self.stops.values() if s.location_type == 1),
            "rutas": len(self.routes),
            "tiempo_real_url": self.realtime.url if self.realtime.enabled else None,
            "alertas_url": self.realtime.alerts_url if self.realtime.alerts_enabled else None,
        }
