"""Find literal resource reads missing from a Python wheel."""
import argparse
import ast
import gzip
import io
import json
import os
import posixpath
import re
import sys
import tarfile
import zipfile
import zlib
from collections import deque, namedtuple


Read = namedtuple("Read", "line target directory", defaults=(False,))
Layout = namedtuple("Layout", "roots members")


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


def anchor_root(anchor, source, layout):
    if isinstance(anchor, ast.Name) and anchor.id in ("__package__", "__name__"):
        return posixpath.dirname(source)
    name = literal(anchor)
    if not name or not all(part.isidentifier() for part in name.split(".")):
        return None
    path = name.replace(".", "/")
    if path + ".py" in layout.members and path + "/__init__.py" not in layout.members:
        return posixpath.dirname(path)
    return path if name.split(".")[0] in layout.roots else None


def files_root(call, source, layout):
    """Map a resources.files anchor to its directory in an installed wheel."""
    if not call.args and not call.keywords:
        return posixpath.dirname(source)
    if len(call.args) + len(call.keywords) != 1:
        return None
    if call.args:
        anchor = call.args[0]
    elif call.keywords[0].arg in ("anchor", "package"):
        anchor = call.keywords[0].value
    else:
        return None
    return anchor_root(anchor, source, layout)


def functional_target(call, api, source, layout):
    anchor, *resources = call.args
    if api == "pkgutil.get_data":
        if len(resources) != 1:
            return None
        package = literal(anchor)
        if isinstance(anchor, ast.Name) and anchor.id == "__package__":
            base = posixpath.dirname(source)
        elif package and package.split(".")[0] in layout.roots:
            base = package.replace(".", "/")
        else:
            return None
    else:
        # Older text APIs accepted positional encoding and errors.
        if (len(resources) > 1 and api.endswith("_text")
                and not any(k.arg == "encoding" for k in call.keywords)):
            return None
        base = anchor_root(anchor, source, layout)
    parts = [literal(part) for part in resources]
    if base is None or any(not p or p.startswith("/") or "\\" in p
                           or ".." in p.split("/") for p in parts):
        return None
    return posixpath.normpath(posixpath.join(base, *parts))


def resolve(node, source, aliases, layout, bindings):
    def path(expr):
        return resolve(expr, source, aliases, layout, bindings)

    if isinstance(node, ast.Name):
        return bindings.get(node)
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        base = path(node.value)
        return posixpath.dirname(base) if base else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        base = path(node.left)
        parts = [literal(node.right)]
    elif isinstance(node, ast.Call):
        name = symbol(node.func, aliases)
        if name == "importlib.resources.files":
            return files_root(node, source, layout)
        if node.keywords:
            return None
        if name in ("pathlib.Path", "os.path.dirname", "os.path.abspath") and len(node.args) == 1:
            arg = node.args[0]
            base = source if isinstance(arg, ast.Name) and arg.id == "__file__" else path(arg)
            if name == "os.path.dirname":
                return posixpath.dirname(base) if base else None
            return base
        if name == "os.path.join" and node.args:
            base = path(node.args[0])
            if len(node.args) == 1:
                return base
            parts = [literal(arg) for arg in node.args[1:]]
        else:
            if not isinstance(node.func, ast.Attribute):
                return None
            base = path(node.func.value)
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


def local_paths(tree, source, aliases, layout):
    """Bind resolved paths to individual use sites in each statement block."""
    bindings = {}
    for parent in ast.walk(tree):
        for _, suite in ast.iter_fields(parent):
            if not isinstance(suite, list) or not suite or not isinstance(suite[0], ast.stmt):
                continue
            known = {}
            if isinstance(parent, ast.With) and len(parent.items) == 1:
                item = parent.items[0]
                call = item.context_expr
                if (isinstance(item.optional_vars, ast.Name) and isinstance(call, ast.Call)
                        and symbol(call.func, aliases) == "importlib.resources.as_file"
                        and len(call.args) == 1 and not call.keywords):
                    path = resolve(call.args[0], source, aliases, layout, bindings)
                    if path is not None and len(path) <= 4096:
                        known[item.optional_vars.id] = path
            for stmt in suite:
                target = None
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                    target, expr = stmt.targets[0], stmt.value
                elif isinstance(stmt, ast.AnnAssign):
                    target, expr = stmt.target, stmt.value
                elif isinstance(stmt, (ast.Expr, ast.Return)):
                    expr = stmt.value
                elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                    expr = stmt.items[0].context_expr
                elif isinstance(stmt, ast.If) and all(
                        isinstance(s, (ast.Raise, ast.Return, ast.Pass, ast.Expr))
                        for s in stmt.body + stmt.orelse):
                    # Let simple guards pass unless an assignment expression intervenes.
                    expr = stmt
                else:
                    known.clear()
                    continue
                if expr is None or (target is not None and not isinstance(target, ast.Name)):
                    known.clear()
                    continue
                if known:
                    nodes = list(ast.walk(expr))
                    if any(isinstance(n, (ast.Lambda, ast.comprehension, ast.NamedExpr))
                           for n in nodes):
                        known.clear()
                        continue
                    for n in nodes:
                        if isinstance(n, ast.Name) and n.id in known:
                            bindings[n] = known[n.id]
                if target is not None:
                    known.pop(target.id, None)
                    value = resolve(expr, source, aliases, layout, bindings)
                    if value is not None and len(value) <= 4096:
                        known[target.id] = value
                if isinstance(stmt, (ast.With, ast.AsyncWith)):
                    known.clear()
    return bindings


