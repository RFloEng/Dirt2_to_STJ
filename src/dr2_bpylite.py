# SPDX-License-Identifier: Apache-2.0
"""bpylite: just enough of Blender's `bpy` and `mathutils` for dr2_stage_importer.py to import and export a DR2 stage
without Blender (numpy + usd-core + Pillow). dr2_stj.py installs it into sys.modules, then runs the add-on's own
import_stage() and export_stj() on it, so the STJ comes out of the same code as from Blender.

Only what that code calls is here: data blocks with ID properties, meshes (numpy arrays behind foreach_get/foreach_set),
materials with shader node trees, node groups, images (decoded with Pillow, PNG written with zlib), collections, objects,
curves and a scene. Anything else raises AttributeError on purpose: a missing piece shows up as an error, not as a
silent difference. It is not a general bpy replacement.
"""
import os
import re
import struct
import sys
import types
import zlib

import numpy as np


# ---- mathutils ---------------------------------------------------------------------------------------------------------

class Vector:
    def __init__(self, v=(0.0, 0.0, 0.0), _cb=None):
        self._v = [float(x) for x in v]
        self._cb = _cb

    def _set(self, i, x):
        self._v[i] = float(x)
        if self._cb:
            self._cb(self)

    x = property(lambda s: s._v[0], lambda s, x: s._set(0, x))
    y = property(lambda s: s._v[1], lambda s, x: s._set(1, x))
    z = property(lambda s: s._v[2], lambda s, x: s._set(2, x))
    w = property(lambda s: s._v[3], lambda s, x: s._set(3, x))

    def __len__(self):
        return len(self._v)

    def __iter__(self):
        return iter(self._v)

    def __getitem__(self, i):
        return self._v[i] if not isinstance(i, slice) else Vector(self._v[i])

    def __setitem__(self, i, x):
        self._set(i, x)

    def __array__(self, dtype=None, copy=None):
        return np.array(self._v, dtype=dtype or np.float64)

    def __add__(self, o):
        return Vector([a + b for a, b in zip(self._v, o)])

    def __sub__(self, o):
        return Vector([a - b for a, b in zip(self._v, o)])

    def __mul__(self, k):
        return Vector([a * k for a in self._v])

    __rmul__ = __mul__

    def __truediv__(self, k):
        return Vector([a / k for a in self._v])

    def __neg__(self):
        return Vector([-a for a in self._v])

    def __repr__(self):
        return f"Vector({tuple(self._v)})"

    def to_tuple(self):
        return tuple(self._v)

    @property
    def length(self):
        return float(np.linalg.norm(self._v))


class Quaternion:
    def __init__(self, v=(1.0, 0.0, 0.0, 0.0)):
        self.w, self.x, self.y, self.z = [float(a) for a in v]

    def __iter__(self):
        return iter((self.w, self.x, self.y, self.z))

    def to_matrix4(self):
        w, x, y, z = self.w, self.x, self.y, self.z
        n = w * w + x * x + y * y + z * z
        s = 2.0 / n if n else 0.0
        m = np.eye(4)
        m[0, 0], m[0, 1], m[0, 2] = 1 - s * (y * y + z * z), s * (x * y - z * w), s * (x * z + y * w)
        m[1, 0], m[1, 1], m[1, 2] = s * (x * y + z * w), 1 - s * (x * x + z * z), s * (y * z - x * w)
        m[2, 0], m[2, 1], m[2, 2] = s * (x * z - y * w), s * (y * z + x * w), 1 - s * (x * x + y * y)
        return m


