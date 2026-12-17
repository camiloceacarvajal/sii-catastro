"""GeoPackage escrito con sqlite3, sin GDAL: esquema, índice espacial en bloque y verificación."""
import sqlite3

import numpy as np

from . import Aviso

CAPAS = ('roles', 'predios', 'areas_homogeneas')
EPSG = {'roles': 4326, 'predios': 32719, 'areas_homogeneas': 32719}

NOTA = ('Fuente: www.sii.cl, Cartografía Digital SII Mapas. Información referencial: no acredita límites comunales '
        'ni deslindes de predios o manzanas. COMUNA es el código del SII, distinto del código INE.')
DESCRIPCION = {
    'roles': 'Un punto por rol de avalúo, sin repetir. En los predios con varias partes, el punto de la parte mayor. '
             + NOTA,
    'predios': 'Un polígono por rol, con sus partes unidas. Los bienes comunes (destino K) suman n_unidades y '
               'avaluo_unidades de sus unidades. sup_m2 se calcula de la geometría: no es la superficie oficial. '
               + NOTA,
    'areas_homogeneas': 'Áreas homogéneas de los reavalúos vigentes: no agrícola y sitios no edificados (SNE). '
                        + NOTA,
    'resumen_comunas': 'Control por comuna: filas originales, roles, reparaciones y versión del archivo del SII.'}

TABLAS = '''
create table roles(fid integer primary key autoincrement not null, geom point, rol_id text, region text,
  comuna mediumint, nom_comuna text, manzana mediumint, predio mediumint, direccion text, destino text,
  destino_desc text, avaluo_total integer, rol_bien_comun text, n_partes mediumint, tiene_poligono boolean,
  agno mediumint, semestre mediumint);
create table predios(fid integer primary key autoincrement not null, geom multipolygon, rol_id text, region text,
  comuna mediumint, nom_comuna text, manzana mediumint, predio mediumint, direccion text, destino text,
  destino_desc text, avaluo_total integer, es_bien_comun boolean, n_unidades mediumint, avaluo_unidades integer,
  sup_m2 real, n_partes mediumint, reparada boolean, agno mediumint, semestre mediumint);
create table areas_homogeneas(fid integer primary key autoincrement not null, geom multipolygon, reavaluo text,
  region text, comuna mediumint, nom_comuna text, ah_codigo text, rango_superficie text, valor_unitario real,
  reparada boolean);
create table resumen_comunas(fid integer primary key autoincrement not null, clave text, region text, comuna text,
  cod_comuna mediumint, estado text, filas_puntos mediumint, roles mediumint, filas_poligonos mediumint,
  predios mediumint, bienes_comunes mediumint, reparadas mediumint, areas_homogeneas mediumint,
  avaluo_total integer, publicado_sii text, sha256 text);'''

METADATOS = '''
create table gpkg_spatial_ref_sys(srs_name text not null, srs_id integer not null primary key,
  organization text not null, organization_coordsys_id integer not null, definition text not null, description text);
create table gpkg_contents(table_name text not null primary key, data_type text not null, identifier text unique,
  description text default '', last_change datetime not null default (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  min_x double, min_y double, max_x double, max_y double, srs_id integer,
  constraint fk_gc_r_srs_id foreign key (srs_id) references gpkg_spatial_ref_sys(srs_id));
create table gpkg_geometry_columns(table_name text not null, column_name text not null,
  geometry_type_name text not null, srs_id integer not null, z tinyint not null, m tinyint not null,
  constraint pk_geom_cols primary key (table_name, column_name), constraint uk_gc_table_name unique (table_name),
  constraint fk_gc_tn foreign key (table_name) references gpkg_contents(table_name),
  constraint fk_gc_srs foreign key (srs_id) references gpkg_spatial_ref_sys (srs_id));
create table gpkg_extensions(table_name text, column_name text, extension_name text not null,
  definition text not null, scope text not null,
  constraint ge_tce unique (table_name, column_name, extension_name));
create table gpkg_ogr_contents(table_name text not null primary key, feature_count integer default null);'''

_WGS84 = ('GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563,AUTHORITY["EPSG","7030"]],'
          'AUTHORITY["EPSG","6326"]],PRIMEM["Greenwich",0,AUTHORITY["EPSG","8901"]],'
          'UNIT["degree",0.0174532925199433,AUTHORITY["EPSG","9122"]],{ejes}AUTHORITY["EPSG","4326"]]')
