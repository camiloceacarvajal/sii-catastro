# sii-catastro

Descarga la cartografía predial que el **Servicio de Impuestos Internos (SII)** publica por comuna y la junta en
**un solo GeoPackage nacional, con una fila por rol de avalúo**. Después revisa una vez al mes si el SII publicó
algo nuevo y baja solo lo que cambió.

- 345 comunas, 1,3 GB de ZIP, en unos 30 segundos con una buena conexión.
- 8,9 millones de roles y 5,7 millones de predios con polígono, en un GeoPackage de 4,1 GB que QGIS abre directo.
- Sin GDAL: Python ≥ 3.11 con numpy, Shapely 2 y pyproj. Funciona en Linux, Windows y macOS.
- Pensado para no castigar el equipo: un núcleo, prioridad baja y nada descomprimido en el disco.

> Los datos no vienen en este repositorio: el programa los baja del sitio del SII.

![Densidad de roles en Chile y predios de Valparaíso por destino, desde el GeoPackage nacional](docs/mapa.png)

## Paso a paso, sin saber programar

No hace falta instalar Python ni saber usarlo: la herramienta `uv` baja todo lo necesario. Solo hay que copiar
y pegar unos comandos en la terminal.

**Antes de empezar:** unos 12 GB libres en el disco la primera vez (al final quedan ocupados unos 5,5 GB), un equipo
con al menos 8 GB de RAM (el programa usa hasta unos 3 GB) y conexión a internet.

### 1. Abre una terminal

- **Windows:** aprieta la tecla Windows, escribe `PowerShell` y presiona Enter.
- **macOS:** aprieta Cmd + Espacio, escribe `Terminal` y presiona Enter.
- **Linux:** aprieta Ctrl + Alt + T, o busca «Terminal» en el menú.

### 2. Instala uv (una sola vez)

Copia la línea de tu sistema, pégala en la terminal y presiona Enter.

Windows:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

macOS y Linux:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Cuando termine, **cierra la terminal y abre una nueva**, para que reconozca el comando `uv`.

### 3. Instala sii-catastro (una sola vez)

```bash
uv tool install https://github.com/camiloceacarvajal/sii-catastro/archive/refs/heads/main.zip
```

No necesita git. Si al terminar avisa que la carpeta de herramientas no está en el `PATH`, ejecuta
`uv tool update-shell`, cierra la terminal y abre otra.

### 4. Descarga el catastro y arma el GeoPackage

```bash
sii-catastro actualizar
```

La primera vez baja 1,3 GB y después arma el GeoPackage: unos 3 a 5 minutos en un notebook reciente (más en equipos
antiguos), sumado a lo que tarde la descarga. Va mostrando el avance de ambas etapas y termina con una línea «Listo»
y la ruta del archivo.

Todo queda en la carpeta `SII_CATASTRO` de tu usuario: `C:\Users\<tu usuario>\SII_CATASTRO` en Windows,
`/Users/<tu usuario>/SII_CATASTRO` en macOS y `/home/<tu usuario>/SII_CATASTRO` en Linux. Para guardarlo en otro
lugar, por ejemplo un disco externo, agrega la carpeta (y úsala siempre igual):

```bash
sii-catastro actualizar --carpeta D:\SII_CATASTRO
```

### 5. Ábrelo en QGIS

Arrastra el archivo `SII_CATASTRO/2026_2/sii_catastro_2026_2.gpkg` (el número es el semestre) a la ventana de QGIS
y elige las capas: `predios` (polígonos), `roles` (puntos) y `areas_homogeneas`. El archivo `INFORME.txt` de la
misma carpeta resume qué se armó.

### Después

- **Para tener los datos al día**, vuelve a ejecutar `sii-catastro actualizar` cuando quieras, por ejemplo una vez
  al mes: baja solo las comunas que el SII cambió. Si no hay nada nuevo, termina en segundos.
- **Para traer una versión nueva del programa:**
  `uv tool install --reinstall https://github.com/camiloceacarvajal/sii-catastro/archive/refs/heads/main.zip`
- **Para desinstalarlo:** `uv tool uninstall sii-catastro`, y borra la carpeta `SII_CATASTRO` si ya no la quieres.
- **Si algo falla**, el programa explica el motivo en español (por ejemplo, cuánto espacio falta). Si el mensaje
  no basta, abre un *issue* en este repositorio con lo que apareció en la terminal.

## Instalación (si ya usas Python)

```bash
uv tool install git+https://github.com/camiloceacarvajal/sii-catastro
```

(o `pipx install git+https://github.com/camiloceacarvajal/sii-catastro`; con uv, el ZIP de arriba evita necesitar
git)

## Uso

