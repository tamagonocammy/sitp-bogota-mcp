"""Consultas sobre el SITP: paraderos, rutas, próximos buses y planeación de viajes."""

from __future__ import annotations

import heapq
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

from .gtfs_db import readonly_uri
from .realtime import RealtimeClient
from .text import haversine_m, normalize, route_key, secs_to_hhmm, walk_minutes

BOGOTA = timezone(timedelta(hours=-5), "America/Bogota")  # Colombia no tiene horario de verano

WALK_SPEED = 1.25            # m/s (~4.5 km/h)
TRANSFER_PENALTY = 6 * 60    # espera + fricción estimada por transbordo
MAX_TRANSFER_WALK = 300      # metros entre paraderos para hacer transbordo
ORIGIN_RADIUS = 600          # metros alrededor de una coordenada de origen/destino
SLOW_FACTOR = 1.5            # no ofrecer opciones que tarden más de 1.5× la mejor...
SLOW_MARGIN = 15 * 60        # ...salvo que la diferencia sea de menos de 15 min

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
        self.pattern_service: dict[int, list[tuple[str, int, int]]] = defaultdict(list)
        for pid, sid, first, last in self.con.execute(
                "SELECT pattern_id, service_id, first_dep, last_dep FROM pattern_service"):
            self.pattern_service[pid].append((sid, first, last))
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
        return {"ruta": ref, "sentidos_o_variantes": variants}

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
        for day_shift in (0, -1):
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
                f"SELECT st.trip_idx, st.stop_id, st.dep, t.trip_id, t.route_id, "
                f"st.seq = (SELECT MAX(x.seq) FROM stop_times x WHERE x.trip_idx = st.trip_idx) "
                f"FROM stop_times st JOIN trips t ON t.trip_idx = st.trip_idx "
                f"WHERE st.stop_id IN ({qmarks}) AND st.dep BETWEEN ? AND ? "
                f"AND t.service_id IN ({smarks})",
                (*stop_ids, lo, hi, *services))
            for trip_idx, sid, dep, trip_id, rid, is_last in rows:
                if trip_idx in self.freq_trips:
                    continue
                if route_ids and rid not in route_ids:
                    continue
                if is_last:
                    continue  # el bus termina aquí (también en rutas circulares)
                out.append({"trip_id": trip_id, "stop_id": sid, "route_id": rid,
                            "when": base + timedelta(seconds=dep)})
            # Rutas por frecuencia (TransMiCable): generamos las salidas.
            for trip_idx, f_start, f_end, headway, trip_id, rid, service in self.con.execute(
                    "SELECT f.trip_idx, f.start, f.end, f.headway, t.trip_id, t.route_id, t.service_id "
                    "FROM frequencies f JOIN trips t ON t.trip_idx = f.trip_idx"):
                if service not in services or (route_ids and rid not in route_ids):
                    continue
                trip_rows = self.con.execute(
                    "SELECT stop_id, dep FROM stop_times WHERE trip_idx=? ORDER BY seq",
                    (trip_idx,)).fetchall()
                if not trip_rows:
                    continue
                t0 = trip_rows[0][1]
                for sid, dep in trip_rows[:-1]:
                    if sid not in stop_ids:
                        continue
                    off = dep - t0
                    k = max(0, -(-(lo - off - f_start) // headway))
                    t = f_start + k * headway
                    while t < f_end and t + off <= hi and len(out) < 2000:
                        out.append({"trip_id": trip_id, "stop_id": sid, "route_id": rid,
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
        if not shown:
            out["nota"] = "No hay salidas programadas en esa ventana de tiempo."
        if place.note:
            out["aviso"] = place.note
        if place.alternatives:
            out["otras_coincidencias"] = place.alternatives
        return out

    # ------------------------------------------------------------------ planeación
    def _active_patterns(self, when: datetime) -> set[int]:
        """Recorridos que operan ese día y alrededor de esa hora."""
        days = []
        for shift in (0, -1):
            d = when.date() + timedelta(days=shift)
            base = datetime.combine(d, dtime(0, tzinfo=BOGOTA))
            days.append((self.active_services(d), int((when - base).total_seconds())))
        active = set()
        for pid, spans in self.pattern_service.items():
            trip_len = self.pattern_stops[pid][-1][1]
            for services, t in days:
                if any(s in services and first - 3600 <= t <= last + trip_len
                       for s, first, last in spans):
                    active.add(pid)
                    break
        return active

    def plan_trip(self, origen: str, destino: str, fecha: str | None = None,
                  hora: str | None = None, max_opciones: int = 5) -> dict:
        o = self.resolve_place(origen)
        d = self.resolve_place(destino)
        when = parse_when(fecha, hora)
        if set(o.stops) & set(d.stops):
            return {"origen": o.label, "destino": d.label,
                    "nota": "El origen y el destino son el mismo paradero o están pegados."}

        # 1) Desde el origen: mejor costo para llegar a cada paradero en un solo bus.
        # reach[stop] = (costo_seg, pid, idx_subida, idx_bajada, walk_origen)
        active = self._active_patterns(when)
        reach: dict[str, tuple] = {}
        boarding: dict[int, tuple[int, float]] = {}
        for sid, walk in o.stops.items():
            for pid, idx in self.stop_patterns.get(sid, ()):
                if pid not in active:
                    continue
                cost0 = walk / WALK_SPEED - self.pattern_stops[pid][idx][1]
                if pid not in boarding or cost0 < boarding[pid][1]:
                    boarding[pid] = (idx, cost0)
        for pid, (bidx, cost0) in boarding.items():
            pst = self.pattern_stops[pid]
            for j in range(bidx + 1, len(pst)):
                sid, off = pst[j]
                cost = cost0 + off
                cur = reach.get(sid)
                if cur is None or cost < cur[0]:
                    walk0 = (cost0 + pst[bidx][1]) * WALK_SPEED
                    reach[sid] = (cost, pid, bidx, j, walk0)

        options: list[tuple[float, dict]] = []
        short = lambda pid: self.routes[self.pattern_route[pid]]["short"]  # noqa: E731

        # 2) Directo: paradero del destino alcanzable en un solo bus.
        direct_routes: set[str] = set()
        for sid, walk_end in d.stops.items():
            r = reach.get(sid)
            if r:
                direct_routes.add(short(r[1]))
                options.append((r[0] + walk_end / WALK_SPEED,
                                {"legs": [(r[1], r[2], r[3])], "walk0": r[4], "walk_end": walk_end}))

        # 3) Con un transbordo.
        alight: dict[int, tuple[int, float]] = {}
        for sid, walk in d.stops.items():
            for pid, idx in self.stop_patterns.get(sid, ()):
                if pid not in active:
                    continue
                tail = walk / WALK_SPEED + self.pattern_stops[pid][idx][1]
                if pid not in alight or tail < alight[pid][1]:
                    alight[pid] = (idx, tail)
        # Toda ruta que lleva del origen al destino sin transbordo cuenta como directa,
        # aunque otra sea un poco más rápida: un transbordo que la usa no tiene sentido.
        for pid, (bidx, _) in boarding.items():
            if pid in alight and alight[pid][0] > bidx:
                direct_routes.add(short(pid))
        best_transfer: dict[tuple[str, str], tuple[float, dict]] = {}
        for pid_b, (aidx, tail) in alight.items():
            pst_b = self.pattern_stops[pid_b]
            route_b = short(pid_b)
            if route_b in direct_routes:
                continue
            for i in range(aidx):
                t_sid, t_off = pst_b[i]
                ride_b = tail - t_off
                t_stop = self.stops[t_sid]
                for walk_t, s_sid in self._near(t_stop.lat, t_stop.lon, MAX_TRANSFER_WALK):
                    r = reach.get(s_sid)
                    if not r or short(r[1]) == route_b or short(r[1]) in direct_routes:
                        continue
                    total = r[0] + walk_t / WALK_SPEED + TRANSFER_PENALTY + ride_b
                    key = (short(r[1]), route_b)
                    cur = best_transfer.get(key)
                    if cur is None or total < cur[0]:
                        best_transfer[key] = (total, {
                            "legs": [(r[1], r[2], r[3]), (pid_b, i, aidx)],
                            "walk0": r[4], "walk_transfer": walk_t,
                            "walk_end": d.stops[pst_b[aidx][0]],
                        })
        options.extend(best_transfer.values())

        notes = {k: v for k, v in (("origen", o.note), ("destino", d.note)) if v}
        aviso = {"aviso": " ".join(notes.values())} if notes else {}
        if not options:
            return aviso | {
                "origen": o.label, "destino": d.label,
                "consulta": when.strftime("%Y-%m-%d %H:%M"), "opciones": [],
                "nota": "No encontré rutas directas ni con un transbordo que operen a esa hora "
                        "(de noche puede hacer falta más de un transbordo). Prueba con otra "
                        "hora, otro paradero cercano o coordenadas."}

        # Ordena: directas primero si no son mucho más lentas; sin rutas repetidas.
        def rank(opt):
            cost, plan = opt
            return cost + (0 if len(plan["legs"]) == 1 else 4 * 60)

        ranked = sorted(options, key=rank)
        # Descarta rodeos: opciones mucho más lentas que la mejor.
        best = rank(ranked[0])
        limit = max(best * SLOW_FACTOR, best + SLOW_MARGIN)
        chosen, seen = [], set()
        for cost, plan in (o for o in ranked if rank(o) <= limit):
            key = tuple(short(leg[0]) for leg in plan["legs"])
            if key in seen:
                continue
            seen.add(key)
            chosen.append(self._describe_plan(cost, plan, when))
            if len(chosen) >= max_opciones:
                break
        out = aviso | {"origen": o.label, "destino": d.label,
               "consulta": when.strftime("%Y-%m-%d %H:%M"), "opciones": chosen,
               "nota": "Tiempos estimados con el horario programado; no incluyen trancones "
                       "ni la espera exacta en el paradero."}
        if o.alternatives or d.alternatives:
            out["otras_coincidencias"] = {"origen": o.alternatives, "destino": d.alternatives}
        return out

    def _describe_plan(self, cost: float, plan: dict, when: datetime) -> dict:
        legs = []
        for n, (pid, i, j) in enumerate(plan["legs"]):
            pst = self.pattern_stops[pid]
            board, alight = self.stops[pst[i][0]], self.stops[pst[j][0]]
            leg = self.route_label(self.pattern_route[pid]) | {
                "subir_en": board.name + (f" ({board.code})" if board.code and board.code != board.name else ""),
                "bajar_en": alight.name,
                "paradas": j - i,
                "min_en_bus": max(1, round((pst[j][1] - pst[i][1]) / 60)),
            }
            if n == 0:
                nxt = self._next_scheduled_on_pattern(pid, board.stop_id, when)
                if nxt:
                    leg["proxima_salida_programada"] = nxt
            legs.append(leg)
        out = {
            "transbordos": len(legs) - 1,
            "tiempo_total_estimado_min": round(cost / 60),
            "caminar_al_inicio_min": walk_minutes(plan["walk0"]),
            "tramos": legs,
        }
        if "walk_transfer" in plan:
            out["caminar_en_transbordo_min"] = walk_minutes(plan["walk_transfer"])
        out["caminar_al_final_min"] = walk_minutes(plan["walk_end"])
        return out

    def _next_scheduled_on_pattern(self, pid: int, stop_id: str, when: datetime) -> str | None:
        services = self.active_services(when.date())
        if not services:
            return None
        base = datetime.combine(when.date(), dtime(0, tzinfo=BOGOTA))
        lo = int((when - base).total_seconds())
        smarks = ",".join("?" * len(services))
        row = self.con.execute(
            f"SELECT MIN(st.dep) FROM stop_times st JOIN trips t ON t.trip_idx = st.trip_idx "
            f"WHERE st.stop_id = ? AND st.dep BETWEEN ? AND ? AND t.route_id = ? "
            f"AND t.service_id IN ({smarks})",
            (stop_id, lo, lo + 3 * 3600, self.pattern_route[pid], *services)).fetchone()
        if row and row[0] is not None:
            return secs_to_hhmm(row[0])
        if self.con.execute("SELECT 1 FROM frequencies f JOIN trips t ON t.trip_idx=f.trip_idx "
                            "WHERE t.pattern_id=? LIMIT 1", (pid,)).fetchone():
            return "por frecuencia"
        return None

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
        }
