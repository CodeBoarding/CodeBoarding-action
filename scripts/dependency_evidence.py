#!/usr/bin/env python3
"""The dependency evidence of a checkout that the interface is read from (`dependency-evidence.json`),
collected on the runner.

The service's /v1/interface rules read what a repository publishes and depends on from its manifests,
lockfiles and install steps, what its code imports from its import-like statements, which modules a
package ships from the repository's file list, and which routes it serves, which services, hosts and
repositories it calls and which files and formats it reads and writes from its configuration files, its
JSON Schemas and the lines of code and steps that hold an address. So this sends exactly that and nothing
else: manifests, configuration files and JSON Schemas whole but for their secrets, every import, package and
namespace statement and every install line with its file and line, the lines picked by token (below), and
every tracked path. Code leaves the runner only as those statements and picked lines, a pick at most
MAX_RUN_LINES lines, secrets blanked, and a large repository fits: 10,000 to 17,000 files measured 0.6 to
0.8 MB of xz before lines.

    {"paths": ["every kept tracked path, sorted"],
     "manifests": {"path": "the file's full text"},
     "statements": {"path": [[line, "statement text"], ...]},
     "lines": {"path": [[line, "the whole source lines"], ...]},
     "left_out": ["paths whose text, statements or lines were not sent, sorted"]}

- Only what `git ls-files` lists is read. A file that is not UTF-8, a symlink or under a symlinked folder
  is skipped as if absent, and so is a path the service would refuse (carried) and everything under a
  vendored folder (VENDORED).
- A test path (TESTS) sends its path and nothing else, and so does a file named `setup.py` at any depth: its
  path marks a Python project, and running code is the only way to read what it declares.
- Manifests are found by name (MANIFESTS). A lockfile in an example folder belongs to no product and is not
  sent at all.
- Configuration files are found by name (CONFIG_FILES; a JSON Schema, SCHEMAS, is one), and also are a YAML
  file with a line that starts with `apiVersion:` and one that starts with `kind:` (Kubernetes, Helm
  templates) and a `values*.yaml` beside a `Chart.yaml`. They go in `manifests` too. A `.env` or any `.env.*` but `.env.example` holds real
  values and is never read.
- Code (CODE) is parsed by its language's tree-sitter grammar (GRAMMARS), which the CodeBoarding release the
  action installs brings. Code its grammar cannot read (no grammar, or an error that covers a value or a
  quote) sends nothing and is listed in `left_out`. Statements are read from code: Python's with its own
  parser, the others from the grammar's tokens, so nothing inside a comment or a string is ever one. Step files
  (STEP_FILES) send their install lines. A statement's line is that of its first character and its text
  runs to its last, as in the file but for its secrets. A line ends at `\r\n`, `\n` or a lone `\r`, as
  Python's parser counts them.
- Lines are picked from code (Python's with its own tokenizer, the others from the grammar's tokens) and from
  step files: an address literal, a string inside a decorator's, annotation's or attribute's arguments
  with the whole run of decorators it is in and the declaration they decorate, an environment or
  configuration read (ENV_READS), a route handler's export (ROUTE_EXPORTS), and a step file's line with an
  address or one of STEP_WORDS outside a comment (_picks). A pick reaches back to the `(` or `[` it is
  inside and on until the ones opened on its lines close, at most MAX_PICK_LINES, or a decorator's whole
  run up to MAX_RUN_LINES (_extent). An item is whole lines as the file has them but for their secrets,
  `[first line, text]`; picks that touch or overlap are one item. A line over MAX_LINE_CHARS is never
  picked, and its file is listed in `left_out`.
- Secrets never leave the runner (blank_secrets, _code_edits): every manifest, configuration file, JSON
  Schema, statement and picked line is sent with a secret key's value blanked in whatever syntax its format
  writes it (each language's every string literal form and the code inside its interpolations, YAML's block
  and flow collections, JSON, TOML, XML, properties and INI files, a Dockerfile's ENV, ARG and LABEL, in code
  a number too), every scalar of a collection under a secret key blanked with its structure kept, in code
  every string literal's text blanked but in a shape the service reads (an address, a host, a version, a name
  the code reads: _KEPT, _read_literal), judged whole with each interpolation a placeholder, every comment
  sent as its markers only, the argument after a flag that names a secret key
  (`["--password", "x"]`) and the password of the one after `-u` or `--user` blanked in any sequence of
  arguments, all of a secret's value, spaces included, in a string, a sequence item or an env-style text line
  that is nothing but `KEY=value` (`- DB_PASSWORD=correct horse`), a URL's userinfo, an Authorization
  credential (`Bearer x`, `Authorization: Basic x`) and the password of a `-u` or `--user` (`curl -u bot:pw`,
  `-u "bot:a b"`) blanked in any text, and a Kubernetes `Secret` document is not sent at all, nor the values of a Secret
  inside a `List`. In a manifest, a key under a collection of packages names a package, never a secret, and a
  lockfile or version catalog is blanked only for its credentials, so its packages are sent as they are. A
  JSON Schema is sent with all of the data it holds blanked (SCHEMA_DATA) and its structure whole. A file
  whose secrets cannot be found sends neither statements nor lines.
- A file whose statements or lines cannot be read is listed in `left_out`, and whichever could be read
  is still sent.
- A manifest, configuration or other YAML file over MAX_MANIFEST_BYTES, and a code or step file over
  MAX_PROGRAM_BYTES, is not read and is listed in `left_out`.
- The request that carries the evidence fits both of the service's limits (fits). When it does not, lines
  go one file at a time, then configuration files, then statements, then package manifests, each in
  reverse path order, and every path that went is listed in `left_out`, so the service can tell a cut
  interface from a whole one. The package evidence a request carried before lines existed is the last to go.

Run as `dependency_evidence.py <checkout>` to print a checkout's evidence.
"""

from __future__ import annotations

import ast
import codecs
import functools
import importlib
import json
import lzma
import os
import re
import subprocess
import sys
import tokenize
import warnings
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from itertools import accumulate
from pathlib import Path

# The service's limits on the request that carries the evidence, measured on it as sent: its JSON, and that
# compressed with xz. The service holds a request to the same two numbers; remote_features.py holds every
# request to the compressed one.
MAX_COMPRESSED_BYTES = 4_300_000
MAX_JSON_BYTES = 67_108_864
# The service refuses a whole request with a longer path, so the evidence carries none.
MAX_PATH_CHARS = 4096
# The xz preset the interface request is measured and compressed at: fast, and never smaller than what a
# higher preset gives.
PRESET = 1
# Lockfiles are often large; one over this is listed in `left_out` instead, and never read whole.
MAX_MANIFEST_BYTES = 8_000_000
# Code or a step file over this is generated or data, and parsing it could take gigabytes: it is listed in
# `left_out`, never read whole.
MAX_PROGRAM_BYTES = 1_000_000
# Vendored code is never a repository's own interface; built packages repeat the code they come from.
VENDORED = re.compile(r"(^|/)(node_modules|bower_components|vendor|third_party|\.venv|venv|site-packages|dist)/")
# Lockfiles, by file name at any depth (`*` stands for any characters but `/`). One in an example folder pins
# what a sample installs, not a product.
LOCKFILE_NAMES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "uv.lock", "poetry.lock", "packages.lock.json")
# What the service's package rules read whole: manifests and lockfiles and TypeScript configs.
MANIFEST_NAMES = (
    "package.json",
    "tsconfig*.json",
    "jsconfig*.json",
    "pyproject.toml",
    "setup.cfg",
    "requirements*.txt",
    "requirements*.in",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "settings.gradle.kts",
    "gradle.properties",
    "gradle/libs.versions.toml",
    "*.csproj",
    "*.fsproj",
    "*.vbproj",
    "Directory.Build.props",
    "Directory.Packages.props",
    "packages.config",
    *LOCKFILE_NAMES,
)


def _by_name(names: tuple[str, ...]) -> re.Pattern:
    """A path whose file name, at any depth, is one of `names`."""
    alternatives = "|".join(re.escape(name).replace(r"\*", "[^/]*") for name in names)
    return re.compile(rf"(^|/)({alternatives})\Z")


MANIFESTS = _by_name(MANIFEST_NAMES)
# Manifests that list packages and nothing else, lockfiles and a Gradle version catalog: each of their keys names a
# package, an alias or a field of the format, never a setting, so only the credentials in their text are blanked.
PACKAGE_LISTS = _by_name((*LOCKFILE_NAMES, "gradle/libs.versions.toml"))
# In any other manifest, a collection named for the packages it lists (dependencies, requirements, extras,
# overrides, resolutions, sources, a TypeScript config's paths): every key under it names a package, an alias or
# a group of them, never a setting, so none of them is a secret key.
LISTED = re.compile(r"(?i)dependenc|require|extras|overrides|resolutions|sources|paths")
# What the service's artifact rules read: a JSON Schema's `$id` and the names of its properties, never the data it
# holds. So every value of a keyword in SCHEMA_DATA is blanked, whatever the schema describes and wherever a `$ref`
# or `allOf` brings it from; a keyword of SCHEMA_NAMES holds names, never keywords (_json_edits).
SCHEMA_NAME = "*.schema.json"
SCHEMAS = _by_name((SCHEMA_NAME,))
SCHEMA_DATA = ("default", "const", "enum", "examples", "example")
SCHEMA_NAMES = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas")
# What the service's HTTP, service, repository and artifact rules read whole, by file name at any depth. Never
# `.env` or another `.env.*`: those hold real values.
CONFIG_NAMES = (
    "docker-compose*.yml",
    "docker-compose*.yaml",
    "compose*.yml",
    "compose*.yaml",
    ".env.example",
    "appsettings*.json",
    "application*.yml",
    "application*.yaml",
    "application*.properties",
    "bootstrap*.yml",
    "bootstrap*.yaml",
    ".gitmodules",
    "CNAME",
    SCHEMA_NAME,
)
CONFIG_FILES = _by_name(CONFIG_NAMES)
# Read whole too, by what they hold or where they are: Kubernetes manifests and Helm templates, and a Helm
# chart's values, by name but only beside a `Chart.yaml` (the limits list the name with CONFIG_NAMES).
KUBERNETES = (re.compile(r"(?:\A|[\r\n])apiVersion:"), re.compile(r"(?:\A|[\r\n])kind:"))
YAML = (".yml", ".yaml")
HELM_VALUES_NAME = "values*.yaml"
HELM_VALUES = _by_name((HELM_VALUES_NAME,))
# setup.py sends its path only: the path marks a Python project, and only running the file reads what it declares.
SETUP_PY = _by_name(("setup.py",))
LOCKFILES = _by_name(LOCKFILE_NAMES)
EXAMPLES = re.compile(r"(^|/)examples?/")
# Programs that install things, whose install lines the service's install-step rule reads: by file name at
# any depth, and CI workflows by their full path.
STEP_FILES = re.compile(
    r"(^|/)(action\.ya?ml|Dockerfile[^/]*|[^/]*\.dockerfile|[^/]*\.sh|\.gitlab-ci\.yml"
    r"|azure-pipelines[^/]*\.ya?ml|Jenkinsfile)\Z"
    r"|^\.github/workflows/[^/]+\.ya?ml\Z|^\.circleci/config\.yml\Z"
)
# The step files that are Dockerfiles, whose secrets are found by their instructions (_dockerfile_edits).
DOCKERFILES = re.compile(r"(^|/)(Dockerfile[^/]*|[^/]*\.dockerfile)\Z")
# A step file's line that names one of these as a whole word is an install line.
INSTALLERS = re.compile(r"\b(pip|pip3|uv|pipx|npm|yarn|pnpm|dotnet)\b")
CODE = (".py", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".java", ".kt", ".cs")
# Minified code and declaration files repeat the code they come from.
NOT_CODE = (".min.js", ".d.ts", ".d.mts", ".d.cts")
# A test path, the one rule every stage asks: a test, fixture or benchmark folder (a .NET Foo.Tests/ or
# Foo.IntegrationTests/ project too), or a test's file name in any language (conftest.py, test_*.py,
# *.test.ts, *_test.go, FooTest.kt). Tests provide and require nothing for other repositories.
TESTS = re.compile(
    r"(^|/)(test|tests|__tests__|fixture|fixtures|__fixtures__|__mocks__|e2e|bench|androidTest"
    r"|[^/]*\.[^/.]*Tests?)/"
    r"|(^|/)(conftest\.py|test_[^/]*\.py|[^/]*\.(test|spec)\.(js|jsx|ts|tsx|mjs|cjs|mts|cts)"
    r"|[^/]*_test\.(py|go|dart|cc|cpp|cxx)|[^/]*_unittest\.(cc|cpp|cxx)|[^/]*[^\W_]Tests?\.(java|kt|cs|php))\Z"
)
# What a line is picked by (_picks). An address literal: a string literal, or a literal part of an
# interpolated one, with no white space, that holds a `/` (a URL, a path) or is a dotted name whose last part
# starts with a letter (a host, a file name).
ADDRESS_LITERAL = re.compile(r"\A(?=\S{3,2048}\Z)(?:\S*/\S*|(?:[\w-]+\.)+[A-Za-z][\w-]*)\Z")
# Reads of an environment or configuration variable, as token sequences.
ENV_READS = (
    "os.environ",
    "os.getenv",
    "getenv",
    "process.env",
    "import.meta.env",
    "System.getenv",
    "Environment.GetEnvironmentVariable",
    "GetConnectionString",
    "Configuration[",
    "GetValue<",
    "GetSection(",
)
# The exports Next.js serves a route file's requests with.
ROUTE_EXPORTS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
# A step file's line that holds an address or names one of these as a whole word, outside a comment (a `#`
# that starts the line or follows white space, as shell, YAML and Dockerfiles write one).
STEP_WORDS = ("uses", "repository", "image", "tags", "curl", "wget", "gh", "git", "docker", "workflow_call")
_STEP_LINE = re.compile(rf"://|\b(?:{'|'.join(STEP_WORDS)})\b")
_STEP_COMMENT = re.compile(r"(?:^|(?<=\s))#")
# The most lines one pick holds, and a decorator's string with its run of decorators and their declaration.
MAX_PICK_LINES = 5
MAX_RUN_LINES = 12
# A line longer than this is generated or data: it is never picked.
MAX_LINE_CHARS = 2000
# A key is secret when, lower-cased and without `_`, `-` and `.`, it holds one of SECRET_WORDS or ends with one
# of SECRET_SUFFIXES (an HTTP header's `Authorization` holds a credential), or when one of its words (split at
# any other character and where camelCase turns) is one of SECRET_NAMES, which are too short to find inside a
# longer word (`bypass`, `passport`, `signature`) (_secret). Its value is blanked before anything is sent. A key
# whose last word is one of VERSION_WORDS names a version, never a secret (`awsSecretsManagerVersion`,
# `aws-secretsmanager.version`): the dependency rules read it.
SECRET_WORDS = (
    "password",
    "passwd",
    "passphrase",
    "pwd",
    "secret",
    "token",
    "credential",
    "apikey",
    "privatekey",
    "accountkey",
)
SECRET_SUFFIXES = ("key", "authorization")
VERSION_WORDS = ("version",)
SECRET_NAMES = ("pass", "sig")
# Where a line ends, in every language: Python's parser counts lines this way too.
_LINE_END = re.compile(r"\r\n|\r|\n")
# A line of Python that does not parse is an import when it starts like one.
_LINE_IMPORT = re.compile(r"import\b|from\b.*\bimport\b")


