"""Gap report: v4 class diagram vs. code at the commit the document names.
Usage: python gap_report.py <inventory.json> <diagrams/src> <out.md> <out.csv>
"""
import csv
import json
import re
import sys
from pathlib import Path

inv = {m["file"]: m for m in json.loads(Path(sys.argv[1]).read_text())}
srcdir, out_md, out_csv = Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])
puml = {p.stem: p.read_text(encoding="utf-8") for p in srcdir.glob("class_*.puml")}
COMMIT = "32424fb"
BASE = "ec8cc55"

FIGNO = {"class_sdk_core": 8, "class_sdk_contracts": 9, "class_adapters_gateway": 10, "class_auth": 11, "class_routers": 12, "class_intent": 13,
         "class_approval_registry": 14, "class_pipeline": 15, "class_signals": 16, "class_scanner": 17, "class_audit": 18, "class_orm": 19, "class_store": 20}

# file -> (Level 1 package, requirements served)
MAP = [
    ("sdk/asgp_sdk/adapters/", "1.1", "FR-8.6 – FR-8.8"), ("sdk/asgp_sdk/signing.py", "1.1", "FR-7.3"),
    ("sdk/asgp_sdk/tools.py", "1.1", "FR-8.1, FR-11.3"), ("sdk/asgp_sdk/", "1.1", "FR-8.1 – FR-8.5, FR-9.2, FR-9.3"),
    ("gateway/asgp_gateway/", "1.1", "FR-8.9, FR-11.3"),
    ("backend/app/core/auth.py", "1.3", "FR-1.1 – FR-1.4"), ("backend/app/core/config.py", "1.4", "FR-1.5"),
    ("backend/app/core/canonical.py", "1.10", "FR-12.1, FR-12.3, FR-9.1"), ("backend/app/core/logging.py", "1.10", "FR-12.1"),
    ("backend/app/main.py", "1.4", "FR-1.2"), ("backend/app/api/dependencies.py", "1.4", "FR-1.2"),
    ("backend/app/api/actions.py", "1.4", "FR-7.13, FR-1.4"), ("backend/app/api/approvals.py", "1.4", "FR-9.1 – FR-9.3, FR-10.1 – FR-10.4"),
    ("backend/app/api/intents.py", "1.4", "FR-2.1 – FR-2.7"), ("backend/app/api/sessions.py", "1.4", "FR-2.8, FR-3.1 – FR-3.4"),
    ("backend/app/api/security.py", "1.4", "FR-11.1, FR-11.2, FR-13.2"), ("backend/app/api/tools.py", "1.4", "FR-4.1 – FR-4.3"),
    ("backend/app/api/agents.py", "1.4", "FR-5.1 – FR-5.3"), ("backend/app/api/policies.py", "1.4", "FR-6.1 – FR-6.4"),
    ("backend/app/api/audit.py", "1.4", "FR-12.2, FR-12.3"), ("backend/app/api/risk.py", "1.4", "FR-13.1"),
    ("backend/app/api/metrics.py", "1.4", "FR-13.3"), ("backend/app/api/health.py", "1.4", "FR-13.6"),
    ("backend/app/services/intent_tokens.py", "1.5", "FR-2.6, FR-7.2"), ("backend/app/services/intent", "1.5", "FR-2.1 – FR-2.5"),
    ("backend/app/domain/intents.py", "1.5", "FR-2.1 – FR-2.7"), ("backend/app/domain/sessions.py", "1.5", "FR-3.1 – FR-3.5, FR-2.8"),
    ("backend/app/domain/approvals.py", "1.6", "FR-9.1 – FR-9.3, FR-10.1 – FR-10.4"),
    ("backend/app/services/governance.py", "1.7", "FR-7.1, FR-7.11 – FR-7.13, FR-3.5"), ("backend/app/services/policy.py", "1.7", "FR-7.4, FR-6.3, FR-7.10"),
    ("backend/app/services/risk.py", "1.7", "FR-7.8, FR-7.9"), ("backend/app/services/crypto.py", "1.7", "FR-7.3"),
    ("backend/app/services/behavior.py", "1.7", "FR-7.7"), ("backend/app/services/timing.py", "1.7", "FR-7.12"),
    ("backend/app/services/ai.py", "1.7", "FR-7.5"), ("backend/app/services/embeddings.py", "1.7", "FR-7.5"),
    ("backend/app/services/judge.py", "1.7 / 1.5", "FR-7.11, FR-2.2"), ("backend/app/domain/actions.py", "1.7", "FR-7.1, FR-7.13"),
    ("backend/app/domain/decisions.py", "1.7", "FR-7.8, FR-7.12"),
    ("backend/app/services/injection.py", "1.8", "FR-7.6, FR-11.1, FR-11.2"), ("backend/app/domain/security.py", "1.8", "FR-11.1 – FR-11.4, FR-13.2"),
    ("backend/app/domain/tools.py", "1.9", "FR-4.1 – FR-4.4"), ("backend/app/domain/agents.py", "1.9", "FR-5.1 – FR-5.3"),
    ("backend/app/domain/policies.py", "1.9", "FR-6.1 – FR-6.4"),
    ("backend/app/domain/audit.py", "1.10", "FR-12.1 – FR-12.3"), ("backend/app/domain/risk.py", "1.10", "FR-13.1"),
    ("backend/app/services/container.py", "1.4", "wiring (all)"),
    ("backend/app/services/store.py", "1.11", "all persistence; see method groups in Figure 20"),
    ("backend/app/db/", "1.11", "NFR-10; all persistence"),
]