REFERENCIAS = [
    ('Undefined Cartesian SRS', -1, 'NONE', -1, 'undefined', 'undefined Cartesian coordinate reference system'),
    ('Undefined geographic SRS', 0, 'NONE', 0, 'undefined', 'undefined geographic coordinate reference system'),
    ('WGS 84 geodetic', 4326, 'EPSG', 4326, _WGS84.format(ejes='AXIS["Latitude",NORTH],AXIS["Longitude",EAST],'),
     'longitude/latitude coordinates in decimal degrees on the WGS 84 spheroid'),
    ('WGS 84 / UTM zone 19S', 32719, 'EPSG', 32719,
     'PROJCS["WGS 84 / UTM zone 19S",' + _WGS84.format(ejes='') + ',PROJECTION["Transverse_Mercator"],'
     'PARAMETER["latitude_of_origin",0],PARAMETER["central_meridian",-69],PARAMETER["scale_factor",0.9996],'
     'PARAMETER["false_easting",500000],PARAMETER["false_northing",10000000],'
     'UNIT["metre",1,AUTHORITY["EPSG","9001"]],AXIS["Easting",EAST],AXIS["Northing",NORTH],'
     'AUTHORITY["EPSG","32719"]]', None)]

# Los mismos disparadores que escribe GDAL: mantienen el índice si la capa se edita después en QGIS.
_NUEVO = ('INSERT OR REPLACE INTO "rtree_{t}_geom" VALUES (NEW."fid",ST_MinX(NEW."geom"),ST_MaxX(NEW."geom"),'
          'ST_MinY(NEW."geom"),ST_MaxY(NEW."geom"));')
_CON = '(NEW."geom" NOTNULL AND NOT ST_IsEmpty(NEW."geom"))'
_SIN = '(NEW."geom" ISNULL OR ST_IsEmpty(NEW."geom"))'
DISPARADORES = [
    'CREATE TRIGGER "rtree_{t}_geom_insert" AFTER INSERT ON "{t}" WHEN ' + _CON + ' BEGIN ' + _NUEVO + ' END',
    'CREATE TRIGGER "rtree_{t}_geom_update1" AFTER UPDATE OF "geom" ON "{t}" WHEN OLD."fid" = NEW."fid" AND '
    + _CON + ' BEGIN ' + _NUEVO + ' END',
    'CREATE TRIGGER "rtree_{t}_geom_update2" AFTER UPDATE OF "geom" ON "{t}" WHEN OLD."fid" = NEW."fid" AND '
    + _SIN + ' BEGIN DELETE FROM "rtree_{t}_geom" WHERE id = OLD."fid"; END',
    'CREATE TRIGGER "rtree_{t}_geom_update3" AFTER UPDATE ON "{t}" WHEN OLD."fid" != NEW."fid" AND '
    + _CON + ' BEGIN DELETE FROM "rtree_{t}_geom" WHERE id = OLD."fid"; ' + _NUEVO + ' END',
    'CREATE TRIGGER "rtree_{t}_geom_update4" AFTER UPDATE ON "{t}" WHEN OLD."fid" != NEW."fid" AND '
    + _SIN + ' BEGIN DELETE FROM "rtree_{t}_geom" WHERE id IN (OLD."fid", NEW."fid"); END',
    'CREATE TRIGGER "rtree_{t}_geom_delete" AFTER DELETE ON "{t}" WHEN old."geom" NOT NULL BEGIN '
    'DELETE FROM "rtree_{t}_geom" WHERE id = OLD."fid"; END']
CONTADORES = [
    'CREATE TRIGGER "trigger_insert_feature_count_{t}" AFTER INSERT ON "{t}" BEGIN UPDATE gpkg_ogr_contents '
    "SET feature_count = feature_count + 1 WHERE lower(table_name) = lower('{t}'); END",
    'CREATE TRIGGER "trigger_delete_feature_count_{t}" AFTER DELETE ON "{t}" BEGIN UPDATE gpkg_ogr_contents '
    "SET feature_count = feature_count - 1 WHERE lower(table_name) = lower('{t}'); END"]