def fits(request: dict) -> bool:
    """Whether `request`, as sent, is within both of the service's limits."""
    text = json.dumps(request).encode()
    return len(text) <= MAX_JSON_BYTES and len(lzma.compress(text, preset=PRESET)) <= MAX_COMPRESSED_BYTES


def carried(name: str) -> bool:
    """Whether the evidence can carry this path: relative and normalised, no backslash, and no longer than
    MAX_PATH_CHARS, since the service refuses the whole request for any other."""
    return 0 < len(name) <= MAX_PATH_CHARS and "\\" not in name and not {"", ".", ".."} & set(name.split("/"))


def collect(checkout: Path, within: Callable[[dict], bool] | None = None) -> dict:
    """The evidence of the git checkout at `checkout`, cut until `within` them is true: by default, until a
    request that carries nothing else fits."""
    listed = subprocess.run(["git", "-C", str(checkout), "ls-files", "-z"], capture_output=True, check=True).stdout
    names = set()
    for raw in listed.split(b"\0"):
        try:
            name = raw.decode("utf-8")
        except UnicodeDecodeError:  # a path JSON could not carry as it is
            continue
        if carried(name):
            names.add(name)
    charts = {name.removesuffix("Chart.yaml") for name in names if name.rsplit("/", 1)[-1] == "Chart.yaml"}
    paths, manifests, statements, lines, left_out = [], {}, {}, {}, []
    for name in sorted(names):
        if VENDORED.search(name):
            continue
        path = checkout
        for part in name.split("/"):
            path = path / part
            if path.is_symlink():
                break
        if path.is_symlink() or not path.is_file():  # a symlink, under one, or deleted from the worktree
            continue
        read = not (TESTS.search(name) or SETUP_PY.search(name))  # else its path is all it sends
        manifest = read and bool(MANIFESTS.search(name)) and not (LOCKFILES.search(name) and EXAMPLES.search(name))
        config = read and not manifest and bool(CONFIG_FILES.search(name) or _helm_values(name, charts))
        program = (
            read
            and not (manifest or config)
            and (bool(STEP_FILES.search(name)) or name.endswith(CODE) and not name.endswith(NOT_CODE))
        )
        # Any other YAML file is read to tell whether it is a Kubernetes manifest.
        maybe_config = read and not (manifest or config or program) and name.endswith(YAML)
        cap = MAX_MANIFEST_BYTES if manifest or config or maybe_config else MAX_PROGRAM_BYTES if program else None
        too_large = cap is not None and path.stat().st_size > cap
        text = _utf8(path, keep=cap is not None and not too_large)
        if text is None:
            continue
        paths.append(name)
        if too_large:
            left_out.append(name)
        elif maybe_config:
            if all(line.search(text) for line in KUBERNETES):
                manifests[name] = blank_secrets(name, text)
        elif manifest or config:
            manifests[name] = blank_secrets(name, text)
        elif program:
            found, picked, cut = _program(name, text)
            if found:
                statements[name] = found
            if picked:
                lines[name] = picked
            if found is None or picked is None or cut:
                left_out.append(name)
    evidence = {"paths": paths, "manifests": manifests, "statements": statements, "lines": lines, "left_out": left_out}
    return fit(
        evidence,
        within or (lambda candidate: fits({"dependency-evidence.json": json.dumps(candidate, separators=(",", ":"))})),
    )


def _utf8(path: Path, keep: bool) -> str | None:
    """The file's text, or "" when not `keep`; None when it is not UTF-8. It is read a megabyte at a time, so
    a file that is not kept is never held whole, and a binary one is turned away at its first megabyte that
    does not decode."""
    decoder, parts = codecs.getincrementaldecoder("utf-8")(), []
    try:
        with open(path, "rb") as file:
            while chunk := file.read(1 << 20):
                part = decoder.decode(chunk)
                if keep:
                    parts.append(part)
            decoder.decode(b"", final=True)
    except (OSError, UnicodeDecodeError):
        return None
    return "".join(parts)


def _helm_values(name: str, charts: set[str]) -> bool:
    """Whether `name` is a Helm chart's values file: a `values*.yaml` in a folder that has a `Chart.yaml`."""
    return bool(HELM_VALUES.search(name)) and name[: name.rfind("/") + 1] in charts


def fit(evidence: dict, within: Callable[[dict], bool]) -> dict:
    """`evidence`, or when `within` them is false, the fewest drops that make it true: a file's lines, then a
    configuration file's text, then a file's statements, then a package manifest's text, each in reverse path
    order. Every path dropped joins `left_out`. The cut is found by halving, since every drop makes the
    evidence smaller, so a repository of 20,000 files is measured some fifteen times at most. When not even
    every drop is enough, all of them."""
    if within(evidence):
        return evidence
    sent = sorted(evidence["manifests"], reverse=True)
    order = [
        *(("lines", path) for path in sorted(evidence["lines"], reverse=True)),
        *(("manifests", path) for path in sent if not MANIFESTS.search(path)),
        *(("statements", path) for path in sorted(evidence["statements"], reverse=True)),
        *(("manifests", path) for path in sent if MANIFESTS.search(path)),
    ]

    def without(count: int) -> dict:
        dropped = set(order[:count])
        kept = {
            field: {path: value for path, value in evidence[field].items() if (field, path) not in dropped}
            for field in ("manifests", "statements", "lines")
        }
        left_out = sorted({*evidence["left_out"], *(path for _, path in dropped)})
        return {"paths": evidence["paths"], **kept, "left_out": left_out}

    low, high = 0, len(order)  # dropping `low` is not within; dropping `high` is the most there is
    if not within(without(high)):
        return without(high)
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (low, middle) if within(without(middle)) else (middle, high)
    return without(high)


# --- Statements ------------------------------------------------------------------------------------


def _program(name: str, text: str) -> tuple[list[list] | None, list[list] | None, bool]:
    """The file's statements, each as [line, text], and its picked lines, each as [first line, text], in source
    order, their secrets blanked (_code_edits), and whether a pick was left out for a line over MAX_LINE_CHARS.
    Statements or lines are None when they cannot be read (a RecursionError on a deeply nested file, Python
    that does not tokenize), and the other is still read; both are None when the secrets cannot be found, as
    in code its grammar cannot read (_code)."""
    text = text.removeprefix("\ufeff")  # a byte order mark is no character of the first line
    lines = _lines(text)
    starts = [start for start, _ in lines]

    def read(spans: Callable[[], list]) -> list | None:
        try:
            return spans()
        except Exception:  # one file never fails the evidence
            return None

    if STEP_FILES.search(name):
        found, picked = read(lambda: _steps(text, lines)), read(lambda: _step_picks(text, lines))
        if name.endswith(YAML):  # a step's command a shell's
            edits = read(lambda: _yaml_edits(text, commands=True))
        elif DOCKERFILES.search(name):
            edits = read(lambda: _dockerfile_edits(text))
        else:
            edits = read(lambda: _text_edits(text) + _text_comment_edits(name, text))
    elif (code := read(lambda: _code(text, GRAMMARS[name[name.rfind(".") :]], starts))) is None:
        found = picked = edits = None  # code its grammar cannot read is not sent
    elif name.endswith(".py"):
        tokens = read(lambda: _python_tokens(text, lines))
        found = read(lambda: _python(text, lines))
        picked = None if tokens is None else read(lambda: _python_picks(tokens))
        edits = read(lambda: _code_edits(text, *code[:2]))
    else:
        language = {".kt": "kt", ".java": "java", ".cs": "cs"}.get(name[name.rfind(".") :], "js")
        tokens = code[2]
        statements = {
            "java": lambda: _jvm(text, tokens, starts, False),
            "kt": lambda: _jvm(text, tokens, starts, True),
            "cs": lambda: _csharp(text, tokens),
            "js": lambda: _javascript(text, tokens),
        }[language]
        found, picked = read(statements), read(lambda: _code_picks(text, tokens, starts, language))
        edits = read(lambda: _code_edits(text, *code[:2]))
    if edits is None:  # what cannot be blanked is not sent
        return None, None, False
    edits = _merged(edits)
    items, cut = _items(text, lines, picked or [], edits)
    if found is not None:
        found = [[bisect_right(starts, start), _blanked(text, edits, start, end)] for start, end in found]
    return found, None if picked is None else items, cut


def _lines(text: str) -> list[tuple[int, int]]:
    """Each line as (start, end), its line end left out."""
    lines, start = [], 0
    for end in _LINE_END.finditer(text):
        lines.append((start, end.start()))
        start = end.end()
    return [*lines, (start, len(text))]


def _steps(text: str, lines: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Every line that names an installer, with the lines it continues onto with a trailing `\\`."""
    found, k = [], 0
    while k < len(lines):
        first = k
        if INSTALLERS.search(text, *lines[k]):
            while text[slice(*lines[k])].endswith("\\") and k + 1 < len(lines):
                k += 1
            found.append((lines[first][0], lines[k][1]))
        k += 1
    return found


def _python(text: str, lines: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Every `import` and `from ... import` statement, wherever it is, from Python's own parser. A file that
    does not parse is read a line at a time: a line that starts with `import`, or with `from` and holds
    `import` later, is one statement."""
    try:
        with warnings.catch_warnings():  # an invalid escape in a string is the file's business
            warnings.simplefilter("ignore")
            module = ast.parse(text)
    except Exception:  # SyntaxError, and RecursionError or MemoryError on a deeply nested file
        found = []
        for start, end in lines:
            line = text[start:end]
            if _LINE_IMPORT.match(statement := line.strip(" \t")):
                first = start + len(line) - len(line.lstrip(" \t"))
                found.append((first, first + len(statement)))
        return found

    def offset(number: int, column: int) -> int:  # the parser counts columns in UTF-8 bytes
        start, end = lines[number - 1]
        line = text[start:end]
        return start + (column if line.isascii() else len(line.encode()[:column].decode()))

    nodes = sorted(
        (node.lineno, node.col_offset, node.end_lineno, node.end_col_offset)
        for node in ast.walk(module)
        if isinstance(node, (ast.Import, ast.ImportFrom))
    )
    return [(offset(line, column), offset(end_line, end_column)) for line, column, end_line, end_column in nodes]


def _reader(text: str, tokens: list):
    """`word(j)` and `kind(j)`: the text and the kind of token j, or "" before the first and past the last."""

    def word(j: int) -> str:
        return text[tokens[j][1] : tokens[j][2]] if 0 <= j < len(tokens) else ""

    def kind(j: int) -> str:
        return tokens[j][0] if 0 <= j < len(tokens) else ""

    return word, kind


def _javascript(text: str, tokens: list) -> list[tuple[int, int]]:
    """`import ... from "m"`, `import "m"`, `export ... from "m"` and `import x = require("m")`, with import
    attributes and a trailing `;`, and `require("m")` and `import("m")` calls of one string literal."""

    word, kind = _reader(text, tokens)

    def call(j: int) -> int | None:  # `require("m")` or `import("m")` at j: where it ends
        return j + 3 if word(j + 1) == "(" and kind(j + 2) == "str" and word(j + 3) == ")" else None

    def tail(j: int) -> int:  # the module's string at j, then any `with { ... }` and `;`
        if word(j + 1) in ("with", "assert") and word(j + 2) == "{":
            k = j + 3
            while k < len(tokens) and word(k) != "}":
                k += 1
            j = k if k < len(tokens) else j
        return j + 1 if word(j + 1) == ";" else j

    def declaration(i: int) -> int | None:  # `import` at i, as a statement: where it ends
        if word(i + 1) == "(":
            return call(i)
        if kind(i + 1) == "str":
            return tail(i + 1)
        j = i + 1
        while j < len(tokens):
            if word(j) == "from" and kind(j + 1) == "str" and j > i + 1:
                return tail(j + 1)
            if word(j) == "=":
                end = call(j + 1) if word(j + 1) == "require" else None
                return None if end is None else (end + 1 if word(end + 1) == ";" else end)
            if (
                kind(j) != "id"
                and word(j) not in ("{", "}", ",", "*")
                and not (kind(j) == "str" and word(j - 1) in "{,")
            ):
                return None
            j += 1
        return None

    def reexport(i: int) -> int | None:  # `export` at i: where `export ... from "m"` ends
        j = i + 1 + (word(i + 1) == "type")
        if word(j) == "*":
            j += 1 + 2 * (word(j + 1) == "as")
        elif word(j) == "{":
            while j < len(tokens) and word(j) != "}":
                if kind(j) not in ("id", "str") and word(j) not in ("{", ","):
                    return None
                j += 1
            j += 1
        else:
            return None
        return tail(j + 1) if word(j) == "from" and kind(j + 1) == "str" else None

    found, i = [], 0
    while i < len(tokens):
        end, keyword = None, word(i)
        if tokens[i][0] == "id" and (not i or word(i - 1) != "."):
            if keyword == "import":
                end = declaration(i)
            elif keyword == "export":
                end = reexport(i)
            elif keyword == "require":
                end = call(i)
        if end is None:
            i += 1
            continue
        found.append((tokens[i][1], tokens[end][2]))
        i = end + 1
    return found


def _jvm(text: str, tokens: list, starts: list[int], kotlin: bool) -> list[tuple[int, int]]:
    """Java's and Kotlin's `package` declaration and imports (static, wildcard, Kotlin's `as`), with a
    trailing `;`. Kotlin's `import` and `package` are words a name may use, so there they open a line."""

    word, kind = _reader(text, tokens)

    found, i = [], 0
    while i < len(tokens):
        keyword, start = word(i), tokens[i][1]
        if kind(i) != "id" or keyword not in ("package", "import") or (i and word(i - 1) == "."):
            i += 1
            continue
        # The first word on its line, or after a `;`.
        opens = not i or word(i - 1) == ";" or bisect_right(starts, tokens[i - 1][1]) < bisect_right(starts, start)
        if kotlin and not opens:
            i += 1
            continue
        j = i + 1 + (keyword == "import" and word(i + 1) == "static" and kind(i + 2) == "id")
        if kind(j) != "id":
            i += 1
            continue
        while word(j + 1) == "." and (kind(j + 2) == "id" or word(j + 2) == "*"):
            j += 2
            if word(j) == "*":
                break
        if keyword == "import" and word(j + 1) == "as" and kind(j + 2) == "id":
            j += 2
        j += word(j + 1) == ";"
        found.append((start, tokens[j][2]))
        i = j + 1
    return found


def _csharp(text: str, tokens: list) -> list[tuple[int, int]]:
    """Every `namespace` declaration (a block-scoped one without its brace) and `using` directive: `using X;`,
    `global using X;`, `using static X.Y;` and `using A = X.Y;`. A `using (...)` or `using var` statement
    disposes of something and is no directive."""

    word, kind = _reader(text, tokens)

    def name(j: int) -> int | None:  # a qualified name from j, generic arguments included: where it ends
        if kind(j) != "id":
            return None
        while word(j + 1) == "." and kind(j + 2) == "id" or word(j + 1) == ":" == word(j + 2) and kind(j + 3) == "id":
            j += 2 if word(j + 1) == "." else 3
        if word(j + 1) == "<":
            depth = 0
            for k in range(j + 1, len(tokens)):
                depth += {"<": 1, ">": -1}.get(word(k), 0)
                if word(k) in (";", "{", "}"):
                    return None
                if not depth:
                    return k
            return None
        return j

    found, i = [], 0
    while i < len(tokens):
        keyword, end = word(i), None
        start = tokens[i - 1][1] if keyword == "using" and i and word(i - 1) == "global" else tokens[i][1]
        if kind(i) != "id" or (i and word(i - 1) == "."):
            pass
        elif keyword == "namespace" and (j := name(i + 1)) is not None:
            end = j + 1 if word(j + 1) == ";" else j if word(j + 1) == "{" else None
        elif keyword == "using" and kind(i + 1) == "id" and word(i + 2) == "=" and word(i + 1) != "static":
            k = i + 3
            while k < len(tokens) and word(k) not in (";", "{", "}"):
                k += 1
            end = k if word(k) == ";" else None
        elif keyword == "using" and (j := name(i + 1 + (word(i + 1) == "static"))) is not None:
            end = j + 1 if word(j + 1) == ";" else None
        if end is None:
            i += 1
            continue
        found.append((start, tokens[end][2]))
        i = end + 1
    return found


# --- Lines ---------------------------------------------------------------------------------------------
#
# A pick is a token that makes its line evidence: an address literal, a string in a decorator's arguments, an
# environment read, a route export, and in a step file a line with an address or a step word. Each is a span
# of line numbers, (first, last). Only `(` and `[` are brackets here: a `{` opens a block as often as an
# object, and the tokens do not tell which. A pick inside a bracket opened on an earlier line starts at the
# line where the innermost one opened, and it goes on until every bracket opened on its lines has closed, so a
# call split over lines arrives whole; it holds at most MAX_PICK_LINES, its own first line always. A
# decorator's string picks instead the whole run of decorators directly above the declaration they decorate,
# from the run's first line to the declaration's, whichever of them holds the string; a run longer than
# MAX_RUN_LINES sends the string's own pick and the declaration's line.


def _extent(
    first: int, last: int, opened: int | None, run: tuple[int, int] | None, reach: dict[int, int]
) -> list[tuple[int, int]]:
    """The spans of a pick whose token runs from line `first` to line `last`, inside a bracket that opened on
    line `opened`, and for a decorator's string, `run`: the run's first line and the declaration's. `reach` is,
    by line, the last line a bracket opened on it closes on."""
    if run is not None and run[1] - run[0] < MAX_RUN_LINES:
        return [run]
    start = min(first, max(first if opened is None else opened, last - MAX_PICK_LINES + 1))
    end = max(last, *(reach.get(k, last) for k in range(start, last + 1)))
    own = (start, min(end, start + MAX_PICK_LINES - 1))
    return [own] if run is None else [own, (run[1], run[1])]


def _items(
    text: str, lines: list[tuple[int, int]], spans: list[tuple[int, int]], edits: list[tuple[int, int, str]]
) -> tuple[list[list], bool]:
    """The picks as items, each [first line, the whole lines as the file has them, secrets blanked by `edits`],
    those that touch or overlap as one, and whether a pick was left out for holding a line over MAX_LINE_CHARS."""
    kept = [
        (first, last)
        for first, last in spans
        if all(lines[k][1] - lines[k][0] <= MAX_LINE_CHARS for k in range(first - 1, last))
    ]
    merged: list[list[int]] = []
    for first, last in sorted(kept):
        if merged and first <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], last)
        else:
            merged.append([first, last])
    items = [[first, _blanked(text, edits, lines[first - 1][0], lines[last - 1][1])] for first, last in merged]
    return items, len(kept) < len(spans)