```bash
sii-catastro revisar                  # qué cambió en el SII, sin descargar nada
sii-catastro actualizar               # baja lo nuevo y rehace el GeoPackage del semestre
sii-catastro construir                # rehace el GeoPackage con los ZIP ya guardados
sii-catastro estado                   # qué hay guardado y cuándo se revisó
```

Por defecto todo queda en `~/SII_CATASTRO`. Para otra carpeta, usa `--carpeta` o copia
[`config.ejemplo.toml`](config.ejemplo.toml) a `~/.config/sii-catastro/config.toml`. Si la carpeta está en un disco
externo, indica también `montaje`: el programa no escribe nada mientras ese disco no esté conectado (con automontaje
la carpeta existe aunque el disco esté desenchufado, así que se revisa el sistema de archivos real).

```
SII_CATASTRO/
├── manifiesto.json                       fecha, tamaño y sha256 de cada ZIP bajado
└── 2026_2/
    ├── zip/                              los 345 ZIP originales, tal como los publica el SII
    ├── zip_anteriores/                   versiones que el SII corrigió dentro del mismo semestre
    ├── sii_catastro_2026_2.gpkg          el GeoPackage nacional
    └── INFORME.txt                       totales y comunas con problemas
```

### Actualización automática (Linux)

```bash
cp systemd/sii-catastro.* ~/.config/systemd/user/
systemctl --user enable --now sii-catastro.timer
```

El temporizador corre cada día, pero el programa solo actúa si pasaron 30 días desde la última revisión correcta.
Si el disco no está conectado, lo intenta al día siguiente y avisa con una notificación cuando lleva dos semanas
de atraso. Un semestre nuevo queda en su propia carpeta y no borra el anterior.

Antes de reemplazar nada, el programa:

- lee la lista de comunas del propio sitio del SII y se detiene si cambió de forma o trae muy pocas;
- compara fecha y tamaño de cada ZIP con una consulta `HEAD`, sin descargarlo;
- se detiene si más de un 20 % de las comunas que estaban dejan de responder (sitio caído o mudado);
- descarga a una carpeta de entrada y comprueba el CRC y el contenido de cada ZIP;
- arma el GeoPackage aparte, lo verifica y recién entonces reemplaza el anterior.

## Qué hay en el GeoPackage

| Capa | Geometría | Contenido |
|---|---|---|
| `roles` | punto, EPSG:4326 | un punto por rol: dirección, destino, avalúo total, rol del bien común, número de partes |
| `predios` | multipolígono, EPSG:32719 | un polígono por rol con sus partes unidas; en los bienes comunes, cuántas unidades cuelgan de él y la suma de sus avalúos; superficie calculada |
| `areas_homogeneas` | multipolígono, EPSG:32719 | áreas homogéneas de los reavalúos no agrícola 2022 y de sitios no edificados 2025, con su valor unitario |
| `resumen_comunas` | sin geometría | por comuna: filas originales, roles, reparaciones, fecha y sha256 del ZIP del SII |

`rol_id` es `COMUNA-MANZANA-PREDIO` y sirve para unir `roles` y `predios`. Las tres capas tienen índice espacial.

## Lo que hay que saber de estos datos

Lo encontrado al revisar el semestre 2026-2 completo:

- **Una fila no es un rol.** Un predio con varias partes viene en varias filas, cada una con el avalúo completo
  repetido: 9.368.868 filas de puntos corresponden a 8.916.640 roles. Sumar la columna de avalúo de los archivos
  originales da 1,38 veces el total real (195 veces en Diego de Almagro, 34 en Natales). Aquí cada rol se cuenta
  una vez.
- **Destino `K` = bien común.** 36.475 polígonos (pasajes, áreas verdes y terrenos de condominios) solo existen en
  la capa de polígonos. Los departamentos y casas de ese condominio vienen como puntos, cada uno con
  `COMUNA_BC`/`MANZANA_BC`/`PREDIO_BC` apuntando a ese bien común. `K` no está en la tabla de destinos publicada por el SII.
- **Dos sistemas de coordenadas más.** Isla de Pascua viene en UTM 12S (EPSG:32712) y Juan Fernández en UTM 17S
  (EPSG:32717). La superficie se calcula en su zona y después se llevan a 19S para que todo quede en una capa.
- **`sup_m2` es calculada, no oficial.** El área medida en UTM 19S sale un 0,08 % más chica sobre el meridiano −69°
  (Calama) y hasta un 0,4 % más grande en el oeste de Magallanes. `sup_m2` corrige ese factor de escala y coincide
  con el área elipsoidal de QGIS dentro de un 0,03 %.
- **Geometrías inválidas.** 1.646 predios tenían polígonos inválidos (moños, anillos cruzados) y se repararon;
  quedan marcados en `reparada`. 17 polígonos no tenían superficie y se descartan; 63 áreas homogéneas venían sin
  geometría.
