"""Figures 5–7 — data flow diagrams (Gane–Sarson), hand-placed SVG.

One flow list drives the context diagram (Level 0) and Level 1, so the two levels balance by
construction; `check_balance()` asserts it. Run: python fig05_dfd.py <out_dir>
Writes fig05_dfd_level0.svg, fig06_dfd_level1_flows.svg, fig07_dfd_level1_stores.svg, dfd_flows.json
"""
import json
import sys
from pathlib import Path

from dfdkit import entity, flow, process, store
from svgkit import SVG, INK

# ------------------------------------------------------------------------------------------------
# Model
# ------------------------------------------------------------------------------------------------
ENTITIES = {
    "USER": "User / Approver",
    "ADMIN": "Administrator",
    "AGENT": "AI Agent",
    "LLM": "Local LLM",
    "TOOL": "Protected Tool",
}
PROCESSES = {
    "1.1": "Agent Integration\n(ToolGuard)",
    "1.3": "Authentication\n& Roles",
    "1.5": "Intent & Session\nManager",
    "1.6": "Approval\nManager",
    "1.7": "Verification\nPipeline",
    "1.8": "Content\nScanner",
    "1.9": "Registry &\nPolicies",
    "1.10": "Audit &\nMonitoring",
}
STORES = {
    "D1": "sessions, intent_anchors",
    "D2": "intent_drafts",
    "D3": "tools",
    "D4": "agents",
    "D5": "policies",
    "D6": "request_nonces",
    "D7": "actions, decisions",
    "D8": "approvals",
    "D9": "security_findings, risk_changes",
    "D10": "audit_events, audit_heads",
}

