"""De los ZIP comunales al GeoPackage nacional, con una fila por rol.

Está pensado para exigir poco al equipo:
- los GeoPackage del SII se descomprimen y se leen en memoria, sin escribir temporales en el disco;
- las geometrías se revisan en bloque con Shapely 2 (GEOS), no una por una desde Python;
- los predios de una sola parte, que son casi todos, se copian tal cual con SQL;
- el índice espacial se escribe ya empaquetado.
"""
import os
import re
import shutil
import sqlite3
import struct
import time
import zipfile
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import numpy as np
import shapely
from pyproj import Transformer

from . import Aviso, gpkg
from .sii import REGIONES

try:
    from isal import isal_zlib as _zlib
except ImportError:
    _zlib = zlib

GB = 1 << 30
UTM = 32719
MIL = 1_000_000   # clave interna de un rol dentro de su comuna: manzana * MIL + predio

# Códigos de estructura_detalle_catastral.pdf (SII). K no figura ahí: se dedujo de los datos
# (solo aparece en polígonos, y esos roles son los que las unidades citan como su bien común).
DESTINOS = {
    'A': 'Agrícola', 'B': 'Agroindustrial', 'C': 'Comercio', 'D': 'Deporte y recreación',
    'E': 'Educación y cultura', 'F': 'Forestal', 'G': 'Hotel, motel', 'H': 'Habitacional', 'I': 'Industria',
    'K': 'Bien común', 'L': 'Bodega y almacenaje', 'M': 'Minería', 'O': 'Oficina',
    'P': 'Administración pública y defensa (casa patronal en serie agrícola)', 'Q': 'Culto', 'S': 'Salud',
    'T': 'Transporte y telecomunicaciones', 'V': 'Otros no considerados', 'W': 'Sitio eriazo',
    'Y': 'Gallineros, chancheras y otros', 'Z': 'Estacionamiento'}


def log(*a):
    print(datetime.now().strftime('%H:%M:%S'), *a, flush=True)


# ---------------------------------------------------------------- lectura

def leer_zip(ruta):
    """{'puntos': (bytes, capa), 'poligonos': ..., 'ah:2022': ...} sin tocar el disco."""
    salida = {}
    with zipfile.ZipFile(ruta) as z:
        for i in z.infolist():
            n = os.path.basename(i.filename)
            if not n.lower().endswith('.gpkg'):
                continue
            if i.compress_type == zipfile.ZIP_DEFLATED:
                z.fp.seek(i.header_offset)
                cab = z.fp.read(30)
                z.fp.seek(sum(struct.unpack('<HH', cab[26:30])), os.SEEK_CUR)
                datos = _zlib.decompress(z.fp.read(i.compress_size), -15, i.file_size)
                if len(datos) != i.file_size or _zlib.crc32(datos) != i.CRC:
                    raise ValueError(f'{n}: ZIP dañado')
            else:
                datos = z.read(i)
            if datos[18:20] != b'\x01\x01':   # quedó en modo WAL: en memoria hay que marcarlo como normal
                datos = datos[:18] + b'\x01\x01' + datos[20:]
            tipo = 'puntos' if n.endswith('_PUNTOS.gpkg') else 'poligonos' if n.endswith('_POLIGONOS.gpkg') \
                else 'ah:' + n[:-5].split('_AH_RAV_')[1]
            salida[tipo] = datos
    return salida


def abrir(datos):
    """Conexión en memoria, nombre de la capa, columna de geometría y EPSG."""
    c = sqlite3.connect(':memory:')
    c.deserialize(datos)
    t, g, srs = c.execute('select table_name, column_name, srs_id from gpkg_geometry_columns').fetchone()
    epsg, = c.execute('select organization_coordsys_id from gpkg_spatial_ref_sys where srs_id=?', (srs,)).fetchone()
    return c, t, g, epsg


# ---------------------------------------------------------------- geometría

_SALTO = (8, 40, 56, 56, 72)
_CAB_PUNTO = b'GP\x00\x01' + struct.pack('<i', 4326) + b'\x01\x01\x00\x00\x00'
_CAB_POLI = b'GP\x00\x03' + struct.pack('<i', UTM)
_MULTI = b'\x01\x06\x00\x00\x00'


