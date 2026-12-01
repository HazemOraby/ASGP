"""Figure 1 — Use case diagram (hand-placed SVG). Run: python fig01_use_case.py <out.svg>"""
import sys
from svgkit import SVG, ellipse_edge, INK

GREEN, BLUE, RED, GREY = "#2e7d32", "#1565c0", "#c62828", "#5f6b7a"
W, H = 1800, 980
s = SVG(W, H)

# ---- system boundary --------------------------------------------------------------
BX, BY, BW, BH = 300, 26, 850, 880
s.rect(BX, BY, BW, BH, fill="#fafbfc", stroke="#607d8b", sw=1.6, rx=8)
s.text(BX + BW / 2, BY + 22, "«system» ASGP — Agent Security Governance Platform", size=14, weight="bold")

# ---- use cases ----------------------------------------------------------------------
UC = {
    "UC-01": (712, 172, 128, 22, "UC-01: Manage Authentication"),
    "UC-02": (712, 88, 98, 22, "UC-02: Manage Intent"),
    "UC-03": (712, 334, 105, 22, "UC-03: Manage Sessions"),
    "UC-04": (738, 772, 95, 22, "UC-04: Manage Tools"),
    "UC-05": (985, 803, 95, 28, "UC-05: Manage Agent\nIdentities"),
    "UC-06": (500, 676, 106, 22, "UC-06: Manage Policies"),
    "UC-07": (958, 534, 112, 22, "UC-07: Verify Tool Call"),
    "UC-08": (835, 260, 102, 28, "UC-08: Request & Wait\nfor Approval"),
    "UC-09": (466, 268, 110, 28, "UC-09: Review & Resolve\nApproval"),
    "UC-10": (1020, 374, 113, 28, "UC-10: Scan / Quarantine\nUntrusted Content"),
    "UC-11": (466, 516, 98, 28, "UC-11: View & Verify\nAudit Chain"),
    "UC-12": (466, 410, 113, 28, "UC-12: Monitor Sessions,\nRisk & Findings"),
    "UC-13": (466, 830, 88, 28, "UC-13: Run & View\nEvaluation"),
}

def uc_pt(uid, tx, ty):
    cx, cy, rx, ry, _ = UC[uid]
    return ellipse_edge(cx, cy, rx, ry, tx, ty)

# ---- actors -------------------------------------------------------------------------
USER = (118, 355)      # hand point (line anchor)
ADMIN = (118, 772)

def assoc(p_from, uid, color, via=None):
    _cx, _cy = UC[uid][0], UC[uid][1]
    pts = [p_from] + (via or [])
    last = pts[-1]
    pts.append(uc_pt(uid, *last))
    s.path(pts, color, 1.5)

# associations are drawn first so the ellipses sit on top of them
USER_ANCHOR = (150, 356)
for uid in ("UC-02", "UC-01", "UC-09", "UC-03", "UC-12", "UC-11", "UC-06"):
    assoc(USER_ANCHOR, uid, GREEN)
ADMIN_ANCHOR = (150, 772)
for uid in ("UC-06", "UC-04", "UC-13"):
    assoc(ADMIN_ANCHOR, uid, BLUE)
# admin -> UC-05 routed under the boundary, as in v3
s.path([ADMIN_ANCHOR, (270, 932), (985, 932), (985, 831)], BLUE, 1.5)

# external systems (right side)
AG = (1230, 150, 200, 86)     # AI Agent {abstract}
LLM = (1230, 492, 250, 70)    # Local LLM
PT = (1230, 606, 200, 78)     # Protected Tool {abstract}
for uid in ("UC-02", "UC-01", "UC-08", "UC-10", "UC-07"):
    tx, ty = AG[0], AG[1] + {"UC-02": 14, "UC-01": 30, "UC-08": 48, "UC-10": 64, "UC-07": 80}[uid]
    s.path([(tx, ty), uc_pt(uid, tx, ty)], RED, 1.5)
# Local LLM: judge in UC-07, drafter in UC-02
s.path([(LLM[0], LLM[1] + 40), uc_pt("UC-07", LLM[0], LLM[1] + 40)], GREY, 1.5)
s.path([(LLM[0] + LLM[2], LLM[1] + 22), (1530, LLM[1] + 22), (1530, 68), (905, 68), uc_pt("UC-02", 905, 68)], GREY, 1.5)
# Protected Tool: UC-07
s.path([(PT[0], PT[1] + 34), uc_pt("UC-07", PT[0], PT[1] + 34)], GREY, 1.5)

# ---- include / extend ----------------------------------------------------------------
def dep(a, b, label, lx=None, ly=None, bend=None):
    ax, ay = UC[a][0], UC[a][1]
    bx, by = UC[b][0], UC[b][1]
    if bend:
        p1 = uc_pt(a, *bend); p2 = uc_pt(b, *bend)
        pts = [p1, bend, p2]
    else:
        pts = [uc_pt(a, bx, by), uc_pt(b, ax, ay)]
    s.path(pts, "#37474f", 1.3, dash="6,4", end="open")
    mx = lx if lx is not None else (pts[0][0] + pts[-1][0]) / 2
    my = ly if ly is not None else (pts[0][1] + pts[-1][1]) / 2
    s.text(mx, my, label, size=10.5, color="#263238", bg="#fafbfc")