def meta(file):
    for prefix, comp, fr in MAP:
        if file.startswith(prefix):
            return comp, fr
    return "?", "?"


def line_of(file, cls=None, member=None):
    m = inv[file]
    if cls is None:
        for f in m["functions"]:
            if f["name"] == member: return f["line"]
        for c in m["constants"]:
            if c["name"] == member: return c["line"]
        raise KeyError((file, member))
    for c in m["classes"]:
        if c["name"] == cls:
            if member is None: return c["line"]
            for x in c["methods"] + c["attrs"] + c["self_attrs"]:
                if x["name"] == member: return x["line"]
            raise KeyError((file, cls, member))
    raise KeyError((file, cls, member))


B, S = "backend/app/", "sdk/asgp_sdk/"
# element, file, (class, member) of the member as built, status in the first report, FR, commit, how it was built
GAPS = [
    ("migration 0008", "backend/migrations/versions/0008_owner_policies_preapproval.py", None, "missing", "FR-3.2, FR-4.3, FR-6.3, FR-6.4, NFR-10", "bb4a3ce",
     "sessions.owner String(120) null, indexed; policies.owner; policies.expires_at; tools.preapprovable not null default false. Active sessions without an owner are revoked (LEGACY_UNOWNED_SESSION)."),
    ("SessionRecord.owner", B + "db/models.py", ("SessionRecord", "owner"), "missing", "FR-3.2, FR-3.3", "bb4a3ce", "Mapped column, nullable, indexed."),
    ("Session.owner", B + "domain/sessions.py", ("Session", "owner"), "missing", "FR-3.2", "bb4a3ce", "owner: str | None = None; returned by the API."),
    ("DatabaseStore.create_session(…, owner)", B + "services/store.py", ("DatabaseStore", "create_session"), "differs", "FR-3.2", "581553e",
     "Keyword owner; api/sessions.create_session and IntentService.confirm pass the caller's principal name."),
    ("DatabaseStore.list_sessions(owner)", B + "services/store.py", ("DatabaseStore", "list_sessions"), "differs", "FR-3.3", "aaa7694",
     "owner is required (the draft showed it optional), so nobody can list every session by leaving it out."),
    ("DatabaseStore.list_pending_approvals(owner)", B + "services/store.py", ("DatabaseStore", "list_pending_approvals"), "differs", "FR-10.1, FR-10.4", "aaa7694",
     "Joins sessions and filters by owner; owner is required."),
    ("owned_session(), OwnedSession", B + "api/dependencies.py", (None, "owned_session"), "missing", "FR-2.7, FR-3.3, FR-12.2, FR-13.5, NFR-03", "aaa7694",
     "Returns the session only to its owner; 404 otherwise, admin included; an unowned session is never returned. Helper is_owner() added."),
    ("owned_approval(), OwnedApproval", B + "api/dependencies.py", (None, "owned_approval"), "missing", "FR-10.4", "aaa7694", "Same owner rule through the approval's session."),
    ("sessions router: get_session, update_intent, revoke_session, list_sessions", B + "api/sessions.py", (None, "list_sessions"), "differs", "FR-3.3, FR-2.8, FR-3.4", "aaa7694",
     "OwnedSession / owner filter. get_session no longer accepts agent keys (403)."),
    ("intents router: issue_token", B + "api/intents.py", (None, "issue_token"), "differs", "FR-2.7", "aaa7694", "OwnedSession."),
    ("approvals router: list_pending_approvals, resolve_approval", B + "api/approvals.py", (None, "resolve_approval"), "differs", "FR-10.1, FR-10.4", "aaa7694",
     "Owner filter on the list; OwnedApproval on resolve. get_approval stays open to agent keys; a human key sees it only as owner."),
    ("audit router: list_audit_events, verify_audit_chain", B + "api/audit.py", (None, "list_audit_events"), "differs", "FR-12.2, FR-12.3", "aaa7694", "OwnedSession."),
    ("risk router: list_risk_changes", B + "api/risk.py", (None, "list_risk_changes"), "differs", "FR-13.1, FR-13.5", "aaa7694", "OwnedSession."),
    ("security router: list_findings", B + "api/security.py", (None, "list_findings"), "differs", "FR-13.2, FR-13.5", "aaa7694", "OwnedSession."),
    ("require_agent(), AgentOnly", B + "core/auth.py", (None, "require_agent"), "missing", "FR-1.4, NFR-04", "4669323",
     "Accepts Role.AGENT only, plus the built-in principal when auth_mode = disabled. AgentCaller was removed."),
    ("actions router: verify_action guard", B + "api/actions.py", (None, "verify_action"), "differs", "FR-1.4", "4669323", "AgentOnly: user and admin keys get 403."),
    ("approvals router: consume_approval guard", B + "api/approvals.py", (None, "consume_approval"), "differs", "FR-1.4", "4669323", "AgentOnly."),
    ("ToolRecord.preapprovable", B + "db/models.py", ("ToolRecord", "preapprovable"), "missing", "FR-4.3", "bb4a3ce", "Mapped column, default False."),
    ("ToolDefinition.preapprovable", B + "domain/tools.py", ("ToolDefinition", "preapprovable"), "missing", "FR-4.3", "e4a40ff",
     "Field (bb4a3ce) and validate_preapprovable(): true is refused (422) for payment, delete, admin and critical tools. Helper preapproval_permitted(); the store reads a stored flag as true only where the rule permits it."),
    ("PolicyRecord.owner, PolicyRecord.expires_at", B + "db/models.py", ("PolicyRecord", "owner"), "missing", "FR-6.3, FR-6.4", "bb4a3ce", "Both mapped columns, nullable; they are the source of truth when a policy is read back."),
    ("Policy.owner", B + "domain/policies.py", ("Policy", "owner"), "missing", "FR-6.3", "bb4a3ce", "owner: str | None = None (None = global). Never taken from the request body."),
    ("PolicyEffect.PREAPPROVE", B + "domain/policies.py", ("PolicyEffect", "PREAPPROVE"), "missing", "FR-6.4", "bbd5ec1", "PREAPPROVE = 'preapprove'."),
    ("PolicyCreate.destination_pattern, PolicyCreate.expires_at", B + "domain/policies.py", ("PolicyCreate", "destination_pattern"), "missing", "FR-6.4", "bbd5ec1",
     "Both fields; validate_shape() requires tool_name, pattern and expiry for preapprove (no rules) and forbids them for deny; the pattern needs 3 characters besides '*'; the expiry must be time-zone aware and, at creation, in the future."),
    ("DatabaseStore.create_policy(…, owner)", B + "services/store.py", ("DatabaseStore", "create_policy"), "differs", "FR-6.3, FR-6.4", "1a71add", "Stores owner (1a71add) and expires_at (bbd5ec1)."),
    ("DatabaseStore.policies_for_session(session)", B + "services/store.py", ("DatabaseStore", "policies_for_session"), "missing", "FR-6.3, FR-7.4", "1a71add",
     "Global policies plus the session owner's; GovernanceService.verify uses it. list_policies(owner) was added next to it."),
    ("policies router: create_policy, list_policies", B + "api/policies.py", (None, "create_policy"), "differs", "FR-6.2 – FR-6.4", "1a71add",
     "HumanUser; query parameter scope (PolicyScope: global or own); a pre-approval is always the caller's own and 422 if the tool is not pre-approvable. list_policies: global + own."),
    ("PermissionPolicy.preapproved()", B + "services/policy.py", ("PermissionPolicy", "preapproved"), "missing", "FR-7.10", "bbd5ec1",
     "First enabled, unexpired pre-approval of the session owner whose pattern matches every destination of the call. Matching in _pattern_matches() ('*' only, no regular expression)."),
    ("GovernanceService._apply_preapproval()", B + "services/governance.py", ("GovernanceService", "_apply_preapproval"), "missing", "FR-7.1, FR-7.10", "bbd5ec1",
     "After the risk floors, before the judge. Also stops on a provider-failure finding (tighter than the requirement text)."),
    ("DecisionLayer.USER_POLICY; reason USER_PREAPPROVED", B + "services/risk.py", ("DecisionLayer", "USER_POLICY"), "missing", "FR-7.10, FR-7.12", "bbd5ec1", "Constant 'user_policy'; recorded and audited like any other decision."),
    ("DatabaseStore.consume_approval() expiry check", B + "services/store.py", ("DatabaseStore", "consume_approval"), "differs", "FR-9.3", "a9dd31e", "Refuses an expired approval with 409."),
    ("DatabaseStore._refresh_approval()", B + "services/store.py", ("DatabaseStore", "_refresh_approval"), "differs", "FR-9.3, FR-10.3", "a9dd31e", "Approved, unconsumed approvals also expire after expires_at."),
    ("VerificationResult.decided_by values (SDK mirror)", S + "contracts.py", ("VerificationResult", "decided_by"), "exists", "FR-7.12, FR-8.1", "—",
     "No code change (decided_by is a string); the value user_policy is new."),
]