def sin_cabecera(blob):
    return blob[_SALTO[(blob[3] >> 1) & 7]:]


def de_blobs(blobs):
    w = np.empty(len(blobs), object)
    w[:] = [sin_cabecera(b) for b in blobs]
    return shapely.from_wkb(w)


def a_blobs(geoms):
    """Blobs GeoPackage en EPSG:32719, con su caja en la cabecera."""
    cajas = shapely.bounds(geoms)[:, [0, 2, 1, 3]].astype('<f8')
    return [_CAB_POLI + c.tobytes() + w for c, w in zip(cajas, shapely.to_wkb(geoms, byte_order=1, flavor='iso'))]


def unir(partes):
    """Une las partes de un rol. Con GEOS 3.12+ se agrupan primero las que no se tocan: mismo
    resultado, mucho más rápido en roles rurales de cientos de lotes."""
    f = getattr(shapely, 'disjoint_subset_union_all', None)
    return f(partes) if f else shapely.union_all(partes)


def solo_poligonos(g):
    """MultiPolygon, sin los restos de línea o punto que pueda dejar una reparación."""
    if g is None or g.geom_type == 'MultiPolygon':
        return g
    partes = shapely.get_parts(g) if g.geom_type != 'Polygon' else [g]
    planas = []
    for p in partes:
        planas.extend(shapely.get_parts(p) if p.geom_type.startswith('Multi') else [p])
    return shapely.multipolygons([p for p in planas if p.geom_type == 'Polygon' and not p.is_empty])


def sanar(geoms):
    """Repara solo las inválidas. Devuelve cuáles eran."""
    malas = ~shapely.is_valid(geoms)
    if malas.any():
        geoms[malas] = [solo_poligonos(g) for g in
                        shapely.make_valid(geoms[malas], method='structure', keep_collapsed=False)]
    return malas


def superficie_real(geoms, epsg):
    """Área UTM corregida por el factor de escala, para que 19S no infle los predios lejos de los 69°W."""
    a = shapely.area(geoms)
    if 32701 <= epsg <= 32760:
        c = shapely.bounds(geoms)
        t = (((c[:, 0] + c[:, 2]) / 2 - 500000) / (6371000 * 0.9996)) ** 2
        a = a / (0.9996 * (1 + t / 2 + t * t / 24)) ** 2
    return a


_proyecciones = {}


def proyectar(origen, destino, x, y):
    llave = (origen, destino)
    if llave not in _proyecciones:
        _proyecciones[llave] = Transformer.from_crs(origen, destino, always_xy=True)
    return _proyecciones[llave].transform(x, y)


def a_19s(geoms, epsg):
    if epsg == UTM:
        return geoms
    return shapely.transform(geoms, lambda p: np.column_stack(proyectar(epsg, UTM, p[:, 0], p[:, 1])))


# ---------------------------------------------------------------- una comuna

def grupos(k):
    """Para claves ordenadas: claves únicas, dónde empieza cada grupo y cuántas filas tiene."""
    ini = np.flatnonzero(np.r_[True, k[1:] != k[:-1]]) if len(k) else np.empty(0, 'i8')
    return k[ini], ini, np.diff(np.r_[ini, len(k)])


def planas(ini, n):
    """Posiciones de todas las filas de los grupos dados, seguidas."""
    return np.repeat(ini - np.r_[0, np.cumsum(n)[:-1]], n) + np.arange(n.sum())


_CLAVE = 'cast(MANZANA as integer)*1000000+cast(PREDIO as integer)'


