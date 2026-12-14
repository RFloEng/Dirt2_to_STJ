# Cómo texturiza DiRT Rally 2.0 el terreno

Este documento explica cómo pinta DR2 el suelo de sus etapas, por qué Blender lo veía rosa y azul, cómo lo reproduce
el Dirt2 Stage Importer y en qué se parece a lo que hacen otros juegos.

Fuente: el análisis del formato que hizo el proyecto
[acr-extrastages](https://github.com/cherrymcgerry/acr-extrastages) (`docs/dr2-formats.md`, §5.1), y su "bake" del suelo
(`TerrainBake.cs`). Algunas partes están verificadas con datos y otras deducidas a ojo. Se indica en cada caso.

---

## 1. La idea general: mezclar texturas pequeñas que se repiten

Una etapa mide kilómetros. Si el suelo fuera una sola imagen, haría falta una resolución enorme para que se viera
nítido a la altura del coche. Por eso casi todos los juegos hacen lo mismo:

1. Tienen **unas pocas texturas de detalle** que se repiten (grava, hierba, tierra, roca...). Cada una cubre unos metros
   y se ve nítida de cerca.
2. Guardan **dónde va cada una** y en qué proporción. Esto es lo que se suele llamar *splatmap*.
3. Las **mezclan** en el shader, píxel a píxel.
4. Encima aplican un **mapa de color grande** y de baja resolución, para que la repetición no se note y el paisaje
   tenga variación (zonas más secas, más verdes, más oscuras...).

DR2 hace exactamente esto. La diferencia está en el paso 2, que se explica en el apartado 2.4.

---

## 2. El shader del terreno de DR2 (`terrain_array.fx`)

### 2.1 Las texturas que usa

| Textura | Qué es | Formato típico |
|---|---|---|
| `TDiffuse` | **Las texturas de detalle**: un *texture array* de **17 capas** (grava, hierba, roca...). El RGB es el color y el alfa parece ser la **altura** de la textura (deducido) | DXT5 sRGB, 2048×2048 × 17 |
| `TNormal` | Los normal maps de esas 17 capas | |
| `TColourMap` | **Mapa de color** de la sección: tinte de gran escala | DXT1, 1024×1024 |
| `TAmbientOcclusion` | Lightmap (sombreado precalculado) | DXT5, 512×512 |
| `TGlobalNormal`, `TSkidMap*`, `TWetMask` | Normal global, marcas de frenada dinámicas, humedad | (no se reproducen) |

Un *texture array* es una pila de texturas del mismo tamaño a la que el shader accede por número (capa 0, 1, 2...).

### 2.2 El "splatmap" de DR2 está en los vértices, no en una imagen

Cada vértice del terreno lleva datos extra. Están verificados en los 2,9 millones de triángulos de New Zealand 01:

- **Qué 3 capas usa el triángulo:** van en el color del vértice. Los bytes R, G y B valen `capa × 8 + 3`. Las 3 capas
  son las mismas en los 3 vértices del triángulo, así que **cada triángulo mezcla como máximo 3 de las 17 capas**.
- **Cuánto de cada una:** va en un segundo canal de coordenadas (ST1.zw). Cada vértice "elige" una capa:
  - `(1, 0)` → capa a
  - `(0, 1)` → capa b
  - `(0, 0)` → capa c

  Al interpolarse dentro del triángulo, salen los pesos `wa = z`, `wb = w`, `wc = 1 − z − w`. Esto se comprobó en los
  bordes entre triángulos y coincide en el 99,7 % de los casos.

```
   vértice 1: capa a              Triángulo con capas (grava, hierba, roca)
        /\                        Cerca del vértice 1: casi todo grava
       /  \                       Cerca del vértice 2: casi todo hierba
      /    \                      En medio: mezcla de las tres
     /______\
 vértice 2:  vértice 3:
  capa b      capa c
```

### 2.3 Cómo se colocan las texturas de detalle (UVs)

Cada una de las 25 posiciones posibles tiene sus parámetros en el material:

- `WorldUVScale`: cuántas repeticiones por metro. Lo normal es 0,125, que da una repetición cada 8 m. Algunas capas
  usan 0,031 (cada 32 m) o 0,004.
- `DifUV`: con qué coordenadas se pega la textura:
  - `DifUV = 0`: coordenadas **que siguen la carretera** (van a lo largo del trazado). Lo usan las bandas de la
    carretera, como la grava del firme o la hierba del arcén, para que los bordes queden alineados con la carretera.
  - `DifUV = 1`: proyección **desde arriba** (coordenadas X y Z del mundo). Lo usan el resto de capas.
- `Thickness`: cuánto "empuja" la altura de esa capa en la mezcla (normalmente 1, a veces 3).

### 2.4 La mezcla por altura

Si las capas se mezclaran solo por sus pesos, se verían los triángulos y las transiciones serían borrosas. DR2 usa la
altura de cada textura (su alfa), de modo que **las piedras asoman entre la hierba antes de que la hierba desaparezca**.

La fórmula exacta de DR2 no se conoce. La que usa el bake, ajustada a ojo, es:

```
puntuación_i = peso_i + (alfa_i − alfa_medio_i) × 0,5 × Thickness_i
mezcla_i     = max(puntuación_i − (puntuación_máxima − 0,2), 0)
detalle      = Σ color_i × mezcla_i / Σ mezcla_i
```

En palabras: gana la capa con más peso y más "altura" en ese punto. Solo se mezclan las que quedan a menos de 0,2 de la
ganadora, lo que da transiciones cortas y con forma natural.

### 2.5 El mapa de color y el lightmap

Por último, según los pixel shaders de suelo de DR2:

```
color_final = detalle × (colour_map × escala + mínimo) × 4,594793 × 0,96
```

El **mapa de color** es una textura sRGB: la tarjeta gráfica la entrega ya en lineal al shader. `escala` y `mínimo`
son los de la textura (`PNTEXTURESCALING`); donde el circuito no los trae se toman 1 y 0 (suposición aprobada el
2026-12-04). Usa las coordenadas de un atlas de la sección, un desplegado propio distinto de las UVs de detalle.

El **lightmap** (`TAmbientOcclusion`) DR2 lo usa para la sombra y la luz ambiente, no sobre el color. El importador sigue
multiplicando el color por 2 × su valor (en los tramos extraídos vale cerca de 0,49, así que casi no cambia nada).

---

## 3. Por qué en Blender se veía rosa y azul (hasta la 0.4.0)

**Lo rosa y azul era el "splatmap" de DR2 pintado como si fuera color.** El importador de glTF de Blender conecta el
color de vértice (`COLOR_0`) al *Base Color* del material. En el terreno de DR2 ese color no es un color: son los números
de las 3 capas de cada triángulo (`capa × 8 + 3`, apartado 2.2). El importador antiguo, al ver *Base Color* ya
conectado, no ponía ninguna textura encima. Además, el material quedaba con *Metallic* = 1, el valor por defecto de
glTF.

Desde la 0.5.0 el importador quita esa conexión y pone *Metallic* a 0 en todos los materiales de DR2. En el terreno pone
el shader del apartado 4, o, si la localización usa otro shader de terreno, la mejor textura de DR2 que encuentra.

Aun con eso, el `TColourMap` solo no basta: es un mapa de **tinte** y le falta lo principal, las 17 texturas de detalle
mezcladas.

Las zonas blancas lejanas eran la vista lejana (vista ring), cuyo material no encontraba textura.

---

## 4. Cómo lo reproduce el Dirt2 Stage Importer

### 4.1 Lo que exporta dr2-extract

El extractor original solo guardaba 2 juegos de coordenadas por vértice, así que se perdían los pesos de mezcla. El
parche `dr2-extract-dr2stageimporter.patch` (incluido en el zip, en `licenses\`) añade:

- **El volcado `dr2mesh`** (desde la 0.6.0): todas las mallas con **todos** sus datos de vértice tal como los guarda
  DR2, sin pasar por glTF. Blender los recibe como atributos (`Color0`, `ST0`, `ST1`...). Es lo que hace falta para
  reproducir los shaders de terreno que aún no están descifrados.
- **4 juegos de UVs** en el `.glb`: atlas, carretera, métrico y **pesos** (TEXCOORD_0 a TEXCOORD_3).
- **Los parámetros de cada material** (`DifUV1..25`, `WorldUVScale1..25`, `Thickness1..25`) en `*.materials.json`,
  en el campo `constants`.

`stage-textures` ya extraía las 17 capas del array como archivos sueltos: `<nombre>_slice0.dds` ... `_slice16.dds`.

### 4.2 El shader en Blender

Blender no tiene *texture arrays*, así que el importador monta la misma cuenta con nodos:

- **Atributo de cara `dr2_layers`:** guarda los números de las 3 capas de cada triángulo, sacados del color de vértice.
- **Grupo de nodos `DR2 terrain <material>`:** contiene lo siguiente.
  - Una textura por capa usada, cada una con sus UVs (por la carretera o desde arriba, con su escala).
  - La selección de las 3 capas de cada triángulo y sus pesos (el cuarto mapa UV).
  - La mezcla por altura del apartado 2.4, con el alfa medio de cada capa calculado al importar.
  - × el factor del mapa de color (apartado 2.5) × 2 lightmap.
- **Salida:** el resultado entra en el *Base Color* del material.

Funciona en **Material Preview, EEVEE y Cycles**. En la prueba con un stage sintético, los colores coinciden con la
fórmula del bake con un error menor de 0,01.

**Para verlo:** en el visor 3D pulsa **Z → Material Preview**.

### 4.3 Shader en vivo y bake

| | Shader en vivo | Bake (`dr2-extract stage-ir --bake-ground`) |
|---|---|---|
| Qué es | La mezcla calculada en tiempo real con nodos | Imágenes vistas desde arriba, precalculadas por dr2-extract |
| Nitidez | La de las texturas de detalle (nítido de cerca) | 0,5 m/píxel, o 5 cm/píxel junto a la carretera |
| Coste | Ligero en disco; el shader tarda algo en compilar la primera vez | Lento de generar y ocupa mucho |
| Sirve para | Ver y editar en Blender | Tener el suelo como imágenes (por ejemplo, para llevarlo a otro programa) |

En el panel **DR2 → Ground** se cambia entre los dos con **Live shader** / **Baked tiles**. El bake solo existe si la
etapa se extrajo con `--bake-ground`, desde la línea de comandos.

### 4.4 Limitaciones actuales

- **Solo 4 localizaciones:** el shader en vivo cubre el shader `terrain_array`, que es el de Nueva Zelanda, Polonia,
  Escocia y Argentina. Las demás usan otros shaders de terreno (`terrain_road`, `terrain_wsm`...) que aún no están
  descifrados. Con el zip de *Collect diagnostics* de una de esas etapas se puede hacer.
- **Etapas extraídas antes de la 0.4.0** no tienen los pesos. El shader mezcla las 3 capas a partes iguales: se
  parece, pero no es exacto. Hay que volver a extraerlas.
- **Normal maps:** no se usan todavía (`TNormal`, `TGlobalNormal`). El relieve fino de las texturas no se ve.
- **Repintar capas:** técnicamente se puede editando el atributo `dr2_layers` y los pesos, pero aún no hay una
  herramienta cómoda de pincel para hacerlo.
- **La mezcla por altura es aproximada:** las constantes 0,5 y 0,2 están ajustadas a ojo, no sacadas del shader real
  de DR2.

---

## 5. ¿Lo hacen así otros juegos?

Sí. La idea de mezclar capas de detalle, mezclar por altura y aplicar un mapa de color grande es estándar en terrenos.
Lo que cambia es **dónde se guarda la mezcla**:

| Juego / motor | Dónde se guarda "qué capa va dónde" | Notas |
|---|---|---|
| **DiRT Rally 2.0** | En los **vértices**: 3 capas por triángulo y pesos por vértice | Encaja con etapas que son un pasillo estrecho de malla densa |
| **Unity** (Terrain) | **Splatmaps**: imágenes RGBA donde cada canal es el peso de una capa (4 capas por imagen) | Más capas significa más imágenes |
| **Unreal** (Landscape) | **Weightmaps**: una imagen de peso por capa | Tiene un nodo de mezcla por altura (*Height Blend*) |
| **BeamNG** (TerrainBlock) | Un **mapa de capas**: cada texel del terreno dice qué material lleva | Los materiales mezclan detalle, macro y altura en los bordes |
| **Assetto Corsa / rFactor** y similares | A menudo una **máscara RGB(A)** por material sobre la malla del circuito | Muy parecido a un splatmap, pero por objeto |

Por qué DR2 lo guarda en los vértices:

- **Una etapa de rally es larga y estrecha.** Una imagen de pesos para kilómetros de pasillo tendría muchísimo espacio
  vacío o necesitaría un desplegado complicado. En los vértices, la información está solo donde hay terreno.
- **La malla junto a la carretera es muy densa**, así que hay vértices de sobra para pintar transiciones finas.
- **El límite de 3 capas por triángulo** abarata el shader: lee 3 texturas de detalle en vez de 17.
