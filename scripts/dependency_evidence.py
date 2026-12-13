#!/usr/bin/env python3
"""The dependency evidence of a checkout that the interface is read from (`dependency-evidence.json`),
collected on the runner.

The service's /v1/interface rules read what a repository publishes and depends on from its manifests,
lockfiles and install steps, what its code imports from its import-like statements, which modules a
package ships from the repository's file list, and which routes it serves, which services, hosts and
repositories it calls and which files and formats it reads and writes from its configuration files, its
JSON Schemas and the lines of code and steps that hold an address. So this sends exactly that and nothing
else: manifests, configuration files and JSON Schemas whole, every import, package and namespace statement
and every install line with its file and line, the lines picked by token (below), and every tracked path. Code leaves the runner only as
those statements and picked lines, a pick at most MAX_RUN_LINES lines, secrets blanked, and a large
repository fits: 10,000 to 17,000 files measured 0.6 to 0.8 MB of xz before lines.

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
- Statements are read from code (CODE): Python's with its own parser, and the others with a scanner that
  knows each language's comments and strings, so nothing inside either is ever a statement. Step files
  (STEP_FILES) send their install lines. A statement's line is that of its first character and its text
  runs to its last, as in the file but for its secrets. A line ends at `\r\n`, `\n` or a lone `\r`, as
  Python's parser counts them.
- Lines are picked from code (Python's with its own tokenizer, the others with the same scanner) and from
  step files: an address literal, a string inside a decorator's, annotation's or attribute's arguments
  with the whole run of decorators it is in and the declaration they decorate, an environment or
  configuration read (ENV_READS), a route handler's export (ROUTE_EXPORTS), and a step file's line with an
  address or one of STEP_WORDS outside a comment (_picks). A pick reaches back to the `(` or `[` it is
  inside and on until the ones opened on its lines close, at most MAX_PICK_LINES, or a decorator's whole
  run up to MAX_RUN_LINES (_extent). An item is whole lines as the file has them but for their secrets,
  `[first line, text]`; picks that touch or overlap are one item. A line over MAX_LINE_CHARS is never
  picked, and its file is listed in `left_out`.
- Secrets never leave the runner (blank_secrets, _blank_inside): every configuration file but a JSON Schema
  (which holds no values), every statement and every picked line is sent with a secret key's value, a URL's
  userinfo and a bearer token blanked, and a Kubernetes `Secret` document is not sent at all.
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
import json
import lzma
import re
import subprocess
import sys
import tokenize
import warnings
from bisect import bisect_right
from collections.abc import Callable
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
# What the service's artifact rules read whole: a JSON Schema's `$id` and properties.
SCHEMA_NAME = "*.schema.json"
SCHEMAS = _by_name((SCHEMA_NAME,))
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
# A key is secret when, lower-cased and without `_`, `-` and `.`, it holds one of SECRET_WORDS, ends with
# SECRET_SUFFIX or is one of SECRET_NAMES (_secret). Its value is blanked before anything is sent.
SECRET_WORDS = ("password", "passwd", "pwd", "secret", "token", "credential", "apikey", "privatekey", "accountkey")
SECRET_SUFFIX = "key"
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
        elif manifest:
            manifests[name] = text
        elif config:
            manifests[name] = text if SCHEMAS.search(name) else blank_secrets(name, text)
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
    order, their secrets blanked, and whether a pick was left out for a line over MAX_LINE_CHARS. Statements
    or lines are None when they cannot be read (a RecursionError on a deeply nested file, Python that does not
    tokenize), and the other is still read."""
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
    elif name.endswith(".py"):
        found, picked = read(lambda: _python(text, lines)), read(lambda: _python_picks(text, lines))
    else:
        language = {".kt": "kt", ".java": "java", ".cs": "cs"}.get(name[name.rfind(".") :], "js")
        tokens = read(lambda: _tokens(text, language))
        if tokens is None:
            found = picked = None
        else:
            statements = {
                "java": lambda: _jvm(text, tokens, starts, False),
                "kt": lambda: _jvm(text, tokens, starts, True),
                "cs": lambda: _csharp(text, tokens),
                "js": lambda: _javascript(text, tokens),
            }[language]
            found, picked = read(statements), read(lambda: _code_picks(text, tokens, starts, language))
    items, cut = _items(text, lines, picked or [])
    if found is not None:
        found = [[bisect_right(starts, start), _blank_inside(text[start:end])] for start, end in found]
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


