"""Find literal resource reads missing from a Python wheel."""
import argparse
import ast
import json
import posixpath
import sys
import zipfile
import zlib
from collections import namedtuple


Read = namedtuple("Read", "line target directory", defaults=(False,))


def canonical(name):
    root, dot, rest = name.partition(".")
    if root == "importlib_resources":
        return "importlib.resources" + dot + rest
    return name


def literal(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def symbol(node, aliases):
    if isinstance(node, ast.Name):
        return aliases.get(node.id, "")
    if isinstance(node, ast.Attribute):
        return symbol(node.value, aliases) + "." + node.attr
    return ""


def resolve(node, source, aliases, packages):
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        base = resolve(node.value, source, aliases, packages)
        return posixpath.dirname(base) if base else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        base = resolve(node.left, source, aliases, packages)
        parts = [literal(node.right)]
    elif isinstance(node, ast.Call) and not node.keywords:
        name = symbol(node.func, aliases)
        if name == "pathlib.Path" and len(node.args) == 1:
            arg = node.args[0]
            if isinstance(arg, ast.Name) and arg.id == "__file__":
                return source
        if name == "importlib.resources.files" and len(node.args) == 1:
            arg = node.args[0]
            if isinstance(arg, ast.Name) and arg.id == "__package__":
                return posixpath.dirname(source)
            package = literal(arg)
            if package and package.split(".")[0] in packages:
                return package.replace(".", "/")
        if not isinstance(node.func, ast.Attribute):
            return None
        base = resolve(node.func.value, source, aliases, packages)
        if node.func.attr == "resolve" and not node.args:
            return base
        if node.func.attr == "with_name" and len(node.args) == 1 and base:
            base = posixpath.dirname(base)
        elif node.func.attr != "joinpath":
            return None
        parts = [literal(arg) for arg in node.args]
    else:
        return None
    if base is None or not parts or not all(
            p and not p.startswith("/") and "\\" not in p and ":" not in p for p in parts):
        return None
    result = posixpath.normpath(posixpath.join(base, *parts))
    return None if result == ".." or result.startswith("../") else result


def reads(tree, source, packages):
    aliases = {}
    statements = list(tree.body)
    for stmt in statements:
        if isinstance(stmt, ast.Try):
            statements.extend(stmt.body + stmt.orelse + stmt.finalbody)
            for handler in stmt.handlers:
                statements.extend(handler.body)
        if isinstance(stmt, ast.If):
            statements.extend(stmt.body)
            statements.extend(stmt.orelse)
        if isinstance(stmt, ast.Import):
            for item in stmt.names:
                root = item.name.split(".")[0]
                aliases[item.asname or root] = canonical(item.name if item.asname else root)
        elif isinstance(stmt, ast.ImportFrom) and not stmt.level:
            for item in stmt.names:
                aliases[item.asname or item.name] = canonical(f"{stmt.module}.{item.name}")
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        api = symbol(func, aliases)
        if api in ("importlib.resources.read_text", "importlib.resources.read_binary",
                   "importlib.resources.open_text", "importlib.resources.open_binary",
                   "pkgutil.get_data") and len(call.args) >= 2:
            anchor, resource = call.args[:2]
            package = literal(anchor)
            name = literal(resource)
            base = None
            if isinstance(anchor, ast.Name) and anchor.id == "__package__":
                base = posixpath.dirname(source)
            elif package and package.split(".")[0] in packages:
                base = package.replace(".", "/")
            if (base and name and not name.startswith("/") and "\\" not in name
                    and ".." not in name.split("/") and len(call.args) == 2):
                yield Read(call.lineno, posixpath.normpath(posixpath.join(base, name)))
            else:
                yield Read(call.lineno, None)
            continue
        directory = isinstance(func, ast.Attribute) and func.attr == "iterdir"
        if directory or (isinstance(func, ast.Attribute) and func.attr in ("read_text", "read_bytes")):
            target = func.value
        elif isinstance(func, ast.Name) and func.id == "open" and call.args:
            mode = next((kw.value for kw in call.keywords if kw.arg == "mode"), None)
            if len(call.args) > 1:
                mode = call.args[1]
            if mode is not None and literal(mode) is None:
                yield Read(call.lineno, None)
                continue
            if mode is not None and literal(mode) not in ("r", "rb", "rt"):
                continue
            target = call.args[0]
        else:
            continue
        yield Read(call.lineno, resolve(target, source, aliases, packages), directory)


def directory_index(members):
    directories = {"", "."}
    budget = 8 * 1024 * 1024
    for path in members:
        parent = posixpath.dirname(path)
        while parent not in directories:
            budget -= len(parent)
            if budget < 0:
                raise ValueError("Directory index too large")
            directories.add(parent)
            parent = posixpath.dirname(parent)
    return directories


def case_index(paths):
    folded = {}
    for path in sorted(paths):
        folded.setdefault(path.casefold(), []).append(path)
    return folded


def inspect_wheel(filename):
    report = dict(checked=0, unresolved=0, findings=[], skipped_sources=[])
    with zipfile.ZipFile(filename) as wheel:
        members = {}
        metadata = []
        for item in wheel.infolist():
            if item.is_dir():
                continue
            path = item.filename
            pieces = path.split("/")
            if any(p in ("", ".", "..") for p in pieces) or "\\" in path:
                raise ValueError("Invalid wheel path")
            if pieces[0].endswith(".dist-info"):
                if pieces[1:] == ["WHEEL"]:
                    metadata.append(pieces[0])
                continue
            if pieces[0].endswith(".data"):
                if len(pieces) < 3 or pieces[1] not in ("purelib", "platlib"):
                    continue
                path = "/".join(pieces[2:])
            if path in members:
                raise ValueError("Duplicate installed path")
            members[path] = item
        if len(metadata) != 1:
            raise ValueError("Expected one .dist-info/WHEEL")
        packages = {p.split("/")[0] for p in members if "/" in p}
        folded = case_index(members)
        directories = directory_cases = None
        budget = 64 * 1024 * 1024
        for source in sorted(members):
            if not source.endswith(".py"):
                continue
            item = members[source]
            if item.file_size > min(budget, 2 * 1024 * 1024):
                report["skipped_sources"].append(source)
                continue
            budget -= item.file_size
            try:
                tree = ast.parse(wheel.read(item))
            except (SyntaxError, ValueError, RecursionError):
                report["skipped_sources"].append(source)
                continue
            for line, target, directory in reads(tree, source, packages):
                if target is None:
                    report["unresolved"] += 1
                    continue
                report["checked"] += 1
                if directory and directories is None:
                    directories = directory_index(members)
                    directory_cases = case_index(directories)
                if target not in (directories if directory else members):
                    matches = (directory_cases if directory else folded).get(target.casefold(), [])
                    if directory:
                        target += "/"
                        matches = [path + "/" for path in matches]
                    report["findings"].append(dict(source=source, line=line, target=target,
                        rule="case" if matches else "missing", alternatives=matches))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--require-reads", action="store_true",
                        help="exit 2 when no resource reads could be resolved")
    args = parser.parse_args()
    try:
        result = inspect_wheel(args.wheel)
    except (OSError, zipfile.BadZipFile, ValueError, RuntimeError, EOFError, zlib.error) as exc:
        print(ascii(str(exc)), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for row in result["findings"]:
            print(f"{row['source']!a}:{row['line']} {row['rule']} {row['target']!a}",
                  ascii(row["alternatives"]))
        print("Checked:", result["checked"], "Unresolved:", result["unresolved"],
              "Skipped sources:", ascii(result["skipped_sources"]))
    if result["skipped_sources"] or (args.require_reads and not result["checked"]):
        return 2
    return int(bool(result["findings"]))


if __name__ == "__main__":
    sys.exit(main())