class Matrix:
    def __init__(self, rows=None, _cb=None):
        self.m = np.eye(4) if rows is None else np.array([list(r) for r in rows], np.float64)
        self._cb = _cb

    @classmethod
    def Identity(cls, n=4):
        return cls()

    @classmethod
    def _from(cls, a):
        r = cls()
        r.m = np.array(a, np.float64)
        return r

    @classmethod
    def LocRotScale(cls, loc, rot, scale):
        r = np.eye(4)
        if rot is not None:
            r = rot.to_matrix4() if isinstance(rot, Quaternion) else np.array(rot, np.float64)
        sc = np.ones(3) if scale is None else np.array(list(scale), np.float64)
        out = r.copy()
        out[:3, :3] = r[:3, :3] * sc[None, :]
        if loc is not None:
            out[:3, 3] = np.array(list(loc), np.float64)
        return cls._from(out)

    def inverted(self):
        return Matrix._from(np.linalg.inv(self.m))

    def transposed(self):
        return Matrix._from(self.m.T)

    def __matmul__(self, o):
        if isinstance(o, Matrix):
            return Matrix._from(self.m @ o.m)
        v = np.array(list(o), np.float64)
        if len(v) == 3:
            return Vector(self.m[:3, :3] @ v + self.m[:3, 3])
        return Vector(self.m @ v)

    def __array__(self, dtype=None, copy=None):
        return np.array(self.m, dtype=dtype or np.float64)

    def __iter__(self):
        return iter([Vector(r) for r in self.m])

    def __getitem__(self, i):
        return Vector(self.m[i])

    @property
    def translation(self):
        return Vector(self.m[:3, 3])

    @translation.setter
    def translation(self, v):
        self.m[:3, 3] = [float(a) for a in v]
        if self._cb:
            self._cb()

    def decompose(self):
        t = Vector(self.m[:3, 3])
        sc = np.linalg.norm(self.m[:3, :3], axis=0)
        R = self.m[:3, :3] / np.where(sc == 0, 1, sc)
        if np.linalg.det(R) < 0:
            sc[0] = -sc[0]
            R[:, 0] = -R[:, 0]
        tr = R[0, 0] + R[1, 1] + R[2, 2]
        if tr > 0:
            s = np.sqrt(tr + 1.0) * 2
            q = (0.25 * s, (R[2, 1] - R[1, 2]) / s, (R[0, 2] - R[2, 0]) / s, (R[1, 0] - R[0, 1]) / s)
        elif R[0, 0] > R[1, 1] and R[0, 0] > R[2, 2]:
            s = np.sqrt(1.0 + R[0, 0] - R[1, 1] - R[2, 2]) * 2
            q = ((R[2, 1] - R[1, 2]) / s, 0.25 * s, (R[0, 1] + R[1, 0]) / s, (R[0, 2] + R[2, 0]) / s)
        elif R[1, 1] > R[2, 2]:
            s = np.sqrt(1.0 + R[1, 1] - R[0, 0] - R[2, 2]) * 2
            q = ((R[0, 2] - R[2, 0]) / s, (R[0, 1] + R[1, 0]) / s, 0.25 * s, (R[1, 2] + R[2, 1]) / s)
        else:
            s = np.sqrt(1.0 + R[2, 2] - R[0, 0] - R[1, 1]) * 2
            q = ((R[1, 0] - R[0, 1]) / s, (R[0, 2] + R[2, 0]) / s, (R[1, 2] + R[2, 1]) / s, 0.25 * s)
        return t, Quaternion(q), Vector(sc)


# ---- ID properties, data blocks --------------------------------------------------------------------------------------

class IDProps:
    """Blender's custom properties: item access, get, in."""

    def _props(self):
        return self.__dict__.setdefault("_idprops", {})

    def __getitem__(self, k):
        return self._props()[k]

    def __setitem__(self, k, v):
        self._props()[k] = v

    def __contains__(self, k):
        return k in self._props()

    def get(self, k, default=None):
        return self._props().get(k, default)

    def keys(self):
        return self._props().keys()


def _bl_name(name):
    b = name.encode("utf-8")
    return name if len(b) <= 63 else b[:63].decode("utf-8", "ignore")


class DataColl:
    """bpy.data.<kind>: new (names made unique with .001 like Blender), get, remove, iteration."""

    def __init__(self, factory=None):
        self.items = {}
        self.factory = factory
        self._next = {}                                 # base name -> next suffix to try (46 000 equal names stay linear)

    def _unique(self, name):
        name = _bl_name(name)
        if name not in self.items:
            return name
        base = name[:59]
        k = self._next.get(base, 1)
        while f"{base}.{k:03d}" in self.items:
            k += 1
        self._next[base] = k + 1
        return f"{base}.{k:03d}"

    def new(self, name, *a, **k):
        item = self.factory(self._unique(name), *a, **k)
        self.items[item.name] = item
        item._owner = self
        return item

    def add(self, item):
        item.name = self._unique(item.name)
        self.items[item.name] = item
        item._owner = self
        return item

    def get(self, name, default=None):
        return self.items.get(name, default)

    def __getitem__(self, name):
        return self.items[name]

    def __contains__(self, name):
        return name in self.items or name in self.items.values()

    def __iter__(self):
        return iter(list(self.items.values()))

    def __len__(self):
        return len(self.items)

    def remove(self, item):
        self.items.pop(item.name, None)
        if hasattr(item, "_unlink_all"):
            item._unlink_all()


# ---- mesh ------------------------------------------------------------------------------------------------------------

class _Data:
    """A column of mesh data behind foreach_get / foreach_set (the field name is ignored: one column per block)."""

    def __init__(self, a):
        self.a = a

    def __len__(self):
        return len(self.a)

    def foreach_get(self, field, buf):
        buf[:] = np.asarray(self.a).reshape(-1).astype(buf.dtype, copy=False)

    def foreach_set(self, field, vals):
        self.a[...] = np.asarray(vals, self.a.dtype).reshape(self.a.shape)


class _Vertices:
    def __init__(self):
        self.co = np.zeros((0, 3), np.float32)

    def add(self, n):
        self.co = np.concatenate([self.co, np.zeros((n, 3), np.float32)])

    def __len__(self):
        return len(self.co)

    def foreach_get(self, field, buf):
        buf[:] = self.co.reshape(-1)

    def foreach_set(self, field, vals):
        self.co[...] = np.asarray(vals, np.float32).reshape(self.co.shape)


class _Loops:
    def __init__(self):
        self.vi = np.zeros(0, np.int32)

    def add(self, n):
        self.vi = np.concatenate([self.vi, np.zeros(n, np.int32)])

    def __len__(self):
        return len(self.vi)

    def foreach_get(self, field, buf):
        buf[:] = self.vi

    def foreach_set(self, field, vals):
        self.vi[...] = np.asarray(vals, np.int32).reshape(self.vi.shape)


