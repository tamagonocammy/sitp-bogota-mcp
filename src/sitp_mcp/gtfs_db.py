"""Descarga el GTFS estático oficial de TransMilenio y lo convierte en SQLite.

El GTFS (troncales, alimentadores, duales, zonales y TransMiCable) se publica en
el Portal de Datos Abiertos de TransMilenio. Este módulo busca la versión más
reciente, la descarga y construye una base indexada para responder rápido.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from .text import hms_to_secs, normalize, route_key, split_paired_route

log = logging.getLogger(__name__)

HUB_SEARCH_URL = (
    "https://datosabiertos-transmilenio.hub.arcgis.com/api/search/v1/"
    "collections/all/items?q=GTFS%20Est%C3%A1ticos&limit=100"
)
USER_AGENT = "sitp-bogota-mcp (+https://github.com/tamagonocammy/sitp-bogota-mcp)"
SCHEMA_VERSION = 4


def data_dir() -> Path:
    path = Path(os.environ.get("SITP_MCP_DATA", Path.home() / ".sitp-mcp"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def db_path() -> Path:
    return data_dir() / "sitp.sqlite"


def _http_get(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def latest_gtfs_url() -> tuple[str, str]:
    """Devuelve (fecha, url) del GTFS estático más reciente publicado."""
    data = json.loads(_http_get(HUB_SEARCH_URL))
    best: tuple[str, str] | None = None
    for feat in data.get("features", []):
        props = feat.get("properties", {})
        title, url = props.get("title") or "", props.get("url") or ""
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})", title)
        if not m or not url.endswith(".zip") or "GTFS" not in title.upper():
            continue
        date = "".join(m.groups())
        url = url.replace("storage.cloud.google.com", "storage.googleapis.com")
        if best is None or date > best[0]:
            best = (date, url)
    if best is None:
        raise RuntimeError("No encontré ningún GTFS estático en el portal de datos abiertos.")
    return best


def download_gtfs(url: str, dest: Path) -> Path:
    log.info("Descargando %s", url)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    tmp = dest.with_suffix(".part")
    with urllib.request.urlopen(req, timeout=600) as resp, open(tmp, "wb") as out:
        while chunk := resp.read(1 << 20):
            out.write(chunk)
    tmp.replace(dest)
    return dest


def _rows(zf: zipfile.ZipFile, name: str):
    if name not in zf.namelist():
        return
    with zf.open(name) as raw:
        yield from csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig"))


SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE agencies (agency_id TEXT PRIMARY KEY, name TEXT);
CREATE TABLE stops (
    stop_id TEXT PRIMARY KEY, code TEXT, name TEXT, norm TEXT,
    lat REAL, lon REAL, parent TEXT, location_type INTEGER
);
CREATE TABLE routes (
    route_id TEXT PRIMARY KEY, short_name TEXT, long_name TEXT,
    agency_id TEXT, color TEXT, norm_short TEXT,
    display_name TEXT, dest TEXT, aliases TEXT
);
-- Códigos alternos de una ruta (los de cada lado de una ruta en pareja).
CREATE TABLE route_aliases (route_id TEXT, alias TEXT, norm_alias TEXT);
CREATE TABLE trips (
    trip_idx INTEGER PRIMARY KEY, trip_id TEXT UNIQUE, route_id TEXT,
    service_id TEXT, headsign TEXT, pattern_id INTEGER
);
CREATE TABLE stop_times (trip_idx INTEGER, seq INTEGER, stop_id TEXT, dep INTEGER, arr INTEGER);
CREATE TABLE frequencies (trip_idx INTEGER, start INTEGER, end INTEGER, headway INTEGER);
CREATE TABLE calendar (
    service_id TEXT, mon INT, tue INT, wed INT, thu INT, fri INT, sat INT, sun INT,
    start_date TEXT, end_date TEXT
);
CREATE TABLE calendar_dates (service_id TEXT, date TEXT, exception_type INTEGER);
CREATE TABLE patterns (
    pattern_id INTEGER PRIMARY KEY, route_id TEXT, n_stops INTEGER,
    n_trips INTEGER, sample_trip INTEGER
);
CREATE TABLE pattern_stops (pattern_id INTEGER, idx INTEGER, stop_id TEXT, offset INTEGER);
CREATE TABLE pattern_service (
    pattern_id INTEGER, service_id TEXT, first_dep INTEGER, last_dep INTEGER,
    PRIMARY KEY (pattern_id, service_id)
);
"""

INDEXES = """
CREATE INDEX st_stop_dep ON stop_times(stop_id, dep);
CREATE INDEX st_trip_seq ON stop_times(trip_idx, seq);
CREATE INDEX ps_stop ON pattern_stops(stop_id);
CREATE INDEX ps_pat ON pattern_stops(pattern_id, idx);
CREATE INDEX stops_parent ON stops(parent);
CREATE INDEX stops_code ON stops(code);
CREATE INDEX routes_short ON routes(norm_short);
CREATE INDEX route_aliases_norm ON route_aliases(norm_alias);
CREATE INDEX trips_route ON trips(route_id);
CREATE INDEX trips_pattern ON trips(pattern_id);
"""


