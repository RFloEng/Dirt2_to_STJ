# DR2 → STJ: what is carried, what is missing, and why

State on 2026-12-03. Converter: the commit after `fa711d5` that brings this text, STJ 0.4 (standard commit `7cc4c5a`),
checked on the outputs of 3 stages converted for the first time with them: Argentina (rally 01 route 2), New Zealand
(rally 01 route 2) and USA (rally 01 route 5). The 8 older outputs were deleted. Argentina was converted before the water
change; it has no water. On 2026-12-01 the three were converted again with the far-tree cards, the object collision
surfaces and the sponsor fallback textures (all three after the water change).

**Two more omissions of ours, fixed on 2026-12-03:** the detail colour and normal maps of `object_normdetail` (rocks:
47 materials in Argentina, 9 in USA) were neither used nor declared; and a mesh with a zero normal on any vertex lost all
of DR2's normals, silently (69 meshes in Argentina, 87 in New Zealand). The three stages were converted again.

**Texture coordinates, fixed on 2026-12-03, were our error too.** Several maps were read on the first UV set although
DR2's shaders use another: the occlusion map of the objects and the decals, the animated emissive map and the distant
terrain's large normal map (also taken as tangent space; it is a world-space normal). It showed as a repeating relief on
the distant ground. The world-mapped layers of the ground shaders (`terrain_wsm_*`, `terrain_infield`) used the mesh UV or
an empirical scale; DR2 maps them from the world position, with the shader constant as metres per repeat. The stream of
every map is now read from the shaders. The change of texture size with distance on the
vista is DR2's own: its mesh UVs repeat every 17 m near the route and every 550 m or so beyond 1.5 km (Argentina).
The three stages were converted again with this and replaced. Checked on that conversion: the UV set of every USD preview map; every mesh has
the primvars its material reads; the vista normal network against the shader formula (8 materials); the ground layer and
mask coordinates against the shader formulas (323 materials, USA; Argentina and New Zealand have no such ground);
`check_ledger.py` passes and STJ 0.4 `validate --strict` gives 0 errors, with the same warning counts as before.

**Three omissions fixed on 2026-12-01 were ours, not DR2's or STJ's,** pointed out by the STJ → BeamNG converter: the
far-tree cards were hidden on purpose; object collision had no surface because we used another game's wall names
(`PM_Wall*`) although DR2 gives every shape its own material code (earlier versions of this file listed that under
"left out on purpose"); and sponsor banners had no colour because the extractor did not look in `tracks/sponsors/`.

**Older conversions lost placements.** Until this version the reader of `ornaments.bin` and `trees.bin` guessed the record
layout and dropped records it found implausible. Real objects were missing (New Zealand: all 1337 ornament records;
Spain 74, Twin Peaks 7, Argentina 3, Greece 2, Germany 1, and a few trees). The reader now takes the layout from the file
headers. Any older conversion has to be made again.
The gap is measured between **DiRT Rally 2.0's own files** and the **STJ track**; Blender is only the middle step.

Rule from the STJ owner: a gap is acceptable **only** when STJ has no place for the data. Everything else is our debt.
Section 2 is that debt, section 4 the list of true STJ gaps. "Likely slot" means the STJ field looks right but DR2's data has
not been decoded far enough to know that it fits. "Not found" never means that the game does not have it.

This replaces the 0.17.0 / 0.18.5 version of this file. Its old section "accepted by STJ, schema not ready" is gone: STJ 0.4
has all of those keys (decals, `materials[]`, prototype `lods` and `cull_distance`, `assets[]`, `lod` meshes).

## 1. Carried into STJ