class _Polys:
    def __init__(self, mesh):
        self.mesh = mesh
        self.loop_start = np.zeros(0, np.int32)
        self.material_index = np.zeros(0, np.int32)
        self.use_smooth = np.zeros(0, bool)

    def add(self, n):
        self.loop_start = np.concatenate([self.loop_start, np.zeros(n, np.int32)])
        self.material_index = np.concatenate([self.material_index, np.zeros(n, np.int32)])
        self.use_smooth = np.concatenate([self.use_smooth, np.zeros(n, bool)])

    def __len__(self):
        return len(self.loop_start)

    def loop_total(self):
        ends = np.append(self.loop_start[1:], len(self.mesh.loops))
        return (ends - self.loop_start).astype(np.int32)

    def foreach_get(self, field, buf):
        a = self.loop_total() if field == "loop_total" else getattr(self, field)
        buf[:] = a.astype(buf.dtype, copy=False)

    def foreach_set(self, field, vals):
        a = getattr(self, field)
        a[...] = np.asarray(vals, a.dtype).reshape(a.shape)


_ATTR_COMPS = {"FLOAT": 1, "INT": 1, "FLOAT2": 2, "FLOAT_VECTOR": 3, "FLOAT_COLOR": 4, "BYTE_COLOR": 4, "BOOLEAN": 1}


class Attribute:
    def __init__(self, name, data_type, domain, n):
        self.name, self.data_type, self.domain = name, data_type, domain
        c = _ATTR_COMPS[data_type]
        dt = np.int32 if data_type == "INT" else bool if data_type == "BOOLEAN" else np.float32
        self.data = _Data(np.zeros((n, c) if c > 1 else n, dt))

    def __bool__(self):
        return True


class _Attributes:
    def __init__(self, mesh):
        self.mesh = mesh
        self.items = {}

    def _count(self, domain):
        m = self.mesh
        return {"POINT": len(m.vertices), "FACE": len(m.polygons), "CORNER": len(m.loops), "EDGE": 0}[domain]

    def new(self, name, data_type, domain):
        a = Attribute(name, data_type, domain, self._count(domain))
        self.items[name] = a
        return a

    def get(self, name, default=None):
        return self.items.get(name, default)

    def __contains__(self, name):
        return name in self.items

    def __iter__(self):
        return iter(list(self.items.values()))

    def __len__(self):
        return len(self.items)

    def __getitem__(self, k):
        return self.items[k]


class _ColorAttributes:
    def __init__(self, mesh):
        self.mesh = mesh

    def _list(self):
        return [a for a in self.mesh.attributes if a.data_type in ("FLOAT_COLOR", "BYTE_COLOR")]

    def new(self, name, data_type, domain):
        return self.mesh.attributes.new(name, data_type, domain)

    def get(self, name, default=None):
        return next((a for a in self._list() if a.name == name), default)

    def __contains__(self, name):
        return self.get(name) is not None

    def __len__(self):
        return len(self._list())

    def __getitem__(self, i):
        return self._list()[i] if isinstance(i, int) else self.get(i)

    def __iter__(self):
        return iter(self._list())


class UVLayer:
    def __init__(self, name, n):
        self.name = name
        self.data = _Data(np.zeros((n, 2), np.float32))
        self.active_render = False
        self.active = False


class _UVLayers:
    def __init__(self, mesh):
        self.mesh = mesh
        self.items = []

    def new(self, name="UVMap"):
        u = UVLayer(name, len(self.mesh.loops))
        if not self.items:
            u.active = True
        self.items.append(u)
        return u

    @property
    def active(self):
        return next((u for u in self.items if u.active), None)

    def get(self, name, default=None):
        return next((u for u in self.items if u.name == name), default)

    def __getitem__(self, i):
        return self.items[i] if isinstance(i, int) else self.get(i)

    def __iter__(self):
        return iter(list(self.items))

    def __len__(self):
        return len(self.items)

    def __bool__(self):
        return bool(self.items)


class _CornerNormals:
    def __init__(self, mesh):
        self.mesh = mesh

    def foreach_get(self, field, buf):
        me = self.mesh
        vi = me.loops.vi
        if me._custom is not None:
            n = me._custom[vi]
        else:                                                  # flat shading: the face normal on each corner
            nf = len(me.polygons)
            tri = vi.reshape(nf, 3) if nf and len(vi) == nf * 3 else None
            co = me.vertices.co
            if tri is None:
                n = np.zeros((len(vi), 3), np.float32)
            else:
                fn = np.cross(co[tri[:, 1]] - co[tri[:, 0]], co[tri[:, 2]] - co[tri[:, 0]])
                ln = np.linalg.norm(fn, axis=1, keepdims=True)
                fn = fn / np.where(ln == 0, 1, ln)
                n = np.repeat(fn, 3, axis=0)
        buf[:] = np.asarray(n, np.float32).reshape(-1)


