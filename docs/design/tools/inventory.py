"""AST inventory of the ASGP code base: classes, attributes, methods, enums, routes, tables.
Usage: python inventory.py <repo_root> <out_dir>
"""
import ast
import json
import sys
from pathlib import Path

ROOTS = ["backend/app", "sdk/asgp_sdk", "gateway/asgp_gateway"]

def u(node):
    return ast.unparse(node) if node is not None else None

def func_sig(fn):
    a = fn.args
    parts = []
    posonly = a.posonlyargs
    allpos = posonly + a.args
    defaults = [None] * (len(allpos) - len(a.defaults)) + list(a.defaults)
    for arg, d in zip(allpos, defaults):
        s = arg.arg
        if arg.annotation is not None:
            s += ": " + u(arg.annotation)
        if d is not None:
            s += " = " + u(d)
        parts.append(s)
    if a.vararg:
        parts.append("*" + a.vararg.arg)
    elif a.kwonlyargs:
        parts.append("*")
    for arg, d in zip(a.kwonlyargs, a.kw_defaults):
        s = arg.arg
        if arg.annotation is not None:
            s += ": " + u(arg.annotation)
        if d is not None:
            s += " = " + u(d)
        parts.append(s)
    if a.kwarg:
        parts.append("**" + a.kwarg.arg)
    return parts

def func_info(fn):
    return {
        "name": fn.name,
        "line": fn.lineno,
        "async": isinstance(fn, ast.AsyncFunctionDef),
        "decorators": [u(d) for d in fn.decorator_list],
        "args": func_sig(fn),
        "returns": u(fn.returns),
    }

def self_attrs(fn):
    out = []
    for node in ast.walk(fn):
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
            ann = None
            val = node.value
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
            ann = u(node.annotation)
            val = node.value
        else:
            continue
        for t in targets:
            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                out.append({"name": t.attr, "line": node.lineno, "type": ann, "value": u(val)[:120] if val is not None else None})
    return out

def class_info(cls):
    info = {
        "name": cls.name, "line": cls.lineno,
        "bases": [u(b) for b in cls.bases],
        "decorators": [u(d) for d in cls.decorator_list],
        "attrs": [], "methods": [], "self_attrs": [],
    }
    seen = set()
    for node in cls.body:
        if isinstance(node, ast.AnnAssign):
            info["attrs"].append({"name": u(node.target), "line": node.lineno, "type": u(node.annotation), "value": u(node.value)[:160] if node.value is not None else None})
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                info["attrs"].append({"name": u(t), "line": node.lineno, "type": None, "value": u(node.value)[:160]})
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            info["methods"].append(func_info(node))
            for sa in self_attrs(node):
                if sa["name"] not in seen:
                    seen.add(sa["name"])
                    info["self_attrs"].append(sa)
    return info

def module_info(path, rel):
    tree = ast.parse(path.read_text())
    mod = {"file": rel, "classes": [], "functions": [], "constants": [], "imports": []}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            mod["classes"].append(class_info(node))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            mod["functions"].append(func_info(node))
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                mod["constants"].append({"name": u(t), "line": node.lineno, "value": u(node.value)[:200]})
        elif isinstance(node, ast.AnnAssign):
            mod["constants"].append({"name": u(node.target), "line": node.lineno, "type": u(node.annotation), "value": u(node.value)[:200] if node.value is not None else None})
        elif isinstance(node, ast.ImportFrom):
            mod["imports"].append({"module": ("." * node.level) + (node.module or ""), "names": [a.name for a in node.names]})
        elif isinstance(node, ast.Import):
            mod["imports"].append({"module": None, "names": [a.name for a in node.names]})
    return mod

def main(root, out):
    root = Path(root); out = Path(out); out.mkdir(parents=True, exist_ok=True)
    mods = []
    for r in ROOTS:
        for p in sorted((root / r).rglob("*.py")):
            mods.append(module_info(p, str(p.relative_to(root))))
    (out / "inventory.json").write_text(json.dumps(mods, indent=1))
    lines = []
    for m in mods:
        if not (m["classes"] or m["functions"] or m["constants"]):
            continue
        lines.append(f"\n## {m['file']}")
        internal = [f"{i['module']}:{','.join(i['names'])}" for i in m["imports"] if i["module"] and (i["module"].startswith(("app", "asgp", ".")))]
        if internal:
            lines.append("imports: " + "; ".join(internal))
        for c in m["constants"]:
            lines.append(f"- const {c['name']} (L{c['line']}) = {c['value']}")
        for f in m["functions"]:
            dec = (" @" + " @".join(f["decorators"])) if f["decorators"] else ""
            lines.append(f"- {'async ' if f['async'] else ''}def {f['name']}({', '.join(f['args'])}) -> {f['returns']} (L{f['line']}){dec}")
        for c in m["classes"]:
            dec = (" @" + " @".join(c["decorators"])) if c["decorators"] else ""
            lines.append(f"### class {c['name']}({', '.join(c['bases'])}) (L{c['line']}){dec}")
            for a in c["attrs"]:
                t = f": {a['type']}" if a["type"] else ""
                v = f" = {a['value']}" if a["value"] is not None else ""
                lines.append(f"  - {a['name']}{t}{v} (L{a['line']})")
            for a in c["self_attrs"]:
                t = f": {a['type']}" if a["type"] else ""
                lines.append(f"  - self.{a['name']}{t} = {a['value']} (L{a['line']})")
            for f in c["methods"]:
                dec = (" @" + " @".join(f["decorators"])) if f["decorators"] else ""
                lines.append(f"  - {'async ' if f['async'] else ''}{f['name']}({', '.join(f['args'])}) -> {f['returns']} (L{f['line']}){dec}")
    (out / "inventory.md").write_text("\n".join(lines) + "\n")
    nc = sum(len(m["classes"]) for m in mods)
    print("modules", len(mods), "classes", nc)

if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