| DR2 source | In the STJ |
|---|---|
| `track.jpk` (physics ground), `surface_materials.xml` | `geometry.meshes[collision]` (USD purpose `guide`), `surfaces.library` and `bindings`; surface class from DR2's mechanics name; DR2's own numbers untranslated in `x_dr2` |
| render terrain, vista, water | visual USD mesh; layered `ground` (an approximation of DR2's blend); `water.bodies` where the stage has water; `stj:background:*` hints on the vista (`terrain`, `max_distance` = DR2's world_cull_dist; no `min_distance`, since the vista is the only ground where the detailed tiles end; `native_ok` not declared: overhangs not checked) and on exported water (`water`) |
| ground and object materials | USD materials, each with a MaterialX network and a UsdPreviewSurface fallback; ground layer textures copied as the game's DDS where usable, other textures as PNG (see 5.2) |
| road decals | own USD file and `decals` mesh entry, at the game's position, vertex alpha as `displayOpacity` |
| `objects.pssg`, `objects.ens`, object types, trees and ornaments | `scenery` prototypes and instances; DR2's template (bodies, shapes, numbers) in `x_dr2.dr2_template`; coarser meshes as prototype `lods[]` without switch distance; every placement carries the full mesh |
| object collision | object collision mesh from DR2's boxes, cylinders, cones, spheres and capsules (capsule: `height` read as the straight section, assumed); prototype `collision` only where STJ has an exact equivalent (`none`, one `box`, one cylinder's radius). One material per DR2 code of the shape, with `surfaces.library` and `bindings`, class from the code's mechanics name; DR2's record in `x_dr2` |
| `drivable_entities.jpk` (mesh shapes: service tarp, podium) | faces of the collision mesh with DR2's own surface codes (`HPLA` → `wall`, `WODS` → `wood`) |
| `grass.grs`, `ground_cover.pssg`, `ground_cover.xml` | `scenery.scatter[]` for the types with a card, plus placed instances flagged `fallback_for_scatter`; raw data in `dr2_source/ground_cover/` |
| co-driver data | `race.pacenotes` with all distance calls; `s` is where the note is called |
| gates, start, splits, finish | `reference.centerline` (with widths), `timing.start`, `finish`, `split_points` |
| `grids.pssg` | `race.grid` (3 slots) and the stage-start spawn (left out on Twin Peaks by user decision) |
| `ai_track.xml` | `race.racing_lines[ai_optimal]` (left out on Twin Peaks by user decision) |
| DR2's `shake_finish` marker | `timing.controls`, kind `other`, at DR2's position |
| object, decal and ground roughness and metalness; cut-out and blending; water surface values | see 5.2 |
| `lighting_midday_dry_00.xml` | `environment.lighting.sun`; every lighting variant, `weather.xml` and `basewind2.xml` kept in `environment.x_dr2` (only the wind speed is also translated, 2.3) |
| far-tree cards (`foliage_billboard.fx`, the trees' last level) | drawn with their colour and alpha texture, cut at 0.5; the card as the mesh library stores it (one atlas view). `*_lod_tn` normal map not connected |
| distant-terrain shader (`terrain_track_vista_d4`, `_array`) | 3 colour layers, large colour map, world-space large normal (ST1) and the 3 detail normals on a frame from the derivatives by ST1 (USD primvars `DR2_dPdu`, `DR2_dPdv`); in the MaterialX networks and the .blend. The UsdPreviewSurface shows layer 1's colour only |
| rock detail maps (`object_normdetail`) | albedo x detail x 4.594793 and reoriented normal mapping, as DR2's pixel shader; in the MaterialX networks and the .blend, not in the UsdPreviewSurface (5.2) |
| sponsor cloth, drapes, teardrop flags | the fallback textures their references name, from `game.nefs` `tracks/sponsors/sponsor_fallback.pssg` |
| `volumetrics.fx` cone meshes | spot lights in `environment.lighting.lights`; the cone meshes themselves are removed from the geometry |
| `audio_markup.xml` | `audio.emitters` without sample, kind or distance limit, on the stages where it gives sources; GlobalAmbience boxes in `audio.x_dr2` |
| `object_animblend.fx` rotor textures | `animated_objects` with frames and rate in `x_dr2`; the first frame is shown |
| what dr2-extract read | `dr2_source/`: `stage.json`, material and water/LOD JSON, ground cover, the extracted XML files, `grids.pssg`, AI line (no meshes, textures or other containers) |

## 2. Our debt: STJ has a slot and we do not fill it

### 2.1 Collision

Collision triangles with the same three vertex indices as another are dropped on import (declared in `lost`); a few are
the back face of another. `capsule` shapes and the two mesh collision shapes, missing until 2026-11-30, are now carried.

### 2.2 Objects the extractor skips

Cloth instances (`TEMPLATECLOTHINSTANCE` in `objects.ens`: Argentina 237, New Zealand 154, USA 475) are cloth strung between two
placed poles; each names the two pole instances and the attachment (`leftA`, `rightA`), whose link points are in the pole's entity
in `route_objecttypes.pssg`. The add-on reads both files (extracted to `dr2_extra` as `objects.text.xml` and
`route_objecttypes.text.xml`, see the launcher) and writes the `poletape` ones as `edges` (barrier, `tape`, `tearable`; approved
2026-12-11): `s_start`/`s_end`, side and `t` come from projecting the attachment link points onto the reference line. Not
written, declared in the `lost` list: tapes whose points lie on both sides of the line or project to a range of 0 m (they are
far from the route), `polecable` (telephone cables, 156 USA / 66 NZ) and `polemesh` (nets, 114 AR). No cloth mesh, size or
physics is converted. The cloth templates (`cloth2.xml`: grid of vertices, stiffness, damping) are not read.

The extractor does not write textures in `u8x4_srgb` format. Seen: `core_game_lazerstart_b_01_s.tga`, the specular map of
5 materials in each of the 3 stages, which therefore get the constant roughness 0.9 (declared in `lost`).

### 2.3 Everything else with a slot

| DR2 data | STJ 0.4 slot | State |
|---|---|---|
| `resetlines.cqtc` | `marshals.reset` | not written. The five chunks (REST, CRES, SCRS, CRES, CRES) read as triangle quad trees with the extractor's `CQuadTreeFile`; what each chunk means is not known, and `marshals.reset` needs points with pose. No `restricted_zones` with rule `reset` and no `marshals.reset` is written, since either would assume the meaning |
| `lod_overrides.xml`, object LOD values | `lods[].switch_distance`, `prototype.cull_distance` | DR2's switching rule is not decoded; LOD values are in `x_dr2` |
| low-LOD ground | mesh role `lod` | not exported |
| landscape heightfield | `geometry.terrain` | decoded 2026-12-12, not written yet. `landscape.heightfield`: 56-byte header (`LAND`, `HMAP`, version 2, width, height, x and z extent in metres, minus the centre), then width x height float16 = world height in metres, rows from the highest z down, 50.000 m cells, first column at the lowest x, last row at the highest z. Checked against the distant and low-LOD ground of the 3 stages (median difference 1-3 m). The extent is the vista's; zeros only in edge cells (USA 41, Argentina 246). It is coarse: along the route it lies up to 10 m above the road. The format also allows `ZONE`, `TTYP` and `TREE` chunks, none present in the three files; the driving surface comes from `track.jpk`, not from this |
| crowd files | `scenery.crowds` | not decoded |
| ornament path animations, organism animation data | `animated_objects` | not read; helicopter flight paths have not been searched for |
| `object_animemis.fx` textures (helicopter body, balloon) | `animated_objects`, `materials[]` (likely) | not converted |
| object physics: `breaks_on_impulse`, constraints | `prototype.physics` | only `breakable` is written. DR2's impulse is a category name (`bLight`, `bMedium`…), STJ's `break_impulse` is N·s. All in `x_dr2.dr2_template` |
| `basewind2.xml` | `environment.default_weather.wind_speed` | written (approved 2026-12-12): mean of minWindSpeed and maxWindSpeed read as m/s (assumed). Direction (windDirectionX/Y/Z) not translated: sense and axes not verified; turbulence, Perlin and vortex values only in `environment.x_dr2.wind`. Per-vertex sway data not looked for |
| other lighting variants, fog, sky, weather | `variants`, `environment.sky`, `default_weather`, `weather_options` | untranslated in `environment.x_dr2` |
| `light_placement.xml`, light textures, lightmaps | `environment.lighting`, mesh `baked` (likely) | not read |
| audio zones, reflectors, near-miss triggers (`audio_ambience`, `audio_props`, `audio_reflections`, `audio_triggers`) | `audio.zones`, `ambience`, `reflections` (likely) | not converted; spline reflectors only counted |
| `boundarylines.cqtc` | `timing.track_limits` or `edges` (likely) | no data: the archives of the three converted routes have no such file (only USA `route_0` has one, 118 bytes, empty) |
| kerbs, verges, barriers as objects of their own | `edges[]` | not written; no source identified |
| skid maps and the third ground layer (taken for a rubber overlay, not confirmed) | `surfaces.line_states` (likely) | not decoded |
| `mud.xml`, `mud_materials.xml` | none | read: the colours and gloss of dirt and mud on the car, and how fast each surface name (`DIRT`, `MUD`, `SAND`...) dirties it. It is the look of the car, not a loose surface: not `deformable`, and STJ has no place for it |
| `surface_deg.xml` | surface `deformable` (likely) | not in the three stages' archives; not read |
| `start_lights.xml` | `race.start_procedure.lights` | `count` = the stages of type red (5 in the three stages). The time and emissive texture of each stage and the object `core_game_starttimer_` are in `x_dr2`: it is one mesh whose texture changes, so there is no prim per step (`prims`, `mesh_ref` not written). The start type is not in the file and is not written |
| retirement, podium and compound grids in `grids.pssg` | `race.spawns`, `pit_boxes` (likely) | not written |
| `replay_camera_config.xml` | `cameras.sets` | written (approved 2026-12-11): every `static` and `zoom` camera with DR2's world position and name; `kind: tracking` and the fov read as vertical degrees are assumptions. No `look_at` (the forward axis of DR2's quaternion was tried against the route and not confirmed) and no activation (DR2's zones are oriented boxes; STJ takes spheres or s ranges). The dynamic camera rig has no world position. Orientation, paths, zones and every parameter are in `x_dr2` |
| other routes and directions of a location | `layouts` | not written: pairing them by name is not approved |
| `length_m` in `stage.json`, map image, tags | `track_info.length`, `map`, `tags` | not written. `primary_surface` is left out by decision |
| texture hashes and licences | `assets[]` | not written |

The file names in this table that no current output reads come from the listing of France's location and route folders made
for the 0.17.0 version (92 files, `france_rally_01_route_2`). It was not listed again for this version, and vehicle-independent
containers such as `route_objects.pssg` or patch-up files may hold more than is named here.

## 3. Left out on purpose (declared)

* Solid-mesh (stone) ground-cover variants: the game does not show them where the data places them (user decision).
  Ground-cover types with spacing 0 get no clumps: how the game places them is not reproduced.
* Shear of an object's placement matrix: STJ instances hold position, rotation and scale (Argentina 8 placements, New
  Zealand 1, USA 1; declared in `lost`).