def preparar(clave, ruta):
    """Todo lo que se puede calcular sin la base nacional. Corre en un hilo: GEOS y zlib sueltan el GIL."""
    try:
        capas = leer_zip(ruta)
        r = dict(clave=clave, capas=capas)

        # Puntos: uno o más por rol, con el avalúo repetido en cada parte.
        c, t, g, epsg = abrir(capas['puntos'])
        if epsg != 4326:
            raise ValueError(f'puntos en EPSG:{epsg}, se esperaba 4326')
        comunas = [x for x, in c.execute(f'select distinct cast(COMUNA as integer) from "{t}"')]
        if len(comunas) != 1:
            raise ValueError(f'se esperaba una sola comuna y vienen {len(comunas)}')
        if c.execute(f'select max(cast(PREDIO as integer)) from "{t}"').fetchone()[0] >= MIL:
            raise ValueError('número de predio fuera de rango')
        # Se lee en el orden del archivo y se ordena con numpy: SQLite no tiene que ordenar las geometrías.
        filas = c.execute(f'''select {_CLAVE}, fid, "{g}", coalesce(cast(AVALUO_TOTAL as integer), -1),
            case when COMUNA_BC is null then -2
                 when cast(COMUNA_BC as integer)=cast(COMUNA as integer)
                 then cast(MANZANA_BC as integer)*1000000+cast(PREDIO_BC as integer) else -1 end
            from "{t}" order by fid''').fetchall()
        c.close()
        k, fid, blobs, aval, bc = zip(*filas)
        crudo = b''.join(blobs)
        puntos = np.frombuffer(crudo, 'u1').reshape(-1, 29) if len(crudo) == 29 * len(blobs) else None
        if puntos is None or (puntos[:, :13] != np.frombuffer(_CAB_PUNTO, 'u1')).any():
            raise ValueError('formato de punto inesperado')
        o = np.argsort(np.array(k, 'i8'), kind='stable')
        xy = puntos[o, 13:].copy().view('<f8')
        k, fid, aval, bc = (np.array(x, 'i8')[o] for x in (k, fid, aval, bc))
        pk, pini, pn = grupos(k)
        if (aval != np.repeat(aval[pini], pn)).any():
            raise ValueError('un mismo rol trae avalúos distintos')
        elegido = pini.copy()

        # Polígonos: se revisan en bloque y solo se rehacen los que hace falta.
        c, t, g, epsg = abrir(capas['poligonos'])
        n_filas_pol, n_roles_pol, otra, rara = c.execute(f'''select count(*), count(distinct {_CLAVE}),
            sum(cast(COMUNA as integer)<>:com), sum(substr("{g}",1,8)<>:cab or substr("{g}",41,5)<>:multi)
            from "{t}"''', dict(com=comunas[0], cab=_CAB_POLI, multi=_MULTI)).fetchone()
        if otra:
            raise ValueError('los polígonos son de otra comuna')
        # Con la cabecera habitual, SQLite entrega el WKB ya recortado (en C, sin pasar por Python)
        wkb = f'"{g}"' if rara else f'substr("{g}", 41)'
        filas = c.execute(f'select {_CLAVE}, fid, {wkb} from "{t}" where "{g}" is not null order by fid').fetchall()
        c.close()
        qk0, qfid, lista = zip(*filas) if filas else ((), (), ())
        o = np.argsort(np.array(qk0, 'i8'), kind='stable')
        qk0, qfid = np.array(qk0, 'i8')[o], np.array(qfid, 'i8')[o]
        blobs = np.empty(len(lista), object)
        blobs[:] = lista
        blobs = blobs[o]
        geoms = de_blobs(blobs) if rara else shapely.from_wkb(blobs)
        malas = sanar(geoms)
        llenas = ~shapely.is_empty(geoms)
        qk, qini, qn = grupos(qk0)
        area = shapely.area(geoms)

        # Punto del rol: el del SII que cae en la parte más grande; si ninguno, el primero.
        pos = np.searchsorted(qk, pk)
        pos[pos == len(qk)] = 0
        varios = np.flatnonzero((pn > 1) & (qk[pos] == pk)) if len(qk) else np.empty(0, 'i8')
        if len(varios):
            orden = np.lexsort((np.arange(len(qk0)), -area, np.repeat(np.arange(len(qk)), qn)))
            mayor = geoms[orden[qini[pos[varios]]]]
            donde = planas(pini[varios], pn[varios])
            x, y = proyectar(4326, epsg, xy[donde, 0], xy[donde, 1])
            shapely.prepare(mayor)
            dentro = shapely.contains_xy(np.repeat(mayor, pn[varios]), x, y)
            primero = np.minimum.reduceat(np.where(dentro, donde, np.iinfo('i8').max),
                                          np.r_[0, np.cumsum(pn[varios])[:-1]])
            hay = primero < np.iinfo('i8').max
            elegido[varios[hay]] = primero[hay]

        final = geoms[qini].copy()
        for i in np.flatnonzero(qn > 1):
            s = slice(qini[i], qini[i] + qn[i])
            partes = geoms[s][llenas[s]]
            final[i] = solo_poligonos(unir(partes)) if len(partes) > 1 else \
                partes[0] if len(partes) else shapely.MultiPolygon()
        rep = np.logical_or.reduceat(malas, qini) if len(qini) else malas
        vale = ~shapely.is_empty(final)
        qk, qini, qn, final, rep = qk[vale], qini[vale], qn[vale], final[vale], rep[vale]
        sup = np.round(superficie_real(final, epsg), 2)
        nuevo = (qn > 1) | rep | (epsg != UTM)
        if epsg != UTM:
            final = a_19s(final, epsg)
            sanar(final)
        blob = np.empty(len(qk), object)
        if rara:   # algún polígono con otra cabecera: se reescribe en vez de copiarlo
            for i in np.flatnonzero(~nuevo):
                b = blobs[qini[i]]   # con cabecera rara, blobs trae el blob completo
                nuevo[i] = b[:8] != _CAB_POLI or b[40:45] != _MULTI
        if nuevo.any():
            blob[nuevo] = a_blobs(final[nuevo])

        # Unidades y avalúo que cuelgan de cada bien común de la misma comuna.
        bcr = bc[pini]
        con_bc = bcr >= 0
        bk, binv = np.unique(bcr[con_bc], return_inverse=True)
        suma = np.zeros(len(bk), 'i8')
        np.add.at(suma, binv, np.maximum(aval[pini][con_bc], 0))

        r.update(cod=comunas[0], otra_comuna=bool((bcr == -1).any()),
                 tp=list(zip(pk.tolist(), fid[pini].tolist(), fid[elegido].tolist(), pn.tolist())),
                 tq=list(zip(qk.tolist(), qfid[qini].tolist(), qn.tolist(), rep.tolist(), sup.tolist(), blob.tolist())),
                 tb=list(zip(bk.tolist(), np.bincount(binv, minlength=len(bk)).tolist(), suma.tolist())),
                 cajas_roles=np.repeat(xy[elegido], 2, axis=1),
                 cajas_predios=shapely.bounds(final)[:, [0, 2, 1, 3]],
                 filas_puntos=len(k), roles=len(pk), filas_poligonos=n_filas_pol, predios=len(qk),
                 reparadas=int(rep.sum()), sin_geometria=n_roles_pol - len(qk),
                 avaluo_total=int(np.maximum(aval[pini], 0).sum()), filas_avaluo=int(np.maximum(aval, 0).sum()))

        # Áreas homogéneas de cada reavalúo.
        ah, cajas, vacias = [], [np.empty((0, 4))], 0
        for tipo in sorted(x for x in capas if x.startswith('ah:')):
            c, t, g, epsg = abrir(capas[tipo])
            filas = c.execute(f'''select "{g}", cast(COMUNA as integer), AH_CODIGO, SUPERFICIE,
                cast(VALOR_UNITARIO as real) from "{t}" order by fid''').fetchall()
            c.close()
            con = [f for f in filas if f[0] is not None]
            if con:
                geo = de_blobs([f[0] for f in con])
                mal = sanar(geo)
                geo[:] = [solo_poligonos(x) for x in geo]
                geo = a_19s(geo, epsg)
                ok = np.flatnonzero(~shapely.is_empty(geo))
                cajas.append(shapely.bounds(geo[ok])[:, [0, 2, 1, 3]])
                ah += [(b, tipo[3:], con[i][1], *con[i][2:], bool(mal[i])) for b, i in zip(a_blobs(geo[ok]), ok)]
                vacias += len(filas) - len(ok)
            else:
                vacias += len(filas)
        r.update(ah=ah, cajas_ah=np.concatenate(cajas), areas_homogeneas=len(ah), ah_sin_geometria=vacias)
        capas_sql = {a: capas[a] for a in ('puntos', 'poligonos')}
        r['capas'] = capas_sql
        return r
    except Exception as e:
        return dict(clave=clave, error=f'{type(e).__name__}: {e}')


