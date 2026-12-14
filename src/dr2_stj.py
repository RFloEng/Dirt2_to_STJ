# SPDX-License-Identifier: Apache-2.0
"""DR2 stage -> STJ track without Blender.

    python dr2_stj.py --ir <work/ir/<stage_id>> --out <folder> [--textures png|dds] [--no-objects] [--usdz]

Needs numpy, usd-core (pxr) and pillow. It puts dr2_bpylite (a small stand-in for bpy) in place, loads dr2_stage_importer.py
UNCHANGED, and runs its own import_stage() and export_stj(), so the track is written by the same code as the Blender route
(File > Export, or Blender in the GUI's "STJ from DR2"). Blender itself is not used or needed. The only part replaced is the
glTF reader for collision.glb, which this file provides.
"""
import argparse
import importlib.util
import json
import os
import struct
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import dr2_bpylite as lite                                                       # noqa: E402

_CT = {5120: np.int8, 5121: np.uint8, 5122: np.int16, 5123: np.uint16, 5125: np.uint32, 5126: np.float32}
_NC = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}


def _read_glb(path):
    with open(path, "rb") as f:
        data = f.read()
    magic, _ver, _len = struct.unpack_from("<4sII", data, 0)
    if magic != b"glTF":
        raise ValueError(f"{path}: not a .glb file")
    off, js, bin_ = 12, None, b""
    while off < len(data):
        n, t = struct.unpack_from("<I4s", data, off)
        chunk = data[off + 8: off + 8 + n]
        if t == b"JSON":
            js = json.loads(chunk.decode("utf-8"))
        elif t == b"BIN\0":
            bin_ = chunk
        off += 8 + n
    return js, bin_


def _accessor(js, bin_, idx):
    a = js["accessors"][idx]
    bv = js["bufferViews"][a["bufferView"]]
    dt, nc = np.dtype(_CT[a["componentType"]]), _NC[a["type"]]
    stride = bv.get("byteStride") or dt.itemsize * nc
    base = bv.get("byteOffset", 0) + a.get("byteOffset", 0)
    n = a["count"]
    if stride == dt.itemsize * nc:
        arr = np.frombuffer(bin_, dt, n * nc, base).reshape(n, nc)
    else:
        raw = np.frombuffer(bin_, np.uint8, (n - 1) * stride + dt.itemsize * nc, base)
        arr = np.lib.stride_tricks.as_strided(raw, (n, dt.itemsize * nc), (stride, 1)).copy().view(dt).reshape(n, nc)
    if a.get("normalized"):
        arr = arr.astype(np.float32) / float(np.iinfo(dt).max)
    return arr


def _node_matrix(nd):
    if "matrix" in nd:
        return np.array(nd["matrix"], np.float64).reshape(4, 4).T                # glTF is column-major
    t = nd.get("translation", (0, 0, 0))
    q = nd.get("rotation", (0, 0, 0, 1))
    s = nd.get("scale", (1, 1, 1))
    x, y, z, w = q
    R = lite.Quaternion((w, x, y, z)).to_matrix4()
    m = np.eye(4)
    m[:3, :3] = R[:3, :3] * np.array(s)[None, :]
    m[:3, 3] = t
    return m


# glTF +Y up -> Blender +Z up (the Blender importer's own mapping): (x, y, z) -> (x, -z, y)
_Y2Z = np.array([[1, 0, 0, 0], [0, 0, -1, 0], [0, 1, 0, 0], [0, 0, 0, 1]], np.float64)