# The scanner splits code into identifiers, plain string literals, punctuation and the rest, skipping white
# space and comments. Each run has one quantifier, so no pattern backtracks more than linearly.
_TOKEN = re.compile(
    r"(?P<space>\s+)"
    r"|(?P<comment>//[^\r\n]*|/\*.*?(?:\*/|\Z))"
    r"|(?P<str>'[^'\\\r\n]*(?:\\(?:\r\n|.)[^'\\\r\n]*)*'|\"[^\"\\\r\n]*(?:\\(?:\r\n|.)[^\"\\\r\n]*)*\")"
    r"|(?P<other>['\"][^\\\r\n]*(?:\\(?:\r\n|.)[^\\\r\n]*)*)"  # a quote its line never closes
    r"|(?P<id>@?(?:[^\W\d]|\$)[\w$]*)"
    r"|(?P<number>\.?\d[\w.]*)"
    r"|(?P<punct>.)",
    re.S,
)
# A string's body up to where it ends or an interpolation opens, per kind of string that has them: a
# JavaScript template, a Kotlin string and raw string, and a C# interpolated and verbatim interpolated one.
_BODY = {
    "js`": re.compile(r"[^`\\$]*(?:(?:\\.|\$(?!\{))[^`\\$]*)*", re.S),
    "kt": re.compile(r"[^\"\\$\r\n]*(?:(?:\\.|\$(?!\{))[^\"\\$\r\n]*)*", re.S),
    "kt3": re.compile(r"[^\"$]*(?:(?:\"(?!\"\")|\$(?!\{))[^\"$]*)*"),
    "cs$": re.compile(r"[^\"\\{\r\n]*(?:(?:\\.|\{\{)[^\"\\{\r\n]*)*", re.S),
    "cs$@": re.compile(r"[^\"{]*(?:(?:\"\"|\{\{)[^\"{]*)*"),
}
# Where each kind ends, and what opens an interpolation in it.
_CLOSE = {"js`": "`", "kt": '"', "kt3": '"""', "cs$": '"', "cs$@": '"'}
_OPEN = {"js`": "${", "kt": "${", "kt3": "${", "cs$": "{", "cs$@": "{"}
_JAVA_BLOCK = re.compile(r'"""[^"\\]*(?:(?:\\.|"(?!""))[^"\\]*)*(?:"""|\Z)', re.S)
_CS_STRING = re.compile(r'(\$*)(@?)(\$*)("""+|")')
_CS_VERBATIM = re.compile(r'@"[^"]*(?:""[^"]*)*(?:"|\Z)')
_REGEX = re.compile(r"/(?![*/])[^/\\\[\r\n]*(?:(?:\\.|\[[^\]\\\r\n]*(?:\\.[^\]\\\r\n]*)*\])[^/\\\[\r\n]*)*/[A-Za-z]*")
# After these words a `/` starts a regular expression; after any other word it divides.
_BEFORE_EXPRESSION = {
    "return",
    "typeof",
    "instanceof",
    "in",
    "of",
    "new",
    "delete",
    "void",
    "throw",
    "case",
    "do",
    "else",
    "yield",
    "await",
}