def reads(tree, source, layout):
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
    bindings = local_paths(tree, source, aliases, layout)
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        api = symbol(func, aliases)
        if api in ("importlib.resources.read_text", "importlib.resources.read_binary",
                   "importlib.resources.open_text", "importlib.resources.open_binary",
                   "pkgutil.get_data") and len(call.args) >= 2:
            yield Read(call.lineno, functional_target(call, api, source, layout))
            continue
        directory = isinstance(func, ast.Attribute) and func.attr == "iterdir"
        if directory or (isinstance(func, ast.Attribute) and func.attr in ("read_text", "read_bytes")):
            target = func.value
        elif ((isinstance(func, ast.Name) and func.id == "open" and call.args)
              or (isinstance(func, ast.Attribute) and func.attr == "open")):
            if isinstance(func, ast.Attribute):
                path = resolve(func.value, source, aliases, layout, bindings)
                if path is None:  # Ignore unrelated methods, e.g. archive.open().
                    continue
                args = call.args
            else:
                path = resolve(call.args[0], source, aliases, layout, bindings)
                args = call.args[1:]
            mode = args[0] if args else next(
                (kw.value for kw in call.keywords if kw.arg == "mode"), None)
            if ((mode is not None and literal(mode) is None)
                    or any(kw.arg is None for kw in call.keywords)):
                yield Read(call.lineno, None)
            elif mode is None or literal(mode) in ("r", "rb", "rt"):
                yield Read(call.lineno, path)
            continue
        else:
            continue
        yield Read(call.lineno, resolve(target, source, aliases, layout, bindings), directory)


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


def source_archive(filename, read_setup=False, link_index=None):
    script = None
    limit = 64 * 1024 * 1024
    with gzip.open(filename, "rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Source archive exceeds 64 MiB uncompressed")
    paths = set()
    top = None
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        for index, item in enumerate(archive):
            if index >= 50000:
                raise ValueError("Too many source archive members")
            parts = item.name.split("/")
            if "\\" in item.name or any(p in ("", ".", "..") for p in parts):
                raise ValueError("Invalid source archive path")
            if top is None:
                top = parts[0]
            is_link = link_index is not None and item.issym()
            if parts[0] != top or not (item.isdir() or item.isreg() or is_link):
                raise ValueError("Expected one source tree with regular files and directories")
            name = "/".join(parts[1:])
            if link_index is not None:
                links, dirs = link_index
                if name in paths or name in links or name in dirs:
                    raise ValueError("Duplicate source member")
                if is_link:
                    if not name or len(item.linkname) > 4096:
                        raise ValueError("Invalid or oversized symbolic link")
                    links[name] = item.linkname
                elif item.isdir():
                    dirs.add(name)
            if item.isreg():
                if not name or name in paths:
                    raise ValueError("Invalid or duplicate source file")
                paths.add(name)
                if read_setup and name == "setup.py":
                    if not 0 <= item.size <= 1024 * 1024 or item.sparse is not None:
                        raise ValueError("Expected a regular setup.py up to 1 MiB")
                    script = archive.extractfile(item).read()
    if "PKG-INFO" not in paths:
        raise ValueError("Missing source PKG-INFO")
    return top, paths, script


def inspect_links(filename):
    links, dirs = {}, set()
    _, files, _ = source_archive(filename, link_index=(links, dirs))
    leaves = files | links.keys()
    dirs.update(directory_index(leaves | dirs))
    if leaves & dirs:
        raise ValueError("Source path is both a directory and a file")

    def resolve_link(name):
        parent = posixpath.dirname(name)
        pending = deque([posixpath.basename(name)])
        hops = 0
        budget = 16384
        while pending:
            part = pending.popleft()
            if part in ("", "."):
                continue
            if part == "..":
                if not parent:
                    return "link-external"
                parent = posixpath.dirname(parent)
                continue
            path = posixpath.join(parent, part)
            if path in links:
                hops += 1
                target = links[path]
                budget -= len(target)
                if hops > 40 or budget < 0:
                    return "link-limit"
                if not target or "\\" in target or re.match(r"^[A-Za-z]:", target):
                    return "link-invalid"
                if target.startswith("/"):
                    return "link-external"
                pending.extendleft(reversed(target.split("/")))
            elif path in dirs:
                parent = path
            elif path not in files:
                return "link-missing"
            elif pending:
                return "link-not-directory"
        return None

    findings = []
    for name in sorted(links):
        rule = resolve_link(name)
        if rule:
            findings.append(dict(source=name, line=None, rule=rule,
                                 target=links[name], alternatives=[]))
    return dict(checked=len(links), unresolved=0, skipped_sources=[], findings=findings)


def source_paths(filename, dist, root):
    prefix = "" if root == "." else root + "/"
    if root != "." and ("\\" in root or any(p in ("", ".", "..") for p in root.split("/"))):
        raise ValueError("Invalid source root")
    top, paths, _ = source_archive(filename)
    def identity(label):
        name, _, version = label.rpartition("-")
        return re.sub(r"[-_.]+", "-", name.lower()), version

    if identity(top) != identity(dist):
        raise ValueError("Source directory does not match wheel distribution and version")
    selected = {p[len(prefix):] for p in paths if p.startswith(prefix)}
    if not selected:
        raise ValueError("Empty source root")
    return selected


