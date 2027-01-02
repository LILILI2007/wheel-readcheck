import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile

from readcheck import inspect_links, inspect_setup, inspect_wheel


def build(folder, code, extras=None):
    wheel = Path(folder) / "samplekit-1.0-py3-none-any.whl"
    info = "samplekit-1.0.dist-info/"
    files = {
        info + "WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        info + "METADATA": "Metadata-Version: 2.1\nName: samplekit\nVersion: 1.0\n",
        "samplekit/__init__.py": code,
    }
    files.update(extras or {})
    files[info + "RECORD"] = "".join(name + ",,\n" for name in files) + info + "RECORD,,\n"
    with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return wheel


class DjangoTests(unittest.TestCase):
    def scan(self, names, required=(), package="pkg.migrations"):
        from readcheck import inspect_django
        extras = {"pkg/migrations/" + name: "raise RuntimeError()" for name in names}
        with tempfile.TemporaryDirectory() as folder:
            return inspect_django(build(folder, "", extras), package, required)

    def test_marker(self):
        result = self.scan(["0001_initial.py", "__Init__.py"])
        self.assertEqual(result["findings"], [dict(rule="missing-migration-marker",
                         target="pkg/migrations/__init__.py",
                         alternatives=["pkg/migrations/__Init__.py"])])
        self.assertFalse(self.scan(["__init__.py", "0001_initial.py"], ["0001_initial"])["findings"])

    def test_exclusions(self):
        files = ["__init__.py", "_helpers.py", "~backup.py", "a.b.py", "sub/001.py",
                 "hidden/__init__.py", "hidden.py", "001.txt"]
        result = self.scan(files, ["001"])
        self.assertEqual(result["modules"], [])
        self.assertEqual([r["rule"] for r in result["findings"]],
                         ["no-migration-modules", "missing-migration-module"])

    def test_bad_names(self):
        for name in ["../a", "_foo", "001.py", ""]:
            with self.assertRaises(ValueError):
                self.scan([], [name])
        with self.assertRaises(ValueError):
            self.scan([], package="pkg/migrations")


class MigrationTests(unittest.TestCase):
    def scan(self, files, heads=(), env=True, single=False):
        from readcheck import inspect_alembic
        extras = {"pkg/m/versions/" + name + ".py": data for name, data in files.items()}
        if env:
            extras["pkg/m/env.py"] = "raise RuntimeError()"
        with tempfile.TemporaryDirectory() as folder:
            return inspect_alembic(build(folder, "", extras), "pkg/m/", heads, single)

    def test_merge(self):
        files = {"base": "revision: str='a'; down_revision=None; raise RuntimeError()",
                 "b": "revision='b'; down_revision='a'",
                 "c": "revision='c'; down_revision='a'",
                 "__init__": "", ".#backup": ""}
        self.assertEqual(self.scan(files, ["b", "c"])["findings"], [])
        files["merge"] = "revision='d'; down_revision=('b','c'); depends_on=None"
        result = self.scan(files, ["b"])
        self.assertEqual(result["heads"], ["d"])
        self.assertEqual(result["findings"][0]["rule"], "expected-head")

    def test_missing(self):
        self.assertEqual([f["rule"] for f in self.scan({}, env=False)["findings"]],
                         ["missing-env", "missing-revisions"])
        result = self.scan({"b": "revision='b'; down_revision='a'"})
        self.assertEqual(result["findings"][0]["target"], "a")

    def test_cycle_and_duplicate(self):
        a = "revision='a'; down_revision='b'"
        result = self.scan({"a": a, "copy": a, "b": "revision='b'; down_revision='a'"})
        self.assertEqual([f["rule"] for f in result["findings"]],
                         ["duplicate-revision", "revision-cycle"])

    def test_dependent_heads(self):
        files = {"a": "revision='a'; down_revision=None; branch_labels=('auth',)",
                 "b": "revision='b'; down_revision=None; depends_on='auth'"}
        self.assertFalse(self.scan(files, ["a", "b"])["findings"])
        result = self.scan(files, single=True)
        self.assertEqual(result["findings"], [
            dict(rule="multiple-heads", source=None, target=["a", "b"])])
        files["a"] += "; depends_on=['b', 'other']"
        self.assertEqual([r["rule"] for r in self.scan(files)["findings"]],
                         ["missing-dependency", "revision-cycle"])

    def test_label_collision(self):
        files = {"a": "revision='a'; down_revision=None; branch_labels='shared'",
                 "b": "revision='b'; down_revision=None; branch_labels=('shared','a')"}
        result = self.scan(files)
        self.assertEqual([r["target"] for r in result["findings"]], ["shared", "a"])

    def test_unsupported(self):
        for data in ("", "?", "revision=get_id(); down_revision=None",
                     "revision='x'; down_revision=None; depends_on=compute()",
                     "revision='x'; down_revision=[1]", "revision='a'; revision='b'; down_revision=None"):
            with self.assertRaises(ValueError):
                self.scan({"a": data})


class ViteTests(unittest.TestCase):
    def scan(self, content=None, files=(), **options):
        from readcheck import inspect_vite
        extras = {"pkg/dist/" + name: b"" for name in files}
        if content is not None:
            extras["pkg/dist/" + options.get("manifest", ".vite/manifest.json")] = content
        with tempfile.TemporaryDirectory() as folder:
            return inspect_vite(build(folder, "", extras), "pkg/dist/", **options)

    def test_outputs(self):
        data = {"app": dict(file="a.js", css=["a.css"], assets=["font.woff2"],
                            imports=["lib"], dynamicImports=["lazy"]),
                "lib": dict(file="lib.js", imports=["app"])}
        result = self.scan(json.dumps(data), ["a.js", "A.css", "lib.js"], entries=["app", "bad"])
        self.assertEqual(result["checked"], 5)
        self.assertEqual([(r["rule"], r["target"]) for r in result["findings"]], [
            ("vite-key-missing", "bad"), ("vite-case", "pkg/dist/a.css"),
            ("vite-missing", "pkg/dist/font.woff2"), ("vite-key-missing", "lazy")])
        self.assertEqual(result["findings"][1]["alternatives"], ["pkg/dist/A.css"])

    def test_manifest(self):
        self.assertEqual(self.scan()["findings"][0]["field"], "manifest")
        result = self.scan('{"x":{"file":"a.js"}}', ["a.js"], manifest="bundle.json")
        self.assertFalse(result["findings"])

    def test_invalid(self):
        for data in ("", "{}", "[]", b"\\xff", '{"a":{}}', '{"a":{"file":"../a"}}',
                     '{"a":{"file":"a","file":"b"}}', '{"a":{"file":"a","css":"a"}}',
                     '{"a":{"file":"a","imports":[{}]}}', " " * (4 * 1024 * 1024 + 1)):
            with self.assertRaises(ValueError):
                self.scan(data)


