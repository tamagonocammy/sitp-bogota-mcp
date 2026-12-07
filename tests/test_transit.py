from datetime import datetime

import pytest

from sitp_mcp import transit as transit_mod
from sitp_mcp.realtime import RealtimeClient
from sitp_mcp.text import normalize, route_key, split_paired_route
from sitp_mcp.transit import BOGOTA, NotFound, Transit, parse_when

TUESDAY = "2026-11-10"
HOLIDAY_TUESDAY = "2026-11-17"


def test_text_helpers():
    assert normalize("Cll 38 Sur - Kr 78") == "calle 38 sur carrera 78"
    assert normalize("Estación Álamos") == "estacion alamos"
    assert route_key("b 72") == route_key("B72")
    assert route_key("1-1") != route_key("11")


def test_parse_when_12h_clock():
    assert parse_when(TUESDAY, "6:15 pm").strftime("%H:%M") == "18:15"
    assert parse_when(TUESDAY, "12:05 am").strftime("%H:%M") == "00:05"
    with pytest.raises(ValueError):
        parse_when(TUESDAY, "mañana")


def test_build_counts(transit):
    info = transit.info()
    assert info["estaciones"] == 3
    assert info["paraderos"] == 17
    assert info["rutas"] == 15


def test_search_groups_vagones_under_station(transit):
    res = transit.search_stops("sol")
    assert res[0]["id"] == "S" and res[0]["tipo"] == "estación"
    assert res[0]["rutas"] == ["B1"]
    assert transit.search_stops("F002")[0]["id"] == "T1"   # código exacto
    assert transit.search_stops("calle 38")[0]["id"] == "B"  # abreviatura Cll
    assert transit.search_stops("nada que ver") == []


def test_nearby(transit):
    res = transit.nearby_stops(4.6241, -74.1560, radius_m=200)
    assert [r["id"] for r in res][:2] == ["C", "D"]
    assert res[0]["distancia_m"] < 20


def test_routes_at_stop_excludes_terminal(transit):
    res = transit.routes_at_stop("Universo")
    assert res["rutas"] == []
    assert [r["ruta"] for r in res["rutas_que_solo_terminan_aqui"]] == ["B1"]


def test_route_info(transit):
    info = transit.route_info("b1")["sentidos_o_variantes"][0]
    assert [p["id"] for p in info["recorrido"]] == ["S1", "T1", "U1"]
    assert info["duracion_aprox_min"] == 15
    weekday = next(h for h in info["horario"] if h["dias"] == "lunes a viernes")
    assert weekday["primer_bus"] == "07:00" and weekday["salidas"] == 3
    # El viaje de las 24:20 sale de madrugada: no debe parecer medianoche del mismo día.
    assert weekday["ultimo_bus"] == "00:20 (día siguiente)"
    sunday = next(h for h in info["horario"] if h["dias"].startswith("domingos"))
    assert sunday["dias"] == "domingos y festivos"
    with pytest.raises(NotFound):
        transit.route_info("Z999")
    # '11' no debe confundirse con '1-1' ni con '10-1'
    assert transit.find_routes("11") == ["R5"]


def test_next_departures_weekday(transit):
    res = transit.next_departures("Estación Sol", fecha=TUESDAY, hora="06:55")
    assert [(d["ruta"], d["hora"]) for d in res["proximos"]] == [("B1", "07:00"), ("B1", "07:10")]
    assert all(d["fuente"] == "horario programado" for d in res["proximos"])


def test_next_departures_skips_terminal(transit):
    res = transit.next_departures("Universo", fecha=TUESDAY, hora="07:00")
    assert res["proximos"] == []


def test_holiday_uses_sunday_service(transit):
    res = transit.next_departures("Sol", fecha=HOLIDAY_TUESDAY, hora="06:55", ventana_min=180)
    assert [d["hora"] for d in res["proximos"]] == ["09:00"]


def test_after_midnight_trip(transit):
    # El viaje 24:20 del lunes sale el martes a las 00:20.
    res = transit.next_departures("Sol", fecha=TUESDAY, hora="00:10")
    assert [d["hora"] for d in res["proximos"]] == ["00:20"]