* Camera-facing far cards (user decision 2026-12-01): some cards (Argentina and New Zealand: the 4 `pampas_grass` level meshes in each; none in USA) are stored with
  their 4 vertices at the card's centre, and DR2 opens them toward the camera. They are kept as stored, so they have no
  size and are not seen at their distance; each corner's offset in metres is in the USD primvar `st1` as `(x, 1 - y)`.
* `volumetrics.fx` light-beam cone meshes (their shader is not converted) and object mesh parts that the extractor writes
  twice. The visible/physics double node behind the repeats was confirmed on the helicopter only.
* `timing.stop`: DR2's timing has no stop line.
* Twin Peaks: no grid, spawn or racing line (user decisions). It has no pace notes in the output.

## 4. DR2 data STJ 0.4 cannot store (true gaps)

| DR2 data | Why not |
|---|---|
| a sheared object placement | instances hold position, rotation and scale only |
| choosing a far card's atlas view by the viewing angle (`tree_lowlod`'s vertex shader steps every 45 degrees and blends the two nearest of 8 views; that this shader draws the `foliage_billboard.fx` cards is not verified) | no billboard or impostor field; the other views are only in the texture |
| a card that always faces the camera | no field says it |
| Wwise sound banks | STJ does not carry a game's audio; it names events in `x_<engine>` (spec 8.6) |
| DR2's shader programs | STJ stores a reference blend and a recipe, not shader code: the ground is close, not equal (spec 14, item 16) |
| DR2's friction numbers as STJ factors | STJ factors are relative to a reference tyre and road (spec 14, item 2); the numbers stay in `x_dr2` |
| DR2's physics material of an object, classes such as parked vehicle | `prototype` has no material key and its class list has no vehicle (spec 8.2); kept in `x_dr2` |
| scatter limited by a painted ground layer | scatter `area` takes surfaces, bands, mask or mesh attribute. DR2's grass does not need it (its areas are the `grass.grs` patches) |
| particle effect definitions, sponsor grouping, UI textures, localisation | no top-level key in the 0.4 schema covers them |
| how DR2 evolves mud and ruts at run time | STJ describes deformable surfaces with its own model |