def setup_reads(tree):
    """Consider eagerly evaluated expressions at module level only."""
    aliases = {"open": "builtins.open"}
    known = {}
    layout = Layout(set(), set())
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for item in stmt.names:
                if isinstance(stmt, ast.Import):
                    name = item.asname or item.name.split(".")[0]
                    aliases[name] = item.name if item.asname else name
                else:
                    name = item.asname or item.name
                    aliases[name] = f"{stmt.module}.{item.name}"
                known.pop(name, None)
            continue
        if isinstance(stmt, ast.With):
            expr = stmt.items[0].context_expr
        elif isinstance(stmt, (ast.Expr, ast.Assign, ast.AnnAssign)):
            expr = stmt.value
        else:
            known.clear()
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                aliases.pop(stmt.name, None)
            continue
        if expr is None:
            continue
        nodes = list(ast.walk(expr))
        if any(isinstance(n, ast.NamedExpr) for n in nodes):
            known.clear()
            continue
        bindings = {n: known[n.id] for n in nodes if isinstance(n, ast.Name) and n.id in known}

        def path(node):
            return resolve(node, "root/setup.py", aliases, layout, bindings)

        pending = [expr]
        while pending:
            call = pending.pop()
            if isinstance(call, (ast.Lambda, ast.IfExp, ast.BoolOp, ast.ListComp, ast.SetComp,
                                 ast.DictComp, ast.GeneratorExp)):
                continue
            pending.extend(ast.iter_child_nodes(call))
            if not isinstance(call, ast.Call) or not call.args:
                continue
            if symbol(call.func, aliases) not in ("builtins.open", "codecs.open", "io.open"):
                continue
            mode = call.args[1] if len(call.args) > 1 else next(
                (kw.value for kw in call.keywords if kw.arg == "mode"), None)
            if (any(kw.arg is None for kw in call.keywords)
                    or (mode is not None and literal(mode) is None)):
                yield Read(call.lineno, None)
                continue
            if mode is not None and literal(mode) not in ("r", "rb", "rt"):
                continue
            target = literal(call.args[0])
            if target is None:
                absolute = path(call.args[0])
                if absolute and absolute.startswith("root/"):
                    target = absolute[5:]
            if (not target or target.startswith("/") or ":" in target or "\\" in target
                    or ".." in target.split("/")):
                target = None
            yield Read(call.lineno, posixpath.normpath(target) if target else None)
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            value = path(expr)
            for target in targets:
                if isinstance(target, ast.Name):
                    known.pop(target.id, None)
                    aliases.pop(target.id, None)
                    if value and len(value) <= 4096:
                        known[target.id] = value
                else:
                    known.clear()
        elif isinstance(stmt, ast.With):
            for node in ast.walk(stmt):
                if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                    known.pop(node.id, None)
                    aliases.pop(node.id, None)


def inspect_setup(filename):
    _, paths, script = source_archive(filename, read_setup=True)
    if script is None:
        raise ValueError("No root setup.py in source archive")
    try:
        tree = ast.parse(script, filename="setup.py")
    except (SyntaxError, ValueError) as exc:
        raise ValueError("Cannot parse setup.py") from exc
    folded = case_index(paths)
    report = dict(checked=0, unresolved=0, findings=[], skipped_sources=[])
    for line, target, _ in setup_reads(tree):
        if target is None:
            report["unresolved"] += 1
            continue
        report["checked"] += 1
        if target not in paths:
            matches = folded.get(target.casefold(), [])
            report["findings"].append(dict(source="setup.py", line=line, target=target,
                rule="case" if matches else "missing", alternatives=matches))
    return report


def required_markers(packages):
    targets = set()
    for package in packages:
        if not all(part.isidentifier() for part in package.split(".")):
            raise ValueError("Expected a dotted import package name")
        targets.add(package.replace(".", "/") + "/py.typed")
    return sorted(targets)


def wheel_layout(wheel):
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
    return metadata[0], members


def inspect_scripts(filename, commands):
    """Resolve requested launcher modules against this wheel only."""
    import configparser
    from importlib.machinery import EXTENSION_SUFFIXES

    parser = configparser.ConfigParser(interpolation=None, delimiters=("=",))
    parser.optionxform = str
    with zipfile.ZipFile(filename) as wheel:
        info, members = wheel_layout(wheel)
        entries = [item for item in wheel.infolist()
                   if item.filename == info + "/entry_points.txt"]
        if len(entries) > 1 or (entries and entries[0].file_size > 1024 * 1024):
            raise ValueError("Duplicate or oversized entry_points.txt")
        if entries:
            try:
                parser.read_string(wheel.read(entries[0]).decode("utf-8"))
            except configparser.Error:
                raise ValueError("Cannot parse entry_points.txt") from None
            if parser.defaults():
                raise ValueError("Unexpected defaults in entry_points.txt")

    report = dict(checked=0, matches=[], findings=[])
    for name in sorted(set(commands)):
        if not name.strip():
            raise ValueError("Expected a nonempty command")
        report["checked"] += 1
        groups = [g for g in ("console_scripts", "gui_scripts")
                  if parser.has_option(g, name)]
        if len(groups) != 1:
            rule = "ambiguous-script" if groups else "missing-script"
            report["findings"].append(dict(command=name, rule=rule))
            continue
        group = groups[0]
        value = parser.get(group, name).partition("[")[0]
        module, _, attr = (part.strip() for part in value.partition(":"))
        if not all(p.isidentifier() for p in module.split(".") + attr.split(".")):
            report["findings"].append(dict(command=name, rule="invalid-script-target"))
            continue
        stem = module.replace(".", "/")
        path = next((base + ext for base in (stem + "/__init__", stem)
                     for ext in [*EXTENSION_SUFFIXES, ".py", ".pyc"]
                     if base + ext in members), None)
        row = dict(command=name, group=group, module=module)
        if path is None:
            report["findings"].append(dict(row, rule="missing-script-module"))
        else:
            report["matches"].append(dict(row, path=path))
    return report


def inspect_extensions(filename, modules):
    """Check the installed paths for this interpreter without loading binaries."""
    from importlib.machinery import EXTENSION_SUFFIXES

    if not EXTENSION_SUFFIXES:
        raise ValueError("Interpreter has no extension suffixes")
    with zipfile.ZipFile(filename) as wheel:
        _, members = wheel_layout(wheel)
    report = dict(checked=0, suffixes=list(EXTENSION_SUFFIXES), matches=[], findings=[])
    for module in sorted(set(modules)):
        if not all(part.isidentifier() for part in module.split(".")):
            raise ValueError("Expected a dotted extension module name")
        report["checked"] += 1
        stem = module.replace(".", "/")
        stems = (stem + "/__init__", stem)
        selected = next((base + suffix for base in stems for suffix in EXTENSION_SUFFIXES
                         if base + suffix in members), None)
        if selected is not None:
            if members[selected].file_size:
                report["matches"].append(dict(module=module, path=selected))
            else:
                report["findings"].append(dict(module=module, rule="empty-extension",
                                               path=selected, alternatives=[]))
            continue
        alternatives = sorted(path for path in members
                              if path.lower().endswith((".pyd", ".so"))
                              and any(path.startswith(base + ".") and "/" not in path[len(base):]
                                      for base in stems))
        rule = "extension-suffix" if alternatives else "missing-extension"
        report["findings"].append(dict(module=module, rule=rule, path=None,
                                       alternatives=alternatives))
    return report