def _tokens(text: str, language: str) -> list[tuple[str, int, int]]:
    """The code's tokens as (kind, start, end): `id`, `str` (a plain string literal, quotes included),
    `text` (the literal text of any other string, or of a part of an interpolated one, without its quotes,
    prefix or interpolation marks), `number`, `punct` (one character) or `other` (a regular expression, a
    quote its line never closes). The code inside an interpolation (`${...}`, C#'s `{...}`) is scanned as
    code, so a string inside one ends where it should and does not end the outer one."""
    tokens: list[tuple[str, int, int]] = []
    holes: list[list] = []  # per open interpolation: the kind of string it is in and the braces open inside it
    i, n = 0, len(text)
    if language == "js" and text.startswith("#!"):
        i = n if (eol := _LINE_END.search(text)) is None else eol.start()

    def string(at: int, kind: str) -> int:  # scan a string's body from `at` to its end or an interpolation
        body = end = _BODY[kind].match(text, at).end()
        if text.startswith(_CLOSE[kind], end):
            end += len(_CLOSE[kind])
            if kind == "kt3":  # a raw string's closing quotes are its last three
                end = re.compile('"*').match(text, end).end()
                body = end - 3
        elif text.startswith(_OPEN[kind], end):
            holes.append([kind, 0])
            end += len(_OPEN[kind])
        elif eol := _LINE_END.match(text, end):  # a one-line string its line never closes
            end = eol.end()
        tokens.append(("text", at, body))
        return end

    def closed(start: int, end: int, quotes: str) -> None:  # a string from `start`, closed by `quotes` unless cut off
        shut = end - len(quotes) >= start and text.startswith(quotes, end - len(quotes))
        tokens.append(("text", start, end - len(quotes) if shut else end))

    while i < n:
        c = text[i]
        if holes and c in "{}":
            if c == "{":
                holes[-1][1] += 1
            elif holes[-1][1]:
                holes[-1][1] -= 1
            else:
                i = string(i + 1, holes.pop()[0])
                continue
            tokens.append(("punct", i, i + 1))
            i += 1
        elif language == "js" and c == "`":
            i = string(i + 1, "js`")
        elif language == "js" and c == "/" and text[i + 1 : i + 2] not in ("/", "*") and _regex_starts(text, tokens):
            match = _REGEX.match(text, i)
            end = match.end() if match else i + 1
            tokens.append(("other" if match else "punct", i, end))
            i = end
        elif language in ("java", "kt") and text.startswith('"""', i):
            if language == "java":
                end = _JAVA_BLOCK.match(text, i).end()
                closed(i + 3, end, '"""')
                i = end
            else:
                i = string(i + 3, "kt3")
        elif language == "kt" and c == '"':
            i = string(i + 1, "kt")
        elif (
            language == "kt" and c == "`" and (end := text.find("`", i + 1)) > 0 and not _LINE_END.search(text, i, end)
        ):
            tokens.append(("id", i, end + 1))
            i = end + 1
        elif language == "kt" and text.startswith("/*", i):  # Kotlin's block comments nest
            depth, j = 0, i
            for mark in re.compile(r"/\*|\*/").finditer(text, i):
                depth += 1 if mark[0] == "/*" else -1
                j = mark.end()
                if not depth:
                    break
            i = j if not depth else n
        elif language == "cs" and c in '$@"' and (opener := _CS_STRING.match(text, i)):
            dollars, verbatim, quotes = opener[1] + opener[3], opener[2], opener[4]
            if len(quotes) >= 3:  # a raw string ends at as many quotes as it opened with
                end = text.find(quotes, opener.end())
                end = n if end < 0 else end + len(quotes)
                closed(opener.end(), end, quotes)
                i = end
            elif dollars:
                i = string(opener.end(), "cs$@" if verbatim else "cs$")
            elif verbatim:
                end = _CS_VERBATIM.match(text, i).end()
                closed(i + 2, end, '"')
                i = end
            else:
                match = _TOKEN.match(text, i)
                tokens.append((match.lastgroup, i, match.end()))
                i = match.end()
        elif (
            language == "cs"
            and c == "#"
            and not text[max(text.rfind("\n", 0, i), text.rfind("\r", 0, i)) + 1 : i].strip()
        ):
            i = n if (eol := _LINE_END.search(text, i)) is None else eol.start()  # a preprocessor line
        else:
            match = _TOKEN.match(text, i)
            if match.lastgroup not in ("space", "comment"):
                tokens.append((match.lastgroup, i, match.end()))
            i = match.end()
    return tokens