# (flow id, source, destination, [flow names], planned, content for the flow table)
EXTERNAL = [
    ("X1", "USER", "1.3", ["API key"], False, "X-ASGP-Key or Authorization: Bearer (user or admin key)"),
    ("X2", "USER", "1.5", ["intent request", "confirmation / edits", "session request"], False,
     "Intent text and candidate tools; confirm, edit or reject a draft; create a session directly, update the intent, re-issue the token, revoke"),
    ("X3", "1.5", "USER", ["draft scope", "intent token", "session details"], False,
     "Allowed / forbidden / approval-required tools with reasons; the Ed25519 intent token; session status, risk and anchor version"),
    ("X4", "1.6", "USER", ["approval request"], False, "Pending approvals: tool, reasons, expiry"),
    ("X5", "USER", "1.6", ["approval decision"], False, "approved | rejected for one approval"),
    ("X6", "1.10", "USER", ["audit / risk / findings views"], False,
     "Audit events and chain verification result, risk history, findings, aggregate pipeline metrics"),
    ("X7", "USER", "1.9", ["own policies"], False, "Per-user deny rules and pre-approvals"),
    ("X8", "1.9", "USER", ["registry listing"], False, "Registered tools, policies, an agent identity (tools are also listed to agents)"),
    ("X9", "ADMIN", "1.3", ["key configuration"], False, "ASGP_API_KEYS: role:name:key entries (configuration, not an API call)"),
    ("X10", "ADMIN", "1.9", ["tool registrations", "agent identities", "policies (global)"], False,
     "Tool definitions (sensitivity, category, boundary parameters), agent public keys, global deny policies"),
    ("X11", "ADMIN", "1.10", ["evaluation run"], False, "python -m demo.evaluate (95 labelled cases, full and policy-only)"),
    ("X12", "1.10", "ADMIN", ["evaluation report"], False, "results.json, results.csv, REPORT.md; Research view"),
    ("X13", "AGENT", "1.3", ["API key"], False, "X-ASGP-Key (agent key), sent with every agent request"),
    ("X14", "AGENT", "1.5", ["intent request"], False, "Intent text, candidate tools, paths, destinations"),
    ("X15", "1.5", "AGENT", ["draft scope"], False, "The pending draft (summary for the human)"),
    ("X16", "AGENT", "1.1", ["proposed tool call + token", "untrusted content"], False,
     "Tool name, arguments, call id and the intent token; fetched text or tool output to scan"),
    ("X17", "1.1", "AGENT", ["verdict + reasons", "tool result", "approval status", "scan result"], False,
     "ALLOW / BLOCK / ESCALATE with reason codes (“Blocked by ASGP: …”); the tool output; pending / approved / rejected; clean text or quarantine notice"),
    ("X18", "1.1", "TOOL", ["allowed tool call"], False, "The unchanged call, only after ALLOW or an approved and consumed ESCALATE"),
    ("X19", "TOOL", "1.1", ["tool result"], False, "Tool output (untrusted)"),
    ("X20", "1.7", "LLM", ["judge request"], False, "Signed scope, tool metadata, arguments, prior call names and arguments; never untrusted content"),
    ("X21", "LLM", "1.7", ["JSON verdict"], False, "{verdict: allow | block | escalate, reason}"),
    ("X22", "1.5", "LLM", ["drafter request"], False, "The user's request and the tool registry"),
    ("X23", "LLM", "1.5", ["JSON draft"], False, "{tools: [...]} — the tool names the task needs"),
]
INTERNAL = [
    ("P1", "1.1", "1.7", ["proposed tool call + token"], False, "ActionRequest sent unchanged to POST /actions/verify"),
    ("P2", "1.7", "1.1", ["verdict + reasons"], False, "ActionVerification: outcome, reason codes, approval id, decided_by"),
    ("P3", "1.1", "1.6", ["approval consume"], False, "approval id + action id (POST /approvals/{id}/consume)"),
    ("P4", "1.6", "1.1", ["approval status"], False, "pending | approved | rejected | expired | consumed"),
    ("P5", "1.1", "1.8", ["untrusted content"], False, "Text to scan (POST /content/ingress)"),
    ("P6", "1.8", "1.1", ["scan result"], False, "clean + safe content, or quarantined + findings"),
    ("P7", "1.7", "1.8", ["call arguments"], False, "String values of the proposed call's arguments"),
    ("P8", "1.8", "1.7", ["injection findings"], False, "Prompt-injection findings with risk deltas"),
    ("P9", "1.7", "1.5", ["intent token"], False, "The token sent with the call, plus the session"),
    ("P10", "1.5", "1.7", ["token check"], False, "INTENT_TOKEN_VALID or an INTENT_TOKEN_* failure code"),
    ("P11", "1.10", "1.7", ["labelled cases"], False, "Evaluation scenarios as proposed tool calls"),
    ("P12", "1.7", "1.10", ["verdicts"], False, "Decisions for the labelled cases"),
    ("P13", "1.3", "1.5 1.6 1.7 1.8 1.9 1.10", ["principal + role"], False,
     "Authenticated caller name and role (one flow, forked to every server process)"),
]
STORE_FLOWS = [
    ("S1", "1.5", "D1", ["session, anchor version"], False, "New session and anchor v1; later anchor versions; revoke"),
    ("S1b", "1.5", "D1", ["owner"], False, "sessions.owner — the creating / confirming user"),
    ("S2", "D1", "1.5", ["session"], False, "Session with its latest anchor"),
    ("S3", "1.5", "D2", ["draft"], False, "New draft; confirmed / rejected / expired status; session link"),
    ("S4", "D2", "1.5", ["draft"], False, "Pending draft"),
    ("S5", "D3", "1.5", ["tool registry"], False, "Tool definitions for the scope drafter"),
    ("S6", "1.9", "D3", ["tool definition"], False, "Register or update a tool"),
    ("S6b", "1.9", "D3", ["preapprovable"], False, "tools.preapprovable flag (administrator only)"),
    ("S7", "D3", "1.9", ["tools"], False, "Tool list"),
    ("S8", "1.9", "D4", ["agent identity"], False, "Agent name, public key, status"),
    ("S9", "D4", "1.9", ["agent"], False, "Agent identity"),
    ("S10", "1.9", "D5", ["policy"], False, "Global deny policy"),
    ("S10b", "1.9", "D5", ["owner, expires_at, preapprove"], False, "Per-user deny rules and pre-approvals"),
    ("S11", "D5", "1.9", ["policies"], False, "Policy list"),
    ("S12", "D1", "1.7", ["session + scope"], False, "Status, risk score, allowed / forbidden tools, paths, destinations, anchor hash"),
    ("S13", "1.7", "D1", ["risk score, revoke"], False, "New session risk; revoke at the block limit"),
    ("S14", "D3", "1.7", ["tool"], False, "Sensitivity, category, boundary parameters, signature flag"),
    ("S15", "D4", "1.7", ["agent key"], False, "Public key and status for signed requests"),
    ("S16", "1.7", "D4", ["last sequence"], False, "Sequence number of the accepted signed request"),
    ("S17", "D5", "1.7", ["deny policies"], False, "Enabled deny policies"),
    ("S17b", "D5", "1.7", ["owner rules, pre-approvals"], False, "The session owner's deny rules and pre-approvals"),
    ("S18", "1.7", "D6", ["nonce claim"], False, "agent id + nonce (unique)"),
    ("S19", "D6", "1.7", ["replay check"], False, "Duplicate nonce → REPLAY_DETECTED"),
    ("S20", "1.7", "D7", ["action, decision"], False, "Redacted action and its decision"),
    ("S21", "D7", "1.7", ["recent activity"], False, "Recent calls and outcomes; block count"),
    ("S22", "1.7", "D8", ["pending approval"], False, "Created on ESCALATE, bound to the action digest, with expiry"),
    ("S23", "1.7", "D9", ["findings, risk change"], False, "Security findings and the risk change of this decision"),
    ("S24", "1.7", "D10", ["audit event, chain head"], False, "Hash-chained event and the new head"),
    ("S25", "1.6", "D8", ["resolution, consumed"], False, "approved / rejected, resolved_by; consumed; expired"),
    ("S26", "D8", "1.6", ["approval"], False, "Approval record"),
    ("S27", "D7", "1.10", ["decisions, timings"], False, "Outcomes and stage timings for pipeline metrics"),
    ("S28", "D9", "1.10", ["findings, risk history"], False, "Per-session findings and risk changes"),
    ("S29", "D10", "1.10", ["events, chain head"], False, "Events to list and verify"),
    ("S30", "D1", "1.8", ["session exists"], False, "Content ingress refuses unknown sessions (404)"),
    ("S31", "D1", "1.6", ["session owner"], False, "Owner check for approvals"),
    ("S32", "D1", "1.10", ["session owner"], False, "Owner check for audit, risk and findings"),
]


