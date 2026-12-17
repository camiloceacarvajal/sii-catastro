import http.client
import os
import json
import sqlite3
import zipfile

import numpy as np
import pytest
import shapely

from sii_catastro import Aviso, cli, config, gpkg, motor, sii
from sintetico import SIIFalso, comuna


# ---------------------------------------------------------------- índice espacial

@pytest.mark.parametrize('n', [0, 1, 50, 51, 52, 2601, 2602, 40000])
def test_indice_espacial_valido_y_completo(tmp_path, n):
    bd = gpkg.crear(tmp_path / 'x.gpkg')
    rng = np.random.default_rng(n)
    xy = rng.random((n, 2)) * [1e5, 5e5] + [3e5, 6e6]
    tam = rng.random((n, 2)) * 50
    cajas = np.column_stack([xy[:, 0], xy[:, 0] + tam[:, 0], xy[:, 1], xy[:, 1] + tam[:, 1]])
    bd.executemany('insert into predios(fid) values(?)', [(i,) for i in range(1, n + 1)])
    gpkg.indice_espacial(bd, 'predios', cajas)
    assert bd.execute("select rtreecheck('rtree_predios_geom')").fetchone()[0] == 'ok'
    assert gpkg.buscar_al_azar(bd, 'predios', n)
    for x0, y0 in rng.random((20, 2)) * [1e5, 5e5] + [3e5, 6e6]:
        x1, y1 = x0 + 5000, y0 + 5000
        esperado = set((np.flatnonzero((cajas[:, 0] <= x1) & (cajas[:, 1] >= x0) & (cajas[:, 2] <= y1)
                                       & (cajas[:, 3] >= y0)) + 1).tolist())
        hallado = {i for i, in bd.execute('select id from rtree_predios_geom where minx<=? and maxx>=? and miny<=? '
                                          'and maxy>=?', (x1, x0, y1, y0))}
        assert hallado == esperado


def test_indice_roto_se_detecta(tmp_path):
    bd = gpkg.crear(tmp_path / 'x.gpkg')
    bd.executemany('insert into predios(fid) values(?)', [(i,) for i in range(1, 5001)])
    gpkg.indice_espacial(bd, 'predios', np.column_stack([np.arange(5000.0)] * 4))
    bd.execute("update rtree_predios_geom_node set data=zeroblob(length(data)) where nodeno=2")
    assert not gpkg.buscar_al_azar(bd, 'predios', 5000, muestras=5000)


# ---------------------------------------------------------------- una comuna

@pytest.fixture
def construido(tmp_path):
    cfg = config.Config(carpeta=tmp_path / 'datos', montaje=None, temporal=tmp_path / 'tmp',
                        estado=tmp_path / 'estado')
    for clave, cod, x0, srs in (('I_PRUEBA', 99001, 350000, 32719), ('I_ISLA', 99002, 660000, 32712)):
        ruta = cfg.zip('2026_2', clave)
        ruta.parent.mkdir(parents=True, exist_ok=True)
        ruta.write_bytes(comuna(clave[2:], cod, x0=x0, y0=6290000 if srs == 32719 else 6995000, srs=srs))
    total = motor.construir(cfg, '2026_2', {})
    bd = sqlite3.connect(cfg.gpkg('2026_2'))
    yield cfg, total, bd
    bd.close()


def fila(bd, tabla, rol):
    c = bd.execute(f'select * from {tabla} where rol_id=?', (rol,))
    return dict(zip([d[0] for d in c.description], c.fetchone()))


def test_una_fila_por_rol_y_avaluo_sin_duplicar(construido):
    cfg, total, bd = construido
    assert total['filas_puntos'] == 14 and total['roles'] == 12
    assert bd.execute('select count(*), count(distinct rol_id) from roles where comuna=99001').fetchone() == (6, 6)
    assert fila(bd, 'roles', '99001-1-1')['avaluo_total'] == 5000
    assert total['avaluo_total'] == 2 * (5000 + 7000 + 1000 + 2000 + 3000 + 900)
    assert total['filas_avaluo'] == total['avaluo_total'] + 2 * 5000


def test_partes_unidas_y_punto_en_la_parte_mayor(construido):
    _, _, bd = construido
    p = fila(bd, 'predios', '99001-1-1')
    assert p['n_partes'] == 2 and p['sup_m2'] == pytest.approx((600 + 100) / 0.99960027 ** 2, rel=1e-3)
    geom = shapely.from_wkb(p['geom'][40:])
    assert geom.geom_type == 'MultiPolygon' and len(geom.geoms) == 2
    r = fila(bd, 'roles', '99001-1-1')
    assert r['n_partes'] == 2 and r['tiene_poligono'] == 1
    x, y = np.frombuffer(r['geom'][13:], '<f8')
    from pyproj import Transformer
    assert shapely.contains_xy(shapely.box(350000, 6290000, 350020, 6290030),
                               *Transformer.from_crs(4326, 32719, always_xy=True).transform(x, y))