def inspect_licenses(filename):
    """Enforce an opt-in policy on PEP 639 wheel headers and text."""
    from email.parser import HeaderParser

    with zipfile.ZipFile(filename) as wheel:
        info, _ = wheel_layout(wheel)
        prefix = info + "/licenses/"
        metadata = info + "/METADATA"
        files = {}
        for item in wheel.infolist():
            path = item.filename
            if path == metadata or (path.startswith(prefix) and not item.is_dir()):
                if item.orig_filename != path or path in files:
                    raise ValueError("Ambiguous license or metadata path")
                files[path] = item

        def read(path):
            if (files[path].external_attr >> 16) & 0o170000 not in (0, 0o100000):
                raise ValueError("Expected regular metadata and license files")
            if files[path].file_size > 8 * 1024 * 1024:
                raise ValueError("Metadata or license exceeds 8 MiB")
            return wheel.read(files[path]).decode("utf-8")

        if metadata not in files:
            raise ValueError("Missing METADATA")
        headers = HeaderParser().parsestr(read(metadata))
        versions = headers.get_all("Metadata-Version", [])
        if headers.defects or len(versions) != 1 or not re.fullmatch(r"2\.[0-9]+", versions[0]):
            raise ValueError("Expected well-formed 2.x metadata")
        if int(versions[0][2:]) < 4:
            raise ValueError("License checks require Metadata-Version 2.4 or newer")
        targets = set()
        for raw in headers.get_all("License-File", []):
            target = re.sub(r"\r?\n(?=[ \t])", "", raw).strip()
            if (any(part in ("", ".", "..") for part in target.split("/"))
                    or "\\" in target or re.match("[A-Za-z]:", target)
                    or any(ord(c) < 32 for c in target)):
                raise ValueError("Invalid License-File path")
            targets.add(target)
        findings = []
        if not targets:
            findings.append({"rule": "no-license-declaration", "target": None})
        for target in sorted(targets):
            path = prefix + target
            if path not in files:
                rule = "missing-license"
            else:
                try:
                    if read(path).lstrip("\ufeff").strip():
                        continue
                    rule = "empty-license"
                except UnicodeDecodeError:
                    rule = "invalid-license-utf8"
            findings.append({"rule": rule, "target": target})
        return {"checked": len(targets), "findings": findings}


def compare_stubs(filename, baseline):
    if os.path.samefile(filename, baseline):
        raise ValueError("Use a separate reference wheel")

    def inventory(path):
        with zipfile.ZipFile(path) as wheel:
            info, members = wheel_layout(wheel)
            return info, {name for name in members if name.endswith(".pyi")}

    expected_info, expected = inventory(baseline)
    info, actual = inventory(filename)
    if info != expected_info:
        raise ValueError("Expected matching .dist-info directory names")
    if not expected:
        raise ValueError("Reference contains no .pyi files")
    return dict(reference=len(expected), current=len(actual),
                missing=sorted(expected - actual), extra=sorted(actual - expected))


def check_partial(wheel, info, members, packages, report):
    roots = sorted(set(packages))
    report["partial_checked"] = len(roots)
    stub_roots = {path.split("/", 1)[0] for path in members
                  if "/" in path and path.endswith(".pyi")}
    for package in roots:
        if not package.isidentifier():
            raise ValueError("Expected a top-level import name for --require-partial")
        root = package + "-stubs"
        target = root + "/py.typed"
        marker = members.get(target)
        if marker is None:
            rule = "partial-missing"
        elif marker.file_size not in (8, 9) or wheel.read(marker) not in (
                b"partial\n", b"partial\r\n"):
            rule = "partial-content"
        elif root not in stub_roots:
            rule = "partial-no-stubs"
        else:
            continue
        report["findings"].append(dict(source=info + "/WHEEL", line=None,
            target=target, rule=rule, alternatives=[]))


def inspect_django(filename, package, required=()):
    """Check the conventional Python source layout used by Django's migration loader."""
    def visible(name):
        return (bool(name) and name[0] not in "_~" and
                not any(c in name for c in (".", "/", "\\", "\0")))

    if not all(part.isidentifier() for part in package.split(".")):
        raise ValueError("Expected a dotted Django migration package")
    if not all(visible(name) for name in required):
        raise ValueError("Expected a discoverable migration module name without .py")
    prefix = package.replace(".", "/") + "/"
    with zipfile.ZipFile(filename) as wheel:
        _, members = wheel_layout(wheel)
    folded = case_index(members)
    findings = []

    def missing(rule, target):
        findings.append(dict(rule=rule, target=target, alternatives=folded.get(target.casefold(), [])))

    marker = prefix + "__init__.py"
    if marker not in members:
        missing("missing-migration-marker", marker)
    modules = set()
    for path in members:
        if not path.startswith(prefix) or not path.endswith(".py"):
            continue
        name = path[len(prefix):-3]
        if visible(name) and prefix + name + "/__init__.py" not in members:
            modules.add(name)
    if not modules:
        missing("no-migration-modules", prefix)
    for name in sorted(set(required) - modules):
        missing("missing-migration-module", prefix + name + ".py")
    return dict(package=package, modules=sorted(modules), findings=findings)