class Scripts(unittest.TestCase):
    def check(self, entries, files=None, names=("Go",)):
        from readcheck import inspect_scripts
        extras = dict(files or {})
        if entries is not None:
            extras["samplekit-1.0.dist-info/entry_points.txt"] = entries
        with tempfile.TemporaryDirectory() as folder:
            return inspect_scripts(build(folder, "", extras), names)

    def test_groups(self):
        result = self.check("[console_scripts]\nGo = samplekit : run.main [cli]\n"
                            "[gui_scripts]\ngo=ns.tool:main\n",
                            {"samplekit-1.0.data/purelib/ns/tool.py": "raise Exception"},
                            ("Go", "go", "Go"))
        self.assertEqual(result["checked"], 2)
        self.assertEqual([r["path"] for r in result["matches"]],
                         ["samplekit/__init__.py", "ns/tool.py"])

    def test_excluded_data(self):
        result = self.check("[console_scripts]\nGo=cli:main",
                            {"samplekit-1.0.data/data/cli.py": "", "cli.pyi": ""})
        self.assertEqual(result["findings"][0]["rule"], "missing-script-module")

    def test_missing(self):
        for entries in [None, "[console_scripts]\ngo=samplekit:main", "[plugins]\nGo=samplekit"]:
            self.assertEqual(self.check(entries)["findings"][0]["rule"], "missing-script")

    def test_ambiguous(self):
        data = "[console_scripts]\nGo=a:b\n[gui_scripts]\nGo=c:d"
        self.assertEqual(self.check(data)["findings"][0]["rule"], "ambiguous-script")

    def test_invalid_target(self):
        for target in ["cli", "cli:", ".cli:main", "cli:bad-name", "cli:main()"]:
            result = self.check("[console_scripts]\nGo=" + target)
            self.assertEqual(result["findings"][0]["rule"], "invalid-script-target")

    def test_malformed(self):
        for data in ["[DEFAULT]\nGo=a:b", "no section", "[gui_scripts]\nGo=a:b\nGo=b:c"]:
            with self.assertRaises(ValueError):
                self.check(data)


class Extensions(unittest.TestCase):
    def check(self, files, *names):
        from readcheck import inspect_extensions
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            with patch("importlib.machinery.EXTENSION_SUFFIXES", [".cpython-311-linux.so", ".abi3.so", ".so"]):
                return inspect_extensions(build(folder, "", files), names)

    def test_relocated_and_package(self):
        report = self.check({"samplekit-1.0.data/platlib/samplekit/_core.abi3.so": "x",
                             "fast/__init__.so": "y"}, "fast", "samplekit._core", "fast")
        self.assertEqual(report["checked"], 2)
        self.assertEqual(report["findings"], [])
        self.assertEqual(report["matches"][1]["path"], "samplekit/_core.abi3.so")

    def test_first_suffix_wins(self):
        report = self.check({"a.cpython-311-linux.so": "", "a.so": "x"}, "a")
        self.assertEqual(report["findings"][0]["rule"], "empty-extension")

    def test_nearby_and_missing(self):
        report = self.check({"a.cp310-win_amd64.pyd": "x", "a.b/c.so": "x",
                             "b.py": "x", "samplekit-1.0.data/scripts/b.so": "x"}, "b", "a")
        a, b = report["findings"]
        self.assertEqual(a["alternatives"], ["a.cp310-win_amd64.pyd"])
        self.assertEqual(a["rule"], "extension-suffix")
        self.assertEqual(b["rule"], "missing-extension")

    def test_cli(self):
        from importlib.machinery import EXTENSION_SUFFIXES
        with tempfile.TemporaryDirectory() as folder:
            wheel = build(folder, "", {"fast" + EXTENSION_SUFFIXES[0]: "x"})
            def run(*args):
                return subprocess.run([sys.executable, str(Path(__file__).with_name("readcheck.py")),
                                       str(wheel), "--require-extension", *args],
                                      capture_output=True, text=True)
            self.assertEqual(run("fast").returncode, 0)
            result = run("fast", "--require-extension", "missing", "--json")
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout)["checked"], 2)
            for args in [("../bad",), ("fast", "--require-reads"), ("fast", "--sdist-links")]:
                self.assertEqual(run(*args).returncode, 2)