def incorporar(bd, r, region):
    """Pasa una comuna ya preparada a la base nacional, con SQL."""
    nombres = {}
    for alias, tipo in (('p', 'puntos'), ('q', 'poligonos')):
        bd.execute(f"attach ':memory:' as {alias}")
        bd.deserialize(r['capas'][tipo], name=alias)
        nombres[alias] = bd.execute(f'select table_name from {alias}.gpkg_geometry_columns').fetchone()[0]
    gp, gq = (bd.execute(f'select column_name from {a}.gpkg_geometry_columns').fetchone()[0] for a in 'pq')
    bd.execute('begin')
    for t in ('tp', 'tq', 'tb'):
        bd.execute(f'delete from temp.{t}')
        if r[t]:
            bd.executemany(f"insert into temp.{t} values({','.join('?' * len(r[t][0]))})", r[t])
    com, rol = r['cod'], "?1||'-'||(t.k/1000000)||'-'||(t.k%1000000)"
    r['bienes_comunes'] = bd.execute(
        f'''select count(*) from temp.tq t join q."{nombres['q']}" a on a.fid=t.f where a.CODIGO_DESTINO='K' ''').fetchone()[0]
    bd.execute(f'''insert into main.predios(geom,rol_id,region,comuna,nom_comuna,manzana,predio,direccion,destino,
            destino_desc,avaluo_total,es_bien_comun,n_unidades,avaluo_unidades,sup_m2,n_partes,reparada,agno,semestre)
        select coalesce(t.geom,a."{gq}"), {rol}, ?2, ?1, a.NOM_COMUNA, t.k/1000000, t.k%1000000, b.DIRECCION_PREDIAL,
            a.CODIGO_DESTINO, d.nombre, cast(b.AVALUO_TOTAL as integer), a.CODIGO_DESTINO='K', u.n, u.a, t.sup, t.n,
            t.rep, cast(a.AGNO as integer), cast(a.SEMESTRE as integer)
        from temp.tq t join q."{nombres['q']}" a on a.fid=t.f left join temp.tp s on s.k=t.k
            left join p."{nombres['p']}" b on b.fid=s.f left join temp.tb u on u.k=t.k
            left join temp.destinos d on d.codigo=a.CODIGO_DESTINO order by t.k''', (com, region))
    bd.execute(f'''insert into main.roles(geom,rol_id,region,comuna,nom_comuna,manzana,predio,direccion,destino,
            destino_desc,avaluo_total,rol_bien_comun,n_partes,tiene_poligono,agno,semestre)
        select (select "{gp}" from p."{nombres['p']}" where fid=t.fg), {rol}, ?2, ?1, a.NOM_COMUNA, t.k/1000000,
            t.k%1000000, a.DIRECCION_PREDIAL, a.CODIGO_DESTINO, d.nombre, cast(a.AVALUO_TOTAL as integer),
            cast(a.COMUNA_BC as integer)||'-'||cast(a.MANZANA_BC as integer)||'-'||cast(a.PREDIO_BC as integer),
            t.n, exists(select 1 from temp.tq x where x.k=t.k), cast(a.AGNO as integer), cast(a.SEMESTRE as integer)
        from temp.tp t join p."{nombres['p']}" a on a.fid=t.f
            left join temp.destinos d on d.codigo=a.CODIGO_DESTINO order by t.k''', (com, region))
    nom = bd.execute(f'''select NOM_COMUNA from p."{nombres['p']}" limit 1''').fetchone()[0]
    bd.executemany('''insert into main.areas_homogeneas(geom,reavaluo,comuna,ah_codigo,rango_superficie,
        valor_unitario,reparada,region,nom_comuna) values(?,?,?,?,?,?,?,?,?)''', [(*f, region, nom) for f in r['ah']])
    bd.execute('commit')
    for alias in 'pq':
        bd.execute(f'detach {alias}')


