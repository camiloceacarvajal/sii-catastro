"""Comunas inventadas con la misma forma que los archivos del SII, y un SII falso que las sirve."""
import http.server
import io
import sqlite3
import struct
import threading
import zipfile
from email.utils import formatdate

import shapely
from shapely.geometry import MultiPolygon, Polygon, box

SRS = {4326: 'GEOGCS["WGS 84"]', 32719: 'PROJCS["WGS 84 / UTM zone 19S"]', 32712: 'PROJCS["WGS 84 / UTM zone 12S"]'}


def blob(geom, srs):
    w = shapely.to_wkb(geom, byte_order=1, flavor='iso')
    if geom.geom_type == 'Point':
        return b'GP\x00\x01' + struct.pack('<i', srs) + w
    x0, y0, x1, y1 = geom.bounds
    return b'GP\x00\x03' + struct.pack('<i4d', srs, x0, x1, y0, y1) + w


def capa(nombre, srs, campos, filas, tipo):
    """GeoPackage mínimo como los del SII, en bytes."""
    import os
    import tempfile
    fd, ruta = tempfile.mkstemp(suffix='.gpkg')
    os.close(fd)
    os.remove(ruta)
    c = sqlite3.connect(ruta)
    c.executescript('''create table gpkg_spatial_ref_sys(srs_name text, srs_id integer primary key, organization text,
        organization_coordsys_id integer, definition text, description text);
        create table gpkg_contents(table_name text primary key, data_type text, identifier text, srs_id integer);
        create table gpkg_geometry_columns(table_name text, column_name text, geometry_type_name text, srs_id integer,
        z tinyint, m tinyint);''')
    c.execute('insert into gpkg_spatial_ref_sys values(?,?,?,?,?,?)', ('x', 99, 'EPSG', srs, SRS[srs], None))
    c.execute('insert into gpkg_contents values(?,?,?,?)', (nombre, 'features', nombre, 99))
    c.execute("insert into gpkg_geometry_columns values(?,'geom',?,99,0,0)", (nombre, tipo))
    c.execute(f'create table "{nombre}"(fid integer primary key autoincrement, geom blob, '
              + ', '.join(f'{n} {t}' for n, t in campos) + ')')
    for f in filas:
        c.execute(f'insert into "{nombre}"(geom, {",".join(n for n, _ in campos)}) values({",".join("?" * (len(campos) + 1))})',
                  (blob(f[0], srs) if f[0] is not None else None, *f[1:]))
    c.commit()
    c.close()
    with open(ruta, 'rb') as a:
        datos = a.read()
    os.remove(ruta)
    return datos


PUNTOS = [('NOM_COMUNA', 'TEXT'), ('COMUNA', 'TEXT'), ('MANZANA', 'TEXT'), ('PREDIO', 'TEXT'),
          ('DIRECCION_PREDIAL', 'TEXT'), ('CODIGO_DESTINO', 'TEXT'), ('SEMESTRE', 'TEXT'), ('AGNO', 'TEXT'),
          ('AVALUO_TOTAL', 'TEXT'), ('COMUNA_BC', 'TEXT'), ('MANZANA_BC', 'TEXT'), ('PREDIO_BC', 'TEXT'),
          ('LATITUD', 'REAL'), ('LONGITUD', 'REAL')]
POLIGONOS = [('NOM_COMUNA', 'TEXT'), ('COMUNA', 'TEXT'), ('MANZANA', 'MEDIUMINT'), ('PREDIO', 'MEDIUMINT'),
             ('CODIGO_DESTINO', 'TEXT'), ('SEMESTRE', 'REAL'), ('AGNO', 'REAL')]
AH = [('COMUNA', 'TEXT'), ('AH_CODIGO', 'TEXT'), ('SUPERFICIE', 'TEXT'), ('VALOR_UNITARIO', 'REAL')]