def crear(ruta):
    """Abre un GeoPackage nuevo, listo para carga masiva (sin diario: si se corta, se rehace entero)."""
    bd = sqlite3.connect(ruta, isolation_level=None)
    bd.executescript('pragma page_size=4096; pragma application_id=1196444487; pragma user_version=10200;'
                     'pragma journal_mode=off; pragma synchronous=off; pragma locking_mode=exclusive;'
                     'pragma cache_size=-262144; pragma temp_store=memory;' + METADATOS + TABLAS)
    bd.executemany('insert into gpkg_spatial_ref_sys values(?,?,?,?,?,?)', REFERENCIAS)
    for t in (*CAPAS, 'resumen_comunas'):
        bd.execute('insert into gpkg_contents(table_name,data_type,identifier,description,srs_id) values(?,?,?,?,?)',
                   (t, 'features' if t in CAPAS else 'attributes', t, DESCRIPCION[t], EPSG.get(t, 0)))
    bd.executemany("insert into gpkg_geometry_columns values(?,'geom',?,?,0,0)",
                   [(t, 'POINT' if t == 'roles' else 'MULTIPOLYGON', EPSG[t]) for t in CAPAS])
    return bd


CELDAS = 51                        # máximo de SQLite por nodo
TAM_NODO = 4 + 24 * CELDAS
_CELDA = np.dtype([('id', '>i8'), ('caja', '>f4', (4,))])


