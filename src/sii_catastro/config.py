"""Dónde se guarda todo. Prioridad: opción de la orden, variable de entorno, archivo, valor por defecto."""
import json
import os
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import Aviso


def _base(variable, linux, windows=None):
    """Carpetas XDG en Linux y macOS; en Windows, subcarpetas separadas dentro de LOCALAPPDATA."""
    if os.name == 'nt':
        base = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData/Local') / 'sii-catastro'
        return base / windows if windows else base
    return Path(os.environ.get(variable) or Path.home() / linux) / 'sii-catastro'


def archivo_config():
    return _base('XDG_CONFIG_HOME', '.config') / 'config.toml'


@dataclass
class Config:
    carpeta: Path          # ZIP originales y GeoPackage terminados
    montaje: Path | None   # disco externo que debe estar conectado, si corresponde
    temporal: Path         # bajo esta carpeta se arma el GeoPackage (en su subcarpeta «armado»); conviene un SSD
    estado: Path
    hilos: int = 1
    paralelas: int = 3

    @property
    def manifiesto(self):
        return self.carpeta / 'manifiesto.json'

    @property
    def archivo_estado(self):
        return self.estado / 'estado.json'

    def zip(self, periodo, clave):
        return self.carpeta / periodo / 'zip' / f'{clave}.zip'

    def gpkg(self, periodo):
        return self.carpeta / periodo / f'sii_catastro_{periodo}.gpkg'

    def disco_listo(self):
        """Con automontaje la carpeta existe aunque el disco esté desenchufado: vale solo el sistema real."""
        if not self.montaje:
            return True
        try:
            os.listdir(self.montaje)
        except OSError:
            return False
        if os.name == 'nt' or not Path('/proc/self/mounts').exists():
            return True
        r = subprocess.run(['findmnt', '-no', 'FSTYPE', str(self.montaje)], capture_output=True, text=True)
        return any(t != 'autofs' for t in r.stdout.split())

    def exigir_disco(self):
        if not self.disco_listo():
            raise Aviso(f'El disco {self.montaje} no está conectado.')


def cargar(carpeta=None, montaje=None, hilos=None, paralelas=None):
    ruta, datos = archivo_config(), {}
    if ruta.exists():
        try:
            datos = tomllib.loads(ruta.read_text(encoding='utf-8'))
        except tomllib.TOMLDecodeError as e:
            raise Aviso(f'{ruta} tiene un error: {e}')

    def valor(nombre, dado, defecto):
        return dado or os.environ.get('SII_CATASTRO_' + nombre.upper()) or datos.get(nombre) or defecto

    m = valor('montaje', montaje, None)
    return Config(
        carpeta=Path(valor('carpeta', carpeta, Path.home() / 'SII_CATASTRO')).expanduser(),
        montaje=Path(m).expanduser() if m else None,
        temporal=Path(valor('temporal', None, _base('XDG_CACHE_HOME', '.cache', 'temporal'))).expanduser(),
        estado=_base('XDG_STATE_HOME', '.local/state', 'estado'),
        hilos=max(1, min(int(valor('hilos', hilos, 1)), os.cpu_count() or 1)),
        paralelas=max(1, min(int(valor('paralelas', paralelas, 3)), 6)))


def leer_json(ruta, defecto):
    try:
        return json.loads(Path(ruta).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return defecto


def guardar_json(ruta, dato):
    """Escritura atómica: un corte de luz no deja el archivo a medias."""
    ruta = Path(ruta)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    parcial = ruta.with_name(ruta.name + '.parcial')
    with open(parcial, 'w', encoding='utf-8') as f:
        json.dump(dato, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(parcial, ruta)
