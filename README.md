# Wheel Readcheck

Catch a missing package resource before users install your Python wheel.
Readcheck parses the Python files inside a wheel and checks literal resource
reads against installed paths. It needs no source checkout. It never imports
the target package or unpacks its files to disk.

## Run

Download the source ZIP from Releases and extract it. Copy readcheck.py
anywhere. Use Python 3.9+ with syntax support for the package you inspect.
Only the optional Jinja check needs a third-party package.

```sh
python readcheck.py dist/example-1.0-py3-none-any.whl
python readcheck.py dist/example-1.0-py3-none-any.whl --json --require-reads
```

Replace the filename with your own wheel. To try a self-contained example
from the extracted source directory, create a sample wheel missing hello.txt:

```sh
python -c "from test_readcheck import build, SAMPLE; build('.', SAMPLE)"
python readcheck.py samplekit-1.0-py3-none-any.whl
```

The expected exit code is 1. The finding points to the read site:

```text
'samplekit/__init__.py':3 missing 'samplekit/hello.txt' []
```

Add the file to the package data in your build configuration, rebuild and
rerun. For a case finding, compare the spelling against the alternatives
listed in the wheel. Case-sensitive hosts may fail even if local tests pass.

## Check a Django migration package

A wheel can ship 0001_initial.py but omit migrations/__init__.py.
Django can then skip the app during migrate, leaving tables absent
even when the command exits successfully. Pass the actual dotted
migration package, including any override from MIGRATION_MODULES.

~~~sh
python -I readcheck.py dist/example-1.0-py3-none-any.whl --django-migrations pkg.migrations --django-require 0001_initial --json
~~~

Repeat --django-require for specific module names without .py. Exit 1
flags a missing package marker, no candidate modules or missing required
names. JSON lists candidate modules even if the marker is missing and
suggests differently cased paths. Exit 0 means the selected paths passed.
Invalid package or module arguments give exit 2.

Use this for populated, source-based migration packages. Direct .py
modules count except names starting with _ or ~, dotted filenames and
modules shadowed by a same-named package. A helper file can count too,
so pin the names your release requires. This checks layout only. It
does not import Django, validate Migration classes or evaluate settings.
Include the package marker and migration files in the build, then verify
the resulting schema on a disposable database.

## Check packaged Alembic migrations

An editable install can hide a missing migration directory. Check the
built wheel using the installed script directory and the revision ID
you expect to ship. Neither a database nor Alembic is needed for this scan.

~~~sh
python -I readcheck.py dist/example-1.0-py3-none-any.whl --alembic-root pkg/migrations --alembic-head b002 --json
~~~

Use the full revision ID from your release sources. Without a pinned
head, dropping the last revision may leave a valid but outdated chain.
Repeat the optional head flag for branches. Additional heads are allowed by default.
If deployment uses a single unqualified `alembic upgrade head`, add
`--alembic-single-head` to reject a fork and list the conflicting IDs.
For example, if two migrations share a parent, package their merge
revision too. Projects intentionally deploying multiple heads can omit
the flag.
JSON reports the number of distinct revisions, heads and findings.

* Exit 0 means the declared graph passed the checks.
* Exit 1 flags missing env.py, no revision scripts, missing parents,
  duplicate IDs or branch labels, missing dependencies, cycles, missing
  expected heads or multiple heads in single-head mode.
* Exit 2 signals invalid input or incomplete analysis, including unsupported
  declarations and limits of 2 MiB per script and 32 MiB total.