def check_balance():
    """Every Level 0 flow must appear on Level 1 with the same name, and the reverse."""
    level1 = {(src if src in ENTITIES else None, dst if dst in ENTITIES else None, name)
              for _, src, dst, names, _, _ in EXTERNAL for name in names}
    level0 = {(e, None, n) for (e, _, n) in LEVEL0_PAIRS if _ == "in"} | {(None, e, n) for (e, _, n) in LEVEL0_PAIRS if _ == "out"}
    assert level0 == level1, (level0 ^ level1)
    # DFD rules
    for fid, src, dst, *_ in EXTERNAL + INTERNAL + STORE_FLOWS:
        ends = [src] + dst.split()
        kinds = {("E" if e in ENTITIES else "S" if e in STORES else "P") for e in ends}
        assert "P" in kinds, f"{fid}: a flow must start or end at a process"
    ins = {p: 0 for p in PROCESSES}
    outs = {p: 0 for p in PROCESSES}
    for _, src, dst, *_ in EXTERNAL + INTERNAL + STORE_FLOWS:
        if src in PROCESSES:
            outs[src] += 1
        for d in dst.split():
            if d in PROCESSES:
                ins[d] += 1
    assert all(ins.values()) and all(outs.values()), (ins, outs)
    sin = {d: 0 for d in STORES}
    sout = {d: 0 for d in STORES}
    for _, src, dst, *_ in STORE_FLOWS:
        if src in STORES:
            sout[src] += 1
        if dst in STORES:
            sin[dst] += 1
    assert all(sin.values()) and all(sout.values()), (sin, sout)


# Level 0 flows are derived from EXTERNAL: (entity, direction seen from ASGP, name)
LEVEL0_PAIRS = sorted({(src if src in ENTITIES else dst, "in" if src in ENTITIES else "out", name)
                       for _, src, dst, names, _, _ in EXTERNAL for name in names})


