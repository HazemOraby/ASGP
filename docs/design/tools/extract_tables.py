"""Extract tables (with bold/italic/mono runs) and loose paragraphs from a ReportLab-built PDF.
Usage: python extract_tables.py <pdf> <out.json>
Output: [{page, tables:[{bbox, rows:[[markup,...]]}], paragraphs:[{top, size, font, text}]}]
"""
import json
import re
import sys
import pdfplumber

LIST_START = re.compile(r"^(\d+\.\s|•\s?)")

def style_of(fontname):
    fn = fontname.split("+")[-1]
    if "Mono" in fn: return "m"
    if "Bold" in fn: return "b"
    if "Oblique" in fn or "Italic" in fn: return "i"
    return ""

def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def lines_from_chars(chars):
    chars = sorted(chars, key=lambda c: (round(c["top"], 0), c["x0"]))
    lines, cur, top = [], [], None
    for c in chars:
        if top is None or abs(c["top"] - top) > 2.5:
            if cur: lines.append(cur)
            cur, top = [], c["top"]
        cur.append(c)
    if cur: lines.append(cur)
    return [sorted(l, key=lambda c: c["x0"]) for l in lines]

def markup_line(line):
    out, cur_style, buf, prev = [], None, "", None
    def flush():
        nonlocal buf
        if not buf: return
        t = esc(buf)
        if cur_style == "b": t = f"<b>{t}</b>"
        elif cur_style == "i": t = f"<i>{t}</i>"
        elif cur_style == "m": t = f"<font face='Mono'>{t}</font>"
        out.append(t); buf = ""
    for c in line:
        st = style_of(c["fontname"])
        gap = (c["x0"] - prev["x1"]) if prev is not None else 0
        ch = c["text"]
        if prev is not None and gap > c["size"] * 0.18 and not buf.endswith(" ") and ch != " ":
            # word gap without explicit space char
            if st != cur_style: flush(); out.append(" ")
            else: buf += " "
        if st != cur_style:
            flush(); cur_style = st
        buf += ch
        prev = c
    flush()
    s = "".join(out)
    s = re.sub(r"</b>(\s*)<b>", r"\1", s)
    s = re.sub(r"</i>(\s*)<i>", r"\1", s)
    return re.sub(r"\s+", " ", s).strip()

def plain(s):
    return re.sub(r"<[^>]+>", "", s)

def cell_markup(chars):
    lines = [markup_line(l) for l in lines_from_chars(chars)]
    lines = [l for l in lines if l]
    out = ""
    for l in lines:
        if not out: out = l
        elif LIST_START.match(plain(l)): out += "<br/>" + l
        else: out += " " + l
    out = re.sub(r"</b>(\s*)<b>", r"\1", out)
    return out

def main(pdf_path, out_path):
    result = []
    with pdfplumber.open(pdf_path) as pdf:
        for pno, page in enumerate(pdf.pages, 1):
            entry = {"page": pno, "tables": [], "paragraphs": []}
            tables = page.find_tables()
            boxes = []
            for t in tables:
                rows = []
                for row in t.rows:
                    cells = []
                    for cell in row.cells:
                        if cell is None:
                            cells.append(None); continue
                        x0, top, x1, bottom = cell
                        chars = [c for c in page.chars if c["x0"] >= x0 - 0.5 and c["x1"] <= x1 + 0.5 and c["top"] >= top - 0.5 and c["bottom"] <= bottom + 0.5]
                        cells.append(cell_markup(chars))
                    rows.append(cells)
                entry["tables"].append({"bbox": [round(v, 1) for v in t.bbox], "rows": rows})
                boxes.append(t.bbox)
            def in_table(c):
                return any(c["x0"] >= b[0] - 1 and c["x1"] <= b[2] + 1 and c["top"] >= b[1] - 1 and c["bottom"] <= b[3] + 1 for b in boxes)
            loose = [c for c in page.chars if not in_table(c)]
            for line in lines_from_chars(loose):
                txt = markup_line(line)
                if txt:
                    entry["paragraphs"].append({"top": round(line[0]["top"], 1), "x0": round(line[0]["x0"], 1), "size": round(line[0]["size"], 1), "font": line[0]["fontname"].split("+")[-1], "text": txt})
            result.append(entry)
    json.dump(result, open(out_path, "w"), indent=1, ensure_ascii=False)
    print("pages", len(result), "tables", sum(len(e["tables"]) for e in result))

if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