class LicenseFiles(unittest.TestCase):
    def check(self, fields, texts=None, version="2.4"):
        from readcheck import inspect_licenses
        info = "samplekit-1.0.dist-info/"
        files = {info + "METADATA": f"Metadata-Version: {version}\r\n{fields}"}
        files.update({info + "licenses/" + k: v for k, v in (texts or {}).items()})
        with tempfile.TemporaryDirectory() as folder:
            return inspect_licenses(build(folder, "", files))

    def test_nested_and_repeated(self):
        self.assertEqual(self.check(
            "License-File: LICENSE\r\nlicense-file: third/漏 notice\nLicense-File: LICENSE",
            {"third/漏 notice": "text", "LICENSE": "other"}, "2.5"),
            {"checked": 2, "findings": []})

    def test_body_not_headers(self):
        result = self.check("\nLicense-File: LICENSE")
        self.assertEqual(result["findings"][0]["rule"], "no-license-declaration")

    def test_multiple_failures(self):
        result = self.check("License-File: A\nLicense-File: B\nLicense-File: C",
                            {"a": "ok", "B": b"\xff", "C": "\ufeff \n"})
        self.assertEqual([r["rule"] for r in result["findings"]],
                         ["missing-license", "invalid-license-utf8", "empty-license"])

    def test_reject_paths(self):
        for value in ("", "a//b", "/root", "a/../b", "a\\b", "C:/b"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.check("License-File: " + value)

    def test_symlink_is_not_text(self):
        from readcheck import inspect_licenses
        with tempfile.TemporaryDirectory() as folder:
            info = "samplekit-1.0.dist-info/"
            wheel = build(folder, "", {info + "METADATA": "Metadata-Version: 2.4\nLicense-File: A"})
            link = zipfile.ZipInfo(info + "licenses/A")
            link.external_attr = 0o120777 << 16
            with zipfile.ZipFile(wheel, "a") as archive:
                archive.writestr(link, "some-file")
            with self.assertRaises(ValueError):
                inspect_licenses(wheel)

    def test_reject_ambiguous_version(self):
        for version in ("2.3", "2.4\nMetadata-Version: 2.5", "2.X"):
            with self.assertRaises(ValueError):
                self.check("", version=version)


class PartialMarkers(unittest.TestCase):
    def check(self, files, names=("samplekit",)):
        with tempfile.TemporaryDirectory() as folder:
            return inspect_wheel(build(folder, "", files), require_partial=names)

    def test_mapped_and_deduplicated(self):
        prefix = "samplekit-1.0.data/platlib/samplekit-stubs/"
        for newline in (b"\r\n", b"\n"):
            result = self.check({prefix + "py.typed": b"partial" + newline,
                                 prefix + "sub/mod.pyi": ""}, ["samplekit"] * 2)
            self.assertEqual(result["partial_checked"], 1)
            self.assertEqual(result["findings"], [])

    def test_wrong_location_and_unrelated_stub(self):
        result = self.check({"samplekit/py.typed": "partial\n",
                             "other-stubs/py.typed": "partial\n",
                             "samplekit-stubs/__init__.pyi": ""}, ["samplekit", "other"])
        self.assertEqual([f["rule"] for f in result["findings"]],
                         ["partial-no-stubs", "partial-missing"])

    def test_bad_content(self):
        for value in (b"", b"partial", b"PARTIAL\n", b"partial\n" * 5000):
            result = self.check({"samplekit-stubs/py.typed": value})
            self.assertEqual(result["findings"][0]["rule"], "partial-content")

    def test_invalid_name(self):
        for name in ("", "a.b", "../a", "a-stubs"):
            with self.assertRaises(ValueError):
                self.check({}, [name])

    def test_conflicting_modes(self):
        for mode in (["--setup-reads"], ["--sdist-links"], ["--compare-stubs", "ref"]):
            result = subprocess.run([sys.executable, str(Path(__file__).with_name("readcheck.py")),
                                     "archive", "--require-partial", "a", *mode], capture_output=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn(b"usage:", result.stderr)


class StubComparison(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = "samplekit/api.pyi"
        self.ref = build(self.root, "", {self.path: ""}).rename(self.root / "ref.whl")

    def check(self, code, extras, *options):
        current = build(self.root, "invalid python!", extras)
        proc = subprocess.run([sys.executable, "-I", Path(__file__).with_name("readcheck.py"),
                               current, "--compare-stubs", self.ref, "--json", *options],
                              capture_output=True)
        self.assertEqual(proc.returncode, code, proc.stderr)
        self.assertNotIn(b"Traceback", proc.stderr)
        return json.loads(proc.stdout) if proc.stdout else None

    def test_mapped(self):
        for kind in ("purelib", "platlib"):
            self.check(0, {f"samplekit-1.0.data/{kind}/{self.path}": "different"})

    def test_swap(self):
        result = self.check(1, {"samplekit/API.pyi": ""})
        self.assertEqual(result, dict(reference=1, current=1, missing=[self.path],
                                      extra=["samplekit/API.pyi"]))

    def test_not_installed(self):
        result = self.check(1, {"samplekit-1.0.data/scripts/api.pyi": "",
                                "samplekit-1.0.dist-info/demo.pyi": ""})
        self.assertEqual(result["current"], 0)

    def test_duplicate(self):
        self.check(2, {self.path: "", "samplekit-1.0.data/purelib/" + self.path: ""})

    def test_wrong_release(self):
        with zipfile.ZipFile(self.ref, "w") as ref:
            ref.writestr("samplekit-2.0.dist-info/WHEEL", "")
            ref.writestr(self.path, "")
        self.check(2, {})

    def test_empty_reference(self):
        with zipfile.ZipFile(self.ref, "w") as ref:
            ref.writestr("samplekit-1.0.dist-info/WHEEL", "")
        self.check(2, {})

    def test_incompatible(self):
        self.check(2, {}, "--require-reads")
        self.check(2, {}, "--require-typed", "samplekit")
        self.check(2, {}, "--sdist-links")


SAMPLE = """from importlib.resources import files
def greeting():
    return files(__package__).joinpath("hello.txt").read_text()
"""

DIRECTORY = """try:
    from importlib.resources import files
except ImportError:
    from importlib_resources import files
def list_data():
    return sorted(p.name for p in files(__package__).joinpath('data').iterdir())
"""

JOINED = """from os import path as p
def greeting():
    root = p.dirname(p.abspath(__file__))
    target: str = p.join(root, 'messages', 'hello.txt')
    with open(target, encoding='utf-8') as stream:
        return stream.read()
"""


class ResourceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def run_cli(self, wheel, code, *args):
        result = subprocess.run([sys.executable, str(Path(__file__).with_name("readcheck.py")),
                                 str(wheel), "--json", *args], capture_output=True)
        self.assertEqual(result.returncode, code, result.stderr)
        return json.loads(result.stdout) if result.stdout else None

    def test_as_file_directory(self):
        code = """from importlib.resources import files, as_file
def greeting():
    resource = files(__package__) / 'messages'
    with as_file(resource) as directory:
        return (directory / 'hello.txt').read_text(encoding='utf-8')
"""
        report = self.run_cli(build(self.root, code), 1)
        self.assertEqual(report["findings"][0]["target"], "samplekit/messages/hello.txt")
        self.assertEqual(report["findings"][0]["line"], 5)
        report = self.run_cli(build(self.root, code, {"samplekit/messages/hello.txt": "hi"}), 0)
        self.assertEqual(report["checked"], 1)

    def test_as_file_alias(self):
        code = """import importlib_resources as r
with r.as_file(r.files(__name__) / 'abc') as tmp:
    tmp.read_bytes()
    tmp = unknown()
    tmp.read_bytes()
tmp.read_bytes()
"""
        report = inspect_wheel(build(self.root, code))
        self.assertEqual(report["checked"], 1)
        self.assertEqual(report["unresolved"], 2)
        self.assertEqual(report["findings"][0]["target"], "samplekit/abc")

    def test_as_file_no_read(self):
        code = """from importlib.resources import files, as_file
with as_file(files(__package__) / 'unused') as path:
    pass
with other(files(__package__) / 'abc') as tmp:
    tmp.read_bytes()
with as_file(files(__package__) / 'abc') as tmp, other() as tmp:
    tmp.read_bytes()
"""
        report = inspect_wheel(build(self.root, code))
        self.assertEqual(report["checked"], 0)
        self.assertEqual(report["unresolved"], 2)

    def test_nested_text(self):
        code = """from importlib.resources import read_text, open_text
read_text(__package__, 'messages', 'hello.txt', encoding='utf-8')
open_text(__name__, 'messages', 'bye.txt', encoding='ascii')
"""
        report = self.run_cli(build(self.root, code, {"samplekit/messages/bye.txt": "bye"}), 1)
        self.assertEqual(report["checked"], 2)
        self.assertEqual([f["target"] for f in report["findings"]], ["samplekit/messages/hello.txt"])

    def test_nested_binary(self):
        code = """import importlib_resources as r
r.read_binary('samplekit.reader', 'a', 'b', 'c')
r.open_binary(__name__, 'a/b', 'c')
"""
        report = inspect_wheel(build(self.root, "", {"samplekit/reader.py": code,
                                                     "samplekit/a/b/c": b"ok"}))
        self.assertEqual(report["checked"], 2)
        self.assertFalse(report["findings"])

    def test_ambiguous_resource_arguments(self):
        code = """from importlib.resources import read_text, read_binary
import pkgutil
read_text(__package__, 'a.txt', 'ascii')
read_binary(__package__, 'd', filename)
read_binary(__package__, 'd', '/absolute')
read_binary(__package__, 'd', '../escape')
pkgutil.get_data(__package__, 'd', 'a')
"""
        report = inspect_wheel(build(self.root, code))
        self.assertEqual(report["unresolved"], 5)
        self.assertEqual(report["checked"], 0)

    def test_missing(self):
        result = self.run_cli(build(self.root, SAMPLE), 1)
        self.assertEqual(result["findings"], [dict(source="samplekit/__init__.py",
            line=3, target="samplekit/hello.txt", rule="missing", alternatives=[])])

    def test_present(self):
        result = self.run_cli(build(self.root, SAMPLE, {"samplekit/hello.txt": "hi"}), 0)
        self.assertEqual(result["checked"], 1)

    def test_name_anchor_with_spaces(self):
        code = SAMPLE.replace("__package__", "__name__").replace("hello", "two words")
        report = self.run_cli(build(self.root, code), 1)
        self.assertEqual(report["findings"][0]["target"], "samplekit/two words.txt")
        self.run_cli(build(self.root, code, {"samplekit/two words.txt": ""}), 0)

    def test_caller_module_and_named_anchor(self):
        code = """from importlib.resources import files
files().joinpath("one").read_bytes()
files(anchor=__name__).joinpath("two").read_bytes()
files("samplekit.tools.reader").joinpath("three").read_bytes()
files(package="samplekit").joinpath("four").read_bytes()
"""
        report = inspect_wheel(build(self.root, "", {"samplekit/tools/reader.py": code}))
        self.assertEqual(sorted(r["target"] for r in report["findings"]), [
            "samplekit/four", "samplekit/tools/one", "samplekit/tools/three",
            "samplekit/tools/two"])

    def test_top_level_module(self):
        code = """from importlib.resources import files
files("reader").joinpath("table.csv").read_text()
files().joinpath("table.csv").read_text()
"""
        result = inspect_wheel(build(self.root, "", {"reader.py": code, "table.csv": ""}))
        self.assertEqual((result["checked"], result["findings"]), (2, []))

    def test_package_before_module(self):
        code = SAMPLE.replace("__package__", "'samplekit.reader'")
        files = {"samplekit/reader.py": "", "samplekit/reader/__init__.py": "",
                 "samplekit/reader/hello.txt": ""}
        result = inspect_wheel(build(self.root, code, files))
        self.assertEqual((result["checked"], result["findings"]), (1, []))

    def test_unresolved_anchors(self):
        code = """from importlib.resources import files
files(**opts).joinpath("data").read_bytes()
files("outside.module").joinpath("data").read_bytes()
files(name).joinpath("data").read_bytes()
files(*args).joinpath("data").read_bytes()
"""
        result = inspect_wheel(build(self.root, code))
        self.assertEqual((result["checked"], result["unresolved"]), (0, 4))

    def test_path_open(self):
        code = """from importlib_resources import files
from pathlib import Path
path = files(__name__).joinpath("hello.txt")
path.open(encoding="utf8")
path.open("rb")
Path(__file__).with_name("hello.txt").open(mode="rt")
"""
        report = inspect_wheel(build(self.root, code, {"samplekit/Hello.txt": ""}))
        self.assertEqual(report["checked"], 3)
        self.assertEqual([r["rule"] for r in report["findings"]], ["case"] * 3)

    def test_path_open_modes(self):
        code = """from pathlib import Path
path = Path(__file__).with_name("generated")
path.open("wb")
path.open(mode="a")
path.open(mode)
path.open(**kwargs)
open(path, **kwargs)
archive.open("data")
"""
        result = inspect_wheel(build(self.root, code))
        self.assertEqual((result["checked"], result["unresolved"]), (0, 3))

    def test_relocated(self):
        for lib in ("purelib", "platlib"):
            path = f"samplekit-1.0.data/{lib}/samplekit/hello.txt"
            self.assertEqual(self.run_cli(build(self.root, SAMPLE, {path: "hi"}), 0)["checked"], 1)

    def test_aliases_and_case(self):
        result = inspect_wheel(build(self.root, """
from pathlib import Path as P
import importlib.resources as res
raise RuntimeError("must never run")
(P(__file__).resolve().parent / 'a' / 'b').read_bytes()
open(P(__file__).with_name('other'), 'rb')
res.files('samplekit').joinpath('a', 'b').read_text()
""", {"samplekit/a/B": ""}))
        self.assertEqual(sorted(x["rule"] for x in result["findings"]), ["case","case","missing"])

    def test_dynamic_and_write(self):
        result = inspect_wheel(build(self.root, """
from pathlib import Path
open(Path(__file__).with_name('generated'), mode='w')
(Path(__file__).parent / name).read_bytes()
"""))
        self.assertEqual((result["checked"], result["unresolved"]), (0, 1))

    def test_syntax_error(self):
        self.assertTrue(self.run_cli(build(self.root, "if :"), 2)["skipped_sources"])

    def test_deep_expression(self):
        code = "var = base" + ".parent" * 1500
        result = self.run_cli(build(self.root, code), 2)
        self.assertEqual(result["skipped_sources"], ["samplekit/__init__.py"])

    def test_functions(self):
        result = self.run_cli(build(self.root, """
import pkgutil
from importlib.resources import read_binary as load
load(__package__, "missing.bin")
pkgutil.get_data("samplekit", "data/table.csv")
""", {"samplekit/data/table.csv": ""}), 1)
        self.assertEqual(result["checked"], 2)
        self.assertEqual(result["findings"][0]["target"], "samplekit/missing.bin")

    def test_coverage_gate(self):
        result = self.run_cli(build(self.root, "open(name)"), 2, "--require-reads")
        self.assertEqual(result["unresolved"], 1)

    def test_conditional_imports(self):
        code = """
if modern:
    from importlib.resources import files
    files('samplekit').joinpath('a.txt').read_text()
else:
    from importlib.resources import read_text
    read_text('samplekit', 'a.txt', encoding='ascii')
"""
        self.assertEqual(self.run_cli(build(self.root, code), 1)["checked"], 2)

    def test_size_limit(self):
        self.assertTrue(self.run_cli(build(self.root, "#" * 2097153), 2)["skipped_sources"])

    def test_directory_required(self):
        for extras in ({}, {"samplekit/data": "file"}, {"samplekit/data/": ""}):
            result = self.run_cli(build(self.root, DIRECTORY, extras), 1)
            self.assertEqual(result["findings"], [dict(source="samplekit/__init__.py",
                line=6, target="samplekit/data/", rule="missing", alternatives=[])])

    def test_nested_directory(self):
        result = self.run_cli(build(self.root, DIRECTORY, {
            "samplekit-1.0.data/purelib/samplekit/data/sub/x": "ok"}), 0, "--require-reads")
        self.assertEqual(result["checked"], 1)

    def test_directory_case(self):
        result = inspect_wheel(build(self.root, DIRECTORY, {"samplekit/Data/x": ""}))
        self.assertEqual(result["findings"][0]["alternatives"], ["samplekit/Data/"])
        self.assertEqual(result["findings"][0]["rule"], "case")

    def test_deep_directory_limit(self):
        with self.assertRaisesRegex(ValueError, "Directory index"):
            inspect_wheel(build(self.root, DIRECTORY, {"d/" * 3000 + "x": ""}))

    def test_backport_and_pathlib(self):
        result = inspect_wheel(build(self.root, """
import importlib_resources as res
from pathlib import Path
res.files(__package__).iterdir()
Path(__file__).parent.iterdir()
Path(dynamic).iterdir()
"""))
        self.assertEqual((result["checked"], result["unresolved"], result["findings"]),
                         (2, 1, []))

    def test_invalid_archive(self):
        file = self.root / "invalid.whl"
        file.write_bytes(b"invalid")
        self.assertIsNone(self.run_cli(file, 2))

    def test_duplicate(self):
        with self.assertRaises(ValueError):
            inspect_wheel(build(self.root, SAMPLE, {
                "samplekit-1.0.data/purelib/samplekit/__init__.py": ""}))

    def test_joined_file(self):
        data = "samplekit/messages/hello.txt"
        result = self.run_cli(build(self.root, JOINED), 1, "--require-reads")
        self.assertEqual(result["findings"], [dict(source="samplekit/__init__.py",
            line=5, target=data, rule="missing", alternatives=[])])
        fixed = self.run_cli(build(self.root, JOINED, {data: "ok"}), 0, "--require-reads")
        self.assertEqual((fixed["checked"], fixed["unresolved"]), (1, 0))

    def test_join_guard_and_alias(self):
        code = """
from os.path import dirname as directory, join
def load(enabled):
    if enabled:
        folder = join(directory(__file__))
        payload = join(folder, "data.txt")
        if not ready(payload):
            raise ValueError()
        return open(payload, 'rb')
"""
        result = inspect_wheel(build(self.root, code, {"samplekit/Data.txt": ""}))
        self.assertEqual(result["findings"][0]["alternatives"], ["samplekit/Data.txt"])

    def test_no_stale_paths(self):
        code = """
import os
p = os.path.join(os.path.dirname(__file__), 'old')
open(p)
p = dynamic()
open(p)
p = os.path.dirname(__file__)
if change:
    p = elsewhere
open(p)
def function(p):
    open(p)
"""
        result = inspect_wheel(build(self.root, code))
        self.assertEqual((result["checked"], result["unresolved"]), (1, 3))
        self.assertEqual(result["findings"][0]["target"], "samplekit/old")

    def test_no_scope_leaks(self):
        code = """
from pathlib import Path
p = Path(__file__).with_name('old')
def f():
    open(p)
def g():
    p = Path(__file__).with_name('a')
    return [open(p) for p in inputs]
def h():
    p = Path(__file__).with_name('b')
    return lambda p: open(p)
def k():
    p = Path(__file__).with_name('c')
    if ready(p := dynamic()):
        raise ValueError()
    open(p)
"""
        result = inspect_wheel(build(self.root, code))
        self.assertEqual((result["checked"], result["unresolved"]), (0, 4))

    def test_pathlib_reassignment(self):
        result = inspect_wheel(build(self.root, """
from pathlib import Path
base = Path(__file__).parent
base = base / 'nested'
child = base.joinpath('data')
child.read_bytes()
base.iterdir()
"""))
        self.assertEqual([r["target"] for r in result["findings"]],
                         ["samplekit/nested/data", "samplekit/nested/"])

    def test_unsupported_joins(self):
        result = inspect_wheel(build(self.root, """
import os.path
folder = os.path.dirname(__file__)
open(os.path.join(folder, '/external'))
open(os.path.join(folder, '../../other'))
open(os.path.join(folder, name))
open(os.path.join(folder, 'C:/data'))
open(os.path.join(folder, 'new'), 'w')
open(os.path.join(os.path.dirname(__file__), 'local'))
"""))
        self.assertEqual((result["checked"], result["unresolved"]), (1, 4))
        self.assertEqual(result["findings"][0]["target"], "samplekit/local")


@unittest.skipUnless(importlib.util.find_spec("jinja2"), "optional Jinja2 not installed")
class TemplateTests(unittest.TestCase):
    def check(self, files, code, *args):
        with tempfile.TemporaryDirectory() as root:
            wheel = build(root, "raise RuntimeError()", {"pkg/t/" + k: v for k, v in files.items()})
            proc = subprocess.run([sys.executable, Path(__file__).with_name("readcheck.py"),
                                   wheel, "--json", "--jinja-root", "pkg/t", *args],
                                  capture_output=True)
            self.assertEqual(proc.returncode, code, proc.stderr)
            return json.loads(proc.stdout) if proc.stdout else None

    def test_graph(self):
        report = self.check({
            "a": "{% extends 'base' %}{% import 'm' as m %}{% from 'm' import hello %}",
            "base": "{% include ['none', './b', 'later'] %}{% include 'opt' ignore missing %}",
            "b": "{% include 'a' %}", "later": "{% invalid %}",
            "m": "x\n{% include 'sub/item' %}", "sub/Item": ""
        }, 1, "--jinja-entry", "a", "--jinja-entry", "b")
        self.assertEqual(report["templates"], 4)
        row, = report["findings"]
        self.assertEqual(row, dict(source="pkg/t/m", line=2, rule="template-case",
                                   targets=["pkg/t/sub/item"], alternatives=["pkg/t/sub/Item"]))

    def test_static(self):
        files = {"a": "{% extends 'base' %}", "base": """
            {{ url_for('static', filename='js/app.js', v=1) }}
            {{ url_for(endpoint='static', filename='app.css') }}
            {{ url_for('static', filename='absent') }}
            {{ url_for('index', filename=dynamic) }}""",
                 "assets/js/app.js": b"\\xff", "assets/App.css": ""}
        args = ("--jinja-entry", "a")
        self.assertNotIn("assets", self.check(files, 0, *args))
        report = self.check(files, 1, *args, "--flask-static", "pkg/t/assets/")
        self.assertEqual(report["templates"], 2)
        self.assertEqual(report["assets"], 3)
        self.assertEqual([f["rule"] for f in report["findings"]], ["static-case", "static-missing"])

    def test_static_incomplete(self):
        args = ("--jinja-entry", "a", "--flask-static", "pkg/static")
        for call in ("'static', filename=x", "target", "'static', **params"):
            report = self.check({"a": "{{ url_for(" + call + ") }}"}, 2, *args)
            self.assertEqual(len(report["dynamic"]), 1)
        self.assertIsNone(self.check({"a": "{{ url_for('static', filename='../x') }}"}, 2, *args))

    def test_optional_and_fallback(self):
        self.check({"a": "{% include 'opt' ignore missing %}"}, 0, "--jinja-entry", "a")
        report = self.check({"a": "{% include ['x', 'y'] %}"}, 1, "--jinja-entry", "a")
        self.assertEqual(report["findings"][0]["targets"], ["pkg/t/x", "pkg/t/y"])
        report = self.check({}, 1, "--jinja-entry", "index")
        self.assertEqual(report["findings"][0]["rule"], "template-missing")

    def test_incomplete(self):
        report = self.check({"a": "{% include variable %}"}, 2, "--jinja-entry", "a")
        self.assertEqual(report["dynamic"], [dict(source="pkg/t/a", line=1)])
        for text in ("{% include '../bad' %}", "{% broken %}", b"\xff"):
            self.assertIsNone(self.check({"a": text}, 2, "--jinja-entry", "a"))
        self.assertIsNone(self.check({}, 2))


class SourceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.wheel = build(self.root, SAMPLE, {"samplekit/hello.txt": "hi", "samplekit/py.typed": ""})

    def archive(self, *paths, top="samplekit-1.0"):
        target = self.root / "source.tar.gz"
        with tarfile.open(target, "w:gz") as archive:
            for path in ("PKG-INFO",) + paths:
                item = tarfile.TarInfo(top + "/" + path)
                archive.addfile(item, io.BytesIO())
        return target

    def test_required_marker(self):
        report = inspect_wheel(self.wheel, require_typed=["samplekit", "samplekit"])
        self.assertEqual(report["markers_checked"], 1)
        self.assertFalse(report["findings"])

    def test_required_root(self):
        wheel = build(self.root, "", {"py.typed": ""})
        self.assertFalse(inspect_wheel(wheel)["findings"])
        row, = inspect_wheel(wheel, require_typed=["samplekit"])["findings"]
        self.assertEqual(row["rule"], "marker-missing")
        self.assertEqual(row["alternatives"], ["py.typed"])

    def test_required_case(self):
        wheel = build(self.root, "", {"samplekit/PY.TYPED": ""})
        row, = inspect_wheel(wheel, require_typed=["samplekit"])["findings"]
        self.assertEqual(row["rule"], "marker-case")
        self.assertEqual(row["alternatives"], ["samplekit/PY.TYPED"])

    def test_required_data(self):
        wheel = build(self.root, "", {"samplekit-1.0.data/purelib/ns/pkg/py.typed": ""})
        report = inspect_wheel(wheel, require_typed=["ns.pkg", "ns.other"])
        self.assertEqual(report["markers_checked"], 2)
        row, = report["findings"]
        self.assertEqual(row["target"], "ns/other/py.typed")

    def test_required_invalid(self):
        for name in ("", ".a", "a..b", "a/b", "foo-bar", "..", "a "):
            with self.assertRaises(ValueError):
                inspect_wheel(self.wheel, require_typed=[name])

    def test_required_with_source(self):
        wheel = build(self.root, "", {"samplekit/py.typed": ""})
        report = inspect_wheel(wheel, self.archive(), require_typed=["samplekit"])
        self.assertEqual(report["sdist_checked"], 1)
        self.assertEqual(report["findings"][0]["rule"], "sdist-missing")

    def test_required_cli(self):
        script = str(Path(__file__).with_name("readcheck.py"))
        for flags in (["--sdist-links"], ["--setup-reads"], []):
            proc = subprocess.run([sys.executable, "-I", script, self.wheel,
                                   "--require-typed", "absent", *flags], capture_output=True)
            self.assertEqual(proc.returncode, 2 if flags else 1)
            if not flags:
                self.assertIn(b"marker-missing", proc.stdout)


    def test_partial_source_tree(self):
        wheel = build(self.root, DIRECTORY, {
            "samplekit/data/a": "", "samplekit/data/sub/b": "", "samplekit/data/sub/c": "",
            "samplekit/data-old/x": "", "samplekit-1.0.data/purelib/samplekit/etc/d": ""})
        source = self.archive("src/samplekit/data/a", "src/samplekit/data/sub/B")
        self.assertFalse(inspect_wheel(wheel, source, "src")["findings"])
        result = inspect_wheel(wheel, source, "src", sdist_trees=[
            "samplekit/data/", "samplekit/data/sub", "samplekit/data", "samplekit/etc"])
        self.assertEqual(result["sdist_tree_checked"], 4)
        self.assertEqual(result["sdist_checked"], 5)
        case, missing, mapped = result["findings"]
        self.assertEqual(case["rule"], "sdist-tree-case")
        self.assertEqual(case["alternatives"], ["samplekit/data/sub/B"])
        self.assertEqual(missing["rule"], "sdist-tree-missing")
        self.assertEqual(missing["target"], "samplekit/data/sub/c")
        self.assertEqual(mapped["target"], "samplekit/etc/d")

    def test_source_tree_guard(self):
        source = self.archive("samplekit/hello.txt", "samplekit/py.typed")
        for root in ("", "/", ".", "..", "/abs", "a//b", "a\\b", "samplekit/hello.txt",
                     "SampleKit", "samplekit/nothing", "samplekit//"):
            with self.subTest(root=root), self.assertRaises(ValueError):
                inspect_wheel(self.wheel, source, sdist_trees=["samplekit", root])
        with self.assertRaises(ValueError):
            inspect_wheel(self.wheel, sdist_trees=["samplekit"])
        script = Path(__file__).with_name("readcheck.py")
        proc = subprocess.run([sys.executable, script, self.wheel, "--sdist-tree", "samplekit"],
                              capture_output=True)
        self.assertEqual(proc.returncode, 2)

    def test_source_stub_paths(self):
        wheel = build(self.root, "", {"samplekit/py.typed": "", "samplekit/sub/a.pyi": "",
                                      "samplekit-1.0.data/purelib/samplekit/b.pyi": ""})
        source = self.archive("src/samplekit/py.typed", "src/samplekit/B.pyi")
        self.assertFalse(inspect_wheel(wheel, source, "src")["findings"])
        report = inspect_wheel(wheel, source, "src", sdist_stubs=True)
        self.assertEqual(report["sdist_stubs_checked"], 2)
        self.assertEqual(report["sdist_checked"], 3)
        case, missing = report["findings"]
        self.assertEqual(case["rule"], "sdist-stub-case")
        self.assertEqual(case["alternatives"], ["samplekit/B.pyi"])
        self.assertEqual(missing["rule"], "sdist-stub-missing")
        self.assertEqual(missing["target"], "samplekit/sub/a.pyi")
        source = self.archive("samplekit/py.typed", "samplekit/sub/a.pyi", "samplekit/b.pyi")
        self.assertFalse(inspect_wheel(wheel, source, sdist_stubs=True)["findings"])

    def test_source_stub_guard(self):
        with self.assertRaises(ValueError):
            inspect_wheel(self.wheel, sdist_stubs=True)
        with self.assertRaises(ValueError):
            inspect_wheel(self.wheel, self.archive("samplekit/py.typed"), sdist_stubs=True)
        cmd = [sys.executable, "-I", str(Path(__file__).with_name("readcheck.py")),
               str(self.wheel), "--sdist-stubs"]
        self.assertEqual(subprocess.run(cmd, capture_output=True).returncode, 2)

    def test_missing_marker(self):
        report = inspect_wheel(self.wheel, self.archive("samplekit/hello.txt"))
        self.assertEqual(report["sdist_checked"], 2)
        self.assertEqual(report["findings"], [dict(source="samplekit/py.typed", line=None,
                         target="samplekit/py.typed", rule="sdist-missing", alternatives=[])])
        self.assertNotIn("sdist_checked", inspect_wheel(self.wheel))

    def test_src_layout(self):
        archive = self.archive("src/samplekit/hello.txt", "src/samplekit/py.typed")
        self.assertFalse(inspect_wheel(self.wheel, archive, "src")["findings"])
        with self.assertRaises(ValueError):
            inspect_wheel(self.wheel, archive, "lib")

    def test_read_location(self):
        result = inspect_wheel(self.wheel, self.archive("samplekit/py.typed"))
        self.assertEqual(result["findings"][0]["line"], 3)
        self.assertEqual(result["findings"][0]["target"], "samplekit/hello.txt")

    def test_directory_contents(self):
        wheel = build(self.root, DIRECTORY, {"samplekit/data/a": "a"})
        result = inspect_wheel(wheel, self.archive("samplekit/data/b"))
        self.assertFalse(result["findings"])
        result = inspect_wheel(wheel, self.archive())
        self.assertEqual(result["findings"][0]["target"], "samplekit/data/")

    def test_bad_source(self):
        for paths in [("../bad",), ("a", "a"), ("x\\y",)]:
            with self.assertRaises(ValueError):
                inspect_wheel(self.wheel, self.archive(*paths))
        with self.assertRaises(ValueError):
            inspect_wheel(self.wheel, self.archive(top="samplekit-1.1"))
        with self.assertRaises(ValueError):
            inspect_wheel(self.wheel, self.archive(), "../bad")

    def test_cli(self):
        cmd = [sys.executable, str(Path(__file__).with_name("readcheck.py")), str(self.wheel)]
        source = self.archive("samplekit/hello.txt")
        result = subprocess.run(cmd + ["--sdist", str(source), "--json"], capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["sdist_checked"], 2)
        source.write_bytes(b"bad")
        for args in [["--sdist", str(source)], ["--source-root", "src"]]:
            result = subprocess.run(cmd + args, capture_output=True)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn(b"Traceback", result.stderr)


class LinkTests(unittest.TestCase):
    def archive(self, entries):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "sample.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            for name, target in [("PKG-INFO", None), ("docs/info", None)] + entries:
                item = tarfile.TarInfo("demo/" + name)
                if target is not None:
                    item.type = tarfile.SYMTYPE
                    item.linkname = target
                archive.addfile(item)
        return path

    def test_relative(self):
        report = inspect_links(self.archive([("docs/a", "../b/info"), ("b", "./docs"),
                                             ("readme", "docs/a"), ("docs/c", "..")]))
        self.assertEqual(report["checked"], 4)
        self.assertFalse(report["findings"])

    def test_components(self):
        entries = [("a", "absent/../docs"), ("b", "docs/info/"),
                   ("c", "docs/info/.."), ("d", "Docs/info"), ("e", "docs/")]
        rows = inspect_links(self.archive(entries))["findings"]
        self.assertEqual([r["rule"] for r in rows], ["link-missing", "link-not-directory",
                                                     "link-not-directory", "link-missing"])

    def test_external(self):
        rows = inspect_links(self.archive([("a", "../a"), ("b", "/b"), ("c", "a"),
                                           ("d", "docs/../../d")]))["findings"]
        self.assertEqual([r["rule"] for r in rows], ["link-external"] * 4)

    def test_invalid_or_loop(self):
        entries = [("a", "b"), ("b", "a"), ("c", "C:/file"), ("d", "docs\\info")]
        rows = inspect_links(self.archive(entries))["findings"]
        self.assertEqual([r["rule"] for r in rows], ["link-limit"] * 2 + ["link-invalid"] * 2)

    def test_ambiguous(self):
        for entries in [[("docs", ".")], [("docs/info", ".")], [("x", "."), ("x", None)]]:
            with self.assertRaises(ValueError):
                inspect_links(self.archive(entries))
        with self.assertRaises(ValueError):
            inspect_setup(self.archive([("x", "docs")]))

    def test_exit(self):
        for entries, flags, status in [([], [], 0), ([("bad", "../x")], [], 1),
                                       ([], ["--require-reads"], 2), ([], ["--setup-reads"], 2)]:
            cmd = [sys.executable, str(Path(__file__).with_name("readcheck.py")),
                   "--sdist-links", str(self.archive(entries)), "--json"]
            result = subprocess.run(cmd + flags, capture_output=True)
            self.assertEqual(result.returncode, status, result.stderr)
            if status != 2:
                self.assertEqual(json.loads(result.stdout)["checked"], len(entries))


class SetupTests(unittest.TestCase):
    def archive(self, code, *files):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        target = Path(temp.name) / "demo.tar.gz"
        with tarfile.open(target, "w:gz") as archive:
            for name in ("PKG-INFO", "setup.py") + files:
                data = code.encode() if name == "setup.py" else b""
                item = tarfile.TarInfo("demo-1/" + name)
                item.size = len(data)
                archive.addfile(item, io.BytesIO(data))
        return target

    def test_join(self):
        report = inspect_setup(self.archive("""from os import path
from codecs import open
here = path.abspath(path.dirname(__file__))
with open(path.join(here, 'README.md'), encoding='utf8') as f:
    description = f.read()
with open(path.join(here, 'package.json')) as f:
    info = f.read()
""", "package.json"))
        self.assertEqual(report["checked"], 2)
        self.assertEqual(report["findings"], [dict(source="setup.py", line=4,
            target="README.md", rule="missing", alternatives=[])])

    def test_case(self):
        path = self.archive("setup(long_description=open('./readme.md').read())", "README.md")
        row, = inspect_setup(path)["findings"]
        self.assertEqual((row["rule"], row["alternatives"]), ("case", ["README.md"]))

    def test_ignore(self):
        report = inspect_setup(self.archive("""open('log', 'w')
if flag: open('conditional')
try: open('optional')
except OSError: pass
load = lambda: open('lazy')
flag and open('short')
def open(x): pass
open('shadowed')
"""))
        self.assertEqual(report["checked"], 0)

    def test_unknown(self):
        report = inspect_setup(self.archive("""from os import path
here = path.dirname(__file__)
here = dynamic()
open(path.join(here, 'data'))
open('../outside')
open('file', mode=mode)
"""))
        self.assertEqual((report["checked"], report["unresolved"]), (0, 3))

    def test_bad_input(self):
        for code, files in [("(", ()), ("", ("setup.py",)), ("", ("../x",)),
                            ("#" * (1024 ** 2 + 1), ())]:
            with self.assertRaises(ValueError):
                inspect_setup(self.archive(code, *files))

    def test_cli(self):
        path = self.archive("raise RuntimeError('never execute')")
        cmd = [sys.executable, str(Path(__file__).with_name("readcheck.py")),
               "--setup-reads", str(path), "--json"]
        for flags, expected in [([], 0), (["--require-reads"], 2), (["--sdist", str(path)], 2)]:
            result = subprocess.run(cmd + flags, capture_output=True)
            self.assertEqual(result.returncode, expected, result.stderr)
            self.assertNotIn(b"Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