# ---------------------------------------------------------------- el país

SUMAS = ('filas_puntos', 'roles', 'filas_poligonos', 'predios', 'bienes_comunes', 'reparadas', 'areas_homogeneas',
         'avaluo_total', 'filas_avaluo', 'sin_geometria', 'ah_sin_geometria')


def construir(cfg, periodo, man, ausentes=()):
    """Arma el GeoPackage en la carpeta temporal y lo pone en su lugar solo si pasa las verificaciones."""
    carpeta = cfg.carpeta / periodo / 'zip'
    claves = sorted((p.stem for p in carpeta.glob('*.zip')), key=lambda k: (REGIONES.index(k.split('_')[0]), k)) \
        if carpeta.is_dir() else []
    if not claves:
        raise Aviso(f'No hay ZIP guardados del semestre {periodo}.')
    peso = sum(cfg.zip(periodo, k).stat().st_size for k in claves)
    # Solo se vacía la subcarpeta propia: la carpeta temporal configurada puede tener otras cosas
    taller = cfg.temporal / 'armado'
    shutil.rmtree(taller, ignore_errors=True)
    taller.mkdir(parents=True, exist_ok=True)
    for donde, veces in ((taller, 4.5), (cfg.carpeta, 4)):
        if shutil.disk_usage(donde).free < peso * veces:
            raise Aviso(f'Hacen falta {peso * veces / GB:.0f} GB libres en {donde}.')
    obra = taller / f'sii_catastro_{periodo}.gpkg'
    inicio = time.time()
    log(f'Armando {periodo}: {len(claves)} comunas')
    bd = gpkg.crear(obra)
    bd.executescript('''create temp table tp(k integer primary key, f, fg, n);
        create temp table tq(k integer primary key, f, n, rep, sup, geom);
        create temp table tb(k integer primary key, n, a);
        create temp table destinos(codigo text primary key, nombre text) without rowid;''')
    bd.executemany('insert into temp.destinos values(?,?)', DESTINOS.items())
    hechas, errores, cajas = [], [], {t: [np.empty((0, 4))] for t in gpkg.CAPAS}
    with ThreadPoolExecutor(cfg.hilos) as ex:
        cola, faltan, i = deque(), iter(claves), 0
        while True:
            # Adelanta pocas comunas: la memoria queda acotada aunque el país sea grande
            while len(cola) <= cfg.hilos and (k := next(faltan, None)):
                cola.append(ex.submit(preparar, k, cfg.zip(periodo, k)))
            if not cola:
                break
            r = cola.popleft().result()
            i += 1
            if 'error' in r:
                errores.append(r)
                log(f"  ERROR en {r['clave']}: {r['error']}")
                continue
            incorporar(bd, r, r['clave'].split('_')[0])
            for t, c in (('roles', 'cajas_roles'), ('predios', 'cajas_predios'), ('areas_homogeneas', 'cajas_ah')):
                cajas[t].append(r.pop(c))
            for c in ('capas', 'tp', 'tq', 'tb', 'ah'):
                del r[c]
            hechas.append(r)
            if i % 50 == 0 or i == len(claves):
                log(f'  {i}/{len(claves)} comunas, {round(time.time() - inicio)} s')
    if len(errores) > 3 or not hechas:
        raise Aviso(f'{len(errores)} comunas fallaron: no reemplazo el GeoPackage anterior.')

    log('Índices')
    for t in ('roles', 'predios'):
        bd.execute(f'create unique index idx_{t}_rol on {t}(rol_id)')
    bd.execute('create index idx_roles_bc on roles(rol_bien_comun) where rol_bien_comun is not null')
    for t in gpkg.CAPAS:
        bd.execute(f'create index idx_{t}_comuna on {t}(comuna)')
    if any(r['otra_comuna'] for r in hechas):
        # Unidades cuyo bien común quedó en el archivo de otra comuna: no alcanzó la suma por comuna
        bd.execute('''create temp table u as select rol_bien_comun r, count(*) n, sum(avaluo_total) a from roles
                      where rol_bien_comun is not null group by 1''')
        bd.execute('create unique index temp.iu on u(r)')
        bd.execute('''update predios set n_unidades=(select n from u where r=rol_id),
                      avaluo_unidades=(select a from u where r=rol_id) where rol_id in (select r from u)''')
    for t in gpkg.CAPAS:
        gpkg.indice_espacial(bd, t, np.concatenate(cajas.pop(t)))

    ok, mal = {r['clave']: r for r in hechas}, {r['clave']: r['error'] for r in errores}
    filas = []
    for k in claves:
        m, r = man.get(k, {}), ok.get(k, {})
        propio = m if m.get('periodo') == periodo else {}
        filas.append((k, k.split('_')[0], m.get('comuna', k), r.get('cod'), 'ok' if k in ok else 'error: ' + mal[k],
                      *(r.get(c) for c in SUMAS[:8]), propio.get('modificado'), propio.get('sha256')))
    filas += [(a['clave'], a['region'], a['comuna'], None, f"no publicada por el SII (HTTP {a['http']})", *[None] * 10)
              for a in ausentes if a['clave'] not in claves]
    bd.executemany('''insert into resumen_comunas(clave,region,comuna,cod_comuna,estado,filas_puntos,roles,
        filas_poligonos,predios,bienes_comunes,reparadas,areas_homogeneas,avaluo_total,publicado_sii,sha256)
        values(''' + ','.join('?' * 15) + ')', filas)
    gpkg.cerrar(bd)

    log('Verificando')
    total = {c: sum(r[c] for r in hechas) for c in SUMAS}
    gpkg.verificar(obra, total)
    armado = time.time() - inicio

    log('Guardando')
    final = cfg.gpkg(periodo)
    if not cfg.disco_listo():
        raise Aviso(f'El disco se desconectó. El GeoPackage terminado quedó en {obra}')
    parcial = final.with_name(final.name + '.parcial')
    tam = obra.stat().st_size
    shutil.move(obra, parcial)
    with open(parcial, 'rb+') as f:
        os.fsync(f.fileno())
    if parcial.stat().st_size != tam:
        raise Aviso(f'La copia quedó incompleta: {parcial}')
    os.replace(parcial, final)
    informe(cfg, periodo, total, hechas, errores, ausentes, tam, armado)
    shutil.rmtree(taller, ignore_errors=True)
    log(f"Listo en {round(time.time() - inicio)} s: {miles(total['roles'])} roles y {miles(total['predios'])} predios")
    log(final)
    return total


