"""PlantUML generation helpers for the ASGP v4 class diagrams.

Class boxes are produced from ``inventory.json`` (an AST dump of the code at the commit the document
names), so every class, attribute, method and enum member shown in a figure comes from the code, with its
file and line. A member that is designed but not coded can still be added by hand (``planned_fields`` /
``planned_methods``); it is drawn in amber with the «planned» tag. Since the design v4 alignment no figure
needs one.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

PLANNED = "#B45309"

SKIN = """\
set separator none
skinparam dpi {dpi}
skinparam shadowing false
skinparam nodesep 26
skinparam ranksep 34
skinparam classAttributeIconSize 0
skinparam defaultFontName "DejaVu Sans"
skinparam defaultFontSize 11
skinparam roundCorner 8
skinparam ArrowColor #37474F
skinparam ArrowFontSize 10
skinparam ArrowFontColor #37474F
skinparam TitleFontSize 14
skinparam TitleFontStyle bold
skinparam NoteBackgroundColor #FFF8E1
skinparam NoteBorderColor #C9A227
skinparam NoteFontSize 10
skinparam LegendBackgroundColor #FFFFFF
skinparam LegendBorderColor #9AA5B1
skinparam LegendFontSize 10
skinparam PackageBorderColor #52606D
skinparam PackageBackgroundColor #FBFCFE
skinparam PackageFontSize 12
skinparam PackageFontStyle bold
skinparam class {{
  BackgroundColor #FFFFFF
  HeaderBackgroundColor #E8F0FA
  BorderColor #1F4E79
  FontSize 11
  FontStyle bold
  AttributeFontSize 10
  StereotypeFontSize 9
  StereotypeFontColor #52606D
}}
skinparam interface {{
  BackgroundColor #FFFFFF
  BorderColor #1F4E79
}}
skinparam stereotype {{
  CBackgroundColor #E8F0FA
}}
hide circle
hide empty members
"""


class Inventory:
    def __init__(self, path: str | Path):
        self.mods = {m["file"]: m for m in json.loads(Path(path).read_text())}

    def module(self, file: str) -> dict:
        return self.mods[file]

    def klass(self, file: str, name: str) -> dict:
        for c in self.mods[file]["classes"]:
            if c["name"] == name:
                return c
        raise KeyError(f"{file}:{name}")

    def func(self, file: str, name: str) -> dict:
        for f in self.mods[file]["functions"]:
            if f["name"] == name:
                return f
        raise KeyError(f"{file}:{name}")


def short_type(t: str | None) -> str:
    if not t:
        return ""
    t = t.strip("'\"")
    t = re.sub(r"Literal\[(.*?)\]", lambda m: "Literal[" + m.group(1).replace("'", "") + "]", t)
    t = t.replace("frozenset[str]", "frozenset[str]").replace("typing.", "")
    t = re.sub(r"\s+", " ", t)
    if len(t) > 46:
        t = t[:43] + "…"
    return t


def vis(name: str) -> str:
    return "-" if name.startswith("_") and not name.startswith("__") else "+"


def fmt_args(args: list[str], level: int) -> str:
    out = []
    for a in args:
        if a in ("self", "cls"):
            continue
        if a == "*":
            continue
        if level >= 1:
            a = a.split(" = ")[0]
        if level >= 2:
            a = a.split(":")[0]
        else:
            if ":" in a:
                nm, ty = a.split(":", 1)
                dflt = ""
                if " = " in ty:
                    ty, dflt = ty.split(" = ", 1)
                    dflt = " = " + (dflt if len(dflt) <= 14 else "…")
                a = f"{nm}: {short_type(ty.strip())}{dflt}"
        out.append(a)
    return ", ".join(out)


def fmt_method(m: dict, maxlen: int = 84) -> str:
    decs = " ".join(m["decorators"])
    static = "{static} " if ("classmethod" in decs or "staticmethod" in decs) else ""
    ret = short_type(m["returns"])
    for level in (0, 1, 2):
        sig = f"{m['name']}({fmt_args(m['args'], level)})" + (f": {ret}" if ret else "")
        if len(sig) <= maxlen:
            break
    else:
        if len(sig) > maxlen + 8:
            head = sig[: sig.index("(") + 1]
            args = fmt_args(m["args"], 2).split(", ")
            kept = []
            while args and len(head + ", ".join(kept + [args[0]])) < maxlen - 10:
                kept.append(args.pop(0))
            sig = head + ", ".join(kept) + (", …" if args else "") + ")" + (f": {ret}" if ret else "")
    pre = "async " if m["async"] else ""
    return f"{{method}} {static}{vis(m['name'])}{pre}{sig}"


def stereotype_of(c: dict) -> tuple[str, str]:
    bases = " ".join(c["bases"])
    decs = " ".join(c["decorators"])
    if "Enum" in bases:
        return "enum", ""
    if "Protocol" in bases:
        return "interface", "<<protocol>>"
    if "BaseModel" in bases:
        return "class", "<<model>>"
    if "DeclarativeBase" in bases or bases == "Base":
        return "class", "<<orm>>"
    if re.search(r"(Error|Exception)\b", bases):
        return "class", "<<exception>>"
    if "dataclass" in decs:
        return "class", "<<dataclass>>"
    return "class", ""


def planned_line(text: str, kind: str = "field") -> str:
    return f"{{{kind}}} <color:{PLANNED}><i>{text} «planned»</i></color>"


class Puml:
    def __init__(self, inv: Inventory, title: str, dpi: int = 170, direction: str | None = None):
        self.inv = inv
        self.lines = ["@startuml", SKIN.format(dpi=dpi), f"title {title}"]
        if direction:
            self.lines.append(direction)
        self.indent = 0
        self.known: dict[str, str] = {}

    def raw(self, text: str):
        for line in text.strip("\n").split("\n"):
            self.lines.append("  " * self.indent + line)

    def open(self, name: str, stereo: str = "", color: str = "", alias: str | None = None, kind: str = "package"):
        a = f" as {alias}" if alias else ""
        s = f" <<{stereo}>>" if stereo else ""
        c = f" {color}" if color else ""
        self.raw(f'{kind} "{name}"{a}{s}{c} {{')
        self.indent += 1

    def close(self):
        self.indent -= 1
        self.raw("}")

    # ---- classes from the inventory ------------------------------------------------
    def cls(self, file: str, name: str, *, alias: str | None = None, stereo: str | None = None,
            planned_fields: tuple[str, ...] = (), planned_methods: tuple[str, ...] = (),
            hide_methods: tuple[str, ...] = (), hide_attrs: tuple[str, ...] = (),
            extends: bool = True, note: str | None = None, sections: dict | None = None,
            color: str = "", show_init: bool = True, maxlen: int = 84, show_file: bool = True):
        c = self.inv.klass(file, name)
        kind, st = stereotype_of(c)
        short = file.replace("backend/app/", "").replace("sdk/asgp_sdk/", "").replace("gateway/asgp_gateway/", "")
        if stereo is not None:
            st = f"<<{stereo}>>" if stereo else ""
        elif show_file:
            st = f"<<{st.strip('<>')} · {short}>>" if st else f"<<{short}>>"
        al = alias or name
        self.known[al] = f"{file}:{c['line']}"
        head = f"{kind} {al}" if al == name else f'{kind} "{name}" as {al}'
        body = []
        is_enum = kind == "enum"
        for a in c["attrs"]:
            if a["name"] in hide_attrs or a["name"] in ("model_config", "__tablename__", "__table_args__"):
                continue
            if is_enum:
                body.append(f"{a['name']} = {a['value']}")
            elif a["type"] is None and a["value"] is not None:
                val = a["value"] if len(a["value"]) <= 40 else a["value"][:37] + "…"
                body.append(f"{{field}} {{static}} {vis(a['name'])}{a['name']} = {val}")
            else:
                ty = a["type"]
                m = re.match(r"Mapped\[(.*)\]$", ty or "")
                if m:
                    ty = m.group(1)
                body.append(f"{{field}} {vis(a['name'])}{a['name']}: {short_type(ty)}")
        for a in c["self_attrs"]:
            if a["name"] in hide_attrs:
                continue
            ty = f": {short_type(a['type'])}" if a["type"] else ""
            body.append(f"{{field}} {vis(a['name'])}{a['name']}{ty}")
        for pf in planned_fields:
            body.append(planned_line(pf, "field"))
        methods = [m for m in c["methods"] if m["name"] not in hide_methods and (show_init or m["name"] != "__init__")]
        props = [m for m in methods if "property" in " ".join(m["decorators"])]
        for m in props:
            body.append(f"{{field}} {vis(m['name'])}{m['name']}: {short_type(m['returns'])} {{readOnly}}")
        methods = [m for m in methods if m not in props]
        if sections:
            placed = set()
            for title, names in sections.items():
                chunk = [m for m in methods if m["name"] in names]
                if not chunk:
                    continue
                body.append(f".. {title} ..")
                for m in chunk:
                    body.append(fmt_method(m, maxlen)); placed.add(m["name"])
            rest = [m for m in methods if m["name"] not in placed]
            if rest:
                body.append(".. other ..")
                body += [fmt_method(m, maxlen) for m in rest]
        else:
            body += [fmt_method(m, maxlen) for m in methods]
        for pm in planned_methods:
            body.append(planned_line(pm, "method"))
        col = f" {color}" if color else ""
        if body:
            self.raw(f"{head} {st}{col} {{".replace("  ", " "))
            self.indent += 1
            for b in body:
                self.raw(b)
            self.indent -= 1
            self.raw("}")
        else:
            self.raw(f"{head} {st}{col}".rstrip())
        if extends:
            for b in c["bases"]:
                if b in self.known and b != al:
                    self.raw(f"{b} <|-- {al}")
        if note:
            self.raw(f"note bottom of {al}\n{note}\nend note")
        return al

    def module(self, file: str, alias: str, label: str | None = None, *, funcs: tuple[str, ...] | None = None,
               consts: tuple[str, ...] = (), planned_methods: tuple[str, ...] = (), planned_fields: tuple[str, ...] = (),
               stereo: str = "module", maxlen: int = 84, extra_fields: tuple[str, ...] = ()):
        m = self.inv.module(file)
        self.known[alias] = file
        label = label or Path(file).name
        body = []
        for c in m["constants"]:
            if c["name"] in consts:
                val = c["value"] if len(c["value"]) <= 58 else c["value"][:55] + "…"
                body.append(f"{{field}} {{static}} {vis(c['name'])}{c['name']} = {val}")
        body += [f"{{field}} {x}" for x in extra_fields]
        for pf in planned_fields:
            body.append(planned_line(pf, "field"))
        for f in m["functions"]:
            if funcs is not None and f["name"] not in funcs:
                continue
            body.append(fmt_method(f, maxlen).replace("{method} ", "{method} {static} ", 1))
        for pm in planned_methods:
            body.append(planned_line(pm, "method"))
        self.raw(f'class "{label}" as {alias} <<{stereo}>> {{')
        self.indent += 1
        for b in body:
            self.raw(b)
        self.indent -= 1
        self.raw("}")
        return alias

    def router(self, file: str, alias: str, *, planned_methods: tuple[str, ...] = (), guard_overrides: dict | None = None):
        """One «router» box per api/*.py: endpoint functions with HTTP verb, path and role guard."""
        m = self.inv.module(file)
        self.known[alias] = file
        prefix = ""
        for c in m["constants"]:
            if c["name"] == "router":
                pm = re.search(r"prefix='([^']*)'", c["value"])
                prefix = pm.group(1) if pm else ""
        body = []
        for f in m["functions"]:
            route = None
            for d in f["decorators"]:
                rm = re.match(r"router\.(get|post|put|delete|patch)\('([^']*)'", d)
                if rm:
                    route = f"{rm.group(1).upper()} {prefix}{rm.group(2)}"
            if route is None:
                continue
            guard = "public"
            for a in f["args"]:
                gm = re.search(r":\s*(AdminOnly|HumanUser|AgentOnly|AgentOrUser|OwnedSession|OwnedApproval)\b", a)
                # An owner check is stronger than the role guard it is built on, so it wins.
                if gm and not guard.startswith("Owned"):
                    guard = gm.group(1)
            if guard_overrides and f["name"] in guard_overrides:
                guard = guard_overrides[f["name"]]
            body.append(f"{{method}} +{f['name']}()  <color:#52606D>{route} · {guard}</color>")
        for pm_ in planned_methods:
            body.append(planned_line(pm_, "method"))
        self.raw(f'class "{Path(file).name}" as {alias} <<router>> {{')
        self.indent += 1
        for b in body:
            self.raw(b)
        self.indent -= 1
        self.raw("}")
        return alias

    def render(self) -> str:
        return "\n".join(self.lines + ["@enduml"]) + "\n"

    def save(self, path: str | Path):
        Path(path).write_text(self.render(), encoding="utf-8")


COMMIT = "32424fb"
LEGEND = f"""legend right
  Every member is taken from the code at commit {COMMIT}
  (branch design-v4-alignment).
endlegend"""
