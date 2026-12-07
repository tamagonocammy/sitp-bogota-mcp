"""Servidor MCP del SITP / TransMilenio de Bogotá."""

from __future__ import annotations

import logging
import sys
import threading
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from . import __version__
from .gtfs_db import db_path, ensure_db, schema_ok
from .transit import NotFound, Transit

log = logging.getLogger("sitp_mcp")

INSTRUCTIONS = """\
Datos del Sistema Integrado de Transporte Público (SITP) de Bogotá: TransMilenio
troncal, alimentadores, rutas duales, zonales urbanas, complementarias, especiales
y TransMiCable, a partir del GTFS oficial de TransMilenio S.A.

Consejos:
- Los paraderos se pueden indicar por nombre ("Banderas", "Portal Américas"),
  por código ("064A08_TM"), por id, o como coordenadas "lat,lon".
- Las estaciones troncales agrupan varios vagones; usa la estación completa.
- Las horas son de Bogotá (UTC-5). Si no se da hora, se usa la actual.
- Los tiempos de viaje son estimados con el horario programado.
- Para desvíos, cierres y novedades en la operación usa `alertas_servicio`;
  `proximos_buses` e `info_ruta` también incluyen las alertas que los afectan.
"""

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                            idempotent_hint=True, open_world_hint=False)

server = MCPServer(
    name="sitp-bogota",
    title="SITP Bogotá",
    instructions=INSTRUCTIONS,
    version=__version__,
)

_transit: Transit | None = None
_lock = threading.Lock()
_build_thread: threading.Thread | None = None
_build_error: str | None = None


def _build_in_background() -> None:
    global _build_error
    try:
        ensure_db()
    except Exception as exc:  # pragma: no cover - depende de la red
        _build_error = str(exc)
        log.exception("No se pudo construir la base")


def transit() -> Transit:
    """Carga la base; si no existe, empieza a construirla en segundo plano."""
    global _transit, _build_thread
    with _lock:
        if _transit is not None:
            return _transit
        path = db_path()
        if path.exists() and schema_ok(path):
            _transit = Transit(path)
            return _transit
        if _build_error:
            raise ToolError(f"No pude descargar el GTFS de TransMilenio: {_build_error}. "
                            "Revisa la conexión y ejecuta `sitp-mcp-update`.")
        if _build_thread is None or not _build_thread.is_alive():
            _build_thread = threading.Thread(target=_build_in_background, daemon=True)
            _build_thread.start()
        raise ToolError("Estoy descargando y preparando los datos del SITP por primera vez "
                        "(tarda 2-3 minutos). Vuelve a intentarlo en un momento. "
                        "Tip: puedes prepararlos antes con el comando `sitp-mcp-update`.")


def _call(fn, *args, **kwargs) -> Any:
    try:
        return fn(*args, **kwargs)
    except (NotFound, ValueError) as exc:
        raise ToolError(str(exc)) from exc


@server.tool(annotations=READ_ONLY)
def buscar_paraderos(texto: str, limite: int = 10) -> dict:
    """Busca paraderos SITP y estaciones de TransMilenio por nombre, código o id.

    Devuelve id, nombre, tipo (estación / paradero), coordenadas y las rutas que paran ahí.
    Ejemplos: "Banderas", "Portal Américas", "Cll 72", "064A08_TM".
    """
    return {"resultados": _call(transit().search_stops, texto, max(1, min(limite, 30)))}


@server.tool(annotations=READ_ONLY)
def paraderos_cercanos(lat: float, lon: float, radio_m: int = 400, limite: int = 15) -> dict:
    """Paraderos y estaciones a menos de `radio_m` metros de una coordenada (máx. 2000 m)."""
    return {"resultados": _call(transit().nearby_stops, lat, lon, radio_m, max(1, min(limite, 50)))}