def miles(n):
    return f'{n:,}'.replace(',', '.')


def informe(cfg, periodo, t, hechas, errores, ausentes, tam, seg):
    veces = f"{t['filas_avaluo'] / t['avaluo_total']:.2f}".replace('.', ',') if t['avaluo_total'] else '1'
    lineas = [
        f'Catastro SII {periodo.replace("_", "-")}, armado el {datetime.now():%Y-%m-%d %H:%M} en {round(seg)} s',
        f'Comunas incluidas: {len(hechas)}',
        f"Roles únicos: {miles(t['roles'])} (de {miles(t['filas_puntos'])} filas de puntos)",
        f"Predios con polígono: {miles(t['predios'])} (de {miles(t['filas_poligonos'])} filas), "
        f"de ellos {miles(t['bienes_comunes'])} bienes comunes",
        f"Predios con geometría reparada: {miles(t['reparadas'])}; "
        f"descartados por no tener superficie: {miles(t['sin_geometria'])}",
        f"Áreas homogéneas: {miles(t['areas_homogeneas'])} "
        f"(descartadas por venir sin geometría: {miles(t['ah_sin_geometria'])})",
        f"Avalúo fiscal total: ${miles(t['avaluo_total'])} (la suma de las filas originales da {veces} veces ese total)",
        f'Tamaño: {tam / GB:.2f} GB'.replace('.', ','),
        'No publicadas por el SII: ' + (', '.join(a['comuna'] for a in ausentes) or 'ninguna'),
        'Con error: ' + ('; '.join(f"{e['clave']} ({e['error']})" for e in errores) or 'ninguna'), '', gpkg.NOTA]
    (cfg.carpeta / periodo / 'INFORME.txt').write_text('\n'.join(lineas) + '\n', encoding='utf-8')


def periodos(cfg):
    if not cfg.carpeta.is_dir():
        return []
    return sorted(p.name for p in cfg.carpeta.iterdir() if re.fullmatch(r'\d{4}_\d', p.name))
