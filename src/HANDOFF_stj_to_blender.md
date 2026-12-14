# Handoff: Dirt2 Stage Importer ↔ an STJ → Blender importer

For the developer of the STJ → Blender converter (stj-blender). Written 2026-11-05 against Dirt2 Stage Importer **0.16.7**
(STJ files declare version 0.3, Blender 5.2.x). Everything here is from the code in this folder; where I did not verify
something it says so.

## 1. Two converters, opposite directions

```
DiRT Rally 2.0 files --dr2-extract--> IR folder --Dirt2 Stage Importer--> Blender scene --export--> STJ (USD + JSON)
                                                                                                         |
                                                                              your importer: STJ -----> Blender scene
```

* We own: DR2 → Blender (a real, editable scene) and Blender → STJ.
* You own: STJ → Blender. Your importer should need **no DR2 knowledge**. Anything DR2-specific in our files sits under
  `x_dr2` keys or `dr2:*` USD customData and can be ignored.
* Overlap (the useful part): both of us build a Blender scene with terrain, layered ground, instanced scenery, alpha-cut
  foliage, normal maps, grass. Section 4 lists the recipes and the traps we hit, so you do not hit them again.
* Our STJ files are a real test corpus: `france_rally_01_route_2` and `spain_rally_02_route_3` (both from a private DR2
  install: licence `NOASSERTION`; from 0.16.5, during testing, files carry no `redistributable` flag, but they are still DR2's art: keep them private). Your report on them is answered in section 5.

All code is one file, `dr2_stage_importer.py` (~3.7k lines, a Blender add-on that also runs headless:
`blender -b stage.blend --python dr2_stage_importer.py -- --stj <out>`). Find things by function name, not line number.

## 2. What the Blender scene looks like (our import side)

Axes: DR2 is Y-up. Blender = `(x, -z_dr2, y_dr2)`, 1 unit = 1 m. The USD/STJ output is Z-up, metres.

| Collection / object | Content |
|---|---|
| `DR2_Collision` (hidden) | physics ground; each material has `dr2_surface` (DR2's mechanics class, such as GRAV_MEDDRY, TARMAC_SMOOTHDRY) |
| `DR2_Terrain`, `DR2_Vista`, `DR2_RoadDecals`, `DR2_TerrainLOD` (hidden) | render meshes, live DR2 ground shader (node groups `DR2 terrain …`) |
| `DR2_Objects` → `DR2_Trees`, `DR2_Ornaments` | linked duplicates sharing one mesh per template (15 000 objects ≈ 158 meshes). Custom props: `dr2_source`, `dr2_collider` (box/cylinder/sphere/none…), `dr2_shape_class`, `dr2_material`, `dr2_breakable` |
| `DR2_Grass` → object `DR2_Grass` | a **point cloud** with a Geometry Nodes modifier (group `DR2_GrassScatter`); `DR2_GrassCards` holds the variant cards and is excluded from the view layer |
| `DR2_Route` | the route curve; empties `DR2_Start`, `DR2_Finish`, `DR2_Split.NNN`, `DR2_Stop` |
| `DR2_Debug` (hidden) | gates and pace-note text |
| `scene.dr2_stage` | stage id/name/location/length/road width and the collection names |

Mesh attributes kept from DR2 (point domain): `Color0`, `ST0`…`ST3`, `Normal0`, `dr2_layers`; UV maps `UVMap`, `UVMap.001`…
(each 4-component DR2 stream gives two UV maps). Vertex colour is **data**, not colour (terrain: texture-layer numbers; foliage:
tint/AO). Never wire it into Base Color.

## 3. What we write into STJ (so you know what to read back)

Root `<stage>.usda` (layers: `<stage>_geometry.usdc`, `<stage>_collision.usdc`, `textures/`), STJ document in
`customLayerData["stj"]`, plus a readable `<stage>.stj.json`. Optional `<stage>.usdz` (PNG textures only).

USD layout (`/Stage` is the default prim, Z-up, 1 m):

```
/Stage                 Xform, customData dr2:* (stage id, name, location, licence)
  Terrain, Vista, RoadDecals   meshes in world space; points, corner normals, every UV map as a primvar
                               (UVMap -> "st", the others by name, e.g. UVMap_001), every mesh attribute as a primvar,
                               one GeomSubset per material
  Objects              PointInstancers: prototypes = shared meshes, instances = placements
  Physics/Collision    drivable ground, one GeomSubset + physics material per DR2 surface code (in the collision layer)
  Route                guide curve; timing markers as Xforms
  Materials            MaterialX standard_surface on every material (outputs:mtlx:surface, the main one); UsdPreviewSurface as fallback
```

STJ document sections written: `_metadata` (provenance, `lost` list), `track_info` (`x_dr2.competitive_length_m`),
`reference.centerline` (gate crossings; `s` = DR2's own route distance; gate half-widths), `timing` (start/finish/stop/
`split_points`), `race.pacenotes` (`ascending_1_6`; `s` is where DR2's co-driver *calls* a note, the feature follows
50–150 m later), `geometry.meshes` (`visual`, `collision`), `surfaces` (default, library with `class` and `x_dr2`, bindings
by physics-material name), `ground` (layers + materials), `scenery` (prototypes + instances).

Ground (spec §8.7) as written:
* per-face palette indices: uniform int primvars `stj_ground_layers_0/1/2`; per-corner weights: `stj_ground_weights`
  (float2, faceVarying); encoding `vertex_top3`.
* `terrain_array` faces: palette = the slices of one detail array (up to 25 are looked up), blend `height`, layers `projection: world_xy`
  (road slices use `texcoord UVMap_001`), `tile = 1/WorldUVScale`, `height_in_alpha: true`.
* two-layer faces (`terrain_road`, `terrain_wsm_*`): palette `[layer1, layer2]`, blend `linear`, weight from vertex colour R.
  DR2 also uses a blend-mask texture; STJ only gets the painted weight (mask is in `x_dr2.blend_mask`). The linear blend
  is **not calibrated** against the game.
* macro maps: `tint` and `occlusion` (`TColourMap`, `TAmbientOcclusion`) with `encoding: grey_centred` on `st` (array) or
  `UVMap_002` (two-layer).
* normal maps are the RGB form of DR2's maps and their green points **down** (DirectX): layer entry carries
  `x_dr2.normal_green: "down"`.

Scenery: one prototype per shared object mesh (`class` from DR2's physics class or the name; `collision`: none/box/trunk/
mesh; `collision_radius` for trunks; `height`, `radius`; `species` for trees; `breakable`), instances in the **`usd` form**
(`{"prototype": id, "usd": {"mesh_ref": "visual", "prim": "<PointInstancer path>"}}`). Grass is the same mechanism: one
PointInstancer per grass card variant (`grass_<variant>`), `class` grass, no collision.

0.16.6 (fewer losses): the ground is no longer baked by default (the STJ layers, `stj_ground_*` primvars and MaterialX are always
written; a baked colour image appears only if the user asks); PointInstancers carry `orientationsf` (float) beside `orientations`
(half); every USD material has `dr2:shader_group`, `dr2:constants` (JSON), `dr2:textures` (JSON parameter -> file) and, for cut-outs,
`dr2:alpha_threshold` in customData (read with `GetCustomDataByKey("dr2:...")`; the colon is a nested path).

0.16.7: the gap is now measured from native DR2 files to STJ (see `DR2_TO_STJ_GAPS.md`, same folder). New in the files: `dr2_source/`
next to the track (`track_info.x_dr2.source_data`), `surfaces.library.*.x_dr2.dr2`, `scenery.prototypes.*.x_dr2.dr2_template`
(every body and shape with DR2's numbers), `ground.materials[].x_dr2.other_textures`, and on each PointInstancer `ids` plus
string arrays `dr2:names` / `dr2:sources`. The `lost` list now names only what STJ cannot store and what is not converted yet.

0.16.9: road decals (`/Stage/RoadDecals`) carry `primvars:displayOpacity` (per-vertex alpha; opacity = texture alpha x this), and every material has `customData` `x_dr2:shader` (DR2 shader group, e.g. `foliage.fx`; a nested path `x_dr2` -> `shader`).

0.17.0: **MaterialX is the main material.** Every material has `outputs:mtlx:surface` (`ND_standard_surface_surfaceshader`), not only the ground and decals. It carries what UsdPreviewSurface cannot: normal map through `ND_normalmap_float` (green already inverted in the `_gl.png`), DR2's specular map as the specular *weight* (`specular` = 2 x map, so map 0.5 = IOR 1.5 = 4 %), emission, cutout as a hard alpha test (`ND_ifgreatereq_float` against `dr2:alpha_threshold`), blended and inverted-contact-shadow opacity, vertex alpha on decals. The occlusion map is a sampled node tagged `x_dr2:role` = occlusion (standard_surface has no input for it). UsdPreviewSurface stays on `outputs:surface` for readers without MaterialX. Importer note: pick the MaterialX output when your reader supports it, else fall back; both are written for every material. Node ids were checked against USD's own MaterialX registry (Sdr), not rendered in a viewer.

0.16.8 (native fields): (1) `scenery.scatter[]` has one rule per DR2 ground-cover type: `density` = 1/spacing² clumps per m², weighted
variant prototypes (`grass_<variant>`), `scale_range`, `seed` 20181105, `area.mesh_attribute` = per-vertex primvar `stj_density_tNN` on the
mesh `/Stage/GroundCover/Patches` (purpose guide, unshared vertices, 1 on that type's triangles). The same grass also exists as the
PointInstancers; those instance entries carry `x_dr2.fallback_for_scatter: true`: **an importer that grows grass from the scatter rules must
skip them, or the grass is doubled.** (2) Two-layer ground uses `blend.method: "mask"`: the mask PNG (`*_k.png`) is DR2's `TBlendMap2`
remapped to `k = 0.75 − m/2` and `softness = 1/(2·BlendMaskSoftness)`, so STJ's reference formula reproduces DR2's blend as the Dirt2
Stage Importer reads it (checked numerically, error 1e-15); `tile` = 1/`BlendMaskUVScale`, `projection: world_xy` (scale exact, offset not).
The original mask is named in `x_dr2.mask_remap`. (3) Layers carry `albedo.alpha` (`specular` for two-layer, `height` for array slices,
plus the old `height_in_alpha`); `TWetMask` is a `wetness` macro map.

Pace notes: `race.pacenotes.notes[].s` is where **DR2's co-driver speaks**, not where the corner begins (the corner usually follows 50-150 m later;
DR2 stores only the call point). This differs from the spec's meaning of `s` on purpose (decided by the STJ owner, 2026-11-05); the file's
`pacenotes._note` says so. An importer that wants the corner start should add its own lookahead, not subtract one.

Known lossy bits (also in `_metadata.provenance.converted_from[].lost`): no grip numbers (DR2 stores surface codes only),
terrain shaders approximated, ground normal/specular/skid maps, weather, pace-note call timing.

## 4. Blender-side recipes and traps (reusable by you)

1. **Render UV map.** A mesh made from Python gets its first UV layer as *active* but **not** `active_render`. Solid view
   reads the active layer and looks right; EEVEE/Cycles give an Image Texture node with no UV input the active *render*
   layer, and with none they sample **one texel for the whole face** (flat leaves, flat ground, opaque shadow squares in
   Material Preview). Set `layer.active_render = True` on the first UV layer. We lost several releases to this
   (fixed in 0.16.3; `_ensure_render_uv`). If your importer builds meshes with `foreach_set`, check it.
2. **Alpha-cut foliage.** `Math GREATER_THAN` on the texture alpha → Principled Alpha, `surface_render_method = "DITHERED"`
   (soft alpha makes leaves see-through), threshold by Otsu's split of the alpha histogram clamped to 0.15–0.6
   (`_dr2_alpha_threshold`), backface culling off for two-sided shaders. Leaf textures are atlases: the opaque area is only
   12–17 % of the image, so a leaf card covers a small UV region.
3. **Normal maps.** Chain `Image (Non-Color) → Separate XYZ → Combine XYZ (Y = 1 − Y when green is down) → Normal Map →
   BSDF Normal`. DR2 stores normals three ways: RGB, "ag" (x in alpha, y in green) and "rg" (z rebuilt); we convert to a
   plain RGB PNG once (`_dr2_normal_image`). The green direction is **still not verified visually** against the game.
4. **Contact shadows** (`contactao.fx`, the soft dark patch under trees/houses): black Base Color, opacity = the texture's
   shadow, which sits in the **alpha** (RGB black) for some and in the colour (white = none) for others. We pick the channel
   whose centre differs from its border (`_contact_shadow_channel`). Blended, not cut.
5. **Hidden shaders**: distant-tree billboards, their shadow cards and lens-flare glows are set to alpha 0 (`DR2_HIDDEN`).
6. **Instancing.** Blender's own USD exporter writes every linked duplicate as a separate mesh and drops Attribute/UV Map
   nodes, so we write USD ourselves with PointInstancers. On import, prefer collection instances / geometry nodes over
   15 000 object copies.
7. **Grass as geometry nodes.** Points carry `dr2_variant`, `dr2_heading`, `dr2_scale`, `dr2_rank`; the group picks a card by
   variant (Pick Instance), rotates by heading, scales, and keeps `rank < Density / oversample` so one Density slider thins
   the field without re-scattering. Blender 5.2.x: modifier inputs are set through `mod.properties.inputs.<Socket_N>.value`
   (assigning `mod[identifier]` raised `id properties not supported for this type`). The importer helper is `_mod_input`.
8. **Textures.** BC7 (DXGI 99) DDS loads and alpha-cuts in Blender 5.2. The glTF importer wires `COLOR_0` into Base Color and
   sets Metallic 1; `_clean_gltf_material` undoes both. `Material.use_nodes` and `World.use_nodes` are deprecated (removal
   in 6.0) but still needed to get a node tree.
9. **Ground blend.** DR2's `terrain_array` picks 3 slices of a detail array (up to 25 read by our exporter) per triangle and blends them by weight with a height lerp;
   we rebuilt it as node groups (`_dr2_live_terrain`, `_dr2_blend_terrain`). STJ's reference `height` blend is "close, not
   equal". If your importer implements `vertex_top3`, our files give you real data to compare against.
10. **Diagnosing "looks wrong in the viewport"**: Solid + Color Texture ignores node links and reads the active image node
    and active UV layer; Material Preview/Rendered evaluate the nodes. A difference between the two modes means the nodes or
    the UV layer, not the data. Reproduce headless with a mock mesh before theorising (that is how trap 1 was found).

## 5. Answers to your report on the two STJ files

| # | Finding | Status |
|---|---|---|
| 1 | U+FFFD in `_metadata.description` and `converted_from.source` | **Open, not reproduced.** The name is correct in `stage.json`, in our import log and in a test export done in one process (é survives in `.usda` and `.stj.json`, checked byte-wise). It is lost somewhere in the real GUI chain (import → saved `.blend` → separate Blender process → export). Please send one `.stj.json` (or the `.usda`) from a failing run, plus the Blender version, so I can bisect. |
| 2 | Normal texture `scale (2, -2, 2, 1)`; checker wants `(2, 2, 2, 1)` | **Fixed in 0.16.4.** USD preview normal textures are now `<name>_gl.png` (green inverted in the pixels) with `scale (2, 2, 2, 1)`, `bias (-1, -1, -1, 0)`. STJ ground layers still reference the original green-down maps and say so with `x_dr2.normal_green: "down"`. Checked on a synthetic stage with the STJ validator (`--strict`: 0 warnings); not yet on a real stage. |
| 3 | Collision mesh has purpose `guide` | **Decided: stays `guide`** (STJ owner, 2026-11-05: physics is not visible by default). Collision is marked by the UsdPhysics collision API, not by purpose. Your importer must read guide prims (Blender's USD importer skips them unless asked) and should show the collision ground hidden. |
| 4 | `race` has only `pacenotes` | Intended: DR2 files give no grid, spawns or pit boxes. The start comes from `timing.start`. |
| 5 | Scenery uses the `usd` instance form | Intended: 15 000 placements as one prim each is the only way to keep the file small and still instance. |
| 6 | No `geometry.terrain` | Intended: the render terrain is in the visual mesh and the physics ground is the collision mesh. We have not looked for a separate heightfield. |
| 7 | `x_dr2` keys on ground layers | Intended; informational only. |
| 8 | No friction numbers | **My earlier answer was wrong.** DR2 does give numbers (`surface_materials.xml`: friction, mechanics, audio, particle, mud, base chain; e.g. friction 0.7 for concrete). Since 0.16.7 they are kept untranslated in `surfaces.library.*.x_dr2.dr2`. They are not mapped to STJ factors, which are relative to a reference tyre and road. |
| 9 | Licence `NOASSERTION`, not redistributable | Changed in 0.16.5 at the STJ owner's request (testing phase): no `redistributable` key, neutral note; switch `STJ_MARK_NOT_REDISTRIBUTABLE` brings it back. Files from 0.16.4 and earlier still carry `false`. The STJ spec requires the flag on game conversions before anything is shared. |

## 6. What is unverified (do not trust these as ground truth)

* Grass density and look against the game (one clump per ~42 m² at Density 1; DR2's noise and deviation are not reproduced).
* Two-layer terrain blend calibration (Australia), skid-mark layer, normal-map green direction, crowd placement files.
* The 0.16.3 UV fix is verified on a mock mesh and a synthetic stage, and the first real run (France, 8 748 objects, 4 762
  grass clumps) imports without warnings; flat-leaf behaviour in Material Preview on real files is not yet confirmed visually.
* `.usdz` files (3.7 GB / 2.3 GB) have never been opened by us either.

## 7. Practical

* Build/test notes: `README.md` (Spanish, user-facing), `TEXTURAS_TERRENO_DR2.md` (terrain textures), this file.
* A diagnostics zip from a real run (logs, shader/texture lists, no game content) is what we use to debug; ask for one when a
  conversion looks wrong.
* Contact for decisions about the STJ standard: the STJ owner (RFloEng). Question 1 in section 5 is open.