class Mesh(IDProps):
    def __init__(self, name):
        self.name = name
        self.vertices = _Vertices()
        self.loops = _Loops()
        self.polygons = _Polys(self)
        self.attributes = _Attributes(self)
        self.color_attributes = _ColorAttributes(self)
        self.uv_layers = _UVLayers(self)
        self.materials = []
        self._custom = None

    @property
    def corner_normals(self):
        return _CornerNormals(self)

    def update(self, **k):
        pass

    def from_pydata(self, verts, edges, faces):
        """Loose geometry only (the --debug overlay: gate lines). Edges are kept, faces are not supported."""
        if faces:
            raise NotImplementedError("bpylite from_pydata: faces")
        co = np.asarray([tuple(v) for v in verts], np.float32).reshape(-1, 3)
        self.vertices = _Vertices()
        self.vertices.co = co
        self.edges = [tuple(e) for e in edges]

    def normals_split_custom_set_from_vertices(self, normals):
        self._custom = np.asarray(normals, np.float32).reshape(-1, 3)

    def transform(self, matrix):
        m = np.array(matrix, np.float64)
        co = self.vertices.co.astype(np.float64)
        self.vertices.co = (co @ m[:3, :3].T + m[:3, 3]).astype(np.float32)
        if self._custom is not None:
            n = self._custom.astype(np.float64) @ m[:3, :3].T
            ln = np.linalg.norm(n, axis=1, keepdims=True)
            self._custom = (n / np.where(ln == 0, 1, ln)).astype(np.float32)


# ---- shader nodes ----------------------------------------------------------------------------------------------------

class _NodeSocket:
    """bpy.types.NodeSocket (the add-on tests isinstance against it)."""


class Socket(_NodeSocket):
    def __init__(self, node, name, identifier, is_output, default=None):
        self.node, self.name, self.identifier, self.is_output = node, name, identifier, is_output
        self.default_value = default
        self.hide = False

    @property
    def links(self):
        tree = self.node.tree
        if tree is None:
            return []
        if self.is_output:
            return [l for l in tree.links.items if l.from_socket is self]
        return [l for l in tree.links.items if l.to_socket is self]

    @property
    def is_linked(self):
        return bool(self.links)


class Sockets:
    def __init__(self, node, is_output, lenient=False):
        self.node, self.is_output, self.lenient = node, is_output, lenient
        self.items = []

    def add(self, name, identifier=None, default=None):
        s = Socket(self.node, name, identifier or name, self.is_output, default)
        self.items.append(s)
        return s

    def get(self, key, default=None):
        for s in self.items:
            if s.name == key or s.identifier == key:
                return s
        return default

    def __getitem__(self, k):
        if isinstance(k, slice):
            return self.items[k]
        if isinstance(k, int):
            while self.lenient and k >= len(self.items):
                self.add(f"Socket_{len(self.items)}")
            return self.items[k]
        s = self.get(k)
        if s is None:
            if self.lenient:
                return self.add(k)
            raise KeyError(k)
        return s

    def __iter__(self):
        return iter(list(self.items))

    def __len__(self):
        return len(self.items)


