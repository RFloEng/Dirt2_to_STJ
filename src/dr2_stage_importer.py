# SPDX-License-Identifier: Apache-2.0
"""Dirt2 Stage Importer for Blender.

Loads a DiRT Rally 2.0 stage, extracted from your own DR2 install by dr2-extract (bundled with the importer), into
Blender as an editable scene: the visible ground with DR2's own textures, the physics ground, distant scenery, road
decals, objects, the route, timing markers and pace notes.

    <ir>/stage.json                    route, gates, timing, pace notes, objects
    <ir>/collision.glb                 physics ground, one material per DR2 surface code
    <ir>/render/terrain.glb            visible ground (terrain_array.fx tiles near the route)
    <ir>/render/vista.glb              distant scenery
    <ir>/render/terrain_decals.glb     wheel ruts and other road decals
    <ir>/render/objects.glb            one mesh per object template
    <ir>/render/*.materials.json       each DR2 shader: its group, textures and constants
    <ir>/textures/*.dds                DR2's textures (dr2-extract stage-textures)

Run from the UI (View3D > Sidebar > DR2 > Import DR2 stage) or headless:
    blender -b --python dr2_stage_importer.py -- --import work/ir/<stage_id> --save stage.blend
"""

bl_info = {
    "name": "Dirt2 Stage Importer",
    "author": "Dirt2 Stage Importer",
    "version": (0, 18, 5),
    "blender": (4, 2, 0),
    "location": "View3D > Sidebar > DR2",
    "description": "Import DiRT Rally 2.0 stages (extracted by dr2-extract) with DR2's own textures; export them as STJ tracks",
    "category": "Import-Export",
}

import json
import math
import os
import struct
import re
import sys
import time

import bpy
import numpy as np
from mathutils import Matrix, Vector


class ExportError(Exception):
    pass


AXIS = Matrix(((1, 0, 0, 0), (0, 0, 1, 0), (0, -1, 0, 0), (0, 0, 0, 1)))   # Blender -> IR axes (proper rotation)


def collection_objects(name, types=("MESH",)):
    col = bpy.data.collections.get(name) if name else None
    if col is None:
        return []
    return [o for o in col.all_objects if o.type in types and not o.hide_render]


class Log:
    """Debug log of one export. Every record is kept in memory with a timestamp and level; INFO and above also go to the
    console. write() saves the full DEBUG log (logs/export_<time>.log) and the short report (export_report.txt).
    The log is written even when the export fails, with the traceback."""

    def __init__(self):
        self.t0 = time.time()
        self.records, self.lines, self.warnings, self.errors = [], [], [], []
        self.files = []
        self.live = None

    def open_live(self, path):
        """Also appends every record to path as it happens (flushed), so a crash of Blender itself, which loses the
        in-memory log, still leaves the steps reached."""
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self.live = open(path, "a", encoding="utf-8")
        except OSError:
            self.live = None

    def _add(self, level, s):
        rec = f"{time.strftime('%H:%M:%S')} +{time.time() - self.t0:7.2f}s {level:<5} {s}"
        self.records.append(rec)
        if self.live is not None:
            try:
                self.live.write(rec + "\n")
                self.live.flush()
            except (OSError, ValueError):
                self.live = None

    def debug(self, s):
        self._add("DEBUG", s)

    def info(self, s):
        print("dr2:", s, flush=True)
        self._add("INFO", s)
        self.lines.append(s)

    def warn(self, s):
        print("dr2: WARNING:", s, flush=True)
        self._add("WARN", s)
        self.warnings.append(s)
        self.lines.append("WARNING: " + s)

    def error(self, s):
        print("dr2: ERROR:", s, flush=True)
        self._add("ERROR", s)
        self.errors.append(s)
        self.lines.append("ERROR: " + s)

    def mark(self, name):
        """Starts a new step; logs how long the previous one took."""
        now = time.time()
        if getattr(self, "_last", None):
            self.debug(f"== {self._last[0]} done in {now - self._last[1]:.2f} s")
        if name:
            self.debug(f"== {name}")
        self._last = (name, now) if name else None

    def step(self, name):
        log = self

        class _Step:
            def __enter__(self):
                self.t = time.time()
                log.debug(f"== {name}: start")

            def __exit__(self, et, ev, tb):
                log.debug(f"== {name}: {'FAILED' if et else 'done'} in {time.time() - self.t:.2f} s")
                return False
        return _Step()

    def file(self, path):
        """Records a written file and its size."""
        try:
            size = os.path.getsize(path)
        except OSError:
            size = -1
        self.files.append((path, size))
        self.debug(f"wrote {path} ({size:,} bytes)")

    def environment(self, context, settings, argv):
        import platform
        self.debug(f"exporter {'.'.join(map(str, bl_info['version']))}, {__file__}")
        self.debug(f"Blender {bpy.app.version_string} ({bpy.app.build_hash.decode() if isinstance(bpy.app.build_hash, bytes) else bpy.app.build_hash}), "
                   f"Python {sys.version.split()[0]}, numpy {np.__version__}, {platform.platform()}")
        self.debug(f"blend file: {bpy.data.filepath or '(unsaved)'}; background: {bpy.app.background}; argv: {argv}")
        us = context.scene.unit_settings
        self.debug(f"scene '{context.scene.name}': unit system {us.system}, scale_length {us.scale_length}, "
                   f"{len(context.scene.objects)} objects, {len(bpy.data.materials)} materials, {len(bpy.data.images)} images")
        for p in settings.bl_rna.properties:
            if p.identifier == "rna_type":
                continue
            v = getattr(settings, p.identifier)
            self.debug(f"setting {p.identifier} = {v.name if hasattr(v, 'name') else v!r}")

    def write(self, root):
        """Writes logs/export_<time>.log (everything) and export_report.txt; returns the log path."""
        os.makedirs(os.path.join(root, "logs"), exist_ok=True)
        path = os.path.join(root, "logs", time.strftime("export_%Y%m%d_%H%M%S.log", time.localtime(self.t0)))
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(self.records) + "\n")
            f.write(f"\n{len(self.warnings)} warning(s), {len(self.errors)} error(s), {time.time() - self.t0:.1f} s\n")
            for p, s in self.files:
                f.write(f"file {s:>12,} {p}\n")
        with open(os.path.join(root, "export_report.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(self.lines) + f"\n\nfull debug log: {path}\n")
        print("dr2: debug log:", path)
        return path

    def write_named(self, out_dir, prefix):
        """Writes <out_dir>/logs/<prefix>_<time>.log; returns the path."""
        d = os.path.join(out_dir, "logs")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, time.strftime(f"{prefix}_%Y%m%d_%H%M%S.log", time.localtime(self.t0)))
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(self.records) + f"\n\n{len(self.warnings)} warning(s), {len(self.errors)} error(s), "
                    f"{time.time() - self.t0:.1f} s\n")
        print("dr2: debug log:", path)
        self.path = path
        return path

    def write_import(self, ir_dir):
        """Writes <ir>/logs/import_<time>.log (or Blender's temp folder); returns the path."""
        d = os.path.join(bpy.path.abspath(ir_dir), "logs") if ir_dir and os.path.isdir(bpy.path.abspath(ir_dir)) else bpy.app.tempdir
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, time.strftime("import_%Y%m%d_%H%M%S.log", time.localtime(self.t0)))
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(self.records) + f"\n\n{len(self.warnings)} warning(s), {len(self.errors)} error(s), "
                    f"{time.time() - self.t0:.1f} s\n")
        print("dr2: debug log:", path)
        self.path = path
        return path


# ---- import -------------------------------------------------------------------------------------------------------

def _import_glb(path, collection, log):
    """glTF import into a collection; returns the new objects. The importer converts glTF +Y up to Blender +Z up, the
    exact inverse of this exporter's axis mapping."""
    before = set(bpy.data.objects)
    bpy.ops.import_scene.gltf(filepath=path)
    new = [o for o in bpy.data.objects if o not in before]
    for o in new:
        for c in list(o.users_collection):
            c.objects.unlink(o)
        collection.objects.link(o)
    log.debug(f"imported {os.path.basename(path)}: {len(new)} objects, "
              f"{sum(len(o.data.polygons) for o in new if o.type == 'MESH')} faces")
    return new


# ---- dr2mesh: DR2's render meshes with every vertex stream ----------------------------------------------------------
#
# dr2-extract stage-ir --mesh-format raw|both writes render/<kind>.dr2mesh.json + .bin (RawMesh.cs in dr2-extract):
# per mesh, primitives (one per DR2 render instance) with their material (DR2 shader id), uint32 triangles and every
# vertex stream as DR2 stores it (little-endian; Vertex and Normal in DR2 world space). Blender gets all of it:
#   - every stream as a point attribute named <RenderType><ordinal>: Color0, ST0, ST1, ST2, Normal0, Tangent0...,
#     floats as stored, uint_color_argb as its bytes 0..255 in stored order (A R G B);
#   - what the glTF path gave, so the rest of the importer works the same: colour attribute "Color" (R G B A / 255
#     of the first Color stream) and UV maps UVMap, UVMap.001... from the ST streams (each 4-component stream gives
#     two: xy, zw), with v flipped like glTF (Blender v = 1 - DR2 v);
#   - DR2's normals as custom normals.

DR2MESH_DTYPES = {"f4": "<f4", "f2": "<f2", "u1": "u1", "i1": "i1", "u2": "<u2", "i2": "<i2", "u4": "<u4", "i4": "<i4"}


def _dr2_unique_parts(prims, buf):
    """The parts of one dr2mesh mesh without exact repeats (same material, every vertex stream and indices, byte for byte):
    dr2-extract writes a part twice when two render nodes of a PSSG template use the same data (seen on DR2's helicopter:
    its drawn LOD node and its "_physics" node). Returns (parts, parts dropped, their triangles)."""
    seen, out, dropped, tris = set(), [], 0, 0
    for p in prims:
        parts = [p["material"].encode("utf-8"), str(p["vertex_count"]).encode()]
        for s_ in p["streams"]:
            parts.append(repr((s_["render_type"], s_["ordinal"], s_.get("data_type"), s_.get("dtype"), s_.get("components"),
                               bool(s_.get("skipped")))).encode())
            if not s_.get("skipped"):
                size = p["vertex_count"] * s_["components"] * np.dtype(DR2MESH_DTYPES[s_["dtype"]]).itemsize
                parts.append(buf[s_["offset"]:s_["offset"] + size].tobytes())
        ix = p["indices"]
        size = p["triangle_count"] * 3 * np.dtype(DR2MESH_DTYPES[ix["dtype"]]).itemsize
        parts.append(buf[ix["offset"]:ix["offset"] + size].tobytes())
        key = tuple(parts)
        if key in seen:
            dropped += 1
            tris += p["triangle_count"]
        else:
            seen.add(key)
            out.append(p)
    return out, dropped, tris


def _load_dr2mesh(json_path, collection, log):
    """Builds one Blender object per mesh of a dr2mesh file into collection; returns the objects."""
    meta = json.load(open(json_path, encoding="utf-8"))
    if meta.get("format") != "dr2mesh/1":
        raise ExportError(f"{json_path}: format {meta.get('format')!r}, expected dr2mesh/1")
    bin_path = os.path.join(os.path.dirname(json_path), meta["bin"])
    size = os.path.getsize(bin_path)
    if meta.get("bin_bytes") not in (None, size):
        raise ExportError(f"{bin_path}: {size} bytes, the json says {meta['bin_bytes']} (incomplete extraction?)")
    buf = np.memmap(bin_path, dtype=np.uint8, mode="r")

    def array(offset, dtype, count, comps):
        a = np.frombuffer(buf, dtype=np.dtype(DR2MESH_DTYPES[dtype]), count=count * comps, offset=int(offset))
        return a.reshape(count, comps) if comps > 1 else a.reshape(count, 1)

    materials = {}
    layouts = {}
    objs = []
    dup = [0, 0, 0]                    # meshes with repeated parts, parts dropped, their triangles
    zero_normals = [0, 0]              # meshes with a vertex whose DR2 normal is zero, such vertices
    for m in meta["meshes"]:
        prims = [p for p in m["primitives"] if p["vertex_count"] and p["triangle_count"]]
        if os.path.basename(json_path).startswith("objects."):
            prims, n_dup, t_dup = _dr2_unique_parts(prims, buf)
            if n_dup:
                dup[0] += 1
                dup[1] += n_dup
                dup[2] += t_dup
        if not prims:
            continue
        nv = sum(p["vertex_count"] for p in prims)
        nt = sum(p["triangle_count"] for p in prims)
        co = np.zeros((nv, 3), np.float32)
        tris = np.empty((nt, 3), np.int32)
        mat_of_tri = np.empty(nt, np.int32)
        slot_names = []
        streams = {}                       # (render_type, ordinal) -> (float32 array (nv, comps), data_type)
        # a stream can have more components in one primitive than another (ST1 float2 vs float4 on trees): the
        # attribute gets the most, missing components stay 0
        width = {}
        for p in prims:
            for s in p["streams"]:
                if not s.get("skipped"):
                    key = (s["render_type"], s["ordinal"])
                    width[key] = max(width.get(key, 0), s["components"])
        v0 = t0 = 0
        for p in prims:
            n, t = p["vertex_count"], p["triangle_count"]
            tris[t0:t0 + t] = array(p["indices"]["offset"], p["indices"]["dtype"], t, 3) + v0
            if p["material"] not in slot_names:
                slot_names.append(p["material"])
            mat_of_tri[t0:t0 + t] = slot_names.index(p["material"])
            for s in p["streams"]:
                if s.get("skipped"):
                    continue
                key = (s["render_type"], s["ordinal"])
                data = array(s["offset"], s["dtype"], n, s["components"]).astype(np.float32)
                if key not in streams:
                    streams[key] = (np.zeros((nv, width[key]), np.float32), s["data_type"])
                streams[key][0][v0:v0 + n, :data.shape[1]] = data
            layouts.setdefault(tuple((s["render_type"], s["ordinal"], s["data_type"]) for s in p["streams"]), 0)
            v0 += n
            t0 += t
        if ("Vertex", 0) not in streams:
            log.warn(f"{m['name']}: no Vertex stream; skipped")
            continue
        pos = streams[("Vertex", 0)][0]
        co[:] = np.stack([pos[:, 0], -pos[:, 2], pos[:, 1]], axis=1)       # DR2 (x, y up, z) -> Blender (x, -z, y)

        # distance-tree sprites (tracksplit / trees.pssg *_distance_trees): the four vertices of a quad share one position (the
        # quad's centre) and ST1.xy holds the corner's offset in metres; DR2's vertex shader turns the quad to face the camera.
        # Not possible in a static scene: two crossed vertical quads per sprite instead (one along X, one along Y).
        st1 = streams.get(("ST", 1))
        if (st1 is not None and st1[0].shape[1] == 2 and nv % 4 == 0 and nt * 2 == nv and np.abs(st1[0]).max() > 2.0
                and np.array_equal(co[0::4], co[1::4]) and np.array_equal(co[0::4], co[2::4]) and np.array_equal(co[0::4], co[3::4])):
            off = st1[0]
            co2 = co.copy()
            co[:, 0] += off[:, 0]
            co[:, 2] += off[:, 1]
            co2[:, 1] += off[:, 0]
            co2[:, 2] += off[:, 1]
            co = np.concatenate([co, co2])
            tris = np.concatenate([tris, tris + nv])
            mat_of_tri = np.concatenate([mat_of_tri, mat_of_tri])
            streams = {k: (np.concatenate([d, d]), dt) for k, (d, dt) in streams.items()}
            nv, nt = nv * 2, nt * 2

        me = bpy.data.meshes.new(m["name"])
        me.vertices.add(nv)
        me.vertices.foreach_set("co", co.ravel())
        me.loops.add(nt * 3)
        me.loops.foreach_set("vertex_index", tris.ravel())
        me.polygons.add(nt)
        me.polygons.foreach_set("loop_start", np.arange(0, nt * 3, 3, dtype=np.int32))
        me.polygons.foreach_set("material_index", mat_of_tri)
        me.update(calc_edges=True)
        for name in slot_names:
            if name not in materials:
                mat = bpy.data.materials.new(name)          # a new one per file: shader ids repeat across DR2 files
                if mat.node_tree is None and hasattr(mat, "use_nodes"):
                    mat.use_nodes = True
                bsdf = next((nd for nd in mat.node_tree.nodes if nd.type == "BSDF_PRINCIPLED"), None)
                if bsdf is not None:
                    bsdf.inputs["Metallic"].default_value = 0.0
                    bsdf.inputs["Roughness"].default_value = 0.9
                mat["dr2_shader"] = name
                materials[name] = mat
            me.materials.append(materials[name])

        loop_v = tris.ravel()
        uv_count = 0
        uv_layout = {}                     # "ST<n>.xy" / "ST<n>.zw" -> the UV map made from it
        for (rt, ordinal), (data, dtype_name) in sorted(streams.items(), key=lambda kv: (kv[0][0], kv[0][1])):
            if (rt, ordinal) == ("Vertex", 0):
                continue
            comps = data.shape[1]
            if rt == "Normal" and ordinal == 0 and comps >= 3:
                data = np.stack([data[:, 0], -data[:, 2], data[:, 1]], axis=1)
            kind = {1: "FLOAT", 2: "FLOAT2", 3: "FLOAT_VECTOR", 4: "FLOAT_COLOR"}[min(comps, 4)]
            a = me.attributes.new(f"{rt}{ordinal}", kind, "POINT")
            field = {"FLOAT": "value", "FLOAT2": "vector", "FLOAT_VECTOR": "vector", "FLOAT_COLOR": "color"}[kind]
            a.data.foreach_set(field, np.ascontiguousarray(data[:, :4]).ravel())
            if rt == "Color" and "Color" not in me.color_attributes:
                rgba = data[:, [1, 2, 3, 0]] / 255.0 if dtype_name == "uint_color_argb" else data[:, :4]
                ca = me.color_attributes.new("Color", "FLOAT_COLOR", "POINT")
                ca.data.foreach_set("color", np.ascontiguousarray(rgba, np.float32).ravel())
            if rt == "ST" and dtype_name != "uint_color_argb":
                for half in ((0, 1), (2, 3)) if comps == 4 else ((0, 1),) if comps == 2 else ():
                    if uv_count >= 8:
                        break
                    uv = data[loop_v][:, list(half)].copy()
                    uv[:, 1] = 1.0 - uv[:, 1]
                    layer = me.uv_layers.new(name="UVMap" if uv_count == 0 else f"UVMap.{uv_count:03d}")
                    layer.data.foreach_set("uv", uv.ravel())
                    uv_layout[f"{rt}{ordinal}.{'xy' if half[0] == 0 else 'zw'}"] = layer.name
                    if uv_count == 0:
                        # a new layer is only the *active* one (what Solid view shows); EEVEE and Cycles give an Image
                        # Texture node with no UV input the active *render* layer, and without one it samples a
                        # single texel for the whole face (flat leaves, flat ground in Material Preview)
                        layer.active_render = True
                    uv_count += 1
        for name in slot_names:            # kept only where every mesh of the material agrees
            prev = materials[name].get("dr2_uv_layout")
            keep = uv_layout if prev is None else {k: v for k, v in json.loads(prev).items() if uv_layout.get(k) == v}
            materials[name]["dr2_uv_layout"] = json.dumps(keep)
        if ("Normal", 0) in streams:
            n = streams[("Normal", 0)][0]
            n = np.stack([n[:, 0], -n[:, 2], n[:, 1]], axis=1)
            ln = np.linalg.norm(n, axis=1, keepdims=True)
            ok = ln[:, 0] > 1e-6
            if ok.any():
                # DR2 stores a zero normal on a few vertices (mostly the contact-shadow patches): those get the normal
                # Blender computes from the geometry (user's decision 2026-12-03); a zero vector asks for exactly that
                me.polygons.foreach_set("use_smooth", np.ones(nt, bool))
                me.normals_split_custom_set_from_vertices(np.where(ok[:, None], n / np.where(ok[:, None], ln, 1.0), 0.0).tolist())
                if not ok.all():
                    zero_normals[0] += 1
                    zero_normals[1] += int((~ok).sum())
        o = bpy.data.objects.new(m["name"], me)
        o["dr2_mesh"] = m["name"]
        collection.objects.link(o)
        objs.append(o)
    if zero_normals[1]:
        before = list(bpy.context.scene.get("dr2_zero_normals") or [0, 0])
        bpy.context.scene["dr2_zero_normals"] = [before[0] + zero_normals[0], before[1] + zero_normals[1]]
        log.info(f"{os.path.basename(json_path)}: DR2 stores a zero normal on {zero_normals[1]} vertices of {zero_normals[0]} "
                 "meshes; those take the computed normal")
    if os.path.basename(json_path).startswith("objects."):
        bpy.context.scene["dr2_duplicate_parts"] = dup
        if dup[1]:
            log.info(f"objects: {dup[1]} repeated mesh parts dropped ({dup[2]} triangles, {dup[0]} meshes): identical in "
                     "material, every vertex stream and indices")
    for lay in layouts:
        log.debug(f"{os.path.basename(json_path)}: vertex streams " + ", ".join(f"{rt}{o}:{dt}" for rt, o, dt in lay))
    log.debug(f"loaded {os.path.basename(json_path)}: {len(objs)} meshes, "
              f"{sum(len(o.data.polygons) for o in objs)} triangles, {len(materials)} materials")
    return objs


def _import_render(ir_dir, kind, collection, log):
    """render/<kind>: the dr2mesh dump when there is one (every DR2 vertex stream), else the glTF file."""
    raw = os.path.join(ir_dir, "render", kind + ".dr2mesh.json")
    glb = os.path.join(ir_dir, "render", kind + ".glb")
    if os.path.isfile(raw):
        before = set(collection.objects)
        try:
            return _load_dr2mesh(raw, collection, log)
        except Exception as e:
            import traceback
            log.warn(f"{os.path.basename(raw)} could not be loaded ({type(e).__name__}: {e})"
                     + ("; using the .glb instead" if os.path.isfile(glb) else ""))
            log.debug(traceback.format_exc())
            for o in list(collection.objects):
                if o not in before:
                    bpy.data.objects.remove(o)
    if os.path.isfile(glb) and os.path.getsize(glb) > 0:
        return _import_glb(glb, collection, log)
    return []


def _ir_texture(ir_dir, ref, log):
    """Blender image for a materials.json texture reference ('file.pssg#name.dds' or 'name.dds'), None if absent."""
    name = os.path.splitext(ref.split("#")[-1])[0]
    for fn in (name + ".dds", name + "_slice0.dds"):
        p = os.path.join(ir_dir, "textures", fn)
        if os.path.isfile(p):
            try:
                return bpy.data.images.load(p, check_existing=True)
            except RuntimeError as e:
                log.debug(f"texture {fn}: Blender cannot load it ({e})")
                return None
    log.debug(f"texture {name}: not in textures/")
    return None


# DR2 is a Direct3D engine: its normal maps' green channel points down the image (DirectX convention). Blender and
# UsdPreviewSurface expect it up, so every DR2 normal map is read with green inverted.
DR2_NORMAL_GREEN_DOWN = True


def _dr2_normal_image(img, ir_dir, log, layout=None):
    """A DR2 normal map as a plain tangent-space RGB image (x, y, z in R, G, B; green still DirectX), or None when it
    is flat (DR2's 4x4 stand-ins). DR2 stores normal maps three ways: RGB, DXT5nm (x in alpha, y in green) and two
    channels (x, y; z rebuilt). The last two are converted once to textures/normal_rgb/<name>.png.
    layout="ag": the caller's shader was read and takes x from alpha and y from green, so nothing is guessed (needed for
    Argentina's rock_detail_n, whose red, green and blue all hold y: the guess would take that for x too)."""
    if img is None:
        return None
    img.colorspace_settings.name = "Non-Color"
    enc = img.get("dr2_normal_enc")
    suffix = ""
    if layout is not None:
        enc, suffix = layout, f"_{layout}"
    if enc is None:
        n = img.size[0] * img.size[1]
        if n == 0:
            return None
        px = np.empty(n * 4, np.float32)
        img.pixels.foreach_get(px)
        px = px.reshape(-1, 4)[::max(1, n // 65536)]
        std, mean = px.std(axis=0), px.mean(axis=0)
        if std.max() < 0.01:
            enc = "flat"
        elif std[3] > 0.04 and std[0] < 0.04:
            enc = "ag"
        elif mean[2] > 0.55:
            enc = "rgb"
        else:
            enc = "rg"
        img["dr2_normal_enc"] = enc
        log.debug(f"normal map {img.name}: {enc} (mean {np.round(mean, 2).tolist()}, spread {np.round(std, 2).tolist()})")
    if enc == "flat":
        return None
    if enc == "rgb":
        return img
    out_dir = os.path.join(ir_dir, "textures", "normal_rgb")
    path = os.path.join(out_dir, os.path.splitext(img.name)[0] + suffix + ".png")
    src = bpy.path.abspath(img.filepath)
    if not (os.path.isfile(path) and (not os.path.isfile(src) or os.path.getmtime(path) >= os.path.getmtime(src))):
        os.makedirs(out_dir, exist_ok=True)
        w, h = img.size
        px = np.empty(w * h * 4, np.float32)
        img.pixels.foreach_get(px)
        px = px.reshape(-1, 4)
        x, y = (px[:, 3], px[:, 1]) if enc == "ag" else (px[:, 0], px[:, 1])
        xs, ys = x * 2 - 1, y * 2 - 1
        z = np.sqrt(np.clip(1 - xs * xs - ys * ys, 0, 1)) * 0.5 + 0.5
        out = np.stack([x, y, z, np.ones_like(x)], axis=1).astype(np.float32)
        tmp = bpy.data.images.new("dr2_normal_tmp", w, h, alpha=False)
        try:
            tmp.colorspace_settings.name = "Non-Color"
            tmp.pixels.foreach_set(out.reshape(-1))
            tmp.filepath_raw = path
            tmp.file_format = "PNG"
            tmp.save()
        finally:
            bpy.data.images.remove(tmp)
        log.debug(f"normal map {img.name}: {enc} converted to {path}")
    conv = bpy.data.images.load(path, check_existing=True)
    conv.colorspace_settings.name = "Non-Color"
    conv["dr2_normal_enc"] = "rgb"
    return conv


# DR2's object_normdetail pixel shader:
#   albedo = TDiffuseAlphaMap(uv) * TDetailDiffuseMap(uv * s) * 4.594793          (4.594793 = 2 ** 2.2)
#   normal = reoriented normal mapping of TDetailNormalMap(uv * s) onto TNormalMap(uv)
# its vertex shader: s = g_globalDetailScale * g_detailScale * detailUVScale. detailUVScale is the material's; the two
# globals are set by the game at run time and were not found: both taken as 1 (assumption approved 2026-12-03).
DR2_DETAIL_GAIN = 4.594793

# DR2's ground and distant-terrain pixel shaders (terrain_array, terrain_road, terrain_wsm_*, terrain_infield, terrain_rockbank,
# terrain_track_vista_d4*): albedo x (colour map x TColourMapChannelScale + TColourMapChannelMin)
# x 4.594793, and 0.96 later in the lighting. The colour map is sampled from an sRGB texture, so it is linear by then.
DR2_CM_GAIN = DR2_DETAIL_GAIN * 0.96
DR2_SRGB_DXGI = {29, 72, 75, 78, 91, 93, 99}             # the _SRGB DXGI formats


def _dr2_dds_colorspace(path):
    """The colour space DR2 samples a texture in, from its DDS header: "sRGB" for an _SRGB DXGI format, else "Non-Color"."""
    with open(path, "rb") as f:
        head = f.read(148)
    if head[:4] != b"DDS ":
        raise ExportError(f"{path}: not a DDS file")
    if head[84:88] != b"DX10":                            # the legacy header has no sRGB formats
        return "Non-Color"
    return "sRGB" if int.from_bytes(head[128:132], "little") in DR2_SRGB_DXGI else "Non-Color"


def _dr2_cm_decode(ir_dir, ref):
    """{"scale": rgb, "min": rgb, "stored": bool} of a colour map: its PNTEXTURESCALING object, else scale 1 and min 0 (the
    track's PSSG has none; assumption approved 2026-12-04, valid for every DR2 stage)."""
    p = os.path.join(ir_dir, "textures", "texture_scaling.json")
    if not os.path.isfile(p):
        raise ExportError(f"{p} is missing (run dr2-extract stage-textures again): the colour maps cannot be decoded")
    sc = _texture_scaling(ir_dir, ref)
    if sc:
        return {"scale": [float(v) for v in sc["scale"][:3]], "min": [float(v) for v in sc["min"][:3]], "stored": True}
    return {"scale": [1.0] * 3, "min": [0.0] * 3, "stored": False}


def _dr2_cm_factor(b, column, colour, decode):
    """The node socket (colour map, linear) x scale + min, x DR2_CM_GAIN: what DR2 multiplies the albedo by."""
    mad = b.node("ShaderNodeVectorMath", column, operation="MULTIPLY_ADD")
    mad.inputs[1].default_value = [v * DR2_CM_GAIN for v in decode["scale"]]
    mad.inputs[2].default_value = [v * DR2_CM_GAIN for v in decode["min"]]
    b.nt.links.new(colour, mad.inputs[0])
    return mad.outputs[0]


def _object_detail(m, bsdf, texs, constants, ir_dir, log):
    """Adds DR2's repeated detail colour and normal maps to an object_normdetail material (after _object_maps). The nodes
    are labelled dr2_detail and dr2_detail_normal; the scale is kept as m['dr2_detail_scale']. In Blender UV (v up) DR2's
    uv * s is (s u, s v + 1 - s)."""
    nt = m.node_tree
    refs = {t.get("parameter"): t.get("texture") for t in texs}
    if "TDetailDiffuseMap" not in refs or "TDetailNormalMap" not in refs:
        raise ExportError(f"material {m.name}: object_normdetail without both detail maps")
    if "detailUVScale" not in (constants or {}):
        raise ExportError(f"material {m.name}: object_normdetail without detailUVScale")
    scale = float(constants["detailUVScale"])
    colour = _ir_texture(ir_dir, refs["TDetailDiffuseMap"], log)
    normal = _dr2_normal_image(_ir_texture(ir_dir, refs["TDetailNormalMap"], log), ir_dir, log, layout="ag")
    if colour is None:
        raise ExportError(f"material {m.name}: detail texture {refs['TDetailDiffuseMap']} not in textures/")
    colour.colorspace_settings.name = "sRGB"
    x, y = bsdf.location.x - 1300, bsdf.location.y

    def node(kind, dx, dy, label=None, **props):
        n = nt.nodes.new(kind)
        n.location = (x + dx, y + dy)
        for k, v in props.items():
            setattr(n, k, v)
        if label:
            n.label = n.name = label
        return n

    def vmath(op, dx, dy, *inputs):
        n = node("ShaderNodeVectorMath", dx, dy, operation=op)
        for i, v in enumerate(inputs):
            sock = n.inputs["Scale"] if op == "SCALE" and i == 1 else n.inputs[i]
            if hasattr(v, "is_linked"):
                nt.links.new(v, sock)
            else:
                sock.default_value = v
        return n.outputs["Value" if op == "DOT_PRODUCT" else "Vector"]

    uvmap = node("ShaderNodeUVMap", 0, -600, uv_map="UVMap")
    uv = vmath("MULTIPLY_ADD", 180, -600, uvmap.outputs["UV"], (scale, scale, 1.0), (0.0, 1.0 - scale, 0.0))
    tex = node("ShaderNodeTexImage", 400, 250, "dr2_detail", image=colour)
    nt.links.new(uv, tex.inputs["Vector"])
    base = bsdf.inputs["Base Color"].links[0].from_socket
    mul = vmath("MULTIPLY", 720, 100, base, tex.outputs["Color"])
    nt.links.new(vmath("SCALE", 900, 100, mul, DR2_DETAIL_GAIN), bsdf.inputs["Base Color"])
    if normal is not None:
        dtex = node("ShaderNodeTexImage", 400, -600, "dr2_detail_normal", image=normal)
        nt.links.new(uv, dtex.inputs["Vector"])

        def decoded(colour_socket, dx, dy):
            """-1..1 vector of a stored DR2 normal colour, green turned up as Blender expects."""
            v = vmath("MULTIPLY_ADD", dx, dy, colour_socket, (2.0, 2.0, 2.0), (-1.0, -1.0, -1.0))
            if DR2_NORMAL_GREEN_DOWN:
                v = vmath("MULTIPLY", dx + 160, dy, v, (1.0, -1.0, 1.0))
            return v

        base_node = nt.nodes.get("dr2_normal")
        n1 = decoded(base_node.outputs["Color"], 720, -800) if base_node else None
        n2 = decoded(dtex.outputs["Color"], 720, -600)
        if n1 is None:
            combined = n2
        else:
            t = vmath("ADD", 1060, -800, n1, (0.0, 0.0, 1.0))
            u = vmath("MULTIPLY", 1060, -600, n2, (-1.0, -1.0, 1.0))
            sep = node("ShaderNodeSeparateXYZ", 1060, -950)
            nt.links.new(t, sep.inputs[0])
            ratio = node("ShaderNodeMath", 1240, -950, operation="DIVIDE")
            nt.links.new(vmath("DOT_PRODUCT", 1240, -750, t, u), ratio.inputs[0])
            nt.links.new(sep.outputs[2], ratio.inputs[1])
            combined = vmath("SUBTRACT", 1420, -800, vmath("SCALE", 1240, -850, t, ratio.outputs[0]), u)
        packed = vmath("MULTIPLY_ADD", 1600, -800, vmath("NORMALIZE", 1420, -950, combined), (0.5, 0.5, 0.5), (0.5, 0.5, 0.5))
        nm = nt.nodes.get("dr2_detail_normalmap") or next((n for n in nt.nodes if n.type == "NORMAL_MAP"), None)
        if nm is None:
            nm = node("ShaderNodeNormalMap", 1780, -800)
        nt.links.new(packed, nm.inputs["Color"])
        nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])
    m["dr2_detail_scale"] = scale
    log.debug(f"material {m.name}: detail maps {colour.name} / {normal.name if normal else '(flat normal)'} x{scale:g}")


DR2_SHEAR_COS = 0.01                   # axes of a placement matrix further from 90 degrees than this count as sheared


def _dr2_map_uv(group, param):
    """The ST stream DR2's shaders read a map with, for the shader groups the extracted stages use; None where the shader does not read it at a fixed
    stream (it does not sample it, or animates the coordinates). A group not covered stops the conversion."""
    g = _dr2_group_key(group)
    if g == "object_teardrop_flag_norm" and param in ("TNormalMap", "TOcclusionMap"):
        return None                        # the flag's ripple normal runs on computed coordinates; occlusion is not sampled
    if param in ("TNormalMap", "TSpecularMap"):
        return "ST0.xy"
    if param == "TEmissiveMap":
        return "ST1.xy" if g == "object_animemis" else "ST0.xy"        # animemis: ST1, scrolled in time by DR2
    if param == "TOcclusionMap" and g.startswith("object"):
        return "ST1.xy"
    if param == "TAmbientOcclusionMap" and g.startswith("decal_ao"):
        return "ST0.zw"
    raise ExportError(f"shader group {group}: the UV stream of {param} has not been read from DR2's shader")


def _dr2_stream_uv_map(m, stream, what):
    """The Blender UV map holding a DR2 stream half on every mesh of material m."""
    layer = json.loads(m.get("dr2_uv_layout") or "{}").get(stream)
    if layer is None:
        raise ExportError(f"material {m.name}: {what} is read on {stream}, which its meshes do not all carry")
    return layer


def _object_maps(m, bsdf, texs, ir_dir, log, kinds=("normal", "pbr", "occlusion", "emissive"), group=""):
    """DR2's other maps on a material's Principled BSDF, each on the UV stream DR2's shader reads it with (_dr2_map_uv):
    normal (TNormalMap),
    PBR (TSpecularMap: green = roughness, blue = metalness, as DR2's object_* and decal pixel shaders read it; red is
    not connected), emissive (TEmissiveMap) and occlusion (TOcclusionMap,
    TAmbientOcclusionMap). Principled has no occlusion input: that map is a node labelled dr2_occlusion, read by the
    USD export. Every map node is labelled dr2_<kind>. Returns the kinds added."""
    nt = m.node_tree
    params = {"normal": ("TNormalMap",), "pbr": ("TSpecularMap",),
              "occlusion": ("TOcclusionMap", "TAmbientOcclusionMap"), "emissive": ("TEmissiveMap",)}
    added = []
    for kind in kinds:
        param, ref = next(((p, t["texture"]) for p in params[kind] for t in texs if t.get("parameter") == p), (None, None))
        stream = _dr2_map_uv(group, param) if param else None
        if param and stream is None:
            m[f"dr2_{kind}_not_connected"] = param
            continue
        img = _ir_texture(ir_dir, ref, log) if ref else None
        if img is None:
            if ref and kind == "pbr":
                m["dr2_spec_unread"] = ref.split("#")[-1]
            continue
        if kind == "normal":
            img = _dr2_normal_image(img, ir_dir, log)
            if img is None:
                continue
        else:
            img.colorspace_settings.name = "sRGB" if kind == "emissive" else "Non-Color"
        tex = nt.nodes.new("ShaderNodeTexImage")
        tex.image = img
        tex.label = tex.name = f"dr2_{kind}"
        tex.location = (bsdf.location.x - 700, bsdf.location.y - 300 - 280 * len(added))
        if stream != "ST0.xy":
            uvn = nt.nodes.new("ShaderNodeUVMap")
            uvn.uv_map = _dr2_stream_uv_map(m, stream, param)
            uvn.location = (tex.location.x - 220, tex.location.y)
            nt.links.new(uvn.outputs["UV"], tex.inputs["Vector"])
        if kind == "normal":
            sep = nt.nodes.new("ShaderNodeSeparateXYZ")
            comb = nt.nodes.new("ShaderNodeCombineXYZ")
            nm = nt.nodes.new("ShaderNodeNormalMap")
            for k, n in enumerate((sep, comb, nm)):
                n.location = (tex.location.x + 300 + 160 * k, tex.location.y)
            nt.links.new(tex.outputs["Color"], sep.inputs[0])
            nt.links.new(sep.outputs[0], comb.inputs[0])
            nt.links.new(sep.outputs[2], comb.inputs[2])
            if DR2_NORMAL_GREEN_DOWN:
                inv = nt.nodes.new("ShaderNodeMath")
                inv.operation = "SUBTRACT"
                inv.inputs[0].default_value = 1.0
                inv.location = (comb.location.x - 80, comb.location.y - 120)
                nt.links.new(sep.outputs[1], inv.inputs[1])
                nt.links.new(inv.outputs[0], comb.inputs[1])
            else:
                nt.links.new(sep.outputs[1], comb.inputs[1])
            nt.links.new(comb.outputs[0], nm.inputs["Color"])
            nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])
        elif kind == "pbr":
            sep = nt.nodes.new("ShaderNodeSeparateColor")
            sep.location = (tex.location.x + 300, tex.location.y)
            nt.links.new(tex.outputs["Color"], sep.inputs[0])
            nt.links.new(sep.outputs[1], bsdf.inputs["Roughness"])
            nt.links.new(sep.outputs[2], bsdf.inputs["Metallic"])
            m["dr2_rough_source"] = "TSpecularMap.G"
        elif kind == "emissive":
            sock = bsdf.inputs.get("Emission Color") or bsdf.inputs.get("Emission")
            if sock is not None:
                nt.links.new(tex.outputs["Color"], sock)
                if bsdf.inputs.get("Emission Strength") is not None:
                    bsdf.inputs["Emission Strength"].default_value = 1.0
        added.append(kind)
    if added:
        log.debug(f"material {m.name}: {', '.join(added)} map(s)")
    return added


def _set_transparent(m, blended=False):
    """Alpha clip (foliage) or alpha blend (decals) in both EEVEE generations."""
    if hasattr(m, "surface_render_method"):                     # Blender 4.2+
        m.surface_render_method = "BLENDED" if blended else "DITHERED"
    if hasattr(m, "blend_method"):
        try:
            m.blend_method = "BLEND" if blended else "CLIP"
        except TypeError:
            pass


def _clean_gltf_material(m, log):
    """Undoes two glTF importer defaults that are wrong for DR2 meshes: Metallic 1 (glTF's default metallicFactor) and
    COLOR_0 wired into Base Color. DR2's vertex colours are data, not colour: on the terrain they are the texture-layer
    numbers (shown as pink/blue), on other shaders tints or AO."""
    nt = m.node_tree
    if nt is None:
        return
    bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf is None:
        return
    bsdf.inputs["Metallic"].default_value = 0.0
    for link in list(bsdf.inputs["Base Color"].links):
        if link.from_node.type in ("VERTEX_COLOR", "ATTRIBUTE"):
            nt.links.remove(link)
            log.debug(f"material {m.name}: vertex colour unlinked from Base Color")


def _log_shader_groups(materials_json, objs, log):
    """One line per shader group in a render .glb: how many materials and triangles, and the texture parameters of one
    of them, so an import log shows which DR2 shaders a stage uses."""
    if not os.path.isfile(materials_json):
        return
    used = {re.sub(r"\.\d{3}$", "", s.material.name) for o in objs for s in o.material_slots if s.material}
    groups = {}
    for e in json.load(open(materials_json, encoding="utf-8")):
        g = groups.setdefault(e.get("shader_group") or "?", {"n": 0, "tris": 0, "imported": 0, "example": e})
        g["n"] += 1
        g["tris"] += int(e.get("triangles") or 0)
        g["imported"] += e["name"] in used
    for name, g in sorted(groups.items(), key=lambda kv: -kv[1]["tris"]):
        ex = g["example"]
        log.info(f"{os.path.basename(materials_json)}: shader {name}: {g['n']} materials ({g['imported']} in the scene), "
                 f"{g['tris']} triangles; e.g. {ex['name']}: "
                 + ", ".join(f"{t['parameter']}={t['texture'].split('#')[-1]}" for t in ex.get("textures") or [])
                 + (f"; {len(ex['constants'])} constants" if ex.get("constants") else ""))


def _contact_shadow(m, ir_dir, texs, log):
    """contactao.fx: the soft dark patch DR2 draws on the ground under trees, houses and posts. Its only texture is the
    occlusion, in its colour (white = none) or in its alpha (see _contact_shadow_channel); drawn as black with the shadow
    as opacity. Without a usable texture the patch is hidden.
    Returns 1 if the texture was found."""
    nt = m.node_tree
    bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf is None:
        return 0
    for link in list(bsdf.inputs["Base Color"].links):
        nt.links.remove(link)
    bsdf.inputs["Base Color"].default_value = (0, 0, 0, 1)
    bsdf.inputs["Roughness"].default_value = 1.0
    ref = next((t["texture"] for t in texs if t.get("parameter", "").startswith("TAmbientOcclusion")), None)
    img = _ir_texture(ir_dir, ref, log) if ref else None
    _set_transparent(m, blended=True)
    if img is None:
        bsdf.inputs["Alpha"].default_value = 0.0
        log.debug(f"material {m.name} (contactao): no occlusion texture; hidden")
        return 0
    img.colorspace_settings.name = "Non-Color"
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.image = img
    tex.extension = "EXTEND"
    tex.location = (bsdf.location.x - 480, bsdf.location.y - 200)
    # Which channel holds the shadow, and which way round: DR2's patch is darkest (or most opaque) in the middle and fades
    # to nothing at the border. The occlusion can sit in the colour (white = none) or in the alpha (the colour is black).
    channel, invert, contrast = _contact_shadow_channel(img)
    if channel is None:
        bsdf.inputs["Alpha"].default_value = 0.0
        nt.nodes.remove(tex)
        log.debug(f"material {m.name} (contactao): {img.name} has no shadow shape in colour or alpha; hidden")
        return 0
    src = tex.outputs["Alpha" if channel == "alpha" else "Color"]
    if invert:
        inv = nt.nodes.new("ShaderNodeMath")
        inv.operation = "SUBTRACT"
        inv.inputs[0].default_value = 1.0
        inv.location = (bsdf.location.x - 200, bsdf.location.y - 200)
        nt.links.new(src, inv.inputs[1])
        nt.links.new(inv.outputs[0], bsdf.inputs["Alpha"])
    else:
        nt.links.new(src, bsdf.inputs["Alpha"])
    m["dr2_contact_channel"] = f"{channel}{'-inverted' if invert else ''}"
    log.debug(f"material {m.name} (contactao): contact shadow from {img.name}: {channel}{' inverted' if invert else ''} "
              f"(centre-border contrast {contrast:.2f})")
    return 1


def _contact_shadow_channel(img):
    """(channel, invert, contrast) for a contactao.fx texture: "alpha" or "color", and whether opacity = 1 - value.
    Picks the channel whose centre differs most from its border; (None, False, 0) if neither shows a patch."""
    w, h = img.size
    if w < 4 or h < 4:
        return None, False, 0.0
    px = np.empty(w * h * 4, np.float32)
    img.pixels.foreach_get(px)
    px = px.reshape(h, w, 4)
    yy, xx = np.mgrid[0:h, 0:w]
    r = np.hypot((xx - (w - 1) / 2) / (w / 2), (yy - (h - 1) / 2) / (h / 2))
    centre, border = r < 0.3, r > 0.85
    best = (None, False, 0.0)
    for name, ch in (("alpha", px[..., 3]), ("color", px[..., :3].mean(axis=2))):
        if not centre.any() or not border.any():             # a tiny texture has no border ring
            continue
        c = float(ch[centre].mean() - ch[border].mean())
        if abs(c) > abs(best[2]) and abs(c) > 0.05:
            best = (name, c < 0, abs(c))          # centre lower than border: the value is visibility, opacity = 1 - value
    return best


# DR2 shaders drawn from both sides: leaf cards, billboards, flags, two-sided objects
DR2_TWO_SIDED = re.compile(r"foliage|2sided|billboard|flag|facing", re.I)
# DR2 shaders that are not drawn as surfaces: lens-flare glows (hidden in Blender and in the USD, opacity 0, when
# textured) and volumetrics = light cones (removed from objects, spot lights instead). The distant-tree cards
# (foliage_billboard) are drawn: they are the trees' far level of detail.
DR2_HIDDEN = re.compile(r"billboard_glow|volumetrics", re.I)
# dr2-extract instance kinds of the route's mass placements -> child collection of DR2_Objects
PLACEMENT_COLLECTIONS = {"trees.bin": "DR2_Trees", "ornaments.bin": "DR2_Ornaments"}


# What DR2's pixel shaders do with the colour texture's alpha.
# "clip": discard below 0.5 (the 'cov' shaders: their shadow pass, the main pass is alpha-to-coverage; ground cover: its shadow
# pass). "opaque": no discard, no blending. "blend": blended, no discard. "blend_cut": blended, discard below 2/255.
DR2_ALPHA_CLIP = 0.5
DR2_ALPHA_DISCARD_BLEND = 2 / 255
DR2_ALPHA_RULES = {
    **{g: "opaque" for g in ("object", "object_norm", "object_norm_interior", "object_normbranding", "object_branding",
                             "object_emis", "object_normemis", "object_normdetail", "object_animemis", "object_rotating",
                             "object_2sided", "object_teardrop_flag_norm")},
    **{g: "blend" for g in ("object_blend", "object_emisblend", "object_animblend")},
    **{g: "blend_cut" for g in ("object_normalpha", "object_2sided_normalpha")},
    **{g: "clip" for g in ("object_cov", "object_normcov", "object_2sidedcov", "ground_cover_foliage_billboard",
                           "ground_cover_clutter_mesh")},
    # DR2's model materials of these names have no shader group of the same name: that they are drawn by its tree_*
    # shaders (all cut at 0.5) is an assumption (approved 2026-11-30)
    **{g: "clip" for g in ("treesheet_foliage_norm", "foliage", "foliage_trunk", "foliage_no_fade", "facing_foliage")},
    # the distant-tree cards: no shader group of that name either; cut at 0.5 like DR2's tree shaders (approved 2026-12-01)
    "foliage_billboard": "clip",
}
# DR2's tree shaders use one constant roughness (no map); the same name mapping as above
DR2_TREE_GROUPS = ("treesheet_foliage_norm", "foliage", "foliage_trunk", "foliage_no_fade", "facing_foliage")
DR2_TREE_ROUGHNESS = 0.65


def _dr2_group_key(group):
    return re.sub(r"\.fx$", "", str(group).lower())


def _ensure_render_uv(objs, log):
    """Gives every mesh with UV maps a render UV map (the active one, else the first). Image Texture nodes without a UV
    input read the active *render* map in EEVEE/Cycles; a mesh with none shows one texel over the whole face there,
    while Solid view (which reads the active map) looks right. Returns the number of meshes fixed."""
    fixed = 0
    for o in objs:
        me = getattr(o, "data", None)
        layers = getattr(me, "uv_layers", None)
        if not layers or any(u.active_render for u in layers):
            continue
        (layers.active or layers[0]).active_render = True
        fixed += 1
    if fixed:
        log.debug(f"{fixed} mesh(es) had no render UV map; set it")
    return fixed


def _texture_materials(objs, ir_dir, materials_json, log, kind="objects"):
    """Puts the texture named in <name>.materials.json (dr2-extract's PSSG shader textures, or this exporter's) on
    the imported materials. kind "terrain": DR2's terrain_array shader blends a 17-slice detail array per vertex, which
    one Blender texture cannot reproduce; its TColourMap (UV0 = section atlas) gives the large-scale colour instead.
    Alpha maps (foliage, signs) become alpha-clipped; decals alpha-blended with the vertex colour alpha."""
    if not os.path.isfile(materials_json):
        log.debug(f"{os.path.basename(materials_json)}: not present")
        return 0
    entries = {m["name"]: m for m in json.load(open(materials_json, encoding="utf-8"))}
    order = {"terrain": ("TColourMap", "TDiffuse", "TDiffuseSpecMap1"),
             "decals": ("TDiffuse", "TDiffuseAlphaMap", "TColourMap"),
             "objects": ("TDiffuseAlphaMap", "TDiffuse", "TDiffuseSpecMap1", "TColourMap")}[kind]
    done, seen = 0, set()
    _ensure_render_uv(objs, log)
    for o in objs:
        for slot in o.material_slots:
            m = slot.material
            if m is None or m.name in seen:
                continue
            seen.add(m.name)
            _clean_gltf_material(m, log)
            e = entries.get(m.name) or entries.get(re.sub(r"\.\d{3}$", "", m.name))
            if e is None:
                log.debug(f"material {m.name}: no entry in {os.path.basename(materials_json)}")
                continue
            texs = e.get("textures") or []
            group = (e.get("shader_group") or "").lower()
            # DR2's own description of the material, kept on the Blender material and written to the USD (dr2:*)
            m["dr2_shader_group"] = str(e.get("shader_group") or "")
            if e.get("constants"):
                m["dr2_constants"] = json.dumps(e["constants"], separators=(",", ":"))
            if texs:
                m["dr2_textures"] = json.dumps({t.get("parameter", ""): str(t.get("texture", "")).split("#")[-1] for t in texs},
                                               separators=(",", ":"))
            if "contactao" in group:
                done += _contact_shadow(m, ir_dir, texs, log)
                continue
            # 2-layer terrain shaders (terrain_road, terrain_wsm_*): their first detail layer, until the blend shader
            # (_dr2_blend_terrain) replaces it; their TColourMap is on another UV set than UVMap
            mat_order = (("TDiffuseSpecMap1",) if group.startswith(("terrain_road", "terrain_wsm")) else
                         ("TDiffuseSpecMap2",) if group.startswith("terrain_infield") else order)
            tex = next((t for p in mat_order for t in texs if t.get("parameter", "").startswith(p)), None) \
                or next((t for t in texs if re.search(r"diffuse|colou?r|albedo|base", t.get("parameter", ""), re.I)
                         and not re.search(r"normal|spec|skid|wet|mask", t.get("parameter", ""), re.I)), None)
            img = _ir_texture(ir_dir, tex["texture"], log) if tex else None
            if img is None or m.node_tree is None:
                log.debug(f"material {m.name} ({e.get('shader_group')}): no usable texture among "
                          f"{[t.get('parameter') for t in texs]}")
                continue
            bsdf = next((n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
            if bsdf is None or bsdf.inputs["Base Color"].is_linked:
                continue
            node = m.node_tree.nodes.new("ShaderNodeTexImage")
            node.image = img
            node.location = (bsdf.location.x - 320, bsdf.location.y)
            m.node_tree.links.new(node.outputs["Color"], bsdf.inputs["Base Color"])
            if kind == "decals":
                # opacity = the texture's alpha x the vertex colour's alpha
                vc = m.node_tree.nodes.new("ShaderNodeVertexColor")
                vc.location = (bsdf.location.x - 320, bsdf.location.y - 300)
                mul = m.node_tree.nodes.new("ShaderNodeMath")
                mul.operation = "MULTIPLY"
                mul.location = (bsdf.location.x - 160, bsdf.location.y - 200)
                m.node_tree.links.new(node.outputs["Alpha"], mul.inputs[0])
                m.node_tree.links.new(vc.outputs["Alpha"], mul.inputs[1])
                m.node_tree.links.new(mul.outputs[0], bsdf.inputs["Alpha"])
                _set_transparent(m, blended=True)
            elif kind != "terrain" and DR2_HIDDEN.search(group):
                bsdf.inputs["Alpha"].default_value = 0.0
                m["dr2_hidden"] = 1
                _set_transparent(m)
                log.debug(f"material {m.name} ({group}): a glow DR2 does not draw as a surface; hidden")
            elif kind != "terrain" and (tex["parameter"].startswith("TDiffuseAlphaMap") or any(k in group for k in ("foliage", "alpha", "leaf", "grass"))):
                rule = DR2_ALPHA_RULES.get(_dr2_group_key(group))
                if rule is None:
                    log.warn(f"material {m.name}: shader group {group} has no verified alpha behaviour; drawn opaque")
                    m["dr2_alpha_unknown"] = 1
                    rule = "unknown"
                m["dr2_alpha_rule"] = rule
                if rule == "clip":
                    cut = m.node_tree.nodes.new("ShaderNodeMath")
                    cut.operation = "GREATER_THAN"
                    cut.label = cut.name = "dr2_alpha_cut"
                    cut.inputs[1].default_value = DR2_ALPHA_CLIP
                    cut.location = (bsdf.location.x - 160, bsdf.location.y - 260)
                    m.node_tree.links.new(node.outputs["Alpha"], cut.inputs[0])
                    m.node_tree.links.new(cut.outputs[0], bsdf.inputs["Alpha"])
                    m["dr2_alpha_threshold"] = DR2_ALPHA_CLIP
                    _set_transparent(m)
                elif rule in ("blend", "blend_cut"):
                    m.node_tree.links.new(node.outputs["Alpha"], bsdf.inputs["Alpha"])
                    if rule == "blend_cut":
                        m["dr2_alpha_discard_below"] = DR2_ALPHA_DISCARD_BLEND
                    _set_transparent(m, blended=True)
                log.debug(f"material {m.name} ({group}): DR2 alpha rule {rule}")
            if kind != "terrain" and DR2_TWO_SIDED.search(group):
                m["dr2_two_sided"] = 1
                m.use_backface_culling = False
            # the ground materials get their maps from the DR2 terrain shaders; the vista's far tier gets its normals in
            # its DR2 vista group (_dr2_vista_terrain)
            # a distant-tree card's TNormalMap (*_lod_tn) is not connected: its space is not verified (its name stays in
            # dr2_textures)
            _object_maps(m, bsdf, texs, ir_dir, log, ("normal",) if kind == "terrain" else
                         () if _dr2_group_key(group) == "foliage_billboard" else
                         ("normal", "pbr", "occlusion", "emissive"), group)
            if kind != "terrain" and _dr2_group_key(group) == "object_normdetail":
                _object_detail(m, bsdf, texs, e.get("constants"), ir_dir, log)
            if kind != "terrain" and _dr2_group_key(group) in DR2_TREE_GROUPS:
                bsdf.inputs["Roughness"].default_value = DR2_TREE_ROUGHNESS
                m["dr2_rough_source"] = "tree constant 0.65"
            if _dr2_group_key(group) == "terrain_lod":
                bsdf.inputs["Roughness"].default_value = 1.0
                m["dr2_rough_source"] = "terrain_lod shader constant 1"
            done += 1
            log.debug(f"material {m.name} ({group}): {tex['parameter']} {img.name} {tuple(img.size)}")
    return done


def _apply_ground_bake(objs, ir_dir, log, tiers=("low",)):
    """DR2's own ground look: dr2-extract stage-ir --bake-ground writes top-down colour tiles that reproduce the
    terrain_array blend (render/ground_bake/manifest.json). Each terrain face gets the tile whose assign_bounds hold
    its centroid (high tier first) and a planar UV map "DR2Bake" into it. Only the listed tiers are used; the high tier
    (5 cm/px near the road) can be hundreds of 2048 px tiles."""
    man = os.path.join(ir_dir, "render", "ground_bake", "manifest.json")
    if not os.path.isfile(man):
        log.debug("no ground bake manifest: terrain keeps its DR2 colour-map materials")
        return 0
    tiles = [t for t in json.load(open(man, encoding="utf-8"))["tiles"] if t["tier"] in tiers]
    tiles.sort(key=lambda t: t["tier"] != "high")
    if not tiles:
        return 0
    bdir = os.path.dirname(man)
    mats = {}
    used = 0
    for o in objs:
        if o.type != "MESH":
            continue
        me = o.data
        mw = np.array(o.matrix_world)
        co = np.empty(len(me.vertices) * 3)
        me.vertices.foreach_get("co", co)
        co = co.reshape(-1, 3) @ mw[:3, :3].T + mw[:3, 3]
        ir_x, ir_z = co[:, 0], -co[:, 1]
        npoly = len(me.polygons)
        ls = np.empty(npoly, dtype=np.int64)
        me.polygons.foreach_get("loop_start", ls)
        lt = np.empty(npoly, dtype=np.int64)
        me.polygons.foreach_get("loop_total", lt)
        lv = np.empty(len(me.loops), dtype=np.int64)
        me.loops.foreach_get("vertex_index", lv)
        poly_of_loop = np.repeat(np.arange(npoly), lt)
        cx = np.bincount(poly_of_loop, ir_x[lv], npoly) / lt
        cz = np.bincount(poly_of_loop, ir_z[lv], npoly) / lt
        tile_of = np.full(npoly, -1)
        for k, t in enumerate(tiles):
            a = t["assign_bounds"]
            hit = (tile_of < 0) & (cx >= a["min_x"]) & (cx < a["max_x"]) & (cz >= a["min_z"]) & (cz < a["max_z"])
            tile_of[hit] = k
        present = np.unique(tile_of[tile_of >= 0])
        if len(present) == 0:
            continue
        uvl = me.uv_layers.get("DR2Bake") or me.uv_layers.new(name="DR2Bake")
        if uvl is None:
            log.warn(f"{o.name}: no free UV map slot for the ground bake")
            continue
        uv = np.zeros((len(me.loops), 2), dtype=np.float32)
        tl = tile_of[poly_of_loop]
        for k in present:
            t = tiles[k]
            sel = tl == k
            b = t["bounds"]
            uv[sel, 0] = (ir_x[lv[sel]] - b["min_x"]) / t["size_m"]
            uv[sel, 1] = 1 - (ir_z[lv[sel]] - b["min_z"]) / t["size_m"]
        uvl.data.foreach_set("uv", uv.reshape(-1))
        old_mi = np.empty(npoly, dtype=np.int64)
        me.polygons.foreach_get("material_index", old_mi)
        if "dr2_material_index" not in me.attributes:
            # the DR2 material of each face, so the live DR2 shader can be put back (_dr2_ground_mode)
            me.attributes.new("dr2_material_index", "INT", "FACE").data.foreach_set("value", old_mi.astype(np.int32))
        slot_of = {}
        for k in present:
            t = tiles[k]
            if t["name"] not in mats and bpy.data.materials.get("DR2Bake_" + t["name"]) is not None:
                mats[t["name"]] = bpy.data.materials["DR2Bake_" + t["name"]]
            if t["name"] not in mats:
                m = bpy.data.materials.new("DR2Bake_" + t["name"])
                if m.node_tree is None and hasattr(m, "use_nodes"):
                    m.use_nodes = True
                bsdf = next(n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
                bsdf.inputs["Roughness"].default_value = 0.9
                img = bpy.data.images.load(os.path.join(bdir, t["dds"]), check_existing=True)
                tex = m.node_tree.nodes.new("ShaderNodeTexImage")
                tex.image = img
                tex.extension = "EXTEND"
                uvn = m.node_tree.nodes.new("ShaderNodeUVMap")
                uvn.uv_map = "DR2Bake"
                m.node_tree.links.new(uvn.outputs["UV"], tex.inputs["Vector"])
                m.node_tree.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
                mats[t["name"]] = m
            slot = next((i for i, sm in enumerate(me.materials) if sm == mats[t["name"]]), None)
            if slot is None:
                me.materials.append(mats[t["name"]])
                slot = len(me.materials) - 1
            slot_of[k] = slot
        new_mi = old_mi.copy()
        for k, s in slot_of.items():
            new_mi[tile_of == k] = s
        me.polygons.foreach_set("material_index", new_mi)
        me.update()
        used += int((tile_of >= 0).sum())
        log.debug(f"ground bake on {o.name}: {int((tile_of >= 0).sum())} of {npoly} faces on {len(present)} tiles; "
                  f"{int((tile_of < 0).sum())} faces outside every tile keep their DR2 material")
    log.info(f"ground bake: {len(mats)} tiles ({', '.join(tiers)} tier) on {used} terrain faces")
    return len(mats)


# ---- live DR2 terrain shader -----------------------------------------------------------------------------------------
#
# DR2's terrain_array.fx (docs/dr2-formats.md §5.1 in acr-extrastages): every triangle picks 3 of the 17 slices of a
# detail texture array (COLOR_0 bytes R, G, B = slice*8+3), blends them with per-vertex weights (ST1.zw, glTF TEXCOORD_3,
# written by the bundled dr2-extract with patches/dr2-extract-terrain-layers.patch) and a height lerp on each slice's
# alpha, then multiplies by the colour map factor (DR2_CM_GAIN) and 2 x lightmap (both on the section atlas UV, TEXCOORD_0).
# Layer UVs: DifUV = 0 slots use the road UV (TEXCOORD_1) x WorldUVScale / 0.125, the others world XZ x WorldUVScale.
# The node tree below is the same maths as dr2-extract's ground bake (TerrainBake.ShadeTerrain), so the viewport, Cycles
# and the baked tiles agree.

DR2_BASE_UV_SCALE = 0.125
DR2_HEIGHT_INFLUENCE = 0.5
DR2_BLEND_DEPTH = 0.2


class _NodeBuilder:
    """Small helper to wire shader node math: inputs are sockets (linked) or numbers / tuples (default values)."""

    def __init__(self, nt):
        self.nt = nt
        self.col = {}

    def node(self, kind, column, **props):
        n = self.nt.nodes.new(kind)
        row = self.col.get(column, 0)
        self.col[column] = row + 1
        n.location = (column * 220, -row * 160)
        n.hide = True
        for k, v in props.items():
            setattr(n, k, v)
        return n

    def feed(self, sock, v):
        if isinstance(v, bpy.types.NodeSocket):
            self.nt.links.new(v, sock)
        elif v is not None:
            sock.default_value = v

    def math(self, op, column, a, b=None, c=None, clamp=False):
        n = self.node("ShaderNodeMath", column, operation=op, use_clamp=clamp)
        for sock, v in zip(n.inputs, (a, b, c)):
            self.feed(sock, v)
        return n.outputs[0]

    def vmath(self, op, column, a, b=None, c=None, scale=None):
        n = self.node("ShaderNodeVectorMath", column, operation=op)
        for sock, v in zip(n.inputs[:3], (a, b, c)):
            self.feed(sock, v)
        if scale is not None:
            self.feed(n.inputs["Scale"], scale)
        return n.outputs["Vector"]


def _dr2_mean_alpha(img):
    """Mean of an image's alpha channel (DR2 stores each detail slice's height there)."""
    if "dr2_mean_alpha" in img:
        return float(img["dr2_mean_alpha"])
    n = img.size[0] * img.size[1]
    if n == 0:
        return 0.5
    px = np.empty(n * 4, dtype=np.float32)
    img.pixels.foreach_get(px)
    img["dr2_mean_alpha"] = float(px[3::4].mean())
    return float(img["dr2_mean_alpha"])


def _dr2_face_layers(me):
    """Per-face slice indices (a, b, c) from COLOR_0 (bytes slice*8+3), or None without a colour attribute."""
    ca = me.color_attributes.get("Color") or (me.color_attributes[0] if len(me.color_attributes) else None)
    if ca is None or ca.domain not in ("CORNER", "POINT"):
        return None
    vals = np.empty(len(ca.data) * 4, dtype=np.float32)
    ca.data.foreach_get("color", vals)                    # linear values = the glTF values, whatever the storage
    vals = vals.reshape(-1, 4)[:, :3]
    ls = np.empty(len(me.polygons), dtype=np.int64)
    me.polygons.foreach_get("loop_start", ls)
    if ca.domain == "POINT":
        lv = np.empty(len(me.loops), dtype=np.int64)
        me.loops.foreach_get("vertex_index", lv)
        first = vals[lv[ls]]
    else:
        first = vals[ls]
    return np.clip(np.rint((first * 255 - 3) / 8), 0, 24).astype(np.int32)


def _dr2_terrain_group(name, slices, consts, cm_img, lm_img, uv_names, log, normals=None, rough_raw=None, cm_decode=None):
    """Node group with a Color output (and a Normal output with normal slices): DR2's terrain blend for one
    terrain_array shader instance. slices / normals: {slice index: image}; consts: the shader's scalar constants;
    uv_names: (atlas, road, weights or None). The normals are blended like the colours and applied in a top-down
    tangent frame, which is exact for the world-projected layers and an approximation for the road layers."""
    normals = normals or {}
    ng = bpy.data.node_groups.new(name, "ShaderNodeTree")
    ng.interface.new_socket("Color", in_out="OUTPUT", socket_type="NodeSocketColor")
    if normals:
        ng.interface.new_socket("Normal", in_out="OUTPUT", socket_type="NodeSocketVector")
        ng.interface.new_socket("Roughness", in_out="OUTPUT", socket_type="NodeSocketFloat")
    b = _NodeBuilder(ng)
    rough_raw = rough_raw or {}
    atlas_uv, road_uv, weights_uv = uv_names
    layers = b.node("ShaderNodeAttribute", 0, attribute_type="GEOMETRY", attribute_name="dr2_layers")
    sep = b.node("ShaderNodeSeparateXYZ", 1)
    ng.links.new(layers.outputs["Vector"], sep.inputs[0])
    lay = [sep.outputs[i] for i in range(3)]
    road = b.node("ShaderNodeUVMap", 0, uv_map=road_uv).outputs["UV"]
    obj = b.node("ShaderNodeTexCoord", 0).outputs["Object"]

    # layer weights: (z, w) of the second ST stream -> wa, wb, wc = 1 - wa - wb (the importer flipped v: w = 1 - v)
    if weights_uv:
        wsep = b.node("ShaderNodeSeparateXYZ", 1)
        ng.links.new(b.node("ShaderNodeUVMap", 0, uv_map=weights_uv).outputs["UV"], wsep.inputs[0])
        wa = b.math("ADD", 2, wsep.outputs[0], 0.0, clamp=True)
        wb = b.math("SUBTRACT", 2, 1.0, wsep.outputs[1], clamp=True)
        wc = b.math("SUBTRACT", 3, b.math("SUBTRACT", 2, 1.0, wa), wb, clamp=True)
        weights = [wa, wb, wc]
    else:
        weights = [1 / 3, 1 / 3, 1 / 3]                      # IR from an older dr2-extract: no weights, equal blend

    # per slice: colour and height term (alpha - mean) * 0.5 * Thickness, sampled once with the slice's own UV
    rgb, height, nrm, rough = {}, {}, {}, {}
    for k, img in sorted(slices.items()):
        slot = k + 1
        scale = float(consts.get(f"WorldUVScale{slot}", DR2_BASE_UV_SCALE))
        road_layer = float(consts.get(f"DifUV{slot}", 1)) == 0
        thick = float(consts.get(f"Thickness{slot}", 1))
        if road_layer:
            # DirectX lookup (s*u, s*v) with v = 1 - v_blender -> Blender (s*u, s*v_bl + 1 - s)
            s = scale / DR2_BASE_UV_SCALE
            uv = b.vmath("MULTIPLY_ADD", 2, road, (s, s, 0), (0, 1 - s, 0))
        else:
            # world XZ = (x, -y) in Blender -> lookup (s*x, 1 - s*z) = (s*x, 1 + s*y)
            uv = b.vmath("MULTIPLY_ADD", 2, obj, (scale, scale, 0), (0, 1, 0))
        tex = b.node("ShaderNodeTexImage", 3, image=img, interpolation="Linear", extension="REPEAT")
        ng.links.new(uv, tex.inputs["Vector"])
        rgb[k] = tex.outputs["Color"]
        if normals:
            if normals.get(k) is not None:
                nt_ = b.node("ShaderNodeTexImage", 3, image=normals[k], interpolation="Linear", extension="REPEAT")
                ng.links.new(uv, nt_.inputs["Vector"])
                nrm[k] = nt_.outputs["Color"]
            else:
                nrm[k] = (0.5, 0.5, 1.0)                    # flat
            # DR2's roughness is the blue channel of the stored TNormal slice (its shader rebuilds the normal's z)
            raw = rough_raw.get(k)
            if raw is None:
                rough[k] = 0.9
            else:
                if normals.get(k) == raw:                    # the normal's own node: no extra sampler
                    rt = nt_
                else:
                    rt = b.node("ShaderNodeTexImage", 3, image=raw, interpolation="Linear", extension="REPEAT")
                    ng.links.new(uv, rt.inputs["Vector"])
                bsep = b.node("ShaderNodeSeparateXYZ", 4)
                ng.links.new(rt.outputs["Color"], bsep.inputs[0])
                rough[k] = bsep.outputs[2]
        f = DR2_HEIGHT_INFLUENCE * thick
        height[k] = b.math("MULTIPLY_ADD", 4, tex.outputs["Alpha"], f, -_dr2_mean_alpha(img) * f)

    # each layer's slice: eq[l][k] = 1 where layer l uses slice k; its height term; score = weight + height
    eq = [{k: b.math("COMPARE", 5, lay[l], float(k), 0.5) for k in slices} for l in range(3)]
    scores = []
    for l in range(3):
        acc = 0.0
        for k in slices:
            acc = b.math("MULTIPLY_ADD", 6, eq[l][k], height[k], acc)
        score = b.math("ADD", 7, weights[l], acc)
        if weights_uv:                                     # a layer without weight takes no part
            score = b.math("ADD", 7, score, b.math("MULTIPLY", 7, b.math("LESS_THAN", 7, weights[l], 1e-4), -100.0))
        scores.append(score)
    best = b.math("MAXIMUM", 8, b.math("MAXIMUM", 8, scores[0], scores[1]), scores[2])
    floor = b.math("SUBTRACT", 9, best, DR2_BLEND_DEPTH)
    blend = [b.math("MAXIMUM", 10, b.math("SUBTRACT", 9, scores[l], floor), 0.0) for l in range(3)]
    total = b.math("MAXIMUM", 11, b.math("ADD", 11, b.math("ADD", 11, blend[0], blend[1]), blend[2]), 1e-5)

    # colour = sum over slices of rgb_k * (sum over layers of eq[l][k] * blend_l) / total
    colour, ncol = (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)
    rsum = 0.0
    for k in slices:
        w = b.math("MULTIPLY", 12, eq[0][k], blend[0])
        w = b.math("MULTIPLY_ADD", 12, eq[1][k], blend[1], w)
        w = b.math("MULTIPLY_ADD", 12, eq[2][k], blend[2], w)
        colour = _vec_madd(b, rgb[k], w, colour)
        if normals:
            ncol = _vec_madd(b, nrm[k], w, ncol)
            rsum = b.math("MULTIPLY_ADD", 12, rough[k], w, rsum)
    inv_total = b.math("DIVIDE", 14, 1.0, total)
    colour = b.vmath("SCALE", 14, colour, scale=inv_total)
    normal = _world_normal(b, _dr2_rebuild_z(b, b.vmath("SCALE", 14, ncol, scale=inv_total)), None, 18,
                           DR2_TERRAIN_NORMAL_STRENGTH) if normals else None

    # x DR2's colour map factor, x 2 lightmap (stored value; DR2 itself uses it for shadow and ambient), section atlas UV
    atlas = b.node("ShaderNodeUVMap", 14, uv_map=atlas_uv).outputs["UV"]
    for img, is_cm in ((cm_img, True), (lm_img, False)):
        if img is None:
            continue
        t = b.node("ShaderNodeTexImage", 15, image=img, interpolation="Linear", extension="EXTEND")
        ng.links.new(atlas, t.inputs["Vector"])
        factor = _dr2_cm_factor(b, 15, t.outputs["Color"], cm_decode) if is_cm else \
            b.vmath("SCALE", 15, t.outputs["Color"], scale=2.0)
        colour = b.vmath("MULTIPLY", 16, colour, factor)
    out = b.node("NodeGroupOutput", 24)
    out.hide = False
    ng.links.new(colour, out.inputs["Color"])
    if normal is not None:
        ng.links.new(normal, out.inputs["Normal"])
        ng.links.new(b.math("MULTIPLY", 15, rsum, inv_total), out.inputs["Roughness"])
    log.debug(f"node group {ng.name}: {len(slices)} slices {sorted(slices)}, "
              f"{sum(1 for v in normals.values() if v is not None)} normal slices, {len(ng.nodes)} nodes, "
              f"weights {'from UV ' + weights_uv if weights_uv else 'equal (no weight UV)'}, "
              f"colour map {cm_img.name if cm_img else '-'}, lightmap {lm_img.name if lm_img else '-'}")
    return ng


def _dr2_rebuild_z(b, colour):
    """A blended normal colour (0..1) with z rebuilt from x and y, as DR2's terrain_array shader does."""
    sep = b.node("ShaderNodeSeparateXYZ", 15)
    b.feed(sep.inputs[0], colour)
    x = b.math("MULTIPLY_ADD", 16, sep.outputs[0], 2.0, -1.0)
    y = b.math("MULTIPLY_ADD", 16, sep.outputs[1], 2.0, -1.0)
    zz = b.math("MAXIMUM", 17, b.math("SUBTRACT", 17, b.math("SUBTRACT", 16, 1.0, b.math("MULTIPLY", 16, x, x)),
                                      b.math("MULTIPLY", 16, y, y)), 0.0)
    z = b.math("MULTIPLY_ADD", 18, b.math("SQRT", 17, zz), 0.5, 0.5)
    comb = b.node("ShaderNodeCombineXYZ", 18)
    for i, v in enumerate((sep.outputs[0], sep.outputs[1], z)):
        b.feed(comb.inputs[i], v)
    return comb.outputs[0]


def _vec_madd(b, vec, scalar, acc):
    """acc + vec * scalar (scalar a socket)."""
    return b.vmath("ADD", 13, b.vmath("SCALE", 13, vec, scale=scalar), acc)


# Strength of the terrain normal maps in Blender (1 = the map as stored). DR2's own terrain_rockbank pixel shader applies them at full
# strength (no scale constant; the vista's normalNScale constants are 1): the softer look of the game comes from its lighting (image-based
# ambient, no hard sun shading). Blender's sun and sky show the same steep maps (mean slope 0.45-0.6) as a strong, large bump, Cycles above
# all (no mipmaps); compared by eye in Greece, 25 % reads like the game. A lighting compensation, not a DR2 value;
# DR2_TERRAIN_NORMAL_STRENGTH=1 in the environment restores the stored strength.
DR2_MAX_SAMPLERS = 30     # EEVEE allows 32 image samplers per material; two are kept free
DR2_TERRAIN_NORMAL_STRENGTH = float(os.environ.get("DR2_TERRAIN_NORMAL_STRENGTH", "0.25"))


def _world_normal(b, colour, tangent, column, strength=1.0):
    """World-space shading normal from a blended tangent-space normal colour (0..1, DR2 green down) and a world tangent
    socket, or None for a top-down frame (tangent = world X made perpendicular to the surface normal). The group output
    goes straight into the Principled BSDF's Normal input; the MaterialX export translates the same nodes."""
    geo = b.node("ShaderNodeNewGeometry", column).outputs["Normal"]
    if tangent is None:
        d = b.node("ShaderNodeVectorMath", column, operation="DOT_PRODUCT")
        b.feed(d.inputs[0], geo)
        d.inputs[1].default_value = (1.0, 0.0, 0.0)
        proj = b.vmath("SUBTRACT", column + 1, (1.0, 0.0, 0.0), b.vmath("SCALE", column, geo, scale=d.outputs["Value"]))
        tangent = b.vmath("NORMALIZE", column + 1, proj)
    bitangent = b.vmath("CROSS_PRODUCT", column + 2, geo, tangent)
    sep = b.node("ShaderNodeSeparateXYZ", column)
    b.feed(sep.inputs[0], colour)
    x = b.math("MULTIPLY_ADD", column + 1, sep.outputs[0], 2.0, -1.0)
    y = b.math("MULTIPLY_ADD", column + 1, sep.outputs[1], -2.0 if DR2_NORMAL_GREEN_DOWN else 2.0,
               1.0 if DR2_NORMAL_GREEN_DOWN else -1.0)
    z = b.math("MULTIPLY_ADD", column + 1, sep.outputs[2], 2.0, -1.0)
    n = b.vmath("SCALE", column + 3, tangent, scale=x)
    n = b.vmath("ADD", column + 4, n, b.vmath("SCALE", column + 3, bitangent, scale=y))
    n = b.vmath("ADD", column + 4, n, b.vmath("SCALE", column + 3, geo, scale=z))
    if strength < 1.0:
        n = b.vmath("NORMALIZE", column + 5, n)
        n = b.vmath("ADD", column + 6, geo, b.vmath("SCALE", column + 6, b.vmath("SUBTRACT", column + 5, n, geo), scale=strength))
    return b.vmath("NORMALIZE", column + 7, n)


def _dr2_link_roughness(m, nt, group_node, bsdf, source):
    """The ground group's Roughness output into the Principled BSDF; without one (no DR2 data read) 0.9."""
    bsdf.inputs["Roughness"].default_value = 0.9
    if group_node.outputs.get("Roughness") is not None:
        nt.links.new(group_node.outputs["Roughness"], bsdf.inputs["Roughness"])
        m["dr2_rough_source"] = source


def _dr2_live_terrain(objs, ir_dir, materials_json, log):
    """Puts the live DR2 terrain shader on every terrain_array.fx material of objs. Needs the detail slices in
    textures/ (dr2-extract stage-textures). Returns the number of materials converted."""
    if not os.path.isfile(materials_json):
        return 0
    entries = {m["name"]: m for m in json.load(open(materials_json, encoding="utf-8"))}

    def entry(m):
        return entries.get(m.name) or entries.get(re.sub(r"\.\d{3}$", "", m.name))

    # slices each material actually uses (union of the three layers of its faces), and the UV maps
    used, uvs = {}, {}
    for o in objs:
        if o.type != "MESH":
            continue
        me = o.data
        terrain_slots = [i for i, sm in enumerate(me.materials) if sm and (entry(sm) or {}).get("shader_group") == "terrain_array.fx"]
        if not terrain_slots:
            continue
        lay = _dr2_face_layers(me)
        if lay is None:
            log.warn(f"{o.name}: no vertex colour (DR2 layer indices); its terrain keeps the colour map")
            continue
        attr = me.attributes.get("dr2_layers") or me.attributes.new("dr2_layers", "FLOAT_VECTOR", "FACE")
        attr.data.foreach_set("vector", lay.astype(np.float32).reshape(-1))
        mi = np.empty(len(me.polygons), dtype=np.int64)
        me.polygons.foreach_get("material_index", mi)
        names = [u.name for u in me.uv_layers]
        for i in terrain_slots:
            m = me.materials[i]
            used.setdefault(m.name, set()).update(np.unique(lay[mi == i]).tolist())
            key = (names[0], names[1] if len(names) > 1 else names[0], names[3] if len(names) > 3 else None)
            if uvs.setdefault(m.name, key) != key:
                log.warn(f"material {m.name}: objects disagree on UV map names {uvs[m.name]} vs {key}")
    if not used:
        log.debug(f"live DR2 terrain shader: no terrain_array.fx materials in {os.path.basename(materials_json)}")
        return 0
    tex_dir = os.path.join(ir_dir, "textures")

    def image(ref, colorspace, alpha_mode="STRAIGHT"):
        name = os.path.splitext(ref.split("#")[-1])[0]
        p = os.path.join(tex_dir, name + ".dds")
        if not os.path.isfile(p):
            return None
        try:
            img = bpy.data.images.load(p, check_existing=True)
        except RuntimeError as e:
            log.warn(f"texture {name}.dds: Blender cannot load it ({e})")
            return None
        img.colorspace_settings.name = colorspace or _dr2_dds_colorspace(p)
        img.alpha_mode = alpha_mode
        return img

    groups, done = {}, 0
    for mname, sl in sorted(used.items()):
        m = bpy.data.materials[mname]
        e = entry(m)
        tex = {t["parameter"]: t["texture"] for t in e.get("textures") or []}
        consts = e.get("constants") or {}
        diffuse = tex.get("TDiffuse")
        if not diffuse:
            log.warn(f"material {mname}: no TDiffuse; keeps the colour map")
            continue
        base = os.path.splitext(diffuse.split("#")[-1])[0]
        slices, missing = {}, []
        # how many detail slices the array really has (0..n-1 present): STJ's palette is built the same way, and DR2 face
        # data may point past the end (Scotland: slice 22 of 22) where the GPU clamps to the last slice
        n_slices = 0
        while n_slices < 25 and os.path.isfile(os.path.join(tex_dir, f"{base}_slice{n_slices}.dds")):
            n_slices += 1
        m["dr2_slice_limit"] = n_slices
        for k in sorted(sl):
            p = os.path.join(tex_dir, f"{base}_slice{k}.dds")
            if not os.path.isfile(p):
                missing.append(k)
                continue
            try:
                img = bpy.data.images.load(p, check_existing=True)
            except RuntimeError as ex:
                log.warn(f"{os.path.basename(p)}: Blender cannot load it ({ex})")
                missing.append(k)
                continue
            img.colorspace_settings.name = "sRGB"
            img.alpha_mode = "CHANNEL_PACKED"
            slices[k] = img
        if missing:
            log.warn(f"material {mname}: detail slices {missing} of {base} not in textures/ "
                     f"(run dr2-extract stage-textures); those layers are left out")
        if not slices:
            continue
        cm = image(tex["TColourMap"], None) if tex.get("TColourMap") else None
        cm_decode = _dr2_cm_decode(ir_dir, tex["TColourMap"]) if cm is not None else None
        lm = image(tex["TAmbientOcclusion"], "Non-Color") if tex.get("TAmbientOcclusion") else None
        # the normal array (TNormal) has one slice per detail slice
        normals, rough_raw = {}, {}
        if tex.get("TNormal"):
            nbase = os.path.splitext(tex["TNormal"].split("#")[-1])[0]
            for k in slices:
                p = os.path.join(tex_dir, f"{nbase}_slice{k}.dds")
                if os.path.isfile(p):
                    try:
                        rough_raw[k] = bpy.data.images.load(p, check_existing=True)
                        normals[k] = _dr2_normal_image(rough_raw[k], ir_dir, log)
                    except RuntimeError as ex:
                        log.warn(f"{os.path.basename(p)}: Blender cannot load it ({ex})")
            if not any(v is not None for v in normals.values()):
                normals = {}
            for img in rough_raw.values():
                img.colorspace_settings.name = "Non-Color"
                img.alpha_mode = "CHANNEL_PACKED"
        uv_names = uvs[mname]
        # EEVEE compiles at most 32 image samplers per material: one per detail slice, one per normal slice, the colour map, the
        # lightmap. Over that the shader fails (pink or black ground in the viewport; Poland's tiles with 17 slices + 17 normals).
        n_samplers = (len(slices) + sum(1 for v in normals.values() if v is not None) + (cm is not None) + (lm is not None)
                      + sum(1 for k, v in rough_raw.items() if normals and normals.get(k) != v))
        if n_samplers > DR2_MAX_SAMPLERS and normals:
            log.info(f"material {mname}: {n_samplers} image samplers (EEVEE allows {DR2_MAX_SAMPLERS}): its normal maps are left out")
            normals = {}
            m["dr2_normals_dropped"] = 1
        key = (base, tuple(sorted(slices)), json.dumps(consts, sort_keys=True), cm.name if cm else "", lm.name if lm else "",
               uv_names, tuple(sorted((k, v.name if v else "") for k, v in normals.items())))
        if key not in groups:
            groups[key] = _dr2_terrain_group(f"DR2 terrain {mname}", slices, consts, cm, lm, uv_names, log, normals, rough_raw,
                                             cm_decode)
        if not consts:
            log.debug(f"material {mname}: no shader constants in {os.path.basename(materials_json)} (older dr2-extract); "
                      "default UV scale 0.125 and world UVs on every layer")
        nt = m.node_tree
        bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
        if bsdf is None:
            continue
        for link in list(bsdf.inputs["Base Color"].links):
            nt.links.remove(link)
        g = nt.nodes.new("ShaderNodeGroup")
        g.node_tree = groups[key]
        g.location = (bsdf.location.x - 300, bsdf.location.y + 200)
        g.label = "DR2 terrain (live)"
        nt.links.new(g.outputs["Color"], bsdf.inputs["Base Color"])
        if g.outputs.get("Normal") is not None:
            nt.links.new(g.outputs["Normal"], bsdf.inputs["Normal"])
        _dr2_link_roughness(m, nt, g, bsdf, "TNormal.B")
        m["dr2_live"] = 1
        if cm is not None:
            m["dr2_colourmap"] = cm.name
        done += 1
    weights = all(u[2] for u in uvs.values())
    log.info(f"live DR2 terrain shader on {done} materials ({len(groups)} node groups)"
             + ("" if weights else "; this IR has no layer weights (made by an older dr2-extract): layers are blended "
                                   "equally. Extract the stage again for DR2's exact blend"))
    return done


# ---- 2-layer DR2 terrain shaders: terrain_road.fx, terrain_wsm_blend_nm.fx, terrain_wsm_edge_nm.fx ----------------
#
# Used by most locations (Australia, ...). Inputs, from dr2-extract terrain-info on australia_rally_01:
#   TDiffuseSpecMap1 / 2 (detail layers, RGB colour, A roughness), TBlendMap2 (blend mask between them), TDiffuseSpecMap3
#   + TBlendMap3 (skid marks), TColourMap + TAmbientOcclusion (section colour map and lightmap), Map1/2/3UVScaleAndOffset
#   (u, v scale, u, v offset), BlendMaskUVScale, BlendMaskSoftness.
# Vertex data: ST0.xy = the mesh layers' UV (across / along the road on road strips), ST1.xy = section atlas UV (colour map,
# lightmap), Color0 byte R = the painted weight of layer 2 (0..255).
# Layer coordinates, per DR2_LAYER_WORLD:
#   mesh layer:  u = ST0.x * s.x + s.z ; v (D3D) = 1 - ((1 - ST0.y) * s.y + s.w)
#   world layer: u = X / s.x + s.z     ; v (D3D) = 1 + Z / s.y - s.w      (X, Z DR2 world metres: s is metres per repeat)
#   mask = TBlendMap2 on layer 2's coordinates; terrain_infield also multiplies them by BlendMaskUVScale
# The blend formula itself is still a first approximation:
#   blend     = clamp((2 w - 1 + mask - 0.5) * softness + 0.5), w = Color0.R / 255
#   colour    = mix(layer1, layer2, blend) * mix(1, colour map factor (DR2_CM_GAIN), Colour map) * mix(1, 2 lightmap, Lightmap)
# The group's inputs "Colour map" and "Lightmap" (0..1) set how strongly the two maps tint the layers.

DR2_BLEND_SHADERS = ("terrain_road", "terrain_wsm_blend", "terrain_wsm_edge", "terrain_infield")
# terrain_infield_nm.fx has no TDiffuseSpecMap1: its two layers are Map2 and Map3 (with TNormalMap2/3 and Map2/3UVScaleAndOffset);
# TBlendMap2 is the mask and TBlendMap3, where present, the skid-mark overlay. _dr2_layer_slots gives the pair.


# which of the two layers each shader maps from the world position (the other one uses the mesh's ST0)
DR2_LAYER_WORLD = {"terrain_road": (False, False), "terrain_wsm_blend": (True, True), "terrain_wsm_edge": (False, True),
                   "terrain_infield": (True, True),
                   "terrain_rockbank": (False, False)}   # both layers on ST0, mixed by the vertex weight only (no mask); see
                                                         # _dr2_rockbank_group. Not in DR2_BLEND_SHADERS: it has its own group
# only for STJ's `tile` of mesh-UV layers: ST0 measured on road strips, 0.1741 uv per metre
DR2_STRIP_UV_PER_METRE = 0.1741
DR2_STRIP_M_PER_UV =1.0 / DR2_STRIP_UV_PER_METRE   # metres per ST0 unit on the road strips (5.74)
DR2_GC_STONES = False             # ground cover of the mesh kind (types t09/t10: pebble clusters on road edges). DR2's data places them, but the game
                                  # does not show them at those spots (compared in game: Spain start, Finland, Germany), and the part of its shader
                                  # that hides them is not known; off by default so the blend, USD and STJ scatter do not carry stones the game
                                  # does not draw. --stones 1 on the command line, or DR2_GC_STONES=1 in the environment, brings them back.


def _dr2_ground_kind(shader_group):
    g = _dr2_group_key(shader_group)
    kind = next((k for k in DR2_LAYER_WORLD if g.startswith(k)), None)
    if kind is None:
        raise ExportError(f"ground shader {shader_group}: layer coordinates not read from DR2's shader")
    return kind


def _dr2_layer_uv(world, so, mask_scale=(1.0, 1.0)):
    """(ku, kv, cu, cv) of a ground layer in Blender / USD image coordinates (v up): u = U ku + cu, v = V kv + cv, where
    (U, V) is the mesh's "st" (mesh layer) or the world position x, y in metres (world layer, primvar DR2_WorldUV)."""
    sx, sy, ox, oy = so
    if world:
        if not sx or not sy:
            raise ExportError(f"ground layer: a world-mapped layer with {sx}, {sy} metres per repeat")
        ku, kv = 1.0 / sx, 1.0 / sy
    else:
        ku, kv = sx, sy
    return ku * mask_scale[0], kv * mask_scale[1], ox * mask_scale[0], oy * mask_scale[1]


def _dr2_layer_slots(tex):
    """(first, second) layer numbers of a 2-layer terrain material: (1, 2), or (2, 3) when there is no TDiffuseSpecMap1."""
    return (1, 2) if tex.get("TDiffuseSpecMap1") or not tex.get("TDiffuseSpecMap3") else (2, 3)


def _sock(sockets, identifier):
    """A node socket by identifier (ShaderNodeMix has several sockets called A, B, Result: one per data type)."""
    return next(s for s in sockets if s.identifier == identifier)


def _vec4(consts, name, default):
    """A float4 shader constant as [x, y, z, w]; a single number (dr2-extract before 0.7 kept only the first float)
    is taken as a uniform scale without offset."""
    v = consts.get(name, default)
    if isinstance(v, (int, float)):
        v = [v, v, 0.0, 0.0]
    return [float(x) for x in (list(v) + [0.0, 0.0, 0.0, 0.0])[:4]]


def _dr2_lerp(b, a, c, f):
    """a + (c - a) * f on float sockets."""
    return b.math("MULTIPLY_ADD", 8, b.math("SUBTRACT", 8, c, a), f, a)


def _dr2_blend_group(name, imgs, consts, log, cm_decode=None):
    """Node group for one 2-layer terrain material; imgs: dict d1, d2, b2, cm, lm, n1, n2, wm -> image or None.
    Outputs Color, and Normal when a layer has a normal map. Input Wetness (0..1) darkens the ground where DR2's wet
    mask says water collects (an approximation: DR2's wet shading is not known)."""
    ng = bpy.data.node_groups.new(name, "ShaderNodeTree")
    ng.interface.new_socket("Color", in_out="OUTPUT", socket_type="NodeSocketColor")
    has_normals = bool(imgs.get("n1") or imgs.get("n2"))
    if has_normals:
        ng.interface.new_socket("Normal", in_out="OUTPUT", socket_type="NodeSocketVector")
    ng.interface.new_socket("Roughness", in_out="OUTPUT", socket_type="NodeSocketFloat")
    for sock_name, default in (("Colour map", 1.0), ("Lightmap", 1.0), ("Wetness", 0.0)):
        if sock_name == "Wetness" and not imgs.get("wm"):
            continue
        s = ng.interface.new_socket(sock_name, in_out="INPUT", socket_type="NodeSocketFloat")
        s.default_value, s.min_value, s.max_value = default, 0.0, 1.0
    b = _NodeBuilder(ng)
    gin = b.node("NodeGroupInput", 0)
    gin.hide = False

    def attr(attr_name, column):
        n = b.node("ShaderNodeAttribute", column, attribute_type="GEOMETRY", attribute_name=attr_name)
        sep = b.node("ShaderNodeSeparateXYZ", column + 1)
        ng.links.new(n.outputs["Vector"], sep.inputs[0])
        return sep

    st0, st1 = attr("ST0", 0), attr("ST1", 0)
    col = attr("Color0", 0)                                  # x, y, z = bytes A, R, G
    kind = imgs["shader"]
    w1, w2 = DR2_LAYER_WORLD[kind]
    world = attr("DR2_WorldUV", 0) if w1 or w2 else None     # world x, y in metres (set by _dr2_blend_terrain)

    def combine(x, y):
        c = b.node("ShaderNodeCombineXYZ", 3)
        ng.links.new(x, c.inputs[0])
        ng.links.new(y, c.inputs[1])
        return c.outputs[0]

    def atlas_uv(sep):
        """DR2 UV (v down) -> Blender image coordinates (v up)."""
        return combine(b.math("MULTIPLY_ADD", 2, sep.outputs[0], 1.0, 0.0), b.math("MULTIPLY_ADD", 2, sep.outputs[1], -1.0, 1.0))

    def layer_uv(is_world, so, mask_scale=(1.0, 1.0)):
        ku, kv, cu, cv = _dr2_layer_uv(is_world, so, mask_scale)
        if is_world:
            return combine(b.math("MULTIPLY_ADD", 2, world.outputs[0], ku, cu),
                           b.math("MULTIPLY_ADD", 2, world.outputs[1], kv, cv))
        return combine(b.math("MULTIPLY_ADD", 2, st0.outputs[0], ku, cu),
                       b.math("MULTIPLY_ADD", 2, st0.outputs[1], -kv, kv + cv))           # V = 1 - ST0.y

    def tex(img, vec, column, extension="REPEAT"):
        t = b.node("ShaderNodeTexImage", column, image=img, interpolation="Linear", extension=extension)
        ng.links.new(vec, t.inputs["Vector"])
        return t

    m1 = _vec4(consts, "Map1UVScaleAndOffset", [1, 1, 0, 0])
    m2 = _vec4(consts, "Map2UVScaleAndOffset", [1, 1, 0, 0])
    mask_scale = (1.0, 1.0)
    if kind == "terrain_infield":
        if "BlendMaskUVScale" not in consts:
            raise ExportError(f"{name}: terrain_infield without BlendMaskUVScale")
        mask_scale = tuple(_vec4(consts, "BlendMaskUVScale", [0, 0, 0, 0])[:2])
    soft = consts.get("BlendMaskSoftness", 5.0)
    soft = float(soft[0] if isinstance(soft, list) else soft)
    uv1, uv2 = layer_uv(w1, m1), layer_uv(w2, m2)
    flat = (0.5, 0.5, 1.0, 1.0)
    node1 = tex(imgs["d1"], uv1, 4) if imgs.get("d1") else None
    layer1 = node1.outputs["Color"] if node1 else (0.5, 0.5, 0.5, 1)
    rough = node1.outputs["Alpha"] if node1 else 0.9        # DR2: the alpha of TDiffuseSpecMap is the layer's roughness
    normal1 = tex(imgs["n1"], uv1, 4).outputs["Color"] if imgs.get("n1") else flat
    normal = normal1
    if imgs.get("d2"):
        node2 = tex(imgs["d2"], uv2, 4)
        layer2 = node2.outputs["Color"]
        normal2 = tex(imgs["n2"], uv2, 4).outputs["Color"] if imgs.get("n2") else flat
        mask = tex(imgs["b2"], layer_uv(w2, m2, mask_scale), 4).outputs["Color"] if imgs.get("b2") else 0.5
        w = b.math("DIVIDE", 5, col.outputs[1], 255.0)
        t = b.math("SUBTRACT", 6, b.math("MULTIPLY_ADD", 6, w, 2.0, mask), 1.5)
        blend = b.math("MULTIPLY_ADD", 7, t, soft, 0.5, clamp=True)
        mixed = []
        for a, c in ((layer1, layer2), (normal1, normal2)):
            mix = b.node("ShaderNodeMix", 8, data_type="RGBA", blend_type="MIX")
            ng.links.new(blend, _sock(mix.inputs, "Factor_Float"))
            b.feed(_sock(mix.inputs, "A_Color"), a)
            b.feed(_sock(mix.inputs, "B_Color"), c)
            mixed.append(_sock(mix.outputs, "Result_Color"))
        colour, normal = mixed
        rough = _dr2_lerp(b, rough, node2.outputs["Alpha"], blend)
    else:
        colour = layer1
    atlas = atlas_uv(st1)
    if imgs.get("wm"):
        # wet: colour x (1 - 0.45 x Wetness x wet mask); the mask is on the section atlas like the colour map
        wm = tex(imgs["wm"], atlas, 9, "EXTEND")
        wet = b.math("MULTIPLY", 10, gin.outputs["Wetness"], b.math("MULTIPLY", 10, wm.outputs["Color"], 0.45))
        colour = b.vmath("SCALE", 12, colour, scale=b.math("SUBTRACT", 11, 1.0, wet))
    for key, strength in (("cm", gin.outputs["Colour map"]), ("lm", gin.outputs["Lightmap"])):
        if not imgs.get(key):
            continue
        t = tex(imgs[key], atlas, 9, "EXTEND")
        t_out = t.outputs["Color"]
        tint = b.node("ShaderNodeMix", 10, data_type="RGBA", blend_type="MIX")
        ng.links.new(strength, _sock(tint.inputs, "Factor_Float"))
        neutral = 1.0 if key == "cm" else 0.5                      # the lightmap: x 2 of the stored value
        _sock(tint.inputs, "A_Color").default_value = (neutral, neutral, neutral, 1)
        ng.links.new(_dr2_cm_factor(b, 9, t_out, cm_decode) if key == "cm" else t_out, _sock(tint.inputs, "B_Color"))
        factor = _sock(tint.outputs, "Result_Color")
        colour = b.vmath("MULTIPLY", 12, colour, factor if key == "cm" else b.vmath("SCALE", 11, factor, scale=2.0))
    out = b.node("NodeGroupOutput", 20)
    out.hide = False
    ng.links.new(colour, out.inputs["Color"])
    b.feed(out.inputs["Roughness"], rough)
    if has_normals:
        # road / wsm shaders use the mesh's tangent frame (ST0); the infield's vertex shader builds a top-down one from the
        # normal (world X, Z), which is also what its world-mapped layers need
        tangent = None if kind == "terrain_infield" else \
            b.node("ShaderNodeTangent", 13, direction_type="UV_MAP", uv_map="UVMap").outputs["Tangent"]
        ng.links.new(_world_normal(b, normal, tangent, 14, DR2_TERRAIN_NORMAL_STRENGTH), out.inputs["Normal"])
    log.debug(f"node group {ng.name}: {kind}, layer UVs {m1[:2]}+{m1[2:]} / {m2[:2]}+{m2[2:]}, mask x {mask_scale}, "
              f"softness {soft}, "
              + ", ".join(f"{k} {imgs[k].name}" for k in ("d1", "d2", "b2", "cm", "lm", "n1", "n2", "wm") if imgs.get(k)))
    return ng


def _dr2_blend_terrain(objs, ir_dir, materials_json, log):
    """Puts the 2-layer terrain shader on terrain_road / terrain_wsm_* materials of meshes loaded from a dr2mesh (it
    reads the ST0, ST1 and Color0 attributes). Returns the number of materials converted."""
    if not os.path.isfile(materials_json):
        return 0
    entries = {m["name"]: m for m in json.load(open(materials_json, encoding="utf-8"))}
    mats = {}
    for o in objs:
        if o.type != "MESH" or not all(a in o.data.attributes for a in ("ST0", "ST1", "Color0")):
            continue
        for sm in o.data.materials:
            if sm is None:
                continue
            e = entries.get(sm.name) or entries.get(re.sub(r"\.\d{3}$", "", sm.name))
            if e and (e.get("shader_group") or "").startswith(DR2_BLEND_SHADERS):
                mats[sm.name] = (sm, e)
    if not mats:
        return 0
    tex_dir = os.path.join(ir_dir, "textures")

    def image(ref, colorspace):
        if not ref:
            return None
        p = os.path.join(tex_dir, os.path.splitext(ref.split("#")[-1])[0] + ".dds")
        if not os.path.isfile(p):
            return None
        try:
            img = bpy.data.images.load(p, check_existing=True)
        except RuntimeError as ex:
            log.warn(f"{os.path.basename(p)}: Blender cannot load it ({ex})")
            return None
        img.colorspace_settings.name = colorspace or _dr2_dds_colorspace(p)
        img.alpha_mode = "CHANNEL_PACKED"
        return img

    # world-mapped layers read the world position: a point attribute, so the USD / MaterialX export (which reads
    # attributes, not the geometry node) gets the same coordinates
    infield = {mn for mn, (_m, e_) in mats.items() if any(DR2_LAYER_WORLD[_dr2_ground_kind(e_.get("shader_group"))])}
    for o in objs:
        if o.type != "MESH" or "DR2_WorldUV" in o.data.attributes or not any(sm and sm.name in infield for sm in o.data.materials):
            continue
        me_ = o.data
        co = np.empty(len(me_.vertices) * 3, np.float32)
        me_.vertices.foreach_get("co", co)
        co = co.reshape(-1, 3)
        W = np.array(o.matrix_world)
        wp = co @ W[:3, :3].T + W[:3, 3]
        a_ = me_.attributes.new("DR2_WorldUV", "FLOAT2", "POINT")
        a_.data.foreach_set("vector", wp[:, :2].astype(np.float32).ravel())

    groups, done = {}, 0
    for mname, (m, e) in sorted(mats.items()):
        tex = {t["parameter"]: t["texture"] for t in e.get("textures") or []}
        consts = e.get("constants") or {}
        a_, b_ = _dr2_layer_slots(tex)
        if (a_, b_) != (1, 2):                       # terrain_infield: the layers are Map2 / Map3; the group reads Map1/Map2
            consts = dict(consts)
            consts["Map1UVScaleAndOffset"] = consts.get(f"Map{a_}UVScaleAndOffset", [1, 1, 0, 0])
            consts["Map2UVScaleAndOffset"] = consts.get(f"Map{b_}UVScaleAndOffset", [1, 1, 0, 0])
        imgs = {"shader": _dr2_ground_kind(e.get("shader_group")),
                "d1": image(tex.get(f"TDiffuseSpecMap{a_}"), "sRGB"), "d2": image(tex.get(f"TDiffuseSpecMap{b_}"), "sRGB"),
                "b2": image(tex.get("TBlendMap2"), None), "cm": image(tex.get("TColourMap"), None),
                "lm": image(tex.get("TAmbientOcclusion"), "Non-Color"),
                "n1": _dr2_normal_image(image(tex.get(f"TNormalMap{a_}"), "Non-Color"), ir_dir, log),
                "n2": _dr2_normal_image(image(tex.get(f"TNormalMap{b_}"), "Non-Color"), ir_dir, log),
                "wm": image(tex.get("TWetMask"), "Non-Color")}
        if imgs["d1"] is None:
            log.warn(f"material {mname}: TDiffuseSpecMap{a_} {tex.get(f'TDiffuseSpecMap{a_}')} not in textures/; keeps its texture")
            continue
        cm_decode = _dr2_cm_decode(ir_dir, tex.get("TColourMap")) if imgs["cm"] is not None else None
        key = (tuple(i if isinstance(i, str) else i.name if i else "" for i in imgs.values()), json.dumps(consts, sort_keys=True))
        if key not in groups:
            groups[key] = _dr2_blend_group(f"DR2 terrain {mname}", imgs, consts, log, cm_decode)
        nt = m.node_tree
        bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
        if bsdf is None:
            continue
        for link in list(bsdf.inputs["Base Color"].links):
            nt.links.remove(link)
        g = nt.nodes.new("ShaderNodeGroup")
        g.node_tree = groups[key]
        g.location = (bsdf.location.x - 300, bsdf.location.y + 200)
        g.label = f"DR2 {e.get('shader_group')}"
        nt.links.new(g.outputs["Color"], bsdf.inputs["Base Color"])
        if g.outputs.get("Normal") is not None:
            nt.links.new(g.outputs["Normal"], bsdf.inputs["Normal"])
        _dr2_link_roughness(m, nt, g, bsdf, "TDiffuseSpecMap alpha")
        m["dr2_live"] = 1
        if imgs["cm"] is not None:
            m["dr2_colourmap"] = imgs["cm"].name
        done += 1
    log.info(f"2-layer DR2 terrain shader (terrain_road / terrain_wsm) on {done} of {len(mats)} materials "
             f"({len(groups)} node groups); first approximation of DR2's blend")
    return done


def _dr2_volumetric_cones(me):
    """The light cones of a template mesh (faces of its volumetrics.fx materials, DR2's visible light beams of floodlights and
    helicopters), one per connected piece: [(apex, direction apex -> base, length, base radius)] in the mesh's own space."""
    idx = {i for i, m in enumerate(me.materials) if m and str(m.get("dr2_shader_group", "")).lower().startswith("volumetrics")}
    if not idx:
        return []
    parent = {}

    def find(a):
        while parent.setdefault(a, a) != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    key_of = {}

    def key(i):                                       # vertices at the same place are one (the mesh splits them at UV / normal seams)
        if i not in key_of:
            co = me.vertices[i].co
            key_of[i] = (round(co.x, 3), round(co.y, 3), round(co.z, 3))
        return key_of[i]

    for pl in me.polygons:
        if pl.material_index in idx:
            ks = [key(v) for v in pl.vertices]
            for k in ks[1:]:
                parent[find(k)] = find(ks[0])
    comps = {}
    for k in list(parent):
        comps.setdefault(find(k), []).append(k)
    out = []
    for vs in comps.values():
        co = np.array(vs, np.float64)
        if len(co) < 4:
            continue
        c = co.mean(axis=0)
        ax = np.linalg.svd(co - c, full_matrices=False)[2][0]
        t = (co - c) @ ax
        r = np.linalg.norm((co - c) - np.outer(t, ax), axis=1)
        span = float(t.max() - t.min())
        if span < 0.5:
            continue
        lo = float(r[t < t.min() + 0.1 * span].mean())
        hi = float(r[t > t.max() - 0.1 * span].mean())
        if lo <= hi:                                  # the narrow end is the apex
            apex, d, base_r = c + ax * t.min(), ax, hi
        else:
            apex, d, base_r = c + ax * t.max(), -ax, lo
        out.append((Vector(apex.tolist()), Vector(d.tolist()).normalized(), span, max(base_r, 1e-3)))
    return out


def _dr2_flipbook_first_frame(me):
    """object_animblend.fx materials (DR2's spinning rotor blades) hold NumberOfFrames pictures side by side in their texture,
    which DR2's shader steps through at FrameRate. The first frame is shown: u of UVMap is divided by the number of frames
    (approved 2026-11-30; the layout is read from the textures, not from the shader). Returns [{material, frames, frame_rate}]."""
    found = []
    for i, m in enumerate(me.materials):
        if not m or str(m.get("dr2_shader_group", "")).lower() != "object_animblend.fx":
            continue
        k = json.loads(m.get("dr2_constants") or "{}")
        n = int(k.get("NumberOfFrames") or 0)
        if n < 2 or not me.uv_layers:
            continue
        uv = me.uv_layers.get("UVMap") or me.uv_layers[0]
        used = False
        for pl in me.polygons:
            if pl.material_index == i:
                used = True
                for li in pl.loop_indices:
                    uv.data[li].uv.x /= n
        if used:
            found.append({"material": m.name, "frames": n, "frame_rate": k.get("FrameRate")})
    return found


def _dr2_remove_cone_faces(me):
    """Removes the volumetrics.fx faces (DR2's visible light beams, drawn by a shader with no texture) and their material slots;
    the spot lights made from them (_dr2_volumetric_cones, before this) stand for the beams. Returns the triangles removed."""
    idx = [i for i, m in enumerate(me.materials) if m and str(m.get("dr2_shader_group", "")).lower().startswith("volumetrics")]
    if not idx:
        return 0
    import bmesh
    before = len(me.polygons)
    bm = bmesh.new()
    bm.from_mesh(me)
    bmesh.ops.delete(bm, geom=[f for f in bm.faces if f.material_index in idx], context="FACES")
    bm.to_mesh(me)
    bm.free()
    for i in reversed(idx):
        me.materials.pop(index=i)                     # Blender moves the faces of later slots down
    return before - len(me.polygons)


_ATLAS_CACHE = {}


def _atlas_island_mask(img):
    """(mask, share) for a texture that is an atlas: mask = True on the islands (pixels that are not the flat background
    colour), share = fraction of the image that is that background (more than 30 % of the image is one nearly uniform
    colour). None for any other texture (or one Blender could not load)."""
    if img.name in _ATLAS_CACHE:
        return _ATLAS_CACHE[img.name]
    res = None
    try:
        w, h = img.size
        if w > 0 and h > 0 and img.channels >= 3:
            px = np.empty(w * h * 4, np.float32)
            img.pixels.foreach_get(px)
            px = px.reshape(h, w, 4)[:, :, :3]
            sy, sx = max(1, h // 256), max(1, w // 256)
            px = px[::sy, ::sx]
            q = np.clip((px * 15.999).astype(np.int32), 0, 15)
            key = (q[:, :, 0] * 256 + q[:, :, 1] * 16 + q[:, :, 2]).ravel()
            mode = np.bincount(key).argmax()
            bg = px.reshape(-1, 3)[key == mode].mean(axis=0)
            far = np.abs(px - bg).max(axis=2) > 0.06
            share = 1.0 - float(far.mean())
            if 0.30 < share < 0.98:
                res = (far, share)
    except (RuntimeError, ValueError, MemoryError):
        res = None
    _ATLAS_CACHE[img.name] = res
    return res


def _dr2_validate_atlas_uvs(objs, log):
    """A single-texture material whose texture is an atlas (islands on a flat background) shows the background where its
    UV set does not land on an island (Greece's mid infield read the section atlas through UVMap and came out lavender).
    For every such material the UV set that puts at least 95 % of the triangle corners on islands is wired to the image
    node (the Blender material then says which UV it reads, and the USD primvar follows). Returns the number of materials
    changed."""
    stats = {}                                     # material name -> {uv layer name: [on island, corners]}
    nodes_of = {}
    for o in objs:
        me = o.data if o.type == "MESH" else None
        if me is None or len(me.uv_layers) < 2:
            continue
        mi = None
        for si, slot in enumerate(o.material_slots):
            m = slot.material
            if m is None or m.node_tree is None or m.get("dr2_live"):
                continue
            if m.name not in nodes_of:
                bsdf = next((n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
                if bsdf is not None and (bsdf.inputs["Alpha"].is_linked or m.get("dr2_alpha_rule")):
                    nodes_of[m.name] = None                  # cut-outs and decals: the transparent part is not "background"
                    continue
                links = bsdf.inputs["Base Color"].links if bsdf else []
                n = links[0].from_node if links else None
                nodes_of[m.name] = n if n is not None and n.type == "TEX_IMAGE" and n.image is not None                     and not n.inputs["Vector"].is_linked else None
            node = nodes_of[m.name]
            if node is None:
                continue
            at = _atlas_island_mask(node.image)
            if at is None:
                continue
            far = at[0]
            if mi is None:
                mi = np.zeros(len(me.polygons), np.int64)
                me.polygons.foreach_get("material_index", mi)
                counts = np.empty(len(me.polygons), np.int64)
                me.polygons.foreach_get("loop_total", counts)
                face_of_loop = np.repeat(np.arange(len(me.polygons)), counts)
            sel = mi[face_of_loop] == si
            if not sel.any():
                continue
            hh, ww = far.shape
            for layer in me.uv_layers:
                uv = np.empty(len(layer.data) * 2, np.float32)
                layer.data.foreach_get("uv", uv)
                uv = uv.reshape(-1, 2)[sel]
                ix = np.clip(((uv[:, 0] % 1.0) * ww).astype(np.int64), 0, ww - 1)
                iy = np.clip(((uv[:, 1] % 1.0) * hh).astype(np.int64), 0, hh - 1)
                st = stats.setdefault(m.name, {}).setdefault(layer.name, [0, 0])
                st[0] += int(far[iy, ix].sum())
                st[1] += int(len(uv))
    changed = 0
    for mname, per in stats.items():
        frac = {k: (v[0] / v[1] if v[1] else 0.0) for k, v in per.items()}
        declared = "UVMap"
        if frac.get(declared, 0.0) >= 0.95:
            continue
        best = max(frac, key=frac.get)
        node = nodes_of[mname]
        if frac[best] >= 0.95 and best != declared:
            nt = bpy.data.materials[mname].node_tree
            uvn = nt.nodes.new("ShaderNodeUVMap")
            uvn.uv_map = best
            uvn.location = (node.location.x - 220, node.location.y)
            nt.links.new(uvn.outputs["UV"], node.inputs["Vector"])
            bpy.data.materials[mname]["dr2_uv_checked"] = best
            changed += 1
            log.info(f"material {mname}: texture {node.image.name} is an atlas; UV {declared} covers {frac.get(declared, 0):.0%} "
                     f"of the corners on its islands, {best} {frac[best]:.0%}: reads {best}")
        else:
            (log.warn if frac[best] >= 0.5 else log.debug)(
                f"material {mname}: texture {node.image.name} is an atlas but no UV set puts 95 % of the corners on its "
                f"islands (best {best} {frac[best]:.0%}, {declared} {frac.get(declared, 0):.0%})")
    return changed


def _dr2_rockbank_group(name, imgs, consts, log, cm_decode=None):
    """Node group of terrain_rockbank (rock banks and slopes beside the road): two detail layers (Map1 / Map2 scale and
    offset on ST0) mixed by the vertex weight (Color0 R), x the colour map (read on ST1.xy, the section atlas) decoded as
    texel x TColourMapChannelScale + TColourMapChannelMin, x 4.594793 x 0.96.
    imgs: d1, d2, n1, n2, cm. Output Color, and Normal when a layer has a normal map."""
    ng = bpy.data.node_groups.new(name, "ShaderNodeTree")
    ng.interface.new_socket("Color", in_out="OUTPUT", socket_type="NodeSocketColor")
    has_normals = bool(imgs.get("n1") or imgs.get("n2"))
    if has_normals:
        ng.interface.new_socket("Normal", in_out="OUTPUT", socket_type="NodeSocketVector")
    b = _NodeBuilder(ng)
    n = b.node("ShaderNodeAttribute", 0, attribute_type="GEOMETRY", attribute_name="Color0")
    col = b.node("ShaderNodeSeparateXYZ", 1)                          # x, y, z = bytes A, R, G
    ng.links.new(n.outputs["Vector"], col.inputs[0])

    def uv_map(uv_name, scale_offset=None):
        """UV map made by the importer from the ST streams (v flipped): UVMap = ST0.xy, .002 = ST1.xy; DR2's
        u x scale + offset, (1 - v) x scale + offset become Blender u x sx + ox, v x sy + oy."""
        u = b.node("ShaderNodeUVMap", 2, uv_map=uv_name).outputs["UV"]
        if scale_offset is None:
            return u
        sx, sy, ox, oy = scale_offset
        return b.vmath("MULTIPLY_ADD", 3, u, (sx, sy, 1.0), (ox, oy, 0.0))

    alphas = {}

    def tex(key, vec, extension="REPEAT"):
        t = b.node("ShaderNodeTexImage", 4, image=imgs[key], interpolation="Linear", extension=extension)
        ng.links.new(vec, t.inputs["Vector"])
        alphas[key] = t.outputs["Alpha"]
        return t.outputs["Color"]

    ng.interface.new_socket("Roughness", in_out="OUTPUT", socket_type="NodeSocketFloat")
    m1 = _vec4(consts, "Map1UVScaleAndOffset", [1, 1, 0, 0])
    m2 = _vec4(consts, "Map2UVScaleAndOffset", [1, 1, 0, 0])
    uv1, uv2 = uv_map("UVMap", m1), uv_map("UVMap", m2)
    w = b.math("DIVIDE", 5, col.outputs[1], 255.0)
    flat = (0.5, 0.5, 1.0, 1.0)

    def mix(a, c):
        m = b.node("ShaderNodeMix", 8, data_type="RGBA", blend_type="MIX")
        ng.links.new(w, _sock(m.inputs, "Factor_Float"))
        b.feed(_sock(m.inputs, "A_Color"), a)
        b.feed(_sock(m.inputs, "B_Color"), c)
        return _sock(m.outputs, "Result_Color")

    colour = tex("d1", uv1)
    rough = alphas["d1"]
    normal = tex("n1", uv1) if imgs.get("n1") else flat
    if imgs.get("d2"):
        colour = mix(colour, tex("d2", uv2))
        rough = _dr2_lerp(b, rough, alphas["d2"], w)
        normal = mix(normal, tex("n2", uv2) if imgs.get("n2") else flat)
    if imgs.get("cm"):
        cm = tex("cm", uv_map("UVMap.002"), "EXTEND")
        colour = b.vmath("MULTIPLY", 12, colour, _dr2_cm_factor(b, 11, cm, cm_decode))
    out = b.node("NodeGroupOutput", 20)
    out.hide = False
    ng.links.new(colour, out.inputs["Color"])
    ng.links.new(rough, out.inputs["Roughness"])
    if has_normals:
        tangent = b.node("ShaderNodeTangent", 13, direction_type="UV_MAP", uv_map="UVMap").outputs["Tangent"]
        ng.links.new(_world_normal(b, normal, tangent, 14, DR2_TERRAIN_NORMAL_STRENGTH), out.inputs["Normal"])
    log.debug(f"node group {ng.name}: layer UVs {m1} / {m2}, " + ", ".join(f"{k} {v.name}" for k, v in imgs.items() if v))
    return ng


def _dr2_rockbank_terrain(objs, ir_dir, materials_json, log):
    """terrain_rockbank materials (meshes from a dr2mesh) get the DR2 2-layer rockbank shader. Returns the count."""
    if not os.path.isfile(materials_json):
        return 0
    entries = {m["name"]: m for m in json.load(open(materials_json, encoding="utf-8"))}
    tex_dir = os.path.join(ir_dir, "textures")

    def image(ref, colorspace):
        if not ref:
            return None
        p = os.path.join(tex_dir, os.path.splitext(ref.split("#")[-1])[0] + ".dds")
        if not os.path.isfile(p):
            return None
        try:
            img = bpy.data.images.load(p, check_existing=True)
        except RuntimeError as ex:
            log.warn(f"{os.path.basename(p)}: Blender cannot load it ({ex})")
            return None
        img.colorspace_settings.name = colorspace or _dr2_dds_colorspace(p)
        img.alpha_mode = "CHANNEL_PACKED"
        return img

    mats = {}
    for o in objs:
        if o.type != "MESH" or not all(a in o.data.attributes for a in ("ST0", "ST1", "Color0")):
            continue
        for sm in o.data.materials:
            e = sm and (entries.get(sm.name) or entries.get(re.sub(r"\.\d{3}$", "", sm.name)))
            if e and (e.get("shader_group") or "").startswith("terrain_rockbank") and not sm.get("dr2_live"):
                mats[sm.name] = (sm, e)
    groups, done = {}, 0
    for mname, (m, e) in sorted(mats.items()):
        tex = {t["parameter"]: t["texture"] for t in e.get("textures") or []}
        consts = e.get("constants") or {}
        imgs = {"d1": image(tex.get("TDiffuseSpecMap1"), "sRGB"), "d2": image(tex.get("TDiffuseSpecMap2"), "sRGB"),
                "n1": _dr2_normal_image(image(tex.get("TNormalMap1"), "Non-Color"), ir_dir, log),
                "n2": _dr2_normal_image(image(tex.get("TNormalMap2"), "Non-Color"), ir_dir, log),
                "cm": image(tex.get("TColourMap"), None)}
        if imgs["d1"] is None:
            continue
        key = (tuple(i.name if i else "" for i in imgs.values()), json.dumps(consts, sort_keys=True))
        if key not in groups:
            groups[key] = _dr2_rockbank_group(f"DR2 terrain rockbank {mname}", imgs, consts, log,
                                              _dr2_cm_decode(ir_dir, tex.get("TColourMap")) if imgs["cm"] is not None else None)
        nt = m.node_tree
        bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
        if bsdf is None:
            continue
        for link in list(bsdf.inputs["Base Color"].links):
            nt.links.remove(link)
        g = nt.nodes.new("ShaderNodeGroup")
        g.node_tree = groups[key]
        g.location = (bsdf.location.x - 300, bsdf.location.y + 200)
        g.label = f"DR2 {e.get('shader_group')}"
        nt.links.new(g.outputs["Color"], bsdf.inputs["Base Color"])
        if g.outputs.get("Normal") is not None:
            nt.links.new(g.outputs["Normal"], bsdf.inputs["Normal"])
        _dr2_link_roughness(m, nt, g, bsdf, "TDiffuseSpecMap alpha")
        m["dr2_live"] = 1
        if imgs["cm"] is not None:
            m["dr2_colourmap"] = imgs["cm"].name
        done += 1
    if done:
        log.info(f"terrain_rockbank shader (2 layers + colour map) on {done} materials")
    return done


def _dr2_vista_uv_frame(objs, materials):
    """FACE attributes DR2_dPdu / DR2_dPdv on the vista meshes: the world-space derivatives of the position by ST1.xy (DR2's
    v, downwards) of every triangle. terrain_track_vista_d4's pixel shader builds the tangent frame of its detail normals
    from the screen derivatives of exactly these two; MaterialX and Blender have no tangent for a second UV set. Zero where a
    triangle has no UV area (the detail normals then do nothing there)."""
    for o in objs:
        if o.type != "MESH" or "DR2_dPdu" in o.data.attributes or not any(sm and sm.name in materials for sm in o.data.materials):
            continue
        me = o.data
        uvl = me.uv_layers.get("UVMap.002")
        if uvl is None:
            raise ExportError(f"vista mesh {o.name}: no UVMap.002 (ST1.xy)")
        nl, nf = len(me.loops), len(me.polygons)
        total = np.empty(nf, np.int32)
        me.polygons.foreach_get("loop_total", total)
        if (total != 3).any():
            raise ExportError(f"vista mesh {o.name}: faces that are not triangles")
        start = np.empty(nf, np.int32)
        me.polygons.foreach_get("loop_start", start)
        vi = np.empty(nl, np.int32)
        me.loops.foreach_get("vertex_index", vi)
        co = np.empty(len(me.vertices) * 3, np.float32)
        me.vertices.foreach_get("co", co)
        W = np.array(o.matrix_world, np.float64)
        co = co.reshape(-1, 3).astype(np.float64) @ W[:3, :3].T + W[:3, 3]
        uv = np.empty(nl * 2, np.float32)
        uvl.data.foreach_get("uv", uv)
        uv = uv.reshape(-1, 2).astype(np.float64)
        uv[:, 1] = 1.0 - uv[:, 1]                                       # DR2's v
        corners = start[:, None] + np.arange(3)
        p, t = co[vi[corners]], uv[corners]
        e1, e2 = p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]
        a, b = t[:, 1] - t[:, 0], t[:, 2] - t[:, 0]
        det = a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0]
        ok = np.abs(det) > 1e-12
        inv = np.where(ok, 1.0 / np.where(ok, det, 1.0), 0.0)[:, None]
        du = (e1 * b[:, 1:2] - e2 * a[:, 1:2]) * inv
        dv = (e2 * a[:, 0:1] - e1 * b[:, 0:1]) * inv
        for name, data in (("DR2_dPdu", du), ("DR2_dPdv", dv)):
            attr = me.attributes.new(name, "FLOAT_VECTOR", "FACE")
            attr.data.foreach_set("vector", data.astype(np.float32).ravel())


def _dr2_vista_group(name, imgs, cm_decode, scales, log, array=False):
    """Node group of terrain_track_vista_d4(_array), the NONLOD tier, as its pixel shader does it: 3 detail
    layers at ST0.xy / ST0.zw / ST1.zw, layer 2 and 3 blended by sat((layer mask - (1 - largeBlend x vertex weight)) x 4),
    then x the large colour map (ST1.xy, sRGB): (linear x ChannelScale + ChannelMin) x 4.594793 x 0.96.
    Normal (world space): the vertex normal mixed with TlargeNormalMap (a world-space normal, ST1.xy) by the vertex colour's
    blue; the three TNormalMaps blended with the same factors as the colour; that blend applied on a tangent frame from the
    derivatives by ST1.xy (_dr2_vista_uv_frame). Normal maps: x = red x alpha, y = green, +1/510, z rebuilt, xy x scale.
    scales = (largeNormalScale, normal1Scale, normal2Scale, normal3Scale). Left out: the lightmap term and wetness.
    Roughness: the layers' colour alpha, blended like the colour; in terrain_track_vista_d4_array (array=True) it is the
    blue of the normal map of the last enabled layer, not blended (that pixel shader keeps the last sample's blue)."""
    ng = bpy.data.node_groups.new(name, "ShaderNodeTree")
    ng.interface.new_socket("Color", in_out="OUTPUT", socket_type="NodeSocketColor")
    ng.interface.new_socket("Roughness", in_out="OUTPUT", socket_type="NodeSocketFloat")
    ng.interface.new_socket("Normal", in_out="OUTPUT", socket_type="NodeSocketVector")
    b = _NodeBuilder(ng)
    alphas, samples = {}, {}

    n = b.node("ShaderNodeAttribute", 0, attribute_type="GEOMETRY", attribute_name="Color0")
    col = b.node("ShaderNodeSeparateXYZ", 1)                          # x, y, z = bytes A, R, G
    ng.links.new(n.outputs["Vector"], col.inputs[0])

    def uv(name):
        """UV map `name` (the importer made them from the ST streams, v already flipped): UVMap = ST0.xy, .001 = ST0.zw,
        .002 = ST1.xy, .003 = ST1.zw."""
        return b.node("ShaderNodeUVMap", 2, uv_map=name).outputs["UV"]

    def tex(key, vec, extension="REPEAT"):
        if key not in samples:
            t = b.node("ShaderNodeTexImage", 4, image=imgs[key], interpolation="Linear", extension=extension)
            ng.links.new(vec, t.inputs["Vector"])
            alphas[key] = t.outputs["Alpha"]
            samples[key] = t.outputs["Color"]
        return samples[key]

    def channel(colour, i):
        sep = b.node("ShaderNodeSeparateXYZ", 5)
        ng.links.new(colour, sep.inputs[0])
        return sep.outputs[i]

    def vec(op, column, x, y=None):
        v = b.node("ShaderNodeVectorMath", column, operation=op)
        b.feed(v.inputs[0], x)
        if y is not None:
            b.feed(v.inputs[1], y)
        return v.outputs["Value" if op == "DOT_PRODUCT" else "Vector"]

    def scaled(column, v, s):
        return b.vmath("SCALE", column, v, scale=s)

    def combine(column, x, y, z):
        c = b.node("ShaderNodeCombineXYZ", column)
        for sock, value in zip(c.inputs, (x, y, z)):
            b.feed(sock, value)
        return c.outputs[0]

    def unpack(key, uvn, k, extension="REPEAT"):
        """DR2's normal-map decode: (x, y, z) after the xy scale and normalisation."""
        colour = tex(key, uvn, extension)
        bias = 1.0 / 510.0
        x = b.math("SUBTRACT", 13, b.math("MULTIPLY", 12, b.math("ADD", 11, b.math("MULTIPLY", 10, channel(colour, 0), alphas[key]),
                                                                bias), 2.0), 1.0)
        y = b.math("SUBTRACT", 13, b.math("MULTIPLY", 12, b.math("ADD", 11, channel(colour, 1), bias), 2.0), 1.0)
        zz = b.math("SUBTRACT", 15, 1.0, b.math("ADD", 14, b.math("MULTIPLY", 14, x, x), b.math("MULTIPLY", 14, y, y)))
        z = b.math("SQRT", 17, b.math("MAXIMUM", 16, zz, 1e-5))
        return vec("NORMALIZE", 20, combine(19, b.math("MULTIPLY", 18, x, k), b.math("MULTIPLY", 18, y, k), z))

    def mix_vec(column, x, y, f):
        return vec("ADD", column + 2, x, scaled(column + 1, vec("SUBTRACT", column, y, x), f))

    uv1, uv2, uv3, big = uv("UVMap"), uv("UVMap.001"), uv("UVMap.003"), uv("UVMap.002")
    colour = tex("d1", uv1)
    rough = alphas["d1"]
    large_blend = tex("lb", big, "EXTEND") if imgs.get("lb") else None
    factors = []                                        # (layer number, its UV, blend factor)
    for layer, uvn, mask_key, weight_i, lb_i in (("d2", uv2, "b2", 1, 0), ("d3", uv3, "b3", 2, 1)):
        if not imgs.get(layer):
            continue
        mask = channel(tex(mask_key, uvn), 0) if imgs.get(mask_key) else 0.5
        thr = 1.0
        if large_blend is not None:
            w = b.math("DIVIDE", 6, col.outputs[weight_i], 255.0)
            thr = b.math("SUBTRACT", 7, 1.0, b.math("MULTIPLY", 6, channel(large_blend, lb_i), w))
        f = b.math("MULTIPLY", 8, b.math("SUBTRACT", 7, mask, thr), 4.0, clamp=True)
        factors.append((int(layer[1]), uvn, f))
        mix = b.node("ShaderNodeMix", 9, data_type="RGBA", blend_type="MIX")
        ng.links.new(f, _sock(mix.inputs, "Factor_Float"))
        b.feed(_sock(mix.inputs, "A_Color"), colour)
        ng.links.new(tex(layer, uvn), _sock(mix.inputs, "B_Color"))
        colour = _sock(mix.outputs, "Result_Color")
        rough = _dr2_lerp(b, rough, alphas[layer], f)
    if array:
        n_key, n_uv = ("n3", uv3) if imgs.get("d3") else ("n2", uv2) if imgs.get("d2") else ("n1", uv1)
        rough = channel(tex(n_key, n_uv), 2)
    if imgs.get("cm"):
        cm = tex("cm", big, "EXTEND")
        colour = b.vmath("MULTIPLY", 12, colour, _dr2_cm_factor(b, 11, cm, cm_decode))

    # normal: large (world) mixed with the vertex normal by the vertex colour's blue (the byte attribute's alpha)
    large = unpack("ln", big, scales[0], "EXTEND")
    lx, ly, lz = (channel(large, i) for i in range(3))                  # DR2 world (x, z_tex, y) = Blender (x, -y, z)
    large = combine(22, lx, b.math("MULTIPLY", 21, ly, -1.0), lz)
    geo = b.node("ShaderNodeNewGeometry", 22).outputs["Normal"]
    weight = b.math("DIVIDE", 22, n.outputs["Alpha"], 255.0)
    base = vec("NORMALIZE", 27, mix_vec(24, geo, large, weight))
    detail = unpack("n1", uv1, scales[1])
    for number, uvn, f in factors:
        detail = mix_vec(28, detail, unpack(f"n{number}", uvn, scales[number]), f)
    # frame: T = s cross(dP/dv, N) / m, B = s cross(N, dP/du) / m, s = sign(N . (dP/du x dP/dv)), m = the longer of the two
    du, dv = (b.node("ShaderNodeAttribute", 31, attribute_type="GEOMETRY", attribute_name=a).outputs["Vector"]
              for a in ("DR2_dPdu", "DR2_dPdv"))
    ct = vec("CROSS_PRODUCT", 32, dv, base)
    cb = vec("CROSS_PRODUCT", 32, base, du)
    facing = vec("DOT_PRODUCT", 33, base, vec("CROSS_PRODUCT", 32, du, dv))
    sign = b.math("SUBTRACT", 35, 1.0, b.math("MULTIPLY", 34, b.math("LESS_THAN", 34, facing, 0.0), 2.0))
    longer = b.math("MAXIMUM", 35, b.math("SQRT", 34, vec("DOT_PRODUCT", 33, ct, ct)),
                    b.math("SQRT", 34, vec("DOT_PRODUCT", 33, cb, cb)))
    s_over_m = b.math("DIVIDE", 37, sign, b.math("MAXIMUM", 36, longer, 1e-9))
    tx = scaled(39, ct, b.math("MULTIPLY", 38, s_over_m, channel(detail, 0)))
    by = scaled(39, cb, b.math("MULTIPLY", 38, s_over_m, channel(detail, 1)))
    nz = scaled(39, base, channel(detail, 2))
    normal = vec("NORMALIZE", 42, vec("ADD", 41, vec("ADD", 40, tx, by), nz))

    out = b.node("NodeGroupOutput", 45)
    out.hide = False
    ng.links.new(colour, out.inputs["Color"])
    ng.links.new(rough, out.inputs["Roughness"])
    ng.links.new(normal, out.inputs["Normal"])
    log.debug(f"node group {ng.name}: " + ", ".join(f"{k} {v.name}" for k, v in imgs.items() if v) + f"; normal scales {scales}")
    return ng


def _dr2_vista_terrain(objs, ir_dir, materials_json, log):
    """terrain_track_vista_d4 materials of the vista (NONLOD tier) get the DR2 3-layer macro shader. Returns the count."""
    if not os.path.isfile(materials_json):
        return 0
    entries = {m["name"]: m for m in json.load(open(materials_json, encoding="utf-8"))}
    tex_dir = os.path.join(ir_dir, "textures")

    def image(ref, colorspace):
        if not ref:
            return None
        p = os.path.join(tex_dir, os.path.splitext(ref.split("#")[-1])[0] + ".dds")
        if not os.path.isfile(p):
            return None
        try:
            img = bpy.data.images.load(p, check_existing=True)
        except RuntimeError as ex:
            log.warn(f"{os.path.basename(p)}: Blender cannot load it ({ex})")
            return None
        img.colorspace_settings.name = colorspace or _dr2_dds_colorspace(p)
        img.alpha_mode = "CHANNEL_PACKED"
        return img

    mats = {}
    for o in objs:
        if o.type != "MESH" or not all(a in o.data.attributes for a in ("ST0", "ST1", "Color0")):
            continue
        for sm in o.data.materials:
            e = sm and (entries.get(sm.name) or entries.get(re.sub(r"\.\d{3}$", "", sm.name)))
            if e and (e.get("shader_group") or "").startswith("terrain_track_vista_d4"):
                mats[sm.name] = (sm, e)
    _dr2_vista_uv_frame(objs, set(mats))
    groups, done = {}, 0
    for mname, (m, e) in sorted(mats.items()):
        tex = {t["parameter"]: t["texture"] for t in e.get("textures") or []}
        imgs = {"d1": image(tex.get("TDiffuseSpecMap1"), "sRGB"), "d2": image(tex.get("TDiffuseSpecMap2"), "sRGB"),
                "d3": image(tex.get("TDiffuseSpecMap3"), "sRGB"), "b2": image(tex.get("TBlendMap2"), None),
                "b3": image(tex.get("TBlendMap3"), None), "cm": image(tex.get("TlargeColourMap"), None),
                "lb": image(tex.get("TlargeBlendMap"), None),
                "ln": image(tex.get("TlargeNormalMap"), "Non-Color")}
        if imgs["d1"] is None:
            continue
        if not e.get("constants", {}).get("enableLayer2", 1):
            imgs["d2"] = None
        if not e.get("constants", {}).get("enableLayer3", 1):
            imgs["d3"] = None
        array = _dr2_group_key(e.get("shader_group", "")) == "terrain_track_vista_d4_array"
        for k in ("1", "2", "3"):                           # raw normal maps (array: their blue is DR2's roughness)
            imgs["n" + k] = image(tex.get("TNormalMap" + k), "Non-Color") if imgs["d" + k] else None
        missing = [p_ for p_, k in (("TlargeNormalMap", "ln"),) if imgs[k] is None] + \
                  [f"TNormalMap{k}" for k in "123" if imgs["d" + k] is not None and imgs["n" + k] is None]
        if missing:
            raise ExportError(f"material {mname}: terrain_track_vista_d4 without {', '.join(missing)}")
        scales = []
        for c in ("largeNormalScale", "normal1Scale", "normal2Scale", "normal3Scale"):
            if c not in (e.get("constants") or {}):
                raise ExportError(f"material {mname}: terrain_track_vista_d4 without the constant {c}")
            v = e["constants"][c]
            scales.append(float(v[0] if isinstance(v, list) else v))
        key = (array, tuple(scales)) + tuple(i.name if i else "" for i in imgs.values())
        if key not in groups:
            groups[key] = _dr2_vista_group(f"DR2 vista {mname}", imgs,
                                           _dr2_cm_decode(ir_dir, tex.get("TlargeColourMap")) if imgs["cm"] is not None else None,
                                           tuple(scales), log, array)
        nt = m.node_tree
        bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
        if bsdf is None:
            continue
        for link in list(bsdf.inputs["Base Color"].links) + list(bsdf.inputs["Normal"].links):
            nt.links.remove(link)
        g = nt.nodes.new("ShaderNodeGroup")
        g.node_tree = groups[key]
        g.location = (bsdf.location.x - 300, bsdf.location.y + 200)
        g.label = f"DR2 {e.get('shader_group')}"
        nt.links.new(g.outputs["Color"], bsdf.inputs["Base Color"])
        nt.links.new(g.outputs["Normal"], bsdf.inputs["Normal"])
        m["dr2_vista_normals"] = 1
        _dr2_link_roughness(m, nt, g, bsdf, "TNormalMap.B of the last layer" if array else "TDiffuseSpecMap alpha")
        done += 1
    if done:
        log.info(f"vista: terrain_track_vista_d4 shader (3 layers, their normals, large colour and normal maps) on {done} materials")
    return done


def _dr2_ground_mode(context, mode, log):
    """Switches the terrain between the live DR2 shader ("live") and dr2-extract's baked tiles ("bake"). Returns the
    number of faces changed. The bake needs render/ground_bake from dr2-extract stage-ir --bake-ground."""
    s = context.scene.dr2_stage
    objs = [o for o in collection_objects(s.terrain_collection) if o.type == "MESH"]
    ir_dir = context.scene.get("dr2_ir_dir", "")
    changed = 0
    if mode == "bake":
        if not ir_dir or not os.path.isfile(os.path.join(ir_dir, "render", "ground_bake", "manifest.json")):
            raise ExportError("no DR2 ground bake for this scene: extract the stage with 'Bake DR2 ground colours'")
        tiers = tuple(context.scene.get("dr2_bake_tiers", ("low",))) or ("low",)
        changed = _apply_ground_bake(objs, ir_dir, log, tiers)
    else:
        for o in objs:
            me = o.data
            a = me.attributes.get("dr2_material_index")
            if a is None:
                continue
            mi = np.empty(len(me.polygons), dtype=np.int32)
            a.data.foreach_get("value", mi)
            me.polygons.foreach_set("material_index", mi)
            me.update()
            changed += len(mi)
    context.scene["dr2_ground_mode"] = mode
    log.info(f"terrain ground: {mode} ({changed} {'tiles' if mode == 'bake' else 'faces'})")
    return changed


def _frame_views(points_bl, log):
    """Points every 3D view of the file at the route and lets it see the 10 km vista (works headless too)."""
    p = np.array(points_bl)
    lo, hi = p.min(axis=0), p.max(axis=0)
    centre = Vector(((lo + hi) / 2).tolist())
    size = float(max(hi - lo))
    n = 0
    for scr in bpy.data.screens:
        for area in scr.areas:
            if area.type != "VIEW_3D":
                continue
            for sp in area.spaces:
                if sp.type == "VIEW_3D":
                    sp.clip_end = max(sp.clip_end, 30000)
                    sp.clip_start = max(sp.clip_start, 0.1)
                    # Solid mode greys out every material by default; show the image textures (cheap, unlike
                    # Material Preview, which compiles an EEVEE shader per material on a big stage)
                    sp.shading.color_type = "TEXTURE"
                    r3d = sp.region_3d
                    if r3d is not None:
                        r3d.view_location = centre
                        r3d.view_distance = size * 0.9
                        n += 1
    log.debug(f"framed {n} 3D views on the route, solid shading shows textures (centre {tuple(round(x) for x in centre)}, size {size:.0f} m)")


GRASS_GROUP = "DR2_GrassScatter"
_UNSET = object()


def _mod_input(mod, identifier, value=_UNSET, default=None):
    """Reads (and with value, sets) a geometry-nodes modifier input: Blender 5.2 keeps them in
    mod.properties.inputs.<identifier>.value, earlier versions as ID properties mod[identifier]."""
    ins = getattr(getattr(mod, "properties", None), "inputs", None)
    if ins is not None and hasattr(ins, identifier):
        item = getattr(ins, identifier)
        if value is not _UNSET:
            item.value = value
        return item.value
    if value is not _UNSET:
        mod[identifier] = value
    return mod.get(identifier, default)


def _grass_node_group(oversample):
    """Geometry nodes for the ground-cover point cloud: a card instance per point (Pick Instance from the cards
    collection, by the point's dr2_variant = the card's place in name order), turned by dr2_heading about Z and scaled
    by dr2_scale; only points with dr2_rank < Density / oversample (Density 1 = DR2's spacing)."""
    ng = bpy.data.node_groups.get(GRASS_GROUP)
    if ng is not None:
        return ng
    ng = bpy.data.node_groups.new(GRASS_GROUP, "GeometryNodeTree")
    if hasattr(ng, "is_modifier"):
        ng.is_modifier = True
    ng.interface.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    d = ng.interface.new_socket("Density", in_out="INPUT", socket_type="NodeSocketFloat")
    d.default_value, d.min_value, d.max_value = 1.0, 0.0, float(oversample)
    d.description = "1 = DR2's own spacing; up to %g times as many clumps" % oversample
    cs = ng.interface.new_socket("Cards", in_out="INPUT", socket_type="NodeSocketCollection")
    cs.description = "One card object per variant, in variant (name) order"
    ng.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    N, L = ng.nodes, ng.links
    gi, go = N.new("NodeGroupInput"), N.new("NodeGroupOutput")
    gi.location, go.location = (-900, 0), (500, 0)

    def attr(name, dtype, y):
        n = N.new("GeometryNodeInputNamedAttribute")
        n.data_type = dtype
        n.inputs["Name"].default_value = name
        n.location = (-700, y)
        return n.outputs["Attribute"]

    div = N.new("ShaderNodeMath")
    div.operation, div.location = "DIVIDE", (-500, 250)
    L.new(gi.outputs["Density"], div.inputs[0])
    div.inputs[1].default_value = float(oversample)
    lt = N.new("ShaderNodeMath")
    lt.operation, lt.location = "LESS_THAN", (-300, 250)
    L.new(attr("dr2_rank", "FLOAT", 300), lt.inputs[0])
    L.new(div.outputs[0], lt.inputs[1])
    ci = N.new("GeometryNodeCollectionInfo")
    ci.location = (-300, -50)
    ci.transform_space = "ORIGINAL"
    ci.inputs["Separate Children"].default_value = True
    ci.inputs["Reset Children"].default_value = True
    L.new(gi.outputs["Cards"], ci.inputs["Collection"])
    xyz = N.new("ShaderNodeCombineXYZ")
    xyz.location = (-500, -300)
    L.new(attr("dr2_heading", "FLOAT", -300), xyz.inputs["Z"])
    rot = N.new("FunctionNodeEulerToRotation")
    rot.location = (-300, -300)
    L.new(xyz.outputs[0], rot.inputs[0])
    iop = N.new("GeometryNodeInstanceOnPoints")
    iop.location = (100, 0)
    L.new(gi.outputs["Geometry"], iop.inputs["Points"])
    L.new(lt.outputs[0], iop.inputs["Selection"])
    L.new(ci.outputs[0], iop.inputs["Instance"])
    iop.inputs["Pick Instance"].default_value = True
    L.new(attr("dr2_variant", "INT", -150), iop.inputs["Instance Index"])
    L.new(rot.outputs[0], iop.inputs["Rotation"])
    L.new(attr("dr2_scale", "FLOAT", -450), iop.inputs["Scale"])
    L.new(iop.outputs["Instances"], go.inputs["Geometry"])
    return ng


def _grass_points(o):
    """The clumps of a DR2 ground-cover point cloud that its modifier shows: (positions in world space, variant index,
    heading, scale) as numpy arrays, plus the card objects in variant order."""
    me = o.data
    n = len(me.vertices)
    co = np.empty(n * 3, np.float32)
    me.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3)
    vals = {}
    for name, dtype in (("dr2_variant", np.int32), ("dr2_heading", np.float32), ("dr2_scale", np.float32), ("dr2_rank", np.float32)):
        a = me.attributes.get(name)
        v = np.zeros(n, dtype)
        if a is not None and n:
            a.data.foreach_get("value", v)
        vals[name] = v
    mod = next((m for m in o.modifiers if m.type == "NODES" and m.node_group and m.node_group.name.startswith(GRASS_GROUP)), None)
    density, cards = 1.0, []
    if mod is not None:
        for item in mod.node_group.interface.items_tree:
            if getattr(item, "in_out", "") != "INPUT":
                continue
            if item.name == "Density":
                density = float(_mod_input(mod, item.identifier, default=item.default_value))
            elif item.name == "Cards" and _mod_input(mod, item.identifier) is not None:
                cards = sorted(_mod_input(mod, item.identifier).objects, key=lambda c: c.name)
    keep = vals["dr2_rank"] < density / float(o.get("dr2_oversample", 4.0))
    if not mod or not mod.show_render:
        keep[:] = False
    M = np.array(o.matrix_world, np.float64)
    world = co[keep] @ M[:3, :3].T + M[:3, 3]
    return world, vals["dr2_variant"][keep], vals["dr2_heading"][keep], vals["dr2_scale"][keep], cards


def _import_ground_cover(ir_dir, gc, coll, to_bl, log):
    """DR2's ground cover (grass, small plants: grass.grs + ground_cover.xml + ground_cover.pssg) as dr2-extract scatters
    it (ground_cover/points.bin): a point cloud DR2_Grass in collection DR2_Grass whose geometry-nodes modifier puts a
    card of render/ground_cover on each point. Its Density input (1 = DR2's spacing) thins or thickens it. The cards sit
    in DR2_GrassCards, excluded from the view layer. Returns the number of clumps shown."""
    pts = gc.get("points") or {}
    variants = gc.get("variants") or []
    path = os.path.join(ir_dir, pts.get("file") or "ground_cover/points.bin")
    if not variants or not os.path.isfile(path):
        log.debug(f"ground cover: {'no variants' if not variants else path + ' not found'}")
        return 0
    ncol = 7 if "rank" in str(pts.get("layout", "")) else 6
    a = np.fromfile(path, np.float32)
    if a.size % ncol:
        log.warn(f"ground cover: {os.path.basename(path)} is not a whole number of {ncol}-float records; skipped")
        return 0
    a = a.reshape(-1, ncol)
    oversample = float(pts.get("oversample") or 1.0)
    rank = a[:, 6] if ncol == 7 else np.zeros(len(a), np.float32)

    grass = coll("DR2_Grass")
    cards_c = next((c for c in grass.children if c.name.split(".")[0] == "DR2_GrassCards"), None) or bpy.data.collections.new("DR2_GrassCards")
    if grass.children.get(cards_c.name) is None:
        grass.children.link(cards_c)
    protos = _import_render(ir_dir, "ground_cover", cards_c, log)
    _texture_materials(protos, ir_dir, os.path.join(ir_dir, "render", "ground_cover.materials.json"), log, "objects")
    by_name = {}
    for o in protos:
        if o.type != "MESH":
            continue
        o.data.transform(o.matrix_world)
        o.matrix_world = Matrix.Identity(4)
        key = o.get("dr2_mesh") or o.name.split(".")[0]
        by_name[key] = o
        for slot in o.material_slots:
            if slot.material is not None:            # grass cards are seen from both sides
                slot.material.use_backface_culling = False
                slot.material["dr2_two_sided"] = 1
    for o in protos:
        if o.type != "MESH":
            bpy.data.objects.remove(o)
    if not (DR2_GC_STONES or os.environ.get("DR2_GC_STONES") in ("1", "true")):
        stones = [k for k, o in by_name.items() if len(o.data.polygons) > 4]      # mesh kind: real pebble geometry, not crossed cards
        for k in stones:
            bpy.data.objects.remove(by_name.pop(k))
        if stones:
            log.info(f"ground cover: {len(stones)} stone (mesh-kind) variants left out, the game does not show them where DR2's data "
                     f"places them (DR2_GC_STONES / --stones 1 keeps them)")
    if not by_name:
        log.warn("ground cover: no card meshes (render/ground_cover); the grass is not shown")
        return 0
    # card objects named so that name order = variant order (Collection Info lists children by name)
    order = [v for v in variants if v in by_name]
    for i, v in enumerate(order):
        by_name[v].name = f"DR2_grass_{i:03d}_{v}"
        by_name[v]["dr2_grass_variant"] = v
    for v in order:                                  # and link order = name order too
        cards_c.objects.unlink(by_name[v])
    for v in order:
        cards_c.objects.link(by_name[v])
    remap = np.full(len(variants), -1, np.int64)
    for i, v in enumerate(variants):
        if v in by_name:
            remap[i] = order.index(v)
    vi = a[:, 5].astype(np.int64)
    ok = (vi >= 0) & (vi < len(variants))
    ok[ok] = remap[vi[ok]] >= 0
    a, rank, vi = a[ok], rank[ok], remap[vi[ok]]
    # ground cover of the mesh kind (the stones, types with real geometry instead of crossed cards) keeps the game's scale:
    # DR2's generate shader scales the mesh uniformly by lerp(scaleMin, scaleMax) x noise^noiseInfluence x slope x density mask
    # there is no extra mesh factor. The density mask is not reproduced yet.

    me = bpy.data.meshes.new("DR2_Grass")
    co = np.stack([a[:, 0], -a[:, 2], a[:, 1]], 1).astype(np.float32)   # DR2 (x, y up, z) -> Blender (x, -z, y)
    me.vertices.add(len(co))
    me.vertices.foreach_set("co", co.ravel())
    for name, dtype, vals in (("dr2_variant", "INT", vi.astype(np.int32)), ("dr2_heading", "FLOAT", a[:, 3]),
                              ("dr2_scale", "FLOAT", a[:, 4]), ("dr2_rank", "FLOAT", rank)):
        at = me.attributes.new(name, dtype, "POINT")
        at.data.foreach_set("value", vals)
    me.update()
    o = bpy.data.objects.new("DR2_Grass", me)
    o["dr2_ground_cover"] = 1
    o["dr2_oversample"] = oversample
    grass.objects.link(o)
    ng = _grass_node_group(oversample)
    mod = o.modifiers.new("DR2 grass", "NODES")
    mod.node_group = ng
    for item in ng.interface.items_tree:
        if getattr(item, "in_out", "") == "INPUT" and item.name == "Cards":
            _mod_input(mod, item.identifier, cards_c)
        elif getattr(item, "in_out", "") == "INPUT" and item.name == "Density":
            _mod_input(mod, item.identifier, 1.0)
    # the cards are only instanced: keep them out of the view layer
    scene = bpy.context.scene
    lc = next((l for l in scene.view_layers[0].layer_collection.children if l.collection == grass), None)
    sub = next((l for l in lc.children if l.collection == cards_c), None) if lc else None
    if sub is not None:
        sub.exclude = True
    shown = int((rank < 1.0 / oversample).sum())
    log.info(f"ground cover: {shown} clumps of {len(order)} grass variants at DR2's spacing ({len(a)} stored, "
             f"Density up to {oversample:g} on the DR2_Grass modifier)")
    missing = [v for v in variants if v not in by_name]
    if missing:
        log.debug(f"ground cover variants without a card mesh: {missing}")
    for t in gc.get("types") or []:
        log.debug(f"ground cover {t.get('name')}: spacing {t.get('spacing_m')} m, {t.get('triangles')} triangles, "
                  f"{t.get('area_m2')} m2")
    return shown


PROFILE_VERSION = "0.1"          # spec/STJ_Blender_Profile.md of the STJ standard


def _profile_line_point(cl, s):
    """(x, y, z) of the reference line at station s (linear between points, by chainage)."""
    ch = cl["chainage"]
    pts = cl["points"]
    s = min(max(s, ch[0]), ch[-1])
    i = int(np.searchsorted(ch, s, side="right")) - 1
    i = min(max(i, 0), len(pts) - 2)
    f = (s - ch[i]) / max(ch[i + 1] - ch[i], 1e-9)
    return [pts[i][k] + (pts[i + 1][k] - pts[i][k]) * f for k in range(3)]


def _profile_text(doc):
    """The text block track.stj.json of the STJ Blender profile, created or replaced with `doc`."""
    texts = getattr(bpy.data, "texts", None)
    if texts is None:
        return
    tb = texts.get("track.stj.json") or texts.new("track.stj.json")
    tb.clear()
    tb.write(json.dumps(doc, indent=1, ensure_ascii=False))


def _profile_group(scene, group):
    """The profile's collection for a kind of object (spec/STJ_Blender_Profile.md, "Collections"): `STJ Track`, `STJ Race`... under
    the root collection `STJ` of the scene, made when first needed."""
    root = bpy.data.collections.get("STJ")
    if root is None or scene.collection.children.get("STJ") is None:
        root = bpy.data.collections.new("STJ")
        scene.collection.children.link(root)
    c = root.children.get(group)
    if c is None:
        c = bpy.data.collections.new(group)
        root.children.link(c)
    return c


def _profile_scene(scene, st, route, log):
    """Makes the scene readable under the STJ Blender profile: scene property stj_blender_profile, the reference curve
    STJ::reference::centerline (points, with DR2's own route distances as `chainage` and the gate half widths as
    `width_profile` in its `stj` property), the timing lines STJ::timing::start / finish / split_<n> / stop (empties on the
    line, `stj` {"s": ...}) and a skeleton text block track.stj.json (export_stj replaces it with the whole document).
    DR2_Route stays: it carries the per-gate widths the add-on's own export uses."""
    scene["stj_blender_profile"] = PROFILE_VERSION
    _profile_text({"_metadata": {"specification": "STJ", "version": STJ_VERSION, "coordinate_system": "OpenDRIVE",
                                 "units": "SI",
                                 "description": f"{st.get('name') or st.get('id')}, a DiRT Rally 2.0 stage (skeleton: the "
                                                "objects of this scene hold the reference line and the timing)"}})
    cl, d0 = _stj_centreline(st, None, None)
    if not cl or len(cl["points"]) < 2:
        log.warn("no gates in stage.json: no STJ reference curve")
        return
    cu = bpy.data.curves.new("STJ::reference::centerline", "CURVE")
    cu.dimensions = "3D"
    sp = cu.splines.new("POLY")
    sp.points.add(len(cl["points"]) - 1)
    for p, pt in zip(sp.points, cl["points"]):
        p.co = (pt[0], pt[1], pt[2], 1)
    ref = bpy.data.objects.new("STJ::reference::centerline", cu)
    ref["stj"] = {"chainage": cl["chainage"], "width_profile": cl["width_profile"]}
    refc = _profile_group(scene, "STJ Track")
    refc.objects.link(ref)       # DR2_Route stays loose in the scene: it is not an STJ object

    def marker(name, s):
        e = bpy.data.objects.new(name, None)
        e.empty_display_type = "SINGLE_ARROW"
        e.empty_display_size = 6
        x, y, z = _profile_line_point(cl, s)
        e.location = (x, y, z + 1)
        e["stj"] = {"s": s}
        refc.objects.link(e)
        return e

    k = 0
    for t in st["timing"]:
        if t.get("distance") is None:
            continue
        sv = round(float(t["distance"]) - d0, 2)
        if t["type"] == "start":
            marker("STJ::timing::start", sv)
        elif t["type"] == "finish":
            marker("STJ::timing::finish", sv)
        elif t["type"] == "time":
            k += 1
            marker(f"STJ::timing::split_{k}", sv)
    # no timing.stop: DR2 has no stop line in its timing; the EndSequenceTriggerBox trigger was taken for one by its name
    # (user decision T1, 2026-11-25: omit). The trigger stays in dr2_source/stage.json.
    _profile_grid(scene, st, log)
    _profile_environment(scene, log)
    _profile_racing_line(scene, st, log)
    _profile_audio(scene, st, log)
    log.debug(f"STJ profile: reference curve of {len(cl['points'])} points, "
              f"{k} split(s) and the start/finish")


def _read_pssg(buf):
    """Minimal PSSG reader (big-endian). Returns the element tree: {"name", "attrs", "children", "data"}. Enough for
    scene-graph files such as route_N/grids.pssg (nodes with TRANSFORM matrices)."""
    import struct
    if buf[:4] != b"PSSG":
        raise ValueError("not a PSSG file")
    pos = 8
    n_attr, n_elem = struct.unpack_from(">II", buf, pos)
    pos += 8
    attr_names, elem_names = {}, {}
    for _ in range(n_elem):
        eid, ln = struct.unpack_from(">II", buf, pos)
        pos += 8
        elem_names[eid] = buf[pos:pos + ln].decode("latin1")
        pos += ln
        na, = struct.unpack_from(">I", buf, pos)
        pos += 4
        for _ in range(na):
            aid, ln = struct.unpack_from(">II", buf, pos)
            pos += 8
            attr_names[aid] = buf[pos:pos + ln].decode("latin1")
            pos += ln

    def elem(pos):
        eid, size = struct.unpack_from(">II", buf, pos)
        pos += 8
        end = pos + size
        asz, = struct.unpack_from(">I", buf, pos)
        pos += 4
        a_end = pos + asz
        attrs = {}
        while pos < a_end:
            aid, ln = struct.unpack_from(">II", buf, pos)
            pos += 8
            raw = buf[pos:pos + ln]
            pos += ln
            if len(raw) >= 4 and struct.unpack(">I", raw[:4])[0] == len(raw) - 4 and all(32 <= c < 127 for c in raw[4:]):
                raw = raw[4:].decode("latin1")
            attrs[attr_names.get(aid, str(aid))] = raw
        node = {"name": elem_names.get(eid, str(eid)), "attrs": attrs, "children": [], "data": None}
        kids, p, ok = [], a_end, True
        while p < end:
            if p + 8 > end:
                ok = False
                break
            cid, csz = struct.unpack_from(">II", buf, p)
            if cid not in elem_names or p + 8 + csz > end:
                ok = False
                break
            kids.append(p)
            p += 8 + csz
        if ok and kids and p == end and node["name"] not in ("DATA", "TRANSFORM", "BOUNDINGBOX"):
            node["children"] = [elem(k)[0] for k in kids]
        else:
            node["data"] = buf[a_end:end]
        return node, end
    return elem(pos)[0]


def _dr2_grid(ir_dir, st):
    """DR2's standing start grid from route_N/grids.pssg (extracted next to the stage as dr2_extra/..., see the launcher):
    a list of (slot number, x, y, z, heading) in STJ coordinates, slot 0 nearest the start line, or []. The node
    grid_start_standing* holds the slots as matrices relative to it (row vectors: world = slot x parent); the car
    faces the way the stage starts (the start gate's forward), whichever way the matrix axis points."""
    import struct
    idx = (st.get("location") or {}).get("route_index")
    hit = None
    for root, _dirs, files in os.walk(os.path.join(ir_dir, "dr2_extra")):
        if "grids.pssg" in files and (idx is None or os.path.basename(root) == f"route_{idx}"):
            hit = os.path.join(root, "grids.pssg")
            break
    if hit is None:
        return []
    tree = _read_pssg(open(hit, "rb").read())

    def nodes(n):
        for c in n["children"]:
            yield c
            yield from nodes(c)

    def mat(n):
        tr = next((c for c in n["children"] if c["name"] == "TRANSFORM" and c["data"] and len(c["data"]) == 64), None)
        return np.array(struct.unpack(">16f", tr["data"]), float).reshape(4, 4) if tr else np.eye(4)
    start = next((t for t in st.get("timing") or [] if t.get("type") == "start"), None)
    best = None
    for n in nodes(tree):
        nick = str(n["attrs"].get("nickname") or n["attrs"].get("id") or "")
        if not nick.startswith("grid_start"):
            continue
        d = 0.0
        if start:
            pm = mat(n)[3, :3]
            d = float(np.linalg.norm(pm - np.array(start["position"], float)))
        if best is None or d < best[0]:
            best = (d, n)
    if best is None:
        return []
    parent = best[1]
    mp = mat(parent)
    fwd0 = np.array((start or {}).get("forward") or [0, 0, 1], float)
    out = []
    for c in parent["children"]:
        nick = str(c["attrs"].get("nickname") or c["attrs"].get("id") or "")
        m = re.match(r"slot_(\d+)", nick)
        if c["name"] != "NODE" or not m:
            continue
        w = mat(c) @ mp
        f = w[2, :3] / (np.linalg.norm(w[2, :3]) or 1.0)
        if float(f @ fwd0) < 0:
            f = -f
        x, y, z = w[3, :3]
        out.append((int(m.group(1)), round(float(x), 3), round(float(-z), 3), round(float(y), 3),
                    round(float(np.arctan2(-f[2], f[0])), 5)))
    return sorted(out)


def _profile_grid(scene, st, log):
    """STJ::grid::<n> empties (n = slot + 1) and STJ::spawn::stage_start (slot 0) from DR2's grids.pssg, with the pose in
    the object's `stj` property (position, heading) as the STJ Blender profile keeps imported poses."""
    try:
        slots = _dr2_grid(scene.get("dr2_ir_dir", ""), st)
    except Exception as e:                      # noqa: BLE001  (a grid that cannot be read must not stop the import)
        log.warn(f"grid not read: {type(e).__name__}: {e}")
        return
    if not slots:
        log.debug("no DR2 start grid (dr2_extra/.../grids.pssg not extracted)")
        return
    # user decision A6 (2026-11-27): a standing grid that is not at this stage's start line is not written
    start = next((t for t in st.get("timing") or [] if t.get("type") == "start"), None)
    if start:
        sx_, sy_, sz_ = start["position"]
        away = min(math.dist((x, y, z), (sx_, -sz_, sy_)) for _n, x, y, z, _h in slots)
        if away > 50.0:
            _not_converted(scene, f"start grid: the standing grid in DR2's grids.pssg is {away:.0f} m from this stage's start, "
                                  "so race.grid and the start spawn are not written (limit 50 m; distance to the nearest slot)")
            log.warn(f"start grid not written: {away:.0f} m from the start")
            return
    refc = _profile_group(scene, "STJ Race")
    for n, x, y, z, h in slots:
        for name in ([f"STJ::grid::{n + 1}"] + (["STJ::spawn::stage_start"] if n == 0 else [])):
            e = bpy.data.objects.new(name, None)
            e.empty_display_type = "SINGLE_ARROW"
            e.empty_display_size = 3
            e.location = (x, y, z)
            e.rotation_euler = (0, 0, h)
            e["stj"] = {"pose": {"position": [x, y, z], "heading": h}}
            refc.objects.link(e)
    log.info(f"start grid: {len(slots)} slots from grids.pssg")



_DR2_LIGHT_KEYS = ("sunIlluminance", "sunColour", "sunTemperature", "useSunTemperature", "rotationangle", "heightangle",
                   "skyRotationAngle", "fogColour", "fogDensity", "fogHeightGround", "fogStart", "fogFalloff",
                   "fogHazeColour", "fogHazeDistance")


def _dr2_environment(ir_dir):
    """STJ `environment` from the location's lighting_<time>_<weather>_00 files, weather.xml and basewind2.xml (extracted
    next to the stage as dr2_extra/..., binary XML converted to *.text.xml by the launcher), or None. The sun is fixed
    (DR2 has no date and place): midday_dry gives illuminance, colour and direction (rotationangle = azimuth about the up axis,
    heightangle = elevation; the azimuth is a heuristic, not verified against a render: with the map north-up (+y) and the stages in the northern hemisphere the sun must be to the south, which only holds if rotationangle is the way the light travels; it is -155 in every stage seen, a fixed rig). Every lighting file's main numbers, the
    weather settings and the wind go to x_dr2 untranslated."""
    import xml.etree.ElementTree as ET
    base = None
    for root, _dirs, files in os.walk(os.path.join(ir_dir, "dr2_extra")):
        if any(f.startswith("lighting_") and f.endswith(".text.xml") for f in files):
            base = root
            break
    if base is None:
        return None

    def flat(path):
        out = {}
        try:
            root = ET.parse(path).getroot()
            out.update(root.attrib)                 # basewind2.xml keeps its numbers on the root element
            for el in root:
                for k, v in el.attrib.items():
                    out[k] = v
        except (ET.ParseError, OSError):
            pass
        return out

    def num(v):
        try:
            return [float(x) for x in str(v).split()] if " " in str(v).strip() else float(v)
        except ValueError:
            return str(v)
    variants = {}
    for f in sorted(os.listdir(base)):
        m = re.match(r"lighting_(.+?)_00\.text\.xml$", f)
        if m:
            d = flat(os.path.join(base, f))
            variants[m.group(1)] = {k: num(d[k]) for k in _DR2_LIGHT_KEYS if k in d}
    if not variants:
        return None
    x_dr2 = {"lighting": variants}
    for name, key in (("weather.text.xml", "weather"), ("basewind2.text.xml", "wind")):
        if os.path.isfile(os.path.join(base, name)):
            x_dr2[key] = {k: num(v) for k, v in flat(os.path.join(base, name)).items()}
    env = {"x_dr2": x_dr2}
    wind = x_dr2.get("wind")
    if wind is not None:                        # user-approved 2026-12-12: mean of min and max, read as m/s; direction not written
        lo, hi = wind.get("minWindSpeed"), wind.get("maxWindSpeed")
        if not (isinstance(lo, float) and isinstance(hi, float)):
            raise ExportError("basewind2.xml has no numeric minWindSpeed/maxWindSpeed")
        env["default_weather"] = {"wind_speed": round((lo + hi) / 2, 4),
                          "x_dr2": {"note": "mean of DR2's minWindSpeed and maxWindSpeed read as m/s (assumed, approved by the "
                                    "user); the direction (windDirectionX/Y/Z) is not translated"}}
    day = variants.get("midday_dry")         # user-approved choice (2026-11-25); no other variant is used as a fallback
    sun = {}
    if day is None:
        return env
    if isinstance(day.get("sunIlluminance"), float):
        sun["illuminance"] = round(day["sunIlluminance"], 1)
    if isinstance(day.get("sunColour"), list) and len(day["sunColour"]) == 3:
        sun["color"] = [round(c, 4) for c in day["sunColour"]]
    az, el = day.get("rotationangle"), day.get("heightangle")
    if isinstance(az, float) and isinstance(el, float):
        a, e = math.radians(az), math.radians(el)
        dx, dy, dz = -math.cos(e) * math.sin(a), math.sin(e), -math.cos(e) * math.cos(a)   # DR2: x right, y up, z; the angles give the way the light travels, STJ wants the way to the sun
        sun["direction"] = [round(dx, 5), round(-dz, 5), round(dy, 5)]                      # STJ: x, -z, y
    if sun:
        sun["x_dr2"] = {"preset": "midday_dry", "note": "DR2 has no date or time of day; this preset was chosen by the conversion "
                        "(assumed, approved by the user). The azimuth is not verified against a render."}
        env["lighting"] = {"sun": sun}
    return env


def _profile_environment(scene, log):
    """STJ::environment::environment (a handle empty whose `stj` property is the block) from DR2's lighting files."""
    try:
        env = _dr2_environment(scene.get("dr2_ir_dir", ""))
    except Exception as e:                      # noqa: BLE001
        log.warn(f"lighting not read: {type(e).__name__}: {e}")
        return
    if not env:
        log.debug("no DR2 lighting (dr2_extra/.../lighting_*.text.xml not extracted)")
        return
    o = bpy.data.objects.new("STJ::environment::environment", None)
    o.empty_display_type = "PLAIN_AXES"
    o["stj"] = env
    _profile_group(scene, "STJ Track").objects.link(o)
    log.info(f"lighting: {len(env['x_dr2']['lighting'])} DR2 lighting variants, sun from "
             f"{'midday_dry' if 'midday_dry' in env['x_dr2']['lighting'] else 'none (midday_dry missing: no sun written)'}")



def _dr2_racing_line(ir_dir, st):
    """DR2's AI racing line from route_N/ai_track.xml (extracted next to the stage as dr2_extra/..., converted to
    ai_track.text.xml by the launcher): (points, half widths) in STJ coordinates, or None. Each of the file's gates has a
    position on the left track limit and a normal across the road; the `racing_line` waypoint gives the distance of the
    line from that position along the normal, the two `*_racing_limit` waypoints the corridor the AI uses (its half is the
    width)."""
    import xml.etree.ElementTree as ET
    idx = (st.get("location") or {}).get("route_index")
    hit = None
    for root, _dirs, files in os.walk(os.path.join(ir_dir, "dr2_extra")):
        if "ai_track.text.xml" in files and (idx is None or os.path.basename(root) == f"route_{idx}"):
            hit = os.path.join(root, "ai_track.text.xml")
            break
    if hit is None:
        return None
    pts, half = [], []
    for g in ET.parse(hit).getroot().iter("gate"):
        pos = g.find("position")
        nrm = g.find("normal")
        if pos is None or nrm is None:
            continue
        x, y, z = (float(v) for v in pos.text.split())
        nx, ny, nz = (float(v) for v in nrm.text.split())
        ln = {w.get("type"): float(w.get("length")) for w in g.iter("waypoint") if w.get("length")}
        if "racing_line" not in ln:
            continue
        d = ln["racing_line"]
        pts.append([round(x + nx * d, 3), round(-(z + nz * d), 3), round(y + ny * d, 3)])
        lo, hi = ln.get("left_racing_limit"), ln.get("right_racing_limit")
        half.append(round(abs(hi - lo) / 2, 2) if lo is not None and hi is not None else 0.0)
    if len(pts) < 2:
        return None
    # the AI track covers more road than the stage (a longer loop): keep the longest run that stays on the stage's own road
    gates = st.get("gates") or []
    if gates:
        ref = np.array([[g["crossing"][0], -g["crossing"][2]] for g in gates], float)
        P = np.array(pts, float)[:, :2]
        near = np.array([np.min(np.linalg.norm(ref - p, axis=1)) for p in P]) <= 40.0
        best, i = (0, 0), 0
        while i < len(near):
            if near[i]:
                j = i
                while j < len(near) and near[j]:
                    j += 1
                if j - i > best[1] - best[0]:
                    best = (i, j)
                i = j
            else:
                i += 1
        pts, half = pts[best[0]:best[1]], half[best[0]:best[1]]
    return (pts, half) if len(pts) >= 2 else None


def _not_converted(scene, text):
    """Remembers on the scene a DR2 datum left out of this stage's STJ, with the reason (written to provenance `lost`)."""
    have = json.loads(scene.get("dr2_not_converted") or "[]")
    if text not in have:
        scene["dr2_not_converted"] = json.dumps(have + [text])


def _profile_racing_line(scene, st, log):
    """STJ::line::ai_optimal: a curve through DR2's AI racing line (profile row `STJ::line::<id>`; `stj` holds the purpose and
    the per-point widths)."""
    try:
        got = _dr2_racing_line(scene.get("dr2_ir_dir", ""), st)
    except Exception as e:                      # noqa: BLE001
        log.warn(f"racing line not read: {type(e).__name__}: {e}")
        return
    if not got:
        log.debug("no DR2 racing line (dr2_extra/.../ai_track.text.xml not extracted)")
        return
    pts, half = got
    # user decision A7 (2026-11-27): a line that covers less than half of the stage's road is not this stage's line
    def length(line):
        return float(sum(math.dist(a, b) for a, b in zip(line, line[1:])))
    road = length([(g["crossing"][0], g["crossing"][2]) for g in st.get("gates") or []])
    covered = length([(q[0], q[1]) for q in pts])
    if road and covered < 0.5 * road:
        _not_converted(scene, f"racing line: DR2's ai_track.xml follows this stage's road for only {covered:.0f} m of "
                              f"{road:.0f} m, both measured in plan ({len(pts)} points), so race.racing_lines is not written (limit: half the road)")
        log.warn(f"racing line not written: it covers {covered:.0f} m of {road:.0f} m")
        return
    cu = bpy.data.curves.new("STJ::line::ai_optimal", "CURVE")
    cu.dimensions = "3D"
    sp = cu.splines.new("POLY")
    sp.points.add(len(pts) - 1)
    for p, pt in zip(sp.points, pts):
        p.co = (pt[0], pt[1], pt[2], 1)
    o = bpy.data.objects.new("STJ::line::ai_optimal", cu)
    o["stj"] = {"purpose": "race", "width": half,
                "_source": "DR2 ai_track.xml racing_line 'optimal'; width = half the AI's racing corridor; only the part that follows the stage's road"}
    _profile_group(scene, "STJ Race").objects.link(o)
    log.info(f"racing line: {len(pts)} points from ai_track.xml")



def _dr2_audio(ir_dir, st):
    """DR2's sound placement from the location's audio_markup.xml (extracted next to the stage as dr2_extra/..., converted
    to audio_markup.text.xml by the launcher), everything in the location's file, with no distance limit: (emitters, extras)
    or None. SplineAmbience (a sound along a line: stream, river; one with a single point is written as a point source) and
    TaggedPositionAmbience (a point source) become STJ emitters without a sound file and without a kind (DR2 gives none; its
    Wwise events are named in x_dr2.event, spec 8.6); GlobalAmbience boxes (volumes that duck or
    switch ambience) and the SplineReflection count go to extras, as STJ has no matching slot."""
    import xml.etree.ElementTree as ET
    hit = None
    for root, _dirs, files in os.walk(os.path.join(ir_dir, "dr2_extra")):
        if "audio_markup.text.xml" in files:
            hit = os.path.join(root, "audio_markup.text.xml")
            break
    if hit is None:
        return None
    def vec(s):
        return [float(v) for v in s.split(",")]

    def sx(v):                                   # DR2 (x, y, z) -> STJ (x, -z, y)
        return [round(v[0], 3), round(-v[2], 3), round(v[1], 3)]
    emitters, glob, refl, seen = [], [], 0, {}
    for ob in ET.parse(hit).getroot().iter("object"):
        ty, name = ob.get("type"), ob.get("name") or ""
        vals = {v.get("name"): v for v in ob.iter("value") if v.get("name")}

        def get(n):
            return vals[n].get("value") if n in vals else None
        base = _stj_id(name) or "sound"
        seen[base] = seen.get(base, 0) + 1
        ident = base if seen[base] == 1 else f"{base}_{seen[base]}"
        if ty == "TaggedPositionAmbience" and get("transform"):
            m = vec(get("transform"))
            emitters.append({"id": ident, "position": sx(m[12:15]),
                             "x_dr2": {"type": ty, "event": get("ambience"), "tag": get("tag") or None}})
        elif ty == "SplineAmbience":
            pts = []
            for k in range(64):
                v = get(f"p{k}")
                if v is None:
                    break
                pts.append(vec(v)[:3])
            if pts:
                where = {"path": [sx(p) for p in pts]} if len(pts) > 1 else {"position": sx(pts[0])}
                emitters.append({"id": ident, **where, "x_dr2": {"type": ty, "event": get("ambience")}})
        elif ty == "GlobalAmbience" and get("transform"):
            m = vec(get("transform"))
            glob.append({"id": ident, "position": sx(m[12:15]), "half_extents": vec(get("halfExtents"))[:3] if get("halfExtents") else None,
                         "event": get("event"), "ambience": get("ambience") or None, "environment": get("environment") or None,
                         "group": get("group")})
        elif ty == "SplineReflection":
            refl += 1
    for e in emitters:
        e["x_dr2"] = {k: v for k, v in e["x_dr2"].items() if v is not None}
    return emitters, {"global_ambience": glob, "spline_reflections_in_location": refl}


def _profile_audio(scene, st, log):
    """STJ::emitter::<id> objects (an Empty for a point source, an open Curve for a line source) in `STJ Cameras and audio`;
    the entry (kind, x_dr2 event) is in the object's `stj` property. The extras go to the scene property dr2_audio_extras."""
    try:
        got = _dr2_audio(scene.get("dr2_ir_dir", ""), st)
    except Exception as e:                      # noqa: BLE001
        log.warn(f"audio not read: {type(e).__name__}: {e}")
        return
    if not got or not got[0]:
        log.debug("no DR2 audio markup (dr2_extra/.../audio_markup.text.xml not extracted or it has no ambience sources)")
        return
    emitters, extras = got
    grp = _profile_group(scene, "STJ Cameras and audio")
    for em in emitters:
        name = f"STJ::emitter::{em['id']}"
        props = {k: v for k, v in em.items() if k not in ("id", "position", "path")}
        if "path" in em:
            cu = bpy.data.curves.new(name, "CURVE")
            cu.dimensions = "3D"
            sp = cu.splines.new("POLY")
            sp.points.add(len(em["path"]) - 1)
            for q, pt in zip(sp.points, em["path"]):
                q.co = (pt[0], pt[1], pt[2], 1)
            o = bpy.data.objects.new(name, cu)
        else:
            o = bpy.data.objects.new(name, None)
            o.empty_display_type = "SPHERE"
            o.empty_display_size = 2
            o.location = tuple(em["position"])
        o["stj"] = props
        grp.objects.link(o)
    scene["dr2_audio_extras"] = json.dumps(extras)
    log.info(f"audio: {len(emitters)} emitters (DR2 ambience events, no samples); "
             f"{len(extras['global_ambience'])} global-ambience boxes kept in x_dr2")



def _profile_collections(scene, made, log):
    """Groups the DR2 collections under the profile's mesh collections (STJ::mesh::visual / collision / lod, with
    `stj` {roles, uri}), so a profile exporter finds the geometry. The DR2_* collections keep their names."""
    groups = (("visual", ["visual"], ("DR2_Terrain", "DR2_Vista", "DR2_Objects", "DR2_Water")),
              ("decals", ["decal"], ("DR2_RoadDecals",)),
              ("collision", ["collision"], ("DR2_Collision",)))      # DR2_TerrainLOD (hidden) stays outside: no export

    def find(layer, c):
        for l in layer.children:
            if l.collection == c:
                return l
            r = find(l, c)
            if r is not None:
                return r
        return None
    try:
        root = scene.view_layers[0].layer_collection
        for gid, roles, names in groups:
            members = [made[n] for n in names if n in made]
            if not members:
                continue
            g = bpy.data.collections.new(f"STJ::mesh::{gid}")
            g["stj"] = {"roles": roles, "uri": f"{gid}.usd"}
            scene.collection.children.link(g)
            for c in members:
                lc = find(root, c)
                hidden = bool(lc is not None and lc.hide_viewport)
                scene.collection.children.unlink(c)
                g.children.link(c)
                if hidden:
                    lc2 = find(root, c)
                    if lc2 is not None:
                        lc2.hide_viewport = True
    except Exception as e:                 # noqa: BLE001  (a cosmetic grouping must not fail the import)
        log.warn(f"STJ mesh collections not made: {e}")



# ---- levels of detail of the objects (render/objects.lods.json from dr2-extract) -------------------------------------
#
# dr2-extract writes every template's coarser levels as "<template>@lod<k>" meshes beside the full one, and in objects.lods.json the
# "lod" value of each level (1 for the full mesh, 0.667 and 0.333 for the next ones; trees' "_x<n>" levels carry none). DR2 picks the
# level from the distance to the camera; here the camera is on the road, so each placement gets its level from its distance to the
# route: level k from  track_lod_dist / lod_k  metres on (track_lod_dist of lod_overrides.xml: 80 m by default, per zone where the
# stage overrides it; the 1 / lod rule is this importer's reading of the value, DR2's own formula is not decoded). Trees beyond
# force_low_lod_tree_dist take the coarsest level. Nothing is culled: DR2's cull distances are only recorded.
DR2_LOD_DEFAULTS = {"track_lod_dist": 80.0, "force_low_lod_tree_dist": 1750.0, "track_cull_dist": 1250.0, "world_cull_dist": 1890.0}


def _dr2_lod_config(ir_dir, log):
    """({template: [lod value per level]}, defaults, zones) from render/objects.lods.json and dr2_extra/**/lod_overrides*.xml."""
    values = {}
    jp = os.path.join(ir_dir, "render", "objects.lods.json")
    if os.path.isfile(jp):
        try:
            for k, v in (json.load(open(jp, encoding="utf-8")).get("lod_values") or {}).items():
                values[k] = [float(x) if x is not None else float("nan") for x in v]
        except (OSError, ValueError) as e:
            log.warn(f"objects.lods.json could not be read ({e})")
    defaults, zones = dict(DR2_LOD_DEFAULTS), []
    for root, _dirs, files in os.walk(os.path.join(ir_dir, "dr2_extra")):
        for fn in files:
            if fn.startswith("lod_overrides") and fn.endswith(".xml"):
                try:
                    import xml.etree.ElementTree as ET
                    tree = ET.parse(os.path.join(root, fn)).getroot()
                except Exception as e:
                    log.warn(f"{fn} could not be read ({e})")
                    continue
                d = tree.find("defaults")
                if d is not None:
                    for k in defaults:
                        if d.get(k):
                            defaults[k] = float(d.get(k))
                for z in tree.findall("zone"):
                    try:
                        x, y, zz = [float(c) for c in z.get("position", "").split()]
                        prm = z.find("params")
                        zones.append((Vector((x, -zz, y)), float(z.get("radius", 0)), dict(prm.attrib) if prm is not None else {}, z.get("name", "")))
                    except ValueError:
                        continue
                return values, defaults, zones
    return values, defaults, zones


def _dr2_lod_level(vals, dist, lod_dist, tree, far_tree):
    """Level (0 = most detailed) of a placement `dist` metres from the road: the last level whose distance track_lod_dist / lod_k it passed."""
    n = len(vals)
    if n < 2:
        return 0
    if tree and dist >= far_tree:
        return n - 1
    level = 0
    for j in range(1, n):
        v = vals[j]
        if not (v == v and v > 0):
            v = 1.0 / (j + 1)                       # a level without a value ("_x<n>" tree levels): 160 m, 240 m ...
        if dist >= lod_dist / v:
            level = j
    return level


def _start_camera(scene, st, log):
    """DR2_StartCam: a camera at the stage start (7 m behind the line, 2.1 m up, 7 degrees down the road, 22 mm), made the scene
    camera and shown in every 3D viewport of the saved file, so a stage can be compared with the game from the same view."""
    try:
        start = next((t for t in st.get("timing") or [] if t.get("type") == "start" and t.get("position")), None)
        if not start:
            return
        p = start["position"]
        f = start.get("forward") or [0, 0, 1]
        pos = Vector((p[0], -p[2], p[1]))                       # DR2 (x, y up, z) -> Blender (x, -z, y)
        fwd = Vector((f[0], -f[2], 0.0))
        if fwd.length < 1e-6:
            fwd = Vector((0.0, 1.0, 0.0))
        fwd.normalize()
        cd = bpy.data.cameras.new("DR2_StartCam")
        cd.lens, cd.clip_start, cd.clip_end = 22.0, 0.1, 6000.0
        cam = bpy.data.objects.new("DR2_StartCam", cd)
        scene.collection.objects.link(cam)
        cam.location = pos - fwd * 7.0 + Vector((0.0, 0.0, 2.1))
        pitch = math.radians(-7.0)
        d = Vector((fwd.x * math.cos(pitch), fwd.y * math.cos(pitch), math.sin(pitch)))
        cam.rotation_euler = d.to_track_quat("-Z", "Y").to_euler()
        scene.camera = cam
        for scr in bpy.data.screens:
            for area in scr.areas:
                if area.type == "VIEW_3D":
                    sp = area.spaces.active
                    sp.clip_end = 6000.0
                    if sp.region_3d:
                        sp.region_3d.view_perspective = "CAMERA"
        log.info("camera: DR2_StartCam at the stage start (scene camera, viewport in camera view)")
    except Exception as e:                                       # a viewer convenience: never stop an import
        log.warning(f"start camera not created: {e}")


def import_stage(context, ir_dir, objects=True, debug=True, log=None, bake_tiers=("low",), ground="live"):
    """Builds a Blender scene from a stage folder made by dr2-extract stage-ir --render + stage-textures:
    DR2_Collision (physics ground, dr2_surface on each material), DR2_Terrain, DR2_Vista, DR2_RoadDecals, DR2_Objects
    (linked duplicates, dr2_collider), DR2_Route, the timing markers and a DR2_Debug collection (gates, pace notes).
    ground: "live" puts the live DR2 terrain shader on the terrain (baked tiles only if that is not possible),
    "bake" the baked tiles of bake_tiers. Either way the other can be switched to later (_dr2_ground_mode)."""
    log = log or Log()
    ir_dir = os.path.normpath(bpy.path.abspath(ir_dir))
    sj = os.path.join(ir_dir, "stage.json")
    if not os.path.isfile(sj):
        raise ExportError(f"{sj} not found: pick a stage IR folder (work/ir/<stage_id>)")
    st = json.load(open(sj, encoding="utf-8"))
    log.info(f"importing {st.get('id')} '{st.get('name')}' from {ir_dir}")
    scene = context.scene
    scene["dr2_ir_dir"] = ir_dir
    scene["dr2_bake_tiers"] = list(bake_tiers or ("low",))
    if scene.unit_settings.scale_length not in (0, 1):
        log.warn(f"scene unit scale is {scene.unit_settings.scale_length}; the IR is in metres and is imported 1 unit = 1 m")

    in_scene = {c.name for c in scene.collection.children_recursive}
    made = {}

    def coll(name, hide=False):
        """This scene's collection called <name>; a new one (Blender may suffix .001) when the name is taken by
        another scene, so an import never adds to or changes data outside the current scene."""
        if name in made:
            return made[name]
        c = bpy.data.collections.get(name) if name in in_scene else None
        if c is None:
            c = bpy.data.collections.new(name)
            scene.collection.children.link(c)
            log.debug(f"collection {c.name} created in scene '{scene.name}'")
        if hide:
            c.hide_render = True
        made[name] = c
        return c

    def to_bl(p):
        return Vector((p[0], -p[2], p[1]))

    log.mark("collision")
    col = coll("DR2_Collision")
    cobjs = _import_glb(os.path.join(ir_dir, "collision.glb"), col, log)
    # DR2's own mechanics class of each surface code (GD0+, ...). The extractor's acr_physical_material is not used: it is a
    # table made for another game (config/surface-map.toml)
    surf = {x.get("code"): str((x.get("dr2") or {}).get("mechanics") or "") for x in st.get("surfaces") or []}
    for o in cobjs:
        o.name = "collision_" + st["id"]
        for slot in o.material_slots:
            m = slot.material
            if m is None:
                continue
            _clean_gltf_material(m, log)
            key = m.name if m.name in surf else re.sub(r"\.\d{3}$", "", m.name)
            if surf.get(key):
                m["dr2_surface"] = surf[key]
                log.debug(f"collision material {m.name} -> dr2_surface {surf[key]}")
            else:
                log.warn(f"collision material {m.name} has no DR2 mechanics class in stage.json surfaces")
    # the props' physics (poles, trunks, guardrails, rocks, tyre walls: world-space primitives, one material per DR2 code)
    obj_col = (st.get("objects") or {}).get("collision") or {}
    odr2 = obj_col.get("dr2")
    if obj_col.get("triangles") and not odr2:
        raise ExportError("stage.json has object collision without DR2 material codes: extract the stage again")
    if odr2 and odr2.get("surfaces"):
        ocp = os.path.join(ir_dir, odr2["file"])
        if not os.path.isfile(ocp):
            raise ExportError(f"stage.json lists object collision but {odr2['file']} is missing")
        osurf = {code: str((v.get("dr2") or {}).get("mechanics") or "") for code, v in odr2["surfaces"].items()}
        oc = _import_glb(ocp, col, log)
        ntri = 0
        for o in oc:
            o.name = "collision_objects_" + st["id"]
            ntri += len(o.data.polygons)
            for slot in o.material_slots:
                m = slot.material
                if m is None:
                    continue
                _clean_gltf_material(m, log)
                code = re.sub(r"\.\d{3}$", "", m.name)
                if code not in osurf:
                    raise ExportError(f"{odr2['file']} material {m.name}: no DR2 surface record in stage.json")
                m["dr2_surface"] = osurf[code]
        cobjs = list(cobjs) + list(oc)
        log.info(f"object collision: {ntri} triangles of props in DR2_Collision, DR2 codes {', '.join(sorted(osurf))}")
    # DR2's mesh collision shapes (route_N/drivable_entities.jpk: service tarp, podium), with DR2's own surface codes
    dcp = os.path.join(ir_dir, "drivable_collision.glb")
    drv = ((st.get("objects") or {}).get("collision") or {}).get("drivable")
    if drv:
        if not os.path.isfile(dcp):
            raise ExportError("stage.json lists drivable collision meshes but drivable_collision.glb is missing")
        dsurf = {code: str((v.get("dr2") or {}).get("mechanics") or "") for code, v in (drv.get("surfaces") or {}).items()}
        dobjs = _import_glb(dcp, col, log)
        for o in dobjs:
            o.name = "collision_drivable_" + st["id"]
            for slot in o.material_slots:
                m = slot.material
                if m is None:
                    continue
                _clean_gltf_material(m, log)
                code = re.sub(r"\.\d{3}$", "", m.name)
                if code not in dsurf:
                    raise ExportError(f"drivable_collision.glb material {m.name}: no DR2 surface record in stage.json")
                m["dr2_surface"] = dsurf[code]
        cobjs = list(cobjs) + list(dobjs)
        log.info(f"drivable collision meshes: {drv.get('triangles')} triangles ({', '.join(sorted(dsurf))}) in DR2_Collision")
    _placeholder_sky(scene, log)
    n_tex = 0
    terrain_objs = []
    # terrain_low: DR2's own low-LOD ground, textured with DR2's pre-baked colours: hidden, for comparing the look
    # terrain_high: HIGH_i_j, the road-side tiles with terrain_road.fx (tracksplit.pssg), in DR2_Terrain beside SHADOWCASTING
    # the *_route files are the same tiers from <route>/routesplit.pssg (the rest of a route's terrain on locations like Greece)
    for kind, cname, tkind in (("terrain", "DR2_Terrain", "terrain"), ("terrain_high", "DR2_Terrain", "terrain"),
                               ("terrain_route", "DR2_Terrain", "terrain"), ("terrain_high_route", "DR2_Terrain", "terrain"),
                               ("vista", "DR2_Vista", "terrain"), ("vista_route", "DR2_Vista", "terrain"),
                               ("terrain_decals", "DR2_RoadDecals", "decals"), ("terrain_decals_route", "DR2_RoadDecals", "decals"),
                               ("terrain_low", "DR2_TerrainLOD", "terrain"), ("terrain_low_route", "DR2_TerrainLOD", "terrain")):
        p = os.path.join(ir_dir, "render", kind + ".glb")
        if os.path.isfile(os.path.join(ir_dir, "render", kind + ".dr2mesh.json")) or (os.path.isfile(p) and os.path.getsize(p) > 0):
            log.mark(kind)
            objs = _import_render(ir_dir, kind, coll(cname), log)
            if not objs:
                continue
            mj = os.path.join(ir_dir, "render", kind + ".materials.json")
            _log_shader_groups(mj, objs, log)
            n_tex += _texture_materials(objs, ir_dir, mj, log, tkind)
            base = kind[:-6] if kind.endswith("_route") else kind
            if base in ("terrain", "terrain_high"):
                terrain_objs = objs
                n_live = _dr2_live_terrain(objs, ir_dir, mj, log) if ground == "live" else 0
                n_live += _dr2_blend_terrain(objs, ir_dir, mj, log) if ground == "live" else 0
                if ground == "live":
                    _dr2_rockbank_terrain(objs, ir_dir, mj, log)
                # baked tiles: when asked for, or when the live shader is not possible (no detail slices)
                if bake_tiers and (ground == "bake" or not n_live):
                    if _apply_ground_bake(objs, ir_dir, log, bake_tiers):
                        scene["dr2_ground_mode"] = "bake"
                elif n_live:
                    scene["dr2_ground_mode"] = "live"
            if base == "vista" and ground == "live":
                # the vista also carries terrain_wsm_blend / terrain_infield / terrain_road materials (Greece, France, Australia): the same
                # 2-layer blend as the terrain, so the tones and the scale agree across the border (terrain_track_vista_d4 is left alone)
                if _dr2_blend_terrain(objs, ir_dir, mj, log):
                    log.info("vista: terrain_wsm / terrain_infield materials of the vista use the DR2 blend shader")
                _dr2_vista_terrain(objs, ir_dir, mj, log)
            _dr2_validate_atlas_uvs(objs, log)
            if base == "terrain_low":
                lc = next((l for l in scene.view_layers[0].layer_collection.children if l.collection == made[cname]), None)
                if lc is not None:
                    lc.hide_viewport = True              # the eye icon in the outliner shows it
                made[cname].hide_render = True
    _import_water(ir_dir, coll("DR2_Water"), log)
    if "DR2_Terrain" not in made:
        log.info("no render/terrain (dr2-extract stage-ir without --render): the collision ground is the visible ground")
    # the physics ground lies under the visible terrain; keep it out of the way (eye icon of DR2_Collision shows it)
    if "DR2_Terrain" in made:
        for o in cobjs:
            o.hide_viewport = True
            o.hide_render = True
        log.debug("collision objects hidden (the visible ground is DR2_Terrain)")

    log.mark("route")
    pts = [to_bl(c) for c in st["centreline"]]
    widths = [g.get("width") or float(np.linalg.norm(np.subtract(g["right"], g["left"]))) for g in st["gates"]]
    base_w = float(np.median(widths))
    cu = bpy.data.curves.new("DR2_Route", "CURVE")
    cu.dimensions = "3D"
    sp = cu.splines.new("POLY")
    sp.points.add(len(pts) - 1)
    for p, pt, w in zip(sp.points, pts, widths):
        p.co = (pt.x, pt.y, pt.z, 1)
        p.radius = w / base_w
    route = bpy.data.objects.new("DR2_Route", cu)          # "DR2_Route.001" if another scene has one
    route["dr2_road_width"] = round(base_w, 2)
    scene.collection.objects.link(route)
    log.debug(f"route: {len(pts)} points, median road width {base_w:.2f} m (from {min(widths):.1f}..{max(widths):.1f})")

    # STJ Blender profile (spec/STJ_Blender_Profile.md): the reference curve and the timing lines as STJ::<category>::<id>
    # objects, so any tool that reads the profile finds them; _stj_document reads the same objects back
    _profile_scene(scene, st, route, log)
    _start_camera(scene, st, log)

    n_obj = 0
    ob = st.get("objects") or {}
    p = os.path.join(ir_dir, "render", "objects.glb")
    if objects and ob.get("instances") and (os.path.isfile(p) or os.path.isfile(os.path.join(ir_dir, "render", "objects.dr2mesh.json"))):
        log.mark("objects")
        tmpc = bpy.data.collections.new("DR2_tmp_templates")
        scene.collection.children.link(tmpc)
        protos = _import_render(ir_dir, "objects", tmpc, log)
        _texture_materials(protos, ir_dir, os.path.join(ir_dir, "render", "objects.materials.json"), log, "objects")
        meshes = {}
        for o in protos:
            if o.type == "MESH":
                o.data.transform(o.matrix_world)       # bake any node transform into the template mesh
                meshes[o.get("dr2_mesh") or o.name.split(".")[0]] = o.data
        flipbooks = {}
        for name_, me_ in meshes.items():
            found_ = _dr2_flipbook_first_frame(me_)
            if found_:
                flipbooks[name_] = found_
        scene["dr2_flipbooks"] = json.dumps(flipbooks)
        if flipbooks:
            log.info(f"objects: first frame of the animated textures shown on {len(flipbooks)} meshes")
        objc = coll("DR2_Objects")
        # trees.bin / ornaments.bin placements (forest, bushes, fences, parked cars...) go to child collections of
        # DR2_Objects, so they can be hidden on their own and still count as objects everywhere else
        subs, per_source = {}, {}

        def target(kind):
            name = PLACEMENT_COLLECTIONS.get(kind)
            if not name:
                return objc
            if name not in subs:
                c = next((x for x in objc.children if x.name.split(".")[0] == name), None) or bpy.data.collections.new(name)
                if objc.children.get(c.name) is None:
                    objc.children.link(c)
                subs[name] = c
            return subs[name]

        R = AXIS.inverted()
        missing = {}
        cone_cache, n_lights = {}, 0
        lod_values, lod_defaults, lod_zones = _dr2_lod_config(ir_dir, log)
        # where DR2 stops drawing the far scenery (world_cull_dist): the vista's background hint
        scene["dr2_world_cull_dist"] = float(lod_defaults["world_cull_dist"])
        lod_base = {k for k in meshes if "@lod" not in k}
        lod_tpl = {k: v for k, v in lod_values.items() if k in lod_base and any((k + f"@lod{j}") in meshes for j in range(1, len(v)))}
        lod_kd, lod_count = None, {}
        if lod_tpl and st.get("centreline"):
            from mathutils.kdtree import KDTree
            cl = st["centreline"]
            lod_kd = KDTree(len(cl))
            for i_, c_ in enumerate(cl):
                lod_kd.insert((c_[0], -c_[2], 0.0), i_)
            lod_kd.balance()
        sheared = 0
        for inst in ob["instances"]:
            tname = inst["template"]
            me = meshes.get(tname)
            if me is None:
                missing[tname] = missing.get(tname, 0) + 1
                continue
            t = inst.get("transform") or {}
            if t.get("matrix"):
                f = t["matrix"]
                m_ir = Matrix([[f[0], f[4], f[8], f[12]], [f[1], f[5], f[9], f[13]], [f[2], f[6], f[10], f[14]], [f[3], f[7], f[11], f[15]]])
            else:
                q = t.get("rotation") or [0, 0, 0, 1]
                from mathutils import Quaternion
                m_ir = Matrix.LocRotScale(Vector(t.get("position") or (0, 0, 0)), Quaternion((q[3], q[0], q[1], q[2])),
                                          Vector(t.get("scale") or (1, 1, 1)))
            # named after what it is (the template, e.g. cal_helicopter_01_a_466) so it is recognisable in the outliner;
            # the number is the instance's own, from dr2-extract's id (ornaments_00466)
            level = 0
            if lod_kd is not None and tname in lod_tpl:
                pos_ = (R @ m_ir @ AXIS).translation
                dist = lod_kd.find((pos_.x, pos_.y, 0.0))[2]
                lod_dist, far_tree = lod_defaults["track_lod_dist"], lod_defaults["force_low_lod_tree_dist"]
                for zc, zr, zp, _zn in lod_zones:
                    if (pos_ - zc).length <= zr:
                        lod_dist = float(zp.get("track_lod_dist", lod_dist))
                        far_tree = float(zp.get("force_low_lod_tree_dist", far_tree))
                        break
                level = _dr2_lod_level(lod_tpl[tname], dist, lod_dist, str(inst.get("kind") or "") == "trees.bin", far_tree)
                while level > 0 and (tname + f"@lod{level}") not in meshes:
                    level -= 1                      # a level without triangles: the next finer one
                if level:
                    me = meshes[tname + f"@lod{level}"]
                lod_count[level] = lod_count.get(level, 0) + 1
            o = bpy.data.objects.new(f'{tname}_{str(inst["id"]).rsplit("_", 1)[-1]}', me)
            o.matrix_world = R @ m_ir @ AXIS
            ax = [m_ir.col[k].to_3d().normalized() for k in range(3)]
            if max(abs(ax[0].dot(ax[1])), abs(ax[1].dot(ax[2])), abs(ax[2].dot(ax[0]))) > DR2_SHEAR_COS:
                sheared += 1
            if tname in lod_tpl:
                o["dr2_lod_base"] = tname
                o["dr2_lod"] = level
                o["dr2_lod_dist"] = lod_dist if lod_kd is not None else lod_defaults["track_lod_dist"]
                o["dr2_far_tree_dist"] = far_tree if lod_kd is not None else lod_defaults["force_low_lod_tree_dist"]
            # DR2's collision shape for the object (box, cylinder, sphere...), "none" for decoration
            bodies = (ob["templates"].get(tname) or {}).get("bodies") or []
            shapes = [s for b in bodies for s in b.get("shapes") or []]
            o["dr2_collider"] = shapes[0].get("kind", "unknown") if shapes else "none"
            # DR2's physics class of the object (sSolidTreeLeafy, sHaybail, sArmco...): what it is, for STJ's class
            if shapes:
                o["dr2_shape_class"] = str(shapes[0].get("shape_class") or "")
                o["dr2_material"] = str(shapes[0].get("dr2_material") or "")
                o["dr2_breakable"] = int(any(s.get("breaks_on_impulse") for s in shapes))
            kind = str(inst.get("kind") or "")
            o["dr2_source"] = kind if kind in PLACEMENT_COLLECTIONS else "objects.ens"
            target(kind).objects.link(o)
            if me.name not in cone_cache:
                cone_cache[me.name] = _dr2_volumetric_cones(me)
            for k, (apex, d, length, rad) in enumerate(cone_cache[me.name]):
                # DR2 draws the beam of a floodlight / helicopter as a white cone mesh (volumetrics.fx, hidden here): a spot light
                # at its apex along its axis stands for it. Intensity is not in the data (the cone has no number).
                ld = bpy.data.lights.new(f"{tname}_{str(inst['id']).rsplit('_', 1)[-1]}_beam{k}", "SPOT")
                ld.spot_size = min(math.pi - 0.01, 2.0 * math.atan2(rad, length))
                ld.spot_blend = 0.5
                ld.energy = 1500.0
                ld.shadow_soft_size = 0.05
                lo_ = bpy.data.objects.new(ld.name, ld)
                lo_.matrix_world = o.matrix_world @ Matrix.Translation(apex) @ Vector((0, 0, -1)).rotation_difference(d).to_matrix().to_4x4()
                lo_["dr2_light"] = "volumetrics"
                lo_["dr2_template"] = tname
                lo_["dr2_cone_length"] = round(float(length), 3)
                lo_["dr2_cone_radius"] = round(float(rad), 3)
                coll("DR2_Lights").objects.link(lo_)
                n_lights += 1
            per_source[o["dr2_source"]] = per_source.get(o["dr2_source"], 0) + 1
            n_obj += 1
        if sheared:
            _not_converted(scene, f"objects: {sheared} placements have a sheared matrix (its axes not at 90 degrees): STJ's "
                                  "instances and the USD point instancers hold position, rotation and scale only, so the shear is lost")
        # the spot lights standing for the light cones are made above, from the cones; now the cone faces go
        cone_tris = [_dr2_remove_cone_faces(me_) for me_ in meshes.values()]
        scene["dr2_cone_faces_removed"] = [sum(1 for n_ in cone_tris if n_), sum(cone_tris)]
        if sum(cone_tris):
            log.info(f"objects: light cones (volumetrics.fx) removed from {sum(1 for n_ in cone_tris if n_)} meshes, "
                     f"{sum(cone_tris)} triangles")
        # the level meshes outlive their placements (the USD / STJ lists every level of a template, used or not): fake users and the
        # template / level / lod value on each mesh
        for tname_, vals_ in lod_tpl.items():
            for j_ in range(len(vals_)):
                m_ = meshes.get(tname_ if j_ == 0 else f"{tname_}@lod{j_}")
                if m_ is not None:
                    m_.use_fake_user = True
                    m_["dr2_lod_of"] = tname_
                    m_["dr2_lod_level"] = j_
                    m_["dr2_lod_value"] = (vals_[j_] if vals_[j_] == vals_[j_] else 0.0)
        for o in protos:
            bpy.data.objects.remove(o)
        bpy.data.collections.remove(tmpc)
        if missing:
            log.debug(f"object templates without a render mesh (not imported): {missing}")
        if n_lights:
            log.info(f"lights: {n_lights} spot lights from the volumetrics.fx light cones (meshes hidden)")
        if lod_count:
            log.info(f"objects: levels of detail by distance to the road (track_lod_dist {lod_defaults['track_lod_dist']:g} m, {len(lod_zones)} zones): "
                     + ", ".join(f"LOD{k} {v}" for k, v in sorted(lod_count.items())) + f" placements of {len(lod_tpl)} templates with several levels")
        log.info(f"objects: {n_obj} instances of {len(lod_base) or len(meshes)} templates ("
                 + ", ".join(f"{v} from {k}" for k, v in sorted(per_source.items())) + ")"
                 + (f"; {sum(missing.values())} instances of {len(missing)} templates have no render mesh" if missing else ""))
        for k, v in sorted(((ob.get("placements") or {}).get("files") or {}).items()):
            log.debug(f"placements {k}: {v}")

    n_grass = 0
    gc = st.get("ground_cover") or {}
    if objects and gc.get("error"):
        log.warn(f"ground cover not extracted: {gc['error']}")
    elif objects and gc.get("points"):
        log.mark("ground cover")
        n_grass = _import_ground_cover(ir_dir, gc, coll, to_bl, log)

    if debug:
        log.mark("debug overlay")
        dbg = coll("DR2_Debug", hide=True)
        gv, ge = [], []
        for g in st["gates"]:
            gv += [to_bl(g["left"]) + Vector((0, 0, 0.3)), to_bl(g["right"]) + Vector((0, 0, 0.3))]
            ge.append((len(gv) - 2, len(gv) - 1))
        me = bpy.data.meshes.new("DR2_Debug_gates")
        me.from_pydata(gv, ge, [])
        o = bpy.data.objects.new("DR2_Debug_gates", me)
        dbg.objects.link(o)
        for t in (st.get("pacenotes") or {}).get("tokens") or []:
            if t.get("kind") != "corner" or not t.get("position"):
                continue
            txt = bpy.data.curves.new(f"pn_{t['call']}", "FONT")
            txt.body = f"{t.get('direction', '?')[0].upper()}{t.get('severity', '?')} @{t.get('distance_m', 0):.0f}m"
            txt.size = 8
            to = bpy.data.objects.new(f"DR2_Debug_pacenote_{t['call']:03d}", txt)
            to.location = to_bl(t["position"]) + Vector((0, 0, 6))
            dbg.objects.link(to)
        log.debug(f"debug overlay: {len(st['gates'])} gates, pace notes as text")

    s = scene.dr2_stage
    s.ir_dir = ir_dir
    s.route_object = route.name
    for prop, name in (("collision_collection", "DR2_Collision"), ("terrain_collection", "DR2_Terrain"),
                       ("vista_collection", "DR2_Vista"), ("objects_collection", "DR2_Objects")):
        setattr(s, prop, made[name].name if name in made else "")
        log.debug(f"setting {prop} = {getattr(s, prop)!r}")
    s.stage_id, s.stage_name = st["id"], st.get("name") or st["id"]
    s.location_name = (st.get("location") or {}).get("name") or ""
    s.length_km = float(st.get("length_m") or 0) / 1000
    s.road_width = base_w
    _profile_collections(scene, made, log)
    _frame_views(pts, log)
    log.mark(None)
    log.info(f"imported: route {st.get('length_m')} m with {len(pts)} gates, {len(cobjs)} collision object(s), "
             f"{n_obj} objects, {n_grass} grass clumps, {n_tex} textured materials")
    return log


class DR2_OT_import_stage(bpy.types.Operator):
    bl_idname = "dr2.import_stage"
    bl_label = "Import DR2 stage"
    bl_description = "Load a DiRT Rally 2.0 stage folder extracted by dr2-extract (work\\ir\\<stage_id>)"
    directory: bpy.props.StringProperty(subtype="DIR_PATH")
    import_objects: bpy.props.BoolProperty(name="Objects", default=True)
    ground_bake: bpy.props.EnumProperty(name="DR2 ground bake", default="low", items=[
        ("low", "Low tier", "Baked DR2 ground colours, 0.5 m/px tiles (if the stage was extracted with the bake)"),
        ("both", "Low + high tier", "Also the 5 cm/px tiles near the road: sharp but many large textures"),
        ("none", "Off", "Keep DR2's colour-map materials")])
    ground: bpy.props.EnumProperty(name="Ground", default="live", items=[
        ("live", "Live DR2 shader", "DR2's real texture layers blended in a node shader (needs the stage's textures)"),
        ("bake", "Baked tiles", "dr2-extract's pre-rendered ground tiles (if the stage was extracted with the bake)")])

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        log = Log()
        try:
            import_stage(context, self.directory, objects=self.import_objects, log=log, ground=self.ground,
                         bake_tiers={"low": ("low",), "both": ("low", "high"), "none": ()}[self.ground_bake])
            self.report({"INFO"}, f"Imported; debug log: {log.write_import(self.directory)}")
        except Exception as e:
            import traceback
            log.error(f"{type(e).__name__}: {e}")
            log.debug("traceback:\n" + traceback.format_exc())
            self.report({"ERROR"}, f"{e} (debug log: {log.write_import(self.directory)})")
            return {"CANCELLED"}
        return {"FINISHED"}


class DR2_OT_ground(bpy.types.Operator):
    bl_idname = "dr2.ground"
    bl_label = "DR2 ground"
    bl_description = "Show the terrain with the live DR2 shader or with dr2-extract's baked tiles"
    bl_options = {"REGISTER", "UNDO"}
    mode: bpy.props.EnumProperty(items=[("live", "Live", ""), ("bake", "Baked", "")])

    def execute(self, context):
        log = Log()
        try:
            _dr2_ground_mode(context, self.mode, log)
        except ExportError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        self.report({"INFO"}, log.lines[-1] if getattr(log, "lines", None) else f"ground: {self.mode}")
        return {"FINISHED"}


def _localize_textures(folder, log):
    """Copies every file image of the scene into <folder>/dr2_textures and points the images at the copies with relative paths
    (//dr2_textures/<name>), so the .blend can be moved or sent with its folder and keeps its textures. Returns the file count."""
    dst_root = os.path.join(folder, "dr2_textures")
    os.makedirs(dst_root, exist_ok=True)
    import shutil
    done, miss = set(), 0
    for img in bpy.data.images:
        if img.source != "FILE" or not img.filepath:
            continue
        src = os.path.normpath(bpy.path.abspath(img.filepath))
        if not os.path.isfile(src):
            miss += 1
            continue
        rel = os.path.basename(src)
        dst = os.path.join(dst_root, rel)
        if rel not in done:
            if not os.path.isfile(dst) or os.path.getsize(dst) != os.path.getsize(src):
                shutil.copy2(src, dst)
            done.add(rel)
        img.filepath = "//dr2_textures/" + rel
    log.info(f"textures: {len(done)} files copied to {dst_root}" + (f"; {miss} images have no file" if miss else ""))
    return len(done)



# ---- the levels of detail as a Geometry Nodes group (configurable in the .blend) ------------------------------------------
LOD_GROUP_NAME = "DR2 LOD by road distance"


def _dr2_lod_group():
    """Geometry Nodes group: points -> the level of detail of each point's object by its distance to the road. Inputs: Geometry (the
    placements: points with the attributes dr2_rot, dr2_scale, dr2_lod_scale, dr2_tree), Road (the DR2_Route curve), Levels (a collection
    with one object per level, finest first), LOD distance (m: level k is used from LOD distance / Value k metres), Value 1..3 (DR2's
    lod value of levels 1..3), Levels count, Far tree distance (m: trees past it take the last level)."""
    ng = bpy.data.node_groups.get(LOD_GROUP_NAME)
    if ng is not None:
        return ng
    ng = bpy.data.node_groups.new(LOD_GROUP_NAME, "GeometryNodeTree")
    it = ng.interface
    it.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")

    def fl(name, default, lo=0.0, hi=100000.0, desc=""):
        sk = it.new_socket(name, in_out="INPUT", socket_type="NodeSocketFloat")
        sk.default_value, sk.min_value, sk.max_value, sk.description = default, lo, hi, desc

    fl("LOD distance", 80.0, 0.0, 100000.0, "DR2's track_lod_dist (lod_overrides.xml): level k is used from LOD distance / Value k metres from the road")
    fl("Value 1", 0.6666667, 0.0, 1.0, "DR2's lod value of level 1 (0 = level absent)")
    fl("Value 2", 0.33333334, 0.0, 1.0, "DR2's lod value of level 2")
    fl("Value 3", 0.25, 0.0, 1.0, "DR2's lod value of level 3")
    fl("Far tree distance", 1750.0, 0.0, 100000.0, "DR2's force_low_lod_tree_dist: trees past it take the last level")
    sk = it.new_socket("Levels count", in_out="INPUT", socket_type="NodeSocketInt")
    sk.default_value, sk.min_value, sk.max_value = 1, 1, 8
    it.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")

    nodes, links = ng.nodes, ng.links
    gin = nodes.new("NodeGroupInput")
    gin.location = (-1400, 0)
    gout = nodes.new("NodeGroupOutput")
    gout.location = (1500, 0)

    def node(kind, x, y, **props):
        n = nodes.new(kind)
        n.location = (x, y)
        for k, v in props.items():
            setattr(n, k, v)
        return n

    def link(a, b):
        links.new(a, b)

    def math(op, x, y, a=None, b=None):
        n = node("ShaderNodeMath", x, y, operation=op)
        for sock, v in zip(n.inputs, (a, b)):
            if isinstance(v, bpy.types.NodeSocket):
                link(v, sock)
            elif v is not None:
                sock.default_value = v
        return n.outputs[0]

    # the road, flattened: distances are measured on the ground plane
    road = node("GeometryNodeObjectInfo", -1200, 300, transform_space="RELATIVE")
    road.name = "Road"                                       # the DR2_Route object is set on this node of each template's copy
    c2m = node("GeometryNodeCurveToMesh", -1000, 300)
    link(road.outputs["Geometry"], c2m.inputs["Curve"])
    pos = node("GeometryNodeInputPosition", -1200, 100)
    sep = node("ShaderNodeSeparateXYZ", -1000, 100)
    link(pos.outputs["Position"], sep.inputs[0])
    flat = node("ShaderNodeCombineXYZ", -800, 100)
    link(sep.outputs["X"], flat.inputs["X"])
    link(sep.outputs["Y"], flat.inputs["Y"])
    setpos = node("GeometryNodeSetPosition", -800, 300)
    link(c2m.outputs["Mesh"], setpos.inputs["Geometry"])
    link(flat.outputs["Vector"], setpos.inputs["Position"])
    prox = node("GeometryNodeProximity", -600, 300, target_element="EDGES")
    link(setpos.outputs["Geometry"], prox.inputs["Target"])
    link(flat.outputs["Vector"], prox.inputs["Source Position"])
    dist = prox.outputs["Distance"]

    def attr(name, x, y, kind):
        n = node("GeometryNodeInputNamedAttribute", x, y, data_type=kind)
        n.inputs["Name"].default_value = name
        return n.outputs["Attribute"]

    lod_scale = attr("dr2_lod_scale", -600, -100, "FLOAT")
    tree = attr("dr2_tree", -600, -200, "FLOAT")
    # per-placement LOD distance (zones of lod_overrides.xml scale it)
    base_d = math("MULTIPLY", -400, 100, gin.outputs["LOD distance"], lod_scale)
    level = 0.0
    for k in (1, 2, 3):
        # level k is reached when dist >= LOD distance / Value k  <=>  dist * Value k >= LOD distance  (Value 0 = absent: never)
        v = gin.outputs[f"Value {k}"]
        reached = math("GREATER_THAN", -200, 300 - k * 120, math("MULTIPLY", -300, 300 - k * 120, dist, v), math("SUBTRACT", -300, 380 - k * 120, base_d, 0.0001))
        reached = math("MULTIPLY", -100, 300 - k * 120, reached, math("GREATER_THAN", -200, 340 - k * 120, v, 0.0))
        level = reached if k == 1 else math("ADD", 0, 300 - k * 120, level, reached)
    last = math("SUBTRACT", 100, 0, gin.outputs["Levels count"], 1.0)
    far = math("MULTIPLY", 100, -100, tree, math("GREATER_THAN", 0, -100, dist, gin.outputs["Far tree distance"]))
    level = math("MAXIMUM", 200, 0, level, math("MULTIPLY", 100, -200, far, last))
    level = math("MINIMUM", 300, 0, level, last)

    coll = node("GeometryNodeCollectionInfo", 100, 300, transform_space="RELATIVE")
    coll.inputs["Separate Children"].default_value = True
    coll.inputs["Reset Children"].default_value = True
    coll.name = "Levels"                                     # the template's levels collection is set on this node of its copy
    rot = attr("dr2_rot", 100, -300, "FLOAT_VECTOR")
    scl = attr("dr2_scale", 100, -400, "FLOAT_VECTOR")
    iop = node("GeometryNodeInstanceOnPoints", 700, 0)
    link(gin.outputs["Geometry"], iop.inputs["Points"])
    link(coll.outputs["Instances"], iop.inputs["Instance"])
    pick = node("FunctionNodeInputBool", 500, -100)           # a linked Pick Instance keeps the Instance Index socket available
    pick.boolean = True
    link(pick.outputs[0], iop.inputs["Pick Instance"])
    link(level, iop.inputs["Instance Index"])
    link(rot, iop.inputs["Rotation"])
    link(scl, iop.inputs["Scale"])
    link(iop.outputs["Instances"], gout.inputs["Geometry"])
    ng["dr2_note"] = ("The levels of detail of DR2's objects chosen by distance to the road. Level k (k >= 1) is used from "
                      "LOD distance / Value k metres; this reading of DR2's lod value is the importer's, not decoded from the game.")
    return ng


def _dr2_lod_nodes(scene, log):
    """Replaces the placements of every template that has several levels of detail by ONE points object per template (and collection)
    with the Geometry Nodes group above, so the distances can be set in Blender. The placements' own objects are gone from the .blend
    (the USD / STJ were written from them before); each point keeps rotation and scale as attributes. Returns the number of sets."""
    objs = [o for o in bpy.data.objects if o.get("dr2_lod_base") and o.type == "MESH"]
    road = bpy.data.objects.get("DR2_Route")
    if not objs or road is None:
        return 0
    ng = _dr2_lod_group()
    holder = bpy.data.collections.get("DR2_LOD_Levels") or bpy.data.collections.new("DR2_LOD_Levels")
    if scene.collection.children.get(holder.name) is None:
        scene.collection.children.link(holder)
    sets = {}
    owner = {}                                     # object name -> its collection (users_collection per object is quadratic here)
    for c_ in bpy.data.collections:
        for o in c_.objects:
            owner.setdefault(o.name, c_)
    for o in objs:
        sets.setdefault((o["dr2_lod_base"], owner.get(o.name) or scene.collection), []).append(o)
    made = 0
    doomed = []
    for (base, col), group in sets.items():
        # the level objects, finest first (their meshes are the template's level meshes)
        lvl = sorted((m for m in bpy.data.meshes if m.get("dr2_lod_of") == base), key=lambda m: m["dr2_lod_level"])
        if len(lvl) < 2:
            continue
        lc = bpy.data.collections.get(f"DR2_LOD_{base}") or bpy.data.collections.new(f"DR2_LOD_{base}")
        if holder.children.get(lc.name) is None:
            holder.children.link(lc)
        for m in lvl:
            lo = bpy.data.objects.get(f"{base}@lod{m['dr2_lod_level']}") or bpy.data.objects.new(f"{base}@lod{m['dr2_lod_level']}", m)
            if lc.objects.get(lo.name) is None:
                lc.objects.link(lo)
        vals = [float(m.get("dr2_lod_value") or 0.0) for m in lvl]
        me = bpy.data.meshes.new(f"{base}_placements")
        n = len(group)
        me.vertices.add(n)
        co = np.zeros((n, 3), np.float32)
        rot = np.zeros((n, 3), np.float32)
        scl = np.ones((n, 3), np.float32)
        lsc = np.ones(n, np.float32)
        d0 = float(group[0].get("dr2_lod_dist") or DR2_LOD_DEFAULTS["track_lod_dist"])
        for i, o in enumerate(group):
            t, q, sc = o.matrix_world.decompose()
            co[i] = (t.x, t.y, t.z)
            rot[i] = tuple(q.to_euler())
            scl[i] = (sc.x, sc.y, sc.z)
            lsc[i] = float(o.get("dr2_lod_dist") or d0) / d0 if d0 else 1.0
        me.vertices.foreach_set("co", co.ravel())
        for name, kind, data in (("dr2_rot", "FLOAT_VECTOR", rot), ("dr2_scale", "FLOAT_VECTOR", scl), ("dr2_lod_scale", "FLOAT", lsc),
                                 ("dr2_tree", "FLOAT", np.full(n, 1.0 if group[0].get("dr2_source") == "trees.bin" else 0.0, np.float32))):
            a = me.attributes.new(name, kind, "POINT")
            a.data.foreach_set("vector" if kind == "FLOAT_VECTOR" else "value", data.ravel())
        po = bpy.data.objects.new(f"{base}_lodset", me)
        for k in ("dr2_collider", "dr2_shape_class", "dr2_material", "dr2_breakable", "dr2_source", "dr2_lod_base"):
            if group[0].get(k) is not None:
                po[k] = group[0][k]
        po["dr2_instances"] = n
        col.objects.link(po)
        # the per-template copy of the group carries this template's values as the sockets' defaults (a modifier input assigned from
        # Python is not seen by the evaluation in Blender 5.2); the modifier created afterwards starts from them and they stay editable
        tg = ng.copy()
        tg.name = f"{LOD_GROUP_NAME} {base}"
        tg.nodes["Road"].inputs["Object"].default_value = road     # object / collection inputs of a modifier hang the depsgraph
        tg.nodes["Levels"].inputs["Collection"].default_value = lc
        want = {"LOD distance": d0, "Levels count": len(lvl),
                "Far tree distance": float(group[0].get("dr2_far_tree_dist") or DR2_LOD_DEFAULTS["force_low_lod_tree_dist"])}
        for k in (1, 2, 3):
            v = vals[k] if k < len(vals) else 0.0
            want[f"Value {k}"] = v if v > 0 else (1.0 / (k + 1) if k < len(vals) else 0.0)
        for it_ in tg.interface.items_tree:
            if getattr(it_, "in_out", "") == "INPUT" and it_.name in want:
                it_.default_value = want[it_.name]
        md = po.modifiers.new("DR2 LOD", "NODES")
        md.node_group = tg
        doomed.extend(group)
        made += 1
    if doomed:
        bpy.data.batch_remove(doomed)              # one by one it is quadratic in a scene with tens of thousands of objects
    lyr = next((x for x in scene.view_layers[0].layer_collection.children if x.collection == holder), None)
    if lyr is not None:
        lyr.exclude = True
    log.info(f"LOD node sets: {made} templates' placements are points objects with the Geometry Nodes group '{LOD_GROUP_NAME}' "
             "(distances in each modifier; the individual objects of those templates are not in this .blend)")
    return made


def _cli_convert(argv):
    """blender -b --factory-startup --python dr2_stage_importer.py -- --convert <ir dir> --out <output folder> [--blend 1|0]
    [--no-objects 1] [--stj-usdz 0|1]: one import of the extracted stage, then <out>/<stage>/ gets the STJ track (USD + the STJ
    document + textures/) and, with --blend 1 (the default), <stage>.blend with its textures in dr2_textures/ (relative paths:
    the folder can be moved)."""
    args = dict(zip(argv[0::2], argv[1::2]))
    if args.get("--stones") in ("1", "true"):
        os.environ["DR2_GC_STONES"] = "1"                   # keep the mesh-kind ground cover (see DR2_GC_STONES)
    s = bpy.context.scene.dr2_stage
    log = Log()
    ir = os.path.abspath(args["--convert"])
    out = os.path.abspath(args["--out"])
    log.open_live(os.path.join(out, "stj_export_live.log"))
    try:
        log.environment(bpy.context, s, argv)
        for o in list(bpy.data.objects):                    # --factory-startup's cube, camera and light
            bpy.data.objects.remove(o)
        import_stage(bpy.context, ir, objects="--no-objects" not in argv, debug=False, log=log)
        root = export_stj(bpy.context, out, log, args.get("--usd-textures", "png"), True, None,
                          args.get("--stj-usdz", "0") in ("1", "true"))
        stage_dir = os.path.dirname(root)
        if args.get("--blend", "1") in ("1", "true"):
            try:
                _dr2_lod_nodes(bpy.context.scene, log)
            except Exception as e:                           # the blend keeps its individual objects when this fails
                import traceback
                log.warn(f"LOD node sets not made: {type(e).__name__}: {e}")
                log.debug(traceback.format_exc())
            _localize_textures(stage_dir, log)
            blend = os.path.join(stage_dir, os.path.basename(stage_dir) + ".blend")
            bpy.ops.wm.save_as_mainfile(filepath=blend, relative_remap=False)
            log.info(f"blend: {blend}")
            print("dr2: saved", blend)
        log.write_named(stage_dir, "stj_export")
    except Exception as e:
        import traceback
        log.error(f"{type(e).__name__}: {e}")
        log.debug("traceback:" + chr(10) + traceback.format_exc())
        log.write_named(out, "stj_export")
        if bpy.app.background:
            sys.exit(1)


def _cli_import(argv):
    """blender [-b] --python dr2_stage_importer.py -- --import <ir dir> [--no-objects 1] [--bake-tiers low|both|none]
    [--ground live|bake] [--save out.blend]
    Starts from an empty scene unless a .blend was opened."""
    args = dict(zip(argv[0::2], argv[1::2]))
    log = Log()
    log.open_live(os.path.join(os.path.abspath(args["--import"]), "logs", "import_live.log"))
    log.environment(bpy.context, bpy.context.scene.dr2_stage, argv)
    try:
        tiers = {"low": ("low",), "both": ("low", "high"), "none": ()}[args.get("--bake-tiers", "low")]
        import_stage(bpy.context, args["--import"], objects="--no-objects" not in argv, log=log, bake_tiers=tiers,
                     ground=args.get("--ground", "live"))
    except Exception as e:
        import traceback
        log.error(f"{type(e).__name__}: {e}")
        log.debug("traceback:\n" + traceback.format_exc())
        log.write_import(args["--import"])
        if bpy.app.background:
            sys.exit(1)
        return
    log.write_import(args["--import"])
    if "--save" in args:
        bpy.ops.wm.save_as_mainfile(filepath=os.path.abspath(args["--save"]))
        print("dr2: saved", args["--save"])


# ---- USD export -------------------------------------------------------------------------------------------------------
#
# Writes the scene as USD + textures/: the geometry layer of an STJ track (export_stj). Blender's own USD exporter is
# not used: it writes every linked duplicate as its own mesh (15 000 trees) and
# drops the Attribute and UV Map nodes of the DR2 ground shaders. Layout:
#   /Stage                       Xform, default prim, kind assembly; customData dr2:* (stage id, name, source, licence)
#     Terrain, Vista, RoadDecals meshes in world space (Blender = Z up, metres): points, corner normals, every UV map
#                                (UVMap -> primvar "st", others by name) and every mesh attribute as a primvar (Color0,
#                                ST0, ST1..., dr2_layers), one GeomSubset per material
#     Objects                    one PointInstancer per objects collection: prototypes = the shared meshes, instances =
#                                their placements (15 000 objects stay 158 meshes)
#     Physics/Collision          the drivable ground: purpose guide, UsdPhysics collision, one physics material per
#                                DR2 surface code (customData dr2:surface)
#     Route                      the route as a guide curve, the timing markers as Xforms
#     Materials                  one Material per Blender material, MaterialX first: a MaterialX network on every one
#                                (outputs:mtlx:surface: standard_surface with the normal map, DR2's specular as the
#                                specular weight, emission, cutout / blended / contact-shadow opacity; the ground
#                                shaders with DR2's real layer blend; decals with vertex alpha) and a UsdPreviewSurface
#                                (outputs:surface) as the fallback for readers without MaterialX
# Textures are written as PNG (default; every program reads it) or copied as DDS.

USD_SKIP_ATTRIBUTES = {"position", "material_index", "sharp_face", "sharp_edge", "dr2_material_index", ".select_vert",
                       ".select_edge", ".select_poly", "UVMap"}


def _usd_ident(name):
    """A valid USD prim / primvar name."""
    s = re.sub(r"[^A-Za-z0-9_]", "_", name)
    return "_" + s if not s or s[0].isdigit() else s


def _usd_uv_name(uv_name):
    """Primvar name of a Blender UV map: the first ("UVMap") is USD's conventional "st"."""
    return "st" if uv_name == "UVMap" else _usd_ident(uv_name)


DXGI_NAMES = {71: "BC1", 72: "BC1", 74: "BC2", 75: "BC2", 77: "BC3", 78: "BC3", 80: "BC4", 81: "BC4", 83: "BC5", 84: "BC5",
              94: "BC6H", 95: "BC6H", 98: "BC7", 99: "BC7"}
DXGI_ALPHA = {"BC1": False, "BC2": True, "BC3": True, "BC4": False, "BC5": False, "BC6H": False, "BC7": True}


def _dds_header(path):
    """Header of a .dds file: {width, height, mips, format (BC1 BC3 BC5 BC7 ... or RGBA<bits> for uncompressed), alpha (the format
    has an alpha channel: BC1 and BC5 do not, BC3 and BC7 do), compressed}; None when it is not a DDS."""
    try:
        with open(path, "rb") as f:
            h = f.read(148)
    except OSError:
        return None
    if len(h) < 128 or h[:4] != b"DDS ":
        return None
    height, width = struct.unpack("<II", h[12:20])
    mips = max(1, struct.unpack("<I", h[28:32])[0])
    pf_flags, fourcc = struct.unpack("<I4s", h[80:88])
    bits, _rm, _gm, _bm, amask = struct.unpack("<5I", h[88:108])
    if pf_flags & 4:                                       # FOURCC
        if fourcc == b"DX10" and len(h) >= 132:
            fmt = DXGI_NAMES.get(struct.unpack("<I", h[128:132])[0], "DXGI%d" % struct.unpack("<I", h[128:132])[0])
        else:
            fmt = {b"DXT1": "BC1", b"DXT3": "BC2", b"DXT5": "BC3", b"ATI1": "BC4", b"BC4U": "BC4", b"ATI2": "BC5", b"BC5U": "BC5"}.get(
                fourcc, fourcc.decode("latin1").strip("\x00"))
        return {"width": width, "height": height, "mips": mips, "format": fmt, "alpha": DXGI_ALPHA.get(fmt, True), "compressed": True}
    return {"width": width, "height": height, "mips": mips, "format": "RGBA%d" % bits,
            "alpha": bool(pf_flags & 1 or amask), "compressed": False}


DXGI_CLASSIC_FOURCC = {71: b"DXT1", 72: b"DXT1", 74: b"DXT3", 75: b"DXT3", 77: b"DXT5", 78: b"DXT5"}   # BC1 / BC2 / BC3 (UNORM and sRGB)


def _copy_dds(src, dst):
    """Copies a .dds to dst. A BC1 / BC2 / BC3 file with a DX10 header is written with the classic DXT1 / DXT3 / DXT5 header (the same
    blocks, 20 bytes less): readers of other engines (BeamNG) reject the DX10 extension and fall back to a flat colour. Everything
    else is copied unchanged. Returns True when the header was rewritten."""
    import shutil
    try:
        with open(src, "rb") as f:
            raw = f.read()
        if len(raw) >= 148 and raw[:4] == b"DDS " and raw[84:88] == b"DX10":
            cc = DXGI_CLASSIC_FOURCC.get(struct.unpack("<I", raw[128:132])[0])
            arr = struct.unpack("<I", raw[140:144])[0]
            if cc and arr <= 1:
                hdr = bytearray(raw[:128])
                hdr[84:88] = cc
                with open(dst, "wb") as f:
                    f.write(bytes(hdr) + raw[148:])
                return True
    except OSError:
        pass
    shutil.copyfile(src, dst)
    return False


class _UsdWriter:
    def __init__(self, path, log, texture_format="png"):
        from pxr import Usd, UsdGeom, Sdf
        self.Usd, self.UsdGeom, self.Sdf = Usd, UsdGeom, Sdf
        self.path = path
        self.dir = os.path.dirname(path)
        self.log = log
        self.texture_format = texture_format
        os.makedirs(os.path.join(self.dir, "textures"), exist_ok=True)
        if os.path.exists(path):
            os.remove(path)
        self.stage = Usd.Stage.CreateNew(path)
        UsdGeom.SetStageUpAxis(self.stage, UsdGeom.Tokens.z)
        UsdGeom.SetStageMetersPerUnit(self.stage, 1.0)
        root = UsdGeom.Xform.Define(self.stage, "/Stage")
        self.stage.SetDefaultPrim(root.GetPrim())
        Usd.ModelAPI(root.GetPrim()).SetKind("assembly")
        self.materials = {}            # Blender material name -> UsdShade.Material
        self.textures = {}             # Blender image name -> relative path
        self.layer_info = {}           # Blender image name|layer -> DDS header (ground layer textures)
        self.dds_formats = {}          # DDS format -> files written for ground layers
        self.prim_names = set()
        self.counts = {"meshes": 0, "triangles": 0, "instances": 0, "materials": 0, "textures": 0, "mtlx": 0}

    def unique(self, parent, name):
        path = f"{parent}/{_usd_ident(name)}"
        base, k = path, 1
        while path in self.prim_names:
            k += 1
            path = f"{base}_{k}"
        self.prim_names.add(path)
        return path

    # -- textures -----------------------------------------------------------------------------------------------------
    def texture(self, img, flip_green=False, mask_k=False):
        """Relative path of a Blender image written next to the USD (PNG or the original DDS); None if it has no data.
        flip_green: a PNG copy (<stem>_gl.png) with the green channel inverted, for DirectX normal maps: UsdUVTexture
        wants scale (2, 2, 2, 1), so the flip is made in the texture, not as a negative scale.
        mask_k: a PNG copy (<stem>_k.png) of a DR2 blend mask m as STJ's mask value k = 0.75 - m / 2 (see _stj_ground)."""
        if img is None:
            return None
        key = img.name + ("|gl" if flip_green else "") + ("|k" if mask_k else "")
        if key in self.textures:
            return self.textures[key]
        src = bpy.path.abspath(img.filepath) if img.filepath else ""
        stem = _usd_ident(os.path.splitext(os.path.basename(src))[0] if src else img.name)
        rel = None
        try:
            if flip_green or mask_k:
                w, h = img.size
                if w == 0:
                    raise ExportError("image has no pixels")
                suffix = "gl" if flip_green else "k"
                rel = f"textures/{stem}_{suffix}.png"
                px = np.empty(w * h * 4, np.float32)
                img.pixels.foreach_get(px)
                px = px.reshape(-1, 4)
                if flip_green:
                    px[:, 1] = 1.0 - px[:, 1]
                else:
                    px[:, :3] = 0.75 - px[:, :3] / 2.0
                    px[:, 3] = 1.0
                tmp = bpy.data.images.new(f"{stem}_{suffix}", w, h, alpha=True)
                try:
                    tmp.colorspace_settings.name = "Non-Color"
                    tmp.pixels.foreach_set(px.ravel())
                    tmp.file_format = "PNG"
                    tmp.filepath_raw = os.path.join(self.dir, rel)
                    tmp.save()
                finally:
                    bpy.data.images.remove(tmp)
            elif self.texture_format == "dds" and src.lower().endswith(".dds") and os.path.isfile(src):
                rel = f"textures/{stem}.dds"
                if _copy_dds(src, os.path.join(self.dir, rel)):
                    self.counts["dds_classic"] = self.counts.get("dds_classic", 0) + 1
            else:
                rel = f"textures/{stem}.png"
                dst = os.path.join(self.dir, rel)
                # the image must be loaded to be saved (reading its size loads it); DDS has no writable Blender file
                # format (reading it only prints a warning), so there is nothing to restore
                if img.size[0] == 0:
                    raise ExportError("image has no pixels")
                fmt = None if src.lower().endswith(".dds") else img.file_format
                img.file_format = "PNG"
                try:
                    img.save(filepath=dst)
                finally:
                    if fmt:
                        img.file_format = fmt
            self.counts["textures"] += 1
        except Exception as e:
            self.log.warn(f"texture {img.name}: not written ({e})")
            rel = None
        self.textures[key] = rel
        return rel

    def layer_texture(self, img, want_alpha=False):
        """A ground layer texture (spec 8.7 "Texture formats"): the game's own .dds copied next to the USD, not re-encoded. Returns
        (relative path, header dict of the DDS or None for the PNG fallback). The DDS must have mipmaps (over 4 px) and, when
        want_alpha, an alpha channel (BC3 / BC7, not BC1); otherwise a PNG is written (self.texture) and a warning is logged."""
        if img is None:
            return None, None
        key = img.name + "|layer"
        if key in self.textures:
            return self.textures[key], self.layer_info.get(key)
        src = bpy.path.abspath(img.filepath) if img.filepath else ""
        hdr = _dds_header(src) if src.lower().endswith(".dds") and os.path.isfile(src) else None
        why = None
        if hdr is None:
            why = "no .dds file"
        elif hdr["mips"] <= 1 and max(hdr["width"], hdr["height"]) > 4:
            why = "the DDS has no mipmaps"
        elif want_alpha and not hdr["alpha"]:
            why = f"the DDS is {hdr['format']}, without an alpha channel"
        if why is None:
            rel = f"textures/{_usd_ident(os.path.splitext(os.path.basename(src))[0])}.dds"
            if _copy_dds(src, os.path.join(self.dir, rel)):
                self.counts["dds_classic"] = self.counts.get("dds_classic", 0) + 1
            self.counts["textures"] += 1
            self.counts["layer_dds"] = self.counts.get("layer_dds", 0) + 1
            self.dds_formats[hdr["format"]] = self.dds_formats.get(hdr["format"], 0) + 1
        else:
            self.log.warn(f"ground layer texture {img.name}: written as PNG ({why})")
            rel, hdr = self.texture(img), None
        self.textures[key] = rel
        self.layer_info[key] = hdr
        return rel, hdr

    # -- meshes ---------------------------------------------------------------------------------------------------------
    def mesh(self, path, me, matrix=None, purpose=None):
        """A UsdGeom.Mesh at path from a Blender mesh (already evaluated), in its own space; matrix = local transform."""
        from pxr import Vt, Gf
        UsdGeom = self.UsdGeom
        m = UsdGeom.Mesh.Define(self.stage, path)
        nv, nl, nf = len(me.vertices), len(me.loops), len(me.polygons)
        co = np.empty(nv * 3, np.float32)
        me.vertices.foreach_get("co", co)
        co = co.reshape(-1, 3)
        counts = np.empty(nf, np.int32)
        me.polygons.foreach_get("loop_total", counts)
        idx = np.empty(nl, np.int32)
        me.loops.foreach_get("vertex_index", idx)
        m.CreatePointsAttr(Vt.Vec3fArray.FromNumpy(co))
        m.CreateFaceVertexCountsAttr(Vt.IntArray.FromNumpy(counts))
        m.CreateFaceVertexIndicesAttr(Vt.IntArray.FromNumpy(idx))
        m.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
        if nv:
            m.CreateExtentAttr(Vt.Vec3fArray([Gf.Vec3f(*co.min(axis=0).tolist()), Gf.Vec3f(*co.max(axis=0).tolist())]))
        if hasattr(me, "corner_normals") and nl:
            n = np.empty(nl * 3, np.float32)
            me.corner_normals.foreach_get("vector", n)
            m.CreateNormalsAttr(Vt.Vec3fArray.FromNumpy(n.reshape(-1, 3)))
            m.SetNormalsInterpolation(UsdGeom.Tokens.faceVarying)
        pv = UsdGeom.PrimvarsAPI(m)
        uv_names = set()
        for uvl in me.uv_layers:
            uv = np.empty(nl * 2, np.float32)
            uvl.data.foreach_get("uv", uv)
            p = pv.CreatePrimvar(_usd_uv_name(uvl.name), self.Sdf.ValueTypeNames.TexCoord2fArray, UsdGeom.Tokens.faceVarying)
            p.Set(Vt.Vec2fArray.FromNumpy(uv.reshape(-1, 2)))
            uv_names.add(uvl.name)
        kinds = {"FLOAT": ("value", 1, self.Sdf.ValueTypeNames.FloatArray, Vt.FloatArray),
                 "FLOAT2": ("vector", 2, self.Sdf.ValueTypeNames.Float2Array, Vt.Vec2fArray),
                 "FLOAT_VECTOR": ("vector", 3, self.Sdf.ValueTypeNames.Float3Array, Vt.Vec3fArray),
                 "FLOAT_COLOR": ("color", 4, self.Sdf.ValueTypeNames.Float4Array, Vt.Vec4fArray),
                 "BYTE_COLOR": ("color", 4, self.Sdf.ValueTypeNames.Float4Array, Vt.Vec4fArray),
                 "INT": ("value", 1, self.Sdf.ValueTypeNames.IntArray, Vt.IntArray)}
        interp = {"POINT": UsdGeom.Tokens.vertex, "FACE": UsdGeom.Tokens.uniform, "CORNER": UsdGeom.Tokens.faceVarying}
        for a in me.attributes:
            if a.name in USD_SKIP_ATTRIBUTES or a.name.startswith(".") or a.name in uv_names \
                    or a.data_type not in kinds or a.domain not in interp:
                continue
            field, comps, vtype, varr = kinds[a.data_type]
            data = np.empty(len(a.data) * comps, np.int32 if a.data_type == "INT" else np.float32)
            a.data.foreach_get(field, data)
            p = pv.CreatePrimvar(_usd_ident(a.name), vtype, interp[a.domain])
            p.Set(varr.FromNumpy(data if comps == 1 else data.reshape(-1, comps)))
        if matrix is not None:
            UsdGeom.Xformable(m).AddTransformOp().Set(Gf.Matrix4d(*[list(r) for r in matrix.transposed()]))
        if purpose:
            m.CreatePurposeAttr(purpose)
        self.counts["meshes"] += 1
        self.counts["triangles"] += int(np.sum(counts - 2)) if nf else 0
        return m

    def bind_materials(self, m, me, material_fn):
        """One GeomSubset per used material slot (or a direct binding for one material); material_fn(bl material) ->
        UsdShade.Material or None."""
        from pxr import UsdShade, Vt
        mi = np.zeros(len(me.polygons), np.int32)
        if len(me.polygons):
            me.polygons.foreach_get("material_index", mi)
        used = np.unique(mi)
        # an evaluated mesh lists evaluated copies of the materials: use the originals (their custom properties are
        # current, e.g. dr2_baked set by the bake just before)
        slots = [getattr(me.materials[i], "original", me.materials[i]) if i < len(me.materials) and me.materials[i] else None
                 for i in used]
        if any(bm is not None and bm.get("dr2_two_sided") for bm in slots):
            m.CreateDoubleSidedAttr(True)                  # leaf cards, flags: seen from both sides, as in Blender
        def cutout(mat):
            # STJ validator (spec 7.7): a material with an opacityThreshold is a card and its mesh must be doubleSided
            ps = mat.GetPrim().GetChild("PreviewSurface")
            a = ps.GetAttribute("inputs:opacityThreshold") if ps else None
            return bool(a and a.HasAuthoredValue() and (a.Get() or 0) > 0)

        if len(used) == 1:
            mat = material_fn(slots[0]) if slots[0] is not None else None
            if mat is not None:
                if cutout(mat):
                    m.CreateDoubleSidedAttr(True)
                UsdShade.MaterialBindingAPI.Apply(m.GetPrim()).Bind(mat)
            return
        for i, bm in zip(used, slots):
            if bm is None:
                continue
            mat = material_fn(bm)
            if mat is None:
                continue
            if cutout(mat):
                m.CreateDoubleSidedAttr(True)
            sub = self.UsdGeom.Subset.CreateGeomSubset(m, _usd_ident(bm.name), self.UsdGeom.Tokens.face,
                                                       Vt.IntArray.FromNumpy(np.flatnonzero(mi == i).astype(np.int32)),
                                                       "materialBind")
            UsdShade.MaterialBindingAPI.Apply(sub.GetPrim()).Bind(mat)

    # -- materials ------------------------------------------------------------------------------------------------------
    def preview_material(self, bm):
        """UsdShade.Material with a UsdPreviewSurface for a Blender material (cached by name)."""
        from pxr import UsdShade, Sdf, Gf
        if bm.name in self.materials:
            return self.materials[bm.name]
        path = self.unique("/Stage/Materials", bm.name)
        mat = UsdShade.Material.Define(self.stage, path)
        ps = UsdShade.Shader.Define(self.stage, f"{path}/PreviewSurface")
        ps.CreateIdAttr("UsdPreviewSurface")
        ps.CreateInput("metallic", Sdf.ValueTypeNames.Float).Set(0.0)
        bsdf = next((n for n in bm.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None) if bm.node_tree else None
        rough = float(bsdf.inputs["Roughness"].default_value) if bsdf else 0.9
        ps.CreateInput("roughness", Sdf.ValueTypeNames.Float).Set(rough)
        if bm.get("dr2_ior") is not None:
            ps.CreateInput("ior", Sdf.ValueTypeNames.Float).Set(float(bm["dr2_ior"]))
        base = tuple(bsdf.inputs["Base Color"].default_value)[:3] if bsdf else (0.5, 0.5, 0.5)
        tex = _usd_fallback_texture(bm, bsdf)
        rel = self.texture(tex["image"]) if tex else None
        if rel:
            reader = UsdShade.Shader.Define(self.stage, f"{path}/UV")
            reader.CreateIdAttr("UsdPrimvarReader_float2")
            reader.CreateInput("varname", Sdf.ValueTypeNames.String).Set(tex["primvar"])
            st = reader.CreateOutput("result", Sdf.ValueTypeNames.Float2)
            if tex.get("scale") or tex.get("offset"):
                tr = UsdShade.Shader.Define(self.stage, f"{path}/UVTransform")
                tr.CreateIdAttr("UsdTransform2d")
                tr.CreateInput("in", Sdf.ValueTypeNames.Float2).ConnectToSource(st)
                tr.CreateInput("scale", Sdf.ValueTypeNames.Float2).Set(Gf.Vec2f(*(tex.get("scale") or (1, 1))))
                tr.CreateInput("translation", Sdf.ValueTypeNames.Float2).Set(Gf.Vec2f(*(tex.get("offset") or (0, 0))))
                st = tr.CreateOutput("result", Sdf.ValueTypeNames.Float2)
            t = UsdShade.Shader.Define(self.stage, f"{path}/Texture")
            t.CreateIdAttr("UsdUVTexture")
            t.CreateInput("file", Sdf.ValueTypeNames.Asset).Set(rel)
            t.CreateInput("st", Sdf.ValueTypeNames.Float2).ConnectToSource(st)
            wrap = "clamp" if tex.get("clamp") else "repeat"
            t.CreateInput("wrapS", Sdf.ValueTypeNames.Token).Set(wrap)
            t.CreateInput("wrapT", Sdf.ValueTypeNames.Token).Set(wrap)
            t.CreateInput("sourceColorSpace", Sdf.ValueTypeNames.Token).Set(
                "raw" if tex["image"].colorspace_settings.name in ("Non-Color", "Raw") else "sRGB")
            if tex.get("black"):
                ps.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).Set(Gf.Vec3f(0, 0, 0))
            else:
                rgb = t.CreateOutput("rgb", Sdf.ValueTypeNames.Float3)
                ps.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).ConnectToSource(rgb)
            if tex.get("opacity") in ("invert", "invert_a"):
                t.CreateInput("scale", Sdf.ValueTypeNames.Float4).Set(Gf.Vec4f(-1, -1, -1, -1))
                t.CreateInput("bias", Sdf.ValueTypeNames.Float4).Set(Gf.Vec4f(1, 1, 1, 1))
                ps.CreateInput("opacity", Sdf.ValueTypeNames.Float).ConnectToSource(
                    t.CreateOutput("a" if tex["opacity"] == "invert_a" else "r", Sdf.ValueTypeNames.Float))
            elif tex.get("opacity") == "r":
                ps.CreateInput("opacity", Sdf.ValueTypeNames.Float).ConnectToSource(t.CreateOutput("r", Sdf.ValueTypeNames.Float))
            elif tex.get("opacity"):
                a = t.CreateOutput("a", Sdf.ValueTypeNames.Float)
                ps.CreateInput("opacity", Sdf.ValueTypeNames.Float).ConnectToSource(a)
                if tex["opacity"] == "cutout":
                    ps.CreateInput("opacityThreshold", Sdf.ValueTypeNames.Float).Set(float(bm.get("dr2_alpha_threshold", 0.5)))
            if tex.get("rough_alpha"):
                # the fallback shows the ground's first layer: its roughness is that layer's alpha, as its colour is its colour
                ps.CreateInput("roughness", Sdf.ValueTypeNames.Float).ConnectToSource(t.CreateOutput("a", Sdf.ValueTypeNames.Float))
            self.extra_maps(bm, path, ps, st, wrap)
        else:
            ps.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).Set(Gf.Vec3f(*base))
            if tex and tex.get("constant_opacity") is not None:
                ps.CreateInput("opacity", Sdf.ValueTypeNames.Float).Set(float(tex["constant_opacity"]))
                if tex["constant_opacity"] == 0:
                    ps.CreateInput("opacityThreshold", Sdf.ValueTypeNames.Float).Set(0.5)
        mat.CreateSurfaceOutput().ConnectToSource(ps.ConnectableAPI(), "surface")
        mat.GetPrim().SetCustomDataByKey("dr2:blender_material", bm.name)
        if bm.get("dr2_shader"):
            mat.GetPrim().SetCustomDataByKey("dr2:shader", str(bm["dr2_shader"]))
        if bm.get("dr2_shader_group"):
            # the proposal's spelling: x_<engine>.shader names the source shader (a nested customData path)
            mat.GetPrim().SetCustomDataByKey("x_dr2:shader", str(bm["dr2_shader_group"]))
        for prop, key in (("dr2_shader_group", "dr2:shader_group"), ("dr2_constants", "dr2:constants"),
                          ("dr2_textures", "dr2:textures"), ("dr2_alpha_threshold", "dr2:alpha_threshold"),
                          ("dr2_alpha_rule", "dr2:alpha_rule"), ("dr2_alpha_discard_below", "dr2:alpha_discard_below"),
                          ("dr2_rough_source", "dr2:roughness_source"), ("dr2_detail_scale", "dr2:detail_uv_scale")):
            if bm.get(prop) not in (None, ""):
                mat.GetPrim().SetCustomDataByKey(key, bm[prop] if not isinstance(bm[prop], float) else float(bm[prop]))
        self.materials[bm.name] = mat
        self.counts["materials"] += 1
        return mat

    def extra_maps(self, bm, path, ps, st, wrap):
        """The maps _object_maps put on a material (nodes labelled dr2_normal / dr2_pbr / dr2_occlusion /
        dr2_emissive), on the UsdPreviewSurface ps, sampled on the base texture's UV output st."""
        from pxr import UsdShade, Sdf, Gf
        if bm.node_tree is None:
            return
        nodes = {n.label: n for n in bm.node_tree.nodes if n.type == "TEX_IMAGE" and n.image is not None
                 and n.label in ("dr2_normal", "dr2_pbr", "dr2_occlusion", "dr2_emissive")}
        for label, n in sorted(nodes.items()):
            kind = label[4:]
            rel = self.texture(n.image, flip_green=(kind == "normal" and DR2_NORMAL_GREEN_DOWN))
            if not rel:
                continue
            t = UsdShade.Shader.Define(self.stage, f"{path}/{kind.capitalize()}Texture")
            t.CreateIdAttr("UsdUVTexture")
            t.CreateInput("file", Sdf.ValueTypeNames.Asset).Set(rel)
            primvar, own_wrap, source = _map_primvar(n), wrap, st
            if primvar:
                reader = UsdShade.Shader.Define(self.stage, f"{path}/{kind.capitalize()}UV")
                reader.CreateIdAttr("UsdPrimvarReader_float2")
                reader.CreateInput("varname", Sdf.ValueTypeNames.String).Set(primvar)
                source, own_wrap = reader.CreateOutput("result", Sdf.ValueTypeNames.Float2), "repeat"
            t.CreateInput("st", Sdf.ValueTypeNames.Float2).ConnectToSource(source)
            t.CreateInput("wrapS", Sdf.ValueTypeNames.Token).Set(own_wrap)
            t.CreateInput("wrapT", Sdf.ValueTypeNames.Token).Set(own_wrap)
            t.CreateInput("sourceColorSpace", Sdf.ValueTypeNames.Token).Set("sRGB" if kind == "emissive" else "raw")
            if kind == "normal":
                # tangent space, -1..1, the standard (2, 2, 2, 1) / (-1, -1, -1, 0). DR2's green points down (DirectX),
                # UsdPreviewSurface's up: the file written above already has its green inverted
                t.CreateInput("scale", Sdf.ValueTypeNames.Float4).Set(Gf.Vec4f(2, 2, 2, 1))
                t.CreateInput("bias", Sdf.ValueTypeNames.Float4).Set(Gf.Vec4f(-1, -1, -1, 0))
                ps.CreateInput("normal", Sdf.ValueTypeNames.Normal3f).ConnectToSource(t.CreateOutput("rgb", Sdf.ValueTypeNames.Float3))
            elif kind == "pbr":
                ps.CreateInput("roughness", Sdf.ValueTypeNames.Float).ConnectToSource(t.CreateOutput("g", Sdf.ValueTypeNames.Float))
                ps.CreateInput("metallic", Sdf.ValueTypeNames.Float).ConnectToSource(t.CreateOutput("b", Sdf.ValueTypeNames.Float))
            elif kind == "occlusion":
                ps.CreateInput("occlusion", Sdf.ValueTypeNames.Float).ConnectToSource(t.CreateOutput("r", Sdf.ValueTypeNames.Float))
            else:
                ps.CreateInput("emissiveColor", Sdf.ValueTypeNames.Color3f).ConnectToSource(t.CreateOutput("rgb", Sdf.ValueTypeNames.Float3))
        if nodes:
            self.counts["pbr_maps"] = self.counts.get("pbr_maps", 0) + len(nodes)

    def save(self):
        self.stage.GetRootLayer().Save()


def _dr2_facing_cards():
    """Far-card meshes whose vertices are all at one point: DR2 opens them facing the camera, by each corner's offset in the
    second UV set. Their names, sorted."""
    out = []
    for me in bpy.data.meshes:
        mats = [m for m in me.materials if m]
        if (len(me.polygons) and mats and all(_dr2_group_key(m.get("dr2_shader_group", "")) == "foliage_billboard" for m in mats)
                and all(max(v.co[k] for v in me.vertices) - min(v.co[k] for v in me.vertices) < 0.01 for k in range(3))):
            out.append(me.name)
    return sorted(out)


def _stj_card_and_sponsor_lost(ir_dir):
    """What the STJ says about the distant-tree cards and the sponsor textures, when the stage has them."""
    out = []
    mj = os.path.join(ir_dir or "", "render", "objects.materials.json")
    if os.path.isfile(mj) and any(_dr2_group_key(m.get("shader_group", "")) == "foliage_billboard"
                                  for m in json.load(open(mj, encoding="utf-8"))):
        out.append("distant-tree cards (foliage_billboard.fx): each is the card as DR2's mesh library stores it, showing the one "
                   "atlas view its UVs give. STJ has no field to choose a view by the viewing angle, so DR2's other views are "
                   "only in the texture; which DR2 shader draws these cards is not verified (cut at 0.5: assumption approved "
                   "2026-12-01); their *_lod_tn normal map is not connected")
        facing = _dr2_facing_cards()
        if facing:
            out.append(f"camera-facing far cards ({len(facing)} level meshes: {', '.join(facing)}): DR2 stores their 4 vertices "
                       "at the card's centre and opens them toward the camera when drawing; STJ cannot say that, so they have no "
                       "size here and are not seen at their distance. Kept as stored (user's decision 2026-12-01): each corner's "
                       "offset in metres is in the USD primvar st1 as (x, 1 - y), x to the right and y upward")
    detailed = [m for m in bpy.data.materials if m.get("dr2_detail_scale") is not None and m.users]
    if detailed:
        out.append(f"detail maps of {len(detailed)} object_normdetail materials: DR2 multiplies its two global detail scales "
                   "(set at run time, not found) into each material's detailUVScale; both are taken as 1 (assumption approved "
                   "2026-12-03). The colour and normal combination is in the materials' MaterialX networks and the .blend; the "
                   "UsdPreviewSurface fallback shows the base maps without detail (scale in dr2:detail_uv_scale, texture names "
                   "in dr2:textures)")
    mapped = [m for m in bpy.data.materials if m.get("dr2_colourmap") and m.users]
    if mapped:
        out.append(f"colour maps of {len(mapped)} ground materials: the materials' MaterialX networks and the .blend use DR2's "
                   "formula (albedo x (sRGB-decoded map x scale + min) x 4.594793 x 0.96; scale 1 and min 0 where the track stores "
                   "none: assumption approved 2026-12-04). STJ's grey_centred macro (2 x stored value) cannot say it and is an "
                   "approximation; the exact decode is in the macro's x_dr2")
    vista = [m for m in bpy.data.materials if m.get("dr2_vista_normals") and m.users]
    if vista:
        out.append(f"distant-terrain shader on {len(vista)} materials: the 3-layer colour blend, the world-space large normal and "
                   "the three detail normals are in the materials' MaterialX networks and the .blend; the UsdPreviewSurface "
                   "fallback shows layer 1's colour only. Its lightmap term (TAmbientOcclusion) and wetness are not carried")
    scrolled = [m for m in bpy.data.materials if m.users and _dr2_group_key(m.get("dr2_shader_group", "")) == "object_animemis"]
    if scrolled:
        out.append(f"animated emissive of {len(scrolled)} object_animemis materials: DR2 scrolls it in time on ST1; shown still, "
                   "on ST1 without the scroll")
    flags = [m for m in bpy.data.materials if m.users and m.get("dr2_normal_not_connected")]
    if flags:
        out.append(f"ripple normal of {len(flags)} flag materials (object_teardrop_flag_norm): DR2 animates its coordinates; "
                   "not connected")
    zero = list(bpy.context.scene.get("dr2_zero_normals") or [0, 0])
    if zero[1]:
        out.append(f"normals: DR2 stores a zero normal on {zero[1]} vertices of {zero[0]} meshes (mostly contact-shadow patches); "
                   "those carry the normal computed from the geometry (user's decision 2026-12-03), every other vertex DR2's")
    sp = os.path.join(ir_dir or "", "textures", "sponsor_fallback.json")
    if os.path.isfile(sp):
        d = json.load(open(sp, encoding="utf-8"))
        if d.get("references"):
            out.append(f"sponsor banners, flags and drapes show DR2's fallback textures ({d['source']}; "
                       f"{len(d['references'])} references): which sponsor pack DR2 puts there in an event is not decoded")
    return out


def _map_primvar(node):
    """The primvar a DR2 extra map reads when it is not the base texture's UV (its UV Map node), else None."""
    return next((_usd_uv_name(l.from_node.uv_map) for l in node.inputs["Vector"].links if l.from_node.type == "UVMAP"), None)


def _usd_fallback_texture(bm, bsdf):
    """What a UsdPreviewSurface shows for a Blender material: {image, primvar, scale, offset, opacity, clamp} or None.
    DR2 ground shaders: their baked image if the scene has one (dr2_baked), else the first detail layer (2-layer
    shaders, with its UV scale) or the colour map (terrain_array)."""
    if bm.node_tree is None:
        return None
    if bm.get("dr2_hidden"):
        return {"image": None, "constant_opacity": 0.0}
    nodes = bm.node_tree.nodes
    baked = bpy.data.images.get(bm.get("dr2_baked", ""))
    if baked is not None:
        return {"image": baked, "primvar": _usd_uv_name(bm.get("dr2_baked_uv", "UVMap")), "clamp": True}
    group = next((n for n in nodes if n.type == "GROUP" and n.node_tree and n.node_tree.name.startswith(("DR2 terrain", "DR2 rockbank", "DR2 vista"))), None)
    if group is not None:
        imgs = [n for n in group.node_tree.nodes if n.type == "TEX_IMAGE" and n.image is not None]
        if not imgs:
            return None
        first = imgs[0]
        # 2-layer: the first texture node is layer 1, fed by ST0.xy * scale (UVMap = ST0.xy with v flipped)
        sc = _uv_scale_of(first)
        if sc is None and first.inputs["Vector"].links:
            # rockbank group: the layer's UV is UVMap * (sx, sy) + (ox, oy) (a vector multiply-add on the UV map)
            ma = first.inputs["Vector"].links[0].from_node
            if ma.type == "VECT_MATH" and ma.operation == "MULTIPLY_ADD":
                sc = (ma.inputs[1].default_value[0], ma.inputs[1].default_value[1],
                      ma.inputs[2].default_value[0], ma.inputs[2].default_value[1])
        # 2-layer, rockbank and vista groups sample layer 1 first: its alpha is DR2's roughness for it
        layered_alpha = bm.get("dr2_rough_source") == "TDiffuseSpecMap alpha"
        if sc is not None:
            primvar, sc = (sc[0], sc[1:]) if isinstance(sc[0], str) else ("st", sc)
            return {"image": first.image, "primvar": primvar, "scale": (sc[0], sc[1]), "offset": (sc[2], sc[3]),
                    "rough_alpha": layered_alpha}
        cm = bpy.data.images.get(bm.get("dr2_colourmap", ""))
        if cm is not None:
            return {"image": cm, "primvar": "st", "clamp": True}
        return {"image": first.image, "primvar": "st", "rough_alpha": layered_alpha}
    if bsdf is None:
        return None
    alpha = bsdf.inputs["Alpha"]
    img_node = _upstream_image(bsdf.inputs["Base Color"])
    if img_node is None:
        alpha_img = _upstream_image(alpha)
        if alpha_img is not None:
            # contact shadows (_contact_shadow): black; opacity from the channel _contact_shadow_channel picked
            mode = {"color": "r", "color-inverted": "invert", "alpha": "blend", "alpha-inverted": "invert_a"}.get(
                str(bm.get("dr2_contact_channel", "color-inverted")), "invert")
            return {"image": alpha_img.image, "primvar": "st", "opacity": mode, "clamp": True, "black": True}
        if alpha.default_value < 1 and not alpha.is_linked:
            return {"image": None, "constant_opacity": alpha.default_value}
        return None
    uv = next((l.from_node.uv_map for l in img_node.inputs["Vector"].links if l.from_node.type == "UVMAP"), "UVMap")
    opacity = None
    if bsdf.inputs["Alpha"].is_linked:
        opacity = "blend" if getattr(bm, "surface_render_method", "") == "BLENDED" else "cutout"
    return {"image": img_node.image, "primvar": _usd_uv_name(uv), "opacity": opacity,
            "clamp": img_node.extension in ("EXTEND", "CLIP")}


def _upstream_image(sock):
    seen, stack = set(), [l.from_node for l in sock.links]
    while stack:
        n = stack.pop(0)
        if n.name in seen:
            continue
        seen.add(n.name)
        if n.type == "TEX_IMAGE" and n.image is not None:
            return n
        for i in n.inputs:
            stack.extend(l.from_node for l in i.links)
    return None


def _uv_scale_of(tex_node):
    """(primvar, ku, kv, cu, cv) of a 2-layer DR2 group texture (built by _dr2_blend_group), in UsdTransform2d terms on
    "st" (v already flipped there) or on DR2_WorldUV (metres); None for other textures."""
    links = tex_node.inputs["Vector"].links
    if not links or links[0].from_node.type != "COMBXYZ":
        return None
    comb = links[0].from_node
    try:
        mx, my = comb.inputs[0].links[0].from_node, comb.inputs[1].links[0].from_node
        src = mx.inputs[0].links[0].from_node.inputs[0].links[0].from_node.attribute_name
        ku, cu = mx.inputs[1].default_value, mx.inputs[2].default_value
        kv, cv = my.inputs[1].default_value, my.inputs[2].default_value
    except (IndexError, AttributeError):
        return None
    if src == "DR2_WorldUV":
        return (src, ku, kv, cu, cv)
    return ("st", ku, -kv, cu, cv + kv)             # the node reads ST0.y = 1 - v_st


def _usd_grass_patches(w, ir_dir, log):
    """DR2's grass areas for STJ's scatter rules: grass.grs's triangles (ground_cover/patches.bin: float32 x, y, z per vertex in
    DR2 world, then int32 a, b, c, type per triangle) as one USD mesh /Stage/GroundCover/Patches (purpose guide, vertices not
    shared) with one per-vertex density primvar per grass type, stj_density_tNN (1 on that type's triangles, else 0).
    Returns {type index: primvar name}."""
    from pxr import UsdGeom, Vt, Sdf
    try:
        st = json.load(open(os.path.join(ir_dir, "stage.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    info = ((st.get("ground_cover") or {}).get("patches")) or {}
    path = os.path.join(ir_dir, info.get("file") or "ground_cover/patches.bin")
    if not info or not os.path.isfile(path):
        return {}
    nv, nt = int(info["vertices"]), int(info["triangles"])
    raw = np.fromfile(path, dtype=np.uint8)
    if len(raw) != nv * 12 + nt * 16 or not nt:
        log.warn(f"grass patches: {path} is {len(raw)} bytes, expected {nv * 12 + nt * 16}; no scatter rules")
        return {}
    vert = np.frombuffer(raw[:nv * 12], "<f4").reshape(nv, 3)
    tri = np.frombuffer(raw[nv * 12:], "<i4").reshape(nt, 4)
    pts = vert[tri[:, :3].ravel()]
    pts = np.ascontiguousarray(np.stack([pts[:, 0], -pts[:, 2], pts[:, 1]], axis=1), np.float32)      # DR2 -> Blender / USD
    UsdGeom.Scope.Define(w.stage, "/Stage/GroundCover")
    m = UsdGeom.Mesh.Define(w.stage, w.unique("/Stage/GroundCover", "Patches"))
    m.CreatePointsAttr(Vt.Vec3fArray.FromNumpy(pts))
    m.CreateFaceVertexCountsAttr(Vt.IntArray.FromNumpy(np.full(nt, 3, np.int32)))
    m.CreateFaceVertexIndicesAttr(Vt.IntArray.FromNumpy(np.arange(nt * 3, dtype=np.int32)))
    m.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
    m.CreateExtentAttr(Vt.Vec3fArray([tuple(map(float, pts.min(0))), tuple(map(float, pts.max(0)))]))
    m.CreatePurposeAttr(UsdGeom.Tokens.guide)
    pv = UsdGeom.PrimvarsAPI(m)
    attrs = {}
    for t in np.unique(tri[:, 3]):
        if t < 0:
            continue
        name = f"stj_density_t{int(t):02d}"
        dens = np.repeat((tri[:, 3] == t).astype(np.float32), 3)
        pv.CreatePrimvar(name, Sdf.ValueTypeNames.FloatArray, UsdGeom.Tokens.vertex).Set(Vt.FloatArray.FromNumpy(dens))
        attrs[int(t)] = name
    log.info(f"USD grass patches: {nt} triangles of {len(attrs)} types -> /Stage/GroundCover/Patches")
    return attrs


def _usd_display_opacity(m, me):
    """USD's own per-vertex opacity primvar `displayOpacity` from the vertex colour's alpha (DR2's decal_ao_vc draws opacity =
    texture alpha x vertex alpha). The MaterialX network multiplies it in; UsdPreviewSurface readers keep the texture alpha.
    Returns True when written."""
    from pxr import UsdGeom, Vt, Sdf
    ca = me.color_attributes.get("Color") or (me.color_attributes[0] if len(me.color_attributes) else None)
    if ca is None or ca.domain not in ("POINT", "CORNER"):
        return False
    rgba = np.empty(len(ca.data) * 4, np.float32)
    ca.data.foreach_get("color", rgba)
    alpha = np.ascontiguousarray(rgba.reshape(-1, 4)[:, 3])
    interp = UsdGeom.Tokens.vertex if ca.domain == "POINT" else UsdGeom.Tokens.faceVarying
    UsdGeom.PrimvarsAPI(m).CreatePrimvar("displayOpacity", Sdf.ValueTypeNames.FloatArray, interp).Set(Vt.FloatArray.FromNumpy(alpha))
    return True


def export_usd(context, out_root, log, texture_format="png", mtlx=True, bake=None, path=None, info=None):
    """Writes <out_root>/<stage>/<stage>.usdc (or path); returns its path. info (a dict) receives what export_stj needs
    to describe the geometry: terrain meshes, materials, collision subsets and object prototypes with their prim paths."""
    from pxr import UsdGeom, UsdShade, UsdPhysics, Sdf, Gf, Vt
    scene = context.scene
    s = scene.dr2_stage
    sid = s.stage_id or bpy.path.basename(bpy.data.filepath).rsplit(".", 1)[0] or "stage"
    if path is None:
        out_dir = os.path.join(bpy.path.abspath(out_root), sid)
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, sid + ".usdc")
    info = info if info is not None else {}
    info.update(terrain=[], collision=[], prototypes=[], writer=None, grass_attrs={})
    log.info(f"USD export of '{s.stage_name or sid}' -> {path} (textures {texture_format.upper()}, MaterialX {'on' if mtlx else 'off'})")
    w = _UsdWriter(path, log, texture_format)
    root = w.stage.GetPrimAtPath("/Stage")
    for k, v in (("dr2:stage_id", s.stage_id), ("dr2:name", s.stage_name), ("dr2:location", s.location_name),
                 ("dr2:length_km", round(s.length_km, 3)), ("dr2:source", "DiRT Rally 2.0 (Codemasters), via dr2-extract"),
                 ("dr2:exporter", f"Dirt2 Stage Importer {'.'.join(map(str, bl_info['version']))}"),
                 ("dr2:licence", "Converted from a commercial game for personal use: not redistributable"
                  if STJ_MARK_NOT_REDISTRIBUTABLE else "Converted from the user's own DiRT Rally 2.0 install, for testing")):
        root.SetCustomDataByKey(k, v)
    log.mark("usd: evaluating the scene")          # 46 000 objects and 50 000 grass clumps take a while
    dg = context.evaluated_depsgraph_get()
    log.mark("usd: setup")
    if bake:
        bake(context, log)
    mtlx_fn = (lambda bm: _usd_mtlx(w, bm)) if mtlx else (lambda bm: None)

    def material_fn(bm):
        mat = w.preview_material(bm)
        mtlx_fn(bm)
        return mat

    def write_collection(cname, parent, purpose=None):
        col = bpy.data.collections.get(cname) if cname else None
        if col is None:
            return 0
        UsdGeom.Scope.Define(w.stage, parent)
        n = 0
        # snapshot: the lazy all_objects iterator crashed Blender 5.2.2 (access violation) once the loop had
        # evaluated meshes and created materials
        for o in list(col.all_objects):
            if o.type != "MESH" or o.hide_render:
                continue
            ev = o.evaluated_get(dg)
            me = ev.to_mesh()
            try:
                m = w.mesh(w.unique(parent, o.name), me, o.matrix_world, purpose)
                w.bind_materials(m, me, material_fn)
                if parent == "/Stage/RoadDecals":
                    _usd_display_opacity(m, me)
                if parent == "/Stage/Water":
                    info.setdefault("water", {})[o.name] = str(m.GetPath())
                if parent == "/Stage/Terrain":
                    info["terrain"].append({"prim": str(m.GetPath()), "object": o.name,
                                            "materials": _stj_ground_primvars(w, m, me, log)})
            finally:
                ev.to_mesh_clear()
            n += 1
        log.debug(f"USD {parent}: {n} meshes from {cname}")
        return n

    log.mark("usd: ground")
    write_collection(s.terrain_collection, "/Stage/Terrain")
    nv = write_collection(s.vista_collection, "/Stage/Vista")
    write_collection("DR2_RoadDecals", "/Stage/RoadDecals")
    nw = write_collection("DR2_Water", "/Stage/Water")
    # STJ spec 7.2 background hints as prim attributes (stj:background:*; the nearest ancestor that has one wins): the far scenery
    # is secondary terrain, the water bodies are water; the translator of a game with its own terrain can simplify or drop them
    world_cull = float(scene.get("dr2_world_cull_dist", DR2_LOD_DEFAULTS["world_cull_dist"]))

    def background(path, kind, native_ok, dmin, dmax, note):
        pr = w.stage.GetPrimAtPath(path)
        if not pr:
            return
        pr.CreateAttribute("stj:background:kind", Sdf.ValueTypeNames.String).Set(kind)
        if dmin is not None:
            pr.CreateAttribute("stj:background:min_distance", Sdf.ValueTypeNames.Double).Set(float(dmin))
        if dmax is not None:
            pr.CreateAttribute("stj:background:max_distance", Sdf.ValueTypeNames.Double).Set(float(dmax))
        if native_ok is not None:
            pr.CreateAttribute("stj:background:native_ok", Sdf.ValueTypeNames.Bool).Set(bool(native_ok))
        pr.CreateAttribute("stj:background:note", Sdf.ValueTypeNames.String).Set(note)

    if nv:
        # no min_distance: the vista is the only ground where the detailed tiles end, tens of metres from the road in places
        background("/Stage/Vista", "terrain", None, None, world_cull,
                   "DR2's NONLOD vista: the ground around the detailed terrain tiles, drawn up to world_cull_dist. It is the "
                   "only ground where the tiles end, in places close to the reference line, so it has no min_distance. One mesh "
                   "shared by the locations of a country")
        info.setdefault("background", []).append({"prim": "/Stage/Vista", "kind": "terrain", "max_distance": world_cull,
                                                  "objects": nv})
    if nw:
        background("/Stage/Water", "water", None, None, None, "water bodies exported as meshes (DR2 lakes, ponds and rivers)")
        info.setdefault("background", []).append({"prim": "/Stage/Water", "kind": "water", "objects": nw})

    # physics ground: guide purpose (not rendered), UsdPhysics collision, a physics material per DR2 surface code
    log.mark("usd: collision")
    col = bpy.data.collections.get(s.collision_collection)
    if col is not None:
        UsdGeom.Scope.Define(w.stage, "/Stage/Physics")
        UsdGeom.Scope.Define(w.stage, "/Stage/Physics/Collision")
        phys = {}

        def phys_material(bm):
            if bm.name not in phys:
                p = w.unique("/Stage/Physics/Materials", bm.name)
                pm = UsdShade.Material.Define(w.stage, p)
                UsdPhysics.MaterialAPI.Apply(pm.GetPrim())
                pm.GetPrim().SetCustomDataByKey("dr2:surface_code", re.sub(r"\.\d{3}$", "", bm.name))
                pm.GetPrim().SetCustomDataByKey("dr2:surface", str(bm.get("dr2_surface", "")))
                phys[bm.name] = pm
            return phys[bm.name]

        for o in list(col.all_objects):
            if o.type != "MESH":
                continue
            ev = o.evaluated_get(dg)
            me = ev.to_mesh()
            try:
                m = w.mesh(w.unique("/Stage/Physics/Collision", o.name), me, o.matrix_world, UsdGeom.Tokens.guide)
                UsdPhysics.CollisionAPI.Apply(m.GetPrim())
                UsdPhysics.MeshCollisionAPI.Apply(m.GetPrim()).CreateApproximationAttr(UsdPhysics.Tokens.none)
                mi = np.zeros(len(me.polygons), np.int32)
                if len(me.polygons):
                    me.polygons.foreach_get("material_index", mi)
                for i in np.unique(mi):
                    bm = me.materials[i] if i < len(me.materials) else None
                    if bm is None:
                        continue
                    # an all-purpose binding: UsdPhysics falls back to it, and STJ bindings read it
                    sub = UsdGeom.Subset.CreateGeomSubset(m, _usd_ident(bm.name), UsdGeom.Tokens.face,
                                                          Vt.IntArray.FromNumpy(np.flatnonzero(mi == i).astype(np.int32)),
                                                          "materialBind")
                    pm = phys_material(bm)
                    UsdShade.MaterialBindingAPI.Apply(sub.GetPrim()).Bind(pm)
                    info["collision"].append({"code": re.sub(r"\.\d{3}$", "", bm.name), "subset": str(sub.GetPath()),
                                              "material": pm.GetPrim().GetName(), "surface": str(bm.get("dr2_surface", "")),
                                              "faces": int((mi == i).sum())})
            finally:
                ev.to_mesh_clear()
        log.debug(f"USD physics: {len(phys)} surface materials")

    # objects: one PointInstancer per shared mesh (prototype), its placements as instances
    log.mark("usd: objects")
    ocol = bpy.data.collections.get(s.objects_collection)
    if ocol is not None:
        objs = [o for o in ocol.all_objects if o.type == "MESH" and not o.hide_render]
        if objs:
            UsdGeom.Scope.Define(w.stage, "/Stage/Objects")
            groups = {}
            # user decision H4 2026-11-27: every placement is written with its full mesh; the levels are only the prototype's
            # lods. (In the .blend the level of each placement follows its distance to the road: a viewing aid.)
            for o in objs:
                groups.setdefault(str(o.get("dr2_lod_base") or o.data.name), []).append(o)
            # every level of detail of a template with placements gets its prototype, with no instances when none is that far (the
            # STJ lists them all as the prototype's lods)
            lod_ref = {}
            for key_, grp_ in groups.items():
                lod_ref.setdefault(grp_[0].get("dr2_lod_base") or key_, grp_[0])
            for me_ in bpy.data.meshes:
                if me_.get("dr2_lod_of") in lod_ref and me_.name not in groups:
                    groups[me_.name] = []
            for key, group in groups.items():
                ipath = w.unique("/Stage/Objects", key)
                inst = UsdGeom.PointInstancer.Define(w.stage, ipath)
                pp = f"{ipath}/Prototype"
                ref_o = group[0] if group else lod_ref[bpy.data.meshes[key]["dr2_lod_of"]]
                full = bool(group) and bool(ref_o.get("dr2_lod_base"))       # the full mesh, whatever level the .blend shows
                ev = ref_o.evaluated_get(dg) if group and not full else None
                me = ev.to_mesh() if ev is not None else bpy.data.meshes[key]
                try:
                    m = w.mesh(pp, me)
                    w.bind_materials(m, me, material_fn)
                    lo = np.array(m.GetExtentAttr().Get()[0]) if m.GetExtentAttr().Get() else np.zeros(3)
                    hi = np.array(m.GetExtentAttr().Get()[1]) if m.GetExtentAttr().Get() else np.zeros(3)
                finally:
                    if ev is not None:
                        ev.to_mesh_clear()
                pos, rot, scl = [], [], []
                for o in group:
                    t, q, sc = o.matrix_world.decompose()
                    pos.append(Gf.Vec3f(*t))
                    rot.append(Gf.Quath(q.w, q.x, q.y, q.z))
                    scl.append(Gf.Vec3f(*sc))
                inst.CreatePrototypesRel().SetTargets([Sdf.Path(pp)])
                inst.CreateProtoIndicesAttr(Vt.IntArray([0] * len(group)))
                inst.CreateIdsAttr(Vt.Int64Array(list(range(len(group)))))
                # DR2's own id of each placement and the file it came from (trees.bin, ornaments.bin, objects.ens)
                inst.GetPrim().CreateAttribute("dr2:names", Sdf.ValueTypeNames.StringArray).Set(Vt.StringArray([o.name for o in group]))
                inst.GetPrim().CreateAttribute("dr2:sources", Sdf.ValueTypeNames.StringArray).Set(
                    Vt.StringArray([str(o.get("dr2_source", "")) for o in group]))
                inst.CreatePositionsAttr(Vt.Vec3fArray(pos))
                inst.CreateOrientationsAttr(Vt.QuathArray(rot))
                inst.CreateOrientationsfAttr(Vt.QuatfArray([Gf.Quatf(float(q.w), float(q.x), float(q.y), float(q.z))
                                                           for q in (o.matrix_world.decompose()[1] for o in group)]))
                inst.CreateScalesAttr(Vt.Vec3fArray(scl))
                lod_mesh = bpy.data.meshes.get(key)
                info["prototypes"].append({"key": key, "instancer": ipath, "prim": pp, "count": len(group),
                                           "collider": str(ref_o.get("dr2_collider", "")),
                                           "shape_class": str(ref_o.get("dr2_shape_class", "")),
                                           "dr2_material": str(ref_o.get("dr2_material", "")),
                                           "breakable": ref_o.get("dr2_breakable"),
                                           "lod_of": (str(lod_mesh["dr2_lod_of"]) if lod_mesh is not None and lod_mesh.get("dr2_lod_of") else None),
                                           "lod_level": (int(lod_mesh["dr2_lod_level"]) if lod_mesh is not None and lod_mesh.get("dr2_lod_level") is not None else 0),
                                           "lod_value": (float(lod_mesh["dr2_lod_value"]) if lod_mesh is not None and lod_mesh.get("dr2_lod_value") is not None else 1.0),
                                           "size": (hi - lo).tolist()})
            w.counts["instances"] = len(objs)
            log.info(f"USD objects: {len(objs)} instances of {len(groups)} prototypes")

    # ground cover: one PointInstancer per grass card, the clumps its DR2_Grass modifier shows as instances
    for go in [o for o in scene.objects if o.get("dr2_ground_cover") and o.type == "MESH" and not o.hide_render]:
        pos, var, head, scl, cards = _grass_points(go)
        if not len(pos) or not cards:
            continue
        log.mark("usd: ground cover")
        if not w.stage.GetPrimAtPath("/Stage/Objects"):
            UsdGeom.Scope.Define(w.stage, "/Stage/Objects")
        total = 0
        for i, card in enumerate(cards):
            sel = np.flatnonzero(var == i)
            if not len(sel) or card.type != "MESH":
                continue
            key = "grass_" + str(card.get("dr2_grass_variant") or card.name)
            ipath = w.unique("/Stage/Objects", key)
            inst = UsdGeom.PointInstancer.Define(w.stage, ipath)
            pp = f"{ipath}/Prototype"
            me = card.data
            m = w.mesh(pp, me)
            w.bind_materials(m, me, material_fn)
            ext = m.GetExtentAttr().Get()
            size = (np.array(ext[1]) - np.array(ext[0])).tolist() if ext else [0, 0, 0]
            h = head[sel] / 2
            inst.CreatePrototypesRel().SetTargets([Sdf.Path(pp)])
            inst.CreateProtoIndicesAttr(Vt.IntArray([0] * len(sel)))
            inst.CreatePositionsAttr(Vt.Vec3fArray([Gf.Vec3f(*map(float, p)) for p in pos[sel]]))
            inst.CreateOrientationsAttr(Vt.QuathArray([Gf.Quath(float(np.cos(a)), 0, 0, float(np.sin(a))) for a in h]))
            inst.CreateOrientationsfAttr(Vt.QuatfArray([Gf.Quatf(float(np.cos(a)), 0, 0, float(np.sin(a))) for a in h]))
            inst.CreateScalesAttr(Vt.Vec3fArray([Gf.Vec3f(float(s), float(s), float(s)) for s in scl[sel]]))
            info["prototypes"].append({"key": key, "instancer": ipath, "prim": pp, "count": int(len(sel)), "collider": "none",
                                       "shape_class": "", "dr2_material": "", "breakable": None, "size": size,
                                       "ground_cover": True})
            total += len(sel)
        w.counts["instances"] += total
        log.info(f"USD ground cover: {total} grass clumps of {len(cards)} cards")

    ir_dir = s.ir_dir or scene.get("dr2_ir_dir", "")
    info["grass_attrs"] = _usd_grass_patches(w, ir_dir, log) if ir_dir and os.path.isdir(ir_dir) else {}

    # route and timing markers (guides)
    route = bpy.data.objects.get(s.route_object)
    if route is not None and route.type == "CURVE" and route.data.splines:
        UsdGeom.Scope.Define(w.stage, "/Stage/Route")
        sp = route.data.splines[0]
        pts = [route.matrix_world @ Vector(p.co[:3]) for p in sp.points] if sp.type == "POLY" else \
              [route.matrix_world @ p.co for p in sp.bezier_points]
        c = UsdGeom.BasisCurves.Define(w.stage, "/Stage/Route/Centreline")
        c.CreateTypeAttr(UsdGeom.Tokens.linear)
        c.CreatePointsAttr(Vt.Vec3fArray([Gf.Vec3f(*p) for p in pts]))
        c.CreateCurveVertexCountsAttr(Vt.IntArray([len(pts)]))
        c.CreateWidthsAttr(Vt.FloatArray([float(route.get("dr2_road_width", s.road_width or 1.0))]))
        c.SetWidthsInterpolation(UsdGeom.Tokens.constant)
        c.CreatePurposeAttr(UsdGeom.Tokens.guide)
        for o in scene.objects:
            if o.type == "EMPTY" and re.match(r"^DR2_(Start|Finish|Split|Stop)", o.name):
                x = UsdGeom.Xform.Define(w.stage, w.unique("/Stage/Route", o.name.replace("DR2_", "")))
                x.AddTranslateOp().Set(Gf.Vec3d(*o.matrix_world.translation))
                x.GetPrim().SetCustomDataByKey("dr2:marker", o.name)
    w.save()
    info["writer"] = w
    log.mark(None)
    log.info(f"USD written: {w.counts['meshes']} meshes, {w.counts['triangles']:,} triangles, {w.counts['instances']} "
             f"object instances, {w.counts['materials']} materials ({w.counts['mtlx']} with MaterialX), "
             f"{w.counts['textures']} textures; {os.path.getsize(path) / 1e6:.1f} MB")
    _usd_check(path, log)
    return path


# ---- STJ export -------------------------------------------------------------------------------------------------------
#
# STJ (Standard Track JSON, v0.1 draft, OpenUSD based): a track is one USD stage; the STJ document (semantics: reference
# line, surfaces, layered ground, timing, pace notes, scenery) lives in the root layer's customLayerData["stj"], and
# geometry only in USD. Written as
#     <out>/<stage>/<stage>.usda              root layer: the STJ document, sublayers the geometry
#     <out>/<stage>/<stage>_geometry.usdc     export_usd's stage (meshes, primvars, materials, instancers, physics)
#     <out>/<stage>/textures/                 PNG (or DDS) textures
# STJ mesh conventions followed (spec §7.7, §8.7): per-face ground layers as three uniform int primvars
# stj_surf_layers_0/1/2, weights as the float2 primvar stj_surf_weights, collision surfaces bound per GeomSubset.

# the published release, github.com/RFloEng/STJ-Standard-Track-Json (layered ground and USD are v0.2 / v0.3 features)
STJ_VERSION = "0.4"
STJ_WRITE_LAYOUTS = False
# Testing phase: the files carry no "redistributable" flag and no do-not-share note (licence stays NOASSERTION, the
# provenance still says the track is converted from DR2). STJ's spec marks a game conversion `redistributable: false`:
# set this to True before any file leaves the owner's machine.
STJ_MARK_NOT_REDISTRIBUTABLE = False
USDZ_TYPES = {".usd", ".usda", ".usdc", ".usdz", ".png", ".jpg", ".jpeg", ".exr", ".avif", ".m4a", ".mp3", ".wav"}

# STJ surface class from the name of DR2's own mechanics class (surface_materials.xml, stage.json surfaces[].dr2.mechanics).
# Reading the name is the converter's assumption (user decision H1 2026-11-27); a name that is not here stays unbound and declared.
STJ_MECHANICS_CLASS = ((r"^ICE", "ice"), (r"^WOODEN", "wood"), (r"^MUD", "mud"), (r"^DIRT", "dirt"), (r"^GRAV", "gravel"),
                       (r"^GRASS", "grass"), (r"^TARMAC", "asphalt"), (r"^CONCRETE", "concrete"), (r"^COBBLES", "cobblestone"),
                       (r"^SNOW", "snow"), (r"^ROCK", "rock"), (r"^METAL", "metal"), (r"^WALL$", "wall"),
                       (r"^WODS$", "wood"),           # approved 2026-11-30 (tarp; podium, from DR2's wood audio and particle)
                       (r"^CATTLEGRID$", "metal"),    # approved 2026-11-30 (cattle grid, from DR2's METAL particle)
                       (r"^DEFAULT$", "other"),
                       # the mechanics names of DR2's object collision codes, approved one by one 2026-12-01
                       (r"^TREE$", "wood"), (r"^LOGS$", "wood"), (r"^VEGS$", "other"), (r"^WODH$", "wood"),
                       (r"^METS$", "metal"), (r"^METH$", "metal"), (r"^PLAH$", "other"), (r"^SPWN$", "other"),
                       (r"^VEGM$", "other"))           # approved 2026-12-14 (Finland)
# Real-world position of each DR2 location (WGS 84, 4 decimals). Source: the Google My Maps "Dirt Rally 2.0 Real Life locations"
# (compiled by Nizcik, https://www.google.com/maps/d/viewer?mid=1R7NXxYh7wEQGL4DZzWZdCmnoyHyKcoz8): for rally locations the centre of
# the real roads mapped for the location's stages, for rallycross / DirtFish the venue. Keyed by location id (spain_rally_01 ...).
# Documented in the STJ as an approximation (environment.x_dr2.geo_reference_note); the game has no georeference.
STAGE_GEO = {"spain_rally_01": {"lat": 41.1824, "lon": 0.7256, "tz": "Europe/Madrid", "place": "Ribadelles, Spain"},
             "spain_rally_02": {"lat": 41.2164, "lon": 0.6999, "tz": "Europe/Madrid", "place": "Ribadelles, Spain"},
             "finland_rally_01": {"lat": 61.7529, "lon": 24.9898, "tz": "Europe/Helsinki", "place": "Jämsä, Finland"},
             "finland_rally_02": {"lat": 61.7950, "lon": 25.1054, "tz": "Europe/Helsinki", "place": "Jämsä, Finland"},
             "wales_rally_01": {"lat": 52.4559, "lon": -3.7005, "tz": "Europe/London", "place": "Powys, Wales"},
             "wales_rally_02": {"lat": 52.4638, "lon": -3.6884, "tz": "Europe/London", "place": "Powys, Wales"},
             "sweden_rally_01": {"lat": 60.0343, "lon": 13.3227, "tz": "Europe/Stockholm", "place": "Värmland, Sweden"},
             "sweden_rally_02": {"lat": 60.0459, "lon": 13.2781, "tz": "Europe/Stockholm", "place": "Värmland, Sweden"},
             "germany_rally_01": {"lat": 49.6614, "lon": 7.3310, "tz": "Europe/Berlin", "place": "Baumholder, Germany"},
             "germany_rally_02": {"lat": 49.6457, "lon": 7.3228, "tz": "Europe/Berlin", "place": "Baumholder, Germany"},
             "france_rally_01": {"lat": 43.9829, "lon": 7.3656, "tz": "Europe/Paris", "place": "Monte Carlo (Col de Turini), France / Monaco"},
             "france_rally_02": {"lat": 43.9682, "lon": 7.4091, "tz": "Europe/Paris", "place": "Monte Carlo (Col de Turini), France / Monaco"},
             "greece_rally_01": {"lat": 37.7701, "lon": 22.5615, "tz": "Europe/Athens", "place": "Argolis, Greece"},
             "greece_rally_02": {"lat": 37.7854, "lon": 22.5169, "tz": "Europe/Athens", "place": "Argolis, Greece"},
             "poland_rally_01": {"lat": 53.8488, "lon": 21.4367, "tz": "Europe/Warsaw", "place": "Łęczna county, Poland (as labelled by the map)"},
             "poland_rally_02": {"lat": 53.9700, "lon": 22.1931, "tz": "Europe/Warsaw", "place": "Łęczna county, Poland (as labelled by the map)"},
             "usa_rally_01": {"lat": 47.5904, "lon": -121.7265, "tz": "America/Los_Angeles", "place": "Snoqualmie area, Washington, USA (the game labels it New England)"},
             "usa_rally_02": {"lat": 47.6131, "lon": -121.7273, "tz": "America/Los_Angeles", "place": "Snoqualmie area, Washington, USA (the game labels it New England)"},
             "argentina_rally_01": {"lat": -31.5945, "lon": -64.7342, "tz": "America/Argentina/Cordoba", "place": "Córdoba province, Argentina (the map labels it Catamarca)"},
             "argentina_rally_02": {"lat": -31.5680, "lon": -64.7078, "tz": "America/Argentina/Cordoba", "place": "Córdoba province, Argentina (the map labels it Catamarca)"},
             "new_zealand_rally_01": {"lat": -37.8577, "lon": 174.7714, "tz": "Pacific/Auckland", "place": "north island, New Zealand (the map labels it Hawkes Bay)"},
             "new_zealand_rally_02": {"lat": -37.9032, "lon": 174.8113, "tz": "Pacific/Auckland", "place": "north island, New Zealand (the map labels it Hawkes Bay)"},
             "australia_rally_01": {"lat": -30.7037, "lon": 152.8186, "tz": "Australia/Sydney", "place": "New South Wales, Australia (the map labels it Monaro)"},
             "australia_rally_02": {"lat": -30.6804, "lon": 152.8064, "tz": "Australia/Sydney", "place": "New South Wales, Australia (the map labels it Monaro)"},
             "scotland_rally_03": {"lat": 56.5765, "lon": -3.6378, "tz": "Europe/London", "place": "Perth and Kinross, Scotland"},
             "scotland_rally_04": {"lat": 56.5962, "lon": -3.6517, "tz": "Europe/London", "place": "Perth and Kinross, Scotland"},
             "twin_peaks": {"lat": 47.5390, "lon": -121.8140, "tz": "America/Los_Angeles", "place": "DirtFish Rally School, Snoqualmie, Washington, USA"},
             "mettet_rallycross": {"lat": 50.3010, "lon": 4.6498, "tz": "Europe/Brussels", "place": "Mettet, Belgium"},
             "trois_rivieres": {"lat": 46.3465, "lon": -72.5593, "tz": "America/Toronto", "place": "Trois-Rivières, Québec, Canada"},
             "loheac_rallycross": {"lat": 47.8638, "lon": -1.8982, "tz": "Europe/Paris", "place": "Lohéac, Brittany, France"},
             "estering_rallycross": {"lat": 53.4491, "lon": 9.6917, "tz": "Europe/Berlin", "place": "Buxtehude (Estering), Germany"},
             "riga_rallycross": {"lat": 56.9697, "lon": 24.2224, "tz": "Europe/Riga", "place": "Riga (Biķernieki), Latvia"},
             "hell_rallycross": {"lat": 63.4056, "lon": 10.9198, "tz": "Europe/Oslo", "place": "Hell, Norway"},
             "montalegre_rallycross": {"lat": 41.8467, "lon": -7.7577, "tz": "Europe/Lisbon", "place": "Montalegre, Portugal"},
             "killarney_rallycross": {"lat": -33.8223, "lon": 18.5281, "tz": "Africa/Johannesburg", "place": "Killarney International Raceway, Cape Town, South Africa"},
             "barcelona_rallycross": {"lat": 41.5697, "lon": 2.2572, "tz": "Europe/Madrid", "place": "Circuit de Barcelona-Catalunya, Spain"},
             "holjes_rallycross": {"lat": 60.9185, "lon": 12.5545, "tz": "Europe/Stockholm", "place": "Höljes, Värmland, Sweden"},
             "yas_marina_rallycross": {"lat": 24.4741, "lon": 54.6049, "tz": "Asia/Dubai", "place": "Yas Marina Circuit, Abu Dhabi"},
             "lydden_hill_rallycross": {"lat": 51.1785, "lon": 1.1980, "tz": "Europe/London", "place": "Lydden Hill, Kent, England"},
             "silverstone_rallycross": {"lat": 52.0724, "lon": -1.0152, "tz": "Europe/London", "place": "Silverstone, England"}}
STJ_PRIMARY = {"gravel": "gravel", "dirt": "dirt", "asphalt": "tarmac", "concrete": "tarmac", "cobblestone": "tarmac",
               "snow": "snow", "ice": "ice"}
STJ_COUNTRY = {"australia": "AU", "new_zealand": "NZ", "poland": "PL", "argentina": "AR", "spain": "ES", "usa": "US",
               "germany": "DE", "greece": "GR", "sweden": "SE", "finland": "FI", "france": "FR", "monte_carlo": "MC",
               "wales": "GB", "scotland": "GB"}
# STJ prototype class (spec §8.2). First DR2's own physics class of the object (stage.json shape_class), which says
# what it is for vegetation, rock and barriers; then the template name for what physics cannot tell apart (a metal
# pole, a sign and a mailbox share sMetalHollowSmall).
STJ_SHAPE_CLASS = ((r"^sSolid(Tree|Palm)", "tree"), (r"Vegetation$", "bush"), (r"^sStone", "rock"),
                   (r"Tyre|^sRubber$|^sDeformableRubber", "tyre_wall"), (r"^sHaybail", "barrier"),
                   (r"^sArmco|^sSlidyMetal", "barrier"), (r"^sCutout", "spectators"), (r"^sMetalCar", "prop"),
                   (r"^sSnowPile", "other"))
STJ_PROTO_CLASS = ((r"bush|shrub|flower|hedge|fern|harakeke", "bush"),
                   (r"tree|eucalypt|pine|_fir_|birch|oak|decid|spruce|palm|conifer|pohutukawa", "tree"),
                   (r"_veh_|_car_|_ute_|truck|tractor", "prop"), (r"grass|reed", "grass"),
                   (r"rock|stone|boulder", "rock"), (r"tyre|tire", "tyre_wall"),
                   (r"fence|guard_?rail|_rail_|railing", "fence"), (r"barrier|armco|hay|bale|concrete_block", "barrier"),
                   (r"house|build|barn|shed|hut|church|garage|cabin|farm|wall", "building"),
                   (r"sign|board|banner", "sign"), (r"post|pole|pylon|mast|lamp|telegraph", "pole"),
                   (r"spectator|people|cutout", "spectators"))
# botanical names for STJ species, from DR2 template names
STJ_SPECIES = ((r"eucalypt", "Eucalyptus"), (r"pohutukawa", "Metrosideros excelsa"), (r"harakeke", "Phormium tenax"),
               (r"birch", "Betula"), (r"spruce", "Picea"), (r"pine", "Pinus"), (r"_fir_", "Abies"), (r"larch", "Larix"),
               (r"beech", "Fagus"), (r"oak", "Quercus"), (r"palm", "Arecaceae"), (r"fern", "Polypodiopsida"))


def _stj_class(key, shape_class):
    """STJ class of a DR2 object template: DR2's own physics class (shape_class) through STJ_SHAPE_CLASS, else "other" (approved
    2026-11-25: no class guessed from the template name). Returns (class, True when it came from the table)."""
    c = next((c for rx, c in STJ_SHAPE_CLASS if re.search(rx, shape_class or "")), None)
    return (c, True) if c else ("other", False)


def _stj_id(text):
    """An STJ id: [a-z0-9_]+."""
    s = re.sub(r"[^a-z0-9_]", "_", str(text).lower().replace("+", "_plus").replace("-", "_minus"))
    s = re.sub(r"_+", "_", s).strip("_")
    return s or "x"


def _stj_ground_primvars(w, m, me, log):
    """Adds STJ's layered-ground primvars to a terrain mesh: stj_surf_layers_0/1/2 (uniform int: each face's three
    palette indices) and stj_surf_weights (float2 per face corner: wa, wb). terrain_array faces: palette index =
    detail slice (dr2_layers), weights = ST1.zw; 2-layer faces: palette [layer 1, layer 2], weights (1 - w, w) with
    w = Color0 byte R / 255. Returns {Blender material name: "array" | "two_layer"} for its DR2 ground materials."""
    from pxr import Sdf, Vt, UsdGeom
    fams = {}
    for i, bm in enumerate(me.materials):
        bm = getattr(bm, "original", bm) if bm else None
        if bm is not None and bm.get("dr2_live") and bm.node_tree is not None:
            fams[i] = "array" if _dr2_atlas_uv(bm) == "UVMap" else "two_layer"
    if not fams:
        return {}
    nf, nl = len(me.polygons), len(me.loops)
    mi = np.zeros(nf, np.int64)
    me.polygons.foreach_get("material_index", mi)
    counts = np.empty(nf, np.int64)
    me.polygons.foreach_get("loop_total", counts)
    face_of_loop = np.repeat(np.arange(nf), counts)
    lv = np.empty(nl, np.int64)
    me.loops.foreach_get("vertex_index", lv)
    layers = np.zeros((nf, 3), np.int32)
    weights = np.zeros((nl, 2), np.float32)
    arr = np.isin(mi, [i for i, f in fams.items() if f == "array"])
    two = np.isin(mi, [i for i, f in fams.items() if f == "two_layer"])
    if arr.any():
        a = me.attributes.get("dr2_layers")
        if a is not None:
            lay = np.empty(nf * 3, np.float32)
            a.data.foreach_get("vector", lay)
            layers[arr] = np.rint(lay.reshape(-1, 3)[arr]).astype(np.int32)
            for i, f in fams.items():            # indices past the array's last slice -> the last slice (what the GPU does)
                lim = getattr(me.materials[i], "original", me.materials[i]).get("dr2_slice_limit") if f == "array" else None
                if lim:
                    fm = mi == i
                    over = fm[:, None] & (layers > lim - 1)
                    if over.any():
                        log.debug(f"{m.GetPath()}: {int(over.any(axis=1).sum())} faces point past slice {lim - 1}; clamped")
                        layers[over] = lim - 1
        st1 = me.attributes.get("ST1")
        if st1 is not None and st1.domain == "POINT":
            v = np.empty(len(st1.data) * 4, np.float32)
            st1.data.foreach_get("color", v)
            wv = v.reshape(-1, 4)[:, 2:4]
            weights[arr[face_of_loop]] = wv[lv[arr[face_of_loop]]]
        elif me.uv_layers.get("UVMap.003") is not None:
            uv = np.empty(nl * 2, np.float32)
            me.uv_layers["UVMap.003"].data.foreach_get("uv", uv)
            uv = uv.reshape(-1, 2)
            sel = arr[face_of_loop]
            weights[sel, 0], weights[sel, 1] = uv[sel, 0], 1.0 - uv[sel, 1]
        else:
            log.warn(f"{m.GetPath()}: no layer weights (ST1 / UVMap.003); STJ weights left at 0")
    if two.any():
        layers[two] = (0, 1, 1)
        c0 = me.attributes.get("Color0")
        if c0 is not None and c0.domain == "POINT":
            v = np.empty(len(c0.data) * 4, np.float32)
            c0.data.foreach_get("color", v)
            wb = np.clip(v.reshape(-1, 4)[:, 1] / 255.0, 0, 1)
            sel = two[face_of_loop]
            weights[sel, 0] = 1.0 - wb[lv[sel]]
            weights[sel, 1] = wb[lv[sel]]
    # STJ vertex_top3 needs wa, wb >= 0 and wa + wb <= 1 (wc = 1 - wa - wb). DR2's own shader clamps each weight, takes
    # wc = saturate(1 - wa - wb) and normalises the blend, so a corner such as New Zealand's (1, 1) means relative weights
    # 1 : 1 : 0 (more than half of NZ's corners): scale (wa, wb) to sum 1 -> (0.5, 0.5).
    weights = np.clip(weights, 0.0, 1.0)
    over = weights.sum(axis=1) > 1.0
    if over.any():
        weights[over] /= weights[over].sum(axis=1, keepdims=True)
        log.debug(f"{m.GetPath()}: {int(over.sum())} of {len(weights)} corners had wa + wb > 1 (DR2 weights 1 : 1 : 0); normalised")
    pv = UsdGeom.PrimvarsAPI(m)
    for k in range(3):
        pv.CreatePrimvar(f"stj_surf_layers_{k}", Sdf.ValueTypeNames.IntArray, UsdGeom.Tokens.uniform).Set(
            Vt.IntArray.FromNumpy(np.ascontiguousarray(layers[:, k])))
    pv.CreatePrimvar("stj_surf_weights", Sdf.ValueTypeNames.Float2Array, UsdGeom.Tokens.faceVarying).Set(
        Vt.Vec2fArray.FromNumpy(weights))
    return {getattr(me.materials[i], "original", me.materials[i]).name: f for i, f in fams.items()}


def _stj_centreline(st, route, s):
    """Reference line from stage.json: the gate crossings in STJ coordinates, DR2's own route distances as chainage
    (spec §7.1: a game's stored driveline distance defines s) and the gates' half widths. Without stage.json, the
    route curve in the scene."""
    def bl(p):
        return [round(float(p[0]), 3), round(float(-p[2]), 3), round(float(p[1]), 3)]
    if st and st.get("gates"):
        gates = st["gates"]
        d0 = float(gates[0]["distance"])
        pts, ch, wp = [], [], []
        for g in gates:
            c = float(g["distance"]) - d0
            if ch and c <= ch[-1] + 1e-3:
                continue                       # chainage must increase
            cr = np.array(g["crossing"], float)
            left = float(np.linalg.norm(np.array(g["left"], float) - cr))
            right = float(np.linalg.norm(np.array(g["right"], float) - cr))
            pts.append(bl(g["crossing"]))
            ch.append(round(c, 3))
            wp.append([round(c, 3), round(left, 3), round(right, 3)])
        return {"points": pts, "chainage": ch, "width_profile": wp}, d0
    if route is not None and route.type == "CURVE" and route.data.splines:
        sp = route.data.splines[0]
        pts = [route.matrix_world @ Vector(p.co[:3]) for p in sp.points] if sp.type == "POLY" else \
              [route.matrix_world @ p.co for p in sp.bezier_points]
        half = float(route.get("dr2_road_width", s.road_width or 7.0)) / 2
        return {"points": [[round(v, 3) for v in p] for p in pts], "width": {"left": half, "right": half}}, None
    return None, None


def _dr2_xml_files(ir_dir, name):
    """Paths of the text XML `name` (e.g. objects.text.xml) under <stage>/dr2_extra, as the launcher extracts them."""
    found = []
    for root, _dirs, files in os.walk(os.path.join(ir_dir, "dr2_extra")):
        if name in files:
            found.append(os.path.join(root, name))
    return found


def _dr2_matrix(text):
    """DR2's row-major TEMPLATETRANSFORM (translation in the last row) as a 4x4 numpy array."""
    v = [float(x) for x in text.split()]
    if len(v) != 16:
        raise ExportError(f"expected 16 matrix values in a TEMPLATETRANSFORM, got {len(v)}")
    return np.array(v, float).reshape(4, 4)


def _dr2_cloth_instances(ir_dir):
    """DR2's cloth instances (route_N/objects.ens TEMPLATECLOTHINSTANCE: tape and cables strung between two placed poles)
    with the world position of each attachment: the link points of the pole's default state, `<pole transform>`
    applied to the link point's own transform (route_objecttypes.pssg). Returns None when the files are not extracted.
    [{id, template, attach: [{instance, name, entity, links: [{id, world}]}]}]"""
    import xml.etree.ElementTree as ET
    ens = _dr2_xml_files(ir_dir, "objects.text.xml")
    types = _dr2_xml_files(ir_dir, "route_objecttypes.text.xml")
    if not ens or not types:
        return None
    if len(ens) != 1 or len(types) != 1:
        raise ExportError(f"cloth: expected one objects.text.xml and one route_objecttypes.text.xml in dr2_extra, found {ens} / {types}")
    inst = {}
    cloth = []
    for e in ET.parse(ens[0]).getroot().iter():
        if e.tag in ("TEMPLATEBASICENTITYINSTANCE", "TEMPLATEENTITYINSTANCE"):
            tr = e.find("TEMPLATETRANSFORM")
            if tr is None:
                raise ExportError(f"cloth: instance {e.get('id')} has no transform")
            inst[e.get("id")] = (e.get("uri").split("#")[-1], _dr2_matrix(tr.text))
        elif e.tag == "TEMPLATECLOTHINSTANCE":
            cloth.append(e)
    refs, ents = {}, {}
    for e in ET.parse(types[0]).getroot().iter():
        if e.tag == "TEMPLATEENTITYREFERENCE":
            refs[e.get("id")] = e.get("uri").lstrip("#")
        elif e.tag == "TEMPLATEENTITY":
            links = {}
            for lp in e.iter("TEMPLATELINKPOINT"):
                tr = lp.find("TEMPLATETRANSFORM")
                links[lp.get("id")] = _dr2_matrix(tr.text)
            ents[e.get("id")] = links
    out = []
    for c in cloth:
        att = []
        for a in c.findall("TEMPLATECLOTHATTACHINSTANCE"):
            iid, name = a.get("instance").lstrip("#"), a.get("name")
            if iid not in inst:
                raise ExportError(f"cloth {c.get('id')}: attached instance {iid} is not in objects.ens")
            ent, world = inst[iid]
            if ent not in refs or refs[ent] not in ents:
                raise ExportError(f"cloth {c.get('id')}: entity {ent} of {iid} has no TEMPLATEENTITY")
            # the default state's link points of this attachment name (leftA -> default_leftA0_link, default_leftA1_link, with
            # the numeric suffix some ids carry); the damage state's are another pose of the same pole
            pat = re.compile(r"^(?!damage_)\w*?_" + re.escape(name) + r"\d+_link(!\d+)?$")
            lk = sorted(k for k in ents[refs[ent]] if pat.match(k))
            if not lk:
                raise ExportError(f"cloth {c.get('id')}: entity {ent} has no link point for '{name}'")
            att.append({"instance": iid, "name": name, "entity": ent,
                        "links": [{"id": k, "world": [float(v) for v in (np.append(ents[refs[ent]][k][3, :3], 1.0) @ world)[:3]]}
                                  for k in lk]})
        out.append({"id": c.get("id"), "template": c.get("uri").split("#")[-1], "attach": att})
    return out


def _stj_cloth_edges(ir_dir, cl, log):
    """DR2's tape (poletape cloth between two poles) as STJ edges: barrier/tape, tearable. s, side and t come from projecting
    the attachment link points onto the reference line (all of them on one side, a range longer than 0). Cables and nets are
    not edges; what cannot be written is counted. Returns (edges, lost sentence or None)."""
    cloth = _dr2_cloth_instances(ir_dir)
    if cloth is None:
        log.warn("no DR2 cloth (dr2_extra/.../objects.text.xml and route_objecttypes.text.xml not extracted): no tape edges")
        return [], ("cloth: not read, objects.text.xml and route_objecttypes.text.xml are not in dr2_extra (tape, cables and nets "
                    "of the stage are not in the STJ)")
    pts = np.array(cl["points"], float)
    ch = np.array(cl["chainage"], float)
    a, ab = pts[:-1, :2], pts[1:, :2] - pts[:-1, :2]
    seglen = np.maximum(np.linalg.norm(ab, axis=1), 1e-9)

    def st_of(p):                          # DR2 world (x, y, z) -> (s, t): the nearest point of the line, t positive left
        q = np.array([p[0], -p[2]])
        f = np.clip(((q - a) * ab).sum(1) / np.maximum((ab * ab).sum(1), 1e-9), 0, 1)
        c = a + ab * f[:, None]
        i = int(np.argmin(np.linalg.norm(c - q, axis=1)))
        nrm = np.array([-ab[i][1], ab[i][0]]) / seglen[i]
        return float(ch[i] + (ch[i + 1] - ch[i]) * f[i]), float(((q - c[i]) * nrm).sum())

    kinds = {}
    edges = []
    used = set()
    for c in cloth:
        name = c["template"].split(".")[0]
        k = kinds.setdefault(name, {"total": 0, "edges": 0, "both_sides": 0, "no_range": 0})
        k["total"] += 1
        if name != "poletape":
            continue
        st_ = [st_of(l["world"]) for at in c["attach"] for l in at["links"]]
        side = {t > 0 for _s, t in st_}
        if len(side) != 1:
            k["both_sides"] += 1
            continue
        s0, s1 = min(s for s, _t in st_), max(s for s, _t in st_)
        if round(s1, 2) <= round(s0, 2):
            k["no_range"] += 1
            continue
        left = side == {True}
        eid = _stj_id("tape_" + c["id"])
        while eid in used:
            eid += "_x"
        used.add(eid)
        edges.append({"id": eid, "side": "left" if left else "right", "s_start": round(s0, 2), "s_end": round(s1, 2),
                      "kind": "barrier", "style": "tape", "t": round(min(abs(t) for _s, t in st_) * (1 if left else -1), 2),
                      "tearable": True,
                      "x_dr2": {"cloth_instance": c["id"], "template": c["template"],
                                "attach": [{"instance": at["instance"], "name": at["name"],
                                            "link_points": [{"id": l["id"],
                                                             "position": [round(l["world"][0], 3), round(-l["world"][2], 3), round(l["world"][1], 3)]}
                                                            for l in at["links"]]} for at in c["attach"]]}})
        k["edges"] += 1
    other = ", ".join(f"{v['total']} '{n}'" for n, v in sorted(kinds.items()) if n != "poletape")
    tape = kinds.get("poletape") or {}
    lost = (f"cloth: {len(cloth)} cloth instances (DR2 simulates them as cloth between two poles); {tape.get('edges', 0)} of the "
            f"{tape.get('total', 0)} 'poletape' are edges (barrier, tape, tearable; no height or width: the cloth's size is "
            f"not read), {tape.get('both_sides', 0)} have attachments on both sides of the line and {tape.get('no_range', 0)} "
            f"project to a range of 0 m, so they are not written; " + (f"not converted: {other}; " if other else "") +
            "the cloth meshes, their physics and the poles' damaged state are not in the STJ (the poles are objects)")
    return edges, lost


def _dr2_cam_node(e):
    """A replay-camera XML element as plain data: <Parameter name type ...> as name -> value (a number, a bool, a string or
    a list for a vector or quaternion), other children as nested dicts, attributes of other elements as _attrs."""
    out = {}
    for ch in e:
        if ch.tag == "Parameter":
            t = ch.get("type")
            if t in ("vector3", "Quaternion", "vector4"):
                v = [float(ch.get(k)) for k in "xyzw"[:4 if t != "vector3" else 3]]
            elif t in ("scalar", "int"):
                v = float(ch.get("value")) if t == "scalar" else int(ch.get("value"))
            elif t == "bool":
                v = ch.get("value").lower() == "true"
            elif t == "string":
                v = ch.get("value")
            else:
                raise ExportError(f"replay camera: unknown parameter type {t!r} ({ch.get('name')})")
            if ch.get("name") in out:
                raise ExportError(f"replay camera: parameter {ch.get('name')!r} twice in {e.tag}")
            out[ch.get("name")] = v
        elif ch.tag == "Point":
            out.setdefault("points", []).append([float(ch.get(k)) for k in "xyz"])
        elif ch.tag == "Value":                    # a point of a bezier percentage curve: (time, value)
            out.setdefault("values", []).append([float(ch.get("time")), float(ch.get("value"))])
        else:
            sub = _dr2_cam_node(ch)
            if ch.attrib:
                sub["_attrs"] = dict(ch.attrib)
            if ch.tag == "ZoneEvent":              # a zone may have several events
                out.setdefault(ch.tag, []).append(sub)
            elif ch.tag in out:
                raise ExportError(f"replay camera: {ch.tag} twice in {e.tag}")
            else:
                out[ch.tag] = sub
    return out


def _stj_cameras(ir_dir, log):
    """DR2's replay cameras (route_N/replay_camera_config.xml, extracted by the launcher as replay_camera_config.text.xml) as
    one STJ camera set. Position and name are DR2's; kind `tracking` and the vertical-degrees reading of fov are approved
    assumptions (2026-12-11); no look_at (the orientation's forward axis is not verified) and no activation (DR2's zones are
    boxes). DR2's own record, the paths and the trigger zones go in x_dr2. The dynamic camera rig has no world position and is
    not written. Returns (cameras block or None, lost sentence or None)."""
    import xml.etree.ElementTree as ET
    found = _dr2_xml_files(ir_dir, "replay_camera_config.text.xml")
    if not found:
        log.warn("no DR2 replay cameras (dr2_extra/.../replay_camera_config.text.xml not extracted): no cameras")
        return None, ("cameras: not read, replay_camera_config.text.xml is not in dr2_extra (the stage's replay cameras are not "
                      "in the STJ)")
    if len(found) != 1:
        raise ExportError(f"cameras: expected one replay_camera_config.text.xml in dr2_extra, found {len(found)}")
    txt = open(found[0], encoding="utf-8", errors="replace").read().replace("<!--BinXml-->", "")
    root = ET.fromstring(txt)
    cams, used, skipped, no_fov = [], set(), [], []
    for c in root.findall("Camera"):
        ident, typ = c.get("ident"), c.get("type")
        data = _dr2_cam_node(c)
        if typ not in ("static", "zoom") or "Position" not in data:
            skipped.append(f"{ident} ({typ})")
            continue
        fov = data.get("fov")
        if fov is None:
            raise ExportError(f"replay camera {ident}: no fov")
        zoom = data.get("CameraZoom") or {}
        if typ == "zoom" and zoom.get("zoomDynamic"):
            lo, hi = zoom.get("dynamicMinFov"), zoom.get("dynamicMaxFov")
            if lo is None or hi is None:           # DR2 gives one end only: no range is made up
                lo = hi = None
                no_fov.append(ident)
        else:
            lo = hi = fov
        px, py, pz = data["Position"]
        cid = _stj_id(ident)
        while cid in used:
            cid += "_x"
        used.add(cid)
        cam = {"id": cid, "kind": "tracking", "position": [round(px, 3), round(-pz, 3), round(py, 3)]}
        if lo is not None:
            cam["fov"] = [round(math.radians(lo), 6), round(math.radians(hi), 6)]
        cam["x_dr2"] = {"ident": ident, "type": typ, "source_path": c.get("sourcePath"), "record": data}
        cams.append(cam)
    if not cams:
        return None, "cameras: replay_camera_config.xml has no static or zoom camera"
    block = {"sets": [{"id": "dr2_replay", "name": "DR2 replay cameras", "cameras": cams}],
             "x_dr2": {"paths": [{**dict(p.attrib), **_dr2_cam_node(p)} for p in root.findall("Path")],
                       "trigger_zones": [{**dict(z.attrib), **_dr2_cam_node(z)} for z in root.findall("TriggerZone")],
                       "configuration": dict(root.attrib)}}
    lost = (f"cameras: {len(cams)} replay cameras written (position, name and fov from DR2; kind 'tracking' and fov read as "
            f"vertical degrees are assumptions; no look_at, since the forward axis of DR2's orientation is not verified, and no "
            f"activation, since DR2's trigger zones are oriented boxes and STJ takes spheres or s ranges; the paths, zones and "
            f"every parameter of the cameras are in x_dr2)" + (f"; not written: {', '.join(skipped)}" if skipped else "") +
            (f"; no fov for {', '.join(no_fov)} (zoom camera with only one end of its zoom range)" if no_fov else ""))
    return block, lost


def _stj_start_lights(ir_dir, log):
    """DR2's start-light sequence (route_N/start_lights.xml, converted by the launcher to start_lights.text.xml) as
    race.start_procedure.lights: `count` = the stages of type red. The object that shows them is one mesh whose emissive
    texture changes per stage, so there is no prim per step (`prims` is not written, nor `mesh_ref`); the whole sequence
    (texture, type, time of each stage) is in x_dr2. Returns (lights block or None, lost sentence or None)."""
    import xml.etree.ElementTree as ET
    found = _dr2_xml_files(ir_dir, "start_lights.text.xml")
    if not found:
        log.warn("no DR2 start lights (dr2_extra/.../start_lights.text.xml not extracted)")
        return None, "start lights: not read, start_lights.text.xml is not in dr2_extra"
    if len(found) != 1:
        raise ExportError(f"start lights: expected one start_lights.text.xml in dr2_extra, found {len(found)}")
    root = ET.fromstring(open(found[0], encoding="utf-8", errors="replace").read().replace("<!--BxmlBig-->", ""))
    lights = root.find("lights")
    stages = root.findall("sequence/stage")
    if lights is None or not stages:
        raise ExportError("start lights: no <lights> or no <sequence><stage> in start_lights.text.xml")
    seq = []
    for s in stages:
        t = s.get("type")
        if t not in ("none", "red", "green"):
            raise ExportError(f"start lights: unknown stage type {t!r}")
        seq.append({k: (float(v) if k == "time" else v) for k, v in s.attrib.items()})
    count = sum(1 for s in seq if s["type"] == "red")
    if count < 1:
        return None, "start lights: the sequence has no red stage, so no count is written"
    block = {"count": count, "x_dr2": {"object": lights.get("object"), "sequence": seq}}
    lost = (f"start lights: {count} red steps written as lights.count; the stage times and the emissive texture of each step, "
            f"and the object core_game_starttimer (one mesh, no prim per step: no mesh_ref or prims) are in x_dr2 only; "
            f"the start type (standing, staggered...) is not in the file and is not written")
    return block, lost


def _stj_project(cl, p):
    """s of the reference-line point nearest to p (x, y), using chainage when present."""
    pts = np.array(cl["points"], float)
    ch = np.array(cl.get("chainage") or np.concatenate([[0], np.cumsum(np.linalg.norm(np.diff(pts[:, :2], axis=0), axis=1))]))
    a, b = pts[:-1, :2], pts[1:, :2]
    ab = b - a
    t = np.clip(((np.asarray(p[:2]) - a) * ab).sum(1) / np.maximum((ab * ab).sum(1), 1e-9), 0, 1)
    d = np.linalg.norm(a + ab * t[:, None] - np.asarray(p[:2]), axis=1)
    i = int(np.argmin(d))
    return float(ch[i] + (ch[i + 1] - ch[i]) * t[i])


def _stj_template_radius(st, template):
    """Radius of a DR2 object template's first cylinder collision shape (stage.json objects.templates), or None."""
    tpl = (((st or {}).get("objects") or {}).get("templates") or {}).get(re.sub(r"\.\d{3}$", "", template)) or {}
    for b in tpl.get("bodies") or []:
        for sh in b.get("shapes") or []:
            r = (sh.get("dimensions") or {}).get("radius") or sh.get("radius")
            if sh.get("kind") == "cylinder" and r:
                return float(r)
    return None


def _stj_pacenotes(st, d0, before_first=None):
    """DR2 co-driver tokens -> STJ pace notes. s = where DR2's co-driver calls the note (the corner itself usually
    follows 50-150 m later); DR2's severity 1-6 is the ascending 1-6 scale; square / hairpin are their own kinds."""
    pn = (st or {}).get("pacenotes") or {}
    notes = []                       # before_first: list that receives the distance calls DR2 makes before the first note
    last = None
    start_gate = pn.get("start_gate_distance")
    for t in pn.get("tokens") or []:
        if t.get("gate_distance") is not None:
            s = float(t["gate_distance"]) - d0
        elif start_gate is not None and t.get("distance_m") is not None:
            s = float(start_gate) + float(t["distance_m"]) - d0
        else:
            continue
        kind = t.get("kind")
        if kind == "distance":
            if last is not None:     # every call, in DR2's order, on the note it follows
                last["x_dr2"].setdefault("distance_calls_m", []).append(t.get("distance_call_m"))
            elif before_first is not None:
                before_first.append(t.get("distance_call_m"))
            continue
        n = {"s": round(s, 2)}
        words = []
        if kind == "corner":
            sev = str(t.get("severity", ""))
            if sev.isdigit() and 1 <= int(sev) <= 6:
                n["kind"], n["severity"] = "turn", int(sev)
            else:
                n["kind"] = sev if sev in ("square", "hairpin") else "turn"
            if t.get("direction") in ("left", "right"):
                n["direction"] = t["direction"]
            words = [t.get("direction", ""), sev]
        elif kind == "finish":
            n["kind"] = "finish"
            words = ["finish"]
        else:
            n["kind"] = "other"
            words = [f"DR2 call type {t.get('type', kind)}"]
        mods = []
        for mo in t.get("modifiers") or []:
            mods.append("dont_cut" if mo == "dont_cut" else "x_dr2_" + _stj_id(mo))
            words.append(mo.replace("_", " "))
        if mods:
            n["modifiers"] = mods
        n["call"] = " ".join(w for w in words if w)
        n["x_dr2"] = {k: t[k] for k in ("call", "subcall", "distance_m", "angle", "link_code", "delay_ms") if k in t}
        notes.append(n)
        last = n
    notes.sort(key=lambda n: n["s"])
    return notes


_REVERSE_NAME = re.compile(r"\(?\s*\b(umgekehrt|reverse[d]?|inverse|invers[eo]|invers[ée]|omgekeerd|omv[äa]nd|k[äa][äa]nteinen|odwrotn\w*|obr[aá]cen\w*)\b\s*\)?", re.I)


def _stj_layouts(ir_dir, st, log):
    """STJ layouts[] for the reversed / forward partner of this stage (spec 3.5). In DR2 a reversed stage is a route of its own:
    own gates, own start / splits / finish and its own co-driver notes, on the same location. The partner is the sibling IR
    folder of the same location whose name is this stage's name plus or minus the reverse marker ("Verbundsring" and
    "Verbundsring Reverse", "Innerer Feld-Sprint" and "... (umgekehrt)"). Its reference line, timing and pace notes become
    the layout (replaced wholesale, as the spec says); ground data stays on the top-level line."""
    if not st or not ir_dir:
        return []
    parent, me = os.path.split(os.path.abspath(ir_dir))
    loc = str((st.get("location") or {}).get("id") or "")
    base = lambda n: re.sub(r"\s+", " ", _REVERSE_NAME.sub(" ", n or "")).strip().lower()
    my_name, my_rev = st.get("name") or "", bool(_REVERSE_NAME.search(st.get("name") or ""))
    out = []
    try:
        sibs = sorted(os.listdir(parent))
    except OSError:
        return []
    for sib in sibs:
        p = os.path.join(parent, sib, "stage.json")
        if sib == me or not os.path.isfile(p):
            continue
        try:
            st2 = json.load(open(p, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rev2 = bool(_REVERSE_NAME.search(st2.get("name") or ""))
        if str((st2.get("location") or {}).get("id") or "") != loc or rev2 == my_rev or base(st2.get("name")) != base(my_name):
            continue
        cl, d0 = _stj_centreline(st2, None, None)
        if not cl or d0 is None:
            continue
        timing, splits = {}, []
        for t in st2.get("timing") or []:
            if t.get("distance") is None:
                continue
            sv = round(float(t["distance"]) - d0, 2)
            if t["type"] == "start":
                timing["start"] = {"s": sv}
            elif t["type"] == "finish":
                timing["finish"] = {"s": sv}
            elif t["type"] == "time":
                splits.append({"id": f"split_{len(splits) + 1}", "s": sv})
        if splits:
            timing["split_points"] = splits
        lay = {"id": st2.get("id") or sib, "name": st2.get("name") or sib, "direction": "reverse" if rev2 else "forward",
               "reference": {"centerline": cl}}
        if timing:
            lay["timing"] = timing
        notes = _stj_pacenotes(st2, d0)
        if notes:
            lay["race"] = {"pacenotes": {"scale": "ascending_1_6", "notes": notes,
                                         "_note": "this route's own co-driver notes (DR2 stores a reversed stage as a route of its own)"}}
        lay["x_dr2"] = {"stage_id": st2.get("id"), "competitive_length_m": round(float(st2.get("length_m") or 0), 2),
                        "note": "Reference line, timing and pace notes only. The ground, objects and collision of the file are those of "
                                f"{st.get('id')}; the grid, spawns and racing lines of this route are not in the layout."}
        out.append(lay)
        log.info(f"STJ layout: {lay['id']} ({lay['direction']}) from {sib}: {len(cl['points'])} points, {len(notes)} notes")
    return out


def _stj_sidecar(ir_dir, out_dir, log):
    """Copies what dr2-extract read from DR2 and STJ has no place for into <track>/dr2_source/: stage.json (surface table,
    object templates and shapes, triggers, reset lines, co-driver tokens, validation, source file list), every
    render/*.materials.json (all shader constants and texture parameters), render/water.json, render/objects.lods.json,
    ground_cover/ (grass patches and the type table as binary) and dr2_extra/ (the location's XML files, grids.pssg and the
    AI line, user decision H6 2026-11-27). Meshes and textures are not copied. Returns the relative folder, None without a
    stage folder."""
    import shutil
    if not ir_dir or not os.path.isfile(os.path.join(ir_dir, "stage.json")):
        return None
    dst = os.path.join(out_dir, "dr2_source")
    os.makedirs(os.path.join(dst, "render"), exist_ok=True)
    shutil.copyfile(os.path.join(ir_dir, "stage.json"), os.path.join(dst, "stage.json"))
    n = 1
    rd = os.path.join(ir_dir, "render")
    for f in sorted(os.listdir(rd)) if os.path.isdir(rd) else []:
        if f.endswith(".materials.json") or f in ("water.json", "objects.lods.json"):
            shutil.copyfile(os.path.join(rd, f), os.path.join(dst, "render", f))
            n += 1
    gc = os.path.join(ir_dir, "ground_cover")
    if os.path.isdir(gc):
        shutil.copytree(gc, os.path.join(dst, "ground_cover"), dirs_exist_ok=True)
        n += sum(len(fs) for _, _, fs in os.walk(gc))
    ex = os.path.join(ir_dir, "dr2_extra")
    if os.path.isdir(ex):
        shutil.copytree(ex, os.path.join(dst, "dr2_extra"), dirs_exist_ok=True)
        n += sum(len(fs) for _, _, fs in os.walk(ex))
    log.info(f"STJ: DR2's extracted data copied to dr2_source/ ({n} files)")
    return "dr2_source/"


def _stj_heightfield(ir_dir, log):
    """DR2's landscape.heightfield, kept as data only (user decision 2026-12-12): not declared as geometry.terrain, since at
    50 m it lies up to 10 m above the road. The file travels with the other dr2_extra files into dr2_source/; this returns
    (x_dr2 block describing it, lost sentence). The 50 m cell and the
    row order were found by fitting the heights to DR2's distant and low-LOD ground of three stages."""
    import struct
    root = os.path.join(ir_dir, "dr2_extra")
    hits = [os.path.join(d, f) for d, _dirs, files in os.walk(root) for f in files if f == "landscape.heightfield"]
    if not hits:
        return None, "heightfield: landscape.heightfield was not extracted"
    if len(hits) > 1:
        raise ExportError(f"more than one landscape.heightfield under {root}")
    with open(hits[0], "rb") as fh:
        b = fh.read()
    if (len(b) < 56 or b[:4] != b"LAND" or struct.unpack_from("<2I", b, 4) != (1, 12) or b[12:16] != b"HMAP"
            or struct.unpack_from("<I", b, 16)[0] != 12):
        raise ExportError("landscape.heightfield: unknown header")
    size, ver, w, h, ex, ez = struct.unpack_from("<6I", b, 20)
    centre = struct.unpack_from("<3f", b, 44)
    if ver != 2 or size != len(b) - 24 or len(b) != 56 + 2 * w * h:
        raise ExportError("landscape.heightfield: sizes do not match (other chunks or version)")
    rel = os.path.relpath(hits[0], ir_dir).replace("\\", "/")
    block = {"uri": "dr2_source/" + rel,
             "format": "DR2 file as shipped: 56-byte header, then size[0] x size[1] little-endian float16 heights in metres "
                       "(DR2 world, y up)",
             "size": [w, h], "extent_m": [ex, ez], "minus_centre": [round(v, 4) for v in centre],
             "cell_m": 50.0,
             "sample_order": "sample (i, j) at DR2 x = x_min + 50 i, z = z_max - 50 j; x_min = -minus_centre[0] - extent_m[0]/2, "
                             "z_max = -minus_centre[2] + extent_m[1]/2"}
    log.info(f"STJ: DR2's heightfield {w} x {h} kept in dr2_source (not declared as terrain)")
    return block, ("heightfield: DR2's 50 m height grid is kept as data (geometry.x_dr2.heightfield), not as geometry.terrain: "
                   "it lies up to 10 m above the road; its cell size and sample order were fitted, not read")


def _stj_document(context, info, geom_rel, out_dir, log):
    """The STJ document for the exported stage (spec §5)."""
    import datetime
    scene = context.scene
    s = scene.dr2_stage
    w = info["writer"]
    ir_dir = s.ir_dir or scene.get("dr2_ir_dir", "")
    st = None
    if ir_dir and os.path.isfile(os.path.join(ir_dir, "stage.json")):
        st = json.load(open(os.path.join(ir_dir, "stage.json"), encoding="utf-8"))
    else:
        log.warn("no stage.json (DR2 stage folder) for this scene: reference line from the route curve, no pace notes")
    version = ".".join(map(str, bl_info["version"]))
    today = datetime.date.today().isoformat()
    lost = ["not stored by STJ: Wwise sound banks (STJ holds audio zones and presets, not samples), DR2's shader programs "
            "(terrain_array is STJ's reference blend: close, not equal; 2-layer shaders are a linear blend, their mask is in x_dr2), "
            "particle effects, sponsor grouping, DR2's surface simulation behaviour",
            "DR2's surface friction numbers are kept untranslated in x_dr2.dr2 on each surface: STJ factors are relative to a "
            "reference tyre and road",
            "not converted yet although STJ has a slot (see DR2_TO_STJ_GAPS.md): reset lines, weather "
            "(kept untranslated in environment.x_dr2), audio zones, ambience volumes (DR2's GlobalAmbience boxes "
            "are kept in audio.x_dr2 where the track has emitters), audio reflectors and near-miss geometry, crowds, animated objects other than the rotor blade textures, "
            "rubber/skid layer, deformable-surface data, low-LOD ground, light placement other than the cones DR2 draws as "
            "volumetrics meshes, the lighting parameters other than the sun of the preset",
            "assumptions approved by the user: surfaces[].class is read from the name of DR2's mechanics class; "
            "object collision surfaces take DR2's code of each shape, their class from its mechanics name too; "
            "environment.lighting.sun uses the lighting preset 'midday_dry' (DR2 has no date or time of day; the azimuth is not "
            "verified against a render); ground blend/palette/macro are approximations of DR2's shader",
            "timing.stop is not written: DR2 has no stop line in its timing",
            "approximations: grass is scattered from DR2's patches (not DR2's run-time noise; seed and density are ours); "
            "pace-note s is where DR2's co-driver calls the note",
            "levels of detail: every placement carries the full mesh and the coarser meshes are the prototype's lods, with DR2's "
            "lod values in x_dr2; no switch_distance (DR2's own switching rule is not decoded)",
            "collision: a triangle with the same three vertex indices as another is dropped on import (most are exact copies, a few "
            "are the back face of another and that side is not in the STJ collision); triangles repeated with separate vertices "
            "at the same positions remain",
            "dr2_source/ next to this track holds stage.json, render/*.materials.json, water.json and objects.lods.json (where "
            "the stage has them), ground_cover/ and dr2_extra/ (the location's XML files, grids.pssg and AI line). DR2's meshes, "
            "textures and the other containers are not copied there"]
    lost += json.loads(context.scene.get("dr2_not_converted") or "[]")
    lost += _stj_card_and_sponsor_lost(ir_dir)
    lost += _stj_material_lost(info, st)
    cones = list(context.scene.get("dr2_cone_faces_removed") or [0, 0])
    if cones[1]:
        lost.append(f"DR2's visible light beams (volumetrics.fx cone meshes: {cones[1]} triangles in {cones[0]} object meshes, "
                    "levels of detail counted) are not in the geometry: their shader is not converted; spot lights made from "
                    "the cones stand for the placed ones")
    dups = list(context.scene.get("dr2_duplicate_parts") or [0, 0, 0])
    if dups[1]:
        lost.append(f"repeated object mesh parts written by the extractor are dropped: {dups[1]} parts, {dups[2]} triangles in "
                    f"{dups[0]} meshes, each identical to another part of the same mesh in material, every vertex stream and indices")
    if json.loads(context.scene.get("dr2_flipbooks") or "{}"):
        lost.append("animated textures of object_animblend.fx materials (rotor blades) are not animated: the first frame is shown "
                    "(that the frames sit side by side is read from the textures, not from DR2's shader); frames and rate are in "
                    "animated_objects[].x_dr2. The animations of object_animemis.fx materials are not converted")
    doc = {"_metadata": {
        "specification": "STJ", "version": STJ_VERSION, "coordinate_system": "OpenDRIVE", "units": "SI",
        "description": f"{s.stage_name or s.stage_id}, a DiRT Rally 2.0 stage converted for personal use",
        "created": datetime.datetime.now().replace(microsecond=0).isoformat(),
        "source_format": "DiRT Rally 2.0",
        "licence": ({"spdx": "NOASSERTION", "holder": "Codemasters / Electronic Arts", "redistributable": False,
                     "notes": "Converted from the user's own DiRT Rally 2.0 install. Do not publish or share."}
                    if STJ_MARK_NOT_REDISTRIBUTABLE else
                    {"spdx": "NOASSERTION", "holder": "Codemasters / Electronic Arts",
                     "notes": "Converted from the user's own DiRT Rally 2.0 install, for testing. Licence not asserted."}),
        "provenance": {"type": "converted",
                       "detail": "dr2-extract reads the stage; the Dirt2 Stage Importer imports it into Blender, where it "
                                 "may have been edited, and writes this track.",
                       "converted_from": [
                           {"format": "DiRT Rally 2.0", "tool": "dr2-extract (acr-extrastages, with the Dirt2 Stage Importer patch)",
                            "source": f"{s.stage_id} ({s.stage_name}), {s.location_name}", "date": today, "lost": lost},
                           {"format": "Blender", "tool": "Dirt2 Stage Importer", "tool_version": version,
                            "source": os.path.basename(bpy.data.filepath) or "unsaved scene", "date": today}]}}}
    if bpy.data.filepath:
        try:
            rel = os.path.relpath(bpy.data.filepath, out_dir).replace("\\", "/")
            doc["_metadata"]["authoring_source"] = {"uri": rel, "tool": "Blender", "tool_version": bpy.app.version_string}
        except ValueError:
            pass                                   # another drive: no relative path
    loc = (st or {}).get("location") or {}
    ti = {"name": s.stage_name or s.stage_id, "layout": s.stage_id, "location": s.location_name or loc.get("name", "")}
    if (st or {}).get("track_type"):
        ti["type"] = str(st["track_type"])                    # DR2's own track_type (stage.json), not a fixed value
    country = STJ_COUNTRY.get(str(loc.get("country", "")).lower())
    if country:
        ti["country"] = country
    if (st or {}).get("length_m"):
        # track_info.length is compared with the whole reference line, which includes DR2's run-up and run-out
        ti["x_dr2"] = {"competitive_length_m": round(float(st["length_m"]), 2), "stage_id": s.stage_id}
    ti["short_name"] = s.stage_name or s.stage_id
    # approved 2026-11-25: no fictional flag, no tags and no direction deduced from the stage name (DR2's route attribute is
    # "forwards" on every route, so it says nothing about reversal); the raw attribute and country text are kept as DR2 gave them
    ti.setdefault("x_dr2", {})["direction"] = (st or {}).get("direction")
    if loc.get("country"):
        ti["x_dr2"]["country"] = loc["country"]
    doc["track_info"] = ti
    side = _stj_sidecar(ir_dir, out_dir, log)
    if side:
        ti.setdefault("x_dr2", {})["source_data"] = side

    route = bpy.data.objects.get(s.route_object)
    cl, d0 = _stj_centreline(st, route, s)
    if cl:
        doc["reference"] = {"centerline": cl}

    # timing: DR2's start, splits and finish by their route distance; the stop marker projected onto the line
    if cl:
        timing, splits = {}, []
        for t in (st or {}).get("timing") or []:
            sv = round(float(t["distance"]) - d0, 2) if d0 is not None and t.get("distance") is not None \
                else round(_stj_project(cl, [t["position"][0], -t["position"][2]]), 2)
            if t["type"] == "start":
                timing["start"] = {"s": sv}
            elif t["type"] == "finish":
                timing["finish"] = {"s": sv}
            elif t["type"] == "time":
                splits.append({"id": f"split_{len(splits) + 1}", "s": sv})
        if not st:
            for name, key in (("STJ::timing::start", "start"), ("STJ::timing::finish", "finish"),
                          ("DR2_Start", "start"), ("DR2_Finish", "finish")):
                o = bpy.data.objects.get(name)
                if o is not None:
                    timing[key] = {"s": round(_stj_project(cl, o.matrix_world.translation), 2)}
        stop = bpy.data.objects.get("STJ::timing::stop") or bpy.data.objects.get("DR2_Stop")
        if stop is not None:
            sv = round(_stj_project(cl, stop.matrix_world.translation), 2)
            if "finish" not in timing or sv > timing["finish"]["s"]:
                timing["stop"] = {"s": sv}
        if splits:
            timing["split_points"] = splits
        # DR2's shake_finish marker (end of the shakedown): a control of kind 'other' at DR2's position (approved 2026-11-30)
        shakes = [t for t in (st or {}).get("timing") or [] if t["type"] == "shake_finish"]
        for i, t in enumerate(shakes):
            q = t["position"]
            timing.setdefault("controls", []).append(
                {"id": "shake_finish" if len(shakes) == 1 else f"shake_finish_{i + 1}", "kind": "other",
                 "position": [round(q[0], 3), round(-q[2], 3), round(q[1], 3)], "x_dr2": {"type": "shake_finish"}})
        if timing:
            doc["timing"] = timing
        if st and d0 is not None:
            lead = []
            notes = _stj_pacenotes(st, d0, lead)
            if notes:
                doc["race"] = {"pacenotes": {"scale": "ascending_1_6", "notes": notes,
                                             "_note": "s is where DR2's co-driver calls each note; the feature usually "
                                                      "follows 50-150 m later"}}
                if lead:
                    doc["race"]["pacenotes"]["x_dr2"] = {"distance_calls_before_first_note_m": lead}

    if cl:
        cloth_edges, cloth_lost = _stj_cloth_edges(ir_dir, cl, log)
        if cloth_edges:
            doc["edges"] = cloth_edges
        if cloth_lost:
            lost.append(cloth_lost)

    cam_block, cam_lost = _stj_cameras(ir_dir, log)
    if cam_block:
        doc["cameras"] = cam_block
    if cam_lost:
        lost.append(cam_lost)

    bodies = []
    for o in sorted(bpy.data.objects, key=lambda o: o.name):
        raw = o.get("dr2_water")
        if o.type != "MESH" or not raw:
            continue
        wi = json.loads(raw)
        prim = (info.get("water") or {}).get(o.name)
        if not prim:
            continue                                   # not in the USD (hidden): nothing for the body to point at
        nm = wi["patch"].lower()
        kind = "other"                       # approved 2026-11-25: no kind guessed from the patch name (kind is required by the schema)
        bodies.append({"id": _stj_id(o.name), "name": o.name, "kind": kind, "physical": False,
                       "mesh": {"mesh_ref": "visual", "prim": prim},
                       "x_dr2": {"patch": wi["patch"], "water_type": wi["type"], "waterdef": wi["waterdef"],
                                 "note": "A visual water surface only (DR2's interactive water patch). DR2's depth, flow and "
                                         "wading behaviour are not known, so the body is not physical."}})
    if bodies:
        doc.setdefault("water", {})["bodies"] = bodies

    # layouts are not written: the reversed / forward partner stage is found by the stage NAME (regex), a guess not yet approved
    # (conversion-rigorous audit 2026-11-25); the partner's own route stays a separate stage
    lay = _stj_layouts(ir_dir, st, log) if STJ_WRITE_LAYOUTS else []
    if lay:
        doc["layouts"] = lay

    envo = bpy.data.objects.get("STJ::environment::environment")
    if envo is not None and envo.get("stj", None) is not None:
        e = envo["stj"]
        doc["environment"] = json.loads(json.dumps(e.to_dict() if hasattr(e, "to_dict") else e))
    lights = []
    for o in sorted(bpy.data.objects, key=lambda o: o.name):
        if o.type != "LIGHT" or o.get("dr2_light") != "volumetrics":
            continue
        mw = o.matrix_world
        d = (mw.to_quaternion() @ Vector((0, 0, -1))).normalized()
        half = o.data.spot_size / 2.0
        lights.append({"id": f"dr2_cone_{len(lights):03d}", "kind": "other", "type": "spot",
                       "position": [round(v, 3) for v in mw.translation], "direction": [round(v, 5) for v in d],
                       "outer_cone_angle": round(half, 5), "inner_cone_angle": round(half * (1.0 - o.data.spot_blend), 5),
                       "range": float(o.get("dr2_cone_length", 0)) or None,
                       "x_dr2": {"source": "volumetrics.fx cone of " + str(o.get("dr2_template", "")),
                                 "_note": "DR2 draws this beam as a white cone mesh; position, axis, angle and range come from that mesh. "
                                          "Intensity and schedule are not in the data, so they are left out."}})
        if lights[-1]["range"] is None:
            del lights[-1]["range"]
    if lights:
        doc.setdefault("environment", {}).setdefault("lighting", {})["lights"] = lights
    loc_id = re.sub(r"_route_\d+$", "", str(loc.get("id") or "").lower())           # e.g. spain_rally_01, twin_peaks, mettet_rallycross
    geo = STAGE_GEO.get(loc_id)
    if geo:
        env_ = doc.setdefault("environment", {})
        env_["geo_reference"] = {"latitude": geo["lat"], "longitude": geo["lon"]}
        env_["timezone"] = geo["tz"]
        env_.setdefault("x_dr2", {})["geo_reference_note"] = (
            f"APPROXIMATE. The latitude and longitude ({geo['place']}) are the centre of the real roads (or, for a circuit, the venue) "
            "that a fan map, Nizcik's Google My Maps 'Dirt Rally 2.0 Real Life locations', traces for this DR2 location. They are NOT "
            "in the game's data: DR2's world frame is not georeferenced and its stages are not exact copies of real roads, so the "
            "track does not sit on this point and the coordinates must not be used to place it on a map or to fetch terrain.")
    lines = []
    for o in sorted(bpy.data.objects, key=lambda o: o.name):
        ml = re.match(r"STJ::line::(\w+)$", o.name)
        if not ml or o.type != "CURVE" or not o.data.splines:
            continue
        sp = o.data.splines[0]
        pl = [o.matrix_world @ Vector(q.co[:3]) for q in sp.points] if sp.type == "POLY" else [o.matrix_world @ q.co for q in sp.bezier_points]
        props = o.get("stj", None)
        props = json.loads(json.dumps(props.to_dict() if hasattr(props, "to_dict") else (props or {})))
        lines.append({"id": ml.group(1), **props, "points": [[round(v, 3) for v in q] for q in pl]})
    if lines:
        doc.setdefault("race", {})["racing_lines"] = lines
        doc["_metadata"]["provenance"]["converted_from"][0]["lost"].append(
            "assumption approved by the user: race.racing_lines[ai_optimal] is DR2's AI line (ai_track.xml), not a measured racing line")

    ems = []
    for o in sorted(bpy.data.objects, key=lambda o: o.name):
        me_ = re.match(r"STJ::emitter::(\w+)$", o.name)
        if not me_:
            continue
        props = o.get("stj", None)
        ent = {"id": me_.group(1), **json.loads(json.dumps(props.to_dict() if hasattr(props, "to_dict") else (props or {})))}
        if o.type == "CURVE" and o.data.splines:
            sp = o.data.splines[0]
            ent["path"] = [[round(v, 3) for v in (o.matrix_world @ Vector(q.co[:3]))] for q in sp.points]
        else:
            ent["position"] = [round(v, 3) for v in o.matrix_world.translation]
        ems.append(ent)
    if ems:
        au = doc.setdefault("audio", {})
        au["emitters"] = ems
        extras = scene.get("dr2_audio_extras")
        if extras:
            au.setdefault("x_dr2", {}).update(json.loads(extras))

    # resets: not written (approved 2026-11-25). DR2 resets the car onto route_N/resetlines.cqtc, whose payload is not decoded; the
    # raw container stays in dr2_source.
    if ((st or {}).get("respawn") or {}).get("resetlines"):
        doc["_metadata"]["provenance"]["converted_from"][0]["lost"].append(
            "reset lines: resetlines.cqtc is not decoded, so STJ marshals.reset is not written")

    # start grid (STJ::grid::<n> / STJ::spawn::<id> empties made from DR2's grids.pssg)
    grid, spawns = [], []
    for o in sorted(bpy.data.objects, key=lambda o: o.name):
        mg = re.match(r"STJ::(grid|spawn)::(\w+)$", o.name)
        if not mg:
            continue
        pose = o.get("stj", {}).get("pose") if hasattr(o.get("stj", None), "get") else None
        if pose is None:
            x, y, z = o.location
            pose = {"position": [round(x, 3), round(y, 3), round(z, 3)], "heading": round(float(o.rotation_euler[2]), 5)}
        pose = {"position": [float(v) for v in pose["position"]], "heading": float(pose["heading"])}
        if mg.group(1) == "grid" and mg.group(2).isdigit():
            grid.append({"position": int(mg.group(2)), "pose": pose})
        elif mg.group(1) == "spawn":
            spawns.append({"id": mg.group(2), "pose": pose})
    if grid or spawns:
        rc = doc.setdefault("race", {})
        if grid:
            rc["grid"] = sorted(grid, key=lambda g: g["position"])
        if spawns:
            rc["spawns"] = spawns

    sl_block, sl_lost = _stj_start_lights(ir_dir, log)
    if sl_block:
        doc.setdefault("race", {})["start_procedure"] = {"lights": sl_block}
    if sl_lost:
        lost.append(sl_lost)

    doc["geometry"] = {"meshes": [{"id": "visual", "uri": geom_rel, "roles": ["visual"],
                                   "_note": "terrain, vista and objects"}]}
    if info.get("decals_rel"):
        doc["geometry"]["meshes"].append({"id": "decals", "uri": info["decals_rel"], "roles": ["decal"],
                                          "decal": {"on": "terrain", "opacity_primvar": "displayOpacity"},
                                          "_note": "road decals: tyre marks, dirt and paint on the terrain"})
    if info.get("collision_rel"):
        doc["geometry"]["meshes"].append({"id": "collision", "uri": info["collision_rel"], "roles": ["collision"],
                                          "_note": "DR2's drivable ground and its drivable mesh shapes, one GeomSubset per DR2 surface code; "
                                                   "object collision primitives, one material per DR2 surface code of their shapes"})

    doc["geometry"]["meshes"].sort(key=lambda m_: m_["id"])      # the order Blender gives the STJ::mesh collections
    hf_block, hf_lost = _stj_heightfield(ir_dir, log)
    if hf_block:
        doc["geometry"]["x_dr2"] = {"heightfield": hf_block}
    if hf_lost:
        lost.append(hf_lost)
    # surfaces: one per DR2 surface code, bound per collision GeomSubset
    lib, bindings, faces = {}, [], {}
    dr2_surfaces = {x.get("code"): x for x in (st or {}).get("surfaces") or []}
    ocol_ = (((st or {}).get("objects") or {}).get("collision") or {})
    for part in ("drivable", "dr2"):                       # drivable mesh shapes, then the object collision shapes
        for code, v in ((ocol_.get(part) or {}).get("surfaces") or {}).items():
            dr2_surfaces.setdefault(code, {"code": code, "dr2": v.get("dr2")})
    unmapped_surfaces = {}
    for c in info["collision"]:
        sid_ = "dr2_" + _stj_id(c["code"])
        d2 = (dr2_surfaces.get(c["code"]) or {}).get("dr2") or {}
        mech = str(d2.get("mechanics") or "")
        cls = next((k for rx, k in STJ_MECHANICS_CLASS if mech and re.search(rx, mech)), None)
        if cls is None:
            unmapped_surfaces.setdefault(mech or "no DR2 surface entry", []).append(c["code"])
            continue
        lib.setdefault(sid_, {"name": f"DR2 {c['code']}", "class": cls, "x_dr2": {"code": c["code"]}})
        # DR2's own numbers and classes for the surface (friction, mechanics, audio, particle, mud, base chain), as DR2 gives
        # them: STJ's surface factors are relative to a reference tyre and road, so they are not mapped, only kept
        if c["code"] in dr2_surfaces and dr2_surfaces[c["code"]].get("dr2"):
            lib[sid_]["x_dr2"]["dr2"] = dr2_surfaces[c["code"]]["dr2"]
        # by material name: each DR2 surface code has one physics material, bound to its faces' GeomSubsets
        if not any(b["material"] == c["material"] for b in bindings):
            bindings.append({"mesh_ref": "collision", "material": c["material"], "surface": sid_})
        faces[sid_] = faces.get(sid_, 0) + c["faces"]
    if lib:
        doc["surfaces"] = {"library": lib, "bindings": bindings}      # no default surface and no primary_surface (approved 2026-11-25)
    if unmapped_surfaces:
        msg = ("collision materials without an STJ surface (not in surfaces; their faces keep the material name in the USD): "
               + "; ".join(f"{t}: {', '.join(sorted(set(cs)))}" for t, cs in sorted(unmapped_surfaces.items())))
        doc["_metadata"]["provenance"]["converted_from"][0]["lost"].append(msg)
        log.warn(msg)

    ground = _stj_ground(info, ir_dir, w, log)
    if ground:
        doc["ground"] = ground

    # scenery: one prototype per shared object mesh, placed by its PointInstancer
    protos, inst, pid_of = {}, [], {}
    # the coarser levels of an object (<template>@lod<k>) are not prototypes of their own: they are the prototype's lods[]
    lod_entries = [p for p in info["prototypes"] if p.get("lod_of") and p.get("lod_level", 0) > 0]
    for p in [p for p in info["prototypes"] if p not in lod_entries]:
        pid = _stj_id(p["key"])
        k = 1
        while pid in protos:
            k += 1
            pid = f"{_stj_id(p['key'])}_{k}"
        pid_of[p["key"]] = pid
        cls, cls_from_table = _stj_class(p["key"], p.get("shape_class"))
        xd = {"template": p["key"], "collider": p["collider"],
              "class_source": "dr2 shape_class table" if cls_from_table else
              ("'other': the converter's table has no entry for DR2's shape class" if p.get("shape_class") else
               "'other': DR2 gives the object no shape class")}
        if p.get("shape_class"):
            xd.update(shape_class=p["shape_class"], material=p.get("dr2_material", ""))
        tpl = (((st or {}).get("objects") or {}).get("templates") or {}).get(p["key"])
        if tpl:
            xd["dr2_template"] = tpl                    # DR2's own description: every body and shape with its numbers
        # only exact equivalents (user decisions C1 2026-11-25 and A4 2026-11-27): "none" when DR2 gives the object no shape,
        # "box" when it is exactly one box, a trunk radius when it is exactly one cylinder; STJ has no exact value for the
        # rest, so `collision` is left out (the full shapes are in x_dr2.dr2_template and in the collision geometry)
        shapes = [sh for body in (tpl or {}).get("bodies") or [] for sh in body.get("shapes") or []]
        col = None
        if not shapes and p["collider"].lower() == "none":
            col = "none"
        elif len(shapes) == 1 and shapes[0].get("kind") == "box":
            col = "box"
        pr = {"name": p["key"], "class": cls, "mesh": {"mesh_ref": "visual", "prim": p["prim"]}, "x_dr2": xd}
        if col is not None:
            pr["collision"] = col
        # no species: it was guessed from the template name (not approved 2026-11-25)
        if p.get("breakable") is not None:
            pr["breakable"] = bool(p["breakable"])
        if len(shapes) == 1 and shapes[0].get("kind") == "cylinder":
            radius = _stj_template_radius(st, p["key"])
            if radius:
                pr["collision_radius"] = round(radius, 3)
        if p["size"] and p["size"][2] > 0:
            pr["height"] = round(float(p["size"][2]), 2)
            r = max(p["size"][0], p["size"][1]) / 2
            if r > 0:
                pr["radius"] = round(float(r), 2)
        protos[pid] = pr
        ent = {"prototype": pid, "usd": {"mesh_ref": "visual", "prim": p["instancer"]}}
        if p.get("ground_cover"):
            ent["x_dr2"] = {"fallback_for_scatter": True,
                            "_note": "a baked reproduction of DR2's grass; an engine that grows grass from scenery.scatter "
                                     "should skip these instances"}
        inst.append(ent)
    n_lods = 0
    for p in sorted(lod_entries, key=lambda q: q["lod_level"]):
        pid = pid_of.get(p["lod_of"])
        if pid is None:
            continue
        pr = protos[pid]
        # no switch_distance (approved 2026-11-25): it came from the importer's reading of DR2's lod value, not from the game;
        # DR2's own lod value of the level is kept as it is
        pr.setdefault("lods", []).append({"prim": p["prim"], "level": int(p["lod_level"])})
        pr["x_dr2"].setdefault("lod_values", {})[str(int(p["lod_level"]))] = p.get("lod_value")
        n_lods += 1
        if p["count"]:
            raise RuntimeError(f"STJ: {p['count']} placements on the coarser level {p['key']}; every placement carries the full mesh")
    if n_lods:
        log.info(f"STJ: {n_lods} coarser levels of detail listed as prototype lods")
    # DR2's shader drives these animations (no keyframes): STJ's engine-driven animated object (spec 8.5)
    flipbooks = json.loads(context.scene.get("dr2_flipbooks") or "{}")
    animated = []
    for p in [p for p in info["prototypes"] if p not in lod_entries and p["key"] in flipbooks]:
        pid = pid_of[p["key"]]
        nodes = [p["prim"]] + [l_["prim"] for l_ in protos[pid].get("lods", [])]
        animated.append({"id": f"{pid}_texture_animation", "kind": "other", "target": {"mesh_ref": "visual", "nodes": nodes},
                         "x_dr2": {"type": "texture_frames", "shader": "object_animblend.fx", "materials": flipbooks[p["key"]],
                                   "frame_shown": 0}})
    if animated:
        doc["animated_objects"] = animated
    scatter = _stj_scatter(st, info, pid_of, protos)
    gc_lost = _stj_ground_cover_lost(st, scatter)
    if gc_lost:
        doc["_metadata"]["provenance"]["converted_from"][0]["lost"].append(gc_lost)
    if protos:
        doc["scenery"] = {"prototypes": protos, "instances": inst}
        if scatter:
            doc["scenery"]["scatter"] = scatter
    return doc


def _stj_material_lost(info, st):
    """What the materials leave out or assume (decisions of 2026-11-30), counted on the materials the USD uses."""
    used = [m for m in (bpy.data.materials.get(n) for n in info["writer"].materials) if m is not None]
    groups = {_dr2_group_key(m.get("dr2_shader_group", "")) for m in used}
    plain = [m for m in used if not m.get("dr2_rough_source") and not m.get("dr2_water_type")
             and not m.get("dr2_spec_unread") and not m.get("dr2_hidden") and "contactao" not in str(m.get("dr2_shader_group", "")).lower()]
    out = ["materials: roughness and metalness are DR2's where its pixel shaders read them from data (objects and decals: "
           "TSpecularMap green and blue, red not used; ground: the layers' TDiffuseSpecMap alpha, or on terrain_array the "
           "blue of the TNormal slices, whose normal z is rebuilt; distant terrain: terrain_track_vista_d4 the layers' colour "
           "alpha, terrain_track_vista_d4_array the blue of the last layer's normal map, terrain_lod the constant 1). Left out as run-time effects: wetness, skid marks, tyre "
           "tracks and the distant ground's change of roughness with camera distance",
           "assumption approved by the user: roughness 0.9 where no DR2 data for it was found"
           + (f" ({len(plain)} materials of this track)" if plain else " (no material of this track)"),
           "the UsdPreviewSurface of a layered ground material shows only its first layer (colour and that layer's "
           "roughness; terrain_array's fallback has the constant 0.9); the MaterialX surface carries the blend",
           "cut-out and blending follow DR2's pixel shaders per shader group; the 2/255 discard of the blended "
           "object_normalpha shaders is kept only as dr2:alpha_discard_below on the USD material"]
    if groups & set(DR2_TREE_GROUPS):
        out.append("assumption approved by the user: DR2's model materials treesheet_foliage_norm / foliage* have no shader "
                   "group of the same name; they are taken to be drawn by DR2's tree_* shaders (cut at 0.5, roughness 0.65)")
    unknown = sorted({str(m.get("dr2_shader_group")) for m in used if m.get("dr2_alpha_unknown")})
    if unknown:
        out.append("shader groups whose alpha behaviour was not read from DR2 are drawn opaque: " + ", ".join(unknown))
    no_normals = [m for m in used if m.get("dr2_normals_dropped")]
    if no_normals:
        out.append(f"{len(no_normals)} terrain_array materials pass EEVEE's 32 image samplers: their normal maps, and with "
                   "them DR2's roughness, are left out of the Blender material and its MaterialX (constant 0.9); the STJ "
                   "ground layers keep both")
    if any(m.get("dr2_water_type") for m in used):
        out.append("water: roughness is DR2's v3_surface_pbr_roughness; the IOR is an equivalent one that gives DR2's "
                   "reflection away from the shore, F0 = lerp(((1-n)/(1+n))^2, 1, metallic) from v3_surface_pbr_ior and "
                   "v3_surface_pbr_metallic (user decision); DR2's weaker reflection at the shore is not reproduced; "
                   "assumption approved by the user: one colour, the average of DR2's shallow and deep colours; the opacity is "
                   "DR2's deep alpha (approved by the user); the originals are in water.bodies[].x_dr2.waterdef. DR2's waves, "
                   "flow, foam and depth colour are not converted")
    unread = [m for m in used if m.get("dr2_spec_unread")]
    if unread:
        out.append(f"{len(unread)} materials have DR2's TSpecularMap in a format the extractor does not write ("
                   + ", ".join(sorted({str(m["dr2_spec_unread"]) for m in unread})) + "): their roughness is the constant 0.9")
    files = ((((st or {}).get("objects") or {}).get("placements") or {}).get("files") or {})
    for kind, f in sorted(files.items()):
        if f.get("error"):
            out.append(f"{kind}.bin could not be read, its placements are missing: {f['error']}")
        if f.get("degenerate"):
            out.append(f"{kind}.bin: {f['degenerate']} records with a matrix that cannot be placed (an axis of length zero "
                       "or a value that is not a number), counted in the whole file, are not written")
    tpls = (((st or {}).get("objects") or {}).get("templates") or {}).values()
    if any(sh.get("kind") == "capsule" for t in tpls for b in t.get("bodies") or [] for sh in b.get("shapes") or []):
        out.append("assumption approved by the user: in DR2's capsule collision shapes, height is the straight section "
                   "without the round ends (8-segment mesh in the object collision)")
    return out


def _import_water(ir_dir, col, log):
    """The location's interactive water (niwater.pssg via dr2-extract stage-water: render/water.glb + water.json) as visual
    water surfaces in `col`. Each mesh gets a Principled water material coloured from DR2's waterdefs (shallow colour / alpha,
    IOR, roughness of the patch's water type). Returns the objects; each carries dr2_water (JSON: patch, type, waterdef)."""
    p = os.path.join(ir_dir, "render", "water.glb")
    jp = os.path.join(ir_dir, "render", "water.json")
    if not (os.path.isfile(p) and os.path.getsize(p) > 0 and os.path.isfile(jp)):
        return []
    info = json.load(open(jp, encoding="utf-8"))
    types = {re.sub(r"^.*#", "", x["uri"]): x["type"] for x in info.get("patches") or []}
    objs = _import_glb(p, col, log)
    for o in objs:
        if o.type != "MESH":
            continue
        base = re.sub(r"\.\d{3}$", "", o.name)
        wtype = types.get(base) or types.get(re.sub(r"^water_", "", base)) or next(iter(types.values()), "Water")
        # the patch says "water", the waterdefs file "Water": match the type name without case (Twin Peaks' puddle came out with the
        # default colour and an empty waterdef)
        wd = next((v for k, v in (info.get("water_defs") or {}).items() if k.lower() == str(wtype).lower()), None) or {}
        v3 = wd.get("v3") or {}
        v2 = wd.get("v2") or {}

        def col3(key, default):
            try:
                return [float(x) for x in (v3.get(key) or "").split()][:3] or default
            except ValueError:
                return default
        shallow = col3("v3_shallow_colour", [0.2, 0.3, 0.35])
        deep = col3("v3_deep_colour", shallow)
        # one colour only: the average of DR2's shallow and deep colours (approved 2026-11-30; both stay in dr2_water.waterdef);
        # the opacity is DR2's deep alpha
        shallow = [(a_ + d_) / 2 for a_, d_ in zip(shallow, deep)]
        alpha = float(v3.get("v3_deep_alpha") or v3.get("v3_shallow_alpha") or 0.7)
        mat = bpy.data.materials.new(f"DR2_Water_{wtype}")
        mat.use_nodes = True
        bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        bsdf.inputs["Base Color"].default_value = (*shallow, 1.0)
        bsdf.inputs["Alpha"].default_value = max(0.05, min(1.0, alpha))
        # DR2's water surface pass (its pixel shader): roughness v3_surface_pbr_roughness; reflection head on
        # F0 = lerp(((1 - n) / (1 + n))^2, 1, e x v3_surface_pbr_metallic), n = v3_surface_pbr_ior, e = a smoothstep of the
        # water depth over v3_colour_edge_range (0 at the shore, 1 away from it). Written as the IOR that gives the same F0
        # away from the shore (approved 2026-11-30)
        def number(*values):
            v = next((x for x in values if x not in (None, "")), None)
            return None if v is None else float(v)

        n = number(v3.get("v3_surface_pbr_ior"), v2.get("waterIOR"))
        rough = number(v3.get("v3_surface_pbr_roughness"), v2.get("waterRoughness"))
        metal = number(v3.get("v3_surface_pbr_metallic"))
        if n is None or n <= 0 or rough is None or metal is None:
            raise ExportError(f"water type {wtype}: DR2's waterdef gives no surface IOR, roughness or metallic")
        f0 = ((1.0 - n) / (1.0 + n)) ** 2
        f0 += (1.0 - f0) * metal
        if not 0.0 <= f0 < 0.999:
            raise ExportError(f"water type {wtype}: reflection F0 {f0:g} cannot be written as an IOR")
        ior = (1.0 + math.sqrt(f0)) / (1.0 - math.sqrt(f0))
        bsdf.inputs["IOR"].default_value = mat["dr2_ior"] = ior
        bsdf.inputs["Roughness"].default_value = rough
        mat["dr2_water_type"] = wtype
        mat["dr2_water_f0"] = f0
        mat["dr2_rough_source"] = "waterdef v3_surface_pbr_roughness"
        mat["dr2_note"] = (f"Roughness is DR2's waterdefs surface value for this water type. The IOR {ior:.4f} is equivalent, not "
                           f"DR2's own: it gives DR2's reflection away from the shore, F0 {f0:.4f}, from v3_surface_pbr_ior {n:g} "
                           f"and v3_surface_pbr_metallic {metal:g}. The colour is the average of its shallow and deep colours and "
                           "the alpha its deep alpha. DR2's water shader (waves, flow, foam, depth colour, the weaker "
                           "reflection at the shore) is not reproduced.")
        o.data.materials.clear()
        o.data.materials.append(mat)
        o["dr2_water"] = json.dumps({"patch": base, "type": wtype, "waterdef": wd})
    log.info(f"water: {len(objs)} surfaces from niwater.pssg ({info.get('triangles')} triangles)")
    return objs


def _placeholder_sky(scene, log, strength=0.3):
    """A Sky Texture (multiple scattering) at strength 0.3 as the Blender world, so the scene is not lit by a flat grey. It is a note, not
    DR2 data: DR2's own sky and lighting are in the STJ environment (x_dr2.lighting), not here. Marked as such on the world,
    on the node and in a text block."""
    try:
        w = bpy.data.worlds.get("DR2_PlaceholderSky") or bpy.data.worlds.new("DR2_PlaceholderSky")
        w.use_nodes = True
        nt = w.node_tree
        nt.nodes.clear()
        sky = nt.nodes.new("ShaderNodeTexSky")
        sky.sky_type = "MULTIPLE_SCATTERING"
        sky.label = "Placeholder sky (not DR2 data)"
        bg = nt.nodes.new("ShaderNodeBackground")
        bg.inputs["Strength"].default_value = strength
        out = nt.nodes.new("ShaderNodeOutputWorld")
        sky.location, bg.location, out.location = (-300, 0), (0, 0), (200, 0)
        nt.links.new(sky.outputs["Color"], bg.inputs["Color"])
        nt.links.new(bg.outputs["Background"], out.inputs["Surface"])
        w["dr2_note"] = "Placeholder sky texture at strength 0.3. Not data from the game."
        scene.world = w
        txt = bpy.data.texts.get("DR2_NOTE_sky") or bpy.data.texts.new("DR2_NOTE_sky")
        txt.clear()
        txt.write("World sky: a Sky Texture (multiple scattering) at strength 0.3, added by the importer as a placeholder.\n"
                  "It is NOT data from DiRT Rally 2.0. The game's lighting is in the STJ environment (x_dr2.lighting).\n")
        log.debug("placeholder sky world added (strength 0.3, not DR2 data)")
    except Exception as e:                                   # the world is cosmetic: never stop an import for it
        log.warn(f"placeholder sky not added: {type(e).__name__}: {e}")


def _stj_ground_cover_lost(st, scatter):
    """One sentence naming every ground-cover type of this stage that has triangles but no scatter rule, and why."""
    written = {l["x_dr2"]["type_index"] for l in scatter}
    out = []
    for ty in ((st or {}).get("ground_cover") or {}).get("types") or []:
        if ty.get("index") in written or not ty.get("triangles"):
            continue
        spacing = float(ty.get("spacing_m") or 0)
        why = ("DR2 gives spacing 0: how the game places it is not reproduced, no clumps are made" if spacing <= 0 else
               "no card of the type is exported: the solid-mesh (stone) variants are left out by the user's decision of 2026-11-13 "
               "(the game does not show them where the data places them)")
        out.append(f"{ty.get('name')} (index {ty.get('index')}, {ty.get('triangles')} triangles, spacing {spacing:g} m): {why}")
    return ("ground cover not written (the data is in dr2_source/): " + "; ".join(out)) if out else None


def _stj_scatter(st, info, pid_of, protos):
    """STJ scatter rules (spec 8.2) for DR2's grass: one layer per ground-cover type of ground_cover.xml. DR2 grows a clump
    about every `spacing` metres (area / spacing^2 per triangle) on the triangles of that type, picks a variant by weight and
    scales it between the variants' scale_min and scale_max; the area is the type's density primvar on the patches mesh."""
    gc = (st or {}).get("ground_cover") or {}
    out = []
    for ty in gc.get("types") or []:
        attr = (info.get("grass_attrs") or {}).get(ty.get("index"))
        spacing = float(ty.get("spacing_m") or 0)
        if not attr or spacing <= 0:
            continue
        vs = [(pid_of.get("grass_" + v["name"]), v) for v in ty.get("variants") or []]
        vs = [(pid, v) for pid, v in vs if pid in protos and float(v.get("weight") or 0) > 0]
        if not vs:
            continue
        lo = min(float(v["scale_min"]) for _, v in vs)
        hi = max(float(v["scale_max"]) for _, v in vs)
        # grass.grs triangles are quadtree cells (spacing-sized, split finer along painted edges) and DR2 grows one clump per
        # triangle, so the clumps per m2 are triangles / area (about 10 for dense Finnish grass), not 1 / spacing^2
        ntri, area = float(ty.get("triangles") or 0), float(ty.get("area_m2") or 0)
        if ntri <= 0 or area <= 0:
            continue                      # nothing of this type on the stage (no triangles); listed by _stj_ground_cover_lost
        dens = round(ntri / area, 4)
        layer = {"id": f"dr2_grass_t{int(ty['index']):02d}",
                 "prototypes": [{"prototype": pid, "weight": float(v["weight"])} for pid, v in vs],
                 "density": dens,
                 "cull_distance": 80.0,
                 "area": {"mesh_attribute": {"mesh_ref": "visual", "attribute": attr}},
                 "seed": 20181105,
                 "x_dr2": {"type": ty.get("name"), "type_index": ty.get("index"), "spacing_m": spacing,
                           "deviation": ty.get("deviation"), "noise_tiling": ty.get("noise_tiling"),
                           "noise_influence": ty.get("noise_influence"), "triangles": ty.get("triangles"),
                           "area_m2": ty.get("area_m2"), "variants": ty.get("variants"),
                           "_note": "density = triangles / area of the type (assumed: one clump per grass.grs triangle, as dr2-extract's clumps count; "
                                    "approved by the user). It is not DR2's run-time distribution: DR2's deviation "
                                    "and noise are not applied, nor is DR2's density mask (candidates only exist where its variation texture exceeds "
                                    "spacing*0.1). scale_range spans all variants at the game's scale; each variant's own range is in variants."}}
        if lo > 0 and hi >= lo:
            layer["scale_range"] = [round(lo, 4), round(hi, 4)]
        out.append(layer)
    return out


_TEX_SCALING = {}


def _texture_scaling(ir_dir, ref):
    """{"scale": [r,g,b,a], "min": [r,g,b,a]} of a texture reference ("file.pssg#name.tga") from <ir>/textures/texture_scaling.json
    (dr2-extract stage-textures), or None."""
    if not ir_dir or not ref:
        return None
    if ir_dir not in _TEX_SCALING:
        p = os.path.join(ir_dir, "textures", "texture_scaling.json")
        _TEX_SCALING[ir_dir] = json.load(open(p, encoding="utf-8")) if os.path.isfile(p) else {}
    return _TEX_SCALING[ir_dir].get(ref.split("#")[-1])


def _stj_ground(info, ir_dir, w, log):
    """STJ ground (spec §8.7) for the DR2 ground materials: detail layers, palettes, vertex_top3 weights, macro maps."""
    entries = {}
    for fn in ("terrain.materials.json", "terrain_high.materials.json", "terrain_route.materials.json", "terrain_high_route.materials.json"):   # _route: <route>/routesplit.pssg's tiles
        mj = os.path.join(ir_dir, "render", fn) if ir_dir else ""
        if mj and os.path.isfile(mj):
            for e in json.load(open(mj, encoding="utf-8")):
                entries.setdefault(e["name"], e)
    layers, mats = {}, []

    def image(ref, colorspace=None):
        if not ref:
            return None
        name = os.path.splitext(ref.split("#")[-1])[0] + ".dds"
        img = bpy.data.images.get(name)
        if img is None:
            p = os.path.join(ir_dir, "textures", name)
            if os.path.isfile(p):
                img = bpy.data.images.load(p, check_existing=True)
        if img is not None and colorspace:
            img.colorspace_settings.name = colorspace
        return img

    def uri(img):
        return w.texture(img) if img is not None else None

    def luri(img, want_alpha=False):
        """A layer texture as (uri, DDS header or None): the game's DDS kept as it is (spec 8.7); data rasters use uri()."""
        return w.layer_texture(img, want_alpha)

    def normal(img):
        """Layer normal map entry: the game's own normal map DDS (BC3 / BC7 as DR2 stores it); its green points down."""
        u, hdr = luri(img)
        if not u:
            return None
        return {"uri": u}

    done = set()
    for t in info["terrain"]:
        for bname, fam in t["materials"].items():
            if bname in done:
                continue
            done.add(bname)
            e = entries.get(bname) or entries.get(re.sub(r"\.\d{3}$", "", bname))
            usd_mat = w.materials.get(bname)
            if e is None or usd_mat is None:
                log.debug(f"STJ ground: {bname} has no materials.json entry; left to its USD material")
                continue
            tex = {x["parameter"]: x["texture"] for x in e.get("textures") or []}
            consts = e.get("constants") or {}
            macro = []
            atlas = "st" if fam == "array" else "UVMap_002"
            # the colour map and light map are addressed by the section atlas UV (ST1.xy -> UVMap.002); a tile without an ST1
            # stream (infield tiles away from the road) has none, so the macro layers are left out for the material
            no_atlas = fam != "array" and any(
                (bpy.data.objects.get(x.get("object")) is not None and bname in x["materials"]
                 and bpy.data.objects[x["object"]].data.uv_layers.get("UVMap.002") is None) for x in info["terrain"])
            for kind, key in (("tint", "TColourMap"), ("occlusion", "TAmbientOcclusion")):
                if no_atlas:
                    break
                img_m = image(tex.get(key), None if kind == "tint" else "Non-Color")
                if img_m is not None and kind == "tint":
                    img_m.colorspace_settings.name = _dr2_dds_colorspace(bpy.path.abspath(img_m.filepath))
                u = uri(img_m)
                if u:
                    entry = {"kind": kind, "uri": u, "texcoord": atlas, "encoding": "grey_centred"}
                    if kind == "tint":
                        d = _dr2_cm_decode(ir_dir, tex.get(key))
                        srgb = img_m.colorspace_settings.name == "sRGB"
                        texel = "srgb_to_linear(texel)" if srgb else "texel"
                        entry["x_dr2"] = {
                            "texel_colour_space": "sRGB" if srgb else "linear",
                            "range_scale": d["scale"], "range_min": d["min"],
                            "range_source": "PNTEXTURESCALING" if d["stored"] else "none stored for this map: 1 and 0",
                            "decode": {"combine": "multiply",
                                       "formula": f"multiplier = {texel} * scale + offset (per channel), multiplied into the layer colour",
                                       "scale": [round(v * DR2_CM_GAIN, 6) for v in d["scale"]],
                                       "offset": [round(v * DR2_CM_GAIN, 6) for v in d["min"]]},
                            "_note": "From DR2's ground pixel shaders: albedo x (colour map x range_scale + range_min) x 4.594793 x 0.96, "
                                     "the map sampled in its own colour space. encoding grey_centred (2 x stored value) is only an "
                                     "approximation of it."}
                    else:
                        entry["x_dr2"] = {"decode": {"combine": "multiply",
                                                     "formula": "multiplier = texel * scale + offset (per channel), multiplied into the layer colour",
                                                     "scale": [2.0, 2.0, 2.0], "offset": [0.0, 0.0, 0.0]},
                                          "_note": "0.5 is neutral: multiplier = 2 * texel. DR2's own shaders use this map for shadow and "
                                                   "ambient light, not on the colour."}
                    macro.append(entry)
            gm = {"mesh_ref": "visual", "material": usd_mat.GetPrim().GetName(),
                  "weights": {"encoding": "vertex_top3", "weights": "stj_surf_weights",
                              "indices": ["stj_surf_layers_0", "stj_surf_layers_1", "stj_surf_layers_2"]}}
            if fam == "array":
                base = os.path.splitext(tex.get("TDiffuse", "").split("#")[-1])[0]
                nbase = os.path.splitext(tex.get("TNormal", "").split("#")[-1])[0]
                palette = []
                for k in range(25):
                    img = image(f"{base}_slice{k}.dds", "sRGB")
                    if img is None:
                        break
                    lid = _stj_id(f"{base}_{k}")
                    slot = k + 1
                    scale = float(consts.get(f"WorldUVScale{slot}", DR2_BASE_UV_SCALE) or DR2_BASE_UV_SCALE)
                    road = float(consts.get(f"DifUV{slot}", 1)) == 0
                    if lid not in layers:
                        au, ah = luri(img, True)
                        layer = {"name": f"{base} slice {k}", "albedo": {"uri": au, "alpha": "height", "height_in_alpha": True},
                                 "tile": round(1.0 / scale, 4),
                                 "projection": {"texcoord": "UVMap_001", "scale": 8.0} if road else "world_xy",
                                 "height_contrast": float(consts.get(f"Thickness{slot}", 1.0)),
                                 "x_dr2": {"slice": k, "DifUV": 0 if road else 1, "WorldUVScale": scale}}
                        nm = normal(image(f"{nbase}_slice{k}.dds")) if nbase else None
                        if nm:
                            layer["normal"] = nm
                            layer["roughness"] = {"uri": nm["uri"], "channel": "b"}
                            layer["x_dr2"]["normal_green"] = "down"
                            layer["x_dr2"]["normal_blue"] = "roughness: the normal's z is rebuilt from x and y"
                        layers[lid] = layer
                    palette.append(lid)
                if not palette:
                    continue
                gm.update(palette=palette, blend={"method": "height", "height_influence": DR2_HEIGHT_INFLUENCE,
                                                  "depth": DR2_BLEND_DEPTH})
            else:
                pal = []
                slots = _dr2_layer_slots(tex)
                kind_ = _dr2_ground_kind(e.get("shader_group"))
                for n, is_world in zip(slots, DR2_LAYER_WORLD[kind_]):
                    img = image(tex.get(f"TDiffuseSpecMap{n}"), "sRGB")
                    if img is None:
                        break
                    sc = _vec4(consts, f"Map{n}UVScaleAndOffset", [1, 1, 0, 0])
                    lid = _stj_id(os.path.splitext(tex[f"TDiffuseSpecMap{n}"].split("#")[-1])[0]) + "_x" + f"{sc[0]:g}".replace(".", "p").replace("-", "m").replace("+", "")   # ids are [a-z0-9_]+ (0.5 -> 0p5)
                    lid += "_w" if is_world else ""                 # the same texture on the world and on the mesh UV differ
                    if lid not in layers:
                        # the alpha of TDiffuseSpecMap is the layer's roughness (read from DR2's pixel shaders), not height
                        au, ah = luri(img, True)
                        layer = {"name": tex[f"TDiffuseSpecMap{n}"].split("#")[-1],
                                 "albedo": {"uri": au, "alpha": "roughness"},
                                 "x_dr2": {"Map_UVScaleAndOffset": sc, "albedo_alpha": "roughness"}}
                        if is_world:
                            # DR2's shader: u = world X / Map.x, so Map.x is the repeat in metres
                            layer["tile"] = round(sc[0], 4)
                            layer["projection"] = "world_xy"
                        else:
                            # mesh UV: DR2 repeats Map.x times per ST0 unit; ST0 is 0.1741 uv per metre on the road
                            # strips (DR2_STRIP_UV_PER_METRE), so uv x 5.74 = metres and tile = 5.74 / Map.x metres
                            layer["tile"] = round(DR2_STRIP_M_PER_UV / sc[0], 4) if sc[0] else 1.0
                            layer["projection"] = {"texcoord": "st", "scale": round(DR2_STRIP_M_PER_UV, 4)}
                        nm = normal(image(tex.get(f"TNormalMap{n}")))
                        if nm:
                            layer["normal"] = nm
                            layer["x_dr2"]["normal_green"] = "down"
                        layers[lid] = layer
                    pal.append(lid)
                if len(pal) < 2:
                    continue
                mask_img = image(tex.get("TBlendMap2"), "Non-Color")
                mask = uri(mask_img)
                xd = {"shader": e.get("shader_group"), "blend_mask": mask, "constants": consts}
                wet = None if no_atlas else uri(image(tex.get("TWetMask"), "Non-Color"))
                if wet:
                    xd["wet_mask"] = {"uri": wet, "texcoord": atlas}
                    macro.append({"kind": "wetness", "uri": wet, "texcoord": atlas})
                # DR2 (as read by _dr2_blend_group): blend = clamp((2 w - 1 + m - 0.5) * S + 0.5), w the painted weight of layer 2,
                # m the mask, S = BlendMaskSoftness. STJ's mask blend is clamp((share - k) / softness + 0.5) with share = w for
                # two layers. Equal when k = 0.75 - m / 2 and softness = 1 / (2 S): the mask is written remapped, exactly.
                bmask = _vec4(consts, "BlendMaskUVScale", [0, 0, 0, 0])
                # DR2 reads the mask on layer 2's coordinates; terrain_infield also multiplies them by BlendMaskUVScale
                mask_world = DR2_LAYER_WORLD[kind_][1]
                m2sc = _vec4(consts, f"Map{slots[1]}UVScaleAndOffset", [1, 1, 0, 0])[0]
                mbm = bmask[0] if kind_ == "terrain_infield" else 1.0
                mask_tile = (m2sc / mbm if mask_world else DR2_STRIP_M_PER_UV / (m2sc * mbm)) if m2sc and mbm else 0.0
                soft = consts.get("BlendMaskSoftness", 5.0)
                soft = float(soft[0] if isinstance(soft, list) else soft)
                k_uri = w.texture(mask_img, mask_k=True) if mask_img is not None else None
                if k_uri and mask_tile > 0 and soft > 0:
                    gm.update(palette=pal, blend={"method": "mask", "softness": round(1.0 / (2.0 * soft), 4),
                                                  "mask": {"uri": k_uri, "channel": "gray", "tile": round(mask_tile, 4),
                                                           "projection": "world_xy"}}, x_dr2=xd)
                    # the STJ mask projection only allows world_xy / road: DR2's mesh-UV masks (terrain_road) are also given here
                    if mask_world:
                        xd["mask_projection"] = {"mapping": "world_xy", "exact": True}
                    else:
                        xd["mask_projection"] = {"mapping": "uv", "texcoord": "st", "scale": round(DR2_STRIP_M_PER_UV, 4),
                                                 "tile": round(mask_tile, 4), "exact": False,
                                                 "_note": "blend.mask.projection says world_xy because the STJ standard has no UV projection for "
                                                          "masks; this is DR2's own mapping (the mesh's first UV set x scale = metres). A "
                                                          "consumer with a UV projection should use this."}
                    xd["mask_remap"] = {"k": "0.75 - m / 2", "softness": "1 / (2 * BlendMaskSoftness)", "original": mask,
                                        "BlendMaskSoftness": soft, "BlendMaskUVScale": bmask[:2],
                                        "_note": "the remap is exact for the blend as the Dirt2 Stage Importer approximates it; the "
                                                 "mask tile is DR2's repeat (mask_projection says whether on world or mesh UV)"}
                else:
                    gm.update(palette=pal, blend={"method": "linear"}, x_dr2=xd)
                    xd["_note"] = "no usable blend mask: STJ gets the painted weight only (linear blend)"
            used = ({"TDiffuse", "TNormal", "TColourMap", "TAmbientOcclusion"} if fam == "array" else
                    {f"TDiffuseSpecMap{k}" for k in slots} | {f"TNormalMap{k}" for k in slots} |
                    {"TBlendMap2", "TWetMask", "TColourMap", "TAmbientOcclusion"})
            other = {}
            for prm, ref in tex.items():
                if prm in used:
                    continue
                img_ = image(ref, "Non-Color")
                other[prm] = uri(img_) or ("not extracted: " + str(ref).split("#")[-1])
            if other:
                gm.setdefault("x_dr2", {})["other_textures"] = other
            if macro:
                gm["macro"] = macro
            mats.append(gm)
    if not mats:
        return None
    log.info(f"STJ ground: {len(mats)} layered materials, {len(layers)} detail layers; layer textures kept as DDS: "
             f"{w.counts.get('layer_dds', 0)} ({', '.join(f'{k} x{v}' for k, v in sorted(w.dds_formats.items())) or 'none'})")
    return {"layers": layers, "materials": mats}


def _stj_split_collision(out_dir, geom_rel, col_rel, log):
    """Moves /Stage/Physics from the geometry layer into its own layer; returns its name (None without collision)."""
    from pxr import Sdf, Usd, UsdGeom
    src = Sdf.Layer.FindOrOpen(os.path.join(out_dir, geom_rel))
    if src is None or not src.GetPrimAtPath("/Stage/Physics"):
        return None
    col_path = os.path.join(out_dir, col_rel)
    if os.path.exists(col_path):
        os.remove(col_path)
    st = Usd.Stage.CreateNew(col_path)
    UsdGeom.SetStageUpAxis(st, UsdGeom.Tokens.z)
    UsdGeom.SetStageMetersPerUnit(st, 1.0)
    st.SetDefaultPrim(UsdGeom.Xform.Define(st, "/Stage").GetPrim())
    dst = st.GetRootLayer()
    if not Sdf.CopySpec(src, "/Stage/Physics", dst, "/Stage/Physics"):
        raise ExportError("could not copy the collision ground into its own layer")
    del src.GetPrimAtPath("/Stage").nameChildren["Physics"]
    src.Save()
    dst.Save()
    log.debug(f"collision ground moved to {col_rel}")
    return col_rel


def _stj_split_decals(out_dir, geom_rel, dec_rel, log):
    """Moves /Stage/RoadDecals (DR2's road decals: tyre marks, dirt, paint) from the geometry layer into its own layer, with
    copies of the materials they use, so STJ can list it as a mesh with the role `decal` (spec 7.2: drawn on top of another
    mesh, blended, exempt from the cutout rule). Returns its name, or None when there are no decal meshes."""
    from pxr import Sdf, Usd, UsdGeom, UsdShade
    src_path = os.path.join(out_dir, geom_rel)
    stage = Usd.Stage.Open(src_path)
    dec = stage.GetPrimAtPath("/Stage/RoadDecals")
    if not dec or not any(q.IsA(UsdGeom.Mesh) for q in Usd.PrimRange(dec)):
        return None
    mats = set()
    for q in Usd.PrimRange(dec):
        if not q.IsA(UsdGeom.Mesh):
            continue
        for prim in [q] + [s.GetPrim() for s in UsdGeom.Subset.GetAllGeomSubsets(UsdGeom.Imageable(q))]:
            m = UsdShade.MaterialBindingAPI(prim).ComputeBoundMaterial()[0]
            if m:
                mats.add(str(m.GetPath()))
    del stage
    src = Sdf.Layer.FindOrOpen(src_path)
    dec_path = os.path.join(out_dir, dec_rel)
    if os.path.exists(dec_path):
        os.remove(dec_path)
    st = Usd.Stage.CreateNew(dec_path)
    UsdGeom.SetStageUpAxis(st, UsdGeom.Tokens.z)
    UsdGeom.SetStageMetersPerUnit(st, 1.0)
    st.SetDefaultPrim(UsdGeom.Xform.Define(st, "/Stage").GetPrim())
    UsdGeom.Scope.Define(st, "/Stage/Materials")
    dst = st.GetRootLayer()
    if not Sdf.CopySpec(src, "/Stage/RoadDecals", dst, "/Stage/RoadDecals"):
        raise ExportError("could not copy the road decals into their own layer")
    for mp in sorted(mats):
        if mp.startswith("/Stage/Materials/") and not Sdf.CopySpec(src, mp, dst, mp):
            raise ExportError(f"could not copy decal material {mp}")
    del src.GetPrimAtPath("/Stage").nameChildren["RoadDecals"]
    src.Save()
    dst.Save()
    log.debug(f"road decals moved to {dec_rel} with {len(mats)} materials")
    return dec_rel


def _write_usdz(out_dir, root_name, usdz_path, log):
    """One-file STJ track (spec §7.8): the root layer first, then every USD layer and image below out_dir, stored
    uncompressed with each member's data 64-byte aligned (the USDZ rules). Logs, the .stj.json copy and anything a
    .usdz may not hold stay out; the .blend named by authoring_source is not shipped (allowed by spec §5.2)."""
    import struct
    import zipfile
    names = []
    for dirpath, dirs, files in os.walk(out_dir):
        dirs[:] = [d for d in dirs if d != "logs"]
        for fn in files:
            rel = os.path.relpath(os.path.join(dirpath, fn), out_dir).replace("\\", "/")
            if os.path.splitext(fn)[1].lower() in USDZ_TYPES and rel != root_name and not fn.endswith(".usdz"):
                names.append(rel)
    names = [root_name] + sorted(names)
    with zipfile.ZipFile(usdz_path, "w", zipfile.ZIP_STORED) as z:
        for name in names:
            data = open(os.path.join(out_dir, name), "rb").read()
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            header = z.fp.tell() + 30 + len(name.encode("utf-8"))
            pad = (-(header + 4)) % 64
            info.extra = struct.pack("<HH", 0x1986, pad) + b"\0" * pad
            z.writestr(info, data)
    log.info(f"STJ single file: {usdz_path} ({len(names)} files, {os.path.getsize(usdz_path) / 1e6:.1f} MB)")
    return usdz_path


def export_stj(context, out_root, log, texture_format="png", mtlx=True, bake=None, usdz=False):
    """Writes the stage as an STJ track: <out>/<stage>/<stage>.usda (the STJ document in customLayerData["stj"],
    sublayering <stage>_geometry.usdc) + textures/, and with usdz the same as one <stage>.usdz. Returns the root
    layer's path."""
    from pxr import Usd, UsdGeom, Sdf
    s = context.scene.dr2_stage
    sid = s.stage_id or bpy.path.basename(bpy.data.filepath).rsplit(".", 1)[0] or "stage"
    out_dir = os.path.join(bpy.path.abspath(out_root), sid)
    os.makedirs(out_dir, exist_ok=True)
    geom_rel = f"{sid}_geometry.usdc"
    info = {}
    export_usd(context, out_root, log, texture_format, mtlx, bake, path=os.path.join(out_dir, geom_rel), info=info)
    # the drivable ground in its own layer, so STJ's collision mesh holds only DR2's physics ground
    info["collision_rel"] = _stj_split_collision(out_dir, geom_rel, f"{sid}_collision.usdc", log)
    info["decals_rel"] = _stj_split_decals(out_dir, geom_rel, f"{sid}_decals.usdc", log)
    log.mark("stj: document")
    doc = _stj_document(context, info, geom_rel, out_dir, log)
    root = os.path.join(out_dir, sid + ".usda")
    if os.path.exists(root):
        os.remove(root)
    stage = Usd.Stage.CreateNew(root)
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    layer = stage.GetRootLayer()
    layer.subLayerPaths.append(geom_rel)
    if info.get("collision_rel"):
        layer.subLayerPaths.append(info["collision_rel"])
    if info.get("decals_rel"):
        layer.subLayerPaths.append(info["decals_rel"])
    layer.defaultPrim = "Stage"
    layer.customLayerData = {"stj": json.dumps(doc, ensure_ascii=False, separators=(",", ":"))}
    layer.Save()
    _profile_text(doc)                       # the scene's base document (STJ Blender profile)
    for me in doc["geometry"]["meshes"]:        # the mesh collections hold their document entries
        c = bpy.data.collections.get(f"STJ::mesh::{me['id']}")
        if c is not None:
            c["stj"] = {k: v for k, v in me.items() if k != "id"}
    context.scene["stj_blender_profile"] = PROFILE_VERSION
    with open(os.path.join(out_dir, sid + ".stj.json"), "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1, ensure_ascii=False)     # a readable copy (STJ: a view, not a delivery form)
    log.mark(None)
    n_pn = len(((doc.get("race") or {}).get("pacenotes") or {}).get("notes") or [])
    if usdz:
        if texture_format != "png":
            log.warn("a .usdz holds only PNG / JPEG / EXR images: with DDS textures no .usdz is written (choose PNG)")
        else:
            _write_usdz(out_dir, sid + ".usda", os.path.join(out_dir, sid + ".usdz"), log)
    log.info(f"STJ track written: {root} ({len(doc.get('surfaces', {}).get('library', {}))} surfaces, "
             f"{len(doc.get('ground', {}).get('materials', []))} layered ground materials, "
             f"{len(doc.get('scenery', {}).get('prototypes', {}))} object prototypes, {n_pn} pace notes)")
    return root


def _usd_check(path, log):
    """Opens the written file again and runs USD's compliance checker; findings go to the log."""
    from pxr import Usd, UsdUtils
    st = Usd.Stage.Open(path)
    missing = set()
    for prim in st.Traverse():
        for a in prim.GetAttributes():
            if a.GetTypeName() == "asset":
                v = a.Get()
                if v and v.path and not os.path.isfile(os.path.join(os.path.dirname(path), v.path)):
                    missing.add(v.path)
    if missing:
        log.warn(f"USD: {len(missing)} texture files missing, e.g. {sorted(missing)[:3]}")
    try:
        cc = UsdUtils.ComplianceChecker(rootPackageOnly=False, skipVariants=False)
        cc.CheckCompliance(path)
        if not (cc.GetErrors() or cc.GetFailedChecks() or cc.GetWarnings()):
            log.info("USD compliance checker: clean")
        for kind, items in (("error", cc.GetErrors()), ("failed check", cc.GetFailedChecks()), ("warning", cc.GetWarnings())):
            for it in items[:20]:
                log.debug(f"USD compliance {kind}: {it}")
            if items:
                log.info(f"USD compliance: {len(items)} {kind}(s) (see the debug log)")
    except Exception as e:
        log.debug(f"USD compliance checker not run: {e}")


class _MtlxTranslator:
    """Turns a DR2 ground node group (built by _dr2_terrain_group / _dr2_blend_group from a small node vocabulary) into
    MaterialX nodes (UsdShade shaders with ND_* ids) inside a USD material. Values are typed "float" or "vector3"
    (Blender colours and vectors both become vector3); images are sampled once as color4. Attribute and UV Map nodes
    become geompropvalue reads of the primvars the mesh writer wrote (same names)."""

    def __init__(self, w, base, group_node, material=None):
        self.w, self.base, self.group, self.material = w, base, group_node, material
        self.memo = {}
        self.k = 0

    def node(self, nd, out_type, **inputs):
        from pxr import UsdShade, Sdf
        self.k += 1
        sh = UsdShade.Shader.Define(self.w.stage, f"{self.base}/n{self.k}_{nd[3:]}")
        sh.CreateIdAttr(nd)
        for name, (vtype, val) in inputs.items():
            inp = sh.CreateInput(name, vtype)
            if isinstance(val, (UsdShade.Output, UsdShade.Input)):
                inp.ConnectToSource(val)
            elif val is not None:
                inp.Set(val)
        return sh.CreateOutput("out", out_type)

    def interface_input(self, name, value):
        """A float input on the material itself (inputs:<name>), so USD tools can change it; the network reads it."""
        from pxr import Sdf
        if self.material is None:
            return float(value)
        ident = _usd_ident(name.lower().replace(" ", "_"))
        inp = self.material.GetInput(ident)
        if not inp:
            inp = self.material.CreateInput(ident, Sdf.ValueTypeNames.Float)
            inp.Set(float(value))
        return inp

    # typed helpers ----------------------------------------------------------------------------------------------------
    def T(self, t):
        from pxr import Sdf
        return {"float": Sdf.ValueTypeNames.Float, "vector2": Sdf.ValueTypeNames.Float2, "vector3": Sdf.ValueTypeNames.Float3,
                "vector4": Sdf.ValueTypeNames.Float4, "color3": Sdf.ValueTypeNames.Color3f,
                "color4": Sdf.ValueTypeNames.Color4f}[t]

    def const(self, v, t):
        from pxr import Gf
        if t == "float":
            return float(v)
        return Gf.Vec3f(*[float(x) for x in list(v)[:3]])

    def op(self, name, t, a, b=None, c=None):
        """MaterialX math on typed values: a, b, c are (output or constant)."""
        T = self.T(t)
        ins = {"in1": (T, a)}
        if b is not None:
            ins["in2"] = (T, b)
        return self.node(f"ND_{name}_{t}", T, **ins)

    def as_vec3(self, v, t):
        if t == "vector3":
            return v
        from pxr import Gf
        if not hasattr(v, "GetAttr"):
            return Gf.Vec3f(float(v), float(v), float(v))
        return self.node("ND_convert_float_vector3", self.T("vector3"), **{"in": (self.T("float"), v)})

    def as_float(self, v, t):
        if t == "float":
            return v
        if not hasattr(v, "GetAttr"):
            return float(list(v)[0])
        from pxr import Sdf
        return self.node("ND_extract_vector3", self.T("float"), **{"in": (self.T("vector3"), v), "index": (Sdf.ValueTypeNames.Int, 0)})

    # socket translation -----------------------------------------------------------------------------------------------
    def value(self, sock, want):
        """Typed value feeding an input socket: its link's translation, or its default value."""
        if sock.is_linked:
            link = sock.links[0]
            v, t = self.output(link.from_node, link.from_socket)
        else:
            dv = sock.default_value
            t = "float" if isinstance(dv, (int, float)) else "vector3"
            v = self.const(dv, t)
        return self.as_vec3(v, t) if want == "vector3" else self.as_float(v, t)

    def output(self, node, sock):
        key = (node.name, sock.identifier)
        if key not in self.memo:
            self.memo[key] = self._output(node, sock)
        return self.memo[key]

    def _output(self, n, sock):
        from pxr import Sdf, Gf
        F, V3 = self.T("float"), self.T("vector3")
        if n.type == "GROUP_INPUT":
            gi = self.group.inputs.get(sock.name) if self.group is not None else None
            return self.interface_input(sock.name, gi.default_value if gi is not None else 1.0), "float"
        if n.type == "NEW_GEOMETRY" and sock.name == "Normal":
            return self.node("ND_normal_vector3", V3, space=(Sdf.ValueTypeNames.String, "world")), "vector3"
        if n.type == "TANGENT":
            # MaterialX tangents come from the default texcoord set (primvar "st" = UV map "UVMap")
            if n.direction_type != "UV_MAP" or n.uv_map not in ("", "UVMap"):
                raise ExportError(f"MaterialX: tangent of UV map {n.uv_map} not handled")
            return self.node("ND_tangent_vector3", V3, space=(Sdf.ValueTypeNames.String, "world")), "vector3"
        if n.type == "VERTEX_COLOR":
            name = _usd_ident(n.layer_name or "Color")
            v4 = self.node("ND_geompropvalue_vector4", self.T("vector4"), geomprop=(Sdf.ValueTypeNames.String, name))
            if sock.name == "Alpha":
                return self.node("ND_extract_vector4", F, **{"in": (self.T("vector4"), v4), "index": (Sdf.ValueTypeNames.Int, 3)}), "float"
            return self.node("ND_convert_vector4_vector3", V3, **{"in": (self.T("vector4"), v4)}), "vector3"
        if n.type == "ATTRIBUTE":
            name = _usd_ident(n.attribute_name)
            if n.attribute_name == "DR2_WorldUV":                # FLOAT2 point primvar
                v2 = self.node("ND_geompropvalue_vector2", self.T("vector2"), geomprop=(Sdf.ValueTypeNames.String, name))
                return self.node("ND_convert_vector2_vector3", V3, **{"in": (self.T("vector2"), v2)}), "vector3"
            v4 = self.node("ND_geompropvalue_vector4", self.T("vector4"), geomprop=(Sdf.ValueTypeNames.String, name))
            if n.attribute_name in ("dr2_layers", "DR2_dPdu", "DR2_dPdv"):          # FACE float3 primvars
                v3 = self.node("ND_geompropvalue_vector3", V3, geomprop=(Sdf.ValueTypeNames.String, name))
                return v3, "vector3"
            if sock.identifier == "Alpha":
                return self.node("ND_extract_vector4", F, **{"in": (self.T("vector4"), v4), "index": (Sdf.ValueTypeNames.Int, 3)}), "float"
            return self.node("ND_convert_vector4_vector3", V3, **{"in": (self.T("vector4"), v4)}), "vector3"
        if n.type == "UVMAP":
            uv = self.node("ND_geompropvalue_vector2", self.T("vector2"), geomprop=(Sdf.ValueTypeNames.String, _usd_uv_name(n.uv_map)))
            return self.node("ND_convert_vector2_vector3", V3, **{"in": (self.T("vector2"), uv)}), "vector3"
        if n.type == "TEX_COORD":
            return self.node("ND_position_vector3", V3, space=(Sdf.ValueTypeNames.String, "object")), "vector3"
        if n.type == "SEPXYZ":
            v = self.value(n.inputs[0], "vector3")
            idx = {"X": 0, "Y": 1, "Z": 2}[sock.name]
            return self.node("ND_extract_vector3", F, **{"in": (V3, v), "index": (Sdf.ValueTypeNames.Int, idx)}), "float"
        if n.type == "COMBXYZ":
            xs = [self.value(n.inputs[i], "float") for i in range(3)]
            return self.node("ND_combine3_vector3", V3, in1=(F, xs[0]), in2=(F, xs[1]), in3=(F, xs[2])), "vector3"
        if n.type == "MATH":
            a, b, c = (self.value(n.inputs[i], "float") for i in range(3))
            o = n.operation
            if o == "ADD":
                r = self.op("add", "float", a, b)
            elif o == "SUBTRACT":
                r = self.op("subtract", "float", a, b)
            elif o == "MULTIPLY":
                r = self.op("multiply", "float", a, b)
            elif o == "DIVIDE":
                r = self.op("divide", "float", a, b)
            elif o == "MULTIPLY_ADD":
                r = self.op("add", "float", self.op("multiply", "float", a, b), c)
            elif o == "MAXIMUM":
                r = self.op("max", "float", a, b)
            elif o == "MINIMUM":
                r = self.op("min", "float", a, b)
            elif o == "SQRT":
                r = self.node("ND_sqrt_float", F, **{"in": (F, a)})
            elif o == "COMPARE":                                  # 1 where |a - b| <= epsilon
                d = self.node("ND_absval_float", F, **{"in": (F, self.op("subtract", "float", a, b))})
                r = self.node("ND_ifgreatereq_float", F, value1=(F, c), value2=(F, d), in1=(F, 1.0), in2=(F, 0.0))
            elif o == "LESS_THAN":
                r = self.node("ND_ifgreater_float", F, value1=(F, b), value2=(F, a), in1=(F, 1.0), in2=(F, 0.0))
            else:
                raise ExportError(f"MaterialX: math operation {o} not handled")
            if n.use_clamp:
                r = self.node("ND_clamp_float", F, **{"in": (F, r), "low": (F, 0.0), "high": (F, 1.0)})
            return r, "float"
        if n.type == "VECT_MATH":
            o = n.operation
            a = self.value(n.inputs[0], "vector3")
            if o == "SCALE":
                s = self.value(n.inputs["Scale"], "float")
                return self.node("ND_multiply_vector3FA", V3, in1=(V3, a), in2=(F, s)), "vector3"
            if o == "NORMALIZE":
                return self.node("ND_normalize_vector3", V3, **{"in": (V3, a)}), "vector3"
            b = self.value(n.inputs[1], "vector3")
            if o == "ADD":
                return self.op("add", "vector3", a, b), "vector3"
            if o == "SUBTRACT":
                return self.op("subtract", "vector3", a, b), "vector3"
            if o == "MULTIPLY":
                return self.op("multiply", "vector3", a, b), "vector3"
            if o == "CROSS_PRODUCT":
                return self.node("ND_crossproduct_vector3", V3, in1=(V3, a), in2=(V3, b)), "vector3"
            if o == "DOT_PRODUCT":
                return self.node("ND_dotproduct_vector3", F, in1=(V3, a), in2=(V3, b)), "float"
            if o == "MULTIPLY_ADD":
                c = self.value(n.inputs[2], "vector3")
                return self.op("add", "vector3", self.op("multiply", "vector3", a, b), c), "vector3"
            raise ExportError(f"MaterialX: vector math {o} not handled")
        if n.type == "MIX":
            fac = self.value(_sock(n.inputs, "Factor_Float"), "float")
            a = self.value(_sock(n.inputs, "A_Color"), "vector3")
            b = self.value(_sock(n.inputs, "B_Color"), "vector3")
            return self.node("ND_mix_vector3", V3, fg=(V3, b), bg=(V3, a), mix=(F, fac)), "vector3"
        if n.type == "TEX_IMAGE":
            img = self.tex_node(n)
            if sock.name == "Alpha":
                return self.node("ND_extract_vector4", F, **{"in": (self.T("vector4"), img), "index": (Sdf.ValueTypeNames.Int, 3)}), "float"
            return self.node("ND_convert_vector4_vector3", V3, **{"in": (self.T("vector4"), img)}), "vector3"
        raise ExportError(f"MaterialX: node {n.type} not handled")

    def tex_node(self, n):
        """One image sample per Blender image node, as vector4 (colour space conversion done on the file input)."""
        from pxr import Sdf
        key = (n.name, "_image")
        if key in self.memo:
            return self.memo[key]
        if n.inputs["Vector"].is_linked:
            uvw = self.value(n.inputs["Vector"], "vector3")
            uv = self.node("ND_convert_vector3_vector2", self.T("vector2"), **{"in": (self.T("vector3"), uvw)})
        else:                                               # Blender's default: the first UV map, primvar "st"
            uv = self.node("ND_geompropvalue_vector2", self.T("vector2"), geomprop=(Sdf.ValueTypeNames.String, "st"))
        rel = self.w.texture(n.image)
        mode = "periodic" if n.extension == "REPEAT" else "clamp"
        out = self.node("ND_image_vector4", self.T("vector4"), file=(Sdf.ValueTypeNames.Asset, rel), texcoord=(self.T("vector2"), uv),
                        uaddressmode=(Sdf.ValueTypeNames.String, mode), vaddressmode=(Sdf.ValueTypeNames.String, mode),
                        filtertype=(Sdf.ValueTypeNames.String, "linear"))
        srgb = n.image.colorspace_settings.name not in ("Non-Color", "Raw")
        out.GetPrim().GetAttribute("inputs:file").SetColorSpace("srgb_texture" if srgb else "raw")
        self.memo[key] = out
        return out

    # plain texture sampling (object materials, not tied to a Blender image node) --------------------------------------
    def uv(self, primvar, scale=None, offset=None):
        """vector2: the texture coordinates of a mesh primvar, times scale plus offset (UsdTransform2d's order)."""
        from pxr import Sdf, Gf
        V2 = self.T("vector2")
        uv = self.node("ND_geompropvalue_vector2", V2, geomprop=(Sdf.ValueTypeNames.String, primvar))
        if scale:
            uv = self.node("ND_multiply_vector2", V2, in1=(V2, uv), in2=(V2, Gf.Vec2f(float(scale[0]), float(scale[1]))))
        if offset and (offset[0] or offset[1]):
            uv = self.node("ND_add_vector2", V2, in1=(V2, uv), in2=(V2, Gf.Vec2f(float(offset[0]), float(offset[1]))))
        return uv

    def sample(self, img, uv, srgb, clamp=False, flip_green=False):
        """color4 sample (vector4 output) of a Blender image, written through the USD texture cache; None if unwritable."""
        from pxr import Sdf
        rel = self.w.texture(img, flip_green=flip_green)
        if not rel:
            return None
        mode = "clamp" if clamp else "periodic"
        out = self.node("ND_image_vector4", self.T("vector4"), file=(Sdf.ValueTypeNames.Asset, rel), texcoord=(self.T("vector2"), uv),
                        uaddressmode=(Sdf.ValueTypeNames.String, mode), vaddressmode=(Sdf.ValueTypeNames.String, mode),
                        filtertype=(Sdf.ValueTypeNames.String, "linear"))
        out.GetPrim().GetAttribute("inputs:file").SetColorSpace("srgb_texture" if srgb else "raw")
        return out

    def channel(self, rgba, index):
        from pxr import Sdf
        return self.node("ND_extract_vector4", self.T("float"), **{"in": (self.T("vector4"), rgba), "index": (Sdf.ValueTypeNames.Int, index)})

    def channel_z(self, v3):
        from pxr import Sdf
        return self.node("ND_extract_vector3", self.T("float"), **{"in": (self.T("vector3"), v3), "index": (Sdf.ValueTypeNames.Int, 2)})

    def rgb(self, rgba):
        return self.node("ND_convert_vector4_vector3", self.T("vector3"), **{"in": (self.T("vector4"), rgba)})


def _mtlx_pbr(tr, surf, rgba):
    """DR2's TSpecularMap on a standard_surface: green = roughness, blue = metalness."""
    F = tr.T("float")
    for name, index in (("specular_roughness", 1), ("metalness", 2)):
        inp = surf.GetInput(name) or surf.CreateInput(name, F)
        inp.ConnectToSource(tr.channel(rgba, index))


def _mtlx_rnm(tr, base, detail):
    """DR2's reoriented normal mapping of two packed (0..1) tangent normals, as a packed normal (object_normdetail)."""
    from pxr import Gf
    V3, F = tr.T("vector3"), tr.T("float")
    two, one = Gf.Vec3f(2, 2, 2), Gf.Vec3f(1, 1, 1)
    n1 = tr.op("subtract", "vector3", tr.op("multiply", "vector3", base, two), one)
    n2 = tr.op("subtract", "vector3", tr.op("multiply", "vector3", detail, two), one)
    t = tr.op("add", "vector3", n1, Gf.Vec3f(0, 0, 1))
    u = tr.op("multiply", "vector3", n2, Gf.Vec3f(-1, -1, 1))
    ratio = tr.op("divide", "float", tr.node("ND_dotproduct_vector3", F, in1=(V3, t), in2=(V3, u)), tr.channel_z(t))
    r = tr.op("subtract", "vector3", tr.node("ND_multiply_vector3FA", V3, in1=(V3, t), in2=(F, ratio)), u)
    r = tr.node("ND_normalize_vector3", V3, **{"in": (V3, r)})
    half = Gf.Vec3f(0.5, 0.5, 0.5)
    return tr.op("add", "vector3", tr.op("multiply", "vector3", r, half), half)


def _usd_mtlx_surface(w, bm, bsdf):
    """MaterialX standard_surface for any non-ground material: what the UsdPreviewSurface shows (base colour, cutout or blended
    opacity, contact-shadow patches), DR2's roughness and metalness (TSpecularMap green and blue) plus what it can only
    approximate: the normal map through ND_normalmap, the emissive map as emission, and the occlusion map kept as a
    sampled node (standard_surface has no occlusion input; writing it into the colour would change the albedo).
    The preview network stays as the fallback for readers without MaterialX. Returns True when written."""
    from pxr import UsdShade, Sdf, Gf
    mat = w.materials.get(bm.name)
    if mat is None or mat.GetPrim().GetAttribute("outputs:mtlx:surface").IsValid():
        return False
    tex = _usd_fallback_texture(bm, bsdf)
    base = f"{mat.GetPath()}/MaterialX"
    UsdShade.NodeGraph.Define(w.stage, base)
    tr = _MtlxTranslator(w, base, None, mat)
    F = tr.T("float")
    try:
        colour = Gf.Vec3f(*(tuple(bsdf.inputs["Base Color"].default_value)[:3] if bsdf else (0.5, 0.5, 0.5)))
        opacity = None                                      # float (output or constant) or None
        rough = float(bsdf.inputs["Roughness"].default_value) if bsdf else 0.9
        st = None
        rgba = None
        if tex and tex.get("image") is not None:
            uv = tr.uv(tex["primvar"], tex.get("scale"), tex.get("offset"))
            st = uv
            clamp = bool(tex.get("clamp"))
            srgb = tex["image"].colorspace_settings.name not in ("Non-Color", "Raw")
            rgba = tr.sample(tex["image"], uv, srgb, clamp)
        detail = {n.label: n for n in (bm.node_tree.nodes if bm.node_tree else []) if n.type == "TEX_IMAGE"
                  and n.image is not None and n.label in ("dr2_detail", "dr2_detail_normal")}
        detail_uv = None
        if detail:
            s = float(bm["dr2_detail_scale"])
            detail_uv = tr.uv("st", (s, s), (0.0, 1.0 - s))
        if rgba is not None:
            if tex.get("black"):
                colour = Gf.Vec3f(0, 0, 0)
            else:
                colour = tr.rgb(rgba)
            if "dr2_detail" in detail:
                d = tr.rgb(tr.sample(detail["dr2_detail"].image, detail_uv, True))
                colour = tr.node("ND_multiply_vector3FA", tr.T("vector3"), in1=(tr.T("vector3"), tr.op("multiply", "vector3", colour, d)),
                                 in2=(F, DR2_DETAIL_GAIN))
            mode = tex.get("opacity")
            if mode in ("invert", "r"):
                r = tr.channel(rgba, 0)
                opacity = tr.node("ND_subtract_float", F, in1=(F, 1.0), in2=(F, r)) if mode == "invert" else r
            elif mode == "invert_a":
                opacity = tr.node("ND_subtract_float", F, in1=(F, 1.0), in2=(F, tr.channel(rgba, 3)))
            elif mode == "blend":
                opacity = tr.channel(rgba, 3)
            elif mode == "cutout":
                thr = float(bm.get("dr2_alpha_threshold", 0.5))
                opacity = tr.node("ND_ifgreatereq_float", F, value1=(F, tr.channel(rgba, 3)), value2=(F, thr),
                                  in1=(F, 1.0), in2=(F, 0.0))
        elif tex and tex.get("constant_opacity") is not None:
            opacity = float(tex["constant_opacity"])
        surf = UsdShade.Shader.Define(w.stage, f"{base}/standard_surface")
        surf.CreateIdAttr("ND_standard_surface_surfaceshader")
        surf.CreateInput("base", F).Set(1.0)
        if bm.get("dr2_ior") is not None:
            surf.CreateInput("specular_IOR", F).Set(float(bm["dr2_ior"]))
        if isinstance(colour, Gf.Vec3f):
            surf.CreateInput("base_color", Sdf.ValueTypeNames.Color3f).Set(colour)
        else:
            surf.CreateInput("base_color", Sdf.ValueTypeNames.Color3f).ConnectToSource(
                tr.node("ND_convert_vector3_color3", tr.T("color3"), **{"in": (tr.T("vector3"), colour)}))
        if rgba is not None and tex.get("rough_alpha"):
            surf.CreateInput("specular_roughness", F).ConnectToSource(tr.channel(rgba, 3))
        else:
            surf.CreateInput("specular_roughness", F).Set(rough)
        surf.CreateInput("metalness", F).Set(0.0)
        if opacity is not None:
            if hasattr(opacity, "GetAttr") or isinstance(opacity, UsdShade.Output):
                op3 = tr.node("ND_convert_float_color3", tr.T("color3"), **{"in": (F, opacity)})
                surf.CreateInput("opacity", Sdf.ValueTypeNames.Color3f).ConnectToSource(op3)
            else:
                surf.CreateInput("opacity", Sdf.ValueTypeNames.Color3f).Set(Gf.Vec3f(opacity, opacity, opacity))
        # the other DR2 maps (nodes labelled dr2_<kind> by _object_maps), on the base texture's UV
        maps = {n.label[4:]: n for n in (bm.node_tree.nodes if bm.node_tree else []) if n.type == "TEX_IMAGE"
                and n.image is not None and n.label in ("dr2_normal", "dr2_pbr", "dr2_occlusion", "dr2_emissive")}
        uv = st if st is not None else tr.uv("st")
        clamp = bool(tex and tex.get("clamp"))
        for kind, n in sorted(maps.items()):
            flip = kind == "normal" and DR2_NORMAL_GREEN_DOWN
            primvar = _map_primvar(n)
            s4 = tr.sample(n.image, tr.uv(primvar) if primvar else uv, kind == "emissive", clamp and not primvar,
                           flip_green=flip)
            if s4 is None:
                continue
            if kind == "normal":
                # tangent space, green up (the written file has DR2's green inverted); ND_normalmap_float decodes 0..1 to -1..1
                packed = tr.rgb(s4)
                if "dr2_detail_normal" in detail:
                    packed = _mtlx_rnm(tr, packed, tr.rgb(tr.sample(detail["dr2_detail_normal"].image, detail_uv, False,
                                                                    flip_green=DR2_NORMAL_GREEN_DOWN)))
                nm = tr.node("ND_normalmap_float", tr.T("vector3"), **{"in": (tr.T("vector3"), packed), "scale": (F, 1.0)})
                surf.CreateInput("normal", Sdf.ValueTypeNames.Float3).ConnectToSource(nm)
            elif kind == "pbr":
                _mtlx_pbr(tr, surf, s4)
            elif kind == "emissive":
                surf.CreateInput("emission", F).Set(1.0)
                surf.CreateInput("emission_color", Sdf.ValueTypeNames.Color3f).ConnectToSource(
                    tr.node("ND_convert_vector3_color3", tr.T("color3"), **{"in": (tr.T("vector3"), tr.rgb(s4))}))
            else:
                occ = tr.channel(s4, 0)
                occ.GetPrim().SetCustomDataByKey("x_dr2:role", "occlusion")
        if "dr2_detail_normal" in detail and "normal" not in maps:      # flat base normal: the detail normal alone
            packed = tr.rgb(tr.sample(detail["dr2_detail_normal"].image, detail_uv, False, flip_green=DR2_NORMAL_GREEN_DOWN))
            nm = tr.node("ND_normalmap_float", tr.T("vector3"), **{"in": (tr.T("vector3"), packed), "scale": (F, 1.0)})
            surf.CreateInput("normal", Sdf.ValueTypeNames.Float3).ConnectToSource(nm)
        mat.CreateSurfaceOutput("mtlx").ConnectToSource(surf.ConnectableAPI(), "out")
    except Exception as e:
        w.stage.RemovePrim(base)
        w.log.warn(f"MaterialX for {bm.name}: not written ({e}); the UsdPreviewSurface stays")
        return False
    w.counts["mtlx"] += 1
    w.counts["mtlx_objects"] = w.counts.get("mtlx_objects", 0) + 1
    return True


def _usd_mtlx(w, bm):
    """MaterialX surface (outputs:mtlx:surface), for what UsdPreviewSurface cannot do: a DR2 ground material (its node
    group translated by _MtlxTranslator: layer blend, normals, inputs:colour_map / lightmap / wetness on the material)
    or a decal (texture alpha x vertex alpha). Returns True when written."""
    from pxr import UsdShade, Sdf
    if bm.node_tree is None:
        return False
    nodes = bm.node_tree.nodes
    bsdf = next((n for n in nodes if n.type == "BSDF_PRINCIPLED"), None)
    group = next((n for n in nodes if n.type == "GROUP" and n.node_tree
                  and n.node_tree.name.startswith(("DR2 terrain", "DR2 vista"))), None)
    decal = group is None and bsdf is not None and bsdf.inputs["Alpha"].is_linked \
        and any(n.type == "VERTEX_COLOR" for n in nodes)
    if group is None and not decal:
        return _usd_mtlx_surface(w, bm, bsdf)
    mat = w.materials.get(bm.name)
    if mat is None or mat.GetPrim().GetAttribute("outputs:mtlx:surface").IsValid():
        return False
    base = f"{mat.GetPath()}/MaterialX"
    UsdShade.NodeGraph.Define(w.stage, base)
    tr = _MtlxTranslator(w, base, group, mat)
    if group is not None:
        out = next(n for n in group.node_tree.nodes if n.type == "GROUP_OUTPUT")
        colour = tr.value(out.inputs["Color"], "vector3")
        normal = tr.value(out.inputs["Normal"], "vector3") if out.inputs.get("Normal") is not None else None
        opacity = None
    else:
        colour = tr.value(bsdf.inputs["Base Color"], "vector3")
        opacity = tr.value(bsdf.inputs["Alpha"], "float")
        normal = None
    c3 = tr.node("ND_convert_vector3_color3", tr.T("color3"), **{"in": (tr.T("vector3"), colour)})
    surf = UsdShade.Shader.Define(w.stage, f"{base}/standard_surface")
    surf.CreateIdAttr("ND_standard_surface_surfaceshader")
    surf.CreateInput("base", Sdf.ValueTypeNames.Float).Set(1.0)
    surf.CreateInput("base_color", Sdf.ValueTypeNames.Color3f).ConnectToSource(c3)
    rough = float(bsdf.inputs["Roughness"].default_value) if bsdf is not None else 0.9
    ground_rough = None
    if group is not None:
        out = next(n for n in group.node_tree.nodes if n.type == "GROUP_OUTPUT")
        if out.inputs.get("Roughness") is not None:
            ground_rough = tr.value(out.inputs["Roughness"], "float")
    if ground_rough is not None and hasattr(ground_rough, "GetAttr"):
        surf.CreateInput("specular_roughness", Sdf.ValueTypeNames.Float).ConnectToSource(ground_rough)
    else:
        surf.CreateInput("specular_roughness", Sdf.ValueTypeNames.Float).Set(rough if ground_rough is None else float(ground_rough))
    surf.CreateInput("metalness", Sdf.ValueTypeNames.Float).Set(0.0)
    pbr = nodes.get("dr2_pbr") if decal else None
    if pbr is not None and pbr.image is not None:
        s4 = tr.sample(pbr.image, tr.uv("st"), False, pbr.extension in ("EXTEND", "CLIP"))
        if s4 is not None:
            _mtlx_pbr(tr, surf, s4)
    if normal is not None and hasattr(normal, "GetAttr"):
        surf.CreateInput("normal", Sdf.ValueTypeNames.Float3).ConnectToSource(normal)
    if opacity is not None:
        op3 = tr.node("ND_convert_float_color3", tr.T("color3"), **{"in": (tr.T("float"), opacity)})
        surf.CreateInput("opacity", Sdf.ValueTypeNames.Color3f).ConnectToSource(op3)
    mat.CreateSurfaceOutput("mtlx").ConnectToSource(surf.ConnectableAPI(), "out")
    w.counts["mtlx"] += 1
    w.log.debug(f"MaterialX for {bm.name}: {tr.k} nodes from {group.node_tree.name if group else 'its decal nodes'}")
    return True


def _dr2_atlas_uv(bm):
    """The UV map of a DR2 ground material's section atlas (colour map / lightmap): UVMap (ST0.xy) for terrain_array,
    UVMap.002 (ST1.xy) for the 2-layer shaders."""
    if bm.get("dr2_atlas_uv"):
        return bm["dr2_atlas_uv"]
    group = next((n for n in bm.node_tree.nodes if n.type == "GROUP" and n.node_tree and n.node_tree.name.startswith("DR2 terrain")), None)
    layered = group is not None and any(n.type == "ATTRIBUTE" and n.attribute_name == "dr2_layers" for n in group.node_tree.nodes)
    return "UVMap" if layered else "UVMap.002"


def _usd_bake_ground(context, px, log):
    """Bakes every DR2 ground shader (live terrain_array and 2-layer groups) into one image per section atlas with
    Cycles (diffuse colour only, no lighting), for the UsdPreviewSurface of programs without MaterialX. The materials
    get dr2_baked / dr2_baked_uv; the Blender materials are left as they were. Returns the number of images."""
    scene = context.scene
    s = scene.dr2_stage
    col = bpy.data.collections.get(s.terrain_collection)
    objs = [o for o in (col.all_objects if col else []) if o.type == "MESH" and not o.hide_render]
    mats = {}
    for o in objs:
        for sm in o.data.materials:
            if sm is not None and sm.get("dr2_live") and sm.node_tree is not None:
                mats[sm.name] = sm
    if not mats:
        log.info("USD bake: no DR2 ground shaders to bake")
        return 0
    # one image per section: materials sharing a colour map share its atlas
    sections = {}
    for m in mats.values():
        key = m.get("dr2_colourmap") or m.name
        sections.setdefault((key, _dr2_atlas_uv(m)), []).append(m)
    log.mark("usd: bake ground")
    log.info(f"USD bake: {len(mats)} ground materials in {len(sections)} section atlases, {px} px, Cycles")
    images, temp = {}, []
    for (key, uv), ms in sections.items():
        name = "DR2Baked_" + _usd_ident(os.path.splitext(key)[0])
        old = bpy.data.images.get(name)
        if old is not None:
            bpy.data.images.remove(old)
        img = bpy.data.images.new(name, px, px, alpha=False)
        img.colorspace_settings.name = "sRGB"
        images[(key, uv)] = img
        for m in ms:
            nt = m.node_tree
            n = nt.nodes.new("ShaderNodeTexImage")
            n.image = img
            n.name = n.label = "dr2_bake_target"
            nt.nodes.active = n
            temp.append((m, n))
            m["dr2_baked"] = img.name
            m["dr2_baked_uv"] = uv
    # each mesh bakes through its atlas UV map: make it the active one for the bake
    saved_uv = {}
    for o in objs:
        uvs = {_dr2_atlas_uv(sm) for sm in o.data.materials if sm is not None and sm.name in mats}
        if len(uvs) > 1:
            log.warn(f"{o.name}: materials with different atlas UV maps {sorted(uvs)}; baked through {sorted(uvs)[0]}")
        if uvs and o.data.uv_layers.get(sorted(uvs)[0]) is not None:
            saved_uv[o.name] = o.data.uv_layers.active.name if o.data.uv_layers.active else None
            o.data.uv_layers.active = o.data.uv_layers[sorted(uvs)[0]]
    saved = (scene.render.engine, scene.cycles.samples, scene.render.bake.margin, scene.render.bake.use_clear)
    sel = [o for o in context.view_layer.objects if o.select_get()]
    active = context.view_layer.objects.active
    try:
        scene.render.engine = "CYCLES"
        scene.cycles.samples = 1
        scene.render.bake.margin = 4
        scene.render.bake.use_clear = True
        for o in context.view_layer.objects:
            o.select_set(False)
        for o in objs:
            o.hide_viewport = False
            o.select_set(True)
        context.view_layer.objects.active = objs[0]
        r = bpy.ops.object.bake(type="DIFFUSE", pass_filter={"COLOR"}, use_clear=True, margin=4)
        log.debug(f"USD bake: Cycles returned {r}")
        if "FINISHED" not in r:
            raise ExportError(f"the ground bake did not run ({r})")
    finally:
        scene.render.engine, scene.cycles.samples, scene.render.bake.margin, scene.render.bake.use_clear = saved
        for m, n in temp:
            m.node_tree.nodes.remove(n)
        for o in objs:
            name = saved_uv.get(o.name)
            if name and o.data.uv_layers.get(name) is not None:
                o.data.uv_layers.active = o.data.uv_layers[name]
            o.select_set(False)
        for o in sel:
            o.select_set(True)
        context.view_layer.objects.active = active
    for img in images.values():
        # a generated image is regenerated (blank) when its settings change: pack the baked pixels to keep them
        img.pack()
    log.info(f"USD bake: {len(images)} images baked")
    return len(images)


def _cli_stj(argv):
    """blender -b stage.blend --python dr2_stage_importer.py -- --stj <out dir> [--usd-textures png|dds] [--usd-mtlx 0|1]
    [--usd-bake 0|1 (default 0)] [--usd-bake-px 2048] [--stj-usdz 0|1]: the stage as an STJ track (USD + the STJ document).
    blender -b --factory-startup --python dr2_stage_importer.py -- --stj <out dir> --ir <stage ir folder> [--no-objects 1]
    does it straight from an extracted stage: no .blend, nothing to open or save."""
    args = dict(zip(argv[0::2], argv[1::2]))
    s = bpy.context.scene.dr2_stage
    log = Log()
    out = os.path.abspath(args["--stj"])
    log.open_live(os.path.join(out, "stj_export_live.log"))
    try:
        log.environment(bpy.context, s, argv)
        if args.get("--ir"):
            # straight from the extracted DR2 stage, no .blend: the scene is built in memory, exported, and thrown away
            for o in list(bpy.data.objects):                    # --factory-startup's cube, camera and light
                bpy.data.objects.remove(o)
            import_stage(bpy.context, os.path.abspath(args["--ir"]), objects="--no-objects" not in argv, debug=False, log=log)
        bake = args.get("--usd-bake", "0") in ("1", "true")
        px = int(args.get("--usd-bake-px", s.usd_bake_px))
        root = export_stj(bpy.context, out, log, args.get("--usd-textures", "png"), args.get("--usd-mtlx", "1") in ("1", "true"),
                          (lambda c, lg: _usd_bake_ground(c, px, lg)) if bake else None,
                          args.get("--stj-usdz", "1") in ("1", "true"))
        log.write_named(os.path.dirname(root), "stj_export")
    except Exception as e:
        import traceback
        log.error(f"{type(e).__name__}: {e}")
        log.debug("traceback:\n" + traceback.format_exc())
        log.write_named(out, "stj_export")
        if bpy.app.background:
            sys.exit(1)


# ---- UI ---------------------------------------------------------------------------------------------------------------

class DR2StageSettings(bpy.types.PropertyGroup):
    ir_dir: bpy.props.StringProperty(name="Stage folder", subtype="DIR_PATH")
    stage_id: bpy.props.StringProperty(name="Stage id")
    stage_name: bpy.props.StringProperty(name="Name")
    location_name: bpy.props.StringProperty(name="Location")
    length_km: bpy.props.FloatProperty(name="Length (km)")
    road_width: bpy.props.FloatProperty(name="Road width (m)")
    route_object: bpy.props.StringProperty(name="Route")
    collision_collection: bpy.props.StringProperty(name="Physics ground", default="DR2_Collision")
    terrain_collection: bpy.props.StringProperty(name="Visible ground", default="DR2_Terrain")
    vista_collection: bpy.props.StringProperty(name="Vista", default="DR2_Vista")
    objects_collection: bpy.props.StringProperty(name="Objects", default="DR2_Objects")
    stj_out: bpy.props.StringProperty(name="STJ folder", subtype="DIR_PATH", default="//stj")
    stj_usdz: bpy.props.BoolProperty(name="Single .usdz", default=True,
                                     description="Also write the whole track as one .usdz (needs PNG textures)")
    usd_textures: bpy.props.EnumProperty(name="Textures", default="png", items=[
        ("png", "PNG", "Every program reads PNG (Unreal, Unity, Houdini, usdview, Omniverse)"),
        ("dds", "DDS", "DR2's own DDS files copied as they are (smaller; Omniverse reads them, others may not)")])
    usd_mtlx: bpy.props.BoolProperty(name="MaterialX materials", default=True,
                                     description="Every material as a MaterialX network (the main material of the USD: normal, specular, "
                                                 "emissive, cutout and DR2's layered ground); the UsdPreviewSurface stays as the fallback")
    usd_bake: bpy.props.BoolProperty(name="Bake ground", default=False,
                                     description="Also flatten the ground into colour images for programs that read neither the STJ "
                                                 "ground layers nor MaterialX (Unity, Unreal). Lossy and not needed: the layers, "
                                                 "weights and MaterialX network are always written")
    usd_bake_px: bpy.props.IntProperty(name="Bake size", default=2048, min=256, max=8192,
                                       description="Pixels per side of each baked ground section")


class DR2_OT_export_stj(bpy.types.Operator):
    bl_idname = "dr2.export_stj"
    bl_label = "Export STJ"
    bl_description = ("Write the stage as an STJ track: an OpenUSD stage with the STJ document (reference line, surfaces, "
                      "layered ground, timing, pace notes, scenery) in its root layer")

    def execute(self, context):
        s = context.scene.dr2_stage
        log = Log()
        out = bpy.path.abspath(s.stj_out or "//stj")
        try:
            log.environment(context, s, sys.argv)
            root = export_stj(context, out, log, s.usd_textures, s.usd_mtlx,
                              (lambda c, lg: _usd_bake_ground(c, s.usd_bake_px, lg)) if s.usd_bake else None, s.stj_usdz)
            self.report({"INFO"}, f"STJ track written: {root} (log {log.write_named(os.path.dirname(root), 'stj_export')})")
        except Exception as e:
            import traceback
            log.error(f"{type(e).__name__}: {e}")
            log.debug("traceback:\n" + traceback.format_exc())
            self.report({"ERROR"}, f"{e} (log {log.write_named(out, 'stj_export')})")
            return {"CANCELLED"}
        return {"FINISHED"}


class DR2_PT_panel(bpy.types.Panel):
    bl_label = "Dirt2 Stage Importer"
    bl_idname = "DR2_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "DR2"

    def draw(self, context):
        s = context.scene.dr2_stage
        lay = self.layout
        lay.operator(DR2_OT_import_stage.bl_idname, icon="IMPORT")
        if not s.stage_id:
            lay.label(text="Extract a stage with the Dirt2 Stage Importer window,")
            lay.label(text="then import its folder work\\ir\\<stage_id>.")
            return
        box = lay.box()
        box.label(text=f"{s.stage_name}", icon="WORLD")
        col = box.column(align=True)
        col.label(text=f"{s.location_name}  -  {s.length_km:.2f} km")
        col.label(text=s.stage_id)
        mode = context.scene.get("dr2_ground_mode", "")
        box = lay.box()
        box.label(text=f"Ground: {dict(live='live DR2 shader', bake='baked tiles').get(mode, 'DR2 colour map')}", icon="TEXTURE")
        row = box.row(align=True)
        row.operator(DR2_OT_ground.bl_idname, text="Live shader", depress=mode == "live").mode = "live"
        row.operator(DR2_OT_ground.bl_idname, text="Baked tiles", depress=mode == "bake").mode = "bake"
        box.label(text="Viewport: Z > Material Preview", icon="INFO")
        box = lay.box()
        box.label(text="STJ track (OpenUSD + STJ document)", icon="TRACKING")
        box.prop(s, "stj_out")
        row = box.row()
        row.prop(s, "usd_textures", expand=True)
        box.prop(s, "usd_mtlx")
        row = box.row()
        row.prop(s, "usd_bake")
        sub = row.row()
        sub.enabled = s.usd_bake
        sub.prop(s, "usd_bake_px", text="px")
        box.prop(s, "stj_usdz")
        box.operator(DR2_OT_export_stj.bl_idname, icon="EXPORT")


classes = (DR2StageSettings, DR2_OT_import_stage, DR2_OT_ground, DR2_OT_export_stj, DR2_PT_panel)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.dr2_stage = bpy.props.PointerProperty(type=DR2StageSettings)


def unregister():
    if hasattr(bpy.types.Scene, "dr2_stage"):
        del bpy.types.Scene.dr2_stage
    for c in reversed(classes):
        bpy.utils.unregister_class(c)


def _register_as_script():
    """blender --python dr2_stage_importer.py: use this file's classes. An installed copy of the same version is left
    alone (unregistering it here makes Blender complain at exit); another version is replaced."""
    installed = sys.modules.get("dr2_stage_importer")
    if hasattr(bpy.types.Scene, "dr2_stage") and installed is not None \
            and getattr(installed, "bl_info", {}).get("version") == bl_info["version"]:
        return
    for c in reversed(classes):
        old = getattr(bpy.types, c.__name__, None)
        if old is not None:
            try:
                bpy.utils.unregister_class(old)
            except RuntimeError:
                pass
    if hasattr(bpy.types.Scene, "dr2_stage"):
        del bpy.types.Scene.dr2_stage
    register()


if __name__ == "__main__":
    _register_as_script()
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    if "--convert" in argv:
        _cli_convert(argv)
    elif "--import" in argv:
        _cli_import(argv)
    if "--stj" in argv and "--convert" not in argv:
        _cli_stj(argv)
