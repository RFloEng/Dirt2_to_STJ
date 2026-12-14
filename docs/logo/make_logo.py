"""
Draws the Dirt2 to STJ logo, in the style of the STJ logo: a road drawn as a node network, bold
geometric letters with one orange letter, an orange racing line ending in an arrow, and the
repository name underneath. Here the road is a gravel hairpin.

    python docs/logo/make_logo.py        # writes docs/logo.svg and docs/logo.png

Needs fontTools and pillow, and the Montserrat SemiBold font (OFL) installed.
"""
import math
import os
from pathlib import Path

from fontTools.pens.basePen import BasePen
from fontTools.ttLib import TTFont
from PIL import Image, ImageDraw

DOCS = Path(__file__).resolve().parent.parent
ORANGE, BLACK, SIZE, SS = "#fa6b1d", "#000000", 1254, 4


def bezier(p, u):
    w = ((1 - u) ** 3, 3 * (1 - u) ** 2 * u, 3 * (1 - u) * u ** 2, u ** 3)
    return tuple(sum(w[i] * p[i][k] for i in range(4)) for k in (0, 1))


def bezier_at(ctrl, u):
    """Point and unit normal of the road centre; ctrl is a chain of cubic segments, u in 0..1."""
    i = min(int(u * len(ctrl)), len(ctrl) - 1)
    t = u * len(ctrl) - i
    a, b = bezier(ctrl[i], max(0.0, t - 1e-3)), bezier(ctrl[i], min(1.0, t + 1e-3))
    d = math.hypot(b[0] - a[0], b[1] - a[1])
    return bezier(ctrl[i], t), (-(b[1] - a[1]) / d, (b[0] - a[0]) / d)


def road():
    """Items are ("line", points, width, colour), ("dot", centre, radius, colour) or ("fill", contours, colour)."""
    ctrl = [[(262, 505), (500, 525), (990, 500), (955, 372)],
            [(955, 372), (920, 255), (520, 345), (500, 262)],
            [(500, 262), (485, 190), (640, 168), (850, 172)]]
    n, half = 24, 43
    left, right, mid = [], [], []
    for k in range(n + 1):
        (x, y), (nx, ny) = bezier_at(ctrl, k / n)
        left.append((x + nx * half, y + ny * half))
        right.append((x - nx * half, y - ny * half))
        mid.append((x, y, nx, ny))
    items = [("line", [left[k], right[k]], 6, BLACK) for k in (0, 4, 8, 12, 16, 20, 24)]
    for k in range(0, n, 4):
        a, b = (left, right) if k % 8 == 0 else (right, left)
        items.append(("line", [a[k], b[k + 4]], 6, BLACK))
    items += [("line", edge, 13, BLACK) for edge in (left, right)]
    items += [("dot", p, 12, BLACK) for p in (right[4], left[8], right[16], left[20])]
    # racing line: swings from one side of the road to the other and leaves it as an arrow
    line = []
    for k, (x, y, nx, ny) in enumerate(mid[:-1]):
        off = 0.45 * half * math.sin(math.pi * k / n * 3.0)
        line.append((x + nx * off, y + ny * off))
    (px, py), (ex, ey) = line[-2], line[-1]
    ang = math.atan2(ey - py, ex - px) - 0.45
    ax, ay = math.cos(ang), math.sin(ang)
    tip = (ex + 160 * ax, ey + 160 * ay)
    base = (tip[0] - 64 * ax, tip[1] - 64 * ay)
    items.append(("line", line + [(base[0] + 8 * ax, base[1] + 8 * ay)], 16, ORANGE))
    items.append(("fill", [[tip, (base[0] - ay * 30, base[1] + ax * 30), (base[0] + ay * 30, base[1] - ax * 30)]], ORANGE))
    return items


def arc(cx, cy, r, a0, a1, n=24):
    return [(cx + r * math.cos(math.radians(a0 + (a1 - a0) * i / n)), cy + r * math.sin(math.radians(a0 + (a1 - a0) * i / n)))
            for i in range(n + 1)]


def letters():
    """D, 2 and S as stroked centre lines, square ends and rounded corners, like the STJ letters."""
    w, r = 56, 44
    top, bottom = 578, 805
    yt, yb, ym = top + w / 2, bottom - w / 2, (top + bottom) / 2
    x0, x1 = 252 + w / 2, 500 - w / 2                    # D
    d = [(x0, yt)] + arc(x1 - 2 * r, yt + 2 * r, 2 * r, -90, 0) + arc(x1 - 2 * r, yb - 2 * r, 2 * r, 0, 90) + [(x0, yb)]
    d_stem = [(x0, top), (x0, bottom)]
    x0, x1 = 512 + w / 2, 746 - w / 2                    # 2
    two = ([(512, yt)] + arc(x1 - r, yt + r, r, -90, 0) + arc(x1 - r, ym - r, r, 0, 90)
           + arc(x0 + r, ym + r, r, 270, 180) + [(x0, yb), (746, yb)])
    x0, x1 = 758 + w / 2, 1002 - w / 2                   # S
    s = ([(x1 + w / 2, yt)] + arc(x0 + r, yt + r, r, 270, 180) + arc(x0 + r, ym - r, r, 180, 90)
         + arc(x1 - r, ym + r, r, 270, 360) + arc(x1 - r, yb - r, r, 0, 90) + [(758, yb)])
    return [("line", d, w, BLACK), ("line", d_stem, w, BLACK), ("line", two, w, ORANGE), ("line", s, w, BLACK)]