F, V, C = 0.0, (0.0, 0.0, 0.0), (0.8, 0.8, 0.8, 1.0)
# kind -> (bpy node type, [(input name, identifier, default)], [(output name, identifier)], default attributes)
_NODE_KINDS = {
    "ShaderNodeMath": ("MATH", [("Value", "Value", 0.5), ("Value", "Value_001", 0.5), ("Value", "Value_002", 0.5)],
                       [("Value", "Value")], {"operation": "ADD", "use_clamp": False}),
    "ShaderNodeVectorMath": ("VECT_MATH", [("Vector", "Vector", V), ("Vector", "Vector_001", V), ("Vector", "Vector_002", V),
                                           ("Scale", "Scale", 1.0)], [("Vector", "Vector"), ("Value", "Value")],
                             {"operation": "ADD"}),
    "ShaderNodeTexImage": ("TEX_IMAGE", [("Vector", "Vector", V)], [("Color", "Color"), ("Alpha", "Alpha")],
                           {"image": None, "interpolation": "Linear", "extension": "REPEAT", "projection": "FLAT"}),
    "ShaderNodeAttribute": ("ATTRIBUTE", [], [("Color", "Color"), ("Vector", "Vector"), ("Fac", "Fac"), ("Alpha", "Alpha")],
                            {"attribute_type": "GEOMETRY", "attribute_name": ""}),
    "ShaderNodeUVMap": ("UVMAP", [], [("UV", "UV")], {"uv_map": ""}),
    "ShaderNodeTexCoord": ("TEX_COORD", [], [("Generated", "Generated"), ("Normal", "Normal"), ("UV", "UV"), ("Object", "Object"),
                                             ("Camera", "Camera"), ("Window", "Window"), ("Reflection", "Reflection")], {}),
    "ShaderNodeSeparateXYZ": ("SEPXYZ", [("Vector", "Vector", V)], [("X", "X"), ("Y", "Y"), ("Z", "Z")], {}),
    "ShaderNodeCombineXYZ": ("COMBXYZ", [("X", "X", 0.0), ("Y", "Y", 0.0), ("Z", "Z", 0.0)], [("Vector", "Vector")], {}),
    "ShaderNodeMix": ("MIX", [("Factor", "Factor_Float", 0.5), ("Factor", "Factor_Vector", (0.5, 0.5, 0.5)),
                              ("A", "A_Float", 0.0), ("B", "B_Float", 0.0), ("A", "A_Vector", V), ("B", "B_Vector", V),
                              ("A", "A_Color", C), ("B", "B_Color", C)],
                      [("Result", "Result_Float"), ("Result", "Result_Vector"), ("Result", "Result_Color")],
                      {"data_type": "FLOAT", "blend_type": "MIX", "clamp_factor": True}),
    "ShaderNodeTangent": ("TANGENT", [], [("Tangent", "Tangent")], {"direction_type": "RADIAL", "uv_map": ""}),
    "ShaderNodeNewGeometry": ("NEW_GEOMETRY", [], [("Position", "Position"), ("Normal", "Normal"), ("Tangent", "Tangent"),
                                                   ("True Normal", "True Normal"), ("Incoming", "Incoming")], {}),
    "ShaderNodeVertexColor": ("VERTEX_COLOR", [], [("Color", "Color"), ("Alpha", "Alpha")], {"layer_name": ""}),
    "ShaderNodeNormalMap": ("NORMAL_MAP", [("Strength", "Strength", 1.0), ("Color", "Color", (0.5, 0.5, 1.0, 1.0))],
                            [("Normal", "Normal")], {"space": "TANGENT", "uv_map": ""}),
    "ShaderNodeBsdfPrincipled": ("BSDF_PRINCIPLED",
                                 [("Base Color", "Base Color", (0.8, 0.8, 0.8, 1.0)), ("Metallic", "Metallic", 0.0),
                                  ("Roughness", "Roughness", 0.5), ("Alpha", "Alpha", 1.0), ("Normal", "Normal", V),
                                  ("Specular IOR Level", "Specular IOR Level", 0.5),
                                  ("Emission Color", "Emission Color", (1.0, 1.0, 1.0, 1.0)),
                                  ("Emission Strength", "Emission Strength", 0.0)], [("BSDF", "BSDF")], {}),
    "ShaderNodeOutputMaterial": ("OUTPUT_MATERIAL", [("Surface", "Surface", None)], [], {}),
}


class Node:
    def __init__(self, tree, kind, name):
        self.tree, self.bl_idname, self.name, self.label = tree, kind, name, ""
        self.hide = False
        self._loc = Vector((0.0, 0.0))
        self.node_tree = None
        spec = _NODE_KINDS.get(kind)
        if spec is None and kind in ("NodeGroupInput", "NodeGroupOutput"):
            self.type = "GROUP_INPUT" if kind == "NodeGroupInput" else "GROUP_OUTPUT"
            self.inputs, self.outputs = Sockets(self, False), Sockets(self, True)
            for it in getattr(tree, "interface", None).items_tree if getattr(tree, "interface", None) else []:
                if kind == "NodeGroupInput" and it.in_out == "INPUT":
                    self.outputs.add(it.name, it.identifier, it.default_value)
                if kind == "NodeGroupOutput" and it.in_out == "OUTPUT":
                    self.inputs.add(it.name, it.identifier, it.default_value)
        elif spec is None and kind == "ShaderNodeGroup":
            self.type = "GROUP"
            self.inputs, self.outputs = Sockets(self, False), Sockets(self, True)
        elif spec is None:                                  # a node this module does not model (geometry nodes): lenient
            self.type = kind
            self.inputs, self.outputs = Sockets(self, False, True), Sockets(self, True, True)
        else:
            self.type = spec[0]
            self.inputs, self.outputs = Sockets(self, False), Sockets(self, True)
            for n, i, d in spec[1]:
                self.inputs.add(n, i, d)
            for n, i in spec[2]:
                self.outputs.add(n, i)
            for k, v in spec[3].items():
                setattr(self, k, v)

    location = property(lambda s: s._loc, lambda s, v: setattr(s, "_loc", Vector(v)))

    def __setattr__(self, k, v):
        object.__setattr__(self, k, v)
        if k == "node_tree" and v is not None and self.type == "GROUP":
            self.inputs, self.outputs = Sockets(self, False), Sockets(self, True)
            for it in v.interface.items_tree:
                (self.inputs if it.in_out == "INPUT" else self.outputs).add(it.name, it.identifier, it.default_value)

    def __hash__(self):
        return id(self)


class Link:
    def __init__(self, a, b):
        self.from_socket, self.to_socket = a, b
        self.from_node, self.to_node = a.node, b.node


class _Nodes:
    def __init__(self, tree):
        self.tree, self.items = tree, []

    def new(self, kind):
        base = re.sub(r"^(ShaderNode|GeometryNode|FunctionNode)", "", kind)
        base = re.sub(r"(?<!^)(?=[A-Z])", " ", base)
        names = {n.name for n in self.items}
        name, k = base, 0
        while name in names:
            k += 1
            name = f"{base}.{k:03d}"
        n = Node(self.tree, kind, name)
        self.items.append(n)
        return n

    def remove(self, n):
        self.items.remove(n)
        self.tree.links.items = [l for l in self.tree.links.items if l.from_node is not n and l.to_node is not n]

    def get(self, name, default=None):
        return next((n for n in self.items if n.name == name), default)

    def __iter__(self):
        return iter(list(self.items))

    def __len__(self):
        return len(self.items)

    def __getitem__(self, k):
        return self.items[k] if isinstance(k, int) else self.get(k)