def import_glb(bpy, path, collection, log):
    """What bpy.ops.import_scene.gltf does for this add-on: one object per mesh node (name, mesh, material slots, UV maps, a
    colour attribute, normals, world matrix). Textures of glTF materials are not read: the add-on gets DR2's from its own files."""
    js, bin_ = _read_glb(path)
    mats = {}

    def material(i):
        if i is None:
            return None
        if i not in mats:
            gmat = js["materials"][i]
            m = bpy.data.materials.new(gmat.get("name") or f"Material{i}")
            pbr = gmat.get("pbrMetallicRoughness", {})
            bsdf = next((n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
            if bsdf is not None:                                    # what Blender's glTF importer sets (glTF defaults 1 / 1)
                bsdf.inputs["Metallic"].default_value = float(pbr.get("metallicFactor", 1.0))
                bsdf.inputs["Roughness"].default_value = float(pbr.get("roughnessFactor", 1.0))
                bsdf.inputs["Base Color"].default_value = tuple(pbr.get("baseColorFactor", (1, 1, 1, 1)))
            m.use_backface_culling = not gmat.get("doubleSided", False)
            mats[i] = m
        return mats[i]

    scene = js.get("scenes", [{}])[js.get("scene", 0)]
    out = []

    def visit(ni, parent):
        nd = js["nodes"][ni]
        world = parent @ _node_matrix(nd)
        if "mesh" in nd:
            gm = js["meshes"][nd["mesh"]]
            cos, nrm, tris, midx, uvs, col = [], [], [], [], {}, []
            v0, names = 0, []
            has_color = any("COLOR_0" in p["attributes"] for p in gm["primitives"])
            for p in gm["primitives"]:
                at = p["attributes"]
                co = _accessor(js, bin_, at["POSITION"]).astype(np.float32)
                n = len(co)
                idx = (_accessor(js, bin_, p["indices"]).reshape(-1).astype(np.int64) if "indices" in p
                       else np.arange(n, dtype=np.int64))
                if p.get("mode", 4) != 4:
                    continue
                m = material(p.get("material"))
                if m is not None and m not in names:
                    names.append(m)
                mi = names.index(m) if m is not None else 0
                cos.append(co)
                nrm.append(_accessor(js, bin_, at["NORMAL"]).astype(np.float32) if "NORMAL" in at else np.zeros((n, 3), np.float32))
                tris.append((idx.reshape(-1, 3) + v0))
                midx.append(np.full(len(idx) // 3, mi, np.int32))
                for k in at:
                    if k.startswith("TEXCOORD_"):
                        u = np.zeros((n, 2), np.float32)
                        u[:] = _accessor(js, bin_, at[k])[:, :2]
                        uvs.setdefault(int(k.split("_")[1]), []).append((v0, u))
                if "COLOR_0" in at:
                    c = _accessor(js, bin_, at["COLOR_0"]).astype(np.float32)
                    if c.shape[1] == 3:
                        c = np.concatenate([c, np.ones((n, 1), np.float32)], axis=1)
                    col.append(c)
                else:
                    col.append(np.ones((n, 4), np.float32))
                v0 += n
            if cos:
                co = np.concatenate(cos)
                nv, tr = len(co), np.concatenate(tris)
                nt = len(tr)
                me = bpy.data.meshes.new(gm.get("name") or nd.get("name") or "mesh")
                me.vertices.add(nv)
                me.vertices.foreach_set("co", co.ravel())
                me.loops.add(nt * 3)
                me.loops.foreach_set("vertex_index", tr.ravel().astype(np.int32))
                me.polygons.add(nt)
                me.polygons.foreach_set("loop_start", np.arange(0, nt * 3, 3, dtype=np.int32))
                me.polygons.foreach_set("material_index", np.concatenate(midx))
                for m in names:
                    me.materials.append(m)
                for k in sorted(uvs):
                    full = np.zeros((nv, 2), np.float32)
                    for off, u in uvs[k]:
                        full[off: off + len(u)] = u
                    full[:, 1] = 1.0 - full[:, 1]
                    lay = me.uv_layers.new(name="UVMap" if k == 0 else f"UVMap.{k:03d}")
                    lay.data.foreach_set("uv", full[tr.ravel()].ravel())
                    if k == 0:
                        lay.active_render = True
                if has_color:                                                # only a file with COLOR_0 gets a colour attribute
                    ca = me.color_attributes.new("Color", "FLOAT_COLOR", "POINT")
                    ca.data.foreach_set("color", np.concatenate(col).ravel())
                nn = np.concatenate(nrm)
                if np.linalg.norm(nn, axis=1).min() > 1e-6:
                    me.polygons.foreach_set("use_smooth", np.ones(nt, bool))
                    me.normals_split_custom_set_from_vertices(nn.tolist())
                o = bpy.data.objects.new(nd.get("name") or gm.get("name") or "mesh", me)
                o.matrix_world = lite.Matrix._from(world)                  # glTF axes until the conversion below
                bpy.context.scene.collection.objects.link(o)
                out.append(o)
        for c in nd.get("children", []):
            visit(c, world)

    for ni in scene.get("nodes", []):
        visit(ni, np.eye(4))
    # a mesh's vertices are in glTF axes in the file; Blender's importer converts them into the object's mesh, with the
    # node matrices converted too. Do the same here so o.data and o.matrix_world are Blender-space.
    for o in out:
        me = o.data
        co = me.vertices.co
        me.vertices.co = np.stack([co[:, 0], -co[:, 2], co[:, 1]], axis=1).astype(np.float32)
        if me._custom is not None:
            n = me._custom
            me._custom = np.stack([n[:, 0], -n[:, 2], n[:, 1]], axis=1).astype(np.float32)
        w = _Y2Z @ np.array(o.matrix_world.m) @ np.linalg.inv(_Y2Z)
        o.matrix_world = lite.Matrix._from(w)
    for o in out:
        for c in list(o.users_collection):
            c.objects.unlink(o)
        collection.objects.link(o)
    log.debug(f"imported {os.path.basename(path)}: {len(out)} objects, {sum(len(o.data.polygons) for o in out)} faces")
    return out


def find_addon():
    """dr2_stage_importer.py next to this file (source tree) or in ..\\blender (the package: tools\\ and blender\\)."""
    for d in (HERE, os.path.join(HERE, "..", "blender")):
        p = os.path.abspath(os.path.join(d, "dr2_stage_importer.py"))
        if os.path.isfile(p):
            return p
    raise FileNotFoundError("dr2_stage_importer.py not found next to dr2_stj.py or in ..\\blender")


def load_addon(path=None):
    path = path or find_addon()
    spec = importlib.util.spec_from_file_location("dr2_stage_importer", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dr2_stage_importer"] = mod
    spec.loader.exec_module(mod)
    return mod


class _Settings:
    """scene.dr2_stage: the add-on's PropertyGroup, as a plain object."""

    DEFAULTS = dict(ir_dir="", stage_id="", stage_name="", location_name="", length_km=0.0, road_width=0.0, route_object="",
                    collision_collection="DR2_Collision", terrain_collection="DR2_Terrain", vista_collection="DR2_Vista",
                    objects_collection="DR2_Objects", stj_out="//stj", stj_usdz=True, usd_textures="png", usd_mtlx=True,
                    usd_bake=False, usd_bake_px=2048)

    def __init__(self):
        for k, v in self.DEFAULTS.items():
            setattr(self, k, v)
        self.bl_rna = type("R", (), {"properties": [type("P", (), {"identifier": k})() for k in self.DEFAULTS]})()


def run(ir, out, textures="png", objects=True, usdz=True, mtlx=True, debug=False, log=None, addon=None):
    """Imports the stage folder into the stand-in scene and exports the STJ track; returns (root layer path, log).
    On an error the log is written to <out>/stj_export*.log and the exception is raised."""
    bpy, scene, ctx = lite.install()
    scene.dr2_stage = _Settings()
    mod = addon or load_addon()
    mod.bpy = bpy
    mod._import_glb = lambda path, collection, lg: import_glb(bpy, path, collection, lg)
    log = log or mod.Log()
    out = os.path.abspath(out)
    os.makedirs(out, exist_ok=True)
    log.open_live(os.path.join(out, "stj_export_live.log"))
    try:
        log.info(f"bpylite: no Blender; {os.path.abspath(ir)} -> {out}")
        log.environment(ctx, scene.dr2_stage, sys.argv)
        mod.import_stage(ctx, os.path.abspath(ir), objects=objects, debug=debug, log=log)
        root = mod.export_stj(ctx, out, log, textures, mtlx, None, usdz)
        log.write_named(os.path.dirname(root), "stj_export")
    except Exception as e:
        import traceback
        log.error(f"{type(e).__name__}: {e}")
        log.debug("traceback:\n" + traceback.format_exc())
        log.write_named(out, "stj_export")
        raise
    log.info(f"done: {root}")
    return root, log


def main(argv=None):
    ap = argparse.ArgumentParser(description="DR2 stage IR -> STJ track, no Blender")
    ap.add_argument("--ir", required=True, help="stage folder made by dr2-extract (work/ir/<stage_id>)")
    ap.add_argument("--out", required=True, help="output folder")
    ap.add_argument("--textures", default="png", choices=("png", "dds"), help="PNG (default) or DDS copied as they are")
    ap.add_argument("--no-objects", action="store_true", help="skip the objects (trees, props): the ground only")
    ap.add_argument("--no-usdz", action="store_true", help="do not also write the single .usdz")
    ap.add_argument("--no-mtlx", action="store_true", help="UsdPreviewSurface only, no MaterialX")
    ap.add_argument("--debug", action="store_true")
    a = ap.parse_args(argv)
    try:
        root, log = run(a.ir, a.out, a.textures, not a.no_objects, not a.no_usdz and a.textures == "png", not a.no_mtlx, a.debug)
    except Exception as e:
        print(f"dr2_stj: failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print("STJ:", root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