def _regex_starts(text: str, tokens: list) -> bool:
    """Whether a `/` after these tokens starts a regular expression rather than dividing."""
    if not tokens:
        return True
    kind, start, end = tokens[-1]
    if kind == "id":
        return text[start:end] in _BEFORE_EXPRESSION
    return kind == "punct" and text[start:end] not in ")]}"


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
# object, and the scanner cannot tell which. A pick inside a bracket opened on an earlier line starts at the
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


def _items(text: str, lines: list[tuple[int, int]], spans: list[tuple[int, int]]) -> tuple[list[list], bool]:
    """The picks as items, each [first line, the whole lines as the file has them, secrets blanked], those that
    touch or overlap as one, and whether a pick was left out for holding a line over MAX_LINE_CHARS."""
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
    items = [[first, _blank_inside(text[lines[first - 1][0] : lines[last - 1][1]])] for first, last in merged]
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


def _python_picks(text: str, lines: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """The picks of Python code, from Python's own tokenizer, fed the lines as `_lines` counts them. A decorator
    is the line an `@` opens, and its arguments are the strings inside its brackets."""
    rows = iter([text[start:end] + "\n" for start, end in lines])
    # Each pick's first line, last line, enclosing bracket's line and, for a decorator's string, its run's lines.
    picks: list[tuple[int, int, int | None, tuple[int, int] | None]] = []
    opened: list[int] = []  # the line of each `(` and `[` open
    reach: dict[int, int] = {}
    code: list[tuple[str | None, int, int | None]] = []  # each token: its text when a name or operator, line, bracket
    statement, decorator = True, False
    run: int | None = None  # the first line of a run of decorators, until its declaration
    decorated: list[tuple[int, int, int | None]] = []  # the strings in the run's arguments, as picks without a run
    literal: list = []  # an f-string's literal part, as consecutive pieces: their text, first line, last line
    tokens = list(tokenize.generate_tokens(lambda: next(rows, "")))  # TokenError or SyntaxError when it does not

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
    """The picks of TS/JS, Java, Kotlin or C# code, from the scanner's tokens. A decorator or annotation is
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
    NAME`, or `NAME` (or `x as NAME`) in an `export { ... }` list."""
    if word(j - 1) == "function":
        return word(j - 2) == "export" or word(j - 2) == "async" and word(j - 3) == "export"
    if word(j - 1) in ("const", "let", "var"):
        return word(j - 2) == "export"
    if word(j + 1) == "as":
        return False
    k = j - 1 - (word(j - 1) == "as") * 2
    while k >= 0 and word(k) not in ("{", "}", ";"):
        k -= 1
    return word(k) == "{" and word(k - 1) == "export"


# --- Secrets ----------------------------------------------------------------------------------------------
#
# Every pattern here runs in linear time: each run has one possessive quantifier, and nothing is matched lazily
# up to a lookahead.

_UNSEPARATED = str.maketrans("", "", "_-.")
# A URL's userinfo, `user:password@` or a DSN's `key@`, before its host (not an image's `name@sha256:`).
_USERINFO = re.compile(r"(?<=://)[^\s/?#@\"'\\]*+@(?=[\w.-]++(?::\d++)?+(?![\w.:@-]))")
# A bearer token, as an Authorization header carries it.
_BEARER = re.compile(r"(?i)(?<![\w-])(bearer[ \t]++)[^\s\"'`\\]++")
# A key and what joins it to a value: `=` (a connection string's, a query's, a shell's, `_authToken=`), or `=`
# or `:` before a quoted string (`password = "pw"`, `"token": "abc"`, a JAAS `password=\"pw\"` inside a string).
_PAIR = re.compile(r"(?<![\w.-])(?P<key>[\w.-]++)[\"']?+(?:(?P<bare>=)|[ \t]*+[=:][ \t]*+(?=\\?[\"']))")
_QUOTED = re.compile(r"\"[^\"\\\r\n]*+(?:\\.[^\"\\\r\n]*+)*+\"|'[^'\r\n]*+'")
_ESCAPED = re.compile(r'\\"[^"\\\r\n]*+\\"')
# A pair's unquoted value: up to `;`, `&`, a quote, a backslash or white space.
_BARE = re.compile(r"[^;&\"'\\\s=][^;&\"'\\\s]*+")
# A line that sets a key, in YAML (a list item too), a properties file, `.env.example`, `.gitmodules`.
_SETTING = re.compile(
    r"[ \t]*+(?:-[ \t]++)?+(?:export[ \t]++)?+(?P<key>(?P<q>[\"']?+)[\w.-]++(?P=q))[ \t]*+(?P<sep>[:=])"
)
# A YAML line's list marks and its key, when it has one, with its `:`.
_YAML_KEY = re.compile(
    r"[ \t]*+(?P<item>(?:-[ \t]++)*+)(?:(?P<key>[^\s#:\"'][^:\r\n]*+(?::(?![ \t]|\Z)[^:\r\n]*+)*+):(?=[ \t]|\Z))?+"
)
# A YAML block scalar's indicator (`|`, `>-`): the value is the more indented lines after it.
_BLOCK_SCALAR = re.compile(r"[|>][-+0-9]*")
# A YAML document's start, and the line that makes one a Kubernetes Secret.
_DOCUMENT = re.compile(r"---(?:[ \t]|\Z)")
_KUBERNETES_SECRET = re.compile(r"kind:[ \t]*+(?P<q>[\"']?+)Secret(?P=q)[ \t]*+(?:#.*)?\Z")
# JSON with comments, as .NET reads appsettings: a comment, a string, punctuation, white space, the rest.
_JSON_TOKEN = re.compile(r'//[^\r\n]*|/\*.*?(?:\*/|\Z)|"(?:[^"\\\r\n]|\\.)*"|[{}\[\]:,]|\s+|[^\s{}\[\]:,"/]+|.', re.S)


def _secret(key: str) -> bool:
    """Whether a value under this key is blanked (SECRET_WORDS)."""
    name = key.strip("\"'").lower().translate(_UNSEPARATED)
    return name.endswith(SECRET_SUFFIX) or name in SECRET_NAMES or any(word in name for word in SECRET_WORDS)


def _blank_inside(text: str) -> str:
    """`text` without a URL's userinfo, a bearer token, or a secret key's value in a `key=value` pair or before
    a quoted string (which becomes `""`): what any file, line or statement sent is blanked by."""
    text = _BEARER.sub(r"\1", _USERINFO.sub("", text))
    parts, at = [], 0
    for pair in _PAIR.finditer(text):
        if pair.start() < at or not _secret(pair["key"]):
            continue
        value = (
            _QUOTED.match(text, pair.end())
            or _ESCAPED.match(text, pair.end())
            or (pair["bare"] and _BARE.match(text, pair.end()))
        )
        if value:
            parts += [text[at : pair.end()], {_BARE: "", _ESCAPED: '\\"\\"'}.get(value.re, '""')]
            at = value.end()
    return "".join(parts) + text[at:]


def _value(line: str, at: int) -> tuple[int, int] | None:
    """Where the value of a line from `at` on is: a quoted string, or the rest of the line but a comment (a `#`
    after white space) and trailing white space; None when it has none."""
    start = len(line) - len(line[at:].lstrip(" \t"))
    if start == len(line) or line[start] == "#":
        return None
    quoted = _QUOTED.match(line, start)
    if quoted and line[quoted.end() :].lstrip(" \t")[:1] in ("", "#"):
        return start, quoted.end()
    comments = (line.find(" #", start), line.find("\t#", start))
    return start, len(line[: min((found for found in comments if found >= 0), default=len(line))].rstrip(" \t"))


def blank_secrets(name: str, text: str) -> str:
    """The configuration file's text with every value under a secret key (_secret) written `""`, and every line
    blanked inside (_blank_inside). Keys, hosts, service names and images stay, and so does every line: the
    service reads those, never a secret. Under a key is also everything a JSON object or array or a more
    indented YAML block holds, and every line of a block scalar. In YAML, a list item's `name:` that names a
    secret key blanks the `value:` after it (a Kubernetes container's env), and a Kubernetes `Secret` document
    is sent as empty lines, so the lines after it keep their numbers."""
    if name.endswith(".json"):
        return _blank_json(text)
    pieces = re.split(r"(\r\n|\r|\n)", text)
    yaml = name.endswith(YAML)
    if yaml:  # each document, between the lines that start one
        marks = [-2, *(k for k in range(0, len(pieces), 2) if _DOCUMENT.match(pieces[k])), len(pieces) + 1]
        for before, after in zip(marks, marks[1:]):
            document = range(before + 2, after, 2)
            if any(_KUBERNETES_SECRET.match(pieces[k]) for k in document):
                for k in document:
                    pieces[k] = ""
    # The column of the secret YAML key whose more indented lines are its value, of the key of a block scalar in
    # a secret value, and of a list item's `name:` that names a secret key.
    block = scalar = named = None
    for k in range(0, len(pieces), 2):
        line = pieces[k]
        indent = len(line) - len(line.lstrip(" \t"))
        if scalar is not None and (not line.strip() or indent > scalar):
            line = line[:indent] + '""' if line.strip() else line
        elif block is not None and (not line.strip() or indent > block):
            found = _YAML_KEY.match(line)
            value, scalar = _value(line, found.end()), None
            if value and _BLOCK_SCALAR.fullmatch(line[slice(*value)]):
                scalar = found.end("item")
            elif value:
                line = line[: value[0]] + '""' + line[value[1] :]
        elif (found := _SETTING.match(line)) and _secret(found["key"]):
            value, block, scalar, named = _value(line, found.end()), None, None, None
            if yaml and found["sep"] == ":" and (value is None or _BLOCK_SCALAR.fullmatch(line[slice(*value)])):
                block = found.start("key")
                scalar = None if value is None else block
            elif value:
                line = line[: value[0]] + '""' + line[value[1] :]
        elif yaml:
            found, block, scalar = _YAML_KEY.match(line), None, None
            value, column = _value(line, found.end()), found.end("item")
            if named is not None and line.strip() and (found["item"] or column < named):
                named = None
            elif named is not None and column == named and found["key"] == "value":
                line = line if value is None else line[: value[0]] + '""' + line[value[1] :]
                named = None
            if found["item"] and found["key"] == "name" and value and _secret(line[slice(*value)]):
                named = column
        else:
            block = scalar = None
        pieces[k] = _blank_inside(line)
    return "".join(pieces)


def _blank_json(text: str) -> str:
    """blank_secrets of JSON with comments, by its tokens: a secret key's value, and every value inside it when
    it is an object or an array."""
    tokens = _JSON_TOKEN.findall(text)
    depth, secret, pending = 0, None, False  # the depth a secret value opened at; a secret key's value is next

    def key(i: int) -> bool:  # whether the string at i is a key: a `:` comes next
        for k in range(i + 1, len(tokens)):
            if not (tokens[k].isspace() or tokens[k].startswith(("//", "/*"))):
                return tokens[k] == ":"
        return False

    for i, token in enumerate(tokens):
        if token in ("{", "["):
            depth += 1
            if pending:
                secret, pending = depth, False
        elif token in ("}", "]"):
            secret = None if secret == depth else secret
            depth -= 1
        elif token in (":", ",") or token.isspace() or token.startswith(("//", "/*")):
            continue
        elif token.startswith('"') and key(i):
            pending = secret is None and _secret(token[1:-1])
        else:
            tokens[i] = '""' if secret is not None or pending else _blank_inside(token)
            pending = False
    return "".join(tokens)


if __name__ == "__main__":
    print(json.dumps(collect(Path(sys.argv[1])), indent=1, sort_keys=True, ensure_ascii=False))