lines = []
w = lines.append
w("# ASGP gap report — v4 class diagram vs. code\n")
w(f"Code: `AbdulrahmanWOW/ASGP1`, branch `design-v4-alignment`, commit `{COMMIT}` (the branch starts at `{BASE}`). "
  "Diagram: Figures 8 – 20 of `ASGP_Analysis_and_Design_v4.pdf`.\n")
w("How to read it: the class boxes in v4 are generated from a syntax-tree inventory of the code, so every drawn member exists in the code by "
  f"construction. Part A is the list of gaps found at `{BASE}`; every one is closed, and the row gives the commit and where the member is now "
  "(the generator fails if a listed member is not in the code). "
  "Part B lists every class in the diagrams with its file and line. `gap_report_members.csv` has one row per member.\n")

# ---- Part B data --------------------------------------------------------------------------------
rows_b, rows_csv = [], []
drawn = {}
for stem, text in puml.items():
    for m in re.finditer(r'^\s*(?:class|enum|interface)\s+(?:"([^"]+)"\s+as\s+)?(\w+)', text, re.M):
        drawn.setdefault(m.group(1) or m.group(2), []).append(FIGNO[stem])
total_members = 0
for file, m in sorted(inv.items()):
    comp, fr = meta(file)
    for c in m["classes"]:
        figs = sorted(set(drawn.get(c["name"], [])))
        n = len([a for a in c["attrs"] if a["name"] != "model_config"]) + len(c["self_attrs"]) + len(c["methods"])
        total_members += n
        rows_b.append((comp, c["name"], f"{file}:{c['line']}", "exists" if figs else "exists, not drawn", ", ".join(map(str, figs)) or "—", fr, n))
        for a in c["attrs"]:
            if a["name"] != "model_config":
                rows_csv.append((comp, c["name"], a["name"], "attribute", f"{file}:{a['line']}", "exists", fr))
        for a in c["self_attrs"]:
            rows_csv.append((comp, c["name"], a["name"], "attribute", f"{file}:{a['line']}", "exists", fr))
        for f in c["methods"]:
            rows_csv.append((comp, c["name"], f["name"] + "()", "method", f"{file}:{f['line']}", "exists", fr))
    for f in m["functions"]:
        rows_csv.append((comp, Path(file).name, f["name"] + "()", "function", f"{file}:{f['line']}", "exists", fr))