def legend(s, x, y, level1=False, stores=False):
    w, h = 372, 222 + (22 if level1 else 0)
    s.rect(x, y, w, h, fill="#ffffff", stroke="#b0bec5", sw=1.2, rx=5)
    s.text(x + 14, y + 22, "Notation (Gane–Sarson)", size=12.5, weight="bold", anchor="start")
    yy = y + 38
    process(s, x + 14, yy, 74, 46, "n", "", fill="#eaf2fb")
    s.text(x + 104, yy + 20, "Process: transforms data", size=11.5, anchor="start")
    s.text(x + 104, yy + 35, "(numbered after Level 1)", size=10.5, anchor="start", color="#52606d")
    yy += 58
    store(s, x + 14, yy, 74, 26, "Dn", "")
    s.text(x + 104, yy + 17, "Data store (database tables)", size=11.5, anchor="start")
    yy += 38
    entity(s, x + 14, yy, 74, 28, "")
    s.text(x + 104, yy + 18, "External entity", size=11.5, anchor="start")
    yy += 46
    flow(s, [(x + 14, yy), (x + 88, yy)])
    s.text(x + 104, yy + 4, "Data flow (named)", size=11.5, anchor="start")
    if level1:
        yy += 22
        s.path([(x + 20, yy + 6), (x + 42, yy - 10)], INK, 1.3)
        s.text(x + 104, yy + 4, "Corner / bar mark: duplicate symbol", size=11.5, anchor="start")


# ------------------------------------------------------------------------------------------------
# Level 0 — context diagram
# ------------------------------------------------------------------------------------------------
def level0(path):
    s = SVG(1760, 1010)
    process(s, 690, 300, 380, 400, "0", "ASGP", sub="Agent Security Governance Platform")
    user = entity(s, 560, 30, 250, 76, "User / Approver", "session owner")
    admin = entity(s, 1180, 30, 250, 76, "Administrator", "inherits every User flow")
    agent = entity(s, 40, 400, 230, 76, "AI Agent", "framework agent or MCP client app")
    tool = entity(s, 40, 820, 230, 76, "Protected Tool", "local function or upstream MCP server")
    llm = entity(s, 1480, 470, 240, 76, "Local LLM", "Ollama, optional")

    def names(entity_key, direction):
        want = [n for (e, d, n) in LEVEL0_PAIRS if e == entity_key and d == direction]
        own_arrow = {"own policies"}          # drawn on its own arrow below
        chosen = [n for n in want if n not in own_arrow]
        order = [n for _, src, dst, ns, _, _ in EXTERNAL for n in ns]
        return sorted(set(chosen), key=order.index)

    def lab(items, per_line=1):
        return "\n".join(items)

    # User / Approver (top-left of the process)
    flow(s, [user.side("bottom", 0.22), (615, 250), (760, 250), (760, 300)], lab(names("USER", "in")), t=0.36, dx=-92, dy=22, anchor="middle")
    flow(s, [user.side("bottom", 0.50), (685, 200), (840, 200), (840, 300)], lab(["own policies"]), t=0.55, dx=6, dy=-14)
    flow(s, [(930, 300), (930, 150), (780, 150), user.side("bottom", 0.88)][::1], None)
    s.text(1030, 196, lab(names("USER", "out")), size=11.5, anchor="middle", bg="#ffffff")
    # Administrator
    flow(s, [admin.side("bottom", 0.35), (1267, 250), (1010, 250), (1010, 300)], lab(names("ADMIN", "in")), t=0.33, dx=0, dy=44)
    flow(s, [(1070, 360), (1380, 360), admin.side("bottom", 0.8)], lab(names("ADMIN", "out")), t=0.72, dx=76, dy=0)
    # AI Agent
    flow(s, [agent.side("right", 0.3), (690, 423)], lab(names("AGENT", "in")), t=0.5, dy=-36)
    flow(s, [(690, 500), (480, 500), (480, 453), agent.side("right", 0.7)], lab(names("AGENT", "out")), t=0.22, dy=48)
    # Protected Tool
    flow(s, [(760, 700), (760, 843), tool.side("right", 0.3)], lab(names("TOOL", "out")), t=0.7, dy=-13)
    flow(s, [tool.side("right", 0.75), (840, 877), (840, 700)], lab(names("TOOL", "in")), t=0.35, dy=15)
    # Local LLM
    flow(s, [(1070, 493), llm.side("left", 0.3)], lab(names("LLM", "out")), t=0.5, dy=-24)
    flow(s, [llm.side("left", 0.75), (1070, 527)], lab(names("LLM", "in")), t=0.5, dy=24)
    legend(s, 1376, 760)
    s.text(40, 985, "Level 0 has no data stores. The Administrator also sends and receives every User flow (generalization); only the admin-only flows are drawn.",
           size=11.5, anchor="start", color="#52606d")
    s.save(path)