- **`COMUNA` es el código del SII**, no el del INE.
- **Los Andes y Nogales** (Región de Valparaíso) no estaban publicadas en 2026-2: el SII responde 404.
- **Lo que no trae:** avalúo exento, contribuciones, superficies y construcciones oficiales. Eso está en el
  «Detalle Catastral y Rol de cobro» del SII, que pide RUT y clave.

## Rendimiento

Armar el GeoPackage nacional desde los 345 ZIP, en un notebook con AMD Ryzen 5 4600H (6 núcleos), leyendo los ZIP
desde un disco USB y escribiendo en el SSD. Temperatura del procesador (sensor `k10temp`, una lectura por segundo),
partiendo del equipo en reposo:

| | Versión anterior (GDAL, 2 procesos) | Esta versión |
|---|---|---|
| Tiempo | 315 s | **169 s** |
| CPU usada | 401 s | **192 s** |
| Temperatura promedio / máxima | 64 / 76 °C | 62 / 73 °C |
| Segundos sobre 70 °C | 27 | 10 |
| Memoria máxima | 0,9 GB | 2,9 GB |
| Tamaño del GeoPackage | 4,43 GB | 4,11 GB |
| Necesita GDAL instalado | sí | no |

El resultado es el mismo: comparado fila por fila con la versión anterior, los 8.916.640 roles son idénticos byte
a byte, y los 5.748.365 predios tienen los mismos atributos. En 117 predios de varias partes la unión deja la
geometría con otro orden de vértices, con diferencias de menos de 0,001 m².

Qué cambió:

- **Un error de algoritmo.** Natales tardaba 24 s por un solo rol de 2.098 partes: cada punto se probaba contra
  polígonos sin preparar. Con geometrías preparadas, `contains_xy` en bloque y la unión por grupos que no se tocan
  (`disjoint_subset_union_all`), ahora tarda 1,3 s.
- **Geometrías en bloque.** Shapely 2 revisa, repara y mide arreglos completos dentro de GEOS, en vez de un bucle de
  Python que pedía cada elemento a GDAL.
- **Sin rehacer lo que ya está bien.** Casi todos los predios tienen una sola parte válida: su geometría se copia tal
  cual, con SQL, sin decodificarla.
- **Nada al disco.** Los GeoPackage del SII se descomprimen en memoria (ISA-L) y SQLite los abre ahí
  (`Connection.deserialize`).
- **Índice espacial empaquetado.** El R-tree se escribe ya ordenado (STR) en vez de insertar 14,7 millones de
  cajas una por una. Se verifica con 2.000 búsquedas al azar por capa: `rtreecheck()` revisaba todo, pero tomaba 92 s.
- **Un hilo de trabajo.** GEOS y SQLite sueltan el GIL, así que un hilo prepara la comuna siguiente mientras el
  principal escribe la actual: un poco más de un núcleo en total. Con `--hilos 2` o más se preparan varias comunas a
  la vez; el valor por defecto (1) prioriza un equipo frío y silencioso.

La temperatura máxima apenas baja: la marca el procesador al subir un núcleo a su frecuencia más alta, y eso ocurre
con cualquier programa que ocupe un núcleo completo. Lo que baja a la mitad es el trabajo (192 s de CPU contra 401)
y el rato que el ventilador pasa acelerado.

**¿Rust, C++ o Python 3.16?** Después de estos cambios, casi todo el tiempo se va dentro de SQLite y GEOS, que ya
son C y C++. Reescribir el resto en Rust ahorraría poco y obligaría a enlazar GEOS a mano. Python 3.16 todavía está
en versión alfa (la final está prevista para octubre de 2027, [PEP 826](https://peps.python.org/pep-0826/)). Sí vale
usar una versión reciente: con Python 3.14 este motor gasta un 11 % menos de CPU que con 3.12 (12,7 s contra 14,3 s
en ocho comunas de prueba).

## Pruebas

```bash
uv run --group dev pytest
```

Las pruebas arman comunas inventadas con los mismos casos difíciles del SII (roles de varias partes, polígonos
inválidos, bienes comunes, una isla en otra zona UTM, áreas homogéneas sin geometría) y un SII falso local, sin red:
primera descarga, corrección de una comuna dentro del semestre, semestre nuevo, ZIP dañado, sitio caído,
temporizador que aún no toca y disco desconectado.

## Fuente y licencia

Los datos son del SII: cita «www.sii.cl, Cartografía Digital SII Mapas». Son **referenciales**: según el propio SII
no acreditan límites comunales ni deslindes de predios o manzanas. El SII no publica una licencia abierta para esta
cartografía, por eso este repositorio no incluye datos, solo el programa que los baja del sitio oficial.

El código es software libre bajo licencia [MIT](LICENSE).