class _Links:
    def __init__(self):
        self.items = []

    def new(self, a, b, **k):
        self.items = [l for l in self.items if l.to_socket is not b]          # one link per input
        l = Link(a, b)
        self.items.append(l)
        return l

    def remove(self, l):
        if l in self.items:
            self.items.remove(l)

    def __iter__(self):
        return iter(list(self.items))

    def __len__(self):
        return len(self.items)


class _IfaceItem:
    def __init__(self, name, in_out, socket_type, ident):
        self.name, self.in_out, self.socket_type, self.identifier = name, in_out, socket_type, ident
        self.default_value = 0.0 if "Float" in socket_type else None
        self.min_value, self.max_value, self.description = 0.0, 1.0, ""
        self.item_type = "SOCKET"


class _Interface:
    def __init__(self):
        self.items_tree = []

    def new_socket(self, name, in_out="INPUT", socket_type="NodeSocketFloat", **k):
        it = _IfaceItem(name, in_out, socket_type, f"Socket_{len(self.items_tree)}")
        if "Color" in socket_type:
            it.default_value = (0.0, 0.0, 0.0, 1.0)
        elif "Vector" in socket_type:
            it.default_value = (0.0, 0.0, 0.0)
        self.items_tree.append(it)
        return it


class NodeTree(IDProps):
    def __init__(self, name, tree_type="ShaderNodeTree"):
        self.name, self.bl_idname = name, tree_type
        self.nodes, self.links, self.interface = _Nodes(self), _Links(), _Interface()
        self.is_modifier = False


class Material(IDProps):
    def __init__(self, name):
        self.name = name
        self.use_nodes = True
        self.use_backface_culling = False
        self.surface_render_method = "DITHERED"
        self.blend_method = "OPAQUE"
        self.node_tree = NodeTree(name)
        bsdf = self.node_tree.nodes.new("ShaderNodeBsdfPrincipled")
        out = self.node_tree.nodes.new("ShaderNodeOutputMaterial")
        self.node_tree.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])

    @property
    def original(self):
        return self


# ---- images ----------------------------------------------------------------------------------------------------------

_LRU = {}


def _dds_fix(data):
    """(bytes Pillow can open, is_bc5). The sRGB variants of BC1/BC2/BC3 (DXGI 72, 75, 78: 74 of the 926 textures of the Spain
    stage) are the same blocks as UNORM, which Pillow knows; Blender, like this, does not convert on load. Used by both the
    header read (size) and the pixel decode."""
    bc5 = False
    if data[:4] == b"DDS " and len(data) > 132:
        if data[84:88] == b"DX10":
            dxgi = struct.unpack_from("<I", data, 128)[0]
            if dxgi in (72, 75, 78):
                data = data[:128] + struct.pack("<I", dxgi - 1) + data[132:]
            bc5 = dxgi in (83, 84)
        else:
            bc5 = data[84:88] in (b"ATI2", b"BC5U", b"BC5S")
    return data, bc5


def _decode(path):
    """(h, w, 4) uint8, rows top to bottom, of a DDS/PNG/TGA file with Pillow."""
    try:
        from PIL import Image
    except ImportError as e:
        raise RuntimeError("Pillow is needed to read DDS textures (pip install pillow)") from e
    import io
    try:
        with open(path, "rb") as f:
            data = f.read()
        data, bc5 = _dds_fix(data)
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            a = np.array(im.convert("RGBA"), np.uint8)
        if bc5:
            # two-channel normal map: Blender fills blue with the reconstructed z, scaled to 0..1 (z * 0.5 + 0.5)
            x = a[..., 0].astype(np.float32) / 255.0 * 2.0 - 1.0
            y = a[..., 1].astype(np.float32) / 255.0 * 2.0 - 1.0
            z = np.sqrt(np.clip(1.0 - x * x - y * y, 0.0, 1.0))
            a[..., 2] = np.rint((z * 0.5 + 0.5) * 255.0).astype(np.uint8)
        return a
    except Exception as e:
        raise RuntimeError(f"cannot read {path}: {e}") from e


def _png_bytes(a):
    """PNG file bytes of an (h, w, 4) uint8 array (rows top to bottom); RGB when the alpha is all 255."""
    h, w = a.shape[:2]
    if (a[..., 3] == 255).all():
        a, ct = a[..., :3], 2
    else:
        ct = 6
    raw = np.concatenate([np.zeros((h, 1), np.uint8), a.reshape(h, -1)], axis=1).tobytes()

    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, ct, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


class _ColourSpace:
    def __init__(self):
        self.name = "sRGB"