def _env_reads() -> dict[str, list[list[str]]]:
    """Each of ENV_READS as its tokens, by its last token."""
    reads: dict[str, list[list[str]]] = {}
    for read in ENV_READS:
        words = re.findall(r"\w+|\S", read)
        reads.setdefault(words[-1], []).append(words)
    return reads


_ENV_READS = _env_reads()


def _step_picks(text: str, lines: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Every line with an address or a step word outside a comment, with the lines it continues onto with a
    trailing `\\`."""
    found = []
    for k, (start, end) in enumerate(lines):
        line = text[start:end]
        if _STEP_LINE.search(line, 0, comment.start() if (comment := _STEP_COMMENT.search(line)) else len(line)):
            last = k
            while text[slice(*lines[last])].endswith("\\") and last + 1 < len(lines) and last - k + 1 < MAX_PICK_LINES:
                last += 1
            found.append((k + 1, last + 1))
    return found


def _python_tokens(text: str, lines: list[tuple[int, int]]) -> list[tokenize.TokenInfo]:
    """Python's own tokens of the code, fed the lines as `_lines` counts them (TokenError or SyntaxError when
    it does not tokenize)."""
    rows = iter([text[start:end] + "\n" for start, end in lines])
    return list(tokenize.generate_tokens(lambda: next(rows, "")))


def _python_picks(tokens: list[tokenize.TokenInfo]) -> list[tuple[int, int]]:
    """The picks of Python code, from its tokens (_python_tokens). A decorator is the line an `@` opens, and its
    arguments are the strings inside its brackets."""
    # Each pick's first line, last line, enclosing bracket's line and, for a decorator's string, its run's lines.
    picks: list[tuple[int, int, int | None, tuple[int, int] | None]] = []
    opened: list[int] = []  # the line of each `(` and `[` open
    reach: dict[int, int] = {}
    code: list[tuple[str | None, int, int | None]] = []  # each token: its text when a name or operator, line, bracket
    statement, decorator = True, False
    run: int | None = None  # the first line of a run of decorators, until its declaration
    decorated: list[tuple[int, int, int | None]] = []  # the strings in the run's arguments, as picks without a run
    literal: list = []  # an f-string's literal part, as consecutive pieces: their text, first line, last line

    def string(value: str, first: int, last: int, bracket: int | None) -> None:
        if decorator and bracket is not None:
            decorated.append((first, last, bracket))
        elif ADDRESS_LITERAL.match(value):
            picks.append((first, last, bracket, None))

    for token in tokens:
        kind, value, (row, _), (end_row, _) = token.type, token.string, token.start, token.end
        if literal and kind != tokenize.FSTRING_MIDDLE:
            string(
                "".join(piece for piece, _, _ in literal), literal[0][1], literal[-1][2], opened[-1] if opened else None
            )
            literal = []
        if kind in (tokenize.COMMENT, tokenize.NL, tokenize.ENCODING, tokenize.ENDMARKER):
            continue
        if kind == tokenize.NEWLINE:
            statement, decorator = True, False
            continue
        if kind in (tokenize.INDENT, tokenize.DEDENT):
            continue
        if statement:
            if kind == tokenize.OP and value == "@":
                decorator = True
                run = row if run is None else run
            elif run is not None:  # the declaration the run of decorators before it decorates
                picks += [(*found, (run, row)) for found in decorated]
                run, decorated = None, []
            statement = False
        bracket = opened[-1] if opened else None
        code.append((value if kind in (tokenize.NAME, tokenize.OP) else None, row, bracket))
        if kind == tokenize.OP and value in ("(", "["):
            opened.append(row)
        elif kind == tokenize.OP and value in (")", "]") and opened:
            first = opened.pop()
            reach[first] = max(reach.get(first, end_row), end_row)
        elif kind == tokenize.STRING:
            quotes = re.match(r"[A-Za-z]*('''|\"\"\"|'|\")", value)
            string(value[quotes.end() : len(value) - len(quotes[1])], row, end_row, bracket)
        elif kind == tokenize.FSTRING_MIDDLE:
            literal.append((value, row, end_row))
        for words in _ENV_READS.get(code[-1][0], ()):
            if [word for word, _, _ in code[-len(words) :]] == words:
                _, first, bracket = code[-len(words)]
                picks.append((first, end_row, bracket, None))
    picks += [(*found, None) for found in decorated]  # decorators the file ends with decorate nothing
    return [span for pick in picks for span in _extent(*pick, reach)]


# Where a C# attribute list may open: first in a declaration or a parameter.
_BEFORE_ATTRIBUTE = {"", ";", "{", "}", "]", "(", ","}


def _code_picks(text: str, tokens: list, starts: list[int], language: str) -> list[tuple[int, int]]:
    """The picks of TS/JS, Java, Kotlin or C# code, from its grammar's tokens (_code). A decorator or annotation is
    `@name(...)` (a dotted name, Kotlin's `@target:name` too), and a C# attribute list `[Name(...), ...]` where
    a declaration or a parameter may start."""
    word, kind = _reader(text, tokens)

    def line(offset: int) -> int:
        return bisect_right(starts, offset)

    # Where each bracket, braces included, closes (its index); the `(` or `[` each token is inside (its index),
    # and by line, the last line a `(` or `[` opened on it closes on.
    closes: dict[int, int] = {}
    inside: list[int | None] = []
    reach: dict[int, int] = {}
    opened: list[int] = []
    parens: list[int] = []
    for j, (token, start, _) in enumerate(tokens):
        inside.append(parens[-1] if parens else None)
        if token == "punct" and text[start] in "([{":
            opened.append(j)
            if text[start] != "{":
                parens.append(j)
        elif token == "punct" and text[start] in ")]}" and opened:
            closes[opened.pop()] = j
            if text[start] != "}" and parens:
                first, last = line(tokens[parens.pop()][1]), line(start)
                reach[first] = max(reach.get(first, last), last)

    def annotation(j: int) -> tuple[int | None, int] | None:  # one at j: its `(` (None without arguments) and its end
        if language == "cs":
            if word(j) != "[" or word(j - 1) not in _BEFORE_ATTRIBUTE or j not in closes:
                return None
            k = j + 1 + 2 * (kind(j + 1) == "id" and word(j + 2) == ":")  # `assembly:`, `return:`
            while kind(k) == "id":
                while word(k + 1) == "." and kind(k + 2) == "id":
                    k += 2
                k += 1
                if word(k) == "(" and k in closes:
                    k = closes[k] + 1
                if word(k) != ",":
                    break
                k += 1
            return (j, closes[j] + 1) if k == closes[j] else None
        if kind(j) != "id" or not word(j).startswith("@"):
            return None
        k = j
        while word(k + 1) in (".", ":") and kind(k + 2) == "id":
            k += 2
        return (k + 1, closes[k + 1] + 1) if word(k + 1) == "(" and k + 1 in closes else (None, k + 1)

    # The tokens inside the arguments of each run of decorators directly above a declaration (annotations nested
    # in them included), each with the token the run starts at and the token its declaration starts at.
    decorated: dict[int, tuple[int, int]] = {}
    j = 0
    while j < len(tokens):
        if annotation(j) is None:
            j += 1
            continue
        run, arguments = j, []
        while (found := annotation(j)) is not None:
            if found[0] is not None:
                arguments += range(found[0] + 1, closes[found[0]])
            j = found[1]
        decorated.update(dict.fromkeys(arguments, (run, j)))

    spans: list[tuple[int, int]] = []

    def pick(first: int, last: int, run: tuple[int, int] | None = None) -> None:
        # tokens `first` to `last`; for a decorator's string, the tokens its run and its declaration start at
        opened = None if inside[first] is None else line(tokens[inside[first]][1])
        end = line(max(tokens[last][1], tokens[last][2] - 1))
        decorators = None if run is None else (line(tokens[run[0]][1]), line(tokens[run[1]][1]))
        spans.extend(_extent(line(tokens[first][1]), end, opened, decorators, reach))

    for j, (token, start, end) in enumerate(tokens):
        if token in ("str", "text"):
            value = text[start + 1 : end - 1] if token == "str" else text[start:end]
            if j in decorated:
                run, declaration = decorated[j]  # decorators the file ends with decorate nothing
                pick(j, j, (run, declaration) if declaration < len(tokens) else None)
            elif ADDRESS_LITERAL.match(value):
                pick(j, j)
        elif token in ("id", "punct"):
            for words in _ENV_READS.get(word(j), ()):
                first = j - len(words) + 1
                if all(kind(k) in ("id", "punct") and word(k) == w for k, w in zip(range(first, j + 1), words)):
                    pick(first, j)
            if language == "js" and word(j) in ROUTE_EXPORTS and kind(j) == "id" and _exported(word, j):
                pick(j, j)
    return spans


def _exported(word: Callable[[int], str], j: int) -> bool:
    """Whether the name at j is what an `export` names: `export [async] function NAME`, `export const|let|var
    NAME`, or `NAME` (or `x as NAME`) in an `export { ... }` list or an exported binding's `{ ... }`
    (`export const { GET, POST } = handlers`)."""
    if word(j - 1) == "function":
        return word(j - 2) == "export" or word(j - 2) == "async" and word(j - 3) == "export"
    if word(j - 1) in ("const", "let", "var"):
        return word(j - 2) == "export"
    if word(j + 1) == "as":
        return False
    k = j - 1 - (word(j - 1) == "as") * 2
    while k >= 0 and word(k) not in ("{", "}", ";"):
        k -= 1
    bound = word(k - 1) in ("const", "let", "var")
    return word(k) == "{" and word(k - 1 - bound) == "export"


# --- Secrets ----------------------------------------------------------------------------------------------
#
# Each format is read by its own scanner into edits, (start, end, mark): text[start:end] is written as `mark`
# followed by the line ends it held, so a blanked file, and whole lines cut from one, keep their line numbers.
# Code (_code_edits) sends the text of a string literal only in a shape the interface reads, in every form its
# grammar parses, and keeps its quotes; YAML (_yaml_edits), JSON (_json_edits) and settings files
# (_settings_edits) write a secret's value as `""`. Whatever is text rather than code or structure (a string's
# text, a scalar, a step file's line) is blanked as text (_text_edits), and every comment, in every format, to
# its markers (_comment_edits). Every pattern here runs in linear time: each
# run has one possessive quantifier, and nothing is matched lazily up to a lookahead.

_UNSEPARATED = str.maketrans("", "", "_-.")
# A key's words: `SMTP_PASS`, `smtpPass`, `mail.pass` and `APIPass` all end in the word `pass`.
_KEY_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
# A URL's userinfo, `user:password@` or a DSN's `key@`, before its host (not an image's `name@sha256:`).
_USERINFO = re.compile(r"(?<=://)[^\s/?#@\"'\\]*+@(?=[\w.-]++(?::\d++)?+(?![\w.:@-]))")
# A credential in text: a bearer token anywhere, and an Authorization value written as `<scheme> <credential>`
# (`Authorization: Basic dXNlcg==`, `-H "Authorization: token ghp_x"`), the scheme with it.
_CREDENTIAL = re.compile(
    r"(?i)(?<![\w-])(?:bearer[ \t]++(?P<token>[^\s\"'`\\]++)"
    r"|[\w-]*authorization\\?+[\"']?+[ \t]*+[:=][ \t]*+\\?+[\"'`]?+(?P<value>[a-z][\w.-]*+[ \t]++[^\s\"'`\\]++))"
)
# In text, a key and what joins it to its value: `=` or `:` with any white space around it, after the key's
# own closing quote when it has one (`"token": "abc"`, `password=\"pw\"` inside a string), or a command's flag
# and white space (`--password pw`).
_PAIR = re.compile(
    r"(?<![\w.-])(?:(?P<flag>--?+[\w.-]++)[ \t]++(?=[^\s=:-])"
    r"|(?P<key>[\w.-]++)(?:\\?+[\"'])?+[ \t]*+(?P<sep>[=:])(?P<space>[ \t]*+))"
)
# A line, or a quoted string, that is nothing but a key and its value after `=`, as an env file or a list of
# them writes it (`- DB_PASSWORD=correct horse`, `"API_TOKEN=a b"`): the value runs to its end, spaces included,
# but for a continuation's `\`. A value that opens with a quote is left to _PAIR, which keeps its quotes.
_ASSIGNMENT = re.compile(
    r"[ \t]*+(?:[A-Za-z]{0,2}(?P<quote>[\"'`]))?(?P<key>[A-Za-z_][\w.-]*+)[ \t]*+=[ \t]*+"
    r"(?P<value>[^\s\"'`=][^\r\n]*?)(?(quote)(?P=quote))(?:[ \t]++\\)?[ \t]*+"
)
# A quoted value in text, in every quoting the files sent write: triple quotes (across lines), double, single
# and back quotes, and double or single quotes escaped inside a string.
_QUOTED = re.compile(
    r'"""(?:[^"\\]|\\.|"(?!""))*+"""'
    r"|'''(?:[^'\\]|\\.|'(?!''))*+'''"
    r'|"[^"\\\r\n]*+(?:\\.[^"\\\r\n]*+)*+"'
    r"|'[^'\r\n]*+'"
    r"|`[^`\\\r\n]*+(?:\\.[^`\\\r\n]*+)*+`"
    r'|\\"[^"\\\r\n]*+\\"'
    r"|\\'[^'\\\r\n]*+\\'",
    re.S,
)
# A value in text that is not quoted: up to `;`, `&`, a quote, a backslash or white space.
_BARE = re.compile(r"[^;&\"'`\\\s=][^;&\"'`\\\s]*+")
# A `user:password` after a command's `-u` or `--user` (`curl -u bot:pw`, `--user=bot:pw`, `-ubot:pw`); a quoted
# one's password runs to its closing quote, spaces included (`-u "bot:a b"`), or to the line's end without one.
_USER = re.compile(
    r"(?<![\w-])(?:-u[ \t]*+|--user(?:[ \t]++|=))(?:\"[^\s:\"\\]*+:(?P<double>[^\"\r\n]*+)"
    r"|'[^\s:'\\]*+:(?P<single>[^'\r\n]*+)|[^\s:\"'\\]*+:(?P<password>[^\s\"'\\]++))"
)
# A command's flag, as an item of a sequence of arguments, and the flags whose next item is `user:password`.
_FLAG = re.compile(r"--?+[A-Za-z][\w.-]*+")
USER_FLAGS = ("-u", "--user")
# A string literal's text that names a key: a name, a dotted or a `:` configuration path.
_KEY_TEXT = re.compile(r"[\w.:-]++")
# A YAML document's start or end, and the line that makes one a Kubernetes Secret.
_DOCUMENT = re.compile(r"(?:---|\.\.\.)(?:[ \t]|\Z)")
_KUBERNETES_SECRET = re.compile(r"kind:[ \t]*+(?P<q>[\"']?+)Secret(?P=q)[ \t]*+(?:#.*)?\Z")
# YAML: the white space before a line's first node, a block sequence's `-`, white space and a node's anchors
# and tags, a block mapping's key and its `:`, a block scalar's indicator (`|`, `>-`), a quoted scalar (across
# lines; one never closed runs to the end), a plain scalar inside a flow collection, and a comment.
_YAML_INDENT = re.compile(r"[ \t]*+")
_YAML_ITEM = re.compile(r"-(?:[ \t]++|\Z)")
_YAML_PROPERTIES = re.compile(r"[ \t]*+(?:[&!][^\s,\[\]{}]*+[ \t]*+)*+")
_YAML_KEY = re.compile(
    r"(?P<key>\"[^\"\\\r\n]*+(?:\\.[^\"\\\r\n]*+)*+\"|'[^'\r\n]*+(?:''[^'\r\n]*+)*+'"
    r"|[^\s#:\"'\[\]{},&*!|>%@`][^:\r\n]*+(?::(?![ \t]|\Z)[^:\r\n]*+)*+)[ \t]*+:(?=[ \t]|\Z)"
)
_YAML_BLOCK_SCALAR = re.compile(r"[|>][-+0-9]*+(?=[ \t]|\Z)")
_YAML_QUOTED = {'"': re.compile(r'"[^"\\]*+(?:\\.[^"\\]*+)*+"?+', re.S), "'": re.compile(r"'[^']*+(?:''[^']*+)*+'?+")}
_YAML_FLOW_PLAIN = re.compile(
    r"(?:[^\s,\[\]{}:]|:(?=[^\s,\[\]{}]))*+"
    r"(?:[ \t]++(?:[^\s,\[\]{}:#]|:(?=[^\s,\[\]{}]))(?:[^\s,\[\]{}:]|:(?=[^\s,\[\]{}]))*+)*+"
)
_YAML_COMMENT = re.compile(r"(?<![^ \t\r\n])#")
# A settings line's key and separator: `.env.example` (`export` too), a properties file (white space alone
# too), an INI file (`setup.cfg`, `.gitmodules`).
_SETTING = re.compile(r"[ \t]*+(?:export[ \t]++)?+(?P<key>[\w.-]++)[ \t]*+(?P<sep>[=:]?+)[ \t]*+")
# A properties line that goes on to the next: it ends in an odd number of `\`.
_CONTINUED = re.compile(r"(?<!\\)(?:\\\\)*+\\\Z")
# TOML: a key's part (bare or quoted), a string in each of its forms (one never closed runs to the end), the
# rest of a scalar (a number, a date, a boolean), and white space with comments inside an array or inline table.
_TOML_KEY = re.compile(r"[ \t]*+([\w-]++|\"(?:[^\"\\\r\n]|\\.)*+\"|'[^'\r\n]*+')[ \t]*+")
_TOML_STRING = re.compile(
    r'"""(?:[^"\\]|\\.|"(?!""))*+(?:"""(?:""?+)?+|\Z)'
    r"|'''(?:[^']|'(?!''))*+(?:'''(?:''?+)?+|\Z)"
    r'|"(?:[^"\\\r\n]|\\.)*+"?+'
    r"|'[^'\r\n]*+'?+",
    re.S,
)
_TOML_SCALAR = re.compile(r"[^\s,\[\]{}#\"']++")
_TOML_SPACE = re.compile(r"[ \t]*+")
_TOML_GAP = re.compile(r"\s*+")
# XML (Maven, MSBuild and NuGet files): a comment, CDATA, a declaration or processing instruction, a tag with its
# attributes, text, and a tag's attribute.
_XML_PIECE = re.compile(
    r"<!--.*?(?:-->|\Z)|<!\[CDATA\[(?P<cdata>.*?)(?:\]\]>|\Z)|<[?!].*?(?:>|\Z)"
    r"|<(?P<close>/?+)(?P<name>[^\s/>]++)(?P<attributes>(?:[^>\"']|\"[^\"]*+\"|'[^']*+')*+)(?P<end>/?+>|\Z)"
    r"|[^<]++|<",
    re.S,
)
_XML_ATTRIBUTE = re.compile(r"(?P<key>[^\s=/>]++)\s*+=\s*+(?P<value>\"[^\"]*+\"|'[^']*+')")
# A Dockerfile: a parser directive (`# escape=``), an instruction's name, a heredoc it opens, and its arguments'
# words for each escape character, quoted or escaped white space inside a word.
_DOCKER_DIRECTIVE = re.compile(r"[ \t]*+#[ \t]*+(\w++)[ \t]*+=[ \t]*+(\S*+)[ \t]*+\Z")
_DOCKER_INSTRUCTION = re.compile(r"[ \t]*+(\w++)")
_DOCKER_EXEC = re.compile(r"\[[ \t]*+\"")
_DOCKER_HEREDOC = re.compile(r"<<(-?+)[ \t]*+([\"']?+)(\w++)\2")
_DOCKER_WORDS = {
    escape: re.compile(rf"(?:[^\s\"'{e}]|{e}.|\"(?:[^\"{e}]|{e}.)*+\"?+|'[^']*+'?+)++", re.S)
    for escape, e in (("\\", r"\\"), ("`", "`"))
}
# JSON with comments, as .NET reads appsettings: a comment, a string, punctuation, white space, the rest.
_JSON_TOKEN = re.compile(r'//[^\r\n]*|/\*.*?(?:\*/|\Z)|"(?:[^"\\\r\n]|\\.)*"|[{}\[\]:,]|\s+|[^\s{}\[\]:,"/]+|.', re.S)
# Code: operators that compare rather than assign, the operators that give a default (`??`, `||`, Kotlin's
# `?:`; Python's `or` is a name), and the characters an operator is made of.
_COMPARISONS = ("==", "===", "!=", "!==", "<=", ">=")
_DEFAULTS = ("??", "||", "?:")


def _secret(key: str) -> bool:
    """Whether a value under this key is blanked (SECRET_WORDS)."""
    words = [word.lower() for word in _KEY_WORD.findall(key)]
    if words and words[-1] in VERSION_WORDS:
        return False
    name = key.strip("\"'").lower().translate(_UNSEPARATED)
    if name.endswith(SECRET_SUFFIXES) or any(word in name for word in SECRET_WORDS):
        return True
    return any(word in SECRET_NAMES for word in words)


def _secret_flag(word: str) -> bool:
    """Whether the word is a command's flag that names a secret key (`--password`, `-api-key`): in a sequence of
    arguments, the item after it is the secret."""
    return _FLAG.fullmatch(word) is not None and _secret(word)


def _item_edits(text: str, before: str, start: int, end: int) -> list[tuple[int, int, str]]:
    """What the item at text[start:end] of a sequence, quoted or not, is blanked by after the item `before`:
    after a flag of USER_FLAGS (`["curl", "--user", "bot:pw"]`), the part after the first `:`, quotes and user
    kept, as _USER does within a line; and where it is nothing but a secret key and its value, all of the
    value (_assignment_edits). After a secret flag the whole item is the secret (_secret_flag)."""
    edits = _assignment_edits(text, start, end)
    if before in USER_FLAGS:
        last = end - 1 if end - start > 1 and text[start] in "\"'" and text[end - 1] == text[start] else end
        colon = text.find(":", start, last)
        edits += [(colon + 1, last, "")] if 0 <= colon < last - 1 else []
    return edits


def _merged(edits: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """The edits in order, those that overlap as one."""
    merged: list[tuple[int, int, str]] = []
    for start, end, mark in sorted(edits):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end), merged[-1][2])
        elif start < end:
            merged.append((start, end, mark))
    return merged


def _blanked(text: str, edits: list[tuple[int, int, str]], start: int = 0, end: int | None = None) -> str:
    """text[start:end] with the merged `edits` made in it: each writes its mark where it starts, and the line
    ends of what it covered."""
    end = len(text) if end is None else end
    parts, at = [], start
    for first, last, mark in edits[bisect_right(edits, start, key=lambda edit: edit[1]) :]:
        if first >= end:
            break
        cut = (max(first, start), min(last, end))
        parts += [text[at : cut[0]], mark if first >= start else "", *_LINE_END.findall(text, *cut)]
        at = cut[1]
    return "".join(parts) + text[at:end]


def blank_secrets(name: str, text: str) -> str:
    """The manifest's or configuration file's text with every value under a secret key (_secret) written `""`,
    and the rest blanked as text (_text_edits). Keys, hosts, service names, images and packages stay, and so does
    every line: the service reads those, never a secret. Under a key is also everything a collection holds (a
    JSON object or array, a YAML block or flow collection, a TOML table, array or inline table, an XML element),
    and every line of a multi-line value. In a YAML mapping whose `name` names a secret key, its `value` is
    secret too (a Kubernetes container's env), and a Kubernetes `Secret` document is sent as empty lines, so the
    lines after it keep their numbers. In a manifest, a key under a collection of packages (LISTED) names one
    and is never secret, and a lockfile or version catalog (PACKAGE_LISTS) is blanked only for its credentials.
    A JSON Schema is blanked in all of the data it holds (SCHEMA_DATA)."""
    lists = LISTED if MANIFESTS.search(name) else None
    if PACKAGE_LISTS.search(name):
        edits = _credential_edits(text)
    elif name.endswith(".json"):
        edits = _json_edits(text, lists, schema=SCHEMAS.search(name) is not None)
    elif name.endswith(YAML):
        edits = _yaml_edits(text)
    elif name.endswith(".toml"):
        edits = _toml_edits(text, lists)
    elif name.endswith(".properties"):
        edits = _settings_edits(text, "properties")
    elif name.rsplit("/", 1)[-1].startswith(".env"):
        edits = _settings_edits(text, "env")
    elif name.endswith((".cfg", ".gitmodules")):
        edits = _settings_edits(text, "ini", lists)
    elif name.endswith((".xml", "proj", ".props", ".config")):
        edits = _xml_edits(text)
    else:
        edits = _text_edits(text) + _assignment_edits(text) + _text_comment_edits(name, text)
    return _blanked(text, _merged(edits))


def _credential_edits(text: str, start: int = 0, end: int | None = None) -> list[tuple[int, int, str]]:
    """What text[start:end] is blanked by wherever it is, whatever key it is under: a URL's userinfo and a
    credential (_CREDENTIAL)."""
    end = len(text) if end is None else end
    edits = [(found.start(), found.end(), "") for found in _USERINFO.finditer(text, start, end)]
    for found in _CREDENTIAL.finditer(text, start, end):
        group = "token" if found["token"] else "value"
        edits.append((found.start(group), found.end(group), ""))
    return edits


def _text_edits(text: str, start: int = 0, end: int | None = None) -> list[tuple[int, int, str]]:
    """What text[start:end] is blanked by as text, whatever file it is in: its credentials (_credential_edits),
    the password of a `-u` or `--user` (_USER), and a secret key's value after `=`, after `:` and white space
    or before a quoted string after `:`, or after a flag (_PAIR). A quoted value keeps its quotes."""
    end = len(text) if end is None else end
    edits = _credential_edits(text, start, end)
    for found in _USER.finditer(text, start, end):
        group = next(group for group in ("double", "single", "password") if found[group] is not None)
        edits.append((found.start(group), found.end(group), ""))
    at = start
    for pair in _PAIR.finditer(text, start, end):
        if pair.start() < at or not _secret(pair["flag"] or pair["key"]):
            continue
        if quoted := _QUOTED.match(text, pair.end(), end):
            quotes = 3 if quoted[0][:3] in ('"""', "'''") else 2 if quoted[0][0] == "\\" else 1
            edits.append((quoted.start() + quotes, quoted.end() - quotes, ""))
            at = quoted.end()
        elif (pair["flag"] or pair["sep"] == "=" or pair["space"]) and (bare := _BARE.match(text, pair.end(), end)):
            edits.append((bare.start(), bare.end(), ""))
            at = bare.end()
    return edits


def _assignment_edits(text: str, start: int = 0, end: int | None = None) -> list[tuple[int, int, str]]:
    """What text[start:end] is blanked by where it is an env file's line or an item of a list of them, rather
    than a command's: in each of its lines that is nothing but a secret key and its value (_ASSIGNMENT), all
    of the value, spaces included (`- DB_PASSWORD=correct horse`, `"API_TOKEN=a b"`), quotes kept."""
    end = len(text) if end is None else end
    edits = []
    line = start
    while line <= end:
        eol = _LINE_END.search(text, line, end)
        stop = end if eol is None else eol.start()
        if (whole := _ASSIGNMENT.fullmatch(text, line, stop)) and _secret(whole["key"]):
            edits.append((whole.start("value"), whole.end("value"), ""))
        line = end + 1 if eol is None else eol.end()
    return edits


# In a comment, what it says: every word but the marker that opens or closes it.
_COMMENT_WORD = re.compile(r"(?<!\S)(?!(?://+|/\*+|\*+/|\*+|#+|;+|!|<!--|-->)(?!\S))\S++")


# In text, what can open a comment or hide one: a quoted string on its line, and a `#` at a line's start or after
# white space (a shell's, a requirements file's comment; `https://a/#x` and `${#v}` are none).
_HASH_TOKEN = re.compile(r"\"(?:[^\"\\\r\n]|\\.)*+\"?+|'[^'\r\n]*+'?+|(?P<comment>(?<!\S)#[^\r\n]*+)|[^\"'#]++|#")
# In Groovy and Kotlin script (a Jenkinsfile, `build.gradle`, `build.gradle.kts`): a string, one triple-quoted
# across lines, or a `//` or `/* */` comment.
_SLASH_TOKEN = re.compile(
    r'"""(?:[^"\\]|\\.|"(?!""))*+(?:"""|\Z)|\'\'\'(?:[^\'\\]|\\.|\'(?!\'\'))*+(?:\'\'\'|\Z)'
    r'|"(?:[^"\\\r\n]|\\.)*+"?+|\'(?:[^\'\\\r\n]|\\.)*+\'?+|(?P<comment>//[^\r\n]*+|/\*.*?(?:\*/|\Z))|[^"\'/]++|/',
    re.S,
)
# Groovy and Kotlin script files, whose comments are `//` and `/* */`.
SLASH_COMMENTED = re.compile(r"(^|/)Jenkinsfile\Z|\.gradle(\.kts)?\Z")


def _text_comment_edits(name: str, text: str, start: int = 0, end: int | None = None) -> list[tuple[int, int, str]]:
    """What the comments of a file read as text are blanked by, to their markers (_comment_edits), each by its
    format's own syntax: `//` and `/* */` outside strings in Groovy and Kotlin script (SLASH_COMMENTED), and
    elsewhere (a shell script, a step's command, a requirements file) a `#` at a line's start or after white
    space and outside quotes."""
    end = len(text) if end is None else end
    tokens = _SLASH_TOKEN if SLASH_COMMENTED.search(name) else _HASH_TOKEN
    found = (token.span("comment") for token in tokens.finditer(text, start, end) if token["comment"])
    return [edit for comment in found for edit in _comment_edits(text, *comment)]


def _comment_edits(text: str, start: int, end: int) -> list[tuple[int, int, str]]:
    """What a comment at text[start:end] is blanked by, in any file: every word of it, its markers and line ends
    kept."""
    return [(found.start(), found.end(), "") for found in _COMMENT_WORD.finditer(text, start, end)]


def _under(state: tuple[bool, bool], key: str, lists: re.Pattern | None) -> tuple[bool, bool]:
    """The state a value under `key` is read in, in a collection read in `state`: (whether it is secret, whether
    a key under it can be). Under a secret key everything is secret, and under a collection of packages
    (`lists`) no key is."""
    secret, keys = state
    if secret or not keys:
        return state
    if lists is not None and lists.search(key):
        return False, False
    return _secret(key), True


# --- Secrets in code ----------------------------------------------------------------------------------------
#
# Code is parsed by its grammar (_code) into streams of items, (kind, start, end, line, text): a `name`, an `op`,
# an `other` (a regular expression, JSX's text), a `number` or a `literal`, a string whole in any form, its start
# and end those of its text between the quotes. The code inside an interpolation (`${...}`, a C# or Python
# f-string's `{...}`, Kotlin's `$name`) is a stream of its own, read the same way, and so on inside it. Every
# comment is sent as its markers. Every literal and number is judged by one rule (_judged):
# A literal or number is a secret's value when it follows, past any grouping `(`:
# - an assignment, a default argument, a named argument or an initializer (`=`, `+=`, `:=`, C#'s `=>`) whose
#   target is a secret key: the name or string literal it ends with, or the one before its type annotation's
#   `:` (`password: str =`, `val apiKey: String =`, `cfg["token"] =`, `string Password { get; set; } =`);
# - a `:` after a secret key (`{password: "x"}`, `{"token": "x"}`, C#'s named `password: "x"`);
# - a default (`??`, `||`, Kotlin's `?:`, Python's `or`) for a secret key, or for a call or index whose name
#   or first argument is one (`process.env.API_KEY ?? "x"`, `getenv("API_KEY") ?: "x"`, `token() or "x"`);
# - a `,` or Kotlin's `to` after a string literal that is a secret key (`Map.of("password", "x")`,
#   `getenv("API_KEY", "x")`, `"token" to "x"`).
# With it go the values joined to it, by nothing (Python's adjacent strings) or by `+`, and it is blanked whatever
# it is. Any other number is kept. Every other literal is a value as any other (_value_edits), but for a name the
# code reads (_read_literal), and a word is kept only in what a decorator, annotation or attribute is called
# with (_decorating): elsewhere in code a word in quotes is data, not a name the interface reads.


# Code: a string literal's text is sent only in a shape the interface reads; any other is blanked, its quotes
# kept. The shapes:
_KEPT = re.compile(
    r"(?:"
    r"[A-Za-z][\w+.-]*+(?::[A-Za-z][\w+.-]*+)*+://\S*+"  # a URL, any scheme (`jdbc:postgresql://db/x`)
    r"|[\w.-]++@[\w.-]++:[\w./~-]++"  # an scp-like git address (`git@github.com:acme/x.git`)
    r"|[^\s\"'`]*[/\\][^\s\"'`]*+|\.\.?+"  # a path, route, owner/repo@ref or image (`./src`, `/users/{id}`)
    r"|(?:[\w-]++\.)++[A-Za-z]{2,12}(?::\d++)?+"  # a host or file name, its last label letters
    r"|[\w-]++:\d{1,5}+|localhost"  # a service's host:port
    r"|(?:@?[\w.-]++(?:\[[\w,.-]*+\])?+[ \t]*+(?:[<>=!~^@]=?+|===)[ \t]*+)?+"  # a version, a package's with it
    r"(?:[\^~<>=!]=?+[ \t]*+|v)?+\d++\.[\w.*+-]*+(?:[ \t]*+(?:,|\|\||[ \t])[ \t]*+(?:[\^~<>=!]=?+[ \t]*+)?+\d++\.[\w.*+-]*+)*+"
    r"|[\w.-]++:(?:v?\d++[.-][\w.-]*+|latest)"  # an image with its tag (`node:20-slim`)
    r"|[\[(][ \t]*+[\w.+-]*+[ \t]*+(?:,[ \t]*+[\w.+-]*+[ \t]*+)?+[\])]|\d++\.\+"  # a range (`[1.4,2.0)`, `1.+`)
    r"|\w++(?:\.\w++)++:[\w.-]++(?::[\w.+-]++)*+"  # a package's coordinates (`io.acme:orders-sdk:1.4`)
    r"|[*]|true|false|null|True|False|None"  # a wildcard, a boolean, a null
    r"|(?i:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS|ANY)(?:[ \t]++/\S*+)?+"  # an HTTP method, with its route
    r"|[\w.~-]*+(?:\{[^}\s]*+\}|<[^>\s]*+>)[\w.~{}<>-]*+|:[A-Za-z_]\w*+"  # a route's parameter (`{id}`, `:id`)
    r")"
)
# A reference to what is set elsewhere, which a literal is judged without (`${DB_URL}`, `$(Version)`,
# `{{ .x }}`, `%APPDATA%`, `$HOME`).
_REFERENCE = re.compile(r"\$?+\{\{[^}]*+\}\}|\$\{[^}]*+\}|\$\([^)]*+\)|%\w++%|\$[A-Za-z_]\w*+")
# A URL's query value.
_QUERY_VALUE = re.compile(r"[?&][^=&#\s\"'`]*+=(?P<value>[^&#\s\"'`]*+)")
# A literal that is a name and what it is set to (`LOG_LEVEL=debug`, `--port=80`): the name is kept.
_SETTING_VALUE = re.compile(r"[ \t]*+-{0,2}+[A-Za-z_][\w.-]*+[ \t]*+=(?!=)")
# A word: letters, digits, `-`, `_` and `.`, or a flag (`orders`, `--port`): kept only where a decorator,
# annotation or attribute is called with it (_decorating).
_WORD = re.compile(r"-{0,2}+[A-Za-z0-9][\w.-]*+")
# A file's open mode (`"w"`, `"rb"`, `"a+"`): kept only as what a call named like `open` is called with.
_OPEN_MODE = re.compile(r"[rwax][bt]?+\+?+[bt]?+")
# A value without the white space around it.
_TRIMMED = re.compile(r"\S(?:.*\S)?", re.S)


def _value_edits(value: str, words: bool = False) -> list[tuple[int, int, str]]:
    """What a code value's text is blanked by, each interpolation in it a `\0`: when it has a shape the interface
    reads (_KEPT, or a word where `words`), its secrets as text's (_text_edits) and a URL's query values; else all
    of it, white space around it kept. It is judged with each reference and interpolation in it (_REFERENCE) as a
    word. Of a name and what it is set to (_SETTING_VALUE) the name is kept and the rest judged, blanked whatever
    it is under a secret name (`DB_PASSWORD=https://x`)."""
    start = 0
    if setting := _SETTING_VALUE.match(value):
        if _secret(setting[0].strip(" \t=-")):
            return [(setting.end(), len(value), "")]
        start = setting.end()
    found = _TRIMMED.search(value, start)
    if found is None:
        return []
    judged = _REFERENCE.sub("X", found[0]).replace("\0", "X")
    if _KEPT.fullmatch(judged) or words and _WORD.fullmatch(judged):
        queries = [(query.start("value"), query.end("value"), "") for query in _QUERY_VALUE.finditer(value, start)]
        return _text_edits(value, start) + queries
    return [(found.start(), found.end(), "")]


def _judged(text: str, stream: list[tuple], i: int, secret: bool) -> list[tuple[int, int, str]]:
    """The one judge of a code value, the literal or number at i of a code stream: the edits it is sent with.
    A secret's value (_secret_values) is blanked whatever it is, a number included, and any other number kept.
    A literal is judged as its text with each interpolation a placeholder, so a shape is read whole
    (`https://x/${id}?api_key=y` is a URL, its query value blanked): a name the code reads (_read_literal) or a
    file's mode (_opening) is blanked for its credentials only, a word in what a decorator, annotation or
    attribute is called with is kept (_decorating), and any other is a value (_value_edits). Quotes are kept, and
    the interpolations' code is judged in its own stream."""
    kind, parts = stream[i][0], stream[i][5]
    if secret:  # all of it, the code of its interpolations too
        return [(stream[i][1], stream[i][2], "")]
    if kind == "number":
        return []
    value = "\0".join(text[start:end] for start, end in parts)
    if _read_literal(stream, i) or _opening(stream, i, text):
        edits = _credential_edits(value)
    else:
        edits = _value_edits(value, words=_decorating(stream, i))
    found, at = [], 0  # each edit of the value, on each of its parts it covers
    for start, end in parts:
        for first, last, _ in edits:
            if max(first, at) < min(last, at + end - start):
                found.append((start + max(first, at) - at, start + min(last, at + end - start) - at, ""))
        at += end - start + 1
    return found


def _code_edits(text: str, streams: list[list[tuple]], comments: list[tuple[int, int]]) -> list[tuple[int, int, str]]:
    """What code is blanked by: in each of its streams (_code) every value as judged (_judged), and every
    comment to its markers (_comment_edits)."""
    edits = [edit for start, end in comments for edit in _comment_edits(text, start, end)]
    for stream in streams:
        secrets = _secret_values(stream)
        for i, item in enumerate(stream):
            if item[0] in _VALUES:
                edits += _judged(text, stream, i, i in secrets)
    return edits


# The calls that load a module by the name they are called with: JS's `require` and `import()`, Python's
# `importlib.import_module` and `__import__`, and Django's `include` of a URLconf (`include("orders.urls")`).
_MODULE_LOADS = ("require", "import", "import_module", "__import__", "include")
# The calls that read an environment variable or a setting by the name they are called with (ENV_READS).
_NAME_READS = {words[-1] for read in ENV_READS for words in [re.findall(r"\w+", read)]} | {"environ", "env"}


def _read_literal(stream: list[tuple], i: int) -> bool:
    """Whether the literal at i of a code stream is a name the code reads rather than a value: a key (one a `:`
    or Kotlin's `to` follows, or an index `x["key"]`), a module it imports or loads (`from "m"`,
    `require("m")`, `include("orders.urls")`, _MODULE_LOADS), or the name of an environment variable or setting it reads (`getenv("API_URL")`,
    `os.environ.get("API_URL")`, `GetValue<string>("Db:Url")`, _NAME_READS)."""

    def word(j: int) -> str:
        return stream[j][4] if 0 <= j < len(stream) else ""

    def op(j: int, *words: str) -> bool:
        return 0 <= j < len(stream) and stream[j][0] == "op" and stream[j][4] in words

    if (
        op(i + 1, ":")
        or word(i + 1) == "to"
        or op(i - 1, "[")
        and op(i + 1, "]")
        and i > 1
        and not op(i - 2, *"=([{,:;")
    ):
        return True
    if word(i - 1) in ("from", "import") or op(i - 1, "(") and word(i - 2) in _MODULE_LOADS:
        return True
    if not op(i - 1, "("):
        return False
    j = i - 2
    if stream[j][4].endswith(">") if j >= 0 else False:  # past a call's generic arguments
        depth = 0
        while j >= 0:
            depth += stream[j][4].count(">") - stream[j][4].count("<")
            j -= 1
            if depth <= 0:
                break
    if word(j) == "get" and op(j - 1, "."):
        j -= 2
    return word(j) in _NAME_READS


def _opening(stream: list[tuple], i: int, text: str) -> bool:
    """Whether the literal at i of a code stream is a file's open mode (_OPEN_MODE) that a call named like `open`
    is called with (`open(p, "w")`, `fopen(p, "rb")`, `fs.openSync(p, "a+")`, `open(p, mode="w")`)."""
    if not _OPEN_MODE.fullmatch(text, stream[i][1], stream[i][2]):
        return False

    def op(j: int, *words: str) -> bool:
        return 0 <= j < len(stream) and stream[j][0] == "op" and stream[j][4] in words

    j, depth = i - 1, 0
    while j >= 0 and not op(j, ";", "{", "}"):
        if op(j, ")", "]"):
            depth += 1
        elif op(j, "(", "[") and depth:
            depth -= 1
        elif op(j, "(", "["):
            name = stream[j - 1][4].lower() if j and stream[j - 1][0] == "name" else ""
            return op(j, "(") and name.removesuffix("sync").endswith("open")
        j -= 1
    return False


def _decorating(stream: list[tuple], i: int) -> bool:
    """Whether the literal at i of a code stream is what a decorator, annotation or attribute is called with, at
    any depth inside its call's brackets (`@Get(":id")`, `@Operation(tags = {"orders"})`, `@file:JvmName("A")`,
    `@router.get(route_for("status"))`, C#'s `[Route("items")]` and `[FromQuery("q")] string q`): there a word is
    a name the code declares (a controller's, a topic's), as the decorated lines picked (_code_picks) are read
    for. Looked for out through every bracket it is in, back to a `;`, the twelve lines a run of decorators holds
    at most, or a thousand items."""

    def op(j: int, *words: str) -> bool:
        return 0 <= j < len(stream) and stream[j][0] == "op" and stream[j][4] in words

    def name(j: int) -> bool:
        return 0 <= j < len(stream) and stream[j][0] == "name"

    def attribute(j: int) -> bool:  # whether the `[` at j opens a C# attribute: first on its line, or after a `]`,
        # `(` or `,` (a parameter's), and its `]` followed by a name (what it is on)
        if j and stream[j - 1][3] == stream[j][3] and not op(j - 1, "]", "(", ","):
            return False
        depth = 0
        for k in range(j, len(stream)):
            depth += op(k, "[") - op(k, "]")
            if not depth:
                return name(k + 1)
        return False

    j, depth = i - 1, 0
    while j >= max(0, i - 1000) and not op(j, ";") and stream[j][3] > stream[i][3] - 12:
        if op(j, ")", "]", "}"):
            depth += 1
        elif op(j, "(", "[", "{") and depth:
            depth -= 1
        elif op(j, "(") and name(j - 1):  # a call it is inside: a decorator's, or one inside a decorator's
            k = j - 1
            while op(k - 1, ".", ":") and name(k - 2):  # a qualified name, Kotlin's `@file:JvmName`
                k -= 2
            if op(k - 1, "@"):
                return True
            if op(k - 1, "[") and attribute(k - 1):
                return True
        j -= 1
    return False


# The grammar each code file is parsed with, by its extension. Each is loaded as the CodeBoarding release the
# action installs loads it for its own analysis (static_analyzer's source inspector): from the wheel it pins,
# and Kotlin by the release's own loader (_parser).
GRAMMARS = {
    ".py": "python",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".java": "java",
    ".kt": "kotlin",
    ".cs": "csharp",
}
# The grammars' value nodes, each read whole: a string in any form (prefixed, triple-quoted, raw, verbatim, a
# template or interpolated one, a character) and a number. A comment is any node its grammar names one.
_STRINGS = {
    "string",
    "template_string",
    "string_literal",
    "character_literal",
    "verbatim_string_literal",
    "raw_string_literal",
    "interpolated_string_expression",
}
_NUMBERS = {
    "integer",
    "float",
    "number",
    "decimal_integer_literal",
    "hex_integer_literal",
    "octal_integer_literal",
    "binary_integer_literal",
    "decimal_floating_point_literal",
    "hex_floating_point_literal",
    "integer_literal",
    "hex_literal",
    "bin_literal",
    "real_literal",
    "long_literal",
    "unsigned_literal",
}
# Inside a string, its text; every other node between its quotes is an interpolation's code.
_TEXT = {
    "string_content",
    "string_fragment",
    "multiline_string_fragment",
    "escape_sequence",
    "escape_interpolation",
    "character_escape_seq",
    "string_literal_content",
    "raw_string_content",
    "character_literal_content",
}
# Read whole as one item and kept: a regular expression, JSX's text.
_OTHER = {"regex", "jsx_text", "html_character_reference"}
# What opens a string: its prefix (`f`, `@`, `$`) and its quotes, which close it too.
_OPENING = re.compile(r"""[A-Za-z@$]*+("{3,}+|'''|["'`])""")
# What opens an interpolation's code (`${`, `{`, Kotlin's `$`, Java's `\{`); a `}` closes it.
_FIELD = ("${", "{", "$", "\\{")
_NAME = re.compile(r"[\w$`]|@\w")
# What no node holds but is code: a name, or one character of an operator.
_PIECE = re.compile(r"[\w$`]++|[^\w\s$`]")
_LONE_CR = re.compile(r"\r(?!\n)")
_VALUES = ("literal", "number")


# The wheel and the function in it each grammar but Kotlin's is loaded from, as the release's analysis does.
_WHEELS = {
    "python": ("tree_sitter_python", "language"),
    "javascript": ("tree_sitter_javascript", "language"),
    "typescript": ("tree_sitter_typescript", "language_typescript"),
    "tsx": ("tree_sitter_typescript", "language_tsx"),
    "java": ("tree_sitter_java", "language"),
    "csharp": ("tree_sitter_c_sharp", "language"),
}


@functools.cache
def _parser(grammar: str):
    """The grammar's parser. Kotlin's comes from the release's own loader, as its analysis gets it: from the
    release's cache, fetched there on first need, so a run whose analysis read Kotlin fetches nothing more; when
    it cannot be had the loader raises, and the file is not sent. Imported here, so the rest of the module needs
    no more than Python's own library."""
    from tree_sitter import Language, Parser

    if grammar == "kotlin":
        from infra.tool_registry import kotlin_language

        return Parser(kotlin_language())
    module, factory = _WHEELS[grammar]
    return Parser(Language(getattr(importlib.import_module(module), factory)()))


def _code(text: str, grammar: str, starts: list[int]) -> tuple[list[list[tuple]], list[tuple[int, int]], list[tuple]]:
    """The code as its grammar parses it: its streams, its comments' spans and its tokens.

    A stream is the code's items, (kind, start, end, line, text[, parts]): a `name` (an identifier, a keyword), an
    `op`, an `other` (_OTHER), a `literal` (a string, its start, end and text those between its quotes, and its
    parts the pieces of that text outside its interpolations) or a `number` (its one part all of it). The code of
    each interpolation (`${...}`, a C# or Python f-string's `{...}`, Kotlin's `$name`) is a stream of its own, and
    so on inside it. The tokens are what the statements and picks of TS/JS, Java, Kotlin and C# read, (kind,
    start, end): `id` (an `@` and the name after it as one), `str` (a string in plain quotes, quotes included),
    `text` (each piece of any other string's text), `number`, `punct` (one character) or `other`. A C#
    preprocessor directive has none. ValueError where an ERROR or MISSING node covers a value or a quote: there
    the grammar could not tell code from text, and the file is not sent."""
    # A lone \r ends a line, as Python counts them, but not in every grammar: each is parsed as a \n.
    tree = _parser(grammar).parse(_LONE_CR.sub("\n", text).encode())
    if text.isascii():
        at = int
    else:  # a character's offset from its offset in the UTF-8 the grammar counts in
        offsets = list(accumulate((len(c.encode()) for c in text), initial=0))

        def at(offset: int) -> int:
            return bisect_left(offsets, offset)

    streams: list[list[tuple]] = [[]]
    comments: list[tuple[int, int]] = []
    tokens: list[tuple] = []
    covered = 0  # how far the code is read

    def gap(upto: int, index: int) -> None:  # the code before `upto` that no node holds: Kotlin's hidden dots
        nonlocal covered
        for piece in _PIECE.finditer(text, covered, upto):
            add(*piece.span(), index)
        covered = max(covered, upto)

    def add(start: int, end: int, index: int) -> None:  # a name or an operator
        nonlocal covered
        word, covered = text[start:end], max(covered, end)
        name = _NAME.match(word) is not None
        streams[index].append(("name" if name else "op", start, end, bisect_right(starts, start), word))
        if name and tokens and tokens[-1] == ("punct", start - 1, start) and text[start - 1] == "@":
            tokens[-1] = ("id", start - 1, end)
        elif name:
            tokens.append(("id", start, end))
        else:
            tokens.extend(("punct", k, k + 1) for k in range(start, end))

    pending: list[tuple] = [(tree.root_node, 0)]  # what is left, next last: a node and its stream, or a mark
    while pending:
        node, index = pending.pop()
        if node is None:  # a piece of a string's text, or where the code of an interpolation starts or a string ends
            tokens += [index] if index[0] == "text" else []
            covered = max(covered, index[-1] if index[0] == "text" else index[1])
            continue
        kind, named = node.type, node.is_named
        if node.is_error or node.is_missing or named and kind in _STRINGS and node.has_error:
            _readable(node)
        start, end = at(node.start_byte), at(node.end_byte)
        if start == end:
            continue
        if not node.child_count or named and (kind in _STRINGS or kind in _NUMBERS or kind in _OTHER):
            gap(start, index)
        if not node.child_count and (
            kind == "hash_bang_line" or node.parent and node.parent.type.startswith("preproc")
        ):
            covered = max(covered, end)
        elif named and "comment" in kind:
            comments.append((start, end))
            covered = max(covered, end)
        elif named and (kind in _NUMBERS or kind in _OTHER):
            kind = "number" if kind in _NUMBERS else "other"
            streams[index].append((kind, start, end, bisect_right(starts, start), text[start:end], [(start, end)]))
            tokens.append((kind, start, end))
            covered = end
        elif named and kind in _STRINGS:
            opening = _OPENING.match(text, start, end)
            first = opening.end() if opening else start
            last = text.rfind(opening[1], first, end) if opening else -1
            last = end if last < 0 else last
            fields = _fields(node, text, at, first, last)
            edges = [first, *[edge for field in fields for edge in field[:2]], last]
            parts = list(zip(edges[::2], edges[1::2]))
            streams[index].append(("literal", first, last, bisect_right(starts, start), text[first:last], parts))
            if not fields and opening and opening[0] in ('"', "'") and not (grammar == "kotlin" and opening[0] == '"'):
                tokens.append(("str", start, end))
                covered = end
                continue
            marks: list[tuple] = [(None, ("text", *parts[0]))]
            for (_, field_end, code), part in zip(fields, parts[1:]):
                streams.append([])
                marks += [(None, ("skip", at(code[0].start_byte) if code else field_end))]
                marks += [(child, len(streams) - 1) for child in code] + [(None, ("text", *part))]
            pending += reversed([*marks, (None, ("skip", end))])
        elif node.child_count:
            pending += [(child, index) for child in reversed(node.children)]
        else:
            add(start, end, index)
    return streams, comments, tokens


def _fields(node, text: str, at: Callable[[int], int], first: int, last: int) -> list[list]:
    """The interpolations of the string at node, whose text runs from `first` to `last`: each as [start, end,
    the nodes of its code, without what opens and closes it]."""
    fields: list[list] = []
    inside = False  # whether a field its own mark opened (Kotlin's `${` and `$`) is still open
    for child in node.children:
        start, end = at(child.start_byte), at(child.end_byte)
        if child.type in _TEXT or start < first or end > last or start == end:
            inside = False
            continue
        word = "" if child.child_count else text[start:end]
        if word in _FIELD:
            fields.append([start, end, []])
            inside = True
        elif inside:  # the code of the field open, or the `}` that closes it
            fields[-1][1] = end
            inside = word != "}"
            fields[-1][2] += [child] if inside else []
        else:  # a field that wraps its code: `${...}`, `{...}`, `\{...}`
            code = child.children or [child]
            marks = {0} if text[at(code[0].start_byte) : at(code[0].end_byte)] in _FIELD else set()
            marks |= {len(code) - 1} if text[at(code[-1].start_byte) : at(code[-1].end_byte)] == "}" else set()
            fields.append([start, end, [c for k, c in enumerate(code) if k not in marks or c.child_count]])
    return fields


def _readable(node) -> None:
    """ValueError when the ERROR or MISSING node covers a value, a comment or a quote."""
    found = [node]
    while found:
        part = found.pop()
        kind = part.type
        if kind in _STRINGS or kind in _NUMBERS or kind in _TEXT or "comment" in kind or "string" in kind:
            raise ValueError(f"the grammar cannot read a {kind}")
        if not part.child_count and any(q in (part.text or b"").decode("utf-8", "replace") + kind for q in "\"'`"):
            raise ValueError("the grammar cannot read a quote")
        found += part.children


def _secret_values(stream: list[tuple]) -> set[int]:
    """The values in the code's stream, literals and numbers, that are a secret's value (see above), by index."""

    def kind(j: int) -> str:
        return stream[j][0] if 0 <= j < len(stream) else ""

    def word(j: int) -> str:
        return stream[j][4] if 0 <= j < len(stream) else ""

    def op(j: int, *words: str) -> bool:
        return kind(j) == "op" and word(j) in words

    def key(j: int) -> bool:  # a name, or a string literal that names a key, that is secret
        named = kind(j) == "name" or kind(j) == "literal" and _KEY_TEXT.fullmatch(word(j)) is not None
        return named and _secret(word(j))

    brackets: dict[int, int] = {}  # each closing bracket with the one it closes, by index
    opened: list[int] = []
    for j in range(len(stream)):
        if op(j, "(", "[", "{"):
            opened.append(j)
        elif op(j, ")", "]", "}") and opened:
            brackets[j] = opened.pop()

    def target(k: int) -> bool:  # whether what the assignment at k assigns to is a secret key
        j, depth, last, colon = k - 1, 0, None, None
        if op(j, "}") and j in brackets:  # a C# property's accessors
            j = brackets[j] - 1
        while j >= 0 and stream[j][3] == stream[k][3]:
            if kind(j) == "op":
                if word(j) in (")", "]") or word(j).strip(">") == "":
                    depth += len(word(j))
                elif word(j) in ("(", "[", "<"):
                    if not depth:
                        break
                    depth -= 1
                elif not depth and word(j) == ":":
                    colon = j if colon is None else colon
                elif not depth and word(j) not in (".", "?.", "::", "?", "!", "!!"):
                    break
            elif last is None and kind(j) in ("name", "literal"):
                last = j
            j -= 1
        return last is not None and key(last) or colon is not None and key(colon - 1)

    def call(j: int) -> bool:  # whether the `(` at j is a call's, not a grouping one
        return kind(j - 1) in ("name", "literal") or op(j - 1, ")", "]")

    def follows_secret(i: int) -> bool:  # whether the value at i is that of a secret key
        k = i - 1
        while op(k, "(") and not call(k):
            k -= 1  # a grouping parenthesis, not a call's
        separator = word(k) if kind(k) in ("op", "name") else ""
        if kind(k) == "op" and (separator == "=>" or separator.endswith("=") and separator not in _COMPARISONS):
            return target(k)
        if op(k, ":"):
            j = k - 1 - op(k - 1, "?")
            return key(brackets[j] + 1 if op(j, "]") and j in brackets else j)
        if op(k, *_DEFAULTS) or kind(k) == "name" and separator == "or":
            j = k - 1  # a default for a secret key, or for a read or call of one: its name or first argument
            return key(j) if j not in brackets else key(brackets[j] - 1) or key(brackets[j] + 1)
        if op(k, ",") or kind(k) == "name" and separator == "to":
            return kind(k - 1) == "literal" and key(k - 1)
        return False

    found: set[int] = set()
    for i in range(len(stream)):
        if kind(i) in _VALUES and i not in found and follows_secret(i):
            j = i
            while True:
                found.add(j)
                if kind(j + 1) in _VALUES:
                    j += 1
                elif op(j + 1, "+") and kind(j + 2) in _VALUES:
                    j += 2
                else:
                    break
    return found


# --- Secrets in configuration files -------------------------------------------------------------------------


def _yaml_edits(text: str, commands: bool = False) -> list[tuple[int, int, str]]:
    """What YAML is blanked by, document by document: a Kubernetes `Secret` document whole, its lines left
    empty, and in any other, every scalar under a secret key (_yaml_document). In a step file (`commands`) a
    scalar is a shell's command, whose `#` comments are blanked too (_text_comment_edits)."""
    lines = _lines(text)
    edits: list[tuple[int, int, str]] = []
    marks = [k for k, (start, end) in enumerate(lines) if _DOCUMENT.match(text, start, end)]
    for first, last in zip([-1, *marks], [*marks, len(lines)]):
        if first >= 0:
            edits += _text_edits(text, *lines[first])
        document = lines[first + 1 : last]
        if any(_KUBERNETES_SECRET.match(text, start, end) for start, end in document):
            edits += [(start, end, "") for start, end in document]
        else:
            edits += _yaml_document(text, document, commands)
    return edits


def _yaml_document(text: str, lines: list[tuple[int, int]], commands: bool = False) -> list[tuple[int, int, str]]:
    """What a YAML document is blanked by: under a secret key (_secret) every scalar is `""` but the keys of the
    mappings it holds, block or flow, and every line of a block scalar; in a mapping whose `name` names a secret
    key, so is its `value`, either order; in a sequence, the item after a flag naming a secret key
    (`["--password", "x"]`, _secret_flag) and the password of the item after `-u` or `--user` and the value of a
    `KEY=value` item (_item_edits); and in a mapping whose `kind` is `Secret` (a Kubernetes Secret inside a
    `List`'s items, at any depth), every scalar, either order. Every other scalar and key is blanked as text, and
    a comment to its marker. The reading forgives what is not YAML (a Helm template's `{{ ... }}` reads as flow mappings): a
    bracket closes whichever is open, and a quote never closed runs to the document's end."""
    edits: list[tuple[int, int, str]] = []
    if not lines:
        return edits
    spans: list[tuple[int, int]] = []  # every value's span, for a mapping found to be a Secret when it closes
    starts = [start for start, _ in lines]
    stop = lines[-1][1]
    # The open block nodes, innermost last: a `map` (its keys' column, whether its values are secret, whether
    # its last key's value is the more indented lines below and secret, whether its `name` names a secret key,
    # its `value`'s spans until that is known, where its values' spans start, whether it is a Secret), a `seq`
    # (its `-` column, its last item's text), and a `scalar` or `block` scalar whose more indented lines go on
    # (the column of its key or `-`).
    stack: list[dict] = []

    def put(start: int, end: int, secret: bool, mapping: dict | None = None, value: bool = True) -> None:
        if value and start < end:
            spans.append((start, end))
        if mapping is not None:  # a `value` before its mapping's `name` is known
            mapping["values"].append((start, end))
        elif secret and start < end:
            edits.append((start, end, '""'))
        elif start < end:
            edits.extend(
                _text_edits(text, start, end) + (_text_comment_edits("", text, start, end) if commands else [])
            )

    def note(start: int, end: int) -> None:  # a comment
        edits.extend(_comment_edits(text, start, end))

    def close(entry: dict) -> None:
        for start, end in entry.get("values", ()):
            put(start, end, entry["named"], value=False)
        if entry.get("kubernetes"):  # a Secret: every value in it, those already blanked set aside
            edits.extend((start, end, '""') for start, end in spans[entry["first"] :])
            del spans[entry["first"] :]

    def inner(top: dict | None) -> bool:  # whether a node inside `top` is secret
        return top is not None and (top["secret"] if top.get("open") is None else top["open"])

    def attach(column: int, kind: str) -> dict:  # the `map` or `seq` a key or `-` at `column` belongs to
        while stack and not (
            stack[-1]["column"] < column
            or stack[-1]["column"] == column
            and (stack[-1]["kind"] == kind or kind == "seq" and stack[-1].get("open") is not None)
        ):
            close(stack.pop())
        if stack and stack[-1]["column"] == column and stack[-1]["kind"] == kind:
            return stack[-1]
        entry = {"kind": kind, "column": column, "secret": inner(stack[-1] if stack else None)}
        if kind == "map":
            entry.update(open=None, named=False, values=[], first=len(spans), kubernetes=False)
        stack.append(entry)
        return entry

    def comment(start: int, end: int) -> int:  # white space and a comment from `start` on its line: where it ends
        start = _YAML_INDENT.match(text, start, end).end()
        if start < end and _YAML_COMMENT.match(text, start, end):
            note(start, end)
            return end
        return start

    def gap(p: int) -> int:  # white space, line ends and comments inside a flow collection: where they end
        while p < stop:
            if text[p] in " \t\r\n":
                p += 1
            elif text[p] == "#":
                end = lines[bisect_right(starts, p) - 1][1]
                note(p, end)
                p = end
            else:
                break
        return p

    def scalar(p: int) -> int:  # a scalar inside a flow collection at p: where it ends
        if text[p] in _YAML_QUOTED:
            return _YAML_QUOTED[text[p]].match(text, p, stop).end()
        return max(_YAML_FLOW_PLAIN.match(text, p, stop).end(), p + 1)

    def flow(p: int, secret: bool) -> int:  # a flow collection at p, and those inside it: where it ends
        # Per collection open: whether its nodes are secret, its mapping (None for a sequence), and after a key's
        # `:`, the key and whether its value is secret.
        frames: list[dict] = []
        while True:
            if p < stop and text[p] in "[{":
                mapping = {"named": False, "values": [], "first": len(spans)} if text[p] == "{" else None
                frames.append({"secret": secret, "mapping": mapping, "after": None})
                p += 1
            p = gap(p)
            if p >= stop or text[p] in "]}":
                close(frames.pop()["mapping"] or {})
                p = min(p + 1, stop)
                if not frames:
                    return p
                secret = frames[-1]["secret"]
                continue
            frame = frames[-1]
            if text[p] == ",":
                frame["after"] = None
                p += 1
                secret = frame["secret"]
                continue
            p = _YAML_PROPERTIES.match(text, p, stop).end()
            if p >= stop:
                continue
            if frame["after"] is not None:  # a key's value
                key, secret = frame["after"]
                frame["after"] = None
                if text[p] in "[{":
                    continue
                start, p = p, scalar(p)
                mapping = frame["mapping"] if key == "value" and not secret else None
                put(start, p, secret, mapping)
                if frame["mapping"] is not None and key == "name" and _secret(text[start:p].strip("\"'")):
                    frame["mapping"]["named"] = True
                if frame["mapping"] is not None and key == "kind" and text[start:p].strip("\"'") == "Secret":
                    frame["mapping"]["kubernetes"] = True
                secret = frame["secret"]
                continue
            if text[p] in "[{":  # a collection on its own, or a key; secret after a flag that names a secret key
                secret = frame["secret"] or _secret_flag(frame.pop("before", ""))
                continue
            if text[p] == ":":  # after a collection that is a key
                frame["after"] = (None, frame["secret"])
                p += 1
                continue
            start, p = p, scalar(p)
            colon = _YAML_INDENT.match(text, p, stop).end()
            if colon < stop and text[colon] == ":":
                key = text[start:p].strip("\"'")
                put(start, p, False, value=False)
                named = frame["mapping"] is not None and frame["mapping"]["named"]
                frame["after"] = (key, frame["secret"] or _secret(key) or key == "value" and named)
                p = colon + 1
            else:  # an item, secret after a flag that names a secret key
                before = frame.pop("before", "")
                put(start, p, frame["secret"] or _secret_flag(before))
                edits.extend(_item_edits(text, before, start, p))
                if frame["mapping"] is None:
                    frame["before"] = text[start:p].strip("\"'")

    k = 0
    while k < len(lines):
        start, end = lines[k]
        p = _YAML_INDENT.match(text, start, end).end()
        column = p - start
        top = stack[-1] if stack else None
        if top is not None and top["kind"] == "block" and (p == end or column > top["column"]):
            put(p, end, top["secret"], top["mapping"])  # a block scalar's line
            k += 1
            continue
        if p == end or text[p] == "#":
            note(p, end)
            k += 1
            continue
        if top is not None and top["kind"] == "scalar" and column > top["column"]:  # a plain scalar's next line
            last = found.start() if (found := _YAML_COMMENT.search(text, p, end)) else end
            last = p + len(text[p:last].rstrip(" \t"))
            put(p, last, top["secret"], top["mapping"])
            comment(last, end)
            k += 1
            continue
        while stack and (stack[-1]["column"] > column or stack[-1]["kind"] in ("scalar", "block")):
            close(stack.pop())
        owner, secret, mapping, name, seq = None, False, None, None, None  # what the value on this line belongs to
        before = ""  # the item before this one, in its sequence
        while item := _YAML_ITEM.match(text, p, end):
            owner = p - start
            seq = attach(owner, "seq")
            before = seq.pop("before", "")
            secret = seq["secret"] or _secret_flag(before)  # an item after a flag that names a secret key
            p = item.end()
        p = _YAML_PROPERTIES.match(text, p, end).end()
        if key := _YAML_KEY.match(text, p, end):
            owner = p - start
            parent = attach(owner, "map")
            name = key["key"].rstrip(" \t").strip("\"'")
            put(key.start("key"), key.end("key"), False, value=False)
            secret = parent["secret"] or _secret(name) or name == "value" and parent["named"]
            mapping = parent if name == "value" and not secret else None
            parent["open"] = None
            p = _YAML_PROPERTIES.match(text, key.end(), end).end()
        elif owner is None:  # a value on a line of its own, of the key or `-` above
            secret = inner(stack[-1] if stack else None)
            owner = stack[-1]["column"] if stack else -1
        if p == end or text[p] == "#":
            if key:
                parent["open"] = secret
            comment(p, end)
            k += 1
            continue
        if header := _YAML_BLOCK_SCALAR.match(text, p, end):
            stack.append({"kind": "block", "column": owner, "secret": secret, "mapping": mapping})
            comment(header.end(), end)
            k += 1
            continue
        if text[p] in "[{":
            last = flow(p, secret)
        elif text[p] in _YAML_QUOTED:
            last = _YAML_QUOTED[text[p]].match(text, p, stop).end()
            put(p, last, secret, mapping)
        else:
            last = found.start() if (found := _YAML_COMMENT.search(text, p, end)) else end
            last = p + len(text[p:last].rstrip(" \t"))
            put(p, last, secret, mapping)
            stack.append({"kind": "scalar", "column": owner, "secret": secret, "mapping": mapping})
        if name == "name" and text[p] not in "[{" and _secret(text[p:last].strip("\"'")):
            parent["named"] = True
        if name == "kind" and text[p:last].strip("\"'") == "Secret":
            parent["kubernetes"] = True
        if not key and seq is not None and text[p] not in "[{":
            edits.extend(_item_edits(text, before, p, last))
            seq["before"] = text[p:last].strip("\"'")
        k = bisect_right(starts, last) - 1  # the line the value ends on, and what follows it there
        after = comment(last, lines[k][1])
        if after < lines[k][1]:  # what a flow collection or a quoted scalar is followed by
            put(after, lines[k][0] + len(text[lines[k][0] : lines[k][1]].rstrip(" \t")), secret, mapping)
        k += 1
    while stack:
        close(stack.pop())
    return edits


def _settings_edits(text: str, dialect: str, lists: re.Pattern | None = None) -> list[tuple[int, int, str]]:
    """What a settings file is blanked by, a setting at a time: a secret key's value, a comment to its marker, and
    the rest as text.
    `properties`: `key=value`, `key: value` or `key value`, a value going on past a line that ends in an odd
    number of `\\`, comments after `#` or `!`. `env` (`.env.example`): `[export ]KEY=value`, a quoted value
    across lines, a comment after `#`. `ini` (`setup.cfg`, `.gitmodules`): `key = value` or `key: value` under
    `[section]`, a value going on over the lines indented deeper than its key, comments after `#` or `;`, and in
    a section named for packages (`lists`) no secret key."""
    lines = _lines(text)
    starts = [start for start, _ in lines]
    comments = {"properties": "#!", "env": "#", "ini": "#;["}[dialect]
    edits: list[tuple[int, int, str]] = []
    listed = False  # whether the INI section is named for packages
    k = 0
    while k < len(lines):
        start, end = lines[k]
        first = _YAML_INDENT.match(text, start, end).end()
        if dialect == "properties":
            while k + 1 < len(lines) and _CONTINUED.search(text, lines[k][0], end):
                k += 1
                end = lines[k][1]
        elif dialect == "ini" and first < end and text[first] == "[":
            listed = lists is not None and lists.search(text, first, end) is not None
        setting = _SETTING.match(text, start, end)
        if (
            first == end
            or text[first] in comments
            or not setting
            or not (setting["sep"] or dialect == "properties" and setting.end() > setting.end("key"))
        ):
            comment = first < end and text[first] in comments and text[first] != "["
            edits += _comment_edits(text, start, end) if comment else _text_edits(text, start, end)
            k += 1
            continue
        p = last = setting.end()
        if dialect == "env" and text[p : p + 1] in ("'", '"'):
            last = _YAML_QUOTED['"'].match(text, p).end() if text[p] == '"' else text.find("'", p + 1) + 1 or len(text)
            k = bisect_right(starts, last) - 1
            end = lines[k][1]
        elif dialect == "env":
            found = re.compile(r"[ \t]#").search(text, p, end)
            last = p + len(text[p : found.start() if found else end].rstrip(" \t"))
        else:
            while dialect == "ini" and k + 1 < len(lines):
                indent = _YAML_INDENT.match(text, *lines[k + 1]).end()
                if indent == lines[k + 1][1] or indent - lines[k + 1][0] <= first - start:
                    break
                k += 1
            end = lines[k][1]
            last = p + len(text[p:end].rstrip(" \t"))
        if p < last and not listed and _secret(setting["key"]):
            edits.append((p, last, '""'))
        else:
            edits += _text_edits(text, p, last)
        edits += _comment_edits(text, last, end)
        k += 1
    return edits


def _toml_edits(text: str, lists: re.Pattern | None = None) -> list[tuple[int, int, str]]:
    """What TOML is blanked by, a statement at a time: every scalar under a secret key `""`, the key being any part
    of a `[table]` header's or a dotted key's name, or a key in an inline table (_under), the array item after a
    flag that names a secret key (_secret_flag) and the password of the one after `-u` or `--user` and the value
    of a `KEY=value` item (_item_edits); a comment to its marker, and every other string and line that is not TOML
    as text."""
    edits: list[tuple[int, int, str]] = []
    n = len(text)

    def key(p: int, state: tuple[bool, bool]) -> tuple[tuple[bool, bool], int] | None:
        """The state under the dotted key at p, and where it ends; None when no key is there."""
        while found := _TOML_KEY.match(text, p):
            part = found[1][1:-1] if found[1][0] in "\"'" else found[1]
            state, p = _under(state, part, lists), found.end()
            if not text.startswith(".", p):
                return state, p
            p += 1
        return None

    def gap(p: int) -> int:
        """Past the white space, line ends and comments at p, the comments blanked to their markers."""
        while True:
            p = _TOML_GAP.match(text, p).end()
            if not text.startswith("#", p):
                return p
            found = _LINE_END.search(text, p)
            edits.extend(_comment_edits(text, p, found.start() if found else n))
            p = found.start() if found else n

    def value(p: int, state: tuple[bool, bool]) -> int:
        """Where the value at p, read in `state`, ends: arrays and inline tables walked, not recursed into."""
        frames: list[tuple[str, tuple[bool, bool]]] = []  # each open array or inline table: its closer, its state
        before = ""  # the array item before this one: a flag before it names what of it is secret
        while p < n:
            if frames:
                p = gap(p)
                if p >= n:
                    break
                if text[p] == frames[-1][0]:
                    frames.pop()
                    before = ""
                    p += 1
                    if not frames:
                        return p
                    continue
                if text[p] == ",":
                    p += 1
                    continue
                state = frames[-1][1]
                if frames[-1][0] == "}":
                    keyed = key(p, state)
                    if keyed is None or not text.startswith("=", keyed[1]):
                        p += 1  # not TOML: past it
                        continue
                    state, p = keyed[0], gap(keyed[1] + 1)
            state = (True, True) if _secret_flag(before) else state
            if p < n and text[p] in "[{":
                before = ""
                frames.append(("]" if text[p] == "[" else "}", state))
                p += 1
                continue
            found = _TOML_STRING.match(text, p) or _TOML_SCALAR.match(text, p)
            if found is None:
                if not frames:
                    return p
                p += 1
                continue
            if state[0]:
                edits.append((found.start(), found.end(), '""'))
            elif found[0][0] in "\"'":
                edits.extend(_text_edits(text, found.start(), found.end()))
            edits.extend(_item_edits(text, before, found.start(), found.end()))
            before = found[0].strip("\"'") if frames and frames[-1][0] == "]" else ""
            p = found.end()
            if not frames:
                return p
        return p

    table: tuple[bool, bool] = (False, True)
    p = 0
    while p < n:
        p = _TOML_SPACE.match(text, p).end()
        if text.startswith("[", p):  # a table's header, `[a.b]` or `[[a.b]]`
            keyed = key(p + (2 if text.startswith("[[", p) else 1), (False, True))
            table = keyed[0] if keyed else (False, True)
            p = keyed[1] if keyed else p
        elif (keyed := key(p, table)) and text.startswith("=", keyed[1]):
            p = value(_TOML_SPACE.match(text, keyed[1] + 1).end(), keyed[0])
        found = _LINE_END.search(text, p)  # the rest of the line: a comment, or what is not TOML
        rest = (p, found.start() if found else n)
        edits += (
            _comment_edits(text, *rest)
            if text[rest[0] : rest[1]].lstrip(" \t").startswith("#")
            else _text_edits(text, *rest)
        )
        p = found.end() if found else n
    return edits


def _json_edits(text: str, lists: re.Pattern | None = None, schema: bool = False) -> list[tuple[int, int, str]]:
    """What JSON with comments is blanked by, by its tokens: every value under a secret key `""` (_under), the
    array item after a flag that names a secret key (_secret_flag) and the password of the one after `-u` or
    `--user` and the value of a `KEY=value` item (_item_edits); a comment to its markers, and every other string
    and value as text. In a JSON Schema (`schema`) only data is blanked, all of it: every value of a keyword in
    SCHEMA_DATA (_member)."""
    tokens = [(found.start(), found.end()) for found in _JSON_TOKEN.finditer(text)]
    edits: list[tuple[int, int, str]] = []
    root: tuple[tuple[bool, bool], str] = ((False, True), "schema" if schema else "data")
    stack: list[tuple[tuple[bool, bool], str]] = []  # the state and role each open object or array is read in
    state, role = root  # the state and role the next value is read in

    def word(i: int) -> str:
        return text[tokens[i][0] : tokens[i][1]]

    def key(i: int) -> bool:  # whether the string at i is a key: a `:` comes next
        for k in range(i + 1, len(tokens)):
            if not (word(k).isspace() or word(k).startswith(("//", "/*"))):
                return word(k) == ":"
        return False

    arrays: list[bool] = []  # whether each open collection is an array
    before = ""  # the array item before this one: a flag before it names what of it is secret
    for i, (start, end) in enumerate(tokens):
        token = word(i)
        if token in ("{", "["):
            if _secret_flag(before):
                state, role = (True, True), "data"
            before = ""
            stack.append((state, role))
            arrays.append(token == "[")
        elif token in ("}", "]", ","):
            if token != "," and stack:
                stack.pop()
                arrays.pop()
                before = ""
            state, role = stack[-1] if stack else root  # an array's next item
        elif token == ":" or token.isspace():
            continue
        elif token.startswith(("//", "/*")):
            edits += _comment_edits(text, start, end)
        elif token.startswith('"') and key(i):
            state, role = _member(*(stack[-1] if stack else root), token[1:-1], lists)
        else:
            secret = role == "data" and (state[0] or _secret_flag(before))
            edits += (
                [(start, end, '""')]
                if secret
                else _text_edits(text, start, end) + _item_edits(text, before, start, end)
            )
            data = role == "data" and arrays and arrays[-1] and token.startswith('"')
            before = token[1:-1] if data else ""  # only data holds arguments
    return edits


def _member(state: tuple[bool, bool], role: str, key: str, lists: re.Pattern | None) -> tuple[tuple[bool, bool], str]:
    """The state and role of the value under `key` in a JSON object read in `state` and `role`. `data` is a
    value, judged by its keys (_under). In a `schema`, a keyword of SCHEMA_DATA holds data, all of it blanked, a
    keyword of SCHEMA_NAMES holds `names` of properties or definitions, and any other holds schemas or the
    schema's own words."""
    if role == "data":
        return _under(state, key, lists), role
    if role == "names":
        return state, "schema"
    if key in SCHEMA_DATA:
        return (True, True), "data"
    return state, "names" if key in SCHEMA_NAMES else "schema"


def _xml_edits(text: str) -> list[tuple[int, int, str]]:
    """What XML is blanked by, a piece at a time: the text of an element named for a secret and of every element
    inside it, and the value of an attribute named for one or on such an element; every other text and value as
    text, and a comment to its markers."""
    edits: list[tuple[int, int, str]] = []
    stack: list[tuple[str, bool]] = []  # each open element: its name, whether it is secret
    open_names: dict[str, int] = {}  # how many of each name are open

    def content(start: int, end: int, secret: bool) -> None:
        core = text[start:end].strip()
        if secret and core:
            first = text.index(core[0], start)
            edits.append((first, first + len(core), ""))
        elif not secret:
            edits.extend(_text_edits(text, start, end))

    for piece in _XML_PIECE.finditer(text):
        secret = bool(stack) and stack[-1][1]
        if piece["cdata"] is not None:
            content(piece.start("cdata"), piece.end("cdata"), secret)
        elif piece["name"] and piece["close"]:
            if open_names.get(piece["name"]):
                while stack:
                    name, _ = stack.pop()
                    open_names[name] -= 1
                    if name == piece["name"]:
                        break
        elif piece["name"]:
            secret = secret or _secret(piece["name"])
            for attribute in _XML_ATTRIBUTE.finditer(text, piece.start("attributes"), piece.end("attributes")):
                first, last = attribute.start("value") + 1, attribute.end("value") - 1
                if secret or _secret(attribute["key"]):
                    edits.append((first, last, ""))
                else:
                    edits.extend(_text_edits(text, first, last))
            if not piece["end"].startswith("/"):
                stack.append((piece["name"], secret))
                open_names[piece["name"]] = open_names.get(piece["name"], 0) + 1
        elif piece[0].startswith("<!--"):
            edits += _comment_edits(text, piece.start(), piece.end())
        elif piece[0].startswith("<"):  # a declaration or instruction, or a `<` that opens nothing
            edits += _text_edits(text, piece.start(), piece.end())
        else:
            content(piece.start(), piece.end(), secret)
    return edits


def _dockerfile_edits(text: str) -> list[tuple[int, int, str]]:
    """What a Dockerfile is blanked by, an instruction at a time, with the lines its escape character continues it
    onto and its heredocs: in ENV, ARG and LABEL, a secret key's value, whether `KEY=value` or ENV's older `KEY
    value` (all that follows the key); in an exec form (`CMD ["app", "--password", "x"]`), the argument after a
    flag that names a secret key (_secret_flag) and the password of the one after `-u` or `--user` and the value
    of a `KEY=value` item (_item_edits); a comment line to its marker, and everything else as text, a shell
    command's comments to their markers (_text_comment_edits)."""
    lines = _lines(text)
    escape, k = "\\", 0
    while k < len(lines) and (directive := _DOCKER_DIRECTIVE.match(text, *lines[k])):
        escape = directive[2] if directive[1].lower() == "escape" and directive[2] in _DOCKER_WORDS else escape
        k += 1
    edits: list[tuple[int, int, str]] = []
    k = 0
    while k < len(lines):
        start, end = lines[k]
        first = _YAML_INDENT.match(text, start, end).end()
        if first == end or text[first] == "#":
            edits += _comment_edits(text, start, end)
            k += 1
            continue
        last, continued = k, text[start:end].rstrip(" \t").endswith(escape)
        while continued and last + 1 < len(lines):
            last += 1
            line = text[slice(*lines[last])].strip(" \t")
            continued = line == "" or line.startswith("#") or line.endswith(escape)
        end = lines[last][1]
        for heredoc in _DOCKER_HEREDOC.finditer(text, start, end):  # its lines up to the one that ends it
            body = last + 1
            while last + 1 < len(lines):
                last += 1
                line = text[slice(*lines[last])]
                if (line.lstrip("\t") if heredoc[1] else line) == heredoc[3]:
                    break
            here = (lines[body][0] if body < len(lines) else end, lines[last][1])
            edits += _text_edits(text, *here) + _text_comment_edits("", text, *here)
        instruction = _DOCKER_INSTRUCTION.match(text, start, end)
        if instruction and instruction[1].upper() in ("ENV", "ARG", "LABEL"):
            edits += _docker_settings(text, instruction.end(), end, escape, instruction[1].upper() == "ENV")
        else:  # a shell's command, whose comments go as theirs do
            edits += _text_edits(text, start, end) + _text_comment_edits("", text, start, end)
            if instruction and (array := _DOCKER_EXEC.search(text, instruction.end(), end)):  # its exec form
                before = ""  # the item before
                for found in _JSON_TOKEN.finditer(text, array.start() + 1, end):
                    if found[0] == "]":
                        break
                    if found[0].startswith('"'):
                        secret = _secret_flag(before)
                        edits += (
                            [(found.start() + 1, found.end() - 1, "")]
                            if secret
                            else _item_edits(text, before, *found.span())
                        )
                        before = found[0][1:-1]
        k = last + 1
    return edits


def _docker_settings(text: str, start: int, end: int, escape: str, older: bool) -> list[tuple[int, int, str]]:
    """What the arguments of ENV, ARG or LABEL at text[start:end] are blanked by: the value of each `KEY=value`
    word whose key is secret, quotes kept, or with ENV's older `KEY value` (`older`), all that follows a secret
    key; the rest as text."""
    words = [
        word
        for word in _DOCKER_WORDS[escape].finditer(text, start, end)
        if _LINE_END.sub("", word[0]).strip(escape + " \t")
    ]
    if older and words and "=" not in words[0][0]:
        if len(words) > 1 and _secret(words[0][0]):
            return [(words[1].start(), words[-1].end(), "")]
        return _text_edits(text, words[0].end(), end)
    edits: list[tuple[int, int, str]] = []
    for word in words:
        equals = word[0].find("=")
        value = (word.start() + equals + 1, word.end())
        if equals <= 0 or not _secret(word[0][:equals]):
            edits += _text_edits(text, *(value if equals > 0 else word.span()))
        elif value[0] < value[1]:
            quote = text[value[0]]
            quoted = quote in "\"'" and value[1] - value[0] > 1 and text[value[1] - 1] == quote
            edits.append((value[0] + quoted, value[1] - quoted, ""))
    return edits


if __name__ == "__main__":
    print(json.dumps(collect(Path(sys.argv[1])), indent=1, sort_keys=True, ensure_ascii=False))
