"""Gane–Sarson DFD shapes on top of svgkit."""
from svgkit import SVG, INK, NAVY

PLANNED = "#b26a00"


class Box:
    def __init__(self, x, y, w, h):
        self.x, self.y, self.w, self.h = x, y, w, h

    def side(self, side, frac=0.5):
        if side == "top":
            return (self.x + self.w * frac, self.y)
        if side == "bottom":
            return (self.x + self.w * frac, self.y + self.h)
        if side == "left":
            return (self.x, self.y + self.h * frac)
        return (self.x + self.w, self.y + self.h * frac)

    @property
    def cx(self):
        return self.x + self.w / 2

    @property
    def cy(self):
        return self.y + self.h / 2


def process(s: SVG, x, y, w, h, pid, name, sub=None, fill="#eaf2fb"):
    """Gane–Sarson process: rounded rectangle, identifier strip on top."""
    s.rect(x, y, w, h, fill=fill, stroke=NAVY, sw=1.8, rx=14)
    s.path([(x, y + 28), (x + w, y + 28)], NAVY, 1.2)
    s.text(x + w / 2, y + 19, pid, size=13.5, weight="bold", color=NAVY)
    lines = name.split("\n")
    cy = y + 28 + (h - 28) / 2 - (8 if sub else 0)
    s.text(x + w / 2, cy + 5, name, size=14, weight="bold")
    if sub:
        s.text(x + w / 2, cy + 5 + len(lines) * 9 + 10, sub, size=10.5, style="italic", color="#52606d")
    return Box(x, y, w, h)


def store(s: SVG, x, y, w, h, sid, name, duplicate=False, fill="#fff8e6"):
    """Gane–Sarson data store: open-ended rectangle (open on the right), id box on the left."""
    s.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{fill}" stroke="none"/>')
    s.path([(x + w, y), (x, y), (x, y + h), (x + w, y + h)], INK, 1.6)
    idw = 44
    s.path([(x + idw, y), (x + idw, y + h)], INK, 1.3)
    if duplicate:
        s.path([(x + 7, y), (x + 7, y + h)], INK, 1.3)
    s.text(x + idw / 2 + (3 if duplicate else 0), y + h / 2 + 4.5, sid, size=12.5, weight="bold")
    s.text(x + idw + 10, y + h / 2 + 4.5, name, size=12.5, anchor="start")
    return Box(x, y, w, h)


def entity(s: SVG, x, y, w, h, name, sub=None, duplicate=False, fill="#eef1f4"):
    """Gane–Sarson external entity: rectangle with a heavier top-left edge."""
    s.rect(x, y, w, h, fill=fill, stroke=INK, sw=1.4)
    s.path([(x, y + h), (x, y), (x + w, y)], INK, 4.2)
    if duplicate:
        s.path([(x + w - 22, y + h), (x + w, y + h - 22)], INK, 1.3)
    if sub:
        s.text(x + w / 2, y + h / 2 - 3, name, size=14, weight="bold")
        s.text(x + w / 2, y + h / 2 + 14, sub, size=10.5, style="italic", color="#52606d")
    else:
        s.text(x + w / 2, y + h / 2 + 5, name, size=14, weight="bold")
    return Box(x, y, w, h)


def point_at(pts, t):
    """Point at fraction t (0..1) of the polyline length."""
    import math
    segs = [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
    lens = [math.dist(a, b) for a, b in segs]
    total = sum(lens) or 1.0
    target = t * total
    for (a, b), ln in zip(segs, lens):
        if target <= ln or (a, b) == segs[-1]:
            f = 0 if ln == 0 else min(1.0, target / ln)
            return (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)
        target -= ln
    return pts[-1]


def flow(s: SVG, pts, label=None, planned=False, t=0.5, dx=0, dy=0, size=11.5, color=INK, sw=1.5,
         anchor="middle", both=False, bg="#ffffff"):
    """A data flow: arrow along pts, label near fraction t of the path."""
    col = PLANNED if planned else color
    s.path(pts, col, sw, dash="7,4" if planned else None, end="arrow", start="arrow" if both else None)
    if label:
        x, y = point_at(pts, t)
        s.text(x + dx, y + dy + 4, label, size=size, color=col, anchor=anchor, bg=bg)