def indice_espacial(bd, tabla, cajas):
    """Escribe el R-tree ya empaquetado (STR), en vez de insertar fila por fila.

    cajas: matriz n×4 con minx, maxx, miny, maxy; la fila i corresponde al fid i+1.
    """
    nombre, n = f'rtree_{tabla}_geom', len(cajas)
    bd.execute(f'create virtual table "{nombre}" using rtree("id","minx","maxx","miny","maxy")')
    if n:
        # float32 hacia afuera, para que la caja nunca quede más chica que la geometría
        c = cajas.astype('f4')
        for j in (0, 2):
            m = c[:, j] > cajas[:, j]
            c[m, j] = np.nextafter(c[m, j], np.float32(-np.inf))
        for j in (1, 3):
            m = c[:, j] < cajas[:, j]
            c[m, j] = np.nextafter(c[m, j], np.float32(np.inf))
        # Franjas por X y, dentro de cada una, orden por Y: cada hoja queda con predios vecinos
        franja = CELDAS * int(np.ceil(np.sqrt(np.ceil(n / CELDAS))))
        orden = np.argsort(cajas[:, 0] + cajas[:, 1], kind='stable')
        y = (cajas[:, 2] + cajas[:, 3])[orden]
        orden = orden[np.lexsort((y, np.arange(n) // franja))]
        ids, c = orden + 1, c[orden]
        tamanos = [n]
        while tamanos[-1] > 1 and (len(tamanos) == 1 or tamanos[-1] > 1):
            tamanos.append(-(-tamanos[-1] // CELDAS))
        if n == 1:
            tamanos.append(1)
        niveles = tamanos[1:]          # nodos por nivel, de las hojas a la raíz
        primero = [0] * len(niveles)   # la raíz es el nodo 1; debajo se numera nivel a nivel
        siguiente = 1
        for i in range(len(niveles) - 1, -1, -1):
            primero[i] = siguiente
            siguiente += niveles[i]
        bd.execute(f'delete from "{nombre}_node"')
        for i, nodos in enumerate(niveles):
            celdas = np.zeros(nodos * CELDAS, _CELDA)
            celdas['id'][:len(ids)], celdas['caja'][:len(ids)] = ids, c
            bloque = np.zeros((nodos, TAM_NODO), 'u1')
            bloque[:, 4:] = celdas.view('u1').reshape(nodos, -1)
            cuantas = np.full(nodos, CELDAS, '>u2')
            cuantas[-1] = len(ids) - (nodos - 1) * CELDAS
            bloque[:, 2:4] = cuantas.view('u1').reshape(-1, 2)
            if i == len(niveles) - 1:
                bloque[0, 0:2] = divmod(len(niveles) - 1, 256)
            numeros = np.arange(primero[i], primero[i] + nodos)
            datos = bloque.tobytes()
            bd.executemany(f'insert into "{nombre}_node" values(?,?)',
                           ((k, datos[j * TAM_NODO:(j + 1) * TAM_NODO]) for j, k in enumerate(numeros.tolist())))
            dueno = np.repeat(numeros, CELDAS)[:len(ids)]
            if i == 0:
                por_fid = np.empty(n, 'i8')
                por_fid[orden] = dueno
                bd.executemany(f'insert into "{nombre}_rowid" values(?,?)', enumerate(por_fid.tolist(), 1))
            else:
                bd.executemany(f'insert into "{nombre}_parent" values(?,?)', zip(ids.tolist(), dueno.tolist()))
            corte = np.arange(0, len(ids), CELDAS)
            c = np.stack([np.minimum.reduceat(c[:, 0], corte), np.maximum.reduceat(c[:, 1], corte),
                          np.minimum.reduceat(c[:, 2], corte), np.maximum.reduceat(c[:, 3], corte)], axis=1)
            ids = numeros
        bd.execute('update gpkg_contents set min_x=?, max_x=?, min_y=?, max_y=? where table_name=?',
                   (*(float(f(cajas[:, j])) for j, f in enumerate((np.min, np.max, np.min, np.max))), tabla))
    for s in DISPARADORES:
        bd.execute(s.format(t=tabla))
    bd.execute("insert into gpkg_extensions values(?,'geom','gpkg_rtree_index',"
               "'http://www.geopackage.org/spec120/#extension_rtree','write-only')", (tabla,))


def cerrar(bd):
    for t in (*CAPAS, 'resumen_comunas'):
        bd.execute(f'insert into gpkg_ogr_contents select ?, count(*) from {t}', (t,))
        for s in CONTADORES:
            bd.execute(s.format(t=t))
    bd.close()


def buscar_al_azar(bd, tabla, n, muestras=2000, completo=False):
    """Busca por el índice la caja de geometrías tomadas al azar: cada una debe encontrarse a sí misma.

    rtreecheck() lo revisa todo, pero en el país completo toma minutos; queda para las pruebas (completo=True).
    """
    if completo:
        return bd.execute(f"select rtreecheck('rtree_{tabla}_geom')").fetchone()[0] == 'ok'
    if not n:
        return True
    fids = np.random.default_rng(n).integers(1, n + 1, min(muestras, n)).tolist()
    for fid in fids:
        caja = bd.execute(f'select minx, maxx, miny, maxy from rtree_{tabla}_geom where id=?', (fid,)).fetchone()
        if caja is None or not bd.execute(
                f'select 1 from rtree_{tabla}_geom where id=? and minx<=? and maxx>=? and miny<=? and maxy>=?',
                (fid, caja[1], caja[0], caja[3], caja[2])).fetchone():
            return False
        # la consulta espacial (que recorre el árbol desde la raíz) también debe llegar a esa fila
        x, y = (caja[0] + caja[1]) / 2, (caja[2] + caja[3]) / 2
        # "id+0" impide que SQLite salte directo a la fila por su id: así recorre el árbol de verdad
        if not bd.execute(f'select 1 from rtree_{tabla}_geom where minx<=? and maxx>=? and miny<=? and maxy>=? '
                          'and id+0=?', (x, x, y, y, fid)).fetchone():
            return False
    return True


def verificar(ruta, total):
    """Relee el archivo terminado y compara con lo que se contó al procesar."""
    bd = sqlite3.connect(f'file:{ruta}?mode=ro', uri=True)
    # Caché grande y lectura mapeada: la suma de avalúos recorre toda la tabla de roles.
    bd.executescript('pragma cache_size=-262144; pragma mmap_size=17179869184;')

    def uno(s):
        return bd.execute(s).fetchone()[0]
    fallas = []
    for t in CAPAS:
        n = uno(f'select count(*) from {t}')
        if n != total[t]:
            fallas.append(f'{t}: {n} filas, se esperaban {total[t]}')
        if uno(f'select count(*) from rtree_{t}_geom') != n or uno(f'select coalesce(max(fid),0) from {t}') != n:
            fallas.append(f'{t}: índice espacial incompleto')
        if not buscar_al_azar(bd, t, n):
            fallas.append(f'{t}: el índice espacial no encuentra algunas geometrías')
    if (uno('select sum(avaluo_total) from roles') or 0) != total['avaluo_total']:
        fallas.append('la suma de avalúos no cuadra')
    bd.close()
    if fallas:
        raise Aviso('El GeoPackage no pasó la verificación: ' + '; '.join(fallas))
