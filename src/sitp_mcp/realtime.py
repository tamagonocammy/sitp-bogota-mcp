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
CACHE_SECONDS = 30
FAIL_BACKOFF_SECONDS = 120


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


class RealtimeClient:
    def __init__(self, url: str | None = None, timeout: float = 8.0):
        self.url = url if url is not None else os.environ.get(
            "SITP_RT_TRIP_UPDATES_URL", DEFAULT_TRIP_UPDATES_URL)
        self.enabled = bool(self.url) and os.environ.get("SITP_RT_DISABLE", "") != "1"
        self.timeout = timeout
        self._lock = threading.Lock()
        self._cache: TripUpdates | None = None

    def trip_updates(self) -> TripUpdates:
        if not self.enabled:
            return TripUpdates(ok=False, error="tiempo real desactivado")
        with self._lock:
            now = time.time()
            c = self._cache
            if c is not None:
                ttl = CACHE_SECONDS if c.ok else FAIL_BACKOFF_SECONDS
                if now - c.fetched_at < ttl:
                    return c
            self._cache = self._fetch()
            return self._cache

    def _fetch(self) -> TripUpdates:
        try:
            from google.transit import gtfs_realtime_pb2
        except ImportError:  # pragma: no cover
            return TripUpdates(ok=False, fetched_at=time.time(),
                               error="falta el paquete gtfs-realtime-bindings")
        try:
            req = urllib.request.Request(self.url, headers={"User-Agent": "sitp-bogota-mcp"})
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(50 * 1024 * 1024)
            feed = gtfs_realtime_pb2.FeedMessage()
            feed.ParseFromString(raw)
        except Exception as exc:  # red caída, 500, protobuf corrupto...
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
