"""Tiny SVG helper used by the hand-placed ASGP diagrams (use case, DFD).
All coordinates are in px; fonts are DejaVu Sans to match the document.
"""
from xml.sax.saxutils import escape

FONT = "DejaVu Sans, Verdana, sans-serif"
INK = "#1f2933"
NAVY = "#1f4e79"
GREY = "#52606d"


class SVG:
    def __init__(self, w, h, bg="#ffffff"):
        self.w, self.h, self.items, self.defs = w, h, [], []
        self.bg = bg
        self._markers = set()

    # ---- markers -------------------------------------------------------------------
    def marker(self, kind, color):
        mid = f"{kind}-{color.strip('#')}"
        if mid in self._markers:
            return mid
        self._markers.add(mid)
        if kind == "arrow":      # filled arrow head (data flow)
            body = f'<path d="M0,0 L10,4 L0,8 z" fill="{color}"/>'
            self.defs.append(f'<marker id="{mid}" markerWidth="10" markerHeight="8" refX="9.2" refY="4" orient="auto" markerUnits="userSpaceOnUse">{body}</marker>')
        elif kind == "open":     # open arrow head (dependency, include / extend)
            body = f'<path d="M0,0 L11,5 L0,10" fill="none" stroke="{color}" stroke-width="1.4"/>'
            self.defs.append(f'<marker id="{mid}" markerWidth="12" markerHeight="10" refX="10.5" refY="5" orient="auto" markerUnits="userSpaceOnUse">{body}</marker>')
        elif kind == "tri":      # hollow triangle (generalization)
            body = f'<path d="M0,0 L16,8 L0,16 z" fill="#ffffff" stroke="{color}" stroke-width="1.5"/>'
            self.defs.append(f'<marker id="{mid}" markerWidth="18" markerHeight="16" refX="16" refY="8" orient="auto" markerUnits="userSpaceOnUse">{body}</marker>')
        return mid

    # ---- primitives ----------------------------------------------------------------
    def add(self, s):
        self.items.append(s)

    def rect(self, x, y, w, h, fill="#ffffff", stroke=INK, sw=1.3, rx=0, dash=None, extra=""):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.add(f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{rx}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{d} {extra}/>')

    def ellipse(self, cx, cy, rx, ry, fill="#e8f0fa", stroke=NAVY, sw=1.4):
        self.add(f'<ellipse cx="{cx:.1f}" cy="{cy:.1f}" rx="{rx:.1f}" ry="{ry:.1f}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"/>')

    def path(self, pts, color=INK, sw=1.4, dash=None, end=None, start=None, fill="none"):
        d = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in pts)
        attrs = f'fill="{fill}" stroke="{color}" stroke-width="{sw}" stroke-linejoin="round"'
        if dash:
            attrs += f' stroke-dasharray="{dash}"'
        if end:
            attrs += f' marker-end="url(#{self.marker(end, color)})"'
        if start:
            attrs += f' marker-start="url(#{self.marker(start, color)})"'
        self.add(f'<path d="{d}" {attrs}/>')

    def text(self, x, y, s, size=12, weight="normal", style="normal", anchor="middle", color=INK, lh=1.25, bg=None, pad=2.5):
        lines = s.split("\n") if isinstance(s, str) else list(s)
        y0 = y - (len(lines) - 1) * size * lh / 2
        if bg:
            wmax = max(text_w(l, size, weight == "bold") for l in lines)
            hh = len(lines) * size * lh
            bx = x - wmax / 2 if anchor == "middle" else (x if anchor == "start" else x - wmax)
            self.add(f'<rect x="{bx - pad:.1f}" y="{y0 - size * 0.82 - pad:.1f}" width="{wmax + 2 * pad:.1f}" height="{hh + 2 * pad - size * 0.18:.1f}" fill="{bg}" opacity="0.93"/>')
        for i, line in enumerate(lines):
            self.add(f'<text x="{x:.1f}" y="{y0 + i * size * lh:.1f}" font-family="{FONT}" font-size="{size}" font-weight="{weight}" font-style="{style}" text-anchor="{anchor}" fill="{color}">{escape(line)}</text>')

    def actor(self, cx, top, color=INK, scale=1.0):
        s = scale
        r = 10 * s
        self.add(f'<circle cx="{cx}" cy="{top + r}" r="{r}" fill="#eef2f7" stroke="{color}" stroke-width="1.6"/>')
        self.path([(cx, top + 2 * r), (cx, top + 2 * r + 26 * s)], color, 1.6)
        self.path([(cx - 17 * s, top + 2 * r + 9 * s), (cx + 17 * s, top + 2 * r + 9 * s)], color, 1.6)
        self.path([(cx - 14 * s, top + 2 * r + 50 * s), (cx, top + 2 * r + 26 * s), (cx + 14 * s, top + 2 * r + 50 * s)], color, 1.6)
        return top + 2 * r + 50 * s

    def render(self):
        head = f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.w}" height="{self.h}" viewBox="0 0 {self.w} {self.h}">'
        defs = "<defs>" + "".join(self.defs) + "</defs>"
        bg = f'<rect width="{self.w}" height="{self.h}" fill="{self.bg}"/>'
        return "\n".join([head, defs, bg, *self.items, "</svg>"]) + "\n"

    def save(self, path):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(self.render())


def text_w(s, size, bold=False):
    """Rough DejaVu Sans advance width (good enough for label backgrounds)."""
    narrow = "iljtfr.,:;'|!()[] "
    wide = "mwMW@—"
    w = 0.0
    for ch in s:
        if ch in narrow:
            w += 0.36
        elif ch in wide:
            w += 0.93
        elif ch.isupper() or ch.isdigit():
            w += 0.68
        else:
            w += 0.60
    return w * size * (1.07 if bold else 1.0)


def ellipse_edge(cx, cy, rx, ry, tx, ty):
    """Point on the ellipse border on the ray from the centre toward (tx, ty)."""
    import math
    dx, dy = tx - cx, ty - cy
    if dx == 0 and dy == 0:
        return cx, cy
    t = 1.0 / math.sqrt((dx / rx) ** 2 + (dy / ry) ** 2)
    return cx + dx * t, cy + dy * t


def rect_edge(x, y, w, h, tx, ty):
    """Point on the rectangle border on the ray from its centre toward (tx, ty)."""
    cx, cy = x + w / 2, y + h / 2
    dx, dy = tx - cx, ty - cy
    if dx == 0 and dy == 0:
        return cx, cy
    sx = (w / 2) / abs(dx) if dx else 1e9
    sy = (h / 2) / abs(dy) if dy else 1e9
    t = min(sx, sy)
    return cx + dx * t, cy + dy * t