def test_poligono_invalido_se_repara(construido):
    _, total, bd = construido
    p = fila(bd, 'predios', '99001-1-2')
    assert p['reparada'] == 1 and shapely.is_valid(shapely.from_wkb(p['geom'][40:]))
    assert p['sup_m2'] == pytest.approx(200 / 0.99960027 ** 2, rel=1e-3)


def test_bien_comun_suma_sus_unidades(construido):
    _, total, bd = construido
    p = fila(bd, 'predios', '99001-1-3')
    assert (p['es_bien_comun'], p['n_unidades'], p['avaluo_unidades']) == (1, 3, 6000)
    assert fila(bd, 'roles', '99001-2-2')['rol_bien_comun'] == '99001-1-3'
    assert total['bienes_comunes'] == 2


def test_isla_en_otra_zona_utm_pasa_a_19s(construido):
    _, _, bd = construido
    p = fila(bd, 'predios', '99002-1-1')
    x0, _, _, _ = shapely.bounds(shapely.from_wkb(p['geom'][40:]))
    assert x0 < -2_000_000             # UTM 12S llevada a 19S queda muy al oeste
    assert p['sup_m2'] == pytest.approx(700, rel=0.01)   # la superficie se mide en su zona original


def test_geopackage_bien_formado(construido):
    cfg, _, bd = construido
    assert bd.execute('pragma application_id').fetchone()[0] == 0x47504B47
    assert bd.execute('pragma integrity_check').fetchone()[0] == 'ok'
    for t in gpkg.CAPAS:
        assert bd.execute(f"select rtreecheck('rtree_{t}_geom')").fetchone()[0] == 'ok'
        assert bd.execute(f"select count(*) from sqlite_master where type='trigger' and name like 'rtree_{t}_geom_%'"
                          ).fetchone()[0] == 6
        n, = bd.execute(f'select count(*) from {t}').fetchone()
        assert bd.execute('select feature_count from gpkg_ogr_contents where table_name=?', (t,)).fetchone()[0] == n
    assert bd.execute("select count(*) from areas_homogeneas").fetchone()[0] == 2
    informe = (cfg.carpeta / '2026_2' / 'INFORME.txt').read_text(encoding='utf-8')
    assert 'descartadas por venir sin geometría: 2' in informe


def test_abre_con_gdal_si_esta(construido):
    ogr = pytest.importorskip('osgeo.ogr')
    cfg, _, _ = construido
    ds = ogr.Open(str(cfg.gpkg('2026_2')))
    capa = ds.GetLayerByName('predios')
    assert capa.GetFeatureCount() == 8 and capa.GetSpatialRef().GetAuthorityCode(None) == '32719'
    capa.SetSpatialFilterRect(349000, 6289000, 351000, 6291000)
    assert capa.GetFeatureCount() == 4


# ---------------------------------------------------------------- actualización contra un SII falso

@pytest.fixture
def entorno(tmp_path, monkeypatch):
    falso = SIIFalso([('I', 'Prueba'), ('I', 'Otra'), ('II', 'Ausente')])
    falso.archivos['I_PRUEBA'] = (comuna('PRUEBA', 99001), 1_700_000_000)
    falso.archivos['I_OTRA'] = (comuna('OTRA', 99003), 1_700_000_000)
    monkeypatch.setattr(sii, 'conectar', lambda: http.client.HTTPConnection('127.0.0.1', falso.puerto, timeout=10))
    monkeypatch.setattr(sii, 'MINIMO_COMUNAS', 1)
    monkeypatch.setattr(sii, 'ESPERA', 0)
    monkeypatch.setattr(sii, '_hilo', __import__('threading').local())
    for v in ('CONFIG', 'STATE', 'CACHE'):
        monkeypatch.setenv(f'XDG_{v}_HOME', str(tmp_path / v.lower()))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local'))
    avisos = []
    monkeypatch.setattr(cli, 'notificar', lambda *a: avisos.append(a))
    carpeta = tmp_path / 'datos'

    def correr(*extra):
        cli.main(['actualizar', '--carpeta', str(carpeta), *extra])
    yield falso, carpeta, correr, avisos
    falso.cerrar()


def leer(carpeta):
    return json.loads((carpeta / 'manifiesto.json').read_text(encoding='utf-8'))


def test_primera_vez_y_sin_cambios(entorno):
    falso, carpeta, correr, _ = entorno
    correr()
    gp = carpeta / '2026_2' / 'sii_catastro_2026_2.gpkg'
    assert sorted(leer(carpeta)) == ['I_OTRA', 'I_PRUEBA'] and gp.exists()
    antes = gp.stat().st_mtime_ns
    correr()
    assert gp.stat().st_mtime_ns == antes
    bd = sqlite3.connect(gp)
    assert bd.execute("select estado from resumen_comunas where clave='II_AUSENTE'").fetchone()[0].startswith('no publicada')


