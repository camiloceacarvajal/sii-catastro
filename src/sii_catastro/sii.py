"""Conversación con sii.cl: lista de comunas, qué cambió y descarga de lo que haga falta."""
import hashlib
import http.client
import os
import re
import time
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email.utils import parsedate_to_datetime
from threading import local
from urllib.parse import quote

from . import Aviso
from .config import guardar_json

SERVIDOR = 'www.sii.cl'
RUTA = '/servicios_online/download_cd/'
LISTA_JS = '/servicios_online/js/funciones_comunas.js'
CABECERAS = {'User-Agent': 'Mozilla/5.0 (compatible; sii-catastro)'}
REGIONES = ['', 'I', 'II', 'III', 'IV', 'V', 'VI', 'VII', 'VIII', 'IX', 'X', 'XI', 'XII', 'RM', 'XIV', 'XV', 'XVI']
MINIMO_COMUNAS = 300
ESPERA = 2
_hilo = local()


def conectar():
    return http.client.HTTPSConnection(SERVIDOR, timeout=90)


def pedir(metodo, ruta, destino=None):
    """Devuelve (código, respuesta, cuerpo). Reutiliza la conexión de cada hilo y reintenta."""
    error = None
    for intento in range(4):
        try:
            c = getattr(_hilo, 'c', None)
            if c is None:
                c = _hilo.c = conectar()
            c.request(metodo, ruta, headers=CABECERAS)
            r = c.getresponse()
            cuerpo = b''
            if destino and r.status == 200:
                with open(destino, 'wb') as f:
                    while b := r.read(1 << 20):
                        f.write(b)
                largo = r.getheader('Content-Length')
                if largo and os.path.getsize(destino) != int(largo):
                    raise OSError('descarga incompleta')
            else:
                cuerpo = r.read()
            if r.status >= 500 or r.status == 429:
                raise OSError(f'HTTP {r.status}')
            return r.status, r, cuerpo
        except Exception as e:
            error = e
            if getattr(_hilo, 'c', None):
                _hilo.c.close()
            _hilo.c = None
            if intento < 3:
                time.sleep(ESPERA * (intento + 1) ** 2)
    raise Aviso(f'El SII no respondió en {ruta}: {error}')


def lista_comunas():
    """Lee la lista del propio sitio: [(clave, región, nombre)]."""
    estado, _, cuerpo = pedir('GET', LISTA_JS)
    m = re.search(r'var comunas = \[(.*?)\];', cuerpo.decode('utf-8', 'replace'), re.S) if estado == 200 else None
    if not m:
        raise Aviso('La página del SII cambió: no encuentro la lista de comunas. Hay que revisar el programa.')
    salida = []
    for i, bloque in enumerate(re.findall(r'"([^"]*)"', m[1])):
        if i == 0 or i >= len(REGIONES):
            continue
        for nombre in bloque.split(','):
            nombre = nombre.strip()
            plano = unicodedata.normalize('NFD', nombre.replace('`', ''))
            plano = ''.join(ch for ch in plano if unicodedata.category(ch) != 'Mn')
            clave = REGIONES[i] + '_' + plano.replace(' ', '_').upper()
            if not re.fullmatch(r"[A-Z_'\-]+", clave):
                raise Aviso(f'Nombre de comuna inesperado en la lista del SII: {nombre!r}')
            salida.append((clave, REGIONES[i], nombre))
    if len(salida) < MINIMO_COMUNAS:
        raise Aviso(f'La lista del SII trae solo {len(salida)} comunas. Hay que revisar el programa.')
    return salida


def consultar(comunas, paralelas):
    """Un HEAD por comuna: fecha y tamaño, sin descargar."""
    def una(c):
        estado, r, _ = pedir('HEAD', RUTA + quote(c[0]) + '.zip')
        return dict(clave=c[0], region=c[1], comuna=c[2], http=estado,
                    bytes=int(r.getheader('Content-Length') or 0), modificado=r.getheader('Last-Modified'))
    with ThreadPoolExecutor(paralelas) as ex:
        return list(ex.map(una, comunas))


