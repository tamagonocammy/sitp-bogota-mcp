"""GTFS miniatura inventado para probar sin red.

Mapa (todo cerca de Kennedy, coordenadas aproximadas):

  Estación S (vagón S1) ──B1──▶ Estación T (T1) ──B1──▶ Estación U (U1, terminal)
  Paradero A ──10-1──▶ B ──10-1──▶ C      (C y D están a ~100 m)
  Paradero D ──Z2──▶ E
  Ruta CV1 (solo domingos y festivos): A ──▶ E directo
  Cable K1 ──TC1──▶ K2 (por frecuencia, cada 10 min de 05:00 a 08:00)
  Alimentador circular L9: A ──▶ B ──▶ A (empieza y termina en A)
  Ruta Q5: B ──▶ C (sirve para un transbordo absurdo con 10-1, que ya va directo)
  Ruta Z2 tiene dos route_id (R3 y R8), como pasa en el GTFS real
  Ruta Z9: A ──▶ E directo pero en 3 horas (un rodeo que no vale la pena)
  Ruta en pareja HK635 (como publica el GTFS real): M1 ──▶ M2; el bus dice K635 o H635
  Ruta K635 aparte (R13) con el mismo código que un lado de HK635: va primero al buscar K635
  Ruta en pareja AC153 de Ciclovía (domingos): M2 ──▶ M1
  Ruta D7: V ──▶ W ──▶ Y directo; X7: V ──▶ W, más rápido, alcanza un D7 anterior en W
  "Hospital Sur" no tiene rutas y está lejos (prueba el orden de búsqueda)
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

FILES = {
    "agency.txt": """agency_id,agency_name,agency_url,agency_timezone
1,Transmilenio-Troncal,http://x,America/Bogota
2,Alimentador,http://x,America/Bogota
3,Zonal-Urbano,http://x,America/Bogota
7,TransMiCable,http://x,America/Bogota
""",
    "stops.txt": """stop_id,stop_code,stop_name,stop_lat,stop_lon,location_type,parent_station
S,,Estación Sol,4.6300,-74.1500,1,
S1,F001,Sol T1,4.6300,-74.1500,0,S
T,,Estación Trébol,4.6400,-74.1400,1,
T1,F002,Trébol T1,4.6400,-74.1400,0,T
U,,Estación Universo,4.6500,-74.1300,1,
U1,F003,Universo T1,4.6500,-74.1300,0,U
A,001A01_TM,Br. Alamos,4.6200,-74.1600,0,
B,002A01_TM,Cll 38 Sur - Kr 78,4.6220,-74.1580,0,
C,003A01_TM,Plaza Central,4.6240,-74.1560,0,
D,004A01_TM,Plaza Central Frente,4.6248,-74.1560,0,
E,005A01_TM,Hospital Kennedy,4.6400,-74.1700,0,
K1,,Cable Estación 1,4.5000,-74.1300,0,
K2,,Cable Estación 2,4.5100,-74.1400,0,
H,900A01_TM,Hospital Sur,4.7000,-74.0500,0,
M1,901A01_TM,Barrio Montevideo,4.8000,-74.0000,0,
M2,902A01_TM,Arborizadora Alta,4.8100,-74.0100,0,
P,903A01_TM,Enlace Norte,4.64269,-74.1400,0,
V,904A01_TM,Villa Rápida,4.9000,-74.2000,0,
W,905A01_TM,Cruce Rápido,4.9100,-74.2000,0,
Y,906A01_TM,Yerbabuena Final,4.9200,-74.2000,0,
""",
    "routes.txt": """route_id,agency_id,route_short_name,route_long_name,route_type,route_color
R1,1,B1,Universo,3,ff0000
R2,3,10-1,Plaza Central,3,0000ff
R3,3,Z2,Hospital Kennedy,3,0000ff
R4,7,TC1,Cable,6,ffffff
R5,3,11,Otra ruta,3,0000ff
R6,3,CV1,Hospital Kennedy Ciclovía,3,0000ff
R7,2,L9,Circular Alamos,3,00ff00
R8,3,Z2,Hospital Kennedy,3,0000ff
R9,3,Q5,Plaza Central,3,0000ff
R10,3,Z9,Hospital Kennedy por el Rodeo,3,0000ff
R11,3,HK635,K635 Montevideo || H635 Arborizadora Alta,3,0000ff
R13,3,K635,Montevideo Express,3,0000ff
R12,3,AC153,A153 Centro || C153 Suba La Gaitana Ciclovía,3,0000ff
R14,3,D7,Yerbabuena,3,0000ff
R15,3,X7,Cruce Rápido,3,0000ff
""",
    "trips.txt": """route_id,service_id,trip_id,trip_headsign
