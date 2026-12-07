"""Prueba de punta a punta: un cliente MCP real lanza el servidor por stdio."""

import json
import os
import shutil
import sys

import anyio
from mcp import Client
from mcp.client.stdio import StdioServerParameters


def test_stdio_server_end_to_end(db_file, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    shutil.copy(db_file, data / "sitp.sqlite")
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "sitp_mcp.server"],
        env={**os.environ, "SITP_MCP_DATA": str(data), "SITP_RT_DISABLE": "1"},
    )

    async def run():
        async with Client(params) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            assert tools == {"buscar_paraderos", "paraderos_cercanos", "rutas_en_paradero",
                             "info_ruta", "proximos_buses", "planear_viaje", "info_datos",
                             "alertas_servicio"}
            res = await client.call_tool("buscar_paraderos", {"texto": "trebol"})
            assert not res.is_error
            payload = res.structured_content or json.loads(res.content[0].text)
            assert payload["resultados"][0]["nombre"] == "Estación Trébol"

            res = await client.call_tool("planear_viaje", {
                "origen": "Br. Alamos", "destino": "Hospital Kennedy",
                "fecha": "2026-11-10", "hora": "07:00"})
            payload = res.structured_content or json.loads(res.content[0].text)
            assert [t["ruta"] for t in payload["opciones"][0]["tramos"]] == ["10-1", "Z2"]

            res = await client.call_tool("info_ruta", {"ruta": "XX99"})
            assert res.is_error
            assert "No encontré la ruta" in res.content[0].text

    anyio.run(run)
