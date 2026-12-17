"""Órdenes de sii-catastro."""
import argparse
import os
import re
import subprocess
import sys
import time
import traceback
from datetime import datetime

from . import Aviso, __version__, config, sii
from .config import guardar_json, leer_json

DIAS = 30
DIA = 86400
AYUDA = '''Cartografía predial del SII: descarga incremental y GeoPackage nacional.

  sii-catastro revisar      Compara con el SII y dice qué cambió. No descarga nada.
  sii-catastro actualizar   Baja solo lo nuevo o cambiado y rehace el GeoPackage del semestre.
  sii-catastro construir    Rehace el GeoPackage con los ZIP que ya están guardados.
  sii-catastro estado       Muestra qué hay guardado y cuándo se revisó.'''


def log(*a):
    print(datetime.now().strftime('%H:%M:%S'), *a, flush=True)


def notificar(titulo, texto):
    try:
        subprocess.run(['notify-send', '-a', 'sii-catastro', titulo, texto], timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass


def nombres(rs):
    return ', '.join(r['comuna'] for r in rs[:12]) + (f' y {len(rs) - 12} más' if len(rs) > 12 else '')


def cmd_revisar(a, cfg):
    cfg.exigir_disco()
    remoto = sii.consultar(sii.lista_comunas(), cfg.paralelas)
    cambiadas, caidas, ausentes = sii.comparar(remoto, leer_json(cfg.manifiesto, {}), cfg)
    print(f'Nuevas o cambiadas: {len(cambiadas)}' + (f' ({nombres(cambiadas)})' if cambiadas else ''))
    if cambiadas:
        print(f"Por descargar: {sum(r['bytes'] for r in cambiadas) / 1e6:.1f} MB")
    print(f'No publicadas por el SII: {nombres(ausentes) or "ninguna"}')
    if caidas:
        print(f'Estaban y hoy no responden (se conserva lo guardado): {nombres(caidas)}')


def cmd_actualizar(a, cfg):
    estado = leer_json(cfg.archivo_estado, {})
    if a.si_toca:
        dias = (time.time() - estado.get('revisado', 0)) / DIA
        if dias < DIAS:
            log(f'Aún no toca: la última revisión fue hace {dias:.0f} días.')
            return
        if not cfg.disco_listo():
            log('Toca revisar, pero el disco no está conectado. Vuelvo a intentar mañana.')
            if dias > DIAS + 14 and time.time() - estado.get('avisado', 0) > 7 * DIA:
                notificar('Catastro SII pendiente', f'Conecta {cfg.montaje} para revisar si hay datos nuevos.')
                guardar_json(cfg.archivo_estado, {**estado, 'avisado': time.time()})
            return
    cfg.exigir_disco()
    cfg.carpeta.mkdir(parents=True, exist_ok=True)
    man = leer_json(cfg.manifiesto, {})
    cambiadas, caidas, ausentes = sii.comparar(sii.consultar(sii.lista_comunas(), cfg.paralelas), man, cfg)
    log(f'Nuevas o cambiadas: {len(cambiadas)}; no publicadas: {nombres(ausentes) or "ninguna"}')
    if caidas:
        log(f'Estaban y hoy no responden, conservo lo guardado: {nombres(caidas)}')
    tocados, fallas = sii.descargar(cambiadas, man, cfg) if cambiadas else (set(), [])
    for k, e in fallas:
        log(f'  no se pudo bajar {k}: {e}')
    if man and not cfg.gpkg(ultimo := max(m['periodo'] for m in man.values())).exists():
        tocados.add(ultimo)
    # Se anota antes de construir: si se corta, la próxima vuelta sabe qué semestre quedó pendiente.
    estado['pendientes'] = sorted(tocados | set(estado.get('pendientes', [])))
    guardar_json(cfg.archivo_estado, estado)
    if not estado['pendientes']:
        log('Sin cambios: el GeoPackage está al día.')
    for p in list(estado['pendientes']):
        from . import motor   # numpy y shapely solo se cargan cuando hay trabajo
        total = motor.construir(cfg, p, man, ausentes)
        estado['pendientes'].remove(p)
        guardar_json(cfg.archivo_estado, estado)
        if a.si_toca:
            notificar(f"Catastro SII {p.replace('_', '-')} actualizado",
                      f"{len(cambiadas)} comunas nuevas o cambiadas. {motor.miles(total['roles'])} roles.")
    if fallas:
        raise Aviso(f'{len(fallas)} comunas no se pudieron bajar. Se reintentará en la próxima corrida.')
    guardar_json(cfg.archivo_estado, {**estado, 'revisado': time.time(), 'fallas': 0})


def cmd_construir(a, cfg):
    from . import motor
    cfg.exigir_disco()
    man = leer_json(cfg.manifiesto, {})
    periodo = a.periodo or max(motor.periodos(cfg), default=None)
    if not periodo or not re.fullmatch(r'\d{4}_\d', periodo):
        raise Aviso('Indica un semestre guardado, por ejemplo --periodo 2026_2.')
    ausentes = []
    if man and periodo == max(m['periodo'] for m in man.values()):
        try:
            ausentes = sii.comparar(sii.consultar(sii.lista_comunas(), cfg.paralelas), man, cfg)[2]
        except Aviso as e:
            log('Sigo sin consultar al SII:', e)
    motor.construir(cfg, periodo, man, ausentes)


def cmd_estado(a, cfg):
    r = leer_json(cfg.archivo_estado, {})
    print('Carpeta:', cfg.carpeta)
    print('Última revisión correcta:',
          datetime.fromtimestamp(r['revisado']).strftime('%Y-%m-%d %H:%M') if r.get('revisado') else 'nunca')
    if r.get('pendientes'):
        print('Semestres por rehacer:', ', '.join(r['pendientes']))
    if not cfg.disco_listo():
        print('El disco no está conectado.')
        return
    for p in sorted(x.name for x in cfg.carpeta.glob('[0-9]*_[0-9]')) if cfg.carpeta.is_dir() else []:
        ruta = cfg.carpeta / p / 'INFORME.txt'
        print(f'\n== {p} ==\n' + (ruta.read_text(encoding='utf-8').strip() if ruta.exists() else 'Sin GeoPackage armado.'))


def anotar_falla(cfg, e):
    """En modo automático avisa desde la segunda falla seguida y a lo más una vez por semana."""
    estado = leer_json(cfg.archivo_estado, {})
    estado['fallas'] = estado.get('fallas', 0) + 1
    if estado['fallas'] >= 2 and time.time() - estado.get('avisado', 0) > 7 * DIA:
        notificar('Catastro SII: hay que revisar', str(e))
        estado['avisado'] = time.time()
    guardar_json(cfg.archivo_estado, estado)


def candado(cfg):
    """Impide dos corridas a la vez. El sistema lo suelta solo cuando termina el proceso."""
    cfg.estado.mkdir(parents=True, exist_ok=True)
    f = open(cfg.estado / 'candado', 'w')
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Aviso('Ya hay otra corrida de sii-catastro en marcha.')
    return f


def main(argv=None):
    p = argparse.ArgumentParser(prog='sii-catastro', description=AYUDA,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('orden', choices=['revisar', 'actualizar', 'construir', 'estado'])
    p.add_argument('--carpeta', help='dónde guardar todo (por defecto ~/SII_CATASTRO)')
    p.add_argument('--montaje', help='disco externo que debe estar conectado antes de escribir')
    p.add_argument('--periodo', help='semestre a construir, por ejemplo 2026_2 (por defecto, el más reciente)')
    p.add_argument('--hilos', type=int, help='comunas que se preparan a la vez (por defecto 1: PC frío y silencioso)')
    p.add_argument('--paralelas', type=int, help='descargas simultáneas (por defecto 3, máximo 6)')
    p.add_argument('--si-toca', action='store_true',
                   help=f'solo actúa si pasaron {DIAS} días desde la última revisión (para tareas programadas)')
    p.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    a = p.parse_args(argv)
    for flujo in (sys.stdout, sys.stderr):
        if hasattr(flujo, 'reconfigure'):
            flujo.reconfigure(encoding='utf-8')
    if hasattr(os, 'nice'):
        os.nice(15)
    cfg = None
    try:
        cfg = config.cargar(a.carpeta, a.montaje, a.hilos, a.paralelas)
        traba = candado(cfg) if a.orden in ('actualizar', 'construir') else None
        try:
            globals()['cmd_' + a.orden](a, cfg)
        finally:
            if traba:
                traba.close()
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as e:
        if isinstance(e, Aviso):
            log('AVISO:', e)
        else:
            traceback.print_exc()
        if a.si_toca and cfg:
            anotar_falla(cfg, e)
        sys.exit(1)