class _Pixels:
    def __init__(self, img):
        self.img = img

    def __len__(self):
        w, h = self.img.size
        return w * h * 4

    def foreach_get(self, buf):
        a = self.img._u8()
        buf[:] = (a[::-1].astype(np.float32) / 255.0).reshape(-1)               # Blender: rows bottom to top

    def foreach_set(self, vals):
        w, h = self.img.size
        v = np.clip(np.asarray(vals, np.float32).reshape(h, w, 4), 0, 1)
        self.img._set_u8(np.rint(v * 255).astype(np.uint8)[::-1].copy())


class Image(IDProps):
    def __init__(self, name, path="", size=None, array=None):
        self.name, self.filepath, self.filepath_raw = name, path, path
        self.colorspace_settings = _ColourSpace()
        self.alpha_mode, self.file_format = "STRAIGHT", "PNG"
        self.pixels = _Pixels(self)
        self._arr = array
        self._size = size

    @property
    def size(self):
        if self._size is None:
            try:
                import io
                from PIL import Image as PI
                with open(self.filepath, "rb") as f:
                    head = _dds_fix(f.read(256))[0]                              # the header is all Pillow needs for the size
                try:
                    with PI.open(io.BytesIO(head)) as im:
                        self._size = im.size
                except Exception:                                                # a format that needs more than 256 bytes
                    with open(self.filepath, "rb") as f:
                        with PI.open(io.BytesIO(_dds_fix(f.read())[0])) as im:
                            self._size = im.size
            except Exception as e:
                self._size = (0, 0)
                self._size_error = f"{type(e).__name__}: {e}"
        return tuple(self._size)

    def _u8(self):
        if self._arr is not None:
            return self._arr
        a = _LRU.get(self.filepath)
        if a is None:
            a = _decode(self.filepath)
            if len(_LRU) >= 3:                                                   # a 4096 x 4096 RGBA image is 64 MB
                _LRU.pop(next(iter(_LRU)))
            _LRU[self.filepath] = a
        return a

    def _set_u8(self, a):
        self._arr = a
        self._size = (a.shape[1], a.shape[0])

    def save(self, filepath=None, **k):
        path = filepath or self.filepath_raw or self.filepath
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "wb") as f:
            f.write(_png_bytes(self._u8()))


class _Images(DataColl):
    def load(self, path, check_existing=False):
        path = os.path.abspath(path)
        if not os.path.isfile(path):
            raise RuntimeError(f"Error: Cannot read '{path}': No such file or directory")
        if check_existing:
            for im in self.items.values():
                if im.filepath == path:
                    return im
        im = self.new(os.path.basename(path), path)
        im.size                                                                  # reads the header: bad files fail here
        if im.size == (0, 0):
            self.items.pop(im.name, None)
            raise RuntimeError(f"Error: Cannot read '{path}' ({getattr(im, '_size_error', 'unknown format')})")
        return im

    def new(self, name, *a, **k):
        if len(a) >= 2 and isinstance(a[0], int):                                # images.new(name, width, height, alpha=)
            w, h = a[0], a[1]
            arr = np.zeros((h, w, 4), np.uint8)
            arr[..., 3] = 255
            im = DataColl.new(self, name, "", (w, h), arr)
            return im
        return DataColl.new(self, name, *a, **k)


# ---- curves, collections, objects, scene -----------------------------------------------------------------------------

class _Point:
    def __init__(self):
        self.co = (0.0, 0.0, 0.0, 1.0)
        self.radius = 1.0


class _Points:
    def __init__(self):
        self.items = [_Point()]

    def add(self, n):
        self.items += [_Point() for _ in range(n)]

    def __iter__(self):
        return iter(self.items)

    def __len__(self):
        return len(self.items)

    def __getitem__(self, i):
        return self.items[i]


class _Spline:
    def __init__(self, kind):
        self.type, self.points, self.bezier_points = kind, _Points(), []


class _Splines:
    def __init__(self):
        self.items = []

    def new(self, kind):
        s = _Spline(kind)
        self.items.append(s)
        return s

    def __len__(self):
        return len(self.items)

    def __getitem__(self, i):
        return self.items[i]

    def __iter__(self):
        return iter(self.items)

    def __bool__(self):
        return bool(self.items)


class Curve(IDProps):
    def __init__(self, name, kind="CURVE"):
        self.name, self.dimensions, self.splines = name, "3D", _Splines()


class _ObjList:
    """Objects of a collection: an insertion-ordered dict keyed by identity (link/unlink stay O(1) with 46 000 objects)."""

    def __init__(self, coll):
        self.coll, self.d = coll, {}

    @property
    def items(self):
        return list(self.d.values())

    def link(self, o):
        if id(o) not in self.d:
            self.d[id(o)] = o
            if self.coll not in o.users_collection:
                o.users_collection.append(self.coll)

    def unlink(self, o):
        self.d.pop(id(o), None)
        if self.coll in o.users_collection:
            o.users_collection.remove(self.coll)

    def __iter__(self):
        return iter(list(self.d.values()))

    def __len__(self):
        return len(self.d)

    def get(self, name, default=None):
        return next((o for o in self.d.values() if o.name == name), default)