def test_correccion_del_sii_guarda_la_version_anterior(entorno):
    falso, carpeta, correr, _ = entorno
    correr()
    falso.archivos['I_PRUEBA'] = (comuna('PRUEBA', 99001, extra=b'corregida'), 1_700_100_000)
    correr()
    viejas = list((carpeta / '2026_2' / 'zip_anteriores').iterdir())
    assert [v.name.split('__')[0] for v in viejas] == ['I_PRUEBA']
    assert b'corregida' in zipfile.ZipFile(carpeta / '2026_2' / 'zip' / 'I_PRUEBA.zip').read('nota.txt')


def test_semestre_nuevo_queda_aparte(entorno):
    falso, carpeta, correr, _ = entorno
    correr()
    falso.archivos['I_PRUEBA'] = (comuna('PRUEBA', 99001, periodo='2027_1'), 1_710_000_000)
    correr()
    assert (carpeta / '2027_1' / 'sii_catastro_2027_1.gpkg').exists()
    assert (carpeta / '2026_2' / 'sii_catastro_2026_2.gpkg').exists()
    assert leer(carpeta)['I_PRUEBA']['periodo'] == '2027_1'


@pytest.mark.parametrize('dano', ['no es zip', 'byte cambiado'])
def test_zip_danado_no_reemplaza_lo_guardado(entorno, dano):
    falso, carpeta, correr, _ = entorno
    correr()
    guardado = (carpeta / '2026_2' / 'zip' / 'I_OTRA.zip').read_bytes()
    if dano == 'no es zip':
        malo = b'esto no es un zip'
    else:   # el índice del ZIP queda sano, pero un archivo interno no
        malo = bytearray(guardado)
        malo[len(malo) // 3] ^= 0xFF
        malo = bytes(malo)
    falso.archivos['I_OTRA'] = (malo, 1_700_200_000)
    with pytest.raises(SystemExit):
        correr()
    assert (carpeta / '2026_2' / 'zip' / 'I_OTRA.zip').read_bytes() == guardado
    assert not (carpeta / '2026_2' / 'zip_anteriores').exists()


def test_sitio_caido_no_toca_nada(entorno):
    falso, carpeta, correr, _ = entorno
    correr()
    antes = leer(carpeta)
    falso.caido = True
    with pytest.raises(SystemExit):
        correr()
    assert leer(carpeta) == antes


def test_temporizador_espera_y_avisa_si_falta_el_disco(entorno, tmp_path, monkeypatch):
    falso, carpeta, correr, avisos = entorno
    correr('--si-toca')
    assert [a[0] for a in avisos] == ['Catastro SII 2026-2 actualizado']
    avisos.clear()
    estado = config.cargar(carpeta=str(carpeta)).archivo_estado
    assert json.loads(estado.read_text())['revisado'] > 0
    correr('--si-toca')                       # menos de 30 días: no hace nada
    datos = json.loads(estado.read_text())
    datos['revisado'] -= 50 * 86400
    estado.write_text(json.dumps(datos))
    monkeypatch.setattr(config.Config, 'disco_listo', lambda self: False)
    correr('--si-toca', '--montaje', str(tmp_path / 'disco'))
    correr('--si-toca', '--montaje', str(tmp_path / 'disco'))
    assert len(avisos) == 1 and 'Conecta' in avisos[0][1]


def test_lista_corta_se_rechaza(entorno, monkeypatch):
    monkeypatch.setattr(sii, 'MINIMO_COMUNAS', 300)
    with pytest.raises(Aviso):
        sii.lista_comunas()


def test_carpetas_separadas_y_temporal_ajena_intacta(tmp_path, monkeypatch):
    for v in ('CONFIG', 'STATE', 'CACHE'):
        monkeypatch.setenv(f'XDG_{v}_HOME', str(tmp_path / v.lower()))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local'))
    cfg = config.cargar(carpeta=str(tmp_path / 'datos'))
    assert len({cfg.estado, cfg.temporal, config.archivo_config().parent}) == 3
    # una carpeta temporal elegida por el usuario puede tener otras cosas: no se tocan
    cfg.temporal = tmp_path / 'mis_cosas'
    cfg.temporal.mkdir()
    (cfg.temporal / 'importante.txt').write_text('no borrar')
    ruta = cfg.zip('2026_2', 'I_PRUEBA')
    ruta.parent.mkdir(parents=True)
    ruta.write_bytes(comuna('PRUEBA', 99001))
    motor.construir(cfg, '2026_2', {})
    assert (cfg.temporal / 'importante.txt').read_text() == 'no borrar'
    assert not (cfg.temporal / 'armado').exists()