class Flatten(BasePen):
    def __init__(self, glyphs):
        super().__init__(glyphs)
        self.contours = []

    def _moveTo(self, p):
        self.contours.append([p])

    def _lineTo(self, p):
        self.contours[-1].append(p)

    def _curveToOne(self, b, c, d):
        p = [self.contours[-1][-1], b, c, d]
        self.contours[-1] += [bezier(p, i / 12) for i in range(1, 13)]


def name(text, size, baseline):
    places = [Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Windows/Fonts", Path("C:/Windows/Fonts")]
    path = next((d / "Montserrat-SemiBold.ttf" for d in places if (d / "Montserrat-SemiBold.ttf").is_file()), None)
    if path is None:
        raise SystemExit("Montserrat-SemiBold.ttf is not installed")
    font = TTFont(path)
    glyphs, cmap = font.getGlyphSet(), font.getBestCmap()
    k = size / font["head"].unitsPerEm
    x = SIZE / 2 - sum(glyphs[cmap[ord(c)]].width for c in text) * k / 2
    items = []
    for c in text:
        glyph = glyphs[cmap[ord(c)]]
        pen = Flatten(glyphs)
        glyph.draw(pen)
        items.append(("fill", [[(x + px * k, baseline - py * k) for px, py in cont] for cont in pen.contours], BLACK))
        x += glyph.width * k
    return items


def svg(items):
    pts = lambda seq: " ".join(f"{x:.1f},{y:.1f}" for x, y in seq)
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{SIZE}" height="{SIZE}" viewBox="0 0 {SIZE} {SIZE}">',
           "<title>Dirt2 to STJ</title>", f'<rect width="{SIZE}" height="{SIZE}" fill="#ffffff"/>']
    for item in items:
        if item[0] == "line":
            _, p, w, colour = item
            cap = "round" if w <= 13 else "butt"
            out.append(f'<polyline points="{pts(p)}" fill="none" stroke="{colour}" stroke-width="{w}" '
                       f'stroke-linecap="{cap}" stroke-linejoin="round"/>')
        elif item[0] == "dot":
            _, (x, y), r, colour = item
            out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" fill="{colour}"/>')
        else:
            d = " ".join("M " + " L ".join(f"{x:.1f},{y:.1f}" for x, y in c) + " Z" for c in item[1])
            out.append(f'<path d="{d}" fill="{item[2]}"/>')
    return "\n".join(out + ["</svg>", ""])


def png(items):
    img = Image.new("RGB", (SIZE * SS, SIZE * SS), "white")
    draw = ImageDraw.Draw(img)
    big = lambda seq: [(x * SS, y * SS) for x, y in seq]
    disc = lambda p, r, colour: draw.ellipse([(p[0] - r) * SS, (p[1] - r) * SS, (p[0] + r) * SS, (p[1] + r) * SS], fill=colour)
    for item in items:
        if item[0] == "line":
            _, p, w, colour = item
            for a, b in zip(p, p[1:]):                   # one quad per segment, a disc at each inner joint
                d = math.hypot(b[0] - a[0], b[1] - a[1]) or 1.0
                nx, ny = -(b[1] - a[1]) / d * w / 2, (b[0] - a[0]) / d * w / 2
                draw.polygon(big([(a[0] + nx, a[1] + ny), (b[0] + nx, b[1] + ny), (b[0] - nx, b[1] - ny), (a[0] - nx, a[1] - ny)]),
                             fill=colour)
            for q in (p if w <= 13 else p[1:-1]):
                disc(q, w / 2, colour)
        elif item[0] == "dot":
            disc(item[1], item[2], item[3])
        else:
            mask = Image.new("1", img.size, 0)           # nonzero rule: glyph contours may overlap
            area = lambda c: sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(c, c[1:] + c[:1]))
            outer = area(max(item[1], key=lambda c: abs(area(c)))) > 0
            for hole in (False, True):
                for contour in item[1]:
                    if ((area(contour) > 0) != outer) == hole:
                        ImageDraw.Draw(mask).polygon(big(contour), fill=0 if hole else 1)
            img.paste(item[2], mask=mask)
    return img.resize((SIZE, SIZE), Image.LANCZOS)


def main():
    items = road() + letters() + name("dirt2-to-stj", 88, 915)
    (DOCS / "logo.svg").write_text(svg(items), encoding="utf-8")
    png(items).save(DOCS / "logo.png")
    print("wrote", DOCS / "logo.svg", "and", DOCS / "logo.png")


if __name__ == "__main__":
    main()