@server.tool(annotations=READ_ONLY)
def rutas_en_paradero(paradero: str) -> dict:
    """Rutas (troncales, alimentadoras, zonales, etc.) que paran en un paradero o estación."""
    return _call(transit().routes_at_stop, paradero)


@server.tool(annotations=READ_ONLY)
def info_ruta(ruta: str) -> dict:
    """Recorrido, horario (primer y último bus, frecuencia) y tipo de una ruta.

    `ruta` es el código que aparece en el bus: "B72", "G12", "1-1", "H75", "K635"...
    Las rutas zonales en pareja se encuentran por cualquiera de sus dos códigos.
    Devuelve un elemento por sentido o variante de la ruta.
    """
    return _call(transit().route_info, ruta)


@server.tool(annotations=READ_ONLY)
def proximos_buses(
    paradero: str,
    ruta: str | None = None,
    hora: str | None = None,
    fecha: str | None = None,
    ventana_min: int = 60,
    limite: int = 20,
) -> dict:
    """Próximos buses que salen de un paradero o estación.

    Sin `hora`/`fecha` usa la hora actual de Bogotá e intenta usar el GTFS Realtime
    oficial; si no está disponible, usa el horario programado (se indica en "fuente").
    `hora` en formato "HH:MM" (o "6:15 pm"), `fecha` en formato "AAAA-MM-DD".
    `ruta` filtra por código de ruta (ej. "B72").
    """
    return _call(transit().next_departures, paradero, fecha=fecha, hora=hora,
                 ventana_min=ventana_min, ruta=ruta, limite=max(1, min(limite, 50)))


@server.tool(annotations=READ_ONLY)
def planear_viaje(
    origen: str,
    destino: str,
    hora: str | None = None,
    fecha: str | None = None,
    max_opciones: int = 5,
) -> dict:
    """Planea un viaje en el SITP entre dos lugares: rutas directas o con un transbordo.

    `origen` y `destino` pueden ser nombres de paradero/estación, códigos, ids o
    coordenadas "lat,lon" (se buscan paraderos a menos de 600 m). Los tiempos son
    estimados con el horario programado. Se comprueba la salida de cada bus después
    de la caminata; la llegada estimada incluye caminatas y esperas. En servicios
    por frecuencia, la espera y las conexiones son aproximadas.
    """
    return _call(transit().plan_trip, origen, destino, fecha=fecha, hora=hora,
                 max_opciones=max(1, min(max_opciones, 10)))


@server.tool(annotations=READ_ONLY)
def alertas_servicio(ruta: str | None = None, paradero: str | None = None,
                     limite: int = 30) -> dict:
    """Alertas de servicio vigentes de TransMilenio/SITP: desvíos, cierres, demoras.

    Vienen del feed oficial de alertas (GTFS Realtime). Sin filtros devuelve todas,
    de la más reciente a la más antigua. `ruta` filtra por código ("C154", "GK542")
    o por el id numérico que trae la alerta; `paradero` por nombre, código o id
    (una estación incluye todos sus vagones). Cada alerta trae título, detalle,
    desde cuándo, rutas y paraderos afectados. Si el feed no responde, `estado`
    lo indica y la lista viene vacía.
    """
    return _call(transit().service_alerts, ruta=ruta, paradero=paradero,
                 limite=max(1, min(limite, 100)))


@server.tool(annotations=READ_ONLY)
def info_datos() -> dict:
    """Versión del GTFS usada, fecha de construcción y estado del tiempo real y las alertas."""
    t = transit()
    info = t.info()
    rt = t.realtime.trip_updates()
    info["tiempo_real_estado"] = "disponible" if rt.ok else f"no disponible ({rt.error})"
    alerts = t.realtime.service_alerts()
    info["alertas_estado"] = (f"disponible ({len(alerts.alerts)} en el feed)" if alerts.ok
                              else f"no disponible ({alerts.error})")
    return info


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(message)s")
    server.run("stdio")


if __name__ == "__main__":
    main()