R1,1,b1_0700,
R1,1,b1_0710,
R1,1,b1_2420,
R1,4,b1_dom,
R2,1,r2_0705,
R3,1,z2_0730,
R3,1,enlace_0720,
R3,refuerzo,enlace_0730,
R4,1,cable,
R5,1,r5,
R6,4,cv1,
R7,1,l9_a,
R7,1,l9_b,
R8,1,z2b_0740,
R9,1,q5_0712,
R10,1,z9_0702,
R11,1,hk635_0600,
R13,1,k635x,
R12,4,ac153_dom,
R14,1,d7_1300,
R14,1,d7_1310,
R15,1,x7_1302,
""",
    "stop_times.txt": """trip_id,arrival_time,departure_time,stop_id,stop_sequence
b1_0700,07:00:00,07:00:00,S1,1
b1_0700,07:08:00,07:08:00,T1,2
b1_0700,07:15:00,07:15:00,U1,3
b1_0710,07:10:00,07:10:00,S1,1
b1_0710,07:18:00,07:24:00,T1,2
b1_0710,07:25:00,07:25:00,U1,3
b1_2420,24:20:00,24:20:00,S1,1
b1_2420,24:28:00,24:28:00,T1,2
b1_2420,24:35:00,24:35:00,U1,3
b1_dom,09:00:00,09:00:00,S1,1
b1_dom,09:08:00,09:08:00,T1,2
b1_dom,09:15:00,09:15:00,U1,3
r2_0705,07:05:00,07:05:00,A,1
r2_0705,07:10:00,07:10:00,B,2
r2_0705,07:15:00,07:15:00,C,3
z2_0730,07:30:00,07:30:00,D,1
z2_0730,07:45:00,07:45:00,E,2
enlace_0720,07:20:00,07:20:00,P,1
enlace_0720,07:35:00,07:35:00,E,2
enlace_0730,07:30:00,07:30:00,P,1
enlace_0730,07:45:00,07:45:00,E,2
cable,05:00:00,05:00:00,K1,1
cable,05:06:00,05:06:00,K2,2
r5,10:00:00,10:00:00,E,1
r5,10:10:00,10:10:00,A,2
cv1,08:00:00,08:00:00,A,1
cv1,08:20:00,08:20:00,E,2
l9_a,07:00:00,07:00:00,A,1
l9_a,07:10:00,07:10:00,B,2
l9_a,07:20:00,07:20:00,A,3
l9_b,07:20:00,07:20:00,A,1
l9_b,07:30:00,07:30:00,B,2
l9_b,07:40:00,07:40:00,A,3
z2b_0740,07:40:00,07:40:00,D,1
z2b_0740,07:55:00,07:55:00,E,2
q5_0712,07:12:00,07:12:00,B,1
q5_0712,07:16:00,07:16:00,C,2
z9_0702,07:02:00,07:02:00,A,1
z9_0702,10:02:00,10:02:00,E,2
hk635_0600,06:00:00,06:00:00,M1,1
hk635_0600,06:20:00,06:20:00,M2,2
k635x,06:30:00,06:30:00,M1,1
k635x,06:40:00,06:40:00,M2,2
ac153_dom,08:00:00,08:00:00,M2,1
ac153_dom,08:25:00,08:25:00,M1,2
d7_1300,13:00:00,13:00:00,V,1
d7_1300,13:08:00,13:08:00,W,2
d7_1300,13:15:00,13:15:00,Y,3
d7_1310,13:10:00,13:10:00,V,1
d7_1310,13:18:00,13:18:00,W,2
d7_1310,13:25:00,13:25:00,Y,3
x7_1302,13:02:00,13:02:00,V,1
x7_1302,13:05:00,13:05:00,W,2
""",
    "frequencies.txt": """trip_id,start_time,end_time,headway_secs
cable,05:00:00,08:00:00,600
""",
    "calendar.txt": """service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date
1,1,1,1,1,1,0,0,20260101,20261231
4,0,0,0,0,0,0,1,20260101,20261231
""",
    "calendar_dates.txt": """service_id,date,exception_type
1,20261117,2
4,20261117,1
refuerzo,20261110,1
""",
    "feed_info.txt": """feed_publisher_name,feed_version
Test,99
""",
}


@pytest.fixture(scope="session")
def gtfs_zip(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("gtfs") / "mini.zip"
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in FILES.items():
            zf.writestr(name, content)
    return path


@pytest.fixture(scope="session")
def db_file(gtfs_zip, tmp_path_factory) -> Path:
    from sitp_mcp.gtfs_db import build_db

    out = tmp_path_factory.mktemp("db") / "sitp.sqlite"
    return build_db(gtfs_zip, out, source_url="test", feed_date="20261027")


@pytest.fixture()
def transit(db_file):
    from sitp_mcp.realtime import RealtimeClient
    from sitp_mcp.transit import Transit

    return Transit(db_file, realtime=RealtimeClient(url="", alerts_url=""))
