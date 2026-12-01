"""Generate the ERD (PlantUML) from backend/app/db/models.py at the commit the document names.
Usage: python gen_erd.py <models.py> <out.puml>
«new 0006 / 0007» = added by those migrations; «new 0008» = added by the design v4 alignment.
"""
import re
import sys
from pathlib import Path

NEW = {
    "sessions": {"status_reason": "0006", "requires_intent_token": "0007", "owner": "0008"},
    "tools": {"category": "0006", "path_parameters": "0006", "destination_parameters": "0006", "preapprovable": "0008"},
    "policies": {"owner": "0008", "expires_at": "0008"},
    "actions": {"intent_anchor_version": "0006", "intent_anchor_hash": "0006", "actor": "0006"},
    "decisions": {"action_risk": "0006", "decided_by": "0006"},
    "audit_events": {"intent_anchor_hash": "0006", "decided_by": "0006", "actor": "0006"},
    "approvals": {"resolved_by": "0006", "reason_codes": "0006"},
    "intent_anchors": {"confirmed_by": "0007"},
}
NEW_TABLES = {"intent_drafts": "0007"}
COLOUR = {"0006": "#1565C0", "0007": "#1565C0", "0008": "#2E7D32"}
FK = [  # real foreign keys in the models
    ("sessions", "||--|{", "intent_anchors", "session_id"),
    ("agents", "||--o{", "request_nonces", "agent_id"),
    ("actions", "||--||", "decisions", "action_id"),
]
LOGICAL = [  # indexed id columns without a database constraint
    ("sessions", "||..o{", "actions", "session_id"),
    ("sessions", "||..o{", "approvals", "session_id"),
    ("sessions", "||..o{", "audit_events", "session_id"),
    ("sessions", "||..o|", "audit_heads", "session_id"),
    ("sessions", "||..o{", "security_findings", "session_id"),
    ("sessions", "||..o{", "risk_changes", "session_id"),
    ("sessions", "|o..o|", "intent_drafts", "session_id"),
    ("actions", "||..o|", "approvals", "action_id"),
    ("actions", "||..||", "audit_events", "action_id"),
    ("actions", "||..o{", "security_findings", "action_id"),
    ("actions", "||..o|", "risk_changes", "action_id"),
    ("tools", "||..o{", "actions", "tool_name"),
]


def parse(path):
    src = Path(path).read_text()
    tables = []
    for block in re.split(r"\nclass ", src)[1:]:
        tn = re.search(r'__tablename__ = "(\w+)"', block)
        if not tn:
            continue
        cols = []
        for m in re.finditer(r"^    (\w+): Mapped\[(.*?)\] = mapped_column\((.*?)\)\s*$", block, re.M | re.S):
            col, args = m.group(1), re.sub(r"\s+", " ", m.group(3))
            ty = re.match(r"\s*((?:String|Text|Integer|Boolean|Float|JSON|DateTime)(?:\([^)]*\))?)", args)
            sqlt = ty.group(1) if ty else ""
            if not sqlt:
                fk = re.search(r'ForeignKey\("([\w.]+)"', args)
                sqlt = "String(36)" if fk else m.group(2)
            sqlt = sqlt.replace("DateTime(timezone=True)", "DateTime(tz)")
            flags = []
            if "primary_key=True" in args:
                flags.append("PK")
            fk = re.search(r'ForeignKey\("([\w.]+)"', args)
            if fk:
                flags.append("FK")
            if "unique=True" in args:
                flags.append("UQ")
            if "index=True" in args and "primary_key=True" not in args:
                flags.append("IX")
            null = "nullable=True" in args or "| None" in m.group(2)
            cols.append((col, sqlt, flags, null))
        uq = re.search(r'UniqueConstraint\(([^)]*)\)', block)
        tables.append((tn.group(1), cols, uq.group(1).replace('"', "") if uq else None))
    return tables


def main(models, out):
    L = ["@startuml", "!include style.iuml", "hide circle", "hide methods", "skinparam linetype ortho",
         "skinparam nodesep 46", "skinparam ranksep 58",
         "title Entity-relationship diagram — data layer 1.11 (backend/app/db/models.py, migrations 0001–0008 at commit 32424fb)"]
    for name, cols, uq in parse(models):
        st = f" <<new · {NEW_TABLES[name]}>>" if name in NEW_TABLES else ""
        L.append(f'entity "{name}" as {name}{st} {{')
        pk = [c for c in cols if "PK" in c[2]]
        rest = [c for c in cols if "PK" not in c[2]]
        for col, ty, flags, null in pk:
            L.append(f"  * **{col}** : {ty} <<PK>>")
        L.append("  --")
        for col, ty, flags, null in rest:
            mark = "" if null else "* "
            fl = "".join(f" <<{f}>>" for f in flags)
            rev = NEW.get(name, {}).get(col)
            new = f" <color:{COLOUR[rev]}>«new {rev}»</color>" if rev else ""
            L.append(f"  {mark}{col} : {ty}{fl}{new}")
        if uq:
            L.append(f"  <color:#52606D>unique ({uq})</color>")
        L.append("}")
    for a, rel, b, col in FK:
        L.append(f"{a} {rel} {b} : {col}")
    for a, rel, b, col in LOGICAL:
        L.append(f"{a} {rel} {b} : {col}")
    L += ["note bottom of policies",
          "  document (JSON) holds effect, tool_name and rules.",
          "  effect is **deny** or **preapprove**; a pre-approval keeps its",
          "  destination_pattern inside document. owner empty = global.",
          "end note",
          "legend right",
          "  Solid line = foreign key in the schema. Dashed line = logical reference (indexed id column, no constraint).",
          "  * = NOT NULL · PK primary key · FK foreign key · UQ unique · IX index.",
          "  <color:#1565C0>«new 0006 / 0007»</color> = added by that migration.",
          "  <color:#2E7D32>«new 0008»</color> = added by migration 0008 (design v4 alignment).",
          "endlegend", "@enduml"]
    Path(out).write_text("\n".join(L) + "\n")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