Related MaterialX limit, not an STJ one: `standard_surface` has no occlusion input, so DR2's occlusion map is not applied to the
colour in that network.

## 5. Approximations and assumptions

### 5.1 In the STJ document, approved by the user

Provenance of every value of the STJ JSON is recorded in the conversion ledger (`check_ledger.py` passes on the 3 stages).
Several of these assumptions were first approved while converting other stages. On 2026-11-30 the user declared the approved
assumptions valid for every DR2 stage; a new assumption is still approved on its own.

* surface class from DR2's mechanics name (cattle grid: `metal`; object collision, approved one by one on 2026-12-01:
  TREE, LOGS, WODH → `wood`; METS, METH → `metal`; VEGS (bushes and hay bales), PLAH, SPWN → `other`); object classes from a table, otherwise `other`
* reference line widths and other values derived from the gates
* `ground` blend, palette and macro maps as an approximation of DR2's shader
* grass: density = triangles / area, fixed seed, 80 m cull distance; DR2's run-time noise is not reproduced
* sun from the `midday_dry` preset (DR2 has no date or time of day); its azimuth is not verified against a render
* approximate geographic position and time zone
* water body kind and `physical`
* DR2's AI line as `ai_optimal`; grid slot heading
* `kind: other` and first frame for the animated rotor textures
* decal `on` and opacity primvar
* replay cameras as `kind: tracking`, their fov as vertical degrees (2026-12-11)
* wind speed as the mean of DR2's minimum and maximum, read as m/s (2026-12-12)