class _Children:
    def __init__(self):
        self.items = []

    def link(self, c):
        if c not in self.items:
            self.items.append(c)

    def unlink(self, c):
        if c in self.items:
            self.items.remove(c)

    def get(self, name, default=None):
        return next((c for c in self.items if c.name == name), default)

    def __iter__(self):
        return iter(list(self.items))

    def __len__(self):
        return len(self.items)


class LayerCollection:
    def __init__(self, coll):
        self.collection, self.hide_viewport, self.exclude = coll, False, False

    @property
    def children(self):
        return [c._layer() for c in self.collection.children]


class Collection(IDProps):
    def __init__(self, name):
        self.name = name
        self.objects, self.children = _ObjList(self), _Children()
        self.hide_render = self.hide_viewport = False
        self._lc = None

    def _layer(self):
        if self._lc is None:
            self._lc = LayerCollection(self)
        return self._lc

    @property
    def all_objects(self):
        out = list(self.objects)
        for c in self.children:
            out += c.all_objects
        return out

    @property
    def children_recursive(self):
        out = []
        for c in self.children:
            out += [c] + c.children_recursive
        return out

    def _unlink_all(self):
        pass


class Object(IDProps):
    def __init__(self, name, data=None):
        self.name, self.data = name, data
        self.users_collection = []
        self.hide_render = self.hide_viewport = False
        self.matrix_world = Matrix()
        self.modifiers = _Modifiers()
        self.empty_display_type, self.empty_display_size = "PLAIN_AXES", 1.0

    @property
    def type(self):
        return "MESH" if isinstance(self.data, Mesh) else "CURVE" if isinstance(self.data, Curve) else "EMPTY"

    @property
    def material_slots(self):
        return [types.SimpleNamespace(material=m) for m in getattr(self.data, "materials", [])]

    @property
    def location(self):
        return Vector(self.matrix_world.translation, _cb=lambda v: setattr(self.matrix_world, "translation", v))

    @location.setter
    def location(self, v):
        self.matrix_world.translation = v

    def evaluated_get(self, dg):
        return self

    def to_mesh(self):
        return self.data

    def to_mesh_clear(self):
        pass

    def _unlink_all(self):
        for c in list(self.users_collection):
            c.objects.unlink(self)


class _Modifier(IDProps):
    def __init__(self, name, kind):
        self.name, self.type, self.node_group, self.show_render = name, kind, None, True


class _Modifiers(list):
    def new(self, name, kind):
        m = _Modifier(name, kind)
        self.append(m)
        return m


class Scene(IDProps):
    def __init__(self, name="Scene"):
        self.name = name
        self.collection = Collection("Scene Collection")
        self.unit_settings = types.SimpleNamespace(system="METRIC", scale_length=1.0)
        self.dr2_stage = None
        self.view_layers = [types.SimpleNamespace(layer_collection=self.collection._layer())]

    @property
    def objects(self):
        return self.collection.all_objects


class _Depsgraph:
    pass


class _Context:
    def __init__(self, scene):
        self.scene = scene

    def evaluated_depsgraph_get(self):
        return _Depsgraph()


# ---- the modules -----------------------------------------------------------------------------------------------------

def _stub(*a, **k):
    return None


def build(scene=None):
    """Returns (bpy module, mathutils module, scene, context)."""
    scene = scene or Scene()
    bpy = types.ModuleType("bpy")
    bpy.types = types.SimpleNamespace(Operator=object, Panel=object, PropertyGroup=object, NodeSocket=_NodeSocket,
                                      Scene=types.SimpleNamespace(), Object=Object, Mesh=Mesh, Material=Material)
    bpy.props = types.SimpleNamespace(**{n: _stub for n in ("StringProperty", "BoolProperty", "EnumProperty", "FloatProperty",
                                                            "IntProperty", "PointerProperty", "CollectionProperty")})
    bpy.utils = types.SimpleNamespace(register_class=_stub, unregister_class=_stub)

    def abspath(p, *a, **k):
        return p[2:] if isinstance(p, str) and p.startswith("//") else p

    bpy.path = types.SimpleNamespace(abspath=abspath, basename=lambda p: os.path.basename(p))
    data = types.SimpleNamespace(
        filepath="", images=_Images(Image), materials=DataColl(Material), meshes=DataColl(Mesh),
        objects=DataColl(Object), collections=DataColl(Collection), node_groups=DataColl(NodeTree),
        curves=DataColl(Curve), screens=[], scenes=[scene])
    bpy.data = data
    bpy.app = types.SimpleNamespace(background=True, version_string="bpylite (no Blender)", build_hash=b"", tempdir=os.getcwd(),
                                    version=(5, 2, 0))
    ctx = _Context(scene)
    bpy.context = ctx
    bpy.ops = types.SimpleNamespace()
    mu = types.ModuleType("mathutils")
    mu.Vector, mu.Matrix, mu.Quaternion = Vector, Matrix, Quaternion
    return bpy, mu, scene, ctx


def install(scene=None):
    """Puts bpylite into sys.modules as bpy and mathutils (before dr2_stage_importer is imported)."""
    bpy, mu, scene, ctx = build(scene)
    sys.modules["bpy"], sys.modules["mathutils"] = bpy, mu
    return bpy, scene, ctx
