# Wheel Readcheck

Catch a missing package resource before users install your Python wheel.
Readcheck parses the Python files inside a wheel and checks literal resource
reads against installed paths. It needs no source checkout. It never imports
the target package or unpacks its files to disk.

## Run

Download the source ZIP from Releases and extract it. Copy readcheck.py
anywhere. Use Python 3.9+ with syntax support for the package you inspect.
No third-party dependencies.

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

## What gets checked

- Direct read_text() and read_bytes() calls on paths constructed with
  pathlib.Path(__file__) or importlib.resources.files(package). Recognizes
  parent, resolve(), with_name(), joinpath() and literal / segments.
- Built-in open(path) in simple read modes, two-argument pkgutil.get_data
  and importlib.resources read_text, read_binary, open_text and open_binary.
  Use a literal local package name or __package__ for package anchors.
- Direct iterdir() calls on the same path expressions, including
  `files(__package__).joinpath("schemas").iterdir()`. A trailing slash in
  a finding means a directory. At least one file under that prefix must
  ship in the wheel. An empty ZIP directory entry does not count.
  Individual children selected by a loop are outside this check.
- Top-level imports and aliases including module-level if and try branches
  and the importlib_resources backport. All branches are considered.
  The scanner maps .data/purelib
  and .data/platlib entries to their installed locations.

## CI and limitations

Exit 0 means no finding among checked reads. Exit 1 means missing or
case-mismatched resources. Exit 2 takes priority for input errors, skipped
sources, or zero checks with --require-reads. JSON reports checked and
unresolved candidate counts, findings and skipped_sources. Input errors
before a report can be built go to stderr.

Unresolved includes ordinary file reads. Unsupported APIs may be invisible
even to that counter. Dynamic paths, intermediate variables, local imports,
alias shadowing, optional resources, namespace packages and generated files
can lead to missed issues or false positives. Treat findings as review
prompts. Keep a clean-install smoke test.

Parsing skips sources above 2 MiB or beyond a 64 MiB total source budget
and code the running interpreter cannot parse. Directory checks reject an
index over 8,388,608 characters across unique directory paths.
Use trusted build artifacts
or an isolated environment with resource limits. This is not a sandbox.

Run `python -m unittest -v` to test. Tested on Windows with Python 3.9.13.
MIT license.