counts = {"missing": 0, "differs": 0, "exists": 0}
rows_a = []
for element, file, anchor, status, fr, commit, built in GAPS:
    if anchor is None:
        where = file
    else:
        where = f"{file}:{line_of(file, anchor[0], anchor[1])}"
    counts[status] += 1
    now = "no change needed" if status == "exists" else f"done (was {status})"
    rows_a.append((element, where, now, fr, commit, built))
    rows_csv.append((meta(file)[0] if file in inv else "1.11", element, "", "design v4 alignment", where, now, fr))

w("## Summary\n")
w(f"- Classes in the code (backend, SDK, MCP gateway): **{len(rows_b)}**, with **{total_members}** attributes and methods; all exist as drawn.")
not_drawn = [r for r in rows_b if r[3] != "exists"]
w(f"- Classes not drawn in a figure: **{len(not_drawn)}**" + (" (" + ", ".join(f"`{r[1]}`" for r in not_drawn) + ")" if not_drawn else "") + ".")
w(f"- Gaps found at `{BASE}`: {counts['missing']} missing, {counts['differs']} differs, {counts['exists']} documentation only. "
  f"**Open gaps at `{COMMIT}`: 0.**")
w("- No drawn member is absent from the code, and no figure carries a «planned» member any more.\n")

