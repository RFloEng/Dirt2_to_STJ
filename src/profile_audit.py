"""python -B -I profile_audit.py <geometry.usdc>   (or: blender -b --python profile_audit.py -- <geometry.usdc>): audits visual materials against the 'visual material profile' of STJ's accepted
visual-materials proposal (3.1): UsdPreviewSurface on outputs:surface, colour space on every texture, opacityThreshold on cutouts,
doubleSided on cards, maps carried per material."""
import sys, collections
from pxr import Usd, UsdShade, UsdGeom
args = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[1:]
st = Usd.Stage.Open(args[0])
mats = [p for p in st.Traverse() if p.IsA(UsdShade.Material) and "/Materials/" in str(p.GetPath())]
no_surface, no_cs, cutout_no_thr, maps = [], [], [], collections.Counter()
for p in mats:
    m = UsdShade.Material(p)
    out = m.GetSurfaceOutput()
    src = out.GetConnectedSource() if out else None
    ps = None
    if src:
        ps = UsdShade.Shader(src[0].GetPrim())
        if ps.GetIdAttr().Get() != "UsdPreviewSurface": ps = None
    if ps is None: no_surface.append(p.GetName()); continue
    have = []
    for ch in p.GetChildren():
        s = UsdShade.Shader(ch)
        if s and s.GetIdAttr().Get() == "UsdUVTexture":
            if not s.GetInput("sourceColorSpace") or not s.GetInput("sourceColorSpace").Get(): no_cs.append(p.GetName())
            have.append(ch.GetName().replace("Texture", "").lower() or "diffuse")
    maps["+".join(sorted(have)) or "constant colour"] += 1
    op = ps.GetInput("opacity")
    if op and op.HasConnectedSource() and not ps.GetInput("opacityThreshold"): cutout_no_thr.append(p.GetName())
print("materials", len(mats), "| without UsdPreviewSurface:", len(no_surface), "| textures without colour space:", len(no_cs),
      "| opacity connected without threshold:", len(cutout_no_thr), cutout_no_thr[:3])
for k, v in maps.most_common(8): print("  ", v, k)
# MaterialX is the main material since 0.17.0: every material should carry outputs:mtlx:surface, and its image files a colour space
no_mtlx, mx_no_cs = [], 0
for p in mats:
    out = UsdShade.Material(p).GetSurfaceOutput("mtlx")
    if not (out and out.GetConnectedSource()): no_mtlx.append(p.GetName())
    for n in st.GetPrimAtPath(str(p.GetPath()) + "/MaterialX").GetChildren() if st.GetPrimAtPath(str(p.GetPath()) + "/MaterialX") else []:
        a = n.GetAttribute("inputs:file")
        if a and a.IsValid() and not a.GetColorSpace(): mx_no_cs += 1
print("MaterialX: materials without outputs:mtlx:surface:", len(no_mtlx), no_mtlx[:3], "| image files without colour space:", mx_no_cs)
dbl = sum(1 for p in st.Traverse() if p.IsA(UsdGeom.Mesh) and UsdGeom.Mesh(p).GetDoubleSidedAttr().Get())
print("double-sided meshes:", dbl)