# ------------------------------------------------------------------------------------------------
# Level 1 (a) — processes, external entities and process-to-process flows
# ------------------------------------------------------------------------------------------------
def level1_flows(path):
    s = SVG(2260, 1250)
    PW, PH = 230, 112
    FS = 12.5
    G = "#78909c"
    top = lambda b: b.y
    bot = lambda b: b.y + b.h
    lft = lambda b: b.x
    rgt = lambda b: b.x + b.w

    # ---- "principal + role" rail first, so the named flows are drawn over it ------------------
    RAIL = 372
    s.path([(560, 196), (580, 196), (580, RAIL), (1690, RAIL)], G, 1.4)
    for x in (850, 1180, 1340, 1690):
        flow(s, [(x, RAIL), (x, 440)], color=G, sw=1.4)
    s.path([(1265, RAIL), (1265, 1125)], G, 1.4)
    flow(s, [(1265, 866), (1210, 866)], color=G, sw=1.4)
    flow(s, [(1265, 1125), (870, 1125)], color=G, sw=1.4)
    s.text(1500, RAIL - 9, "principal + role  (from 1.3 to every server process)", size=FS, color=G, bg="#ffffff")

    # ---- symbols --------------------------------------------------------------------------------
    entity(s, 900, 30, 210, 96, "User / Approver", "session owner")
    entity(s, 2040, 458, 190, 72, "Administrator")
    entity(s, 30, 330, 200, 72, "AI Agent")
    entity(s, 30, 1090, 200, 72, "Protected Tool")
    entity(s, 600, 150, 170, 62, "Local LLM", duplicate=True)
    entity(s, 1560, 780, 190, 62, "Local LLM", duplicate=True)

    p13 = process(s, 330, 140, PW, PH, "1.3", PROCESSES["1.3"])
    p15 = process(s, 640, 440, PW, PH, "1.5", PROCESSES["1.5"])
    p16 = process(s, 980, 440, PW, PH, "1.6", PROCESSES["1.6"])
    p110 = process(s, 1320, 440, PW, PH, "1.10", PROCESSES["1.10"])
    p19 = process(s, 1660, 440, PW, PH, "1.9", PROCESSES["1.9"])
    p17 = process(s, 980, 740, PW, 150, "1.7", PROCESSES["1.7"])
    p18 = process(s, 640, 1030, PW, PH, "1.8", PROCESSES["1.8"])
    p11 = process(s, 300, 840, PW, PH, "1.1", PROCESSES["1.1"])

    def f(pts, label=None, **kw):
        kw.setdefault("size", FS)
        flow(s, pts, label, **kw)

    # ---- external entities ↔ processes ----------------------------------------------------------
    f([(900, 70), (470, 70), (470, top(p13))], "API key", t=0.3, dy=-12)                                                   # X1
    f([(930, 126), (930, 255), (745, 255), (745, 440)], "intent request\nconfirmation / edits\nsession request", t=0.13, dx=-76)   # X2
    f([(800, 440), (800, 290), (975, 290), (975, 126)], "draft scope\nintent token\nsession details", t=0.5, dx=4, dy=34)        # X3
    f([(1035, 440), (1035, 126)], "approval\nrequest", t=0.7, dx=-40)                                                      # X4
    f([(1085, 126), (1085, 440)], "approval\ndecision", t=0.3, dx=42)                                                     # X5
    f([(1380, 440), (1380, 110), (1110, 110)], "audit / risk / findings views", t=0.74, dy=-11)                            # X6
    f([(1110, 50), (1795, 50), (1795, 440)], "own policies", t=0.3, dy=-11)                                                # X7
    f([(1745, 440), (1745, 80), (1110, 80)], "registry listing", t=0.72, dy=-11)                                           # X8
    f([(2190, 458), (2190, 14), (400, 14), (400, top(p13))], "key configuration", t=0.78, dy=13)                           # X9
    f([(2040, 496), (rgt(p19), 496)], "tool registrations\nagent identities\npolicies (global)", t=0.5, dy=-32)            # X10
    f([(2100, 530), (2100, 600), (1530, 600), (1530, bot(p110))], "evaluation run", t=0.45, dy=-11)                        # X11
    f([(1500, bot(p110)), (1500, 628), (2150, 628), (2150, 530)], "evaluation report", t=0.5, dy=13)                       # X12
    f([(130, 330), (130, 196), (lft(p13), 196)], "API key", t=0.7, dy=-12)                                                 # X13
    f([(230, 352), (520, 352), (520, 470), (lft(p15), 470)], "intent request", t=0.25, dy=-11)                             # X14
    f([(lft(p15), 496), (480, 496), (480, 382), (230, 382)], "draft scope", t=0.8, dy=13)                                  # X15
    f([(170, 402), (170, 880), (lft(p11), 880)], "proposed tool call + token\nuntrusted content", t=0.18, dx=92)           # X16
    f([(lft(p11), 920), (80, 920), (80, 402)], "verdict + reasons\ntool result\napproval status\nscan result", t=0.62, dx=4)   # X17
    f([(350, bot(p11)), (350, 1110), (230, 1110)], "allowed tool call", t=0.3, dx=-60)                                     # X18
    f([(230, 1146), (380, 1146), (380, bot(p11))], "tool result", t=0.2, dy=13)                                            # X19
    f([(rgt(p17), 800), (1560, 800)], "judge request", t=0.5, dy=-11)                                                      # X20
    f([(1560, 830), (rgt(p17), 830)], "JSON verdict", t=0.5, dy=13)                                                        # X21
    f([(660, 440), (660, 212)], "drafter\nrequest", t=0.42, dx=-34)                                                        # X22
    f([(700, 212), (700, 440)], "JSON\ndraft", t=0.58, dx=26)                                                              # X23

    # ---- process ↔ process ----------------------------------------------------------------------
    f([(rgt(p11), 870), (760, 870), (760, 836), (lft(p17), 836)], "proposed tool call + token", t=0.72, dy=-11)            # P1
    f([(lft(p17), 866), (790, 866), (790, 906), (rgt(p11), 906)], "verdict + reasons", t=0.75, dy=13)                      # P2
    f([(440, top(p11)), (440, 610), (1040, 610), (1040, bot(p16))], "approval consume", t=0.52, dy=-11)                    # P3
    f([(1090, bot(p16)), (1090, 652), (480, 652), (480, top(p11))], "approval status", t=0.62, dy=13)                      # P4
    f([(470, bot(p11)), (470, 1060), (lft(p18), 1060)], "untrusted content", t=0.78, dy=-11)                               # P5
    f([(lft(p18), 1104), (410, 1104), (410, bot(p11))], "scan result", t=0.3, dy=13)                                       # P6
    f([(1040, bot(p17)), (1040, 1060), (rgt(p18), 1060)], "call arguments", t=0.72, dy=-11)                                # P7
    f([(rgt(p18), 1100), (1100, 1100), (1100, bot(p17))], "injection findings", t=0.26, dy=13)                             # P8
    f([(lft(p17), 770), (850, 770), (850, bot(p15))], "intent token", t=0.25, dy=-11)                                      # P9
    f([(810, bot(p15)), (810, 802), (lft(p17), 802)], "token check", t=0.36, dx=-46)                                        # P10
    f([(1420, bot(p110)), (1420, 692), (1190, 692), (1190, top(p17))], "labelled cases", t=0.55, dy=13)                    # P11
    f([(1150, top(p17)), (1150, 662), (1380, 662), (1380, bot(p110))], "verdicts", t=0.5, dy=-11)                          # P12

    legend(s, 1868, 930, level1=True)
    s.text(30, 1222, "1.2 Web Dashboard and 1.4 REST API only carry data, so they are not DFD processes. The Administrator also sends and receives every User flow "
           "(generalization). Data stores are on part (b).", size=12, anchor="start", color="#52606d")
    s.save(path)