w(f"## Part A — the gaps of the first report, all closed at `{COMMIT}`\n")
w("| # | Diagram element | file:line now | Status | Serves | Commit | As built |")
w("|---|---|---|---|---|---|---|")
for i, (element, where, status, fr, commit, built) in enumerate(rows_a, 1):
    esc = lambda t: t.replace("|", "\\|")
    w(f"| {i} | `{esc(element)}` | `{where}` | **{status}** | {fr} | `{commit}` | {esc(built)} |")
w("\nfile:line is the member in the code at the commit above. The *As built* column says where the code is more specific than, "
  "or differs from, the first draft of the diagram; the diagram was updated to match.\n")

w("## Part B — every class, by Level 1 package\n")
w("| Package | Class | file:line | Status | Figure | Serves | Members |")
w("|---|---|---|---|---|---|---|")
def keyf(r):
    return ([float(x) if x.replace('.', '').isdigit() else 99 for x in [r[0].split(' ')[0].replace('1.1', '1.01') if r[0] in ('1.1',) else r[0].split(' ')[0]]], r[2])
order = {"1.1": 1, "1.3": 3, "1.4": 4, "1.5": 5, "1.6": 6, "1.7": 7, "1.7 / 1.5": 7.5, "1.8": 8, "1.9": 9, "1.10": 10, "1.11": 11}
for comp, name, where, status, figs, fr, n in sorted(rows_b, key=lambda r: (order.get(r[0], 99), r[2].split(":")[0], int(r[2].split(":")[1]))):
    w(f"| {comp} | `{name}` | `{where}` | {status} | {figs} | {fr} | {n} |")
w("\n1.2 Web Dashboard has no classes (React function components); it is drawn as a package box with a note in Figure 10.\n")
out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
with open(out_csv, "w", newline="", encoding="utf-8") as fh:
    wr = csv.writer(fh)
    wr.writerow(["level1_package", "class_or_module", "member", "kind", "file_line", "status", "serves"])
    wr.writerows(rows_csv)
print("classes", len(rows_b), "members", total_members, "csv rows", len(rows_csv), counts, "not drawn:", [r[1] for r in not_drawn])
