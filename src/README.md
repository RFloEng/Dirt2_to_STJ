# Dirt2 Stage Importer 0.18.5 (versión de prueba)

Convierte etapas de **DiRT Rally 2.0** a dos formatos:
- **Blender**: una escena editable, con las texturas propias de DR2.
- **STJ**: una pista en el formato STJ (OpenUSD + el documento STJ), escrita desde la escena de Blender con tus cambios.

Todo funciona en tu PC a partir de tu instalación de DR2, que solo se lee y nunca se modifica. No compartas los archivos
que salen de DR2: son contenido de Codemasters.

Para leer los archivos de DR2 se usa `dr2-extract`, del proyecto
[acr-extrastages](https://github.com/cherrymcgerry/acr-extrastages), con un parche propio (ver *Créditos*).

## Requisitos

- Windows 10/11 de 64 bits
- DiRT Rally 2.0 instalado (Steam, EA o Epic)
- Blender 4.2 o más nuevo (probado con 5.2), **o** Python 3.10+ con `numpy`, `usd-core` y `pillow` para exportar el STJ sin Blender
  (el `.blend` editable sí necesita Blender)
- Unos 2-5 GB libres por etapa extraída

No hace falta instalar nada más: `dr2-extract` va incluido en `tools\dr2-extract`.

## Uso

1. Descomprime en una carpeta local normal, por ejemplo `C:\Dirt2-Stage-Importer`.
   - Evita carpetas muy profundas: Windows tiene un límite de 260 caracteres por ruta.
   - Evita carpetas sincronizadas (Synology Drive, OneDrive, Dropbox...): la sincronización bloquea los archivos y
     subiría varios GB por etapa. La herramienta avisa si arranca desde una.
2. Doble clic en **`Start Dirt2 Stage Importer.cmd`**.
3. **1. Folders**:
   - *DiRT Rally 2.0*: la carpeta que contiene `dirtrally2.exe`. Al lado tiene que poner **OK**.
   - *Blender*: se detecta solo.
   - *Install add-on*: opcional. Instala el add-on en Blender para tenerlo siempre disponible. También quita el add-on
     antiguo "ACR Stage Tools".
4. **2. DiRT Rally 2.0 stage -> Blender**:
   - *Load stage list*: lee todas las etapas de tu DR2. La primera vez tarda un minuto.
   - Elige una etapa y pulsa *Extract selected*. Con *Open in Blender when done* marcado, al terminar se abre Blender
     con `work\blend\<etapa>.blend`.
   - *Open in Blender*, o doble clic en la lista: vuelve a crear el `.blend` de una etapa ya extraída y lo abre.
5. En Blender: **N → pestaña DR2**, y **Z → Material Preview** para ver las texturas.
6. Para la pista STJ: *Export STJ* (desde el `.blend`, con tus cambios), *STJ from DR2* (directo desde la etapa extraída, Blender
   sin ventana) o *STJ from DR2, no Blender (Python)* (sin Blender; ver 0.18.0). Los tres escriben `work\stj\<etapa>\`.

## Qué hay en la escena

| Colección / objeto | Contenido | Notas |
|---|---|---|
| `DR2_Terrain` | el suelo visible de DR2 junto a la ruta | con el shader de terreno de DR2 (ver abajo) |
| `DR2_RoadDecals` | marcas de rodadas sobre la carretera | transparentes, 2 cm por encima |
| `DR2_Vista` | paisaje lejano (~10 km) | |
| `DR2_Objects` | árboles, vallas, casas, señales | duplicados enlazados; propiedad `dr2_collider` = forma de colisión de DR2 |
| `DR2_Objects` → `DR2_Trees` | el bosque: eucaliptos, arbustos... de `trees.bin` | miles de copias; se ocultan juntas con el ojo |
| `DR2_Objects` → `DR2_Ornaments` | vallas de alambre, postes, coches aparcados, carpas... de `ornaments.bin` | |
| `DR2_Grass` | la hierba y las matas (`grass.grs`) | una nube de puntos con un modificador de geometry nodes que pone una tarjeta de hierba en cada punto; *Density* en el modificador (1 = la separación de DR2, hasta 4) |
| `DR2_Grass` → `DR2_GrassCards` | las tarjetas de hierba, una por variante | excluida de la capa de vista: solo se usa como molde |
| `DR2_Collision` | el suelo físico de DR2 | oculto (icono del ojo para verlo); un material por código de superficie, con propiedad `dr2_surface` (la clase `mechanics` de DR2) |
| `DR2_Route` | la ruta (curva por las puertas de DR2) | radio del punto = ancho de carretera / `dr2_road_width` |
| `DR2_Start`, `DR2_Finish`, `DR2_Split.*`, `DR2_Stop` | marcas de cronometraje | |
| `DR2_Debug` | líneas de las puertas y notas del copiloto | no se renderiza |

### Los datos de DR2 en las mallas

Las mallas visibles (terreno, vista, rodadas, objetos) llegan a Blender **tal como las guarda DR2**. `dr2-extract`
escribe `render\<tipo>.dr2mesh.json` + `.bin` con todos los datos de cada vértice, y el add-on los carga directamente,
sin pasar por glTF. Cada dato queda como atributo de la malla (Object Data → Attributes), con el nombre de DR2:

| Atributo | Qué es |
|---|---|
| `Color0` | el color de vértice de DR2, en bytes 0..255 en el orden A R G B. En el terreno, R G B son las 3 capas de textura (`capa × 8 + 3`) |
| `ST0`, `ST1`... | las coordenadas de DR2 (x, y, z, w). En el terreno, ST0 = atlas + UV de la carretera, ST1 = UV métrica + pesos de las capas |
| `ST2`... | otros datos empaquetados (bytes 0..255) |
| `Normal0`, `Tangent0` | normales y tangentes |

Además el add-on crea lo que usan los materiales: las UV maps `UVMap`, `UVMap.001`... (sacadas de los ST), el color
`Color` y las normales de DR2. Los shaders se pueden montar con nodos *Attribute* leyendo esos nombres.

Mientras el formato es nuevo, la ventana extrae también el `.glb` de siempre: si un `.dr2mesh` fallara al cargar, el
add-on usa el `.glb` y lo apunta en el log.

### Los materiales de los objetos

Además del color, cada objeto lleva los otros mapas que DR2 le da:

| Mapa de DR2 | En Blender | En el USD (UsdPreviewSurface) |
|---|---|---|
| `TNormalMap` (y `TlargeNormalMap` de la vista) | nodo *Normal Map* | `normal` |
| `TSpecularMap` | *Specular IOR Level* | `specularColor` (flujo especular) |
| `TEmissiveMap` | *Emission Color* (intensidad 1) | `emissiveColor` |
| `TOcclusionMap` | nodo `dr2_occlusion` sin conectar (Principled no tiene entrada de oclusión) | `occlusion` |

- DR2 guarda los normal maps de tres formas (RGB, DXT5nm con la X en el alfa, y dos canales). Los dos últimos se
  convierten una vez a RGB en `work\ir\<etapa>\textures\normal_rgb\`.
- DR2 es un motor Direct3D: el verde de sus normal maps apunta hacia abajo, y se invierte al leerlos. Si los relieves
  se ven hundidos en vez de salientes, avísame: se cambia con una constante (`DR2_NORMAL_GREEN_DOWN`).
- Las hojas, banderas y objetos de dos caras (`foliage`, `billboard`, `flag`, `2sided`) se marcan con `dr2_two_sided`
  y salen en el USD como `doubleSided`, para que se vean por los dos lados también fuera de Blender.
- **Hojas.** DR2 recorta las hojas con un corte duro del alfa (alpha test). Blender mezclaba ese alfa como
  transparencia parcial y los árboles se veían casi transparentes. Ahora el alfa se corta (nodo `dr2_alpha_cut`) en un
  umbral medido en cada textura (método de Otsu, entre 0.15 y 0.6). El log de importación dice el umbral de cada
  material, y en el USD es su `opacityThreshold`.
- Las tarjetas que DR2 solo dibuja de lejos o para la sombra (`foliage_billboard`, `foliage_billboard_shadow`) y los
  destellos (`billboard_glow`) se ocultan, en Blender y en el USD (opacidad 0).
- Las rodadas (`DR2_RoadDecals`) usan la transparencia de la textura por la del vértice. En el USD eso va en MaterialX;
  UsdPreviewSurface solo puede usar la de la textura.

### El suelo

DR2 mezcla en el terreno 3 de sus 17 texturas por triángulo. Las capas y sus pesos van en los vértices (como un
splatmap), y encima aplica un mapa de color y un lightmap. El importador lo reproduce con un grupo de nodos,
`DR2 terrain <material>`. La explicación completa está en `docs\TEXTURAS_TERRENO_DR2.md`.

- Funciona en las localizaciones con el shader `terrain_array`: Nueva Zelanda, Polonia, Escocia y Argentina.
- El resto (Australia y la mayoría) usan shaders de 2 capas: `terrain_road`, `terrain_wsm_blend_nm` y
  `terrain_wsm_edge_nm`. El importador pone el grupo `DR2 terrain <material>` con las dos texturas de DR2, la máscara de
  mezcla, el colour map y el lightmap. Es una **primera aproximación**: DR2 no publica sus shaders y las fórmulas se
  están ajustando. El grupo tiene dos controles, *Colour map* y *Lightmap* (0..1), para la intensidad de cada mapa, y
  *Wetness* (0..1, empieza en 0), que oscurece el suelo donde el mapa de humedad de DR2 (`TWetMask`) dice que se
  acumula agua. La tercera capa de estos shaders (`TDiffuseSpecMap3` + `TBlendMap3`) son las marcas de frenada: todavía
  no se usa.
- Las capas del suelo llevan sus **normal maps** (`TNormal` en `terrain_array`, `TNormalMap1/2` en los de 2 capas),
  mezclados igual que los colores. En `terrain_array` se aplican con un marco desde arriba: exacto en las capas
  proyectadas en el mundo y aproximado en las de la carretera.
- `DR2_TerrainLOD` (oculta; se ve con el icono del ojo) es el terreno de baja resolución de DR2 con **sus colores
  prehorneados**: es la referencia de cómo se ve el suelo en el juego.
- Las manchas oscuras bajo árboles y casas son las sombras de contacto de DR2 (`contactao`).
- Panel DR2 → *Ground*: *Live shader* / *Baked tiles*. Los baked tiles son imágenes pre-renderizadas por dr2-extract
  (`stage-ir --bake-ground`, solo desde la línea de comandos).

## STJ

**STJ** (Standard Track JSON, [github.com/RFloEng/STJ-Standard-Track-Json](https://github.com/RFloEng/STJ-Standard-Track-Json);
las pistas declaran la versión 0.3) describe una pista como **un stage OpenUSD** con el documento STJ dentro
de la capa raíz (`customLayerData["stj"]`). En Blender: pestaña **DR2 → STJ track → Export STJ**. En la ventana: elige
la etapa y pulsa **Export STJ**, que usa `work\blend\<etapa>.blend` (guarda antes tus cambios en Blender). Se escribe
en `work\stj\<etapa>\`:

| Archivo | Qué es |
|---|---|
| `<etapa>.usda` | la capa raíz: el documento STJ y las dos capas de abajo como sublayers. Es el archivo de la pista |
| `<etapa>_geometry.usdc` | lo visual: terreno, vista, rodadas, objetos (un `PointInstancer` por prototipo) y materiales |
| `<etapa>_collision.usdc` | el suelo físico de DR2, un `GeomSubset` por código de superficie, con `UsdPhysics` |
| `<etapa>.usdz` | la pista entera en **un solo archivo** (opción *Single .usdz*, activada por defecto; necesita texturas PNG) |
| `<etapa>.stj.json` | una copia legible del documento (STJ dice que es una vista, no un formato de entrega) |
| `textures\` | las texturas (PNG o DDS) |

Dentro de `<etapa>_geometry.usdc`, las mallas llevan **todos los datos de DR2 como primvars** (`Color0`, `ST0`,
`ST1`, `dr2_layers`…), las UV (`st`, `UVMap_001`…) y un `GeomSubset` por material. **Cada material va en dos versiones, y la
principal es MaterialX** (desde 0.17.0; antes solo el suelo y los decals tenían MaterialX):
- **MaterialX** (`standard_surface`, en `outputs:mtlx:surface`) en **todos** los materiales. Es el que conserva la información de
  DR2: el normal map (`normalmap`, verde ya invertido), el mapa de specular de DR2 como peso de specular (0,5 = 4 %), la emisión,
  el recorte de hojas con su umbral, la opacidad de las sombras de contacto, la **mezcla real de capas de DR2** del suelo (lee los
  primvars de la malla) y la transparencia por vértice de los decals. Los controles del suelo (*Colour map*, *Lightmap*,
  *Wetness*) son entradas del propio material (`inputs:colour_map`, `inputs:lightmap`, `inputs:wetness`). El mapa de oclusión
  queda en la red como nodo muestreado (`x_dr2:role` = occlusion): `standard_surface` no tiene entrada de oclusión y multiplicarlo
  en el color cambiaría el albedo.
- **UsdPreviewSurface** (`outputs:surface`), de reserva para los programas sin MaterialX (con el suelo horneado solo si activas
  *Bake ground*). Es también lo que exige el perfil de materiales de STJ.

Opciones en el panel (las usa también el botón de la ventana): *Textures* PNG o DDS (las de DR2 tal cual; el `.usdz`
necesita PNG), *MaterialX materials*, *Bake ground* y su tamaño, *Single .usdz*.

Qué lleva el documento:
- **`_metadata`**: convertido de DiRT Rally 2.0, licencia `NOASSERTION` (desde la 0.16.5, en la fase de pruebas, sin `redistributable: false` ni aviso de no compartir; `STJ_MARK_NOT_REDISTRIBUTABLE = True` en `dr2_stage_importer.py` lo devuelve; la especificación de STJ lo pide para cualquier archivo que salga de tu equipo), la cadena de conversión con lo que se
  pierde y el `.blend` de origen (`authoring_source`).
- **`reference`**: la línea de referencia, con las puertas de DR2 y sus distancias como `chainage`, y los anchos por puerta.
- **`timing`**: salida, parciales y meta por su distancia en DR2; el stop proyectado sobre la línea.
- **`race.pacenotes`**: las notas del copiloto de DR2 (curvas 1-6, square, hairpin, finish, `dont_cut`). `s` es donde
  el copiloto canta la nota; la curva suele venir 50-150 m después.
- **`surfaces`**: una superficie por código de DR2 (`class` gravel, grass, asphalt...), enlazada a su material de colisión.
  Sin valores de agarre: DR2 solo guarda los códigos.
- **`ground`**: el suelo por capas de STJ. `terrain_array` va exacto: las 17 capas con su escala y proyección, los
  índices por cara (`stj_ground_layers_0/1/2`), los pesos (`stj_ground_weights`), la mezcla por altura, el colour map y
  el lightmap como macro. Los shaders de 2 capas van como mezcla lineal, con los datos originales en `x_dr2` (la
  máscara de mezcla y el mapa de humedad). Cada capa lleva su normal map (`normal`, en RGB; `x_dr2.normal_green:
  "down"` dice que el verde apunta hacia abajo, porque STJ aún no define el convenio).
- **`scenery`**: un prototipo por objeto, con su colisión de DR2, y sus instancias en el `PointInstancer`. La clase de
  STJ (`tree`, `bush`, `rock`, `barrier`, `tyre_wall`, `fence`, `building`, `sign`, `pole`, `spectators`, `prop`) sale
  primero de la clase física de DR2 (`shape_class`: `sSolidTreeLeafy`, `sSoftVegetation`, `sHaybail`, `sArmco`...) y
  después del nombre. También van `breakable`, la especie de los árboles (`Eucalyptus`...) y, en `x_dr2`, la clase y el
  material de DR2. Los coches aparcados y las carpas quedan como `prop`, porque STJ no tiene clase para ellos.
- **Bosque y adornos.** Además de los objetos de `objects.ens`, DR2 coloca por la ruta miles de árboles y arbustos
  (`trees.bin`) y adornos (`ornaments.bin`: vallas de alambre, postes, casas, coches aparcados, carpas). Desde la 0.15
  `dr2-extract` los lee y los pone en `DR2_Trees` y `DR2_Ornaments`, con la colisión de su plantilla si la tienen.
  Cada objeto lleva `dr2_source` (`objects.ens`, `trees.bin` u `ornaments.bin`). Los que repiten un objeto de
  `objects.ens` en el mismo sitio no se duplican, y los bloques de bosque lejano (`axed_trees_*`) se saltan.
  Desde la 0.16 también se buscan los modelos de los adornos que no tienen plantilla (`<nombre> Root` en
  `route_objects.pssg` u `objects.pssg`); en la 0.15 faltaban 291 de ellos (neumáticos, carpas, coches de la asistencia).
- **Hojas planas y suelo sin detalle en Material Preview / Rendered (arreglado en la 0.16.3).** Las mallas que lee
  `dr2-extract` (`*.dr2mesh`) tenían su mapa UV como *activo* (lo que enseña la vista Solid) pero no como *activo para
  render*, que es el que usan EEVEE y Cycles cuando un nodo de textura no tiene entrada UV. Sin él leían un solo píxel de
  la textura para toda la cara: hojas como rectángulos grises o azulados, suelo sin detalle y sombras de contacto como
  cuadrados opacos. En Solid + Color: Texture se veía bien porque ahí se usa el mapa activo. Ahora el importador marca
  el primer mapa UV como el de render.
- **Iluminación (0.18.5).** Se leen `lighting_*_00.xml`, `weather.xml` y `basewind2.xml` de la localización (el lanzador los extrae y los convierte
  a `.text.xml` en `<etapa>\dr2_extra`). El sol (iluminancia, color, dirección fija) de `midday_dry` va a `environment.lighting.sun`; el resto
  (niebla, variantes, clima, viento) queda sin traducir en `environment.x_dr2`. La convención del azimut no está verificada con un render.
- **Calcomanías (0.18.5).** Las calcomanías de la carretera (marcas de neumáticos, suciedad, pintura) van en su propia capa
  `<etapa>_decals.usdc` y en una malla de STJ con el rol `decal`; así el validador ya no las trata como recortes sin umbral.
- **Sonido ambiente (0.18.5).** Se lee `audio_markup.xml` de la localización (el lanzador lo extrae y lo convierte) y se escriben como
  `audio.emitters` (sin muestras: el evento de Wwise va en `x_dr2.event`) los sonidos de línea (arroyos, ríos) y de punto a menos de 800 m de la
  etapa. Las cajas de ambiente global se guardan en `audio.x_dr2`.
- **Línea de carrera (0.18.5).** Se lee `route_N/ai_track.xml` (el lanzador lo extrae y lo convierte) y se escribe la línea óptima de la IA como
  `STJ::line::ai_optimal` y `race.racing_lines` (sin velocidades; solo el tramo que sigue la carretera de la etapa).
- **Parrilla de salida (0.18.5).** Se lee `route_N/grids.pssg` (el lanzador lo extrae a `<etapa>\dr2_extra`) y se escriben los 3 puestos de
  salida como `STJ::grid::1..3` / `STJ::spawn::stage_start` y como `race.grid` / `race.spawns` del documento STJ. Probado en Gales y Suecia.
- **Perfil Blender de STJ (0.18.5).** La escena de Blender sigue ahora `spec/STJ_Blender_Profile.md`: propiedad `stj_blender_profile`, texto
  `track.stj.json`, curva `STJ::reference::centerline`, líneas `STJ::timing::*` y colecciones `STJ::mesh::visual/collision` (las `DR2_*` se
  conservan dentro). Los primvars del terreno se llaman ahora `stj_surf_layers_0/1/2` y `stj_surf_weights`. Probado con España: el chequeo del
  perfil da 0 errores y el importador estándar de STJ lee el resultado.
- **Escocia (0.18.5).** Otras 9 etapas (Alemania, Grecia, Polonia, Argentina, España/Ribadelles, Suecia, Escocia, Gales, EE. UU.) se
  convirtieron a STJ y a `.blend`: 8 sin errores del validador. Escocia daba 1 error: la mezcla del terreno de DR2 apunta a la capa de
  detalle 22 en 8 caras, pero la textura tiene 22 capas (0–21); la GPU usaría la última. Ahora se recorta al último índice existente
  (`dr2_slice_limit`). Escocia: 0 errores tras el arreglo (probado desde el código fuente, aún sin paquete 0.18.5).
- **Más etapas (0.18.4).** Probadas con Montecarlo, Nueva Zelanda, Australia y Finlandia (ruta sin Blender + validador de STJ). Dos
  errores de STJ arreglados: (1) Nueva Zelanda: más de la mitad de sus vértices de terreno traen pesos (1, 1); el validador exige
  `wa + wb ≤ 1`. El sombreador de DR2 los trata como 1 : 1 : 0, así que ahora se normalizan a (0,5, 0,5). (2) Australia: un identificador
  de capa con escala 0,5 salía como `..._x0.5` (el punto no está permitido); ahora `..._x0p5`. Resultado: 0 errores en las cuatro
  etapas (quedan solo avisos conocidos).
- **España con objetos, las dos rutas (0.18.3).** Probado con España completa (46 340 objetos): la ruta sin Blender termina en
  3 min y la de Blender también (182 s). Tres arreglos: (1) Blender se cerraba al exportar USD (`EXCEPTION_ACCESS_VIOLATION` en
  `Collection.all_objects`): ahora se recorre una copia de la lista; el resultado es idéntico en las dos rutas (mismo `.stj.json`).
  (2) El validador de STJ daba 415 errores («material de recorte pero la malla no es `doubleSided`»): ahora toda malla con un material
  con `opacityThreshold` se escribe `doubleSided`; con eso `validate.py --strict` da 0 errores y 64 avisos (opacidad por textura sin
  umbral en materiales mezclados, `tile` de capas `_x32` en unidades de UV de carretera, paleta repetida en capas de puente, árboles
  lejanos de 170–190 m: son datos de DR2, no fallos). (3) `--debug` ya funciona en la ruta sin Blender.
- **España sin Blender (0.18.2).** Primera prueba con una etapa real grande (España, 46 340 objetos, 3,5 millones de triángulos): la
  ruta sin Blender escribió toda la geometría USD (714 MB, 2 min) y falló al leer `spn_ral_sec_*_cm.dds`. Eran DDS en formato DXGI 72
  (BC1 sRGB; 74 de las 926 texturas de la etapa, más 2 en DXGI 78): Pillow no los abre, y mi arreglo de la 0.18.0 solo cubría la
  decodificación de píxeles, no la lectura de la cabecera (el tamaño). Arreglado en los dos sitios; probado con una copia de la etapa de
  prueba cuyas texturas se pasaron a DXGI 72 (STJ idéntico al de Blender). Blender importó España sin avisos ni errores.
- **Si Blender se cierra al exportar (0.18.1).** *STJ from DR2* y *Export STJ* ya no se quedan en el error: guardan el informe de
  cierre de Blender (`%TEMP%\*.crash.txt`) en `work\stj\logs\` junto a `stj_export_live.log` (hasta dónde llegó), y *STJ from DR2*
  reintenta solo sin Blender (la ruta de Python de la 0.18.0) si hay Python con `numpy`, `usd-core` y `pillow`. Un `.stj.json` ya
  existente de una exportación anterior no cuenta como éxito (se mira la hora del archivo).
- **STJ sin Blender (0.18.0).** Botón nuevo **STJ from DR2, no Blender (Python)**: convierte la etapa extraída directamente a pista
  STJ, sin Blender y sin glTF intermedio para las mallas (solo se lee `collision.glb`, un glTF sencillo). No es otro convertidor:
  `tools\dr2_bpylite.py` es una pieza mínima que imita la API de Blender que usa el add-on (mallas, materiales con nodos, imágenes,
  colecciones), y `tools\dr2_stj.py` la instala y llama al **mismo** `import_stage` y `export_stj` de `blender\dr2_stage_importer.py`
  (que no cambia: la importación y exportación con Blender siguen igual). Por eso el resultado es el mismo. Necesita Python 3.10 o más
  nuevo con `numpy`, `usd-core` y `pillow` (`py -m pip install -r tools\requirements.txt`). Línea de comandos:
  `py tools\dr2_stj.py --ir work\ir\<etapa> --out work\stj [--no-objects] [--no-usdz] [--no-mtlx] [--textures png|dds] [--debug]`.
  Comprobado con cuatro etapas de prueba contra la ruta de Blender: el documento `.stj.json` sale **idéntico** (salvo la fecha), la
  geometría USD igual (diferencias de 1e-5), el `.usdz` de tamaño igual (±0,1 %) y las texturas PNG a ±2/255 (el decodificador de DDS
  redondea distinto); el validador STJ (`--strict`) da PASS. Lo que no hace: `--usd-bake` (hornear el suelo necesita Cycles) ni abrir
  un `.blend`. Aún no se ha probado con una etapa real grande (solo las de prueba), y 50 000 objetos se crean en 0,2 s en la pieza
  mínima. La lectura de DDS usa Pillow: BC1 a BC5 y BC7 coinciden con Blender (BC5 rellena el azul igual que Blender); BC6H no.
- **Arreglos con datos reales (0.17.2).** Nueva Zelanda no se importaba (`TypeError: unhashable type: 'list'`): el shader
  `terrain_array` de esa etapa trae una constante con lista (`SunDirection`) y el importador la usaba como clave de un diccionario;
  ahora la clave es el JSON de las constantes. La advertencia "Mean of empty slice" (sombras de contacto con texturas muy
  pequeñas) ya no sale. Si Blender se cierra de golpe (el `EXCEPTION_ACCESS_VIOLATION` de España al exportar), el registro en
  memoria se perdía: ahora cada paso se escribe al momento en `<stj>\stj_export_live.log` (exportar) y
  `<etapa>\logs\import_live.log` (importar), y la consola se vacía línea a línea. Con ese archivo se ve hasta dónde llegó.
- **STJ directo desde DR2 (0.17.1).** Botón nuevo **STJ from DR2**: exporta la pista STJ a partir de la etapa ya extraída, sin
  abrir Blender ni guardar un `.blend` (Blender corre sin ventana, monta la escena en memoria, escribe el STJ y la tira). Línea de
  comandos: `blender -b --factory-startup --python blender\dr2_stage_importer.py -- --stj <salida> --ir <carpeta de la etapa>
  [--no-objects 1]`. **Export STJ** sigue exportando desde el `.blend` (con tus ediciones). Las mallas ya no pasan por glTF:
  el extractor escribe `dr2mesh` (todas las corrientes de vértices de DR2) y solo la colisión (`collision.glb`) y el respaldo
  de los render usan glTF. Es el mismo código de exportación que desde el `.blend`, así que el resultado es el mismo; el convertidor
  sin Blender llegó en la 0.18.0.
- **MaterialX como material principal (0.17.0).** Antes solo el suelo y los decals se escribían en MaterialX; el resto de los
  materiales solo en UsdPreviewSurface, que no puede expresar bien el specular de DR2 (usa F0, no un peso), el recorte de alfa
  ni la oclusión. Ahora cada material lleva una red MaterialX (`standard_surface`): color, normal con `normalmap`, specular como
  peso, emisión, opacidad (recorte con umbral, mezcla o sombra de contacto invertida) y la oclusión como nodo. Los 26 identificadores
  de nodo que se escriben existen en el registro de MaterialX de USD con sus entradas (comprobado con Sdr; `normalmap` es
  `ND_normalmap_float` en este USD). El UsdPreviewSurface sigue como reserva. `profile_audit.py` cuenta ahora los materiales sin
  `outputs:mtlx:surface`. Probado en una etapa sintética con mapas de prueba (6 de 6 materiales con MaterialX, validador STJ
  `--strict` sin avisos), no en una etapa real ni dibujado en un visor.
- **Materiales (0.16.9).** Los decals de carretera llevan su alfa por vértice como `displayOpacity` (el primvar estándar de USD; la
  red MaterialX lo multiplica por el alfa de la textura, la vista previa usa solo el de la textura). Cada material del USD nombra
  su shader de DR2 en `customData` `x_dr2:shader`. `tools\profile_audit.py` comprueba un USD contra el perfil de materiales que
  STJ ha aceptado: `blender -b --python tools\profile_audit.py -- <pista>\<etapa>_geometry.usdc` (cuenta materiales sin
  UsdPreviewSurface, texturas sin espacio de color, recortes sin umbral y qué mapas lleva cada material).
- **Campos nativos de STJ nuevos (0.16.8).** La hierba se escribe también como reglas `scenery.scatter[]` (una por tipo de
  `ground_cover.xml`: densidad 1/separación², variantes con peso, rango de escala, semilla; el área es una malla de parches
  `/Stage/GroundCover/Patches` con una densidad por vértice y tipo). Las matas horneadas siguen como alternativa y llevan
  `x_dr2.fallback_for_scatter`. El suelo de dos capas usa la mezcla por máscara de STJ con la máscara de DR2 reescalada
  (`k = 0.75 − m/2`, suavidad `1/(2·S)`), que reproduce la fórmula de DR2 tal como la lee el importador; las capas llevan
  `albedo.alpha` (`specular`/`height`) y `TWetMask` va como mapa macro `wetness`.
- **Qué se pierde entre DR2 y STJ (0.16.7).** La medida es DR2 nativo → STJ, no Blender → STJ. Una laguna solo es aceptable si STJ
  no tiene dónde guardarlo; `docs\DR2_TO_STJ_GAPS.md` lo clasifica fichero a fichero (92 ficheros en Francia): lo que ya va a STJ, lo
  que STJ podría guardar y todavía no convertimos (puntos de reinicio, parrilla, iluminación y tiempo, altura del terreno, línea IA,
  audio, multitudes...) y lo que STJ no puede guardar (bancos de sonido Wwise, programas de shader, partículas...). Cada pista lleva
  además `dr2_source\` (stage.json, constantes de los materiales, hierba en bruto y los XML, `grids.pssg` y línea de IA de `dr2_extra`) y, en cada superficie, los números de
  DR2 (`x_dr2.dr2`: fricción, mecánica, sonido, partículas, barro). Cada instancia conserva su id de DR2 y su fichero de origen.
- **Menos pérdidas al exportar a STJ (0.16.6).** El suelo ya no se "hornea" por defecto (`--usd-bake 0`): el horneado aplana el
  suelo en imágenes de color, solo sirve a programas que no leen ni las capas de suelo de STJ ni MaterialX, y las capas, los
  pesos y la red MaterialX se escriben siempre. Las rotaciones de los objetos se escriben también en `orientationsf` (float
  completo; `orientations` en media precisión sigue para lectores antiguos). Cada material del USD lleva ahora lo que DR2 decía
  de él: `dr2:shader_group`, `dr2:constants`, `dr2:textures` y `dr2:alpha_threshold` (también como propiedades del material en
  Blender). El aviso `lost` ya no dice que se pierden las normales del suelo: van en las capas.
- **Mapas de normales en el USD (0.16.4).** DR2 guarda el verde de sus normales hacia abajo (DirectX). El USD llevaba ese cambio
  como `scale` negativo (2, -2, 2, 1), que el comprobador de USD rechaza en cada textura. Ahora se escribe una copia PNG con el
  verde invertido (`<nombre>_gl.png`) y el `scale` es el estándar (2, 2, 2, 1). Las capas del suelo de STJ siguen con su verde
  original y `x_dr2.normal_green: "down"`.
- **Sombras bajo los árboles.** Las manchas de sombra de contacto (`contactao.fx`) guardan la sombra en el canal alfa de
  su textura, no en el color; hasta la 0.16.0 salían como cuadrados negros opacos. Desde la 0.16.1 se mira qué canal
  tiene la mancha (centro distinto del borde) y se usa ése, también en el USD de STJ.
- **La hierba.** DR2 la genera en el juego cerca de la cámara. `grass.grs` guarda dónde crece: trozos de malla pegados
  al suelo, y cada triángulo lleva uno de los 11 tipos de `ground_cover.xml` (separación, variantes, tamaños, pesos).
  `ground_cover.pssg` tiene una tarjeta por variante. Desde la 0.16 `dr2-extract` lee todo eso, se queda con lo que cae
  en el pasillo de la ruta y reparte matas: de media una cada *separación*² m², la variante según su peso, con tamaño y
  giro al azar (siempre el mismo reparto). No imita el ruido ni la desviación de DR2. En Blender quedan en `DR2_Grass`;
  en STJ, un prototipo `grass_<variante>` por tarjeta (`class: grass`, sin colisión) con su `PointInstancer`, con las
  matas que muestra el modificador.

Comprobado con el validador oficial de STJ (`tools/validate.py --strict`: 0 errores, 0 avisos). El suelo exportado,
horneado con `tools/ground_bake.py` de STJ, da los colores de DR2.

El `.usdz` lo escribe el propio exportador, con las reglas del formato: la capa raíz primero, sin comprimir y alineado
a 64 bytes. El `.blend` de `authoring_source` no va dentro, como permite la especificación. La herramienta
`stj_usd.py package` de STJ todavía falla con estas pistas porque intenta meter ese `.blend`.

Línea de comandos:
```
blender -b work\blend\<etapa>.blend --python blender\dr2_stage_importer.py -- --stj work\stj [--usd-textures png|dds] [--usd-mtlx 0|1] [--usd-bake 0|1] [--usd-bake-px 2048] [--stj-usdz 0|1]
```

## Si algo sale mal: *Collect diagnostics*

Elige la etapa en la lista y pulsa **Collect diagnostics**. Se crea `diagnostics\<etapa>_<fecha>.zip` con:

- los materiales de la etapa (qué shaders de DR2 usa y con qué texturas)
- los logs
- la lista de texturas con su formato
- un volcado de los shaders y datos de vértice del terreno de DR2 (`dr2-extract terrain-info`)
- `vegetation\`: la sonda de la hierba (`dr2-extract vegetation-probe`). Lleva la lista de archivos de la localización
  y de la ruta, una copia de los archivos de vegetación pequeños (`trees.bin`, `ornaments.bin`, `crowd_*.bin`, sus
  XML; como mucho 16 MB cada uno y 64 MB en total; de los mayores, como `grass.grs`, el principio y el final), la
  biblioteca de plantillas (`route_objecttypes.pssg`) y la estructura de los `.pssg` de vegetación, de
  `route_objects.pssg`, `objects.pssg` y `route_patchup_ot.pssg` con los nombres de sus nodos, sin texturas ni mallas

No lleva texturas ni mallas de DR2. Sin la sonda son unos pocos MB; con ella, según la localización, puede llegar a
unas decenas de MB. Mándame ese zip. Además, cada ejecución escribe logs detallados:

- `logs\gui_<fecha>.log`: cada comando, su salida completa y su código de salida (*Open log file* abajo a la derecha)
- `work\ir\<etapa>\logs\import_<hora>.log`: la importación en Blender, paso a paso

## Carpetas

```
Start Dirt2 Stage Importer.cmd   la ventana (PowerShell + WinForms)
Dirt2_Stage_Importer.ps1
blender\dr2_stage_importer.py    add-on de Blender (Edit > Preferences > Add-ons > Install, o "Install add-on")
tools\dr2-extract\               lector de DR2 (acr-extrastages + parche, .NET 10 autocontenido)
config\surface-map.toml          clasificación de los códigos de superficie de DR2
docs\                            documentación
work\                            se crea al usarlo: dr2\cache, ir\<etapa>, blend\<etapa>.blend, stj\<etapa>
logs\, diagnostics\              logs de la ventana y zips de diagnóstico
```

## Línea de comandos (lo mismo que hace la ventana)

```
tools\dr2-extract\dr2-extract.exe catalog --meta-only --dr2 "<DR2>" --cache work\dr2\cache --surface-map config\surface-map.toml --out work\dr2\catalog
tools\dr2-extract\dr2-extract.exe stage-ir <stage_id> --render --mesh-format both --dr2 "<DR2>" --cache work\dr2\cache --surface-map config\surface-map.toml --out work\ir
tools\dr2-extract\dr2-extract.exe stage-textures <stage_id> --ir work\ir --dr2 "<DR2>" --cache work\dr2\cache
blender -b --factory-startup --python blender\dr2_stage_importer.py -- --import work\ir\<stage_id> --save work\blend\<stage_id>.blend
```

## Créditos y licencias

- `dr2-extract` y `config\surface-map.toml`: acr-extrastages, MIT o Apache-2.0 (`licenses\acr-extrastages-*`).
  Modificado con `licenses\dr2-extract-dr2stageimporter.patch`, que añade el volcado `dr2mesh` (`--mesh-format`),
  los pesos de las capas del terreno en el glTF y los parámetros de los shaders.
- NefsLib (ego.nefsedit, con el parche de acr-extrastages) y EgoEngineLibrary (Ego-Engine-Modding): MIT (`licenses\`)
- Runtime de .NET: MIT (`licenses\dotnet-*`)
- Add-on de Blender y ventana: Apache-2.0 (`licenses\Dirt2-to-STJ-*`)
- Sin relación con Codemasters, EA ni la Blender Foundation
