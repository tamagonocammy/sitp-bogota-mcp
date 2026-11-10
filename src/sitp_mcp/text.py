"""Utilidades de texto y tiempo."""

from __future__ import annotations

import math
import re
import unicodedata

# Abreviaturas comunes en los nombres de paraderos del SITP.
_ABBREV = {
    "cll": "calle",
    "cl": "calle",
    "kr": "carrera",
    "kra": "carrera",
    "cra": "carrera",
    "cr": "carrera",
    "k": "carrera",
    "av": "avenida",
    "ak": "avenida carrera",
    "ac": "avenida calle",
    "dg": "diagonal",
    "tv": "transversal",
    "br": "barrio",
    "pte": "puente",
    "est": "estacion",
}


def normalize(text: str) -> str:
    """Minúsculas, sin tildes, sin signos y con abreviaturas expandidas."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    words = [_ABBREV.get(w, w) for w in text.split()]
    return " ".join(words)


def route_key(short_name: str) -> str:
    """Clave para comparar códigos de ruta: 'b 72' == 'B72', '1-1' != '11'."""
    s = unicodedata.normalize("NFKD", short_name or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"[\s.]+", "", s)


def secs_to_hhmm(secs: int) -> str:
    """Segundos desde la medianoche del día de servicio -> 'HH:MM' (24h, mod 24)."""
    secs = int(secs) % 86400
    return f"{secs // 3600:02d}:{(secs % 3600) // 60:02d}"


def hms_to_secs(value: str) -> int:
    h, m, s = value.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + int(float(s))


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def walk_minutes(meters: float) -> int:
    """Minutos caminando a ~4.5 km/h, mínimo 1 si hay distancia."""
    if meters <= 0:
        return 0
    return max(1, round(meters / 75))