def migration_ids(data, path):
    """Read conventional module-level declarations without loading a revision."""
    values = {}
    try:
        tree = ast.parse(data)
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
            elif isinstance(node, ast.AnnAssign):
                target = node.target
            else:
                continue
            if not isinstance(target, ast.Name) or target.id not in (
                    "revision", "down_revision", "depends_on", "branch_labels"):
                continue
            if target.id in values:
                raise ValueError
            values[target.id] = ast.literal_eval(node.value)
        rev = values["revision"]
        if not isinstance(rev, str) or not rev:
            raise ValueError

        def names(value):
            if value is None:
                return ()
            if isinstance(value, str):
                value = (value,)
            if not isinstance(value, (tuple, list)) or not all(
                    isinstance(v, str) and v for v in value):
                raise ValueError
            return tuple(value)

        return (rev, names(values["down_revision"]), names(values.get("depends_on")),
                names(values.get("branch_labels")))
    except (KeyError, ValueError, TypeError, RecursionError, SyntaxError) as exc:
        raise ValueError(f"Unsupported migration declarations in {path!a}") from exc


def inspect_alembic(filename, root, required=(), single=False):
    from graphlib import CycleError, TopologicalSorter

    root = root.removesuffix("/")
    if "\\" in root or any(p in ("", ".", "..") for p in root.split("/")) or "" in required:
        raise ValueError("Expected an installed migration directory and nonempty head IDs")
    env = root + "/env.py"
    prefix = root + "/versions/"
    findings = []
    revisions = {}
    dependencies = {}
    labels = {}
    sources = {}
    budget = 32 * 1024 * 1024
    with zipfile.ZipFile(filename) as wheel:
        _, members = wheel_layout(wheel)
        if env not in members:
            findings.append(dict(rule="missing-env", source=None, target=env))
        for path in sorted(members):
            if not path.startswith(prefix):
                continue
            name = path[len(prefix):]
            if "/" in name or not name.endswith(".py") or name.startswith(("__init__", ".#")):
                continue
            item = members[path]
            if item.file_size > min(budget, 2 * 1024 * 1024):
                raise ValueError("Migration scan limit exceeded")
            budget -= item.file_size
            rev, parents, deps, branches = migration_ids(wheel.read(item), path)
            if rev in revisions:
                findings.append(dict(rule="duplicate-revision", source=path, target=rev))
                continue
            sources[rev] = path
            revisions[rev] = parents
            dependencies[rev] = deps
            for label in sorted(set(branches)):
                if label in labels:
                    findings.append(dict(rule="duplicate-label", source=path, target=label))
                labels[label] = rev
    if not revisions:
        findings.append(dict(rule="missing-revisions", source=None, target=prefix))
    for label in sorted(labels.keys() & revisions.keys()):
        findings.append(dict(rule="duplicate-label", source=sources[labels[label]], target=label))
    heads = set(revisions)
    graph = {}
    for rev, parents in revisions.items():
        heads.difference_update(parents)
        for parent in parents:
            if parent not in revisions:
                findings.append(dict(rule="missing-parent", source=sources[rev], target=parent))
        # Dependencies affect upgrade order but only down_revision consumes a head.
        graph[rev] = list(parents)
        for dep in dependencies[rev]:
            target = labels.get(dep, dep)
            if target not in revisions:
                findings.append(dict(rule="missing-dependency", source=sources[rev], target=dep))
            else:
                graph[rev].append(target)
    if single and len(heads) > 1:
        findings.append(dict(rule="multiple-heads", source=None, target=sorted(heads)))
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        cycle = exc.args[1]
        findings.append(dict(rule="revision-cycle", source=sources[cycle[0]], target=cycle))
    for rev in sorted(set(required) - heads):
        findings.append(dict(rule="expected-head", source=None, target=rev))
    return dict(revisions=len(revisions), heads=sorted(heads), findings=findings)


def inspect_vite(filename, root, manifest=".vite/manifest.json", entries=()):
    """Check a Vite client manifest using installed wheel paths only."""
    def path(value):
        if (not isinstance(value, str) or "\\" in value or "\0" in value or
                any(p in ("", ".", "..") for p in value.split("/"))):
            raise ValueError("Expected a relative Vite output path")
        return value

    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("Duplicate Vite manifest key")
            obj[key] = value
        return obj

    base = path(root.removesuffix("/")) + "/"
    source = base + path(manifest)
    findings = []
    report = dict(manifest=source, chunks=0, checked=0, findings=findings)
    budget = 8 * 1024 * 1024

    def finding(chunk, field, rule, target, alternatives):
        nonlocal budget
        budget -= len(chunk or "") + len(target) + sum(map(len, alternatives)) + 128
        if budget < 0:
            raise ValueError("Too many Vite diagnostics")
        findings.append(dict(chunk=chunk, field=field, target=target,
                             rule=rule, alternatives=alternatives))

    with zipfile.ZipFile(filename) as wheel:
        _, members = wheel_layout(wheel)
        folded = case_index(members)

        def check(target, chunk, field):
            report["checked"] += 1
            if target in members:
                return True
            alternatives = folded.get(target.casefold(), [])
            finding(chunk, field, "vite-case" if alternatives else "vite-missing",
                    target, alternatives)
            return False

        if not check(source, None, "manifest"):
            return report
        if members[source].file_size > 4 * 1024 * 1024:
            raise ValueError("Vite manifest exceeds 4 MiB")
        try:
            data = json.loads(wheel.read(members[source]).decode("utf8"), object_pairs_hook=unique)
        except RecursionError as exc:
            raise ValueError("Vite manifest nesting too deep") from exc
    if not isinstance(data, dict) or not data:
        raise ValueError("Expected a nonempty Vite client manifest")
    report["chunks"] = len(data)

    def reference(key, chunk, field):
        if not isinstance(key, str) or not key:
            raise ValueError("Expected a Vite manifest key")
        if key not in data:
            finding(chunk, field, "vite-key-missing", key, [])

    for key in sorted(set(entries)):
        reference(key, None, "entry")
    for key, chunk in data.items():
        if not key or not isinstance(chunk, dict):
            raise ValueError("Invalid Vite chunk")
        check(base + path(chunk.get("file")), key, "file")
        for field in ("css", "assets", "imports", "dynamicImports"):
            values = chunk.get(field, [])
            if not isinstance(values, list):
                raise ValueError("Expected a list for " + field)
            for value in values:
                if field in ("css", "assets"):
                    check(base + path(value), key, field)
                else:
                    reference(value, key, field)
    return report