dep("UC-02", "UC-03", "«include»", lx=712, ly=236)
dep("UC-07", "UC-03", "«include»", lx=790, ly=430)
dep("UC-07", "UC-04", "«include»", lx=876, ly=660)
dep("UC-07", "UC-06", "«include»", lx=716, ly=598)
dep("UC-08", "UC-09", "«include»", lx=650, ly=252)
dep("UC-12", "UC-11", "«include»", lx=506, ly=464)
dep("UC-13", "UC-07", "«include»", lx=640, ly=716)
dep("UC-08", "UC-07", "«extend»\n[decision = ESCALATE]", lx=930, ly=318)
dep("UC-10", "UC-07", "«extend»\n[result scanning on]", lx=1052, ly=442)
dep("UC-05", "UC-07", "«extend»\n[tool requires\nsigned requests]", lx=1034, ly=676)

# ---- ellipses on top -------------------------------------------------------------------
for uid, (cx, cy, rx, ry, label) in UC.items():
    s.ellipse(cx, cy, rx, ry)
    s.text(cx, cy + 4, label, size=11.5)

# ---- actor figures ----------------------------------------------------------------------
s.actor(118, 308)
s.text(118, 392, "User / Approver", size=13, weight="bold")
s.text(118, 408, "session owner", size=11, style="italic")
s.text(118, 423, "role: user", size=11)
s.actor(118, 722)
s.text(118, 806, "Administrator", size=13, weight="bold")
s.text(118, 822, "role: admin", size=11)
# generalization Administrator -> User (hollow triangle at the User end)
s.path([(118, 716), (118, 434)], INK, 1.5, end="tri")
s.text(160, 580, "generalization\n(inherits every\nUser use case)", size=10, style="italic", color="#455a64", anchor="start")

# ---- external systems ----------------------------------------------------------------------
def sysbox(x, y, w, h, stereo, name, lines, abstract=False):
    s.rect(x, y, w, h, fill="#eef2f6", stroke="#37474f", sw=1.5, rx=5)
    s.text(x + w / 2, y + 16, stereo, size=10.5, style="italic")
    s.text(x + w / 2, y + 33, name, size=13, weight="bold", style="italic" if abstract else "normal")
    for i, line in enumerate(lines):
        s.text(x + w / 2, y + 49 + i * 14, line, size=10.5)

sysbox(*AG, "«system»", "AI Agent", ["{abstract}", "role: agent"], abstract=True)
sysbox(*LLM, "«system»", "Local LLM", ["Ollama, optional · judge and scope drafter"])
sysbox(*PT, "«system»", "Protected Tool", ["{abstract}"], abstract=True)

def child(x, y, w, h, name, lines, parent, py):
    s.rect(x, y, w, h, fill="#ffffff", stroke="#37474f", sw=1.3, rx=5)
    s.text(x + w / 2, y + 15, "«system»", size=9.5, style="italic")
    s.text(x + w / 2, y + 30, name, size=11.5, weight="bold")
    for i, line in enumerate(lines):
        s.text(x + w / 2, y + 44 + i * 12.5, line, size=9.5)
    # generalization child -> parent
    px = parent[0] + parent[2]
    s.path([(x, y + h / 2), (x - 22, y + h / 2), (x - 22, py), (px, py)], INK, 1.3, end="tri")

CX = 1560
child(CX, 96, 225, 76, "Framework agent", ["LangChain / LangGraph, raw API loop,", "Claude Agent SDK · via the SDK adapters"], AG, AG[1] + 30)
child(CX, 196, 225, 76, "MCP client app", ["e.g. Claude Desktop or Cursor", "via the MCP gateway"], AG, AG[1] + 62)
child(CX, 574, 225, 62, "Local function tool", ["in-process tool run by the SDK adapter"], PT, PT[1] + 26)
child(CX, 656, 225, 62, "Upstream MCP server", ["launched by the MCP gateway"], PT, PT[1] + 56)

# ---- legend ----------------------------------------------------------------------------------
LX, LY, LW, LH = 1230, 738, 555, 202
s.rect(LX, LY, LW, LH, fill="#ffffff", stroke="#b0bec5", sw=1.2, rx=5)
s.text(LX + 14, LY + 22, "Legend", size=12, weight="bold", anchor="start")
rows = [(GREEN, None, "User / Approver"), (BLUE, None, "Administrator (admin-only use cases)"),
        (RED, None, "AI Agent (system)"), (GREY, None, "External systems (Local LLM, Protected Tool)")]
for i, (color, _, label) in enumerate(rows):
    yy = LY + 46 + i * 21
    s.path([(LX + 14, yy), (LX + 60, yy)], color, 1.8)
    s.text(LX + 72, yy + 4, label, size=11, anchor="start")
yy = LY + 46 + 4 * 21 + 4
s.path([(LX + 14, yy), (LX + 60, yy)], "#37474f", 1.3, dash="6,4", end="open")
s.text(LX + 72, yy + 4, "«include» / «extend» (arrow points to the included / extended use case)", size=11, anchor="start")
yy += 22
s.path([(LX + 14, yy), (LX + 60, yy)], INK, 1.3, end="tri")
s.text(LX + 72, yy + 4, "generalization (child inherits from parent)", size=11, anchor="start")
s.text(LX + 14, yy + 24, "The Administrator inherits every User use case but, like every user, sees only", size=10.5, anchor="start", color="#455a64")
s.text(LX + 14, yy + 38, "the sessions they own (owner-only access).", size=10.5, anchor="start", color="#455a64")

s.save(sys.argv[1])