def test_frequency_based_cable(transit):
    res = transit.next_departures("Cable Estación 1", fecha=TUESDAY, hora="07:00",
                                  ventana_min=30, limite=10)
    horas = [d["hora"] for d in res["proximos"]]
    assert horas == ["07:00", "07:10", "07:20"]  # máx. 3 por ruta para dar espacio a otras
    assert "cada 600 s" in res["proximos"][0]["nota"]


def test_plan_direct(transit):
    res = transit.plan_trip("Sol", "Universo", fecha=TUESDAY, hora="06:50")
    best = res["opciones"][0]
    assert best["transbordos"] == 0
    assert best["tramos"][0]["ruta"] == "B1"
    assert best["tramos"][0]["min_en_bus"] == 15
    assert best["tramos"][0]["proxima_salida_programada"] == "07:00"


def test_plan_with_transfer_and_walk(transit):
    res = transit.plan_trip("Br. Alamos", "Hospital Kennedy", fecha=TUESDAY, hora="07:00")
    best = res["opciones"][0]
    assert best["transbordos"] == 1
    assert [t["ruta"] for t in best["tramos"]] == ["10-1", "Z2"]
    assert best["caminar_en_transbordo_min"] >= 1


@pytest.mark.parametrize(("fecha", "hora", "salidas", "llegada", "total"), [
    (TUESDAY, "06:59", ["07:00", "07:20"], "07:35", 36),
    (TUESDAY, "07:09", ["07:10", "07:30"], "07:45", 36),
    ("2026-11-11", "07:09", [], None, None),
])
def test_transfer_after_walking(transit, fecha, hora, salidas, llegada, total):
    opciones = transit.plan_trip("Sol", "Hospital Kennedy", fecha=fecha, hora=hora)["opciones"]
    if not salidas:
        assert opciones == []
        return
    opcion, = opciones
    assert opcion["caminar_en_transbordo_min"] == 4
    assert [leg["proxima_salida_programada"] for leg in opcion["tramos"]] == salidas
    assert opcion["llegada_estimada"] == f"{fecha} {llegada}"
    assert opcion["tiempo_total_estimado_min"] == total
    if hora == "07:09":
        assert opcion["tramos"][0]["llegada_estimada"] == f"{fecha} 07:18"
        assert opcion["tramos"][1]["espera_estimada_min"] == 8


def test_walk_before_first_boarding(transit):
    opcion = transit.plan_trip("4.6308,-74.1500", "Universo", fecha=TUESDAY,
                               hora="06:59")["opciones"][0]
    assert opcion["tramos"][0]["proxima_salida_programada"] == "07:10"


def test_plan_from_coordinates(transit):
    res = transit.plan_trip("4.6301,-74.1501", "Trébol", fecha=TUESDAY, hora="06:50")
    assert res["opciones"][0]["tramos"][0]["ruta"] == "B1"
    assert res["opciones"][0]["caminar_al_inicio_min"] >= 1


def test_plan_service_day_after_midnight(transit):
    plan = transit.plan_trip("Sol", "Universo", fecha=TUESDAY, hora="00:10")["opciones"][0]
    assert plan["tramos"][0]["proxima_salida_programada"] == "00:20"
    assert plan["llegada_estimada"] == f"{TUESDAY} 00:35"
    assert plan["tiempo_total_estimado_min"] == 25


def test_no_transfer_onto_direct_route(transit):
    # D7 va directo de V a Y (sale 13:10, llega 13:25). "X7 hasta W y luego el D7 de
    # las 13:00" llega antes, pero no tiene sentido ofrecerlo: es la misma ruta.
    res = transit.plan_trip("Villa Rápida", "Yerbabuena Final", fecha=TUESDAY, hora="13:01")
    assert [[t["ruta"] for t in o["tramos"]] for o in res["opciones"]] == [["D7"]]


def test_plan_frequency_not_exact(transit):
    plan = transit.plan_trip("K1", "K2", fecha=TUESDAY, hora="07:01")["opciones"][0]
    assert plan["tramos"][0]["proxima_salida_programada"] == "por frecuencia"
    assert plan["tramos"][0]["frecuencia_seg"] == 600
    assert "aproximadas" in plan["nota"]