def inspect_jinja(filename, root, entries, static=None):
    """Follow default Jinja loader references without importing or rendering the app."""
    try:
        from jinja2 import Environment, TemplateSyntaxError, nodes
    except ImportError as exc:
        raise ValueError("Install Jinja2 3.1 for --jinja-root") from exc

    def directory(value):
        value = value.removesuffix("/")
        if "\\" in value or any(p in ("", ".", "..") for p in value.split("/")):
            raise ValueError("Expected an installed directory")
        return value

    root = directory(root)
    if not entries:
        raise ValueError("Expected at least one template entry")
    env = Environment()
    report = dict(templates=0, checked=0, dynamic=[], findings=[])
    if static is not None:
        static = directory(static)
        report["assets"] = 0
    pending = deque()
    seen = set()
    budget = 32 * 1024 * 1024
    with zipfile.ZipFile(filename) as wheel:
        _, members = wheel_layout(wheel)
        folded = case_index(members)

        def follow(source, line, choices, optional=False, asset=False):
            report["checked"] += 1
            targets = []
            for name in choices:
                parts = name.split("/")
                if "\\" in name or ".." in parts or "\0" in name:
                    raise ValueError("Unsupported Jinja template path " + ascii(name))
                if asset and any(p in ("", ".") for p in parts):
                    raise ValueError("Expected a relative static filename")
                target = (static if asset else root) + "/" + "/".join(p for p in parts if p not in ("", "."))
                if target in members:
                    if not asset and target not in seen:
                        seen.add(target)
                        pending.append(target)
                    return
                targets.append(target)
            if not optional:
                alternatives = sorted({p for name in targets for p in folded.get(name.casefold(), [])})
                report["findings"].append(dict(source=source, line=line, targets=targets,
                    rule=("static" if asset else "template") + ("-case" if alternatives else "-missing"),
                    alternatives=alternatives))

        for name in sorted(set(entries)):
            if not name:
                raise ValueError("Empty template entry")
            follow(None, None, [name])
        while pending:
            path = pending.popleft()
            item = members[path]
            if item.file_size > min(budget, 2 * 1024 * 1024) or report["templates"] >= 4096:
                raise ValueError("Template scan limit exceeded")
            budget -= item.file_size
            report["templates"] += 1
            try:
                tree = env.parse(wheel.read(item).decode("utf8"), name=path)
                refs = tree.find_all((nodes.Include, nodes.Extends, nodes.Import, nodes.FromImport))
                for ref in refs:
                    expr = ref.template
                    include = isinstance(ref, nodes.Include)
                    values = [expr]
                    if include and isinstance(expr, (nodes.List, nodes.Tuple)):
                        values = expr.items
                    if not all(isinstance(v, nodes.Const) and isinstance(v.value, str) for v in values):
                        report["dynamic"].append(dict(source=path, line=ref.lineno))
                        continue
                    follow(path, ref.lineno, [v.value for v in values], include and ref.ignore_missing)
                if static is not None:
                    for call in tree.find_all(nodes.Call):
                        if not isinstance(call.node, nodes.Name) or call.node.name != "url_for":
                            continue
                        kwargs = {kw.key: kw.value for kw in call.kwargs}
                        endpoint = call.args[0] if call.args else kwargs.get("endpoint")
                        if isinstance(endpoint, nodes.Const) and endpoint.value != "static":
                            continue
                        name = kwargs.get("filename")
                        if (not isinstance(endpoint, nodes.Const) or
                                not isinstance(name, nodes.Const) or not isinstance(name.value, str)):
                            report["dynamic"].append(dict(source=path, line=call.lineno))
                            continue
                        report["assets"] += 1
                        follow(path, call.lineno, [name.value], asset=True)
            except TemplateSyntaxError as exc:
                raise ValueError(f"Template syntax error in {path!a} at line {exc.lineno}") from exc
            except RecursionError as exc:
                raise ValueError("Template nesting too deep") from exc
    return report


def check_source_trees(members, sources, roots, report):
    from bisect import bisect_left

    paths = sorted(members)
    prefixes = set()
    for root in roots:
        root = root.removesuffix("/")
        if "\\" in root or any(part in ("", ".", "..") for part in root.split("/")):
            raise ValueError("Expected a relative installed directory")
        prefixes.add(root + "/")

    folded = case_index(sources)
    checked = 0
    previous = None
    for prefix in sorted(prefixes):
        start = bisect_left(paths, prefix)
        if start == len(paths) or not paths[start].startswith(prefix):
            raise ValueError("No wheel files under " + ascii(prefix))
        if previous and prefix.startswith(previous):
            continue
        previous = prefix
        for index in range(start, len(paths)):
            path = paths[index]
            if not path.startswith(prefix):
                break
            checked += 1
            if path not in sources:
                alternatives = folded.get(path.casefold(), [])
                report["findings"].append(dict(
                    source=path, line=None, target=path, alternatives=alternatives,
                    rule="sdist-tree-case" if alternatives else "sdist-tree-missing"))
    report["sdist_tree_checked"] = checked
    report["sdist_checked"] += checked