# ------------------------------------------------------------------------------------------------
# Level 1 (b) — processes and data stores
# ------------------------------------------------------------------------------------------------
def level1_stores(path):
    s = SVG(2090, 1130)
    SW, SH = 300, 46
    FS = 12.5
    # hub process 1.7
    p17 = process(s, 910, 50, 250, 930, "1.7", PROCESSES["1.7"])
    # left processes
    process(s, 40, 50, 220, 104, "1.8", PROCESSES["1.8"])
    process(s, 40, 240, 220, 150, "1.5", PROCESSES["1.5"])
    process(s, 40, 460, 220, 370, "1.9", PROCESSES["1.9"])
    # right processes
    process(s, 1830, 110, 220, 450, "1.10", PROCESSES["1.10"])
    process(s, 1830, 610, 220, 170, "1.6", PROCESSES["1.6"])
    # stores
    LX, RX = 420, 1340
    store(s, LX, 100, SW, SH, "D1", STORES["D1"])
    store(s, LX, 340, SW, SH, "D2", STORES["D2"])
    store(s, LX, 470, SW, SH, "D3", STORES["D3"])
    store(s, LX, 620, SW, SH, "D4", STORES["D4"])
    store(s, LX, 760, SW, SH, "D5", STORES["D5"])
    store(s, LX, 900, SW, SH, "D6", STORES["D6"])
    store(s, RX, 130, SW, SH, "D7", STORES["D7"])
    store(s, RX, 260, SW, SH, "D9", STORES["D9"])
    store(s, RX, 390, SW, SH, "D10", STORES["D10"])
    store(s, RX, 540, SW, SH, "D1", STORES["D1"], duplicate=True)
    store(s, RX, 690, SW, SH, "D8", STORES["D8"])

    def f(pts, label=None, **kw):
        kw.setdefault("size", FS)
        flow(s, pts, label, **kw)

    def h(x1, x2, y, label, planned=False, dy=-11, t=0.5):
        f([(x1, y), (x2, y)], label, planned=planned, t=t, dy=dy)

    L17, R17 = p17.x, p17.x + p17.w
    LS, RS = LX + SW, RX + SW          # right edge of the left / right stores
    PL = 260                           # right edge of the left processes
    PR = 1830                          # left edge of the right processes
    # ---- 1.7 with the left stores -----------------------------------------------------------------
    h(LS, L17, 112, "session + scope")                                                      # S12
    h(L17, LS, 134, "risk score, revoke", dy=13)                                            # S13
    h(LS, L17, 493, "tool")                                                                 # S14
    h(LS, L17, 632, "agent key")                                                            # S15
    h(L17, LS, 654, "last sequence", dy=13)                                                 # S16
    h(LS, L17, 772, "deny policies")                                                        # S17
    h(LS, L17, 794, "owner rules,\npre-approvals", dy=22)                                    # S17b
    h(L17, LS, 912, "nonce claim")                                                          # S18
    h(LS, L17, 934, "replay check", dy=13)                                                  # S19
    # ---- 1.7 with the right stores ----------------------------------------------------------------
    h(R17, RX, 142, "action, decision")                                                     # S20
    h(RX, R17, 164, "recent activity", dy=13)                                               # S21
    h(R17, RX, 283, "findings, risk change")                                                # S23
    h(R17, RX, 413, "audit event, chain head")                                              # S24
    h(R17, RX, 713, "pending approval")                                                     # S22
    # ---- left processes ---------------------------------------------------------------------------
    h(LX, PL, 112, "session exists")                                                        # S30  D1 -> 1.8
    f([(PL, 262), (450, 262), (450, 146)], "session, anchor version", t=0.32, dy=-11)       # S1   1.5 -> D1
    f([(PL, 284), (520, 284), (520, 146)], "owner", t=0.22, dy=-10)                        # S1b  1.5 -> D1
    f([(590, 146), (590, 308), (PL, 308)], "session", t=0.72, dy=-10)                       # S2   D1 -> 1.5
    h(PL, LX, 352, "draft")                                                                 # S3
    h(LX, PL, 374, "draft", dy=13)                                                          # S4
    f([(480, 470), (480, 424), (200, 424), (200, 390)], "tool registry", t=0.45, dy=-11)    # S5   D3 -> 1.5
    h(PL, LX, 482, "tool definition")                                                       # S6
    h(PL, LX, 504, "preapprovable", dy=13)                                                  # S6b
    f([(480, 516), (480, 552), (PL, 552)], "tools", t=0.62, dy=13)                          # S7   D3 -> 1.9
    h(PL, LX, 632, "agent identity")                                                        # S8
    h(LX, PL, 654, "agent", dy=13)                                                          # S9
    f([(480, 760), (480, 728), (PL, 728)], "policies", t=0.6, dy=-11)                       # S11  D5 -> 1.9
    h(PL, LX, 772, "policy")                                                                # S10
    h(PL, LX, 796, "owner, expires_at,\npreapprove", dy=22)                                 # S10b
    # ---- right processes --------------------------------------------------------------------------
    h(RS, PR, 153, "decisions, timings")                                                    # S27
    h(RS, PR, 283, "findings, risk history")                                                # S28
    h(RS, PR, 413, "events, chain head")                                                    # S29
    h(RS, PR, 552, "session owner")                                                         # S32  D1 -> 1.10
    f([(RS, 576), (1770, 576), (1770, 640), (PR, 640)], "session owner", t=0.2, dx=22, dy=13)                          # S31  D1 -> 1.6
    h(PR, RS, 702, "resolution, consumed")                                                  # S25
    h(RS, PR, 724, "approval", dy=13)                                                       # S26

    legend(s, 1340, 820, level1=True)
    for i, line in enumerate((
        "1.1 Agent Integration and 1.3 Authentication & Roles use no data store: 1.1 keeps its decision cache in memory;",
        "1.3 reads the API keys from configuration (ASGP_API_KEYS).",
        "Store names are the table names in backend/app/db/models.py. D1 is drawn twice (bar mark = duplicate symbol).",
        "The evaluation report is written to files (evaluation/latest/*), not to a table.",
    )):
        s.text(40, 1040 + i * 19, line, size=12, anchor="start", color="#52606d")
    s.save(path)