### 5.2 Materials: DR2's behaviour, read from its pixel shaders (user decisions of 2026-11-30)

The shader chains and how they were read are not part of this repository.

| What | In the output |
|---|---|
| roughness, metalness | objects and decals: `TSpecularMap` green and blue (red not used); trees: 0.65; ground: the layers' `TDiffuseSpecMap` alpha, or on `terrain_array` the blue of the `TNormal` slices (normal z rebuilt); distant `terrain_track_vista_d4_array`: blue of the last layer's normal map; `terrain_lod`: 1.0. 0.9 only where no DR2 data was found (approved; counted in `lost`) |
| cut-out and blending | per shader group as DR2's pixel shader does it: opaque, blended, or cut at 0.5. The 2/255 discard of blended `object_normalpha` is only in `dr2:alpha_discard_below` on the USD material |
| assumed (approved) | `treesheet_foliage_norm` / `foliage*` have no shader group of the same name and are taken as DR2's `tree_*` shaders |
| water | roughness `v3_surface_pbr_roughness`; an equivalent IOR giving DR2's reflection away from the shore, from `v3_surface_pbr_ior` and `v3_surface_pbr_metallic`; one colour, the average of shallow and deep (approved); opacity DR2's deep alpha (approved) |
| assumed (approved 2026-12-01) | `foliage_billboard.fx` (far-tree cards) has no shader group of the same name: cut at 0.5 like DR2's tree shaders |
| assumed (approved 2026-12-03) | rock detail repeats `detailUVScale` times the base UV: DR2 also multiplies in `g_detailScale` and `g_globalDetailScale`, set at run time and not found, both taken as 1. A zero DR2 normal is replaced by the computed one |
| sponsor textures | which `sponsor_pack_*` DR2 puts on a banner in an event is not decoded (no such file is in the install) |
| assumed (2026-12-04) | Colour maps (`TColourMap`, `TlargeColourMap`) of ground and distant terrain: DR2's shaders do albedo x (sRGB-decoded map x `TColourMapChannelScale` + `ChannelMin`) x 4.594793 x 0.96, and the importer does the same (.blend and MaterialX). Where the track stores no scale (`texture_scaling.json` empty, as in the 3 extracted stages) it takes scale 1 and min 0. `TlargeBlendMap` is read as sRGB, as its DDS says. STJ's `grey_centred` macro (2 x stored value) cannot say the formula: approximation, declared in `lost`, exact decode in `x_dr2`. DR2 uses `TAmbientOcclusion` for shadow and ambient light; the importer still multiplies the ground colour by 2 x its value (about 1 in these stages) |
| texture coordinates | each map on the stream its shader reads (occlusion of objects: ST1; occlusion of decals: ST0.zw); ground layers on the mesh UV or the world position as each shader does it. Mask and blend formulas of the 2-layer ground are still approximated |
| left out | the vista's lightmap term (`TAmbientOcclusion`), the animation of the emissive scroll and of the flag ripple normal; wetness, skid marks, tyre tracks, the distant ground's change of roughness with camera distance; DR2's water waves, flow, foam, depth colour |
| Blender / USD limits | `terrain_array` materials over EEVEE's 32 samplers lose normals and roughness in Blender and MaterialX (STJ keeps both); the UsdPreviewSurface of a layered ground shows its first layer only |

## 7. Not verified

* The behaviour in BeamNG or any other target.
* The look of the rotor blades (hard alpha cut instead of a blend); terrain blend and normal-map direction against the game.
* Independent audit: done before the helicopter fixes, on older outputs of Twin Peaks, France and Poland only.
* The distant-terrain shader (in the outputs since 2026-12-04) against the game. Its tangent frame and networks were checked numerically only (40 random samples per
  material, 8 materials).
* The corrected texture coordinates against the game. The tile of a mesh-UV ground layer in STJ assumes the 0.1741 UV per
  metre measured on road strips.
* The rock detail against the game (with both global scales at 1 the effect is faint, which may mean the game uses more).
* The far-tree cards, the object collision surfaces and the sponsor textures against the game or the target converter.
* The pixel look of the far cards from every side (checked on a render of a few Argentina cards only).
* Visual comparison with the game of the 3 new stages, including the ornaments that older conversions lost.
* `ground` textures and weights, cone-light geometry, geographic coordinates, `.blend` files.
* Some DDS files are larger than their header implies (57, 67 and 95 files in the 3 stages); unexplained.
* The "heights are in metres" warnings of the STJ validator (by their names, large far-vegetation meshes) were not
  inspected one by one on the 3 new stages.