def comuna(nombre='PRUEBA', cod=99001, periodo='2026_2', x0=350000, y0=6290000, srs=32719, extra=b''):
    """Una comuna de juguete con los casos difíciles del SII.

    Rol 1-1: dos partes (dos filas de puntos y de polígonos, avalúo repetido).
    Rol 1-2: polígono inválido (moño).
    Rol 1-3: bien común K, con tres departamentos (2-1, 2-2, 2-3) que solo están en puntos.
    Rol 1-4: punto sin polígono ni bien común.
    """
    from pyproj import Transformer
    a_geo = Transformer.from_crs(srs, 4326, always_xy=True)

    def pt(x, y):
        lon, lat = a_geo.transform(x, y)
        return shapely.Point(lon, lat), lat, lon
    a, b = box(x0, y0, x0 + 20, y0 + 30), box(x0 + 100, y0, x0 + 110, y0 + 10)
    mono = Polygon([(x0 + 200, y0), (x0 + 220, y0 + 20), (x0 + 220, y0), (x0 + 200, y0 + 20)])
    bien_comun = box(x0 + 300, y0, x0 + 340, y0 + 40)
    ano, sem = periodo.split('_')
    p, q = [], []

    def fila_pt(x, y, m, pr, dest, aval, bc=(None, None, None)):
        g, lat, lon = pt(x, y)
        p.append((g, nombre, str(cod), str(m), str(pr), f'CALLE {m}-{pr}', dest, sem, ano, str(aval), *bc, lat, lon))
    # El punto del rol 1-1 que cae en la parte mayor (a) va segundo: debe ganar
    fila_pt(x0 + 105, y0 + 5, 1, 1, 'A', 5000)
    fila_pt(x0 + 10, y0 + 15, 1, 1, 'A', 5000)
    fila_pt(x0 + 205, y0 + 5, 1, 2, 'H', 7000)
    for i in (1, 2, 3):
        fila_pt(x0 + 310, y0 + 10 * i, 2, i, 'H', 1000 * i, (str(cod), '1', '3'))
    fila_pt(x0 + 500, y0, 1, 4, 'W', 900)
    for g, m, pr, dest in ((MultiPolygon([b]), 1, 1, 'A'), (MultiPolygon([a]), 1, 1, 'A'), (mono, 1, 2, 'H'),
                           (MultiPolygon([bien_comun]), 1, 3, 'K')):
        q.append((g, nombre, str(cod), m, pr, dest, float(sem), float(ano)))
    ah = [(MultiPolygon([box(x0 - 10, y0 - 10, x0 + 600, y0 + 100)]), str(cod), 'HAA001', ' 100 - 900 ', 12345.0),
          (None, str(cod), 'HAA002', '', 1.0)]
    archivos = {
        f'{periodo}_{nombre}_PUNTOS.gpkg': capa(f'{periodo}_{nombre}_PUNTOS', 4326, PUNTOS, p, 'POINT'),
        f'{periodo}_{nombre}_POLIGONOS.gpkg': capa(f'{periodo}_{nombre}_POLIGONOS', srs, POLIGONOS, q, 'MULTIPOLYGON'),
        f'{nombre}_AH_RAV_2022.gpkg': capa(f'{nombre}_AH_RAV_2022', srs, AH, ah, 'MULTIPOLYGON')}
    z = io.BytesIO()
    with zipfile.ZipFile(z, 'w', zipfile.ZIP_DEFLATED) as f:
        for n, d in archivos.items():
            f.writestr(n, d)
        if extra:
            f.writestr('nota.txt', extra)
    return z.getvalue()


class SIIFalso:
    """Servidor local con la lista de comunas y sus ZIP. archivos[clave] = (bytes, fecha)."""

    def __init__(self, comunas):
        self.comunas, self.archivos, self.caido = comunas, {}, False
        sii = self

        class Manejador(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *a):
                pass

            def responder(self, cuerpo):
                ruta = self.path
                if sii.caido:
                    self.send_response(404)
                    datos = b''
                elif ruta.endswith('funciones_comunas.js'):
                    self.send_response(200)
                    bloques = ['"0"'] + ['"' + ','.join(n for r, n in sii.comunas if r == reg) + '"'
                                         for reg in ('I', 'II')]
                    datos = ('var comunas = [' + ','.join(bloques) + '];').encode()
                elif (clave := ruta.rsplit('/', 1)[-1][:-4]) in sii.archivos:
                    datos, fecha = sii.archivos[clave]
                    self.send_response(200)
                    self.send_header('Last-Modified', formatdate(fecha, usegmt=True))
                else:
                    self.send_response(404)
                    datos = b'no'
                self.send_header('Content-Length', str(len(datos)))
                self.end_headers()
                if cuerpo:
                    self.wfile.write(datos)

            def do_GET(self):
                self.responder(True)

            def do_HEAD(self):
                self.responder(False)

        self.servidor = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Manejador)
        threading.Thread(target=self.servidor.serve_forever, daemon=True).start()
        self.puerto = self.servidor.server_address[1]

    def cerrar(self):
        self.servidor.shutdown()