def inspect_wheel(filename, sdist=None, source_root=".", require_typed=(), require_partial=(),
                  sdist_stubs=False, sdist_trees=()):
    if sdist_trees and sdist is None:
        raise ValueError("--sdist-tree requires --sdist")
    if sdist_stubs and sdist is None:
        raise ValueError("--sdist-stubs requires --sdist")
    report = dict(checked=0, unresolved=0, findings=[], skipped_sources=[])
    with zipfile.ZipFile(filename) as wheel:
        info, members = wheel_layout(wheel)
        sources = None
        source_dirs = None
        if sdist is not None:
            sources = source_paths(sdist, info[:-len(".dist-info")], source_root)
            report["sdist_checked"] = 0

            def compare(source, line, target, directory=False):
                nonlocal source_dirs
                report["sdist_checked"] += 1
                if directory and source_dirs is None:
                    source_dirs = directory_index(sources)
                if target not in (source_dirs if directory else sources):
                    report["findings"].append(dict(source=source, line=line,
                        target=target + ("/" if directory else ""),
                        rule="sdist-missing", alternatives=[]))

            for source in sorted(members):
                if posixpath.basename(source) == "py.typed":
                    compare(source, None, source)
            if sdist_trees:
                check_source_trees(members, sources, sdist_trees, report)
            if sdist_stubs:
                stubs = sorted(path for path in members if path.endswith(".pyi"))
                if not stubs:
                    raise ValueError("Wheel contains no .pyi files")
                report["sdist_stubs_checked"] = len(stubs)
                report["sdist_checked"] += len(stubs)
                by_case = case_index(sources)
                for path in stubs:
                    if path not in sources:
                        alternatives = by_case.get(path.casefold(), [])
                        report["findings"].append(dict(
                            source=path, line=None, target=path, alternatives=alternatives,
                            rule="sdist-stub-case" if alternatives else "sdist-stub-missing"))
        layout = Layout({p.split("/")[0] for p in members if "/" in p}, members)
        folded = case_index(members)
        if require_partial:
            check_partial(wheel, info, members, require_partial, report)
        if require_typed:
            markers = required_markers(require_typed)
            report["markers_checked"] = len(markers)
            for target in markers:
                if target in members:
                    continue
                alternatives = sorted(folded.get(target.casefold(), []))
                if "py.typed" in members:
                    alternatives.append("py.typed")
                rule = "marker-case" if folded.get(target.casefold()) else "marker-missing"
                report["findings"].append(dict(source=info + "/WHEEL", line=None,
                    target=target, rule=rule, alternatives=alternatives))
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
                candidates = list(reads(tree, source, layout))
            except (SyntaxError, ValueError, RecursionError):
                report["skipped_sources"].append(source)
                continue
            for line, target, directory in candidates:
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
                elif sources is not None:
                    compare(source, line, target, directory)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", metavar="ARCHIVE")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--django-migrations", metavar="PACKAGE",
                       help="check a populated Django migrations package in a wheel")
    parser.add_argument("--django-require", action="append", metavar="NAME",
                        help="require a migration module by name without .py (repeatable)")
    modes.add_argument("--alembic-root", metavar="DIR", help="installed Alembic script directory")
    parser.add_argument("--alembic-single-head", action="store_true",
                        help="reject multiple Alembic heads for upgrade head deployments")
    parser.add_argument("--alembic-head", action="append", metavar="ID",
                        help="require a specific Alembic head (repeatable)")
    modes.add_argument("--vite-root", metavar="DIR", help="installed Vite output directory")
    parser.add_argument("--vite-manifest", metavar="PATH", help="manifest relative to --vite-root")
    parser.add_argument("--vite-entry", action="append", metavar="KEY",
                        help="require a Vite manifest key (repeatable)")
    modes.add_argument("--jinja-root", metavar="DIR",
                       help="follow Jinja references under an installed wheel directory")
    parser.add_argument("--flask-static", metavar="DIR",
                        help="check Flask static URL filenames under DIR with --jinja-root")
    parser.add_argument("--jinja-entry", action="append", metavar="NAME",
                        help="template name relative to --jinja-root (repeatable)")
    modes.add_argument("--require-script", action="append", metavar="COMMAND",
                       help="require a console or GUI entry and module in this wheel (repeatable)")
    modes.add_argument("--require-extension", action="append", metavar="IMPORT",
                       help="require an extension path for this interpreter (repeatable)")
    modes.add_argument("--require-license-files", action="store_true",
                       help="require declared PEP 639 license texts in a wheel")
    modes.add_argument("--compare-stubs", metavar="REFERENCE",
                       help="compare installed .pyi paths with a reference wheel")
    modes.add_argument("--sdist-links", action="store_true",
                       help="check symbolic links inside a source .tar.gz")
    modes.add_argument("--setup-reads", action="store_true",
                        help="check root setup.py reads in a source .tar.gz instead of a wheel")
    modes.add_argument("--sdist", help="compare wheel resources and py.typed with a .tar.gz")
    parser.add_argument("--sdist-tree", action="append", default=[], metavar="DIR",
                        help="require every wheel path under installed DIR in the sdist (repeatable)")
    parser.add_argument("--sdist-stubs", action="store_true",
                        help="also require wheel .pyi paths in the source distribution")
    parser.add_argument("--source-root", help="package parent inside sdist, e.g. src (default .)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--require-partial", action="append", default=[], metavar="IMPORT",
                        help="require partial marker and .pyi in IMPORT-stubs (repeatable)")
    parser.add_argument("--require-typed", action="append", default=[], metavar="PACKAGE",
                        help="require exact py.typed at a dotted import package (repeatable)")
    parser.add_argument("--require-reads", action="store_true",
                        help="exit 2 when no resource reads could be resolved")
    args = parser.parse_args()
    try:
        if args.sdist_tree and not args.sdist:
            parser.error("--sdist-tree requires --sdist")
        if args.sdist_stubs and not args.sdist:
            parser.error("--sdist-stubs requires --sdist")
        if args.source_root is not None and not args.sdist:
            parser.error("--source-root requires --sdist")
        if args.flask_static is not None and args.jinja_root is None:
            parser.error("--flask-static requires --jinja-root")
        if args.jinja_entry and args.jinja_root is None:
            parser.error("--jinja-entry requires --jinja-root")
        if args.vite_root is None and (args.vite_manifest is not None or args.vite_entry):
            parser.error("--vite-manifest and --vite-entry require --vite-root")
        if (args.alembic_head or args.alembic_single_head) and args.alembic_root is None:
            parser.error("Alembic head checks require --alembic-root")
        if args.django_require and args.django_migrations is None:
            parser.error("--django-require needs --django-migrations")
        if args.django_migrations is not None:
            if args.require_typed or args.require_partial or args.require_reads:
                parser.error("use --django-migrations separately from Python checks")
            result = inspect_django(args.wheel, args.django_migrations, args.django_require or [])
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                for row in result["findings"]:
                    print(row["rule"], ascii(row["target"]), ascii(row["alternatives"]))
                print("Migration modules:", len(result["modules"]))
            return int(bool(result["findings"]))
        if args.alembic_root is not None:
            if args.require_typed or args.require_partial or args.require_reads:
                parser.error("use --alembic-root separately from Python checks")
            result = inspect_alembic(args.wheel, args.alembic_root, args.alembic_head or [],
                                      args.alembic_single_head)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                for row in result["findings"]:
                    print(row["rule"], ascii(row["source"]), ascii(row["target"]))
                print("Revisions:", result["revisions"], "Heads:", ascii(result["heads"]))
            return int(bool(result["findings"]))
        if args.vite_root is not None:
            if args.require_typed or args.require_partial or args.require_reads:
                parser.error("use --vite-root separately from Python checks")
            manifest = ".vite/manifest.json" if args.vite_manifest is None else args.vite_manifest
            result = inspect_vite(args.wheel, args.vite_root, manifest, args.vite_entry or [])
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                for row in result["findings"]:
                    print(row["rule"], ascii(row["chunk"]), row["field"],
                          ascii(row["target"]), ascii(row["alternatives"]))
                print("Chunks:", result["chunks"], "File checks:", result["checked"])
            return int(bool(result["findings"]))
        if args.jinja_root is not None:
            if args.require_typed or args.require_partial or args.require_reads or not args.jinja_entry:
                parser.error("use --jinja-root with --jinja-entry and optionally --json")
            result = inspect_jinja(args.wheel, args.jinja_root, args.jinja_entry, args.flask_static)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                for row in result["findings"]:
                    print(row["rule"], ascii(row["source"]), row["line"],
                          ascii(row["targets"]), ascii(row["alternatives"]))
                for row in result["dynamic"]:
                    print("dynamic", ascii(row["source"]), row["line"])
                if "assets" in result:
                    print("Static references:", result["assets"])
                print("Templates:", result["templates"], "Checks:", result["checked"])
            return 2 if result["dynamic"] else int(bool(result["findings"]))
        if args.require_script:
            if args.require_typed or args.require_partial or args.require_reads:
                parser.error("use --require-script alone or with --json")
            result = inspect_scripts(args.wheel, args.require_script)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                for row in result["findings"]:
                    print(row["rule"], ascii(row["command"]), ascii(row.get("module")))
                print("Scripts checked:", result["checked"])
            return int(bool(result["findings"]))
        if args.require_extension:
            if args.require_typed or args.require_partial or args.require_reads:
                parser.error("use --require-extension alone or with --json")
            result = inspect_extensions(args.wheel, args.require_extension)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print("Interpreter suffixes:", ascii(result["suffixes"]))
                for row in result["matches"]:
                    print("found", ascii(row["module"]), ascii(row["path"]))
                for row in result["findings"]:
                    print(row["rule"], ascii(row["module"]),
                          ascii(row["path"] or row["alternatives"]))
                print("Extensions checked:", result["checked"])
            return int(bool(result["findings"]))
        if args.require_license_files:
            if args.require_typed or args.require_partial or args.require_reads:
                parser.error("use --require-license-files alone or with --json")
            result = inspect_licenses(args.wheel)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                for row in result["findings"]:
                    print(row["rule"], ascii(row["target"]))
                print("License files checked:", result["checked"])
            return int(bool(result["findings"]))
        if args.compare_stubs is not None:
            if args.require_typed or args.require_partial or args.require_reads:
                parser.error("use --compare-stubs without marker or resource checks")
            result = compare_stubs(args.wheel, args.compare_stubs)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print("Reference stubs", result["reference"], "current", result["current"])
                for label in ("missing", "extra"):
                    for path in result[label]:
                        print(label, ascii(path))
            return int(bool(result["missing"] or result["extra"]))
        if args.require_partial and (args.sdist_links or args.setup_reads):
            parser.error("--require-partial requires a wheel")
        if args.require_typed and (args.sdist_links or args.setup_reads):
            parser.error("--require-typed requires a wheel")
        root = "." if args.source_root is None else args.source_root
        if args.sdist_links:
            if args.require_reads:
                parser.error("--require-reads does not apply to --sdist-links")
            result = inspect_links(args.wheel)
        elif args.setup_reads:
            result = inspect_setup(args.wheel)
        else:
            result = inspect_wheel(args.wheel, args.sdist, root, args.require_typed,
                                   args.require_partial, args.sdist_stubs, args.sdist_tree)
    except (OSError, zipfile.BadZipFile, ValueError, RuntimeError, EOFError, zlib.error,
            tarfile.TarError, OverflowError) as exc:
        print(ascii(str(exc)), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for row in result["findings"]:
            location = "" if row["line"] is None else f":{row['line']}"
            print(f"{row['source']!a}{location} {row['rule']} {row['target']!a}",
                  ascii(row["alternatives"]))
        if args.require_typed:
            print("Marker checks:", result["markers_checked"])
        if args.require_partial:
            print("Partial stub checks:", result["partial_checked"])
        if args.sdist:
            print("Source checks:", result["sdist_checked"])
        if args.sdist_tree:
            print("Source tree checks:", result["sdist_tree_checked"])
        if args.sdist_stubs:
            print("Source stub checks:", result["sdist_stubs_checked"])
        print("Checked:", result["checked"], "Unresolved:", result["unresolved"],
              "Skipped sources:", ascii(result["skipped_sources"]))
    if result["skipped_sources"] or (args.require_reads and not result["checked"]):
        return 2
    return int(bool(result["findings"]))


if __name__ == "__main__":
    sys.exit(main())