def build_db(zip_path: Path, out_path: Path, source_url: str = "", feed_date: str = "") -> Path:
    """Construye la base SQLite a partir del zip GTFS (escritura atómica)."""
    t0 = time.time()
    fd, tmp_name = tempfile.mkstemp(dir=out_path.parent, suffix=".building")
    os.close(fd)
    tmp = Path(tmp_name)
    tmp.unlink()
    con = sqlite3.connect(tmp)
    try:
        con.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;" + SCHEMA)
        with zipfile.ZipFile(zip_path) as zf:
            con.executemany(
                "INSERT INTO agencies VALUES (?,?)",
                ((r["agency_id"], r["agency_name"]) for r in _rows(zf, "agency.txt")),
            )
            con.executemany(
                "INSERT INTO stops VALUES (?,?,?,?,?,?,?,?)",
                (
                    (
                        r["stop_id"], r.get("stop_code") or None,
                        " ".join(r["stop_name"].split()), normalize(r["stop_name"]),
                        float(r["stop_lat"]), float(r["stop_lon"]),
                        r.get("parent_station") or None, int(r.get("location_type") or 0),
                    )
                    for r in _rows(zf, "stops.txt")
                ),
            )
            route_rows, alias_rows = [], []
            for r in _rows(zf, "routes.txt"):
                short = r.get("route_short_name", "").strip()
                long = " ".join(r.get("route_long_name", "").split())
                display, dest, aliases = split_paired_route(short, long)
                route_rows.append((r["route_id"], short, long, r.get("agency_id"),
                                   r.get("route_color"), route_key(short),
                                   display, dest, " ".join(aliases)))
                alias_rows.extend((r["route_id"], a, route_key(a)) for a in aliases)
            con.executemany("INSERT INTO routes VALUES (?,?,?,?,?,?,?,?,?)", route_rows)
            con.executemany("INSERT INTO route_aliases VALUES (?,?,?)", alias_rows)
            trip_idx: dict[str, int] = {}
            trip_rows = []
            for i, r in enumerate(_rows(zf, "trips.txt")):
                trip_idx[r["trip_id"]] = i
                trip_rows.append((i, r["trip_id"], r["route_id"], r["service_id"],
                                  (r.get("trip_headsign") or "").strip() or None))
            con.executemany("INSERT INTO trips VALUES (?,?,?,?,?,NULL)", trip_rows)

            def st_iter():
                for r in _rows(zf, "stop_times.txt"):
                    idx = trip_idx.get(r["trip_id"])
                    if idx is None:
                        continue
                    t = r.get("departure_time") or r.get("arrival_time")
                    if not t:
                        continue
                    yield (idx, int(r["stop_sequence"]), r["stop_id"], hms_to_secs(t),
                                               hms_to_secs(r.get("arrival_time") or t))

            con.executemany("INSERT INTO stop_times VALUES (?,?,?,?,?)", st_iter())
            con.executemany(
                "INSERT INTO frequencies VALUES (?,?,?,?)",
                (
                    (trip_idx[r["trip_id"]], hms_to_secs(r["start_time"]),
                     hms_to_secs(r["end_time"]), int(r["headway_secs"]))
                    for r in _rows(zf, "frequencies.txt") if r["trip_id"] in trip_idx
                ),
            )
            con.executemany(
                "INSERT INTO calendar VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    (r["service_id"], r["monday"], r["tuesday"], r["wednesday"],
                     r["thursday"], r["friday"], r["saturday"], r["sunday"],
                     r["start_date"], r["end_date"])
                    for r in _rows(zf, "calendar.txt")
                ),
            )
            con.executemany(
                "INSERT INTO calendar_dates VALUES (?,?,?)",
                ((r["service_id"], r["date"], int(r["exception_type"]))
                 for r in _rows(zf, "calendar_dates.txt")),
            )
            feed_version = next(
                (r.get("feed_version", "") for r in _rows(zf, "feed_info.txt")), ""
            )
        log.info("Tablas cargadas en %.0fs; indexando...", time.time() - t0)
        con.execute("CREATE INDEX st_trip_seq ON stop_times(trip_idx, seq)")
        _build_patterns(con)
        con.executescript(INDEXES.replace(
            "CREATE INDEX st_trip_seq ON stop_times(trip_idx, seq);", ""))
        meta = {
            "schema_version": str(SCHEMA_VERSION),
            "feed_date": feed_date,
            "feed_version": feed_version,
            "source_url": source_url,
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        con.executemany("INSERT INTO meta VALUES (?,?)", meta.items())
        con.commit()
        con.execute("ANALYZE")
        con.commit()
    finally:
        con.close()
    tmp.replace(out_path)
    log.info("Base lista en %.0fs: %s", time.time() - t0, out_path)
    return out_path


def _build_patterns(con: sqlite3.Connection) -> None:
    """Agrupa los viajes por secuencia de paradas (patrón) para planear rutas."""
    route_of, service_of = {}, {}
    for trip, route, service in con.execute("SELECT trip_idx, route_id, service_id FROM trips"):
        route_of[trip], service_of[trip] = route, service
    patterns: dict[tuple, int] = {}
    pattern_rows: list[list] = []
    pattern_stop_rows: list[tuple] = []
    trip_pattern: list[tuple[int, int]] = []
    # (pattern, service) -> [primera salida, última salida] desde la cabecera
    spans: dict[tuple[int, str], list[int]] = {}

    def flush(trip: int, stops: list[str], deps: list[int]) -> None:
        key = (route_of[trip], tuple(stops))
        pid = patterns.get(key)
        if pid is None:
            pid = len(pattern_rows)
            patterns[key] = pid
            pattern_rows.append([pid, key[0], len(stops), 0, trip])
            base = deps[0]
            pattern_stop_rows.extend(
                (pid, i, s, d - base) for i, (s, d) in enumerate(zip(stops, deps))
            )
        pattern_rows[pid][3] += 1
        trip_pattern.append((pid, trip))
        span = spans.setdefault((pid, service_of[trip]), [deps[0], deps[0]])
        span[0], span[1] = min(span[0], deps[0]), max(span[1], deps[0])

    cur = con.execute("SELECT trip_idx, stop_id, dep FROM stop_times ORDER BY trip_idx, seq")
    current, stops, deps = None, [], []
    for trip, stop, dep in cur:
        if trip != current:
            if current is not None:
                flush(current, stops, deps)
            current, stops, deps = trip, [], []
        stops.append(stop)
        deps.append(dep)
    if current is not None:
        flush(current, stops, deps)
    con.executemany("INSERT INTO patterns VALUES (?,?,?,?,?)", pattern_rows)
    con.executemany("INSERT INTO pattern_stops VALUES (?,?,?,?)", pattern_stop_rows)
    con.executemany("UPDATE trips SET pattern_id=? WHERE trip_idx=?", trip_pattern)
    con.executemany("INSERT INTO pattern_service VALUES (?,?,?,?)",
                    ((p, s, a, b) for (p, s), (a, b) in spans.items()))
    # Viajes por frecuencia: la última salida es el fin de la ventana.
    con.execute(
        "UPDATE pattern_service SET last_dep = MAX(last_dep, ("
        " SELECT MAX(f.end) FROM frequencies f JOIN trips t ON t.trip_idx = f.trip_idx"
        " WHERE t.pattern_id = pattern_service.pattern_id"
        " AND t.service_id = pattern_service.service_id))"
        " WHERE EXISTS (SELECT 1 FROM frequencies f JOIN trips t ON t.trip_idx = f.trip_idx"
        " WHERE t.pattern_id = pattern_service.pattern_id"
        " AND t.service_id = pattern_service.service_id)")


def readonly_uri(path: Path | str) -> str:
    """URI de solo lectura válida también en Windows (file:///C:/...)."""
    return Path(path).resolve().as_uri() + "?mode=ro"


def schema_ok(path: Path) -> bool:
    """True si la base existe y fue construida con la versión de esquema actual."""
    try:
        con = sqlite3.connect(readonly_uri(path), uri=True)
        try:
            row = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return False
    return bool(row) and row[0] == str(SCHEMA_VERSION)


def ensure_db(force: bool = False, zip_path: Path | None = None) -> Path:
    """Asegura que exista la base; si no, descarga el GTFS y la construye."""
    out = db_path()
    if out.exists() and not force and schema_ok(out):
        return out
    if zip_path is None:
        feed_date, url = latest_gtfs_url()
        zip_path = data_dir() / f"GTFS_{feed_date}.zip"
        if not zip_path.exists():
            download_gtfs(url, zip_path)
    else:
        feed_date, url = "", str(zip_path)
    return build_db(Path(zip_path), out, source_url=url, feed_date=feed_date)


def main() -> None:
    """CLI: `sitp-mcp-update [--force] [--zip RUTA]`."""
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    ap = argparse.ArgumentParser(description="Descarga el GTFS oficial y construye la base local.")
    ap.add_argument("--force", action="store_true", help="reconstruir aunque ya exista")
    ap.add_argument("--zip", type=Path, help="usar un zip GTFS local en vez de descargarlo")
    args = ap.parse_args()
    path = ensure_db(force=args.force or args.zip is not None, zip_path=args.zip)
    print(path)


if __name__ == "__main__":
    main()