def test_plan_no_route(transit):
    res = transit.plan_trip("Cable Estación 1", "Hospital Kennedy", fecha=TUESDAY, hora="07:00")
    assert res["opciones"] == []


def test_realtime_overrides_schedule(db_file, tmp_path, monkeypatch):
    from google.transit import gtfs_realtime_pb2 as rt

    feed = rt.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = 1
    e = feed.entity.add(id="1")
    e.trip_update.trip.trip_id = "b1_0700"
    stu = e.trip_update.stop_time_update.add(stop_id="S1")
    stu.departure.time = int(datetime(2026, 11, 10, 7, 4, tzinfo=BOGOTA).timestamp())
    e2 = feed.entity.add(id="2")
    e2.trip_update.trip.trip_id = "b1_0710"
    e2.trip_update.trip.schedule_relationship = rt.TripDescriptor.CANCELED
    pb = tmp_path / "tu.pb"
    pb.write_bytes(feed.SerializeToString())

    monkeypatch.setattr(transit_mod, "bogota_now",
                        lambda: datetime(2026, 11, 10, 6, 58, tzinfo=BOGOTA))
    t = Transit(db_file, realtime=RealtimeClient(url=pb.as_uri(), alerts_url=""))
    res = t.next_departures("Sol")
    assert res["tiempo_real"] == "disponible"
    assert [(d["hora"], d["fuente"]) for d in res["proximos"]] == [("07:04", "tiempo real")]


def test_realtime_failure_falls_back(db_file, tmp_path, monkeypatch):
    bad = tmp_path / "bad.pb"
    bad.write_bytes(b"<html>500 - Internal server error</html>")
    monkeypatch.setattr(transit_mod, "bogota_now",
                        lambda: datetime(2026, 11, 10, 6, 58, tzinfo=BOGOTA))
    t = Transit(db_file, realtime=RealtimeClient(url=bad.as_uri(), alerts_url=""))
    res = t.next_departures("Sol")
    assert res["tiempo_real"].startswith("no disponible")
    assert res["proximos"][0]["fuente"] == "horario programado"


def test_plan_ignores_routes_not_running_that_day(transit):
    weekday = transit.plan_trip("Br. Alamos", "Hospital Kennedy", fecha=TUESDAY, hora="07:00")
    assert "CV1" not in {t["ruta"] for o in weekday["opciones"] for t in o["tramos"]}
    sunday = transit.plan_trip("Br. Alamos", "Hospital Kennedy", fecha="2026-11-15", hora="07:30")
    assert sunday["opciones"][0]["tramos"][0]["ruta"] == "CV1"
    assert sunday["opciones"][0]["transbordos"] == 0


def test_plan_ignores_routes_outside_operating_hours(transit):
    late = transit.plan_trip("Sol", "Universo", fecha=TUESDAY, hora="23:30")
    assert late["opciones"][0]["tramos"][0]["proxima_salida_programada"] == "00:20"
    night = transit.plan_trip("Sol", "Universo", fecha=TUESDAY, hora="03:00")
    assert night["opciones"] == []


# ---------------------------------------------------------------- bugs vistos en vivo


def test_loop_route_arrival_is_not_a_departure(transit):
    # L9 empieza y termina en A: la llegada de l9_a (07:20) no es una salida;
    # solo debe aparecer la salida de l9_b a la misma hora, una sola vez.
    res = transit.next_departures("Br. Alamos", ruta="L9", fecha=TUESDAY, hora="07:15")
    assert [d["hora"] for d in res["proximos"]] == ["07:20"]


def test_search_prefers_stops_with_service(transit):
    # "Hospital Sur" es más corto pero no tiene rutas; "Hospital Kennedy" sí.
    assert transit.search_stops("hospital")[0]["nombre"] == "Hospital Kennedy"


def test_inexact_place_match_warns(transit):
    res = transit.plan_trip("hospital", "Br. Alamos", fecha=TUESDAY, hora="09:55")
    assert "Hospital Kennedy" in res["aviso"]
    exact = transit.plan_trip("Hospital Kennedy", "Br. Alamos", fecha=TUESDAY, hora="09:55")
    assert "aviso" not in exact