def export(path):
    rows = {"level0": [], "level1": [], "stores": []}
    for e, d, n in LEVEL0_PAIRS:
        src, dst = (ENTITIES[e], "0 ASGP") if d == "in" else ("0 ASGP", ENTITIES[e])
        content = next(c for _, s_, d_, ns, _, c in EXTERNAL if n in ns and e in (s_, d_))
        planned = any(pl for _, s_, d_, ns, pl, _ in EXTERNAL if n in ns and e in (s_, d_))
        rows["level0"].append({"flow": n, "source": src, "destination": dst, "content": content, "planned": planned})
    def nm(x):
        return ENTITIES.get(x) or (f"{x} {PROCESSES[x].replace(chr(10), ' ')}" if x in PROCESSES else f"{x} {STORES[x]}")
    for fid, src, dst, names, planned, content in EXTERNAL + INTERNAL:
        rows["level1"].append({"id": fid, "flow": " · ".join(names), "source": nm(src), "destination": ", ".join(nm(d) for d in dst.split()), "content": content, "planned": planned})
    for fid, src, dst, names, planned, content in STORE_FLOWS:
        rows["stores"].append({"id": fid, "flow": " · ".join(names), "source": nm(src), "destination": nm(dst), "content": content, "planned": planned})
    Path(path).write_text(json.dumps(rows, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    out = Path(sys.argv[1])
    check_balance()
    level0(out / "fig05_dfd_level0.svg")
    level1_flows(out / "fig06_dfd_level1_flows.svg")
    level1_stores(out / "fig07_dfd_level1_stores.svg")
    export(out / "dfd_flows.json")
    print("balance ok;", len(LEVEL0_PAIRS), "level-0 flows;", len(EXTERNAL) + len(INTERNAL), "level-1 flow arrows;", len(STORE_FLOWS), "store flows")
