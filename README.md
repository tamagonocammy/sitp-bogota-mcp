# 🚌 sitp-bogota-mcp

Servidor [MCP](https://modelcontextprotocol.io) para consultar el **SITP y TransMilenio de Bogotá** desde Claude (u otro asistente compatible con MCP), usando los **datos abiertos oficiales** de TransMilenio S.A.

Pregúntale cosas como:

- *"¿Qué rutas paran en la estación Banderas?"*
- *"¿Cuándo pasa el próximo bus por el paradero 064A08_TM?"*
- *"¿Cómo llego de Portal Américas a la Universidad Nacional mañana a las 7?"*
- *"¿A qué hora sale el primer B72 los domingos?"*

Cubre **todo el SITP**: troncales, alimentadores, rutas duales, zonales urbanas, complementarias, especiales y TransMiCable.

## Herramientas

| Herramienta | Qué hace |
|---|---|
| `buscar_paraderos` | Busca paraderos y estaciones por nombre, código (`064A08_TM`) o id. Entiende abreviaturas (*Cll*, *Kr*, *Av*…) y no le importan las tildes. |
| `paraderos_cercanos` | Paraderos y estaciones cerca de una coordenada. |
| `rutas_en_paradero` | Rutas que paran en un paradero o estación (todas sus plataformas o vagones). |
| `info_ruta` | Recorrido, tipo, primer y último bus y frecuencia promedio de una ruta. |
| `proximos_buses` | Próximas salidas de un paradero. Usa el **GTFS Realtime** oficial cuando está disponible y, si no, el horario programado. |
| `planear_viaje` | Rutas directas o con un transbordo entre dos lugares (nombres, códigos o `lat,lon`), con caminatas y tiempo estimado. |
| `info_datos` | Versión del GTFS cargada y estado del tiempo real. |

## Instalación

Necesitas Python 3.10 o superior. La forma más fácil es con [uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/TU-USUARIO/sitp-bogota-mcp.git
cd sitp-bogota-mcp
uv sync
uv run sitp-mcp-update      # descarga el GTFS oficial (~120 MB) y arma la base (1-2 min)
```

También funciona con `pip install -e .` y luego `sitp-mcp-update`.

### Configurarlo en Claude Desktop

En `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "sitp-bogota": {
      "command": "uv",
      "args": ["--directory", "/ruta/a/sitp-bogota-mcp", "run", "sitp-mcp"]
    }
  }
}
```

### Claude Code

```bash
claude mcp add sitp-bogota -- uv --directory /ruta/a/sitp-bogota-mcp run sitp-mcp
```

## Datos

- **GTFS estático:** el servidor busca automáticamente la versión más reciente en el [Portal de Datos Abiertos de TransMilenio](https://datosabiertos-transmilenio.hub.arcgis.com/) (se publica cada pocas semanas). Para actualizar: `sitp-mcp-update --force`.
- **GTFS Realtime:** `https://gis.transmilenio.gov.co/gtfs/tripupdate.pb` ([anunciado en noviembre de 2026](https://bogota.gov.co/mi-ciudad/movilidad/2026-11/transmilenio-conecta-la-operacion-del-sistema-con-tecnologia-bogota)). Si no responde, el servidor sigue funcionando con horarios programados y lo indica en cada respuesta.
- La base local se guarda en `~/.sitp-mcp/` (≈550 MB). Cambia la carpeta con `SITP_MCP_DATA`.

| Variable | Para qué |
|---|---|
| `SITP_MCP_DATA` | Carpeta de la base local (por defecto `~/.sitp-mcp`). |
| `SITP_RT_TRIP_UPDATES_URL` | URL alternativa del feed de tiempo real. |
| `SITP_RT_DISABLE=1` | Desactiva el tiempo real. |

## Limitaciones

- Los tiempos de viaje salen del **horario programado**: no incluyen trancones ni la espera exacta en el paradero.
- La planeación busca viajes **directos o con un transbordo**; no reemplaza a TransMiApp para trayectos muy complejos.
- Algunos nombres de paraderos vienen tal cual en el GTFS oficial (por ejemplo `FF425_8-6`).

## Desarrollo

```bash
uv sync --extra dev
uv run pytest
```

Las pruebas usan un GTFS miniatura inventado (`tests/conftest.py`), así que no necesitan internet.

## Licencia

[MIT](LICENSE). Los datos son de TransMilenio S.A., publicados como datos abiertos. Este proyecto no es oficial ni está afiliado a TransMilenio.

---

### English

MCP server for Bogotá's public transport (SITP / TransMilenio) built on TransMilenio's official open GTFS and GTFS-Realtime feeds. Tools: stop search, nearby stops, routes at a stop, route info, next departures (realtime with schedule fallback) and trip planning with up to one transfer. Install with `uv sync && uv run sitp-mcp-update`, then add `uv run sitp-mcp` to your MCP client. MIT licensed.