def test_plan_drops_transfers_that_reuse_a_direct_route(transit):
    # 10-1 va directo de A a C: "10-1 hasta B y luego Q5" es un transbordo absurdo.
    res = transit.plan_trip("Br. Alamos", "Plaza Central", fecha=TUESDAY, hora="07:00")
    assert [[t["ruta"] for t in o["tramos"]] for o in res["opciones"]] == [["10-1"]]


def test_plan_options_are_not_repeated(transit):
    # Z2 tiene dos route_id; la combinación 10-1 + Z2 debe salir una sola vez.
    res = transit.plan_trip("Br. Alamos", "Hospital Kennedy", fecha=TUESDAY, hora="07:00")
    combos = [tuple(t["ruta"] for t in o["tramos"]) for o in res["opciones"]]
    assert combos.count(("10-1", "Z2")) == 1


def test_plan_drops_much_slower_options(transit):
    # Z9 es directa pero tarda 3 h; 10-1 + Z2 tarda ~40 min. El rodeo no se ofrece.
    res = transit.plan_trip("Br. Alamos", "Hospital Kennedy", fecha=TUESDAY, hora="07:00")
    assert "Z9" not in {t["ruta"] for o in res["opciones"] for t in o["tramos"]}


def test_split_paired_route():
    assert split_paired_route("HK635", "K635 Montevideo || H635 Arborizadora Alta") == (
        "K635 · H635", "Montevideo · Arborizadora Alta", ["K635", "H635"])
    assert split_paired_route("AC153", "A153 Centro || C153 Suba La Gaitana Ciclovía") == (
        "A153 · C153", "Centro · Suba La Gaitana (Ciclovía)", ["A153", "C153"])
    assert split_paired_route("FZ63", "F63 Pradera || Z63 Tibanica Festivo")[1] == \
        "Pradera · Tibanica (Festivo)"
    # Sin códigos, o con un solo código: la ruta queda tal cual.
    assert split_paired_route("8-1", "Kennedy Central || Banderas") == (
        "8-1", "Kennedy Central || Banderas", [])
    assert split_paired_route("M86", "KR 7 CLL 107A || K86 Portal ElDorado") == (
        "M86", "KR 7 CLL 107A || K86 Portal ElDorado", ["K86"])
    assert split_paired_route("B1", "Universo") == ("B1", "Universo", [])


@pytest.mark.parametrize("ref", ["H635", "HK635", "h 635"])
def test_paired_route_found_by_any_code(transit, ref):
    (info,) = transit.route_info(ref)["sentidos_o_variantes"]
    assert info["route_id"] == "R11"
    assert info["ruta"] == "K635 · H635"
    assert info["hacia"] == "Montevideo · Arborizadora Alta"
    assert [p["id"] for p in info["recorrido"]] == ["M1", "M2"]


def test_exact_code_ranks_before_alias(transit):
    variants = transit.route_info("K635")["sentidos_o_variantes"]
    assert [v["route_id"] for v in variants] == ["R13", "R11"]
    assert variants[1]["ruta"] == "K635 · H635"


def test_paired_route_with_service_suffix(transit):
    (info,) = transit.route_info("C153")["sentidos_o_variantes"]
    assert info["route_id"] == "R12"
    assert (info["ruta"], info["hacia"]) == ("A153 · C153", "Centro · Suba La Gaitana (Ciclovía)")


def test_paired_route_label_everywhere(transit):
    stop = transit.routes_at_stop("Barrio Montevideo")
    assert sorted(r["ruta"] for r in stop["rutas"]) == ["K635", "K635 · H635"]
    assert sorted(transit.search_stops("Barrio Montevideo")[0]["rutas"]) == ["K635", "K635 · H635"]
    deps = transit.next_departures("Barrio Montevideo", fecha=TUESDAY, hora="05:50")
    assert deps["proximos"][0]["ruta"] == "K635 · H635"
    with pytest.raises(NotFound):
        transit.route_info("K636")


