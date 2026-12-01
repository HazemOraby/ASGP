"""Checks on the built v4 PDF. Usage: python check_pdf.py <pdf>"""
import re
import sys
from pypdf import PdfReader
import pdfplumber

path = sys.argv[1]
r = PdfReader(path)
plumb = pdfplumber.open(path)
texts = [p.extract_text() or "" for p in plumb.pages]
n = len(texts)
print("pages:", n)

# 1. blank / near-blank pages (text and vector content)
for i, p in enumerate(plumb.pages):
    body = "\n".join(l for l in texts[i].split("\n") if not l.startswith(("ASGP — Software Analysis", "Page ")))
    if len(body.strip()) < 40 and len(p.curves) + len(p.rects) + len(p.lines) < 20:
        print("  BLANK-ish page", i + 1)

# 2. bookmarks vs. printed TOC page numbers
def flat(outline, out):
    for o in outline:
        if isinstance(o, list): flat(o, out)
        else: out.append((o.title, r.get_destination_page_number(o) + 1))
    return out
marks = flat(r.outline, [])
toc_text = "\n".join(texts[1:4])
bad = 0
for title, pg in marks:
    m = re.search(re.escape(title) + r"[ .]*?(\d+)\s*$", toc_text, re.M)
    if m and int(m.group(1)) != pg:
        bad += 1; print("  TOC mismatch:", title, "toc", m.group(1), "bookmark", pg)
    hdr = [l for l in texts[pg - 1].split("\n") if title[:30] in l]
    if not hdr:
        bad += 1; print("  heading not on its bookmark page:", title, pg)
print("bookmarks:", len(marks), "toc/bookmark mismatches:", bad)
# page footer numbers
badnum = [i + 1 for i in range(1, n) if f"Page {i + 1}" not in texts[i]]
print("pages whose footer number is wrong or missing:", badnum)
# figure list numbers
figs = re.findall(r"^Figure (\d+) — (.+?)[ .]*?(\d+)$", toc_text, re.M)
cap_pages = {}
for i, t in enumerate(texts[4:], 5):
    for m in re.finditer(r"^Figure (\d+) — ", t, re.M):
        cap_pages.setdefault(int(m.group(1)), i)
missing = [k for k in range(1, 35) if k not in cap_pages]
print("figure captions found:", len(cap_pages), "missing:", missing)

# 3. leftovers
full = "\n".join(texts[4:])
def find(label, pattern, flags=0):
    hits = []
    for i, t in enumerate(texts, 1):
        for m in re.finditer(pattern, t, flags):
            ctx = t[max(0, m.start() - 40): m.end() + 40].replace("\n", " ")
            hits.append((i, ctx))
    print(f"{label}: {len(hits)}")
    for h in hits[:12]: print("    p%d: …%s…" % h)
find("'AI Provider'", r"AI Provider")
find("old flat FR ids FR-0x", r"FR-0\d")
find("FR-15 … FR-44 (no dot)", r"FR-(1[5-9]|[2-4]\d)(?![\d.])")
find("FR-10 … FR-14 without .m (check by hand)", r"FR-1[0-4](?![\d.])")
find("UC-08 next to I.2", r"UC-08[^\n]{0,80}I\.2|I\.2[^\n]{0,60}UC-08")
find("'subsystem'", r"[Ss]ubsystem")
find("v3 markers", r"version 3\b|\(v3\)|Version 2\b|What changed")
find("impl. / old status words", r"\bimpl\.")
find("'first'", r"\bthe first\b|\bfirst open", re.I)
find("gateway unavailable wording", r"Gateway (error|down)")
