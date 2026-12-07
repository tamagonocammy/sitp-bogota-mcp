"""Lectura (opcional) del GTFS Realtime oficial de TransMilenio.

Si el feed no responde, todo sigue funcionando con los horarios programados.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import urllib.request
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

DEFAULT_TRIP_UPDATES_URL = "https://gis.transmilenio.gov.co/gtfs/tripupdate.pb"
DEFAULT_ALERTS_URL = "https://gis.transmilenio.gov.co/gtfs/serviceAlerts.pb"
CACHE_SECONDS = 30
ALERTS_CACHE_SECONDS = 60
FAIL_BACKOFF_SECONDS = 120

EFFECT_ES = {
    "NO_SERVICE": "sin servicio",
    "REDUCED_SERVICE": "servicio reducido",
    "SIGNIFICANT_DELAYS": "demoras",
    "DETOUR": "desvío",
    "ADDITIONAL_SERVICE": "servicio adicional",
    "MODIFIED_SERVICE": "servicio modificado",
    "STOP_MOVED": "paradero trasladado",
    "ACCESSIBILITY_ISSUE": "problema de accesibilidad",
    "OTHER_EFFECT": "otro",
}
CAUSE_ES = {
    "TECHNICAL_PROBLEM": "falla técnica",
    "STRIKE": "paro",
    "DEMONSTRATION": "manifestación",
    "ACCIDENT": "accidente",
    "HOLIDAY": "festivo",
    "WEATHER": "clima",
    "MAINTENANCE": "mantenimiento",
    "CONSTRUCTION": "obras",
    "POLICE_ACTIVITY": "actividad policial",
    "MEDICAL_EMERGENCY": "emergencia médica",
    "OTHER_CAUSE": "otra",
}


@dataclass
class TripUpdates:
    ok: bool
    fetched_at: float = 0.0
    error: str | None = None
    # (trip_id, stop_id) -> epoch de llegada/salida estimada
    stop_times: dict[tuple[str, str], int] = field(default_factory=dict)
    # trip_id -> retraso en segundos (último conocido)
    delays: dict[str, int] = field(default_factory=dict)
    canceled: set[str] = field(default_factory=set)


@dataclass
class Alert:
    alert_id: str
    header: str
    description: str
    effect: str | None          # ya en español; None si el feed no lo dice
    cause: str | None
    url: str | None
    periods: list[tuple[int | None, int | None]]  # (inicio, fin) en epoch
    route_ids: list[str]
    stop_ids: list[str]


@dataclass
class ServiceAlerts:
    ok: bool
    fetched_at: float = 0.0
    error: str | None = None
    alerts: list[Alert] = field(default_factory=list)


def _text(ts) -> str:
    """Texto de un TranslatedString: el español si lo hay, si no el primero."""
    best = ""
    for tr in ts.translation:
        if tr.language.lower().startswith("es"):
            return tr.text.strip()
        best = best or tr.text.strip()
    return best


class RealtimeClient:
    def __init__(self, url: str | None = None, timeout: float = 8.0,
                 alerts_url: str | None = None):
        disabled = os.environ.get("SITP_RT_DISABLE", "") == "1"
        self.url = url if url is not None else os.environ.get(
            "SITP_RT_TRIP_UPDATES_URL", DEFAULT_TRIP_UPDATES_URL)
        self.alerts_url = alerts_url if alerts_url is not None else os.environ.get(
            "SITP_RT_ALERTS_URL", DEFAULT_ALERTS_URL)
        self.enabled = bool(self.url) and not disabled
        self.alerts_enabled = bool(self.alerts_url) and not disabled
        self.timeout = timeout
        self._lock = threading.Lock()
        self._cache: TripUpdates | None = None
        self._alerts_cache: ServiceAlerts | None = None

    def trip_updates(self) -> TripUpdates:
        if not self.enabled:
            return TripUpdates(ok=False, error="tiempo real desactivado")
        with self._lock:
            c = self._cache
            if c is None or self._expired(c.ok, c.fetched_at, CACHE_SECONDS):
                self._cache = c = self._fetch()
            return c

    def service_alerts(self) -> ServiceAlerts:
        if not self.alerts_enabled:
            return ServiceAlerts(ok=False, error="alertas desactivadas")
        with self._lock:
            c = self._alerts_cache
            if c is None or self._expired(c.ok, c.fetched_at, ALERTS_CACHE_SECONDS):
                self._alerts_cache = c = self._fetch_alerts()
            return c

    @staticmethod
    def _expired(ok: bool, fetched_at: float, ttl: float) -> bool:
        return time.time() - fetched_at >= (ttl if ok else FAIL_BACKOFF_SECONDS)

    def _download(self, url: str):
        """Descarga y decodifica un FeedMessage; lanza excepción si algo falla."""
        from google.transit import gtfs_realtime_pb2

        req = urllib.request.Request(url, headers={"User-Agent": "sitp-bogota-mcp"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read(50 * 1024 * 1024)
        feed = gtfs_realtime_pb2.FeedMessage()
        feed.ParseFromString(raw)
        return feed

    def _fetch(self) -> TripUpdates:
        try:
            feed = self._download(self.url)
        except Exception as exc:  # noqa: BLE001 - red caída, 500, protobuf corrupto, falta el paquete
            log.warning("GTFS-RT no disponible: %s", exc)
            return TripUpdates(ok=False, fetched_at=time.time(), error=str(exc)[:200])

        out = TripUpdates(ok=True, fetched_at=time.time())
        for ent in feed.entity:
            if not ent.HasField("trip_update"):
                continue
            tu = ent.trip_update
            trip_id = tu.trip.trip_id
            if not trip_id:
                continue
            if tu.trip.schedule_relationship == tu.trip.CANCELED:
                out.canceled.add(trip_id)
                continue
            if tu.HasField("delay"):
                out.delays[trip_id] = tu.delay
            for stu in tu.stop_time_update:
                ev = stu.departure if stu.HasField("departure") else stu.arrival
                if stu.stop_id and ev.time:
                    out.stop_times[(trip_id, stu.stop_id)] = int(ev.time)
                if ev.HasField("delay"):
                    out.delays[trip_id] = ev.delay
        return out

    def _fetch_alerts(self) -> ServiceAlerts:
        try:
            feed = self._download(self.alerts_url)
        except Exception as exc:  # noqa: BLE001 - igual que arriba
            log.warning("Alertas GTFS-RT no disponibles: %s", exc)
            return ServiceAlerts(ok=False, fetched_at=time.time(), error=str(exc)[:200])

        out = ServiceAlerts(ok=True, fetched_at=time.time())
        for ent in feed.entity:
            if ent.is_deleted or not ent.HasField("alert"):
                continue
            a = ent.alert
            routes: list[str] = []
            stops: list[str] = []
            for ie in a.informed_entity:
                rid = ie.route_id or (ie.trip.route_id if ie.HasField("trip") else "")
                if rid and rid not in routes:
                    routes.append(rid)
                if ie.stop_id and ie.stop_id not in stops:
                    stops.append(ie.stop_id)
            effect = a.DESCRIPTOR.fields_by_name["effect"].enum_type.values_by_number[a.effect].name
            cause = a.DESCRIPTOR.fields_by_name["cause"].enum_type.values_by_number[a.cause].name
            out.alerts.append(Alert(
                alert_id=ent.id,
                header=_text(a.header_text),
                description=_text(a.description_text),
                effect=EFFECT_ES.get(effect),
                cause=CAUSE_ES.get(cause),
                url=_text(a.url) or None,
                periods=[(p.start or None, p.end or None) for p in a.active_period],
                route_ids=routes,
                stop_ids=stops,
            ))
        return out