This reads direct versions/*.py files with conventional module-level
literal revision and down_revision assignments, including annotations
and merge tuples. Literal depends_on references
can name full revision IDs or declared branch labels. Dependency edges
affect cycle detection without removing a head. Use literal strings,
lists or tuples for these names. Computed metadata is unsupported.
The scan never runs scripts. It cannot evaluate runtime changes, check
alembic.ini, resolve custom version locations or validate SQL. Include
env.py and the complete versions directory in package data, rebuild,
then test upgrades on a disposable database.

## Check a Vite client build

A wheel can contain JS and CSS while omitting a hidden manifest, a lazy
chunk or a font. Build with `vite build --manifest`, include the output
in the wheel, then pass the installed output directory to Readcheck.

```sh
python -I readcheck.py dist/example-1.0-py3-none-any.whl --vite-root pkg/static/dist --vite-entry index.html --json
```

By default the manifest is `.vite/manifest.json` beneath that directory.
For a custom name add `--vite-manifest bundle.json`. Repeat `--vite-entry`
to require specific keys used by your backend. This checks key presence
regardless of the isEntry flag. All chunks are checked even without entries.

* Exit 0 means every declared file, css and assets path exists with exact
  case and all imports and dynamicImports point to manifest keys.
* Exit 1 reports missing keys, missing files (including the manifest)
  or case differences. JSON includes the manifest path, chunk count,
  file check count including repeated paths, and findings by chunk and field.
* Exit 2 covers invalid input such as empty manifests, duplicate keys,
  unsafe paths, manifests over 4 MiB or excessive diagnostic output.

If the manifest is missing, explicitly package the hidden .vite directory.
For a missing hashed file, rebuild and package the entire assets directory
from the same build. See the [Vite client manifest format](https://vite.dev/guide/backend-integration).
This mode needs no Node installation. It checks paths only, without
checking file contents, SSR manifests, URLs in CSS or undeclared files.

## Check Jinja templates

A wheel can ship index.html but omit a nested include, causing a
[render failure after installation](https://github.com/david2069/franklinwh-direct-connect-bridge/issues/153).
In a virtual environment, install the optional parser and give the
installed template directory and one or more root-relative entry names.

```sh
python -m pip install "Jinja2>=3.1.6,<4"
python -I readcheck.py dist/example-1.0-py3-none-any.whl --jinja-root pkg/templates --jinja-entry index.html --json
```

If index.html contains `{% include 'partials/sidebar.html' %}`, check
for `pkg/templates/partials/sidebar.html` in the wheel. With setuptools,
include the nested path in package data (for example
`pkg = ["templates/*.html", "templates/partials/*.html"]` under
`[tool.setuptools.package-data]`), rebuild and rerun the check.

Repeat `--jinja-entry` for other pages. Readcheck parses each reachable
template once, following literal extends, include, import and from-import
names. Include lists and tuples select the first exact match. An absent
optional include with `ignore missing` is allowed. JSON reports template
and reference counts (`templates` and `checked`, including entry checks),
`findings` with candidate targets and case alternatives, and `dynamic` sites.

* Exit 0 means all statically checked references resolved or were optional.
* Exit 1 indicates missing or case-mismatched required templates.
* Exit 2 takes precedence for dynamic names (including mixed lists),
  invalid paths, syntax or decoding errors, missing Jinja or limits
  (2 MiB per template, 32 MiB total, 4096 templates).

Use default Jinja syntax, UTF-8 and one case-sensitive loader root.
Custom extensions, loader overrides and parent traversal are unsupported.
No rendering occurs. Even references in inactive branches are checked,
and cycles terminate without diagnosing recursive rendering. Install
Jinja before running the unit suite to include the template tests.

### Check Flask static files

A page may render while its JavaScript returns 404. Add the installed
static directory to the Jinja check. Flask itself is unnecessary.

~~~sh
python -I readcheck.py dist/example-1.0-py3-none-any.whl --jinja-root pkg/templates --jinja-entry index.html --flask-static pkg/static --json
~~~

For {{ url_for('static', filename='js/demo.js') }} the expected file is
pkg/static/js/demo.js. The assets count covers literal static references,
also included in checked. Look for static-missing and static-case findings
(exit 1). Dynamic endpoints or unresolved static filenames give exit 2.
Use relative filenames with forward slashes. This assumes the default
Flask url_for function and static endpoint. Blueprint endpoints, aliases,
hardcoded URLs, CSS imports and references inside scripts are outside
the check. A zero assets count means no literal static files were checked.

## Check installed command targets

A wheel can install successfully and create a launcher even when its
target module is missing. Check the command names you promise to users:

~~~sh
python readcheck.py dist/example-1.0-py3-none-any.whl --require-script example --json
~~~

Repeat --require-script for more commands. Use this mode separately
from other checks. Exit 0 means all requested names matched, 1 means
findings, 2 means an input or usage error. The check looks up each
case-sensitive name in console_scripts and gui_scripts in the wheel's
entry_points.txt (UTF-8, up to 1 MiB).

* missing-script means neither group declares it. Check your build metadata.
* ambiguous-script means both groups declare the same command.
* invalid-script-target means the module or attribute is absent or
  contains a component that is not a Python identifier.
* missing-script-module means the target path is absent. Check the built
  package list and whether the module was excluded from the wheel.

The check considers module and package paths for .py, .pyc and the
current interpreter's extension suffixes, including relocated purelib
and platlib files. Use a matching interpreter. Extras are ignored.
Use only for commands targeting modules shipped in this wheel.
Dependency-provided modules and custom importers can cause false alarms.
File presence does not verify parent imports, bytecode compatibility,
function existence or runtime behavior. Nothing from the wheel is run.

## Require native extension paths

An optional accelerator can disappear behind a pure Python fallback.
Cross-builds can also disagree about target tags and extension filenames
(see [setuptools #5360](https://github.com/pypa/setuptools/issues/5360)).
Run this check **with the target Python** on each CI runner, for example
with CPython 3.11 on Windows x64 for this wheel:

```sh
python readcheck.py pyyaml-6.0.3-cp311-cp311-win_amd64.whl --require-extension yaml._yaml --json
```

Repeat the flag for each required dotted name. Use this mode separately
from other checks. It looks for a native package initializer first, then
a native module, in the order of the running interpreter's
[extension suffixes](https://docs.python.org/3/library/importlib.html#importlib.machinery.EXTENSION_SUFFIXES).
It includes relocated purelib and platlib files. JSON lists the suffixes,
matching paths and findings. Exit 0 means every requested name matched a
nonempty entry. Exit 1 indicates a missing extension, a nearby .so or .pyd
with a different suffix, or an empty first match. Exit 2 indicates an input
or usage error. Rebuild for the intended interpreter if suffixes differ.
Renaming a binary cannot fix an incompatible ABI.

This checks case-sensitive archive paths only. It does not infer a target
from the wheel filename, inspect machine code, check loader dependencies,
model import shadowing or prove that an import succeeds. Follow with an
installation and import test for trusted builds.

## Require declared license texts

```sh
python readcheck.py dist/example-1.0-py3-none-any.whl --require-license-files --json
```

Use this standalone policy if your builds should ship license texts following
[PEP 639](https://peps.python.org/pep-0639/). For 2.x metadata from 2.4 onward,
each distinct License-File header must name a nonblank UTF-8 file under
`.dist-info/licenses/`, preserving case and nested directories. For example,
`License-File: vendor/COPYING` needs `.dist-info/licenses/vendor/COPYING`.

Exit 0 means all checks passed. Exit 1 reports missing declarations (this
policy requires at least one), missing files, empty text or invalid UTF-8.
Exit 2 indicates an input problem such as older metadata, unsafe paths or
a METADATA or declared file larger than 8 MiB. The report includes relative
paths and omits file contents. This mode skips resource checks. It cannot
tell whether the texts are legally sufficient or cover all dependencies.

## Check symbolic links in a source distribution

A README can appear in a file listing but point outside the package.
For example, [GitLint #460](https://github.com/jorisroovers/gitlint/issues/460)
reports a failed wheel build from an sdist with a linked README.

```sh
python readcheck.py --sdist-links dist/example-1.0.tar.gz
```

This standalone check follows POSIX paths inside the archive in memory,
including chains and implicit directories. It checks spelling exactly.
For `'README.md' link-external '../README.md' []`, include a regular
copy at build time or point the link to a file shipped inside the package.
Other rules are `link-missing` for absent components, `link-not-directory`
for traversal through a file, `link-invalid` for empty, drive-prefixed or
backslash targets, and `link-limit` for over 40 hops or 16,384 expanded
target characters per link. A cycle will hit the limit.

Exit 0 includes archives with zero links. Exit 1 means findings. Exit 2
includes conflicting paths, hard links, targets longer than 4096 characters
and unsupported archive layouts. The archive must contain a single root
with regular PKG-INFO. Limits are 64 MiB decompressed and 50,000 members.
Use --json for machine-readable output. Checked counts symbolic links.
Run separately from --setup-reads, --sdist and --require-reads. The other
source checks still require regular files and directories. This check
does not predict platform extraction behavior or guarantee safe extraction.

## Check setup.py without a wheel

A source installation can fail before a wheel exists. For example,
[asciichartpy #107](https://github.com/kroitor/asciichart/issues/107)
reports a build script that reads README.md from a distribution containing
only README.rst. Check the published source archive directly:

```sh
python readcheck.py --setup-reads dist/example-1.0.tar.gz --require-reads
python readcheck.py --setup-reads dist/example-1.0.tar.gz --json
```

This mode parses root setup.py (up to 1 MiB) without executing it. It
checks positional paths passed to open, io.open and codecs.open in default,
r, rt or rb mode. Examples include `open("README.md").read()` in setup()
and `open(path.join(here, "package.json"))` when here is bound to
`path.abspath(path.dirname(__file__))` using `from os import path`.
Relative literals are interpreted from the source root. A missing file
produces missing, while a case-only difference produces case with possible
alternatives. Both return exit 1. Fix the manifest or filename and rebuild
the source archive before retesting.

Only top-level expressions, assignments and the first with context are
considered. Functions, conditional blocks, comprehensions and fallback
handlers are skipped. Dynamic paths may be unresolved. Rebinding, generated
files and changes of working directory can invalidate these assumptions.
This does not check pyproject.toml or prove that a build will succeed.
Use --require-reads to return exit 2 if nothing was checked. A missing or
unparseable setup.py is an input error. Use this mode separately from
--sdist and --source-root.

## Compare type stubs across platform wheels

One build can omit stubs shipped by another build of the same release.
See [Numba #10687](https://github.com/numba/numba/issues/10687) and
[OR-Tools #5527](https://github.com/google/or-tools/issues/5527).
Choose a trusted wheel with the intended stub set as the reference.

```sh
python -I readcheck.py windows.whl --compare-stubs linux.whl --json
```

The first argument is the candidate. On the CPython 3.11 x86-64 wheels
for Numba 0.66.0 from PyPI, the manylinux reference had 13 stub paths
and the Windows wheel had zero.

* Exit 0 means identical sets of case-sensitive `.pyi` paths.
* Exit 1 means differences. JSON includes counts (`reference` and
  `current`) and sorted lists (`missing` and `extra`) relative to
  the reference. Review intentional platform differences separately.
* Exit 2 covers input errors including an empty reference stub set,
  the same file twice, different .dist-info directory names or duplicate
  installed paths.

This standalone mode compares ZIP member names after mapping purelib
and platlib. It ignores metadata entries and other .data destinations.
It does not inspect file contents, validate tags or run resource and
marker checks. Run those checks separately.

## Require typing markers in a wheel

A wheel can contain a top-level `py.typed` while leaving its import
package unmarked. See [pywa #210](https://github.com/david-lev/pywa/issues/210)
and the [typing distribution specification](https://typing.python.org/en/latest/spec/distributing.html).

```sh
python readcheck.py example-1.0-py3-none-any.whl --require-typed example --json
```

Use the dotted **import package** where the marker should live. Repeat
the option for independent packages. For example, `--require-typed ns.tools`
requires exactly `ns/tools/py.typed` after wheel installation paths are
mapped. For regular packages one marker can cover subpackages recursively,
so specify the intended marker owner. For a shared namespace choose the
concrete subpackage. This is an exact file policy for inline typing.
It does not infer package boundaries, test importability, read the marker
or assess stub-only packages.

* `marker-missing` means the requested file is absent. A misplaced
  top-level marker is listed in alternatives if present.
* `marker-case` means a case-insensitive match exists. In our Windows
  test mypy 2.5.0 accepted PY.TYPED. Use exact case for portability.
* JSON adds `markers_checked` for distinct requests. A marker is not a
  resource read. Use with `--sdist` to check installed markers against
  source paths as well. Source-only modes reject the option.


## Check partial stub packages

Use this only when you intend a stub distribution to let type checkers
fall back to the runtime package for missing modules. In a Windows test
with Pyright 1.1.414, omitting the marker or shipping an empty file led
to an unresolved import. With the marker, Pyright caught a bad argument
in the same example. Mypy 2.5.0 caught it in all three cases.

```sh
python readcheck.py example_stubs-1.0-py3-none-any.whl --require-partial example --json
```

Pass the top-level import name without the suffix. Repeat for multiple
roots. JSON counts distinct requests in `partial_checked`. Each root
reports the first failing check in order.

* `partial-missing` indicates no exact `example-stubs/py.typed` after path mapping.
* `partial-content` requires exactly `partial` followed by LF or CRLF.
* `partial-no-stubs` means no `.pyi` file anywhere under `example-stubs/`.

This policy follows the [typing specification](https://typing.python.org/en/latest/spec/distributing.html#partial-stub-packages).
It does not validate stub syntax or nested namespace markers. Use it
in wheel mode, optionally with `--sdist` for source path checks only.

## Compare a source distribution

A wheel may ship a typing marker or data file that source installers
cannot find in the corresponding source archive. Check both artifacts
without building or importing the package.

```sh
python readcheck.py dist/example-1.0-py3-none-any.whl --sdist dist/example-1.0.tar.gz --source-root src
```

Use this command for a package in `src/example/`. Omit `--source-root src`
for a package directly under the project root. The root is relative to
the single top-level directory in the gzip TAR. That directory must match
the wheel's distribution name (normalized) and version (exact), and contain
`PKG-INFO`. Only regular files and directories are supported. The archive
is read into memory with a 64 MiB uncompressed limit and a 50,000 member
limit. These archive restrictions apply to both source modes.

Each installed `py.typed` and each resolved read present in the wheel
gets a case-sensitive source path check. A directory read needs at least
one file below it. Missing paths produce `sdist-missing` and exit 1.
JSON adds `sdist_checked` separately from the wheel read count. A marker
has a null line number and does not satisfy `--require-reads`.

Confirm the source root before acting on findings. Generated files or
custom path mappings may be absent by design. A match checks names only.
To verify an actual source installation, build a wheel from your trusted
source archive and test that wheel in a clean environment.

### Catch a partially packaged directory

A directory read can still succeed when one template goes missing.
Use the direct wheel as a reference and compare every installed file
under one or more data directories with the matching source archive.

~~~sh
python readcheck.py dist/example-1.0-py3-none-any.whl --sdist dist/example-1.0.tar.gz --source-root src --sdist-tree example/templates --sdist-tree example/static --json
~~~

Give each directory relative to the installed package parent, without
the source root. Use exact case and forward slashes. A trailing slash
is optional. Each directory must contain at least one wheel file or the
command exits 2. This catches misspelled selectors. Overlapping trees
count each file once within this check. JSON includes
`sdist_tree_checked` in the total `sdist_checked`. Existing read, marker
and stub checks run independently and may report the same path.

A missing file produces `sdist-tree-missing`. A case-only mismatch
produces `sdist-tree-case` with alternative paths. Both exit 1.
The comparison checks names only, even for files loaded dynamically.
It cannot detect files absent from both artifacts. Generated files can
cause intentional differences. Choose directories that should ship
unchanged from the source tree.

Tested with setuptools 84.2.1 and two HTML templates. Excluding just
one in MANIFEST.in left both in the direct wheel but only one in the
wheel rebuilt from the sdist. The directory read check passed while
the tree check reported the omitted template.

### Check that source builds can include the same type stubs

An sdist may retain `py.typed` while dropping a package's type declarations.
See [Reflex #8448](https://github.com/reflex-dev/reflex/issues/8448).
For stubs maintained alongside the source code, use a wheel built directly
from the checkout as the reference.

~~~sh
python -I readcheck.py dist/example-1.0-py3-none-any.whl --sdist dist/example-1.0.tar.gz --source-root src --sdist-stubs --json
~~~

Each installed wheel path ending in `.pyi` must exist under the selected
source root. The JSON count `sdist_stubs_checked` is included in
`sdist_checked`. A missing path gives `sdist-stub-missing`. If only the
case differs, `sdist-stub-case` lists alternatives. Both exit 1. Omitting
`--sdist` or using a wheel with no stubs gives exit 2.

In a setuptools 84.2.1 test, `global-exclude *.pyi` in MANIFEST.in removed
the stub from the sdist and its rebuilt wheel while the direct wheel kept
it. Check your manifest and rebuild both artifacts if a stub is missing.
This check compares paths only. Extra source stubs are allowed. For stubs
generated during a build, use `--compare-stubs` on the rebuilt and direct
wheels instead.

## What gets checked

- Direct read_text() and read_bytes() calls on paths constructed with
  pathlib.Path(__file__) or importlib.resources.files(package). Recognizes
  parent, resolve(), with_name(), joinpath() and literal / segments.
- The `files()` caller default, `files(__name__)`, `files(__package__)`,
  and literal local names passed positionally or via `anchor=` or `package=`.
  For a Python module like `samplekit/reader.py`, `files("samplekit.reader")`
  resolves to `samplekit/`. A package with an `__init__.py` takes precedence
  over a same-named .py file. The caller default and non-package modules
  require Python 3.12+ at runtime or a compatible backport. The scanner
  models the paths without checking API availability.
- `.open()` on a resolved path and built-in `open(path)` with default
  mode or literal `r`, `rb` or `rt`. Write modes are ignored. A dynamic
  mode or expanded keyword arguments make the read unresolved.
- Two-argument `pkgutil.get_data` with a literal local package name or
  `__package__`. The importlib.resources functions read_text, read_binary,
  open_text and open_binary also accept local module anchors and
  `__name__` in the scanner. It checks multiple literal path components
  as supported by [Python 3.13+](https://docs.python.org/3.13/library/importlib.resources.html),
  e.g. `read_text(__package__, "messages", "hello.txt", encoding="utf-8")`.
  Multi-component text reads without an explicit `encoding=` keyword
  stay unresolved because older APIs used positional encoding arguments.
- Literal `os.path.join` segments on a path anchored at
  `os.path.dirname(__file__)`. Also recognizes `os.path.abspath(__file__)`
  and module-level import aliases.
- Direct iterdir() calls on the same path expressions, including
  `files(__package__).joinpath("schemas").iterdir()`. A trailing slash in
  a finding means a directory. At least one file under that prefix must
  ship in the wheel. An empty ZIP directory entry does not count.
  Individual children selected by a loop are outside this check.
- Top-level imports and aliases including module-level if and try branches
  and the importlib_resources backport. All branches are considered.
  The scanner maps .data/purelib
  and .data/platlib entries to their installed locations.

## Reads through local variables

For example, this read requires `messages/hello.txt` next to the Python
module in the installed wheel. The reported line is the call to `open`.

```python
from os import path

def greeting():
    root = path.dirname(__file__)
    target = path.join(root, "messages", "hello.txt")
    with open(target, encoding="utf-8") as stream:
        return stream.read()
```

Readcheck follows simple name assignments in one statement block, including
annotated assignments and paths built with pathlib or importlib.resources.
Reassignment replaces the previous value. It can follow a path through a
simple guard that raises or returns. In a single-manager
`with importlib.resources.as_file(resource) as path:` block, it also
tracks reads through the bound name. Entering the block alone does not
count as a read. For example, the following checks messages/hello.txt.
Directory support in [as_file](https://docs.python.org/3.14/library/importlib.resources.html)
requires Python 3.12+ or a compatible backport.

```python
from importlib.resources import as_file, files

with as_file(files(__package__) / "messages") as folder:
    greeting = (folder / "hello.txt").read_text(encoding="utf-8")
```

Other bindings do not carry into nested blocks, another function,
a comprehension or a lambda. Complex statements
can clear known paths. Stored paths longer than 4096 characters are ignored.

## CI and limitations

Exit 0 means no finding among checked reads. Exit 1 means missing or
case-mismatched resources. Exit 2 takes priority for input errors, skipped
sources, or zero checks with --require-reads. JSON reports checked and
unresolved candidate counts, findings and skipped_sources. Input errors
before a report can be built go to stderr.

Unresolved includes ordinary file reads. Unsupported APIs may be invisible
even to that counter. Dynamic paths, complex control flow, local imports,
alias shadowing, optional resources, namespace packages and generated files
can lead to missed issues or false positives. Treat findings as review
prompts. Keep a clean-install smoke test.

For example, in `samplekit/reader.py` the following reads a file named
`samplekit/two words.txt`. If a downstream tool drops that file after
installation, a check of the original wheel cannot detect the later loss.

```python
from importlib.resources import files

def greeting():
    with (files() / "two words.txt").open(encoding="utf-8") as stream:
        return stream.read()
```

Parsing skips sources above 2 MiB or beyond a 64 MiB total source budget
and code the running interpreter cannot parse or traverse within its
recursion limit. Directory checks reject an
index over 8,388,608 characters across unique directory paths.
Use trusted build artifacts
or an isolated environment with resource limits. This is not a sandbox.

Run `python -m unittest -v` to test. Tested on Windows with Python 3.9,
3.11, 3.12 and 3.14.
MIT license.