def comparar(remoto, man, cfg):
    """Separa en cambiadas, caídas (estaban y hoy no responden) y no publicadas."""
    previas = [r for r in remoto if r['clave'] in man]
    caidas = [r for r in previas if r['http'] != 200]
    if previas and len(caidas) > 0.2 * len(previas):
        raise Aviso(f'{len(caidas)} comunas que antes estaban ya no responden. '
                    'El sitio está caído o cambió de dirección: no toco nada.')
    if not any(r['http'] == 200 for r in remoto):
        raise Aviso('Ningún archivo del SII responde: no toco nada.')
    cambiadas = []
    for r in remoto:
        if r['http'] != 200:
            continue
        m = man.get(r['clave'])
        if m and m['bytes'] == r['bytes'] and m['modificado'] == r['modificado']:
            ruta = cfg.zip(m['periodo'], r['clave'])
            if ruta.exists() and ruta.stat().st_size == m['bytes']:
                continue
        cambiadas.append(r)
    return cambiadas, caidas, [r for r in remoto if r['http'] != 200 and r['clave'] not in man]


def sha256(ruta):
    with open(ruta, 'rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def periodo_de(ruta):
    """Comprueba el contenido del ZIP y devuelve su semestre, por ejemplo 2026_2."""
    with zipfile.ZipFile(ruta) as z:
        nombres = [os.path.basename(i.filename) for i in z.infolist() if not i.is_dir()]
        if (malo := z.testzip()) is not None:   # descomprime todo y compara el CRC de cada archivo
            raise OSError(f'{malo} llegó dañado')
    per = {tipo: {m[1] for n in nombres if (m := re.match(rf'(\d{{4}}_\d)_.*_{tipo}\.gpkg$', n))}
           for tipo in ('PUNTOS', 'POLIGONOS')}
    if len(per['PUNTOS']) != 1 or per['PUNTOS'] != per['POLIGONOS']:
        raise OSError(f'contenido inesperado: {nombres}')
    return per['PUNTOS'].pop()


def descargar(cambiadas, man, cfg):
    """Baja a una carpeta de entrada, valida y recién entonces archiva. Devuelve semestres tocados y fallas."""
    entrante = cfg.carpeta / '_entrante'
    entrante.mkdir(parents=True, exist_ok=True)

    def una(r):
        t = entrante / f"{r['clave']}.zip"
        try:
            estado, cab, _ = pedir('GET', RUTA + quote(r['clave']) + '.zip', t)
            if estado != 200:
                raise OSError(f'HTTP {estado}')
            return r, t, periodo_de(t), sha256(t), t.stat().st_size, cab.getheader('Last-Modified'), None
        except Exception as e:
            return r, t, None, None, 0, None, str(e)

    tocados, fallas = set(), []
    total, hechas, bytes_ = len(cambiadas), 0, 0
    paso = max(1, total // 10)
    with ThreadPoolExecutor(cfg.paralelas) as ex:
        for r, t, periodo, huella, n, modificado, error in ex.map(una, cambiadas):
            hechas, bytes_ = hechas + 1, bytes_ + n
            if hechas % paso == 0 or hechas == total:   # para que una conexión lenta no parezca colgada
                print(f'{datetime.now():%H:%M:%S}   descargadas {hechas}/{total} comunas ({bytes_ / 1e6:.0f} MB)',
                      flush=True)
            clave = r['clave']
            if error:
                fallas.append((clave, error))
                t.unlink(missing_ok=True)
                continue
            final, m = cfg.zip(periodo, clave), man.get(clave)
            final.parent.mkdir(parents=True, exist_ok=True)
            igual = final.exists() and sha256(final) == huella
            if final.exists() and not igual:
                # El SII corrigió el mismo semestre: la versión anterior se conserva.
                viejas = cfg.carpeta / periodo / 'zip_anteriores'
                viejas.mkdir(exist_ok=True)
                fecha = parsedate_to_datetime(m['modificado']) if m and m.get('modificado') \
                    else datetime.fromtimestamp(final.stat().st_mtime)
                os.replace(final, viejas / f'{clave}__{fecha:%Y%m%d_%H%M%S}.zip')
            os.replace(t, final)
            if not igual:
                tocados.add(periodo)
            man[clave] = dict(region=r['region'], comuna=r['comuna'], periodo=periodo, bytes=n,
                              modificado=modificado, sha256=huella)
    guardar_json(cfg.manifiesto, man)
    if not any(entrante.iterdir()):
        entrante.rmdir()
    return tocados, fallas