def _alerts_feed(tmp_path):
    from google.transit import gtfs_realtime_pb2 as rt

    def ts(h, m):
        return int(datetime(2026, 11, 10, h, m, tzinfo=BOGOTA).timestamp())

    feed = rt.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    # Desvío de la 10-1 en B; el fin a 2 s del inicio (así lo publica TransMilenio).
    a = feed.entity.add(id="obras").alert
    a.header_text.translation.add(text="Obras Cll 38", language="es")
    a.description_text.translation.add(text="Novedad en la operacion en linea R2")
    a.effect, a.cause = rt.Alert.DETOUR, rt.Alert.CONSTRUCTION
    a.active_period.add(start=ts(6, 50), end=ts(6, 50) + 2)
    a.informed_entity.add(route_id="R2")
    a.informed_entity.add(stop_id="B")
    # Ruta que no está en el GTFS publicado, en un vagón de la estación Sol.
    b = feed.entity.add(id="marcha").alert
    b.header_text.translation.add(text="manifestaciones")
    b.active_period.add(start=ts(6, 55))
    b.informed_entity.add(route_id="99999")
    b.informed_entity.add(stop_id="S1")
    # Ya vencida: tiene un fin real antes de la hora de consulta.
    c = feed.entity.add(id="vieja").alert
    c.header_text.translation.add(text="Cierre de madrugada")
    c.active_period.add(start=ts(4, 0), end=ts(6, 0))
    c.informed_entity.add(route_id="R2")
    pb = tmp_path / "alerts.pb"
    pb.write_bytes(feed.SerializeToString())
    return pb


@pytest.fixture()
def alerting(db_file, tmp_path, monkeypatch):
    monkeypatch.setattr(transit_mod, "bogota_now",
                        lambda: datetime(2026, 11, 10, 6, 58, tzinfo=BOGOTA))
    rt = RealtimeClient(url="", alerts_url=_alerts_feed(tmp_path).as_uri())
    return Transit(db_file, realtime=rt)


def test_service_alerts_all(alerting):
    res = alerting.service_alerts()
    assert res["estado"] == "disponible" and res["total"] == 2
    newest, obras = res["alertas"]
    assert newest["titulo"] == "manifestaciones" and newest["desde"] == "2026-11-10 06:55"
    assert newest["rutas"] == ["id 99999 (no está en el GTFS publicado)"]
    assert newest["paraderos"] == [{"id": "S1", "nombre": "Sol T1", "codigo": "F001"}]
    assert obras["efecto"] == "desvío" and obras["causa"] == "obras"
    assert obras["rutas"] == ["10-1"] and "hasta" not in obras
    assert obras["detalle"].startswith("Novedad")


def test_service_alerts_filters(alerting):
    assert [a["titulo"] for a in alerting.service_alerts(ruta="10-1")["alertas"]] == ["Obras Cll 38"]
    assert alerting.service_alerts(ruta="99999")["total"] == 1
    # Una estación incluye sus vagones.
    assert [a["titulo"] for a in alerting.service_alerts(paradero="Estación Sol")["alertas"]] \
        == ["manifestaciones"]
    none = alerting.service_alerts(paradero="Hospital Kennedy")
    assert none["total"] == 0 and none["nota"].startswith("No hay alertas")
    with pytest.raises(NotFound):
        alerting.service_alerts(ruta="XX99")


def test_alerts_embedded(alerting):
    assert [a["titulo"] for a in alerting.next_departures("Sol")["alertas"]] == ["manifestaciones"]
    assert [a["titulo"] for a in alerting.next_departures("Br. Alamos")["alertas"]] == ["Obras Cll 38"]
    assert [a["titulo"] for a in alerting.route_info("10-1")["alertas_vigentes"]] == ["Obras Cll 38"]
    assert "alertas_vigentes" not in alerting.route_info("Z2")
    # Con hora explícita no es una consulta en vivo: no se mezclan alertas.
    assert "alertas" not in alerting.next_departures("Sol", hora="07:00")


def test_alerts_feed_down(db_file, tmp_path):
    bad = tmp_path / "bad.pb"
    bad.write_bytes(b"<html>500 - Internal server error</html>")
    t = Transit(db_file, realtime=RealtimeClient(url="", alerts_url=bad.as_uri()))
    res = t.service_alerts()
    assert res["estado"].startswith("no disponible") and res["alertas"] == []
    assert "alertas_vigentes" not in t.route_info("10-1")
